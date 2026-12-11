"""A fake pylxd client for unit-testing :mod:`upgrade_verify.lxd`.

Mimics the pylxd 2.4.x surface the wrapper depends on — including the
warts (mangled snapshot names, delete-requires-stop, async force
deletes) — so the unit suite never talks to LXD. Real pylxd exception
types are raised (with stub responses) so the wrapper's error wrapping
is exercised for real.
"""

from __future__ import annotations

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
    ):
        self.name = name
        self.client = client
        self.calls: list[tuple[Any, ...]] = []
        self._status = status
        #: Mirrors the API's ``instance.type`` ("container"/
        #: "virtual-machine") — the wrapper's type detection reads it.
        self.type = instance_type
        self.fail_snapshot = fail_snapshot
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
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

    def execute(self, commands: Any, environment: Any = None,
                **kwargs: Any) -> FakeExecResult:
        environment = dict(environment or {})
        self.execute_calls.append((tuple(commands), environment))
        if self.exec_results:
            return self.exec_results.pop(0)
        return FakeExecResult(self.exit_code, self.stdout, self.stderr)


class FakeInstanceManager:
    def __init__(self, client: "FakeClient"):
        self.client = client
        self.create_calls: list[tuple[dict[str, Any], bool]] = []
        self.created: list[FakeInstance] = []

    def create(self, config: dict[str, Any], wait: bool = False,
               target: str | None = None) -> FakeInstance:
        self.create_calls.append((dict(config), wait))
        # FakeClient.create_instance_kwargs lets tests configure the
        # exec behaviour of instances created through the manager (e.g.
        # the provision phase's /etc/os-release read).
        kwargs = dict(self.client.create_instance_kwargs)
        if config.get("type"):
            kwargs["instance_type"] = config["type"]
        instance = FakeInstance(config["name"], self.client, **kwargs)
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

    def wait_for_operation(self, operation: str) -> None:
        self.waited.append(operation)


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


class FakeApi:
    def __init__(self, client: "FakeClient"):
        self.projects = FakeApiProjects(client)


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
        #: Applied to instances created via the manager (see
        #: FakeInstanceManager.create) — e.g. {"stdout": "noble\n"}.
        self.create_instance_kwargs = dict(create_instance_kwargs or {})
        self.instances = FakeInstanceManager(self)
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
        self.force_deletes: list[tuple[str, dict[str, Any]]] = []

    # -- convenience for tests -------------------------------------------

    def add_project(self, name: str) -> FakeProject:
        return self.projects.create(name)

    def add_instance(self, name: str, **kwargs: Any) -> FakeInstance:
        instance = FakeInstance(name, self, **kwargs)
        self.instances_map[name] = instance
        return instance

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
