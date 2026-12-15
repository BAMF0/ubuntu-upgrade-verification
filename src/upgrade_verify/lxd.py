"""The pylxd wrapper: the only module that talks to LXD.

All quirks of pylxd 2.4.x and this host's LXD 6.10.3 (proposal §1/§4,
empirically verified) are contained here:

* ``Client(endpoint=<path>, project=P)`` scopes every call to a project;
  reading another project's resources needs a differently-scoped client
  (pylxd clobbers any caller-supplied ``project`` query parameter);
* ``instances.create(wait=True)`` returns a STOPPED instance — callers
  must :func:`start_instance`;
* ``instances.all()`` (recursion 0) returns URL-mangled names
  (``name?project=…``) in every project other than ``default`` —
  :func:`project_instances` uses ``recursion=1`` (dict metadata, clean
  names) instead;
* ``instance.snapshots.all()`` returns names mangled with the project
  query string (``pre?project=…``) — :func:`list_snapshot_names`
  de-mangles;
* ``Instance`` has no ``push_file``; file push is ``files.put``;
* ``instance.delete()`` fails on a running instance —
  :func:`delete_instance` stops first;
* a virtual machine's LXD agent needs ~10–15 s after the start
  operation before exec/files calls work ("LXD VM agent is not
  currently running") — :func:`start_instance` absorbs the wait so
  callers can interact immediately; the files API additionally only
  works on a *running* VM (a stopped VM has no host-side rootfs to
  read, unlike a stopped container);
* a stateless snapshot of a RUNNING VM captures the HOST-side disk
  only: guest writes still in the guest's page cache are missing from
  it — :func:`create_snapshot` flushes the guest (``sync``) first;
* restoring a snapshot on a RUNNING VM leaves it Running-but-agent-
  dead — :func:`restore_snapshot` stops first and brings the VM back
  afterwards, preserving the pre-restore state;
* restoring a snapshot on a copy-on-write pool (zfs) is refused while
  newer snapshots of the same instance exist — the only server-side
  override is the host-shared pool config ``zfs.remove_snapshots``,
  which the tool never touches; the ``restore`` verb offers
  ``--remove-newer-snapshots`` instead (:func:`restore_snapshot`
  wraps the raw failure);
* profile writes are ASYNC operations: ``profile.save(wait=True)`` is
  mandatory, otherwise failures (e.g. an invalid device) pass silently;
* a raw ``?force=1`` project deletion returns an operation that must be
  waited on before the project is actually gone;
* ``Instance.publish()`` refuses a RUNNING instance ("Instance is
  running") — :func:`publish_instance_as_image` stops it first and
  brings it back afterwards (a consistent image needs a quiescent
  rootfs anyway). The publish POST's operation carries the new
  image's ``fingerprint`` in its success metadata (pylxd's
  ``publish(wait=True)`` relies on it). Publishing an UNMODIFIED
  instance whose image is already in the store fails with
  "The image already exists" — the flavour cache's publish is
  best-effort for exactly that reason (the pipeline modifies the
  instance first, so a normal install publishes a new fingerprint);
* the tool project has ``features.images=false``, so published images
  land in the GLOBAL (default-project) image store shared by every
  project, and they survive a tool-project deletion — the
  seeded-image cache aliases
  (:func:`seed_cache_alias`) are what make them ours, and what
  ``clean --cache`` removes. Deleting an image deletes its aliases
  with it (probe-verified on this host's LXD 6.10.3);
* ``instance.execute(stdout_handler=…)`` streams every websocket
  message to the handler and leaves pylxd's OWN buffer empty
  afterwards — and with its default ``decode=True`` it decodes EVERY
  message separately and strictly, so a multi-byte UTF-8 character
  split across two messages raises ``UnicodeDecodeError`` inside
  pylxd's client thread (the buffered path joins the raw bytes and
  decodes once, so only the streaming path can hit it).
  :func:`run_command` therefore passes ``decode=False``, accumulates
  the raw bytes itself — the captured stdout stays byte-identical
  whether or not output is streamed live — and decodes the live
  callback with an incremental UTF-8 decoder;
* creating an instance from a remote image is a task operation whose
  image-download percent travels on the LXD EVENTS WEBSOCKET:
  probe-verified on this host's LXD 6.10.3, the REST-polled operation
  metadata stays ``entity_url``-only for the whole download (119
  polls, zero readings) while ``/1.0/events`` streams
  ``metadata["metadata"]["download_progress"]`` readings shaped
  ``"rootfs: 48% (53.4MB/s)"`` — :func:`create_instance` drains that
  stream synchronously on its existing poll thread
  (:func:`_open_create_events` / :func:`_drain_events`; no extra
  thread) and still polls the operation over REST as the fallback
  for LXDs that do expose the field there, both feeding ONE
  normalize-and-dedup. The stream's first reading is the
  metadata-file stage (``"metadata: 100% (…)"``), which
  :func:`_percent_from_progress` drops — feeding its instant ``100%``
  would pin the pipeline's ≥10-percent-step throttle at 100 and
  swallow every rootfs percent after it. Every events failure — no
  events support, a refused connect, a stream dying mid-download —
  degrades to the pre-events behaviour: no percent lines, no error.

Every function takes an explicit client object, so unit tests inject a
fake (``tests/fake_lxd.py``); :func:`connect` is the only place the real
pylxd ``Client`` is constructed.
"""

from __future__ import annotations

import codecs
import datetime
import re
import select
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

from pylxd import EventType as _PylxdEventType
from pylxd import exceptions as pylxd_exceptions
from pylxd.client import Client as _PylxdClient
from pylxd.models.operation import Operation as _PylxdOperation

from . import config

#: Snapshot names retained per run (proposal §4); taken by increment 6.
SNAPSHOT_PRE_UPGRADE = "pre-upgrade"
SNAPSHOT_POST_UPGRADE = "post-upgrade"

#: Fixed sizing a VM needs to survive a release upgrade (stock VM
#: images ship a ~2.5 GiB root disk and under 1 GiB of RAM — both
#: unusable for an upgrade). Not manifest-configurable in v1.
VM_ROOT_SIZE = "20GiB"
VM_MEMORY = "4GiB"

#: How long to wait for the LXD agent to answer exec after a VM start
#: (probe-verified ~12.6 s on this host; generous headroom for a slow
#: boot — a VM whose agent never comes up fails clearly instead).
AGENT_WAIT_TIMEOUT = 300.0

#: How long to wait for a first boot's cloud-init to finish (growpart
#: grows the root partition to the device size — probe-verified ~60 s).
CLOUD_INIT_WAIT_TIMEOUT = 600.0

#: Poll cadence of the progress-reporting create path (the raw-POST +
#: events-drain + operation-poll variant of
#: ``instances.create(wait=True)``; the per-phase timeout still bounds
#: the whole download).
CREATE_POLL_INTERVAL = 2.0

#: Scratch resources used by the capability probe (project-scoped and
#: self-deleting; an empty instance needs no image download).
PROBE_INSTANCE = "uv-probe"
PROBE_SNAPSHOT = "capability-check"

#: Instance states that must be stopped before deletion.
_ACTIVE_STATES = ("Running", "Frozen")

#: Feature flags for the tool project (proposal §4): share the global
#: image cache, use the host's lxdbr0, keep an isolated default profile.
PROJECT_FEATURES = {
    "features.images": "false",
    "features.networks": "false",
    "features.profiles": "true",
}
PROJECT_DESCRIPTION = "Managed by upgrade-verify; 'upgrade-verify clean' removes it."


class LxdError(Exception):
    """An LXD operation failed (wrapped, with tool-level context)."""


# ---------------------------------------------------------------------------
# Client factory
# ---------------------------------------------------------------------------


def connect(endpoint: str | None = None, project: str | None = None) -> Any:
    """Return a pylxd client for the LXD unix socket, scoped to ``project``.

    ``endpoint`` defaults to :func:`config.resolve_socket` (snap socket
    preferred). Raises :class:`LxdError` — never a raw pylxd exception —
    when no socket exists, the connection fails, or the server does not
    trust this client.
    """
    socket_path = endpoint if endpoint is not None else config.resolve_socket()
    if socket_path is None:
        raise LxdError(
            "no LXD unix socket found (tried "
            f"{config.SNAP_LXD_SOCKET} and {config.DEB_LXD_SOCKET}); "
            "is LXD installed?"
        )
    try:
        client = _PylxdClient(endpoint=socket_path, project=project)
    except pylxd_exceptions.ClientConnectionFailed as exc:
        raise LxdError(f"cannot connect to LXD at {socket_path}: {exc}") from exc
    auth = client.host_info.get("auth")
    if auth != "trusted":
        raise LxdError(
            f"LXD at {socket_path} did not trust this client (auth: {auth!r}); "
            "is your user a member of the 'lxd' group?"
        )
    return client


def server_version(client: Any) -> str:
    """The LXD server version (part of the probe-cache key)."""
    environment = (client.host_info or {}).get("environment", {})
    return str(environment.get("server_version") or "unknown")


# ---------------------------------------------------------------------------
# Host defaults (client must see the *default* project: connect() without
# a project argument)
# ---------------------------------------------------------------------------


def _default_profile_devices(client: Any) -> dict[str, Any]:
    profile = client.profiles.get("default")
    return dict(profile.devices or {})


def host_default_pool(client: Any) -> str:
    """The host's de-facto default pool (proposal §3).

    The root-disk pool of the ``default`` project's ``default`` profile.
    ``client`` must see the default project (``connect()`` without a
    ``project`` argument); pylxd clobbers cross-project query overrides.
    """
    root = _default_profile_devices(client).get("root") or {}
    pool = root.get("pool")
    if not pool:
        raise LxdError(
            "cannot derive the host default storage pool: the default "
            "project's default profile has no root disk device with a "
            "'pool' key; pass --pool or set 'pool' in "
            f"{config.config_file()}"
        )
    return str(pool)


def host_bridge(client: Any) -> str:
    """The host bridge used by the default project's default profile.

    Read from the ``eth0`` device's ``network`` (modern LXD form) or
    ``parent`` (legacy form) key; on this host: ``lxdbr0``.
    """
    eth0 = _default_profile_devices(client).get("eth0") or {}
    bridge = eth0.get("network") or eth0.get("parent")
    if not bridge:
        raise LxdError(
            "cannot derive the host bridge: the default project's default "
            "profile has no eth0 device with a 'network' or 'parent' key"
        )
    return str(bridge)


# ---------------------------------------------------------------------------
# Project lifecycle
# ---------------------------------------------------------------------------


def project_exists(client: Any, project: str) -> bool:
    return bool(client.projects.exists(project))


def ensure_project(client: Any, project: str, pool: str, bridge: str) -> None:
    """Idempotently bootstrap the tool project (proposal §3/§4).

    Creates the project when missing with :data:`PROJECT_FEATURES`, then
    configures the project's (initially empty) ``default`` profile:
    ``root`` disk on ``pool`` and ``eth0`` on the host ``bridge`` (the
    ``network:`` device form — verified working from a
    ``features.networks=false`` project; a bare ``parent:`` form fails
    device validation on this LXD). Does nothing when already correct.
    """
    if not client.projects.exists(project):
        client.projects.create(
            project, config=PROJECT_FEATURES, description=PROJECT_DESCRIPTION
        )
    profile = client.profiles.get("default")
    desired = {
        "root": {"type": "disk", "path": "/", "pool": pool},
        "eth0": {"type": "nic", "name": "eth0", "network": bridge},
    }
    if dict(profile.devices or {}) == desired:
        return
    profile.devices = desired
    # save(wait=True) is mandatory: profile writes are async operations
    # and failures (e.g. invalid devices) are silent otherwise.
    profile.save(wait=True)


def _delete_project_force(client: Any, project: str) -> None:
    """Raw ``?force=1`` project deletion (pylxd has no force support)."""
    try:
        response = client.api.projects[project].delete(params={"force": 1})
        payload = response.json()
        if payload.get("type") == "async":
            client.operations.wait_for_operation(payload["operation"])
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(f"cannot force-delete project '{project}': {exc}") from exc


def delete_project(client: Any, project: str, *, force: bool = False) -> None:
    """Delete the project; ``force`` removes any contents with it.

    Without ``force`` the project must be empty ("Only empty projects can
    be removed"); with ``force`` this maps to ``lxc project delete -f``
    via the raw API (proposal §4).
    """
    if force:
        _delete_project_force(client, project)
        return
    try:
        client.projects.get(project).delete(wait=True)
    except pylxd_exceptions.LXDAPIException as exc:
        if "Only empty projects" in str(exc):
            raise LxdError(
                f"cannot delete project '{project}': it still contains "
                "resources (instances, snapshots or volumes). Remove them "
                "first, or use 'upgrade-verify clean --force' to delete "
                "the project and everything in it."
            ) from exc
        raise LxdError(f"cannot delete project '{project}': {exc}") from exc


# ---------------------------------------------------------------------------
# Snapshot-capability probe (empirical only; proposal §3)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of the snapshot-capability probe for one pool."""

    pool: str
    driver: str | None
    capable: bool
    #: Human description: what was verified, or why it failed.
    detail: str
    #: Served from the (LXD version, pool) cache instead of re-probing.
    cached: bool = False


def pool_driver(client: Any, pool: str) -> str:
    """The driver of a storage pool; :class:`LxdError` if it is missing."""
    try:
        return str(client.storage_pools.get(pool).driver)
    except pylxd_exceptions.NotFound as exc:
        raise LxdError(
            f"storage pool '{pool}' does not exist (see 'lxc storage list')"
        ) from exc
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(f"cannot read storage pool '{pool}': {exc}") from exc


def probe_cache_key(client: Any, pool: str, *, vm: bool = False) -> str:
    """Cache key: per (LXD server version, pool); ``|vm`` for the VM
    variant of the probe (a VM-capable pool is probed separately from
    the container capability — the same pool can pass one and fail the
    other)."""
    key = f"{server_version(client)}|{pool}"
    return f"{key}|vm" if vm else key


def _available_pools(client: Any) -> str:
    """``name(driver)`` comma list for remediation hints; ``""`` on error."""
    try:
        return ", ".join(
            f"{pool.name}({pool_driver(client, pool.name)})"
            for pool in client.storage_pools.all()
        )
    except LxdError:
        return ""


def remediation_message(client: Any, result: ProbeResult) -> str:
    """The actionable "fail clearly" text for an incapable pool (§3)."""
    lines = [
        f"storage pool '{result.pool}' (driver '{result.driver}') cannot "
        f"snapshot/restore: {result.detail}",
        "",
        "Fix: point the tool at a snapshot-capable pool, e.g.",
        "  upgrade-verify run --pool workshop",
        f"or persist it:  echo 'pool = \"workshop\"' >> {config.config_file()}",
    ]
    available = _available_pools(client)
    if available:
        lines.append(f"Available pools: {available}")
    return "\n".join(lines)


def _run_probe(client: Any, pool: str, driver: str, *, vm: bool = False
               ) -> ProbeResult:
    """Empirically snapshot+restore a scratch instance on ``pool``.

    A tiny *empty* instance (``source: {"type": "none"}`` — no image
    download, sub-second even as a VM) with an explicit root disk on
    ``pool``; snapshot it, check the snapshot is listed, restore it,
    then delete it. Any failure or error — including failing to clean
    up the scratch instance — makes the pool incapable.
    """
    body = {
        "name": PROBE_INSTANCE,
        "devices": {"root": {"type": "disk", "path": "/", "pool": pool}},
        "source": {"type": "none"},
    }
    if vm:
        body["type"] = "virtual-machine"
    instance = None
    error: str | None = None
    try:
        instance = client.instances.create(body, wait=True)
        create_snapshot(instance, PROBE_SNAPSHOT)
        if PROBE_SNAPSHOT not in list_snapshot_names(instance):
            raise LxdError(
                f"snapshot '{PROBE_SNAPSHOT}' is not listed after creation"
            )
        restore_snapshot(instance, PROBE_SNAPSHOT)
    except Exception as exc:  # any probe failure is the fail-clearly path
        error = f"{type(exc).__name__}: {exc}"
    if instance is not None:
        try:
            delete_instance(instance)
        except Exception as exc:
            cleanup = f"cleanup of scratch instance failed: {exc}"
            error = f"{error}; {cleanup}" if error else cleanup
    if error:
        return ProbeResult(pool=pool, driver=driver, capable=False, detail=error)
    what = "virtual machine" if vm else "container"
    return ProbeResult(
        pool=pool, driver=driver, capable=True,
        detail=f"snapshot+restore of scratch {what} "
        f"'{PROBE_INSTANCE}' succeeded",
    )


def probe_pool(
    client: Any,
    pool: str,
    *,
    state_path: str | Path | None = None,
    force: bool = False,
    vm: bool = False,
) -> ProbeResult:
    """Probe snapshot capability, cached per (LXD version, pool).

    ``vm`` probes the *virtual-machine* capability instead (empty VM
    scratch instance; cached under the ``|vm`` key). The result is
    persisted in the tool state file so later runs reuse it
    (proposal §3.4). ``force`` re-probes despite a cached entry. A
    probe failure is returned, not raised —
    :func:`check_pool_capability` turns it into the fail-clearly error.
    """
    driver = pool_driver(client, pool)
    path = Path(state_path) if state_path is not None else config.state_file()
    try:
        state = config.read_state(path)
    except config.StateError as exc:
        raise LxdError(f"cannot read the probe cache: {exc}") from exc
    cache = state.setdefault("probe_cache", {})
    key = probe_cache_key(client, pool, vm=vm)
    entry = cache.get(key) if not force else None
    if isinstance(entry, dict) and isinstance(entry.get("capable"), bool):
        return ProbeResult(
            pool=pool,
            driver=entry.get("driver") or driver,
            capable=entry["capable"],
            detail=(
                f"cached probe from {entry.get('probed_at', 'unknown time')}"
                + (f": {entry['error']}" if entry.get("error") else "")
            ),
            cached=True,
        )
    result = _run_probe(client, pool, driver, vm=vm)
    cache[key] = {
        "capable": result.capable,
        "driver": driver,
        "probed_at": datetime.datetime.now(
            datetime.timezone.utc
        ).isoformat(timespec="seconds"),
        **({"error": result.detail} if not result.capable else {}),
    }
    state["probe_cache"] = cache
    try:
        config.write_state(state, path)
    except config.StateError as exc:
        raise LxdError(f"cannot persist the probe cache: {exc}") from exc
    return result


def check_pool_capability(
    client: Any,
    pool: str,
    *,
    state_path: str | Path | None = None,
    vm: bool = False,
) -> ProbeResult:
    """Per-run preflight: cached probe + fail clearly when incapable.

    Returns the (capable) :class:`ProbeResult`; raises
    :class:`LxdError` with the remediation message (proposal §3.3)
    when the pool cannot snapshot/restore. ``vm`` checks the
    virtual-machine capability (VM runs) instead of the container one.
    """
    result = probe_pool(client, pool, state_path=state_path, vm=vm)
    if not result.capable:
        raise LxdError(remediation_message(client, result))
    return result


# ---------------------------------------------------------------------------
# Instance lifecycle, snapshots, exec and file push
# ---------------------------------------------------------------------------


def project_instances(client: Any) -> list[Any]:
    """All instances in the client's project, with clean names.

    (pylxd wart: ``instances.all()`` at recursion 0 returns mangled
    ``name?project=…`` names in non-default projects; ``recursion=1``
    returns dict metadata whose ``name`` is clean.)
    """
    return list(client.instances.all(recursion=1))


def get_instance(client: Any, name: str) -> Any:
    """Fetch one instance of the client's project; :class:`LxdError` if gone."""
    try:
        return client.instances.get(name)
    except pylxd_exceptions.NotFound as exc:
        raise LxdError(
            f"instance '{name}' not found in project "
            f"'{getattr(client, 'project', None) or 'default'}' "
            "(was it deleted?)"
        ) from exc
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(f"cannot fetch instance '{name}': {exc}") from exc


def _is_vm(instance: Any) -> bool:
    """Whether ``instance`` is a virtual machine (pylxd exposes the
    API's ``type``: ``"virtual-machine"``/``"container"``)."""
    return getattr(instance, "type", "container") == "virtual-machine"


def create_instance(
    client: Any,
    name: str,
    source: dict[str, Any],
    *,
    devices: dict[str, Any] | None = None,
    wait: bool = True,
    instance_type: str = "container",
    config: dict[str, str] | None = None,
    on_progress: Callable[[str], None] | None = None,
    should_abort: Callable[[], bool] | None = None,
) -> Any:
    """Create — but do not start — an instance; returns it STOPPED.

    (pylxd wart: ``instances.create(wait=True)`` does not start the
    instance; call :func:`start_instance`.)

    ``instance_type="vm"`` creates a virtual machine: the body gets
    LXD's ``virtual-machine`` type and the fixed VM sizing
    (:data:`VM_MEMORY` as ``limits.memory``; :data:`VM_ROOT_SIZE`
    pinned on the root disk device, which must then be supplied via
    ``devices`` with its ``pool`` — stock VM images are too small to
    survive a release upgrade). A container body is left byte-identical
    to the pre-VM tool: ``type``/``config`` keys are only added when
    asked for.

    ``on_progress`` (download progress) switches to the raw-POST path:
    the instance is created via ``POST /1.0/instances`` and the
    returned operation is then watched TWO ways, both feeding one
    normalize-and-dedup: the LXD events websocket is drained
    synchronously every tick (:func:`_open_create_events` /
    :func:`_drain_events` — probe-verified on this host's LXD 6.10.3,
    the percent travels ONLY there) and the operation is still
    REST-polled every :data:`CREATE_POLL_INTERVAL` (the retained
    fallback for LXDs that expose the field on the operation object).
    Every *changed* normalized percent (``"48%"``) is handed to the
    callback — the pipeline surfaces the image download with it. The
    contract is best-effort: a create with no percent readings
    anywhere (an already-cached image, an LXD that publishes none)
    calls nothing at all — the caller's cue to fall back to a generic
    message — and a ``Failure``/``Cancelled`` operation raises
    :class:`LxdError` carrying the operation's ``err`` (the failure
    semantics ``wait_for_operation`` gives the default path). The
    callback implies ``wait=True`` — the poll ends only at a terminal
    operation status — so ``wait=False`` together with
    ``on_progress`` is rejected (an assert; there is no non-blocking
    progress variant to mean).

    ``should_abort`` (also polled-path only) is checked at the top of
    every poll tick: when it returns True the loop stops PROMPTLY — no
    further events drain, ``operations.get`` call or sleep — with a
    clear :class:`LxdError`. The pipeline passes the phase's cancel event so
    an executor-abandoned worker (a phase timeout, Ctrl-C) does not
    keep polling LXD until the operation ends on its own; the
    stop-MARKER is deliberately NOT wired here (a marker stop lets
    the in-flight create finish and lands at the phase-loop head, per
    the stop increment's spec). ``None`` (the default) keeps the
    loop's behaviour unchanged.

    Without ``on_progress`` the call stays byte-identical to before:
    ``client.instances.create(body, wait=wait)``.
    """
    if instance_type not in ("container", "vm"):
        raise ValueError(
            f"instance_type must be 'container' or 'vm', got "
            f"{instance_type!r}"
        )
    body: dict[str, Any] = {"name": name, "source": source}
    if instance_type == "vm":
        body["type"] = "virtual-machine"
        body["config"] = {"limits.memory": VM_MEMORY, **(config or {})}
        root = dict((devices or {}).get("root") or {})
        root.setdefault("type", "disk")
        root.setdefault("path", "/")
        root["size"] = VM_ROOT_SIZE
        devices = {**(devices or {}), "root": root}
    elif config:
        body["config"] = dict(config)
    if devices is not None:
        body["devices"] = devices
    if on_progress is None:
        return client.instances.create(body, wait=wait)
    assert wait, (
        "on_progress requires wait=True: the polled create returns the "
        "instance only after its create operation reaches a terminal "
        "status (there is no non-blocking progress-reporting variant)"
    )
    return _create_instance_polled(client, name, body, on_progress,
                                   should_abort=should_abort)


def _percent_from_progress(raw: Any) -> str | None:
    """Normalize one ``download_progress`` reading to ``"N%"`` — or None.

    The events-stream readings look like ``"rootfs: 48% (53.4MB/s)"``
    (probe-verified on this host's LXD 6.10.3); an LXD that exposes
    the field on the polled operation hands over the same percent
    (``"48%"``). The FIRST percent figure is the normalized value in
    either shape. Readings without one — notably the byte-count form
    (``"45.7MB/45.7MB"``) — yield ``None``: no callback, exactly the
    pre-events behaviour. The metadata-file stage reading
    (``"metadata: 100% (…)"`` — LXD fetches the image's metadata
    before the rootfs) is dropped as well: its instant ``100%`` is not
    the image fetch, and feeding it first would pin the pipeline's
    ≥10-percent-step throttle at 100 and swallow every rootfs percent
    after it.
    """
    text = str(raw)
    if text.startswith("metadata:"):
        return None
    match = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    return f"{match.group(1)}%" if match else None


def _open_create_events(client: Any) -> Any:
    """Open the create's Operation-events websocket — or ``None``.

    ``client.events(event_types={EventType.Operation})`` is pylxd's
    synchronous ws4py client (pylxd appends ``?type=operation`` and,
    on a project-scoped client, ``?project=…`` — probe-verified on
    6.10.3 that the project filter does NOT drop the create
    operation's events); ``connect()`` performs the handshake on the
    CALLER's thread — the polled create's own poll thread, so no new
    thread is spawned. Any failure — a client without events support,
    a refused connection, a broken handshake — returns ``None`` and
    the create degrades to the REST-only poll: best-effort, never an
    error.
    """
    try:
        ws = client.events(event_types={_PylxdEventType.Operation})
        ws.connect()
        return ws
    except Exception:
        return None


def _drain_events(ws: Any, operation_id: str) -> list[str]:
    """Pop the pending Operation events off ``ws`` for the create
    ``operation_id`` — their normalized percents, in arrival order.

    Called once per poll tick, BEFORE the REST poll. Every ``once()``
    is guarded by a zero-timeout ``select`` on ``ws.sock`` (the
    websocket's socket is BLOCKING; an unguarded read would hang the
    tick) and surfaces pylxd's queued ``.messages``; the drain keeps
    going while bytes are readable and stops when none are. A
    ``False`` from ``once()`` — the stream died, or the socket was
    terminated — ends the drain quietly: the percents collected so far
    stay reported and later ticks simply see an empty stream, i.e.
    exactly the pre-events behaviour from there on. Events for OTHER
    operations (a concurrent LXD task) and non-dict messages are
    ignored; a ``download_progress`` reading is normalized by
    :func:`_percent_from_progress` (``None`` → no callback).
    """
    percents: list[str] = []
    while True:
        try:
            readable, _, _ = select.select([ws.sock], [], [], 0)
            if not readable:
                return percents
            if not ws.once():
                return percents
        except Exception:
            return percents
        messages = getattr(ws, "messages", None)
        while messages:
            message = messages.pop(0)
            if not isinstance(message, dict):
                continue
            meta = message.get("metadata")
            if not isinstance(meta, dict) or meta.get("id") != operation_id:
                continue
            inner = meta.get("metadata")
            if not isinstance(inner, dict):
                continue
            progress = inner.get("download_progress")
            if not progress:
                continue
            percent = _percent_from_progress(progress)
            if percent is not None:
                percents.append(percent)


def _create_instance_polled(
    client: Any,
    name: str,
    body: dict[str, Any],
    on_progress: Callable[[str], None],
    *,
    should_abort: Callable[[], bool] | None = None,
) -> Any:
    """Create an instance by raw ``POST /1.0/instances`` + poll the
    operation — :func:`create_instance` with ``on_progress``.

    ``instances.create(wait=True)`` is one blocking call with no
    progress visibility; the raw request (the same idiom as
    :func:`_delete_project_force`) returns the create *operation*
    right away. Its image-download percent is then read from TWO
    feeds, both feeding one shared normalize-and-dedup: (1) the LXD
    events websocket opened by :func:`_open_create_events` and drained
    at every tick's head (:func:`_drain_events`; probe-verified on
    this host's LXD 6.10.3 — the readings like ``"rootfs: 48%
    (53.4MB/s)"`` travel ONLY there, the polled metadata stays
    ``entity_url``-only) and (2) the retained ``operations.get`` REST
    poll of the operation's ``metadata["download_progress"]``, which
    works wherever LXD does expose that field. Every CHANGED
    normalized reading (``"48%"``) is handed to ``on_progress``; the
    caller throttles. Both feeds are optional: a create with no
    readings anywhere (an already-cached image) never calls back,
    which is the caller's graceful fallback, not an error. Like
    ``wait=True`` the poll is bounded only by the phase timeout (the
    executor abandons an overrunning worker) — except that
    ``should_abort``, checked at the top of each tick BEFORE anything
    else (the events drain included), lets an abandoned worker stop
    polling promptly instead of lingering until the operation ends on
    its own. The websocket is closed in a ``finally`` best-effort
    (``terminate()`` raises on a second call in ws4py, hence the
    guard).
    """
    try:
        response = client.api.instances.post(json=body)
        payload = response.json()
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(f"cannot create instance '{name}': {exc}") from exc
    operation_url = payload.get("operation")
    if payload.get("type") != "async" or not operation_url:
        # Defensive: instance creation is an async operation on every
        # LXD this tool targets; anything else means the POST answered
        # with the instance already in place.
        return get_instance(client, name)
    operation_id = _PylxdOperation.extract_operation_id(operation_url)
    ws = _open_create_events(client)
    last_progress: str | None = None
    try:
        while True:
            if should_abort is not None and should_abort():
                raise LxdError(
                    f"cannot create instance '{name}': provision aborted "
                    "(the caller cancelled the wait)"
                )
            if ws is not None:
                for percent in _drain_events(ws, operation_id):
                    if percent != last_progress:
                        last_progress = percent
                        on_progress(percent)
            try:
                operation = client.operations.get(operation_url)
            except pylxd_exceptions.LXDAPIException as exc:
                raise LxdError(
                    f"cannot create instance '{name}': reading its create "
                    f"operation failed: {exc}"
                ) from exc
            status = str(getattr(operation, "status", "") or "")
            if status == "Success":
                return get_instance(client, name)
            if status in ("Failure", "Cancelled"):
                err = str(getattr(operation, "err", "") or "unknown error")
                raise LxdError(
                    f"cannot create instance '{name}': the create operation "
                    f"failed: {err}"
                )
            metadata = getattr(operation, "metadata", None) or {}
            progress = metadata.get("download_progress")
            if progress:
                percent = _percent_from_progress(progress)
                if percent is not None and percent != last_progress:
                    last_progress = percent
                    on_progress(percent)
            time.sleep(CREATE_POLL_INTERVAL)
    finally:
        if ws is not None:
            try:
                ws.terminate()  # a second terminate() raises in ws4py
            except Exception:
                pass  # best-effort close of a best-effort stream


def wait_agent_ready(instance: Any, timeout: float, poll: float = 2.0) -> None:
    """Wait until a VM's LXD agent answers exec (there is no API for
    this — the only signal is that ``execute(["echo", "ok"])`` starts
    succeeding, probe-verified ~12.6 s after a start).

    Raises :class:`LxdError` when the agent has not answered by
    ``timeout`` seconds; exec errors while the VM is still booting are
    tolerated (they ARE the not-ready signal).
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            result = run_command(instance, ["echo", "ok"])
        except Exception:
            result = None
        if result is not None and result.exit_code == 0:
            return
        if time.monotonic() >= deadline:
            raise LxdError(
                f"the LXD agent in virtual machine '{instance.name}' did "
                f"not become reachable within {int(timeout)}s (last exec "
                "attempt failed) — the VM may be broken or still booting"
            )
        time.sleep(poll)


def _cloud_init_status(instance: Any) -> str | None:
    """The guest's cloud-init status line (``status: done|running|…``),
    or ``None`` when it cannot be read yet.

    The EXIT CODE cannot be used: this host's cloud-init exits 0 even
    while ``status: running`` (probe-verified) — the value must be
    parsed from stdout.
    """
    try:
        result = run_command(instance, ["cloud-init", "status"])
    except Exception:
        return None
    match = re.search(r"^status:\s*(\S+)", result.stdout, flags=re.MULTILINE)
    return match.group(1) if match else None


def wait_cloud_init(instance: Any, timeout: float, poll: float = 2.0) -> None:
    """Wait until a VM's first-boot cloud-init has finished.

    First boot runs growpart, which grows the root partition to the
    root device's pinned :data:`VM_ROOT_SIZE` (~60 s observed) — the
    upgrade needs that space, so provisioning waits. ``status: error``
    fails immediately (a broken cloud-init will not heal by waiting);
    anything else polls until ``timeout``.
    """
    deadline = time.monotonic() + timeout
    observed: str | None = None
    while True:
        observed = _cloud_init_status(instance)
        if observed == "done":
            return
        if observed == "error":
            raise LxdError(
                f"cloud-init reported 'status: error' in virtual machine "
                f"'{instance.name}' — the first boot did not complete "
                "cleanly (root disk growing may not have happened)"
            )
        if time.monotonic() >= deadline:
            raise LxdError(
                f"cloud-init in virtual machine '{instance.name}' did not "
                f"finish within {int(timeout)}s (last observed status: "
                f"{observed or 'unreachable'})"
            )
        time.sleep(poll)


def start_instance(instance: Any, *, agent_timeout: float = AGENT_WAIT_TIMEOUT
                  ) -> None:
    """Start an instance and wait until the tool can actually use it.

    A VM's agent only starts answering exec/files calls ~10–15 s after
    the start operation completes (every caller in this tool interacts
    with the instance immediately after a start — the reboot emulation's
    ``/run`` check, the post-restore subject launch —), so the wait is
    absorbed here and callers stay type-agnostic. Containers need no
    wait: exec works the moment the start returns.
    """
    instance.start(wait=True)
    if _is_vm(instance):
        wait_agent_ready(instance, agent_timeout)


def stop_instance(instance: Any) -> None:
    instance.stop(wait=True)


def instance_status(instance: Any) -> str:
    """Current status string (``Running``/``Stopped``/…)."""
    return str(instance.state().status)


def delete_instance(instance: Any) -> None:
    """Delete an instance, stopping it first if running (pylxd wart #5)."""
    if instance_status(instance) in _ACTIVE_STATES:
        stop_instance(instance)
    instance.delete(wait=True)


def create_snapshot(instance: Any, name: str, *, wait: bool = True) -> None:
    """Create a stateless snapshot (proposal §4) — VM-aware.

    A VM snapshot captures the *host-side* disk state: guest writes
    still sitting in the guest's page cache are not in it
    (probe-verified — a file written seconds before the snapshot
    restored with an empty/stale body, which exec reports as "exec
    format error"). A running VM is therefore flushed first: the
    guest's ``sync`` issues virtio FLUSH requests, which QEMU turns
    into host-side fsyncs, so the snapshot contains everything the
    guest has written. Best-effort — a sync that cannot run (e.g. the
    empty stopped scratch VM of the capability probe) proceeds without
    it. Containers need no flush: their writes land on the host
    filesystem directly.
    """
    if _is_vm(instance):
        try:
            run_command(instance, ["sync"])
        except Exception:
            pass  # agent down / VM stopped: snapshot anyway
    instance.snapshots.create(name, stateful=False, wait=wait)


def restore_snapshot(instance: Any, name: str, *, wait: bool = True) -> None:
    """Restore a snapshot (proposal §4), type-aware.

    A container restore is passed straight through: LXD keeps a running
    container Running (internally restarting it, which wipes ``/run``).
    Restoring a RUNNING VM, however, "succeeds" but leaves the guest
    Running-but-agent-dead (probe-verified) — so for VMs the restore
    is wrapped in the recoverable recipe **stop → restore → start →
    agent-wait**, preserving the pre-restore state: a running VM comes
    back booted and agent-alive, a stopped VM is only restored. Callers
    (the retry path, the ``restore`` verb, the capability probe) need
    no type branching.

    The raw LXD failure is wrapped in :class:`LxdError` — notably the
    copy-on-write pools' refusal to roll back past a newer snapshot
    ("…cannot be restored due to subsequent snapshot(s)…"), which the
    ``restore`` verb turns into an actionable error (the server-side
    override is the host-shared pool config ``zfs.remove_snapshots``,
    which the tool never touches).
    """
    if not _is_vm(instance):
        try:
            instance.restore_snapshot(name, wait=wait)
        except pylxd_exceptions.LXDAPIException as exc:
            raise LxdError(
                f"cannot restore snapshot '{name}' on instance "
                f"'{instance.name}': {exc}"
            ) from exc
        return

    # VM recipe: restore on the stopped VM (a clean stop also flushes
    # the guest's page cache first), then bring back what was running.
    was_running = False
    try:
        was_running = instance_status(instance) == "Running"
    except Exception as exc:
        raise LxdError(
            f"cannot read the state of virtual machine '{instance.name}' "
            f"before restoring snapshot '{name}': {exc}"
        ) from exc
    if was_running:
        stop_instance(instance)
    try:
        instance.restore_snapshot(name, wait=wait)
    except pylxd_exceptions.LXDAPIException as exc:
        if was_running:  # best effort: leave the VM as it was found
            try:
                start_instance(instance)
            except Exception:
                pass
        raise LxdError(
            f"cannot restore snapshot '{name}' on virtual machine "
            f"'{instance.name}': {exc}"
        ) from exc
    if was_running:
        start_instance(instance)  # start + agent-wait (VM-aware)


def delete_snapshot(instance: Any, name: str, *, wait: bool = True) -> None:
    """Delete one of ``instance``'s snapshots; :class:`LxdError` when
    it is missing or the deletion fails."""
    try:
        instance.snapshots.get(name).delete(wait=wait)
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(
            f"cannot delete snapshot '{name}' of instance "
            f"'{instance.name}': {exc}"
        ) from exc


def list_snapshot_names(instance: Any) -> list[str]:
    """Snapshot names, de-mangled (pylxd wart #2).

    ``snapshots.all()`` returns names like ``pre?project=tool-project``;
    the query string (and any instance-name prefix) are stripped.
    """
    return [
        str(snapshot.name).split("?")[0].split("/")[-1]
        for snapshot in instance.snapshots.all()
    ]


@dataclass(frozen=True)
class CommandResult:
    """Captured output of one command run inside an instance."""

    exit_code: int
    stdout: str
    stderr: str


def _as_text(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else str(value)


def run_command(
    instance: Any,
    argv: Sequence[str],
    *,
    environment: dict[str, str] | None = None,
    on_output: Callable[[str], None] | None = None,
) -> CommandResult:
    """Run ``argv`` inside the instance as root; capture exit code/output.

    ``on_output``, when given, receives each stdout chunk live as TEXT
    (pylxd's ``stdout_handler`` — chunks, not lines: the caller
    buffers/re-throttles). The raw bytes are ALSO accumulated here:
    once a handler is installed, pylxd's own buffer stays empty (see
    the module warts list), so this accumulation is what keeps
    :attr:`CommandResult.stdout` — and every phase's log capture —
    byte-identical to a plain buffered run, which decodes the joined
    output exactly once. The handler is installed with
    ``decode=False``: pylxd's default decodes EVERY websocket message
    separately and strictly, which would raise ``UnicodeDecodeError``
    inside its client thread whenever a multi-byte UTF-8 character
    straddles two messages (e.g. localized apt output) — the live
    callback instead decodes through an INCREMENTAL UTF-8 decoder
    (``errors="replace"``), which holds a partial character until its
    continuation bytes arrive instead of raising; once the command
    ends the decoder is FLUSHED, so a stream stopping mid multi-byte
    character still reaches the callback (as a replacement
    character). The final stdout is decoded once from the accumulated
    raw bytes, exactly like the buffered path. stderr is never
    streamed; it stays buffered either way.

    An exception raised BY the handler tears the exec session down:
    the ws4py manager thread catches it and closes the websocket, LXD
    then ends the command server-side (its output pipe has no reader
    left, so the next write fails), and the run's main thread —
    blocked waiting for the exec operation — unblocks with whatever
    partial output was accumulated. The flavour phase's stop
    checkpoint relies on exactly that to interrupt its unbounded seed
    install.
    """
    if on_output is None:
        result = instance.execute(list(argv),
                                 environment=dict(environment or {}))
        return CommandResult(
            exit_code=int(result.exit_code),
            stdout=_as_text(result.stdout),
            stderr=_as_text(result.stderr),
        )
    raw_chunks: list[bytes] = []
    decoder = codecs.getincrementaldecoder("utf-8")("replace")

    def stdout_handler(chunk: Any) -> None:
        data = chunk.encode("utf-8") if isinstance(chunk, str) \
            else bytes(chunk)
        raw_chunks.append(data)
        on_output(decoder.decode(data))

    result = instance.execute(list(argv), environment=dict(environment or {}),
                             decode=False, stdout_handler=stdout_handler)
    # The last websocket message may end inside a multi-byte
    # character: flush the incremental decoder so the live callback
    # also receives the trailing (replacement) text.
    tail = decoder.decode(b"", final=True)
    if tail:
        on_output(tail)
    return CommandResult(
        exit_code=int(result.exit_code),
        stdout=b"".join(raw_chunks).decode("utf-8", errors="replace"),
        stderr=_as_text(result.stderr),
    )


def push_file(instance: Any, path: str, data: bytes | str) -> None:
    """Push one file into the instance (pylxd wart #3: ``files.put``)."""
    instance.files.put(path, data)


def pull_file(instance: Any, path: str) -> bytes | None:
    """Read one file from the instance; ``None`` when it does not exist.

    Uses the LXD files API, which reads the container's rootfs from the
    host side — probe-verified to work on STOPPED instances too, which
    is exactly what the upgrade attempt's post-mortem log archive needs
    (``/var/log/dist-upgrade`` survives a container stop; an exec-based
    read would not be possible at all).
    """
    try:
        return instance.files.get(path)
    except pylxd_exceptions.NotFound:
        return None


# ---------------------------------------------------------------------------
# Local images: the seeded-image cache (spec F)
# ---------------------------------------------------------------------------

#: Alias prefix of every seeded-image cache entry (spec F). The cache
#: holds instances that finished the flavour phase's seed install,
#: published as local images so a later run with the same
#: ``(base image, flavour)`` can provision straight from them and skip
#: the install. The alias encodes the full cache key (see
#: :func:`seed_cache_alias`), and it is what marks an image as ours:
#: the tool project shares the global image store
#: (``features.images=false``), so ``clean`` scopes its cache removal
#: by this prefix.
SEED_CACHE_ALIAS_PREFIX = "uv-seed"

#: Description recorded on every cache alias — mirrors
#: :data:`PROJECT_DESCRIPTION`: the removal escape hatch is named
#: where the resource is described.
SEED_CACHE_DESCRIPTION = (
    "upgrade-verify seeded-image cache; 'upgrade-verify clean --cache' "
    "removes it."
)


def seed_cache_alias(
    flavor: str, base_fingerprint: str, *, vm: bool = False
) -> str:
    """The cache alias for one ``(base image, flavour, type)`` key.

    ``<prefix>-<container|vm>-<flavor>-<base fingerprint>``: the
    base image's FINGERPRINT is the invalidation key (spec F — a
    base-image update resolves to a new fingerprint, so the alias
    misses and the seed installs again), the instance type keeps
    container and VM images apart (spec F: VM mode caches a seeded VM
    image too), and the flavour id is validated path-safe at manifest
    load. LXD accepts the combined length (~97 chars for a full
    sha256 fingerprint; probe-verified on this host's LXD 6.10.3).
    """
    kind = "vm" if vm else "container"
    return f"{SEED_CACHE_ALIAS_PREFIX}-{kind}-{flavor}-{base_fingerprint}"


def instance_image_fingerprint(instance: Any) -> str | None:
    """The fingerprint of the image the instance was created from, or
    ``None`` when LXD did not record one.

    LXD writes it into the instance config as ``volatile.base_image``
    at create time — probe-verified present on instances created from
    a local or remote image, stopped or running. For an instance
    created from a CACHE image this is the cached image's
    fingerprint, so callers wanting the BASE image's fingerprint must
    read it before replacing the instance.
    """
    config = getattr(instance, "config", None) or {}
    fingerprint = config.get("volatile.base_image")
    return str(fingerprint) if fingerprint else None


def get_image_by_alias(client: Any, alias: str) -> Any | None:
    """The local image behind ``alias``; ``None`` when there is none.

    pylxd's ``images.get_by_alias`` raises ``NotFound`` for a missing
    alias — the cache MISS is a normal, expected outcome, not an
    error. Any other API failure is wrapped in :class:`LxdError`.
    """
    try:
        return client.images.get_by_alias(alias)
    except pylxd_exceptions.NotFound:
        return None
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(f"cannot look up image alias '{alias}': {exc}") from exc


def seed_cache_images(client: Any) -> list[Any]:
    """Every cached seeded image (the alias prefix is the mark).

    Listed through the client's image store — which, with the tool
    project's ``features.images=false``, is the global store: the
    cache is visible regardless of which project scoped the client.
    """
    images: list[Any] = []
    for image in client.images.all():
        aliases = getattr(image, "aliases", None) or []
        if any(str(alias.get("name", "")).startswith(
                SEED_CACHE_ALIAS_PREFIX) for alias in aliases):
            images.append(image)
    return images


def delete_image(image: Any) -> None:
    """Delete a local image; its aliases go with it (probe-verified)."""
    try:
        image.delete(wait=True)
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(
            f"cannot delete image '{image.fingerprint}': {exc}"
        ) from exc


def publish_instance_as_image(
    instance: Any, alias: str, *, description: str = SEED_CACHE_DESCRIPTION
) -> Any:
    """Publish the instance as a local image carrying ``alias``.

    LXD refuses to publish a running instance ("Instance is running"),
    so a running instance is stopped first and started again after the
    publish (``start_instance`` absorbs the VM agent wait); a stopped
    instance is published as found. The published image gets
    ``alias`` so the cache lookup can find it. Returns the new image.

    Any API failure is wrapped in :class:`LxdError` — raised AFTER the
    instance was brought back to its previous state, so the caller's
    best-effort handling never leaves a stopped instance behind.
    """
    was_running = False
    try:
        was_running = instance_status(instance) in _ACTIVE_STATES
    except pylxd_exceptions.LXDAPIException as exc:
        raise LxdError(
            f"cannot read the state of instance '{instance.name}' before "
            f"publishing it as an image: {exc}"
        ) from exc
    if was_running:
        stop_instance(instance)
    try:
        try:
            image = instance.publish(wait=True, public=False)
            image.add_alias(alias, description)
        except pylxd_exceptions.LXDAPIException as exc:
            raise LxdError(
                f"cannot publish instance '{instance.name}' as an image "
                f"with alias '{alias}': {exc}"
            ) from exc
    finally:
        if was_running:
            start_instance(instance)
    return image
