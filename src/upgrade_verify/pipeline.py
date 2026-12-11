"""The pipeline executor: fixed phase order, per-phase timeouts, run state.

The 14-phase order and the per-phase timeouts are plan data
(:func:`upgrade_verify.manifest.phase_definitions`); this module runs
them. Behaviour is attached per phase id in :data:`_BEHAVIOURS` — a
phase without an entry is *not implemented* and stops the run cleanly
with verdict ``aborted`` (upgrade-verify is built incrementally):

* increment 4: the executor + ``provision`` (REAL: it creates, starts
  and inspects a container via :mod:`upgrade_verify.lxd`);
* increment 5 (this module): the hooks runner (all three hook phases —
  generic), ``preconditions`` (flavour seed → deb822 sources →
  packages), ``baseline`` (apt update + unattended full-upgrade) and
  reboot emulation (stop/start; registered for both reboot phases since
  it is one generic behaviour);
* increment 6: snapshots, upgrade (emitting ``substep`` events — see
  :mod:`upgrade_verify.checklist` for the rendering extension point);
* increment 7: health probe, checks, verdict/result.json.

On every phase transition the executor appends an ``events.jsonl`` line
and atomically rewrites ``state.json`` (see :mod:`upgrade_verify.state`),
so any other process can follow the run live. Phase statuses:
``pending`` → ``running`` → ``done`` | ``failed``, with all remaining
phases marked ``skipped`` when the run stops early.

Per-phase timeouts are enforced by running each phase callable in a
worker thread and joining with a deadline: a phase that overruns is
failed with a timeout error. The (daemon) worker is signalled through
:attr:`PhaseContext.cancel_event`; phase callables that poll should
observe it — later increments' poll loops are written to be cooperative
and deadline-bounded anyway, so the thread join is the safety net, not
the primary mechanism.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import manifest as manifest_module
from . import sources as sources_module
from . import state as state_module
from .manifest import Manifest

# -- phase statuses (fixed vocabulary; state.json records these) ----------
PHASE_PENDING = "pending"
PHASE_RUNNING = "running"
PHASE_DONE = "done"
PHASE_FAILED = "failed"
PHASE_SKIPPED = "skipped"
PHASE_STATUSES = (PHASE_PENDING, PHASE_RUNNING, PHASE_DONE, PHASE_FAILED,
                  PHASE_SKIPPED)

# -- run verdicts (proposal §5: pass | fail | no_upgrade | aborted) --------
#: All enabled checks and assertions passed (reached from increment 7).
VERDICT_PASS = "pass"
#: A phase failed (including by timeout).
VERDICT_FAIL = "fail"
#: The run stopped before a phase that is not implemented yet.
VERDICT_ABORTED = "aborted"
#: The subject reported there is nothing to upgrade (increment 6).
VERDICT_NO_UPGRADE = "no_upgrade"

#: Error recorded for a phase whose behaviour has not landed yet.
NOT_IMPLEMENTED_MESSAGE = (
    "phase not implemented yet — upgrade-verify is built incrementally; "
    "the behaviour for this phase arrives with a later increment"
)


class PhaseError(Exception):
    """A phase callable raises this to fail its phase with a clean,
    user-facing message (any other exception also fails the phase; its
    ``str()`` is recorded)."""


@dataclass(frozen=True)
class PhaseSpec:
    """One executable phase: plan data plus its behaviour (or lack of one).

    ``run`` is ``None`` for phases whose behaviour is not implemented
    yet; the executor stops the run cleanly at the first of them.
    """

    id: str
    title: str
    #: Seconds; ``None`` disables the per-phase timeout.
    timeout: int | None
    run: Callable[["PhaseContext"], None] | None = None


@dataclass
class PhaseContext:
    """What a phase callable may touch: LXD client, plan values, run state.

    Run-level state mutations go through :meth:`update_state` (persists
    ``state.json`` immediately, so watchers see the instance name etc.);
    human-readable progress lines go through :meth:`log` (appends an
    ``events.jsonl`` line and hands it to the live printer).
    """

    #: Project-scoped pylxd client (from :func:`upgrade_verify.lxd.connect`).
    client: Any
    #: The resolved LXD project and storage pool for this run.
    project: str
    pool: str
    #: The validated manifest and its parsed image reference.
    manifest: Manifest
    image: Any
    run_id: str
    #: Run storage (state.json / events.jsonl / logs).
    store: state_module.RunStore
    #: The live run-state dict (executor-owned; mutate via update_state).
    state: dict[str, Any]
    #: Live-printer callback (set by the executor).
    emit: Callable[[dict[str, Any]], None] | None = None
    #: Set when the phase's worker thread was abandoned after a timeout;
    #: long-running callables should poll it.
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def notify(self, event: dict[str, Any]) -> None:
        """Append ``event`` to events.jsonl and hand it to the printer."""
        self.store.append_event(event)
        if self.emit is not None:
            self.emit(event)

    def log(self, message: str, *, level: str = "info") -> None:
        """Record a human-readable progress line as a ``log`` event."""
        self.notify({
            "ts": state_module.now_iso(),
            "type": "log",
            "level": level,
            "msg": message,
        })

    def update_state(self, **fields: Any) -> None:
        """Update run-level state fields and persist state.json at once."""
        self.state.update(fields)
        self.store.write_state(self.state)


# ---------------------------------------------------------------------------
# Phase behaviour registry (later increments add entries here)
# ---------------------------------------------------------------------------


def _phase_provision(ctx: PhaseContext) -> None:
    """Create and start the run's container; read its base codename.

    The instance gets a unique per-run name (recorded in state.json
    immediately, before the container exists, so a crash can be traced)
    and inherits the project's ``default`` profile — root disk on the
    resolved pool, eth0 on the host bridge (configured at bootstrap).
    The base codename is read from the container's ``/etc/os-release``
    (authoritative — it also confirms the image alias derivation).
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    name = f"uv-{uuid.uuid4().hex[:10]}"
    source = {
        "type": "image",
        "protocol": "simplestreams",
        "server": ctx.image.server,
        "alias": ctx.image.alias,
    }
    ctx.update_state(instance=name)
    ctx.log(f"creating container '{name}' from '{ctx.manifest.image}' "
            f"on pool '{ctx.pool}'")
    instance = lxd.create_instance(ctx.client, name, source)
    ctx.log(f"container '{name}' created — starting")
    lxd.start_instance(instance)
    ctx.log(f"container '{name}' is running — reading /etc/os-release")
    result = lxd.run_command(
        instance,
        ["sh", "-c", '. /etc/os-release && echo "${VERSION_CODENAME}"'],
    )
    codename = result.stdout.strip()
    if result.exit_code != 0 or not codename:
        raise PhaseError(
            f"cannot read the base codename from /etc/os-release in "
            f"container '{name}' (exit code {result.exit_code})"
        )
    ctx.update_state(base_codename=codename)
    ctx.log(f"base codename: {codename}")


# ---------------------------------------------------------------------------
# Shared phase helpers (container access, captured command logs)
# ---------------------------------------------------------------------------


def _require_instance(ctx: PhaseContext) -> Any:
    """The run's container (from the run state); :class:`PhaseError` when
    it was never provisioned or has disappeared from the project."""
    from . import lxd  # lazy: keep this module importable without pylxd

    name = ctx.state.get("instance")
    if not name:
        raise PhaseError(
            "no container was provisioned for this run — cannot execute "
            "this phase"
        )
    try:
        return lxd.get_instance(ctx.client, name)
    except lxd.LxdError as exc:
        raise PhaseError(str(exc)) from exc


def _format_command_log(
    argv: list[str], env: dict[str, str] | None, result: Any
) -> str:
    """One captured command as a log-file section (command, env, exit
    code, stdout, stderr)."""
    lines = [f"$ {' '.join(argv)}"]
    if env:
        lines.append("env: " + " ".join(f"{key}={value}"
                                        for key, value in sorted(env.items())))
    lines.append(f"exit code: {result.exit_code}")
    lines.append("--- stdout ---")
    lines.append(result.stdout.rstrip() or "(no output)")
    lines.append("--- stderr ---")
    lines.append(result.stderr.rstrip() or "(no output)")
    return "\n".join(lines) + "\n\n"


def _run_logged(
    ctx: PhaseContext,
    instance: Any,
    argv: list[str],
    *,
    env: dict[str, str] | None = None,
    log_name: str,
    fail_message: str,
) -> Any:
    """Run ``argv`` in the container, append the capture to the run's
    ``logs/<log_name>`` and fail the phase on a non-zero exit code
    (pointing the error message at the log file)."""
    from . import lxd

    result = lxd.run_command(instance, argv, environment=env)
    ctx.store.write_log(log_name, _format_command_log(argv, env, result),
                        append=True)
    if result.exit_code != 0:
        raise PhaseError(
            f"{fail_message} with exit code {result.exit_code} "
            f"(output in logs/{log_name})"
        )
    return result


# ---------------------------------------------------------------------------
# Hooks runner (generic: after_provision / after_baseline / after_upgrade)
# ---------------------------------------------------------------------------


def _make_hook_phase(phase: str) -> Callable[[PhaseContext], None]:
    """Build the behaviour for one hook phase.

    Each hook command runs inside the container as root via
    ``sh -c``; its exit code and output are captured to
    ``logs/hooks/<phase>.<n>.log``. An empty command list finishes the
    phase immediately; a non-zero hook exit code fails the phase with
    an error that names the failing hook.
    """

    def _run_hooks(ctx: PhaseContext) -> None:
        from . import lxd  # lazy: keep this module importable without pylxd

        commands = list(getattr(ctx.manifest.hooks, phase))
        if not commands:
            ctx.log(f"no '{phase}' hooks configured — nothing to run")
            return
        instance = _require_instance(ctx)
        ctx.log(f"running {len(commands)} '{phase}' hook(s)")
        for number, command in enumerate(commands, start=1):
            argv = ["sh", "-c", command]
            result = lxd.run_command(instance, argv)
            log_name = f"hooks/{phase}.{number}.log"
            ctx.store.write_log(
                log_name, _format_command_log(argv, None, result))
            ctx.log(f"'{phase}' hook {number}/{len(commands)}: "
                    f"exit code {result.exit_code}")
            if result.exit_code != 0:
                raise PhaseError(
                    f"'{phase}' hook {number}/{len(commands)} "
                    f"({command!r}) failed with exit code "
                    f"{result.exit_code} (output in logs/{log_name})"
                )
        ctx.log(f"'{phase}' hooks completed")

    return _run_hooks


# ---------------------------------------------------------------------------
# Preconditions: flavour seed → sources → packages
# ---------------------------------------------------------------------------

#: Built-in flavour → seed metapackage mapping (a small table, per the
#: spec overridable). Short profile ids map to their ``-desktop`` seed;
#: an id the table does not know is used as the seed package name
#: verbatim (``flavor: my-seed`` installs ``my-seed``) — that is the
#: override path for flavours the table does not cover.
FLAVOR_SEEDS: dict[str, str] = {
    "ubuntu-desktop": "ubuntu-desktop",
    "ubuntu-server": "ubuntu-server",
    "kubuntu": "kubuntu-desktop",
    "kubuntu-desktop": "kubuntu-desktop",
    "xubuntu": "xubuntu-desktop",
    "xubuntu-desktop": "xubuntu-desktop",
    "lubuntu": "lubuntu-desktop",
    "lubuntu-desktop": "lubuntu-desktop",
    "ubuntu-mate": "ubuntu-mate-desktop",
    "ubuntu-mate-desktop": "ubuntu-mate-desktop",
    "ubuntu-budgie": "ubuntu-budgie-desktop",
    "ubuntu-budgie-desktop": "ubuntu-budgie-desktop",
    "ubuntu-studio": "ubuntustudio-desktop",
    "ubuntustudio-desktop": "ubuntustudio-desktop",
    "ubuntu-unity": "ubuntu-unity-desktop",
    "ubuntu-unity-desktop": "ubuntu-unity-desktop",
    "ubuntukylin": "ubuntukylin-desktop",
    "ubuntucinnamon": "ubuntucinnamon-desktop",
}


def flavour_seed(flavor: str,
                 overrides: dict[str, str] | None = None) -> str:
    """Resolve a flavour id to its seed metapackage (see FLAVOR_SEEDS)."""
    mapping = dict(FLAVOR_SEEDS)
    if overrides:
        mapping.update(overrides)
    return mapping.get(flavor, flavor)


def _preconditions_flavour(ctx: PhaseContext, instance: Any) -> None:
    """Install the flavour's seed metapackage (skipped when no flavour)."""
    flavor = ctx.manifest.flavor
    if not flavor:
        return
    seed = flavour_seed(flavor)
    ctx.log(f"flavour '{flavor}': installing seed metapackage '{seed}'")
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    _run_logged(ctx, instance, ["apt-get", "update"], env=env,
                log_name="flavour.log",
                fail_message=f"flavour '{flavor}': apt-get update failed")
    _run_logged(ctx, instance, ["apt-get", "-y", "install", seed], env=env,
                log_name="flavour.log",
                fail_message=f"flavour '{flavor}': installing the seed "
                             f"metapackage '{seed}' failed")
    # recorded for the increment-7 'flavour seed preserved' check
    ctx.update_state(flavor=flavor, flavor_seed=seed)
    ctx.log(f"flavour seed '{seed}' installed")


def _add_ppas(ctx: PhaseContext, instance: Any) -> None:
    """Add the manifest's PPAs via add-apt-repository (inside the
    container; it fetches the signing key). Installs software-properties
    first when the container lacks the tool."""
    ppas = ctx.manifest.sources.ppas
    from . import lxd  # lazy: keep this module importable without pylxd

    probe = lxd.run_command(instance, sources_module.ADD_APT_REPOSITORY_PROBE)
    if probe.exit_code != 0:
        ctx.log("sources: add-apt-repository is missing — installing "
                "software-properties-common")
        env = {"DEBIAN_FRONTEND": "noninteractive"}
        _run_logged(ctx, instance, ["apt-get", "update"], env=env,
                    log_name="sources.log",
                    fail_message="sources: apt-get update failed")
        _run_logged(ctx, instance, sources_module.SOFTWARE_PROPERTIES_INSTALL,
                    env=env, log_name="sources.log",
                    fail_message="sources: installing "
                                 "software-properties-common failed")
    for ppa in ppas:
        ctx.log(f"sources: adding PPA '{ppa}'")
        _run_logged(ctx, instance, sources_module.ppa_argv(ppa),
                    log_name="sources.log",
                    fail_message=f"sources: adding PPA '{ppa}' failed")


def _preconditions_sources(ctx: PhaseContext, instance: Any) -> None:
    """Apply the manifest's sources block and record the effective set.

    The container's deb822 file is snapshotted to ``logs/sources.before.txt``,
    the requested pockets/components/mirror/PPAs/proxy are applied, the
    result is read back into ``logs/sources.after.txt`` and the
    effective pocket/component set is recorded in the run state (for the
    JSON result). Without any request nothing is written — the read-back
    still records the stock effective set.
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    codename = ctx.state.get("base_codename")
    if not codename:
        raise PhaseError("cannot apply sources changes: the base codename "
                         "is missing from the run state")
    block = ctx.manifest.sources
    path = sources_module.APT_SOURCES_PATH

    def read_sources() -> str:
        result = lxd.run_command(instance, ["cat", path])
        if result.exit_code != 0:
            raise PhaseError(
                f"cannot read {path} in container "
                f"'{ctx.state['instance']}' (exit code {result.exit_code})"
            )
        return result.stdout

    before = read_sources()
    ctx.store.write_log("sources.before.txt", before)
    try:
        stanzas = sources_module.parse_deb822(before)
        changed = sources_module.transform_sources(stanzas, codename, block)
    except sources_module.SourcesError as exc:
        raise PhaseError(
            f"cannot apply the requested sources changes: {exc}"
        ) from exc

    if changed:
        lxd.push_file(instance, path,
                      sources_module.render_deb822(stanzas))
        ctx.log(f"sources: rewrote {path} with the requested changes")
    elif sources_module.has_requests(block):
        ctx.log("sources: the requested changes are already in effect — "
                "nothing to write")

    if block.ppas:
        _add_ppas(ctx, instance)
    if block.proxy:
        lxd.push_file(instance, sources_module.APT_PROXY_CONF_PATH,
                      sources_module.proxy_conf(block.proxy))
        ctx.log(f"sources: apt proxy configured in "
                f"{sources_module.APT_PROXY_CONF_PATH}")

    after = read_sources()
    ctx.store.write_log("sources.after.txt", after)
    try:
        effective = sources_module.effective_sets(
            sources_module.parse_deb822(after), codename)
    except sources_module.SourcesError as exc:
        raise PhaseError(
            f"cannot read back the effective sources: {exc}"
        ) from exc
    ctx.update_state(sources={
        "requested": sources_module.requested_changes(block),
        "effective": effective,
    })
    ctx.log(f"sources: effective pockets {effective['pockets']}, "
            f"components {effective['components']}")


def _preconditions_packages(ctx: PhaseContext, instance: Any) -> None:
    """Install / remove / hold the manifest's packages (unattended)."""
    packages = ctx.manifest.packages
    operations: list[tuple[str, list[str]]] = []
    if packages.install:
        operations.append(
            ("install", ["apt-get", "-y", "install", *packages.install]))
    if packages.remove:
        operations.append(
            ("remove", ["apt-get", "-y", "remove", *packages.remove]))
    if packages.hold:
        operations.append(("hold", ["apt-mark", "hold", *packages.hold]))
    if not operations:
        return
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    ctx.log("packages: apt-get update (refreshing the lists after the "
            "sources changes)")
    _run_logged(ctx, instance, ["apt-get", "update"], env=env,
                log_name="packages.log",
                fail_message="packages: apt-get update failed")
    for label, argv in operations:
        ctx.log(f"packages: {' '.join(argv)}")
        _run_logged(ctx, instance, argv, env=env, log_name="packages.log",
                    fail_message=f"packages: '{label}' operation failed")
    ctx.log("packages operations completed")


def _phase_preconditions(ctx: PhaseContext) -> None:
    """Flavour seed → sources → packages (the spec's fixed order)."""
    instance = _require_instance(ctx)
    _preconditions_flavour(ctx, instance)
    _preconditions_sources(ctx, instance)
    _preconditions_packages(ctx, instance)


# ---------------------------------------------------------------------------
# Baseline: apt update + unattended full-upgrade
# ---------------------------------------------------------------------------


def _phase_baseline(ctx: PhaseContext) -> None:
    """Bring the container fully up to date before the upgrade.

    ``apt-get update`` then ``apt-get -y full-upgrade`` with
    ``DEBIAN_FRONTEND=noninteractive``, both captured to
    ``logs/baseline.log``; the phase timeout (``timeouts.baseline``)
    bounds the pair. (This clears do-release-upgrade's
    upgradable-packages guard; the reboot emulation after it clears the
    reboot-required one.)
    """
    instance = _require_instance(ctx)
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    ctx.log("baseline: apt-get update")
    _run_logged(ctx, instance, ["apt-get", "update"], env=env,
                log_name="baseline.log",
                fail_message="baseline apt-get update failed")
    ctx.log("baseline: apt-get -y full-upgrade (unattended)")
    _run_logged(ctx, instance, ["apt-get", "-y", "full-upgrade"], env=env,
                log_name="baseline.log",
                fail_message="baseline apt-get full-upgrade failed")
    ctx.log("baseline complete — the system is up to date")


# ---------------------------------------------------------------------------
# Reboot emulation: stop/start the container
# ---------------------------------------------------------------------------

#: Marker file proving the stop/start cycle cleared ``/run`` (tmpfs):
#: created before the stop, expected gone after the start — exactly the
#: mechanism that satisfies do-release-upgrade's reboot-required guard.
REBOOT_MARKER_PATH = "/run/upgrade-verify-reboot-check"


def _phase_reboot(ctx: PhaseContext) -> None:
    """Reboot emulation: stop, then start the container, then confirm it
    is Running and ``/run`` was cleared."""
    from . import lxd  # lazy: keep this module importable without pylxd

    instance = _require_instance(ctx)
    name = ctx.state["instance"]
    ctx.log(f"reboot emulation: creating the marker {REBOOT_MARKER_PATH}")
    _run_logged(ctx, instance, ["touch", REBOOT_MARKER_PATH],
                log_name="reboot.log",
                fail_message="reboot emulation: creating the /run marker "
                             "failed")
    ctx.log(f"reboot emulation: stopping container '{name}'")
    lxd.stop_instance(instance)
    ctx.log(f"reboot emulation: starting container '{name}'")
    lxd.start_instance(instance)
    status = lxd.instance_status(instance)
    if status != "Running":
        raise PhaseError(
            f"reboot emulation: container '{name}' did not return to "
            f"Running after the stop/start cycle (status: {status})"
        )
    ctx.log(f"reboot emulation: container '{name}' is running — "
            "checking /run was cleared")
    argv = ["test", "!", "-e", REBOOT_MARKER_PATH]
    result = lxd.run_command(instance, argv)
    ctx.store.write_log(
        "reboot.log", _format_command_log(argv, None, result), append=True)
    if result.exit_code != 0:
        raise PhaseError(
            "reboot emulation: /run was not cleared by the stop/start "
            f"cycle ({REBOOT_MARKER_PATH} still exists) — the container "
            "was not actually restarted"
        )
    ctx.log("reboot emulation complete — /run cleared")


#: Phase id -> behaviour. Phases without an entry stop the run cleanly
#: (verdict ``aborted``) until their increment registers them here.
_BEHAVIOURS: dict[str, Callable[[PhaseContext], None]] = {
    "provision": _phase_provision,
    "hooks_after_provision": _make_hook_phase("after_provision"),
    "preconditions": _phase_preconditions,
    "baseline": _phase_baseline,
    "reboot_baseline": _phase_reboot,
    "hooks_after_baseline": _make_hook_phase("after_baseline"),
    # Generic behaviours already registered for their phases: they are
    # unreachable until the snapshot/upgrade phases land (increment 6).
    "hooks_after_upgrade": _make_hook_phase("after_upgrade"),
    "reboot_post_upgrade": _phase_reboot,
}


def phase_specs(manifest: Manifest) -> list[PhaseSpec]:
    """The pipeline's plan data with behaviour attached (data-driven)."""
    return [
        PhaseSpec(
            id=phase.id,
            title=phase.title,
            timeout=phase.timeout,
            run=_BEHAVIOURS.get(phase.id),
        )
        for phase in manifest_module.phase_definitions(manifest)
    ]


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


def _describe_error(exc: BaseException) -> str:
    text = str(exc).strip()
    return text if text else type(exc).__name__


def _fmt_seconds(seconds: float) -> str:
    """Compact human duration (mirrors checklist.fmt_seconds)."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{seconds:.1f}s"


class Pipeline:
    """Runs the phase list in order, persisting every transition.

    Construct with the :class:`PhaseContext` (whose ``state`` dict is the
    run's state.json content) and the executable specs; the constructor
    seeds the per-phase entries into the state dict. :meth:`execute`
    returns the run's verdict and leaves state.json/events.jsonl
    coherent in every path (success, failure, timeout, abort).
    """

    def __init__(
        self,
        context: PhaseContext,
        specs: list[PhaseSpec],
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.ctx = context
        self.specs = list(specs)
        context.emit = on_event
        self._seed_phases()

    # -- state seeding ----------------------------------------------------

    def _seed_phases(self) -> None:
        """Ensure state.json's ``phases`` matches the spec list."""
        phases = self.ctx.state.get("phases")
        if (
            isinstance(phases, list)
            and len(phases) == len(self.specs)
            and all(
                isinstance(entry, dict) and entry.get("id") == spec.id
                for entry, spec in zip(phases, self.specs)
            )
        ):
            return
        self.ctx.state["phases"] = [
            {
                "id": spec.id,
                "title": spec.title,
                "status": PHASE_PENDING,
                "started_at": None,
                "finished_at": None,
                "duration": None,
                "error": None,
            }
            for spec in self.specs
        ]

    # -- event/state plumbing ----------------------------------------------

    def _notify(self, event: dict[str, Any]) -> None:
        self.ctx.notify(event)

    def _persist(self) -> None:
        self.ctx.store.write_state(self.ctx.state)

    def _phase_entry(self, index: int) -> dict[str, Any]:
        return self.ctx.state["phases"][index]

    # -- transitions -------------------------------------------------------

    def _begin(self, index: int, spec: PhaseSpec) -> None:
        entry = self._phase_entry(index)
        entry["status"] = PHASE_RUNNING
        entry["started_at"] = state_module.now_iso()
        self.ctx.state["current_phase"] = spec.id
        self._persist()
        self._notify({
            "ts": state_module.now_iso(),
            "type": "phase",
            "phase": spec.id,
            "status": PHASE_RUNNING,
            "msg": spec.title,
        })

    def _complete(
        self,
        index: int,
        spec: PhaseSpec,
        status: str,
        *,
        duration: float | None = None,
        error: str | None = None,
    ) -> None:
        entry = self._phase_entry(index)
        entry["status"] = status
        if status in (PHASE_DONE, PHASE_FAILED):
            entry["finished_at"] = state_module.now_iso()
            if duration is not None:
                entry["duration"] = round(duration, 1)
        if error is not None:
            entry["error"] = error
        self._persist()
        event: dict[str, Any] = {
            "ts": state_module.now_iso(),
            "type": "phase",
            "phase": spec.id,
            "status": status,
        }
        if duration is not None:
            event["duration"] = round(duration, 1)
        if error is not None:
            event["error"] = error
        self._notify(event)

    def _skip_rest(self, index: int) -> None:
        for later in range(index + 1, len(self.specs)):
            self._complete(later, self.specs[later], PHASE_SKIPPED)

    # -- phase execution ----------------------------------------------------

    def _run_with_timeout(self, spec: PhaseSpec) -> None:
        """Run ``spec.run`` in a worker thread bounded by ``spec.timeout``.

        Raises :class:`TimeoutError` when the deadline passes (the daemon
        worker is abandoned and the context's cancel event is set);
        re-raises the callable's exception otherwise.
        """
        assert spec.run is not None
        if spec.timeout is None:
            spec.run(self.ctx)
            return
        outcome: dict[str, BaseException] = {}

        def target() -> None:
            try:
                spec.run(self.ctx)  # type: ignore[misc]
            except BaseException as exc:  # reported back to the caller
                outcome["error"] = exc

        worker = threading.Thread(
            target=target, daemon=True, name=f"uv-phase-{spec.id}"
        )
        worker.start()
        worker.join(spec.timeout)
        if worker.is_alive():
            self.ctx.cancel_event.set()
            raise TimeoutError(
                f"phase timed out after {_fmt_seconds(spec.timeout)}"
            )
        if "error" in outcome:
            raise outcome["error"]

    def _run_phase(self, spec: PhaseSpec) -> tuple[str | None, float, bool]:
        """Execute one phase; returns ``(error, duration, is_abort)``.

        ``error`` is ``None`` on success. ``is_abort`` marks the clean,
        self-reported stop at a not-yet-implemented phase.
        """
        if spec.run is None:
            return NOT_IMPLEMENTED_MESSAGE, 0.0, True
        started = time.monotonic()
        try:
            self._run_with_timeout(spec)
        except TimeoutError as exc:
            return str(exc), time.monotonic() - started, False
        except Exception as exc:
            return _describe_error(exc), time.monotonic() - started, False
        return None, time.monotonic() - started, False

    # -- the pipeline itself -------------------------------------------------

    def execute(self) -> str:
        """Run all phases in order; persist everything; return the verdict.

        * a phase succeeds → ``done``;
        * a phase raises or times out → ``failed`` (error recorded),
          the remaining phases are marked ``skipped``, verdict ``fail``;
        * a phase is not implemented → ``failed`` with the clearly
          temporary :data:`NOT_IMPLEMENTED_MESSAGE`, remaining phases
          ``skipped``, verdict ``aborted``;
        * all phases succeed → verdict ``pass`` (from increment 7 on,
          the verdict phase may instead record ``fail``/``no_upgrade``
          in the run state itself — that value wins).
        """
        state = self.ctx.state
        verdict = VERDICT_PASS
        for index, spec in enumerate(self.specs):
            self._begin(index, spec)
            error, duration, is_abort = self._run_phase(spec)
            if error is None:
                self._complete(index, spec, PHASE_DONE, duration=duration)
                continue
            self._complete(index, spec, PHASE_FAILED,
                           duration=duration, error=error)
            self._skip_rest(index)
            verdict = VERDICT_ABORTED if is_abort else VERDICT_FAIL
            break
        else:
            # Every phase ran; the verdict phase (increment 7) may have
            # recorded the authoritative verdict in the run state.
            verdict = state.get("verdict") or VERDICT_PASS
        state["finished_at"] = state_module.now_iso()
        state["verdict"] = verdict
        self._persist()
        self._notify({
            "ts": state_module.now_iso(),
            "type": "run",
            "status": "finished",
            "verdict": verdict,
        })
        return verdict
