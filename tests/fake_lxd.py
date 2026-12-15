"""A fake pylxd client for unit-testing :mod:`upgrade_verify.lxd`.

Mimics the pylxd 2.4.x surface the wrapper depends on — including the
warts (mangled snapshot names, delete-requires-stop, async force
deletes) — so the unit suite never talks to LXD. Real pylxd exception
types are raised (with stub responses) so the wrapper's error wrapping
is exercised for real.
"""

from __future__ import annotations

import hashlib
import socket
from types import SimpleNamespace
from typing import Any

import pylxd.exceptions as pylxd_exceptions

SERVER_VERSION = "6.10.3"


class _ErrorResponse:
    """The slice of requests.Response that LXDAPIException consumes."""

    def __init__(self, message: str, status: int = 400):
        self.status_code = status
        self._message = message

    def json(self) -> dict[str, Any]:
        return {
            "error": self._message,
            "error_code": 0,
            "status_code": self.status_code,
        }


def api_error(message: str, status: int = 400) -> pylxd_exceptions.LXDAPIException:
    return pylxd_exceptions.LXDAPIException(_ErrorResponse(message, status))


def not_found(message: str) -> pylxd_exceptions.NotFound:
    return pylxd_exceptions.NotFound(_ErrorResponse(message, 404))


class FakeResponse:
    def __init__(self, payload: dict[str, Any]):
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeOperation:
    """A scripted LXD operation (the polled create-instance path).

    ``status`` is the operation's LXD status string ("Running" while
    the fake download advances, "Success"/"Failure" terminate the
    poll); ``metadata`` may carry ``download_progress`` ("48%"); a
    ``Failure`` operation reports its reason through ``err``.
    """

    def __init__(self, status: str, metadata: dict[str, Any] | None = None,
                 err: str = ""):
        self.status = status
        self.metadata = dict(metadata or {})
        self.err = err


class FakeEvents:
    """The events websocket of the create-progress drain: pylxd's
    synchronous ws4py client surface (``connect()``, ``terminate()``,
    ``once()``, ``.messages``, ``.sock``).

    ``.sock`` is one end of a ``socket.socketpair()`` so the wrapper's
    REAL zero-timeout ``select`` guard runs hermetically (this
    socketpair is the only socket in the suite): ``feed(*events)``
    queues event dicts LXD-side and writes ONE sentinel byte per
    event, making the socket readable exactly like the real stream;
    ``once()`` consumes one byte and surfaces the matching event in
    ``.messages``. ``fail_connect`` makes ``connect()`` raise (a
    refused handshake); ``dead`` makes ``once()`` return False (the
    stream died) while earlier readings stay reported. ``terminate()``
    closes the pair and — like ws4py, whose stream is gone after the
    first call — RAISES on a second call, so tests can prove the
    wrapper guards against double-termination. Silent (nothing fed)
    by default, so progress tests that only script the REST poll are
    unchanged.
    """

    def __init__(self):
        self.sock, self._peer = socket.socketpair()
        self.messages: list[Any] = []
        self._pending: list[Any] = []
        self.connected = False
        self.terminated = False
        self.fail_connect = False
        self.dead = False
        self.connect_calls = 0
        self.terminate_calls = 0
        self.once_calls = 0

    # -- ws4py WebSocketBaseClient surface --------------------------------

    def connect(self) -> None:
        self.connect_calls += 1
        if self.fail_connect:
            raise OSError("simulated events handshake failure")
        self.connected = True

    def once(self) -> bool:
        """One ws4py ``once()``: consume one sentinel byte and surface
        the matching event in ``.messages``. False when the stream is
        dead — the ``dead`` flag, a terminated socket, or the peer
        closed (EOF)."""
        self.once_calls += 1
        if self.terminated or self.dead:
            return False
        try:
            marker = self.sock.recv(1)
        except OSError:
            return False
        if not marker:
            return False  # EOF: the peer closed the stream
        if self._pending:
            self.messages.append(self._pending.pop(0))
        return True

    def terminate(self) -> None:
        self.terminate_calls += 1
        if self.terminated:
            # ws4py's second terminate() raises (its stream is gone).
            raise AttributeError("terminate() called on a dead websocket")
        self.terminated = True
        for sock in (self.sock, self._peer):
            try:
                sock.close()
            except OSError:
                pass

    # -- the LXD side of the pair -----------------------------------------

    def feed(self, *events: Any) -> None:
        """Queue events (LXD-side messages) and make each readable:
        one sentinel byte per event, like the real stream."""
        for event in events:
            self._pending.append(event)
            self._peer.send(b"\x01")


class FakeExecResult:
    def __init__(self, exit_code: int, stdout: str, stderr: str = ""):
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr


class FakeState:
    def __init__(self, status: str):
        self.status = status


class FakeFiles:
    def __init__(self, instance: "FakeInstance"):
        self.instance = instance
        self.pushed: dict[str, Any] = {}
        #: Container-side file contents readable back via ``get`` (the
        #: LXD files API — works on stopped instances too).
        self.stored: dict[str, bytes] = {}

    def put(self, filepath: str, data: Any, mode: Any = None,
            uid: Any = None, gid: Any = None) -> None:
        self.pushed[filepath] = data

    def get(self, filepath: str) -> bytes:
        if filepath not in self.stored:
            raise not_found("file not found")
        return self.stored[filepath]


class FakeImage:
    """A local image record (the pylxd ``Image`` surface the wrapper
    uses: ``fingerprint``, ``aliases``, ``add_alias``, ``delete``).

    ``add_alias`` mirrors pylxd: the alias lands in ``.aliases`` (and
    with it in the manager's alias lookups); ``delete`` removes the
    image from its client's store — aliases go with the image.
    """

    def __init__(self, fingerprint: str, client: "FakeClient | None" = None,
                 *, aliases: list[dict[str, Any]] | None = None,
                 instance_type: str = "container"):
        self.fingerprint = fingerprint
        self.client = client
        self.aliases = [dict(alias) for alias in (aliases or [])]
        self.type = instance_type
        self.deleted = False

    def add_alias(self, name: str, description: str) -> None:
        self.aliases.append({
            "name": name, "description": description,
            "target": self.fingerprint,
        })

    def delete(self, wait: bool = False) -> None:
        self.deleted = True
        if self.client is not None:
            self.client.images_map.pop(self.fingerprint, None)


class FakeImageManager:
    """``client.images``: local-image lookups (the seeded-image cache).

    ``get_by_alias`` raises pylxd's ``NotFound`` for a missing alias —
    the wrapper turns that into a cache miss. ``get`` accepts
    fingerprint prefixes, like LXD.
    """

    def __init__(self, client: "FakeClient"):
        self.client = client

    def all(self) -> list[FakeImage]:
        return list(self.client.images_map.values())

    def get(self, fingerprint: str) -> FakeImage:
        matches = [image for fp, image in self.client.images_map.items()
                   if fp.startswith(fingerprint)]
        if len(matches) != 1:
            raise not_found("image not found")
        return matches[0]

    def get_by_alias(self, alias: str) -> FakeImage:
        for image in self.client.images_map.values():
            if any(str(a.get("name")) == alias for a in image.aliases):
                return image
        raise not_found("image alias not found")


class FakeSnapshotManager:
    """Mimics pylxd: ``all()`` returns names mangled with ?project=…."""

    def __init__(self, instance: "FakeInstance"):
        self.instance = instance

    def create(self, name: str, stateful: bool = False, wait: bool = False) -> None:
        self.instance.calls.append(("snapshot-create", name, stateful, wait))
        if self.instance.fail_snapshot:
            raise api_error("simulated snapshot failure")
        self.instance.snapshot_names.append(name)

    def all(self) -> list[Any]:
        project = getattr(self.instance.client, "project", "default")
        return [
            SimpleNamespace(name=f"{name}?project={project}")
            for name in self.instance.snapshot_names
        ]

    def get(self, name: str) -> "FakeSnapshot":
        if name not in self.instance.snapshot_names:
            raise not_found("snapshot not found")
        return FakeSnapshot(self.instance, name)


class FakeSnapshot:
    """Mimics the pylxd ``Snapshot`` delete surface."""

    def __init__(self, instance: "FakeInstance", name: str):
        self.instance = instance
        self.name = name

    def delete(self, wait: bool = False) -> None:
        self.instance.calls.append(("snapshot-delete", self.name, wait))
        if self.name not in self.instance.snapshot_names:
            raise not_found("snapshot not found")
        self.instance.snapshot_names.remove(self.name)


class FakeInstance:
    def __init__(
        self,
        name: str,
        client: "FakeClient | None" = None,
        *,
        status: str = "Stopped",
        instance_type: str = "container",
        fail_snapshot: bool = False,
        exit_code: int = 0,
        stdout: str = "",
        stderr: str = "",
        exec_results: list[FakeExecResult] | None = None,
        stored_files: dict[str, bytes] | None = None,
        restore_errors: list[str] | None = None,
        stdout_chunks: list[bytes | str] | None = None,
        config: dict[str, str] | None = None,
    ):
        self.name = name
        self.client = client
        self.calls: list[tuple[Any, ...]] = []
        self._status = status
        #: Mirrors the API's ``instance.config`` — notably
        #: ``volatile.base_image`` (the fingerprint of the image the
        #: instance was created from; the wrapper's cache key input).
        self.config: dict[str, str] = dict(config or {})
        #: Mirrors the API's ``instance.type`` ("container"/
        #: "virtual-machine") — the wrapper's type detection reads it.
        self.type = instance_type
        self.fail_snapshot = fail_snapshot
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        #: Exact websocket-message boundaries for the streamed-execute
        #: path: when set, ``execute(stdout_handler=…)`` hands these
        #: chunks over verbatim (as raw bytes, like pylxd's
        #: ``decode=False``) instead of line-splitting ``stdout`` —
        #: lets a test split a multi-byte UTF-8 character across two
        #: messages. Ignored when no handler is installed.
        self.stdout_chunks = list(stdout_chunks or [])
        #: Scripted exec results, consumed FIFO; once empty, execute()
        #: falls back to the fixed exit_code/stdout/stderr defaults (lets
        #: a test script e.g. two `cat` calls and leave apt calls at 0).
        self.exec_results: list[FakeExecResult] = list(exec_results or [])
        #: Scripted restore failures, consumed FIFO (one per
        #: restore_snapshot call); empty list means restores succeed —
        #: lets a test simulate a copy-on-write pool's refusal to roll
        #: back past a newer snapshot for the first restore only.
        self.restore_errors: list[str] = list(restore_errors or [])
        self.snapshot_names: list[str] = []
        self.snapshots = FakeSnapshotManager(self)
        self.files = FakeFiles(self)
        #: Container-side file contents readable back via the files API
        #: (pre-seeded for instances created through the manager, so a
        #: whole-pipeline run can archive its attempt logs).
        self.files.stored.update(stored_files or {})
        self.execute_calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
        #: The handler/decode options each execute() call was given
        #: (``decode``, ``stdout_handler``, …) — lets tests assert e.g.
        #: that the streamed path asks pylxd for raw bytes.
        self.execute_options: list[dict[str, Any]] = []
        #: ``publish()`` counter: each publish yields a distinct
        #: fingerprint (the fake has no content hashing), recorded in
        #: the client's image store like LXD's publish operation does.
        self.publish_calls = 0

    # -- pylxd Instance surface ------------------------------------------

    def state(self) -> FakeState:
        self.calls.append(("state",))
        return FakeState(self._status)

    def start(self, timeout: int = 30, force: bool = True,
              wait: bool = False) -> None:
        self.calls.append(("start", timeout, force, wait))
        self._status = "Running"

    def stop(self, timeout: int = 30, force: bool = True,
             wait: bool = False) -> None:
        self.calls.append(("stop", timeout, force, wait))
        self._status = "Stopped"

    def delete(self, wait: bool = False) -> None:
        # LXD refuses to delete a running instance.
        if self._status == "Running":
            raise api_error("Instance is running")
        self.calls.append(("delete", wait))
        if self.client is not None:
            self.client.instances_map.pop(self.name, None)

    def restore_snapshot(self, snapshot_name: str, wait: bool = False,
                         stateful: bool = False) -> None:
        if snapshot_name not in self.snapshot_names:
            raise not_found("snapshot not found")
        if self.restore_errors:
            raise api_error(self.restore_errors.pop(0))
        self.calls.append(("restore", snapshot_name, wait))

    def publish(self, public: bool = False, wait: bool = False,
                compression_algorithm: str | None = None
                ) -> "FakeImage | None":
        """Mimic pylxd's ``Instance.publish``: refuses a RUNNING
        instance (LXD's "Instance is running"), creates a local image
        from the instance — registered in the client's image store —
        and returns it with ``wait=True``. Each publish yields a new
        fingerprint (the fake has no content hashing, so the
        unmodified-republish "image already exists" failure of real
        LXD cannot occur here — the wrapper treats publish failures as
        best-effort either way).
        """
        self.publish_calls += 1
        self.calls.append(("publish", public, wait))
        if self._status == "Running":
            raise api_error("Instance is running")
        fingerprint = hashlib.sha256(
            f"{self.name}:{self.type}:{self.publish_calls}".encode()
        ).hexdigest()
        image = FakeImage(fingerprint, self.client,
                          instance_type=self.type)
        if self.client is not None:
            self.client.images_map[image.fingerprint] = image
        return image if wait else None

    def execute(self, commands: Any, environment: Any = None,
                **kwargs: Any) -> FakeExecResult:
        environment = dict(environment or {})
        self.execute_calls.append((tuple(commands), environment))
        self.execute_options.append(dict(kwargs))
        if self.exec_results:
            result = self.exec_results.pop(0)
        else:
            result = FakeExecResult(self.exit_code, self.stdout, self.stderr)
        stdout = result.stdout
        stderr = result.stderr
        decode = kwargs.get("decode", True)
        stdout_handler = kwargs.get("stdout_handler")
        if stdout_handler is not None:
            # Mimic real pylxd: the handler receives each websocket
            # message and the buffered stdout stays EMPTY afterwards —
            # the caller (lxd.run_command) accumulates and decodes
            # itself. Chunks are raw bytes whose boundaries are the
            # message boundaries: line-split of the encoded stdout by
            # default, or the scripted ``stdout_chunks`` verbatim.
            data = stdout.encode("utf-8") if isinstance(stdout, str) \
                else bytes(stdout)
            if self.stdout_chunks:
                chunks = [chunk.encode("utf-8")
                          if isinstance(chunk, str) else bytes(chunk)
                          for chunk in self.stdout_chunks]
            else:
                chunks = data.splitlines(keepends=True)
            for chunk in chunks:
                if decode:
                    # pylxd's wart, faithfully: EVERY message is
                    # decoded separately and STRICTLY, so a multi-byte
                    # UTF-8 character split across two messages raises
                    # UnicodeDecodeError — exactly what the wrapper's
                    # decode=False is there to avoid.
                    stdout_handler(chunk.decode("utf-8"))
                else:
                    stdout_handler(chunk)
            stdout = b""
        stderr_handler = kwargs.get("stderr_handler")
        if stderr_handler is not None:
            err_data = stderr.encode("utf-8") if isinstance(stderr, str) \
                else bytes(stderr)
            for chunk in err_data.splitlines(keepends=True):
                if decode:
                    stderr_handler(chunk.decode("utf-8"))
                else:
                    stderr_handler(chunk)
            stderr = b""
        if stdout_handler is None and stderr_handler is None:
            return result
        # A handler was installed: the streamed buffer(s) are empty and,
        # as with pylxd's decode=False, whatever was not streamed comes
        # back as raw bytes.
        if isinstance(stdout, str):
            stdout = stdout.encode("utf-8")
        if isinstance(stderr, str):
            stderr = stderr.encode("utf-8")
        return FakeExecResult(result.exit_code, stdout, stderr)


class FakeInstanceManager:
    def __init__(self, client: "FakeClient"):
        self.client = client
        self.create_calls: list[tuple[dict[str, Any], bool]] = []
        self.created: list[FakeInstance] = []

    def build(self, config: dict[str, Any]) -> FakeInstance:
        """A new instance for ``config`` with the client's configured
        exec behaviour (shared by ``create()`` and the raw api post)."""
        # FakeClient.create_instance_kwargs lets tests configure the
        # exec behaviour of instances created through the manager (e.g.
        # the provision phase's /etc/os-release read).
        kwargs = dict(self.client.create_instance_kwargs)
        if config.get("type"):
            kwargs["instance_type"] = config["type"]
        instance = FakeInstance(config["name"], self.client, **kwargs)
        # LXD records the image the instance was created from as
        # ``volatile.base_image`` — for a local-image source the
        # fingerprint is the source's own; a remote (simplestreams)
        # alias is resolved server-side, so tests pre-seed it through
        # ``create_instance_kwargs["config"]``.
        source = config.get("source") or {}
        if source.get("fingerprint"):
            instance.config["volatile.base_image"] = source["fingerprint"]
        return instance

    def create(self, config: dict[str, Any], wait: bool = False,
               target: str | None = None) -> FakeInstance:
        self.create_calls.append((dict(config), wait))
        instance = self.build(config)
        self.client.instances_map[config["name"]] = instance
        self.created.append(instance)
        return instance

    def all(self, recursion: int = 0, fields: Any = None) -> list[FakeInstance]:
        # Real pylxd mangles names at recursion 0; the wrapper always
        # asks for recursion=1, whose dict metadata has clean names. The
        # fake returns full objects either way.
        return list(self.client.instances_map.values())

    def get(self, name: str) -> FakeInstance:
        if name not in self.client.instances_map:
            raise not_found("instance not found")
        return self.client.instances_map[name]


class FakeProfile:
    def __init__(self, name: str, devices: dict[str, Any] | None = None):
        self.name = name
        self.devices = dict(devices or {})
        self.save_count = 0
        self.save_waits: list[bool] = []

    def save(self, wait: bool = False) -> None:
        self.save_count += 1
        self.save_waits.append(wait)


class FakeProfileManager:
    def __init__(self, client: "FakeClient", profiles: dict[str, FakeProfile]):
        self.client = client
        self._profiles = profiles

    def get(self, name: str) -> FakeProfile:
        if name not in self._profiles:
            raise not_found("profile not found")
        return self._profiles[name]

    def all(self) -> list[FakeProfile]:
        return list(self._profiles.values())

    def create(self, name: str, config: Any = None,
               devices: Any = None) -> FakeProfile:
        profile = FakeProfile(name, devices)
        self._profiles[name] = profile
        return profile


class FakeProject:
    def __init__(self, name: str, manager: "FakeProjectManager",
                 config: dict[str, Any] | None = None,
                 description: str | None = None):
        self.name = name
        self.config = dict(config or {})
        self.description = description
        self._manager = manager
        self.delete_calls: list[bool] = []

    def delete(self, wait: bool = False) -> None:
        # LXD: "Only empty projects can be removed" (as a plain
        # LXDAPIException, not Conflict).
        if self._manager.client.instances_map:
            raise api_error("Only empty projects can be removed")
        self.delete_calls.append(wait)
        self._manager.projects.pop(self.name, None)


class FakeProjectManager:
    def __init__(self, client: "FakeClient"):
        self.client = client
        self.projects: dict[str, FakeProject] = {}
        self.create_calls: list[dict[str, Any]] = []

    def exists(self, name: str) -> bool:
        return name in self.projects

    def get(self, name: str) -> FakeProject:
        if name not in self.projects:
            raise not_found("project not found")
        return self.projects[name]

    def all(self) -> list[FakeProject]:
        return list(self.projects.values())

    def create(self, name: str, description: str | None = None,
               config: dict[str, Any] | None = None) -> FakeProject:
        self.create_calls.append(
            {"name": name, "description": description, "config": dict(config or {})}
        )
        project = FakeProject(name, self, config, description)
        self.projects[name] = project
        return project


class FakeStoragePoolManager:
    def __init__(self, client: "FakeClient", pools: dict[str, str]):
        self.client = client
        self.pools = dict(pools)

    def get(self, name: str) -> SimpleNamespace:
        if name not in self.pools:
            raise not_found("storage pool not found")
        return SimpleNamespace(name=name, driver=self.pools[name])

    def all(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name=name) for name in self.pools]


class FakeOperations:
    def __init__(self, client: "FakeClient"):
        self.client = client
        self.waited: list[str] = []
        #: Operations returned by ``get()`` in order — the polled
        #: create path's tests queue percent steps then a terminal
        #: Success (or a Failure carrying ``err``). An empty script
        #: answers Success with no metadata: an already-cached image,
        #: no download progress, no callbacks.
        self.script: list[FakeOperation] = []
        self.got: list[str] = []

    def wait_for_operation(self, operation: str) -> None:
        self.waited.append(operation)

    def get(self, operation: str) -> FakeOperation:
        self.got.append(operation)
        if self.script:
            return self.script.pop(0)
        return FakeOperation("Success")


class FakeApiProject:
    def __init__(self, client: "FakeClient", name: str):
        self._client = client
        self._name = name

    def delete(self, params: dict[str, Any] | None = None) -> FakeResponse:
        self._client.force_deletes.append((self._name, dict(params or {})))
        return FakeResponse(
            {"type": "async", "operation": f"/1.0/operations/{self._name}-force"}
        )


class FakeApiProjects:
    def __init__(self, client: "FakeClient"):
        self._client = client

    def __getitem__(self, name: str) -> FakeApiProject:
        return FakeApiProject(self._client, name)


class FakeApiInstances:
    """``client.api.instances``: the raw ``POST /1.0/instances``
    surface — the progress-reporting create path. Records the posted
    body, creates and registers the instance exactly like the manager
    (so ``instances.get(name)`` finds it afterwards) and answers with
    an async-operation response."""

    def __init__(self, client: "FakeClient"):
        self._client = client

    def post(self, json: dict[str, Any] | None = None,
             target: str | None = None) -> FakeResponse:
        config = dict(json or {})
        self._client.instance_post_calls.append((config, target))
        manager = self._client.instances
        instance = manager.build(config)
        self._client.instances_map[config["name"]] = instance
        manager.created.append(instance)
        number = len(self._client.instance_post_calls)
        return FakeResponse({
            "type": "async",
            "status": "Operation created",
            "status_code": 202,
            "operation": f"/1.0/operations/instance-create-{number}",
            "metadata": None,
        })


class FakeApi:
    def __init__(self, client: "FakeClient"):
        self.projects = FakeApiProjects(client)
        self.instances = FakeApiInstances(client)


class FakeClient:
    """Mimics the pylxd ``Client`` surface used by the wrapper."""

    def __init__(
        self,
        project: str | None = None,
        *,
        pools: dict[str, str] | None = None,
        default_profile_devices: dict[str, Any] | None = None,
        trusted: bool = True,
        create_instance_kwargs: dict[str, Any] | None = None,
    ):
        self.project = project
        self.host_info = {
            "auth": "trusted" if trusted else "untrusted",
            "environment": {"server_version": SERVER_VERSION},
        }
        self.instances_map: dict[str, FakeInstance] = {}
        #: The client's local image store (the global store when the
        #: project has features.images=false — the seeded-image cache
        #: lands here). Images register through ``publish()`` or are
        #: pre-seeded by tests.
        self.images_map: dict[str, FakeImage] = {}
        #: Applied to instances created via the manager (see
        #: FakeInstanceManager.create) — e.g. {"stdout": "noble\n"}.
        self.create_instance_kwargs = dict(create_instance_kwargs or {})
        self.instances = FakeInstanceManager(self)
        self.images = FakeImageManager(self)
        self.profiles = FakeProfileManager(
            self,
            {"default": FakeProfile("default", default_profile_devices)},
        )
        self.projects = FakeProjectManager(self)
        self.storage_pools = FakeStoragePoolManager(
            self, pools if pools is not None else {"default": "dir", "workshop": "zfs"}
        )
        self.operations = FakeOperations(self)
        self.api = FakeApi(self)
        #: The project-scoped events websocket (pylxd's ``Client.events``
        #: surface) — silent by default so existing progress tests see
        #: no events; a test feeds/configures ``client.events_stream``
        #: (``feed()``, ``fail_connect``, ``dead``) before creating.
        self.events_stream = FakeEvents()
        #: The ``event_types`` each ``events()`` call subscribed to.
        self.events_calls: list[set | None] = []
        self.force_deletes: list[tuple[str, dict[str, Any]]] = []
        #: Raw ``POST /1.0/instances`` bodies, as (body, target) — the
        #: progress-reporting create path (see FakeApiInstances).
        self.instance_post_calls: list[tuple[dict[str, Any],
                                             str | None]] = []

    # -- convenience for tests -------------------------------------------

    def events(self, websocket_client: Any = None,
               event_types: Any = None) -> FakeEvents:
        """``client.events()``: the (silent by default) events stream.
        The wrapper subscribes with
        ``event_types={pylxd.EventType.Operation}``; the fake records
        that and hands back the configured ``events_stream``."""
        self.events_calls.append(event_types)
        return self.events_stream

    def add_project(self, name: str) -> FakeProject:
        return self.projects.create(name)

    def add_instance(self, name: str, **kwargs: Any) -> FakeInstance:
        instance = FakeInstance(name, self, **kwargs)
        self.instances_map[name] = instance
        return instance

    def add_image(self, fingerprint: str, **kwargs: Any) -> FakeImage:
        image = FakeImage(fingerprint, self, **kwargs)
        self.images_map[image.fingerprint] = image
        return image

    def default_profile(self) -> FakeProfile:
        return self.profiles.get("default")


def host_client(**kwargs: Any) -> FakeClient:
    """A fake client as ``lxd.connect()`` (no project) would return it.

    Its default profile mirrors this host's default project: root disk on
    the ``default`` (dir) pool, eth0 on the ``lxdbr0`` bridge.
    """
    return FakeClient(
        default_profile_devices={
            "root": {"type": "disk", "path": "/", "pool": "default"},
            "eth0": {"type": "nic", "name": "eth0", "network": "lxdbr0"},
        },
        **kwargs,
    )
