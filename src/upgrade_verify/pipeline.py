"""The pipeline executor: fixed phase order, per-phase timeouts, run state.

The 16-phase order and the per-phase timeouts are plan data
(:func:`upgrade_verify.manifest.phase_definitions`); this module runs
them. Behaviour is attached per phase id in :data:`_BEHAVIOURS` — a
phase without an entry is *not implemented* and stops the run cleanly
with verdict ``aborted`` (upgrade-verify is built incrementally):

* increment 4: the executor + ``provision`` (REAL: it creates, starts
  and inspects a container via :mod:`upgrade_verify.lxd`);
* increment 5: the hooks runner (all three hook phases — generic),
  ``preconditions`` (deb822 sources → packages) and ``baseline``
  (apt update + unattended full-upgrade) and reboot emulation
  (stop/start; registered for both reboot phases since it is one
  generic behaviour);
* increment 6: the pre/post-upgrade snapshot phases and
  the upgrade phase — subject command builders
  (:mod:`upgrade_verify.upgrader`), the hardened detached runner + poll
  loop (§5; every tick is bounded and observes the phase's cancel
  event), the no-op preflight (``do-release-upgrade -c`` → verdict
  ``no_upgrade``), per-attempt log archiving under ``logs/attempt-N/``
  (always before a snapshot restore), retries with pre-upgrade-snapshot
  restores, and incremental ``main.log`` tailing emitting ``substep``
  events (:mod:`upgrade_verify.logparse`);
* increment 7 (completes the pipeline): the pre-upgrade state
  collection (``states/pre.json`` — compare/checks input), the health
  probe (container Running, shell reachable, systemd up), the
  post-upgrade state collection + checks/assertions
  (:mod:`upgrade_verify.checks`), and the verdict phase that combines
  them into the run's verdict (``pass`` only when nothing failed);
* increment "stop": an out-of-band stop request — the
  ``stop-requested`` marker file the ``stop`` verb drops into the run
  dir (:mod:`upgrade_verify.state`) — is observed at the executor's
  phase-loop head, the upgrade poll-tick head, the upgrade
  attempt-loop head (BEFORE any retry snapshot restore), the
  health-probe loop head and — since the flavour phase has no timeout
  and no poll loop — inside that phase: between its steps, before the
  cache publish and on every chunk its streaming exec produces
  (raising there tears down the exec's websocket, which kills the
  install's command in the container); the run then ends cleanly with
  verdict ``stopped`` (exit 1), archiving an interrupted attempt's
  logs first. Ctrl-C in ``run`` reaches the same verdict through
  :meth:`Pipeline.finalize_stopped`;
* increment "progress": the two long dark windows report movement —
  the provision phase polls the create operation's image
  ``download_progress`` and the baseline phase streams noteworthy apt
  lines — as throttled ``substep`` events flagged ``progress: True``
  (no new event type; the log captures stay byte-identical); the
  checklist renders such progress sub-steps as one self-updating
  line, unlike the upgrade sub-steps' bounded milestone list. The
  upgrade phase's package installation (dark from the outside:
  ``cache.commit()`` forks a pty and ``main.log`` goes quiet) gets the
  same treatment: the poll loop tails ``apt-term.log`` alongside
  ``main.log`` (one exec per tick) and emits at most one throttled
  install-progress substep per tick, plus a heartbeat substep when
  neither log produced anything for ~30 s;
* spec C (subject identity): the upgrade phase records a ``subject``
  in the run state at delivery time — the local checkout's git
  repo/commit/branch/dirty plus a deterministic payload digest (the
  diff stored under ``subject/local.diff`` when the tree is dirty;
  each attempt's delivery overwrites the earlier capture), or the
  installed upgrader's package version + channel for
  published/proposed (captured once at phase start, post-baseline —
  the baseline ``full-upgrade`` may have upgraded it after
  preconditions; best-effort, never fails the phase);
* spec E (pre-upgrade assertions): the ``pre_upgrade_assertions``
  phase (after the pre-upgrade snapshot, before the upgrade)
  evaluates every ``assertions.pre_upgrade`` entry — package lists
  against the collected pre-upgrade state, services/commands live —
  records each individually under ``pre_upgrade_assertions`` and, only
  once all were evaluated, ends the run with verdict ``fail`` when
  any failed (evaluate-all-then-abort: a mis-provisioned container
  fails fast before the upgrade while the container, the snapshots
  and all artifacts stay available for inspection);
* spec F (flavour phase + seeded-image cache): the ``flavour`` phase
  (immediately after ``provision``, BEFORE the provision hooks and
  ``preconditions``) installs the flavour's seed metapackage
  unattended — ``DEBIAN_FRONTEND=noninteractive``, a preseed of the
  desktop seeds' classic debconf askers and
  ``--force-confdef``/``--force-confold`` dpkg options — streaming the
  apt output as throttled ``substep`` events
  (the baseline progress emitter, re-targeted at the phase id). The
  phase has NO timeout (progress plus manual interruption is the
  liveness mechanism). It is the caching unit: after a successful
  install it publishes the instance as a local image keyed by
  ``(base image fingerprint, flavour, type)``
  (:func:`upgrade_verify.lxd.seed_cache_alias`) — captured after the
  seed install and before any hook or other phase touched the
  instance, so a cache-hit run applies its hooks exactly once, like a
  cache-miss run; ``provision``
  performed the cache lookup when it read the base image's
  fingerprint (LXD resolves the alias only as part of a create), so
  a cache hit means the instance was already created FROM the cached
  image and the phase only records the flavour state the checks
  need. A publish failure is non-fatal (the run proceeds; the cache
  is simply not populated);
* spec G (phase timeout display): the running phase's checklist line
  renders ``elapsed / budget`` — the phase's REAL budget
  (:attr:`PhaseSpec.budget`, from
  :func:`upgrade_verify.manifest.phase_budgets`), recorded per phase in
  ``state.json`` at run start (so ``status``/``status --watch`` render
  it from the state file alone, with no manifest read) and carried to
  the live checklist through the phase specs. The ``phase`` running
  event also carries ``started_at``, so the streamed line shows the
  elapsed figure;
* devel release prompt: the preconditions phase's third step (after
  sources and packages, before the pre-upgrade snapshot). For
  ``upgrade.kind: devel`` only, it rewrites the effective ``Prompt``
  policy in ``/etc/update-manager/release-upgrades``
  (:data:`upgrade_verify.upgrader.RELEASE_UPGRADES_PATH`) to
  ``normal`` — an LTS base ships ``Prompt=lts``, which makes
  ``do-release-upgrade -d`` refuse the devel release. Uncommented
  ``Prompt=`` lines are rewritten in place (comments preserved
  byte-for-byte; a file with no uncommented ``Prompt=`` line gets
  ``Prompt=normal`` appended; an absent file is created with a
  ``[Default]`` section); an already-``normal`` policy is not written
  at all. The before/after contents land in
  ``logs/release-upgrades.before.txt``/``.after.txt`` and the outcome
  in the run state under ``release_prompt``. Non-devel runs skip the
  step entirely.

On every phase transition the executor appends an ``events.jsonl`` line
and atomically rewrites ``state.json`` (see :mod:`upgrade_verify.state`),
so any other process can follow the run live. Phase statuses:
``pending`` → ``running`` → ``done`` | ``failed``, with all remaining
phases marked ``skipped`` when the run stops early.

Per-phase timeouts are enforced by running each phase callable in a
worker thread and joining with a deadline: a phase that overruns is
failed with a timeout error. The (daemon) worker is signalled through
:attr:`PhaseContext.cancel_event`; phase callables that poll observe it
every tick (the upgrade phase's poll loop is REQUIRED to — increment 4
review), and :meth:`PhaseContext.update_state` /
:meth:`PhaseContext.notify` become no-ops once it is set, so an
abandoned worker can no longer mutate the run's state or event log.
"""

from __future__ import annotations

import base64
import re
import shlex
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

# -- run verdicts (proposal §5: pass | fail | no_upgrade | aborted;
#    inc. "stop" adds `stopped`) -------------------------------------------
#: All enabled checks and assertions passed (reached from increment 7).
VERDICT_PASS = "pass"
#: A phase failed (including by timeout).
VERDICT_FAIL = "fail"
#: The run stopped before a phase that is not implemented yet.
VERDICT_ABORTED = "aborted"
#: The subject reported there is nothing to upgrade (increment 6).
VERDICT_NO_UPGRADE = "no_upgrade"
#: An out-of-band stop was requested (the ``stop`` verb's marker or
#: Ctrl-C) — a normal finished run, NOT a failure of the subject.
VERDICT_STOPPED = "stopped"

#: Error recorded for a phase whose behaviour has not landed yet.
NOT_IMPLEMENTED_MESSAGE = (
    "phase not implemented yet — upgrade-verify is built incrementally; "
    "the behaviour for this phase arrives with a later increment"
)

#: Error recorded for the phase that was in flight when the user hit
#: Ctrl-C (:meth:`Pipeline.finalize_stopped` — the run's ``run``
#: command converts the interrupt into verdict ``stopped``).
INTERRUPTED_MESSAGE = "interrupted by the user (Ctrl-C)"


class PhaseError(Exception):
    """A phase callable raises this to fail its phase with a clean,
    user-facing message (any other exception also fails the phase; its
    ``str()`` is recorded)."""


class RunStop(Exception):
    """A phase callable raises this to stop the run *cleanly* with a
    specific verdict — used by the upgrade phase's no-op detection
    (``do-release-upgrade -c`` → verdict ``no_upgrade``, exit 0), by
    the pre-upgrade assertions phase (a failed
    ``assertions.pre_upgrade`` entry → verdict ``fail``, exit 1,
    before the upgrade) and by the stop path (marker observed
    mid-run → verdict ``stopped``, exit 1).

    The phase itself counts as ``done`` (it did its job: it determined
    there is nothing to verify — or, for a stop, it carried the run to
    its next checkpoint); the remaining phases are marked ``skipped``
    and the run finishes with the carried verdict.
    """

    def __init__(self, verdict: str, reason: str):
        super().__init__(reason)
        self.verdict = verdict
        self.reason = reason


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
    #: The phase's REAL budget in seconds (spec G): the figure the
    #: running phase's checklist line renders as ``elapsed / budget``
    #: and the executor records in ``state.json`` at run start. Equals
    #: ``timeout`` everywhere except the two poll-loop phases
    #: (``upgrade``/``health_probe`` — see
    #: :func:`upgrade_verify.manifest.phase_budgets`); ``None`` for a
    #: phase with no budget (``flavour``).
    budget: int | None = None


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
        """Append ``event`` to events.jsonl and hand it to the printer.

        No-op once ``cancel_event`` is set (increment 4 review,
        defense-in-depth): an abandoned timeout worker must not be able
        to write to the run's event log after the executor moved on.
        """
        if self.cancel_event.is_set():
            return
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
        """Update run-level state fields and persist state.json at once.

        No-op once ``cancel_event`` is set (increment 4 review,
        defense-in-depth): an abandoned timeout worker must not be able
        to mutate the run's state after the executor moved on.
        """
        if self.cancel_event.is_set():
            return
        self.state.update(fields)
        self.store.write_state(self.state)


# ---------------------------------------------------------------------------
# Download progress (provision image fetch, baseline apt): throttled
# `substep` events — no new event type. The ``progress: True`` flag
# marks them as repeated, self-updating lines: the live checklist
# rewrites one line in place and the full render keeps only the last
# (the upgrade sub-steps, inc. 6, are discrete milestones — they keep
# the plain nested-lines list).
# ---------------------------------------------------------------------------

#: Provision: minimum percent change between two "retrieving image"
#: substep events (LXD reports every change; the emitter throttles so
#: the event volume stays bounded).
PROVISION_PROGRESS_STEP = 10.0

#: Baseline: apt line prefixes worth one substep event each — the
#: download/unpack/configure beats of `apt-get update` and the
#: unattended full-upgrade.
BASELINE_NOTEWORTHY_PREFIXES = (
    "Need to get", "Get:", "Fetched", "Unpacking", "Setting up",
)

#: Baseline: longest stretch (seconds) without a substep event before a
#: non-noteworthy apt line is surfaced as a one-line heartbeat.
BASELINE_HEARTBEAT_SECONDS = 30.0


def _emit_phase_substep(ctx: PhaseContext, phase: str, msg: str) -> None:
    """Journal one progress line as a ``substep`` event nested under
    ``phase``.

    The ``progress: True`` flag distinguishes it from the milestone
    sub-steps (``_emit_substep``): a progress sub-step supersedes its
    predecessors, so the checklist renders one self-updating line —
    live as an in-place rewrite, in the full render collapsed to the
    last one (see :mod:`upgrade_verify.checklist`). The name stays
    general: the upgrade phase's install progress and heartbeat reuse
    this emitter.
    """
    ctx.notify({
        "ts": state_module.now_iso(),
        "type": "substep",
        "phase": phase,
        "msg": msg,
        "progress": True,
    })


def _provision_progress_emitter(
    ctx: PhaseContext,
) -> Callable[[str], None]:
    """A ``create_instance(on_progress=…)`` callback that journals the
    image download as substep events under the provision phase.

    Emits ``retrieving image: N%`` only when the percent moved by at
    least :data:`PROVISION_PROGRESS_STEP` (the first reading always
    emits; lxd.py reports every change, the throttling lives here).
    The callback receives normalized percents fed by the create
    operation's events-stream drain plus its retained REST poll (see
    :mod:`upgrade_verify.lxd` — on this host's LXD 6.10.3 only the
    events stream carries them). A create with no percent readings
    anywhere — an already-cached image — never calls back, so nothing
    is emitted at all and the normal log lines narrate the phase
    alone.
    """
    last_percent: float | None = None

    def on_progress(percent_text: str) -> None:
        nonlocal last_percent
        head, _, _ = percent_text.partition("%")
        try:
            percent = float(head.strip())
        except ValueError:
            return  # not a plain percent reading — ignore
        if (last_percent is not None
                and percent - last_percent < PROVISION_PROGRESS_STEP):
            return
        last_percent = percent
        _emit_phase_substep(
            ctx, "provision", f"retrieving image: {percent_text}")

    return on_progress


class _BaselineProgress:
    """Line-buffered baseline apt output → throttled substep events.

    ``apt-get update`` and the unattended full-upgrade run with their
    output captured, so a long download used to be a dark window in
    the live checklist. The emitter re-buffers the streamed chunks
    (the wrapper hands over arbitrary decoded chunks, not lines) and
    journals, under the baseline phase, only:

    * lines starting with one of :data:`BASELINE_NOTEWORTHY_PREFIXES`
      — one event each;
    * any other non-empty line, but at most one heartbeat event per
      :data:`BASELINE_HEARTBEAT_SECONDS` of event silence (a
      noteworthy line also resets the clock).

    The full output is still captured to ``logs/baseline.log``
    untouched — these events are additive narration, not the record.

    ``phase`` (default ``"baseline"``) names the phase id the events
    nest under — the flavour phase reuses the same emitter for its
    install (spec F: "stream the install's apt output as throttled
    substep events").
    """

    def __init__(self, ctx: PhaseContext, *, phase: str = "baseline"):
        self._ctx = ctx
        self._phase = phase
        self._pending = ""
        self._last_event = time.monotonic()

    def on_output(self, chunk: str) -> None:
        self._pending += chunk
        while "\n" in self._pending:
            line, _, self._pending = self._pending.partition("\n")
            self._line(line)

    def flush(self) -> None:
        """Surface a trailing partial line (no newline received)."""
        if self._pending:
            line, self._pending = self._pending, ""
            self._line(line)

    def _line(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        noteworthy = text.startswith(BASELINE_NOTEWORTHY_PREFIXES)
        if not noteworthy and (
            time.monotonic() - self._last_event < BASELINE_HEARTBEAT_SECONDS
        ):
            return
        self._last_event = time.monotonic()
        _emit_phase_substep(self._ctx, self._phase, text)


# ---------------------------------------------------------------------------
# Phase behaviour registry (later increments add entries here)
# ---------------------------------------------------------------------------


def _cache_lookup_and_maybe_replace(
    ctx: PhaseContext, instance: Any, source: dict[str, Any],
    devices: dict[str, Any] | None, base_fingerprint: str,
) -> Any:
    """The provision-side half of the seeded-image cache (spec F).

    LXD resolves a remote image alias only as part of a create — there
    is no alias→fingerprint query without materializing the image — so
    the cache decision happens HERE, right after the instance was
    created from the base image and its fingerprint read (a
    copy-on-write clone of an already-local image; a fresh download
    happens at most once per image). When a flavour is configured, the
    cache alias derived from ``(fingerprint, flavour, type)`` is looked
    up in the local image store:

    * **miss** — the instance is kept; ``flavour_cache`` records
      ``hit: False`` and the flavour phase installs the seed and
      publishes the seeded image afterwards.
    * **hit** — the just-created (still STOPPED, never started)
      instance is deleted and created anew from the cached seeded
      image, same name/type/devices; ``flavour_cache`` records
      ``hit: True`` and the flavour phase skips the install. The
      extra create is the price of the fingerprint key: a base-image
      update must invalidate the cache, and only the create resolves
      today's fingerprint. It is seconds (a local-image clone), saved
      against the full seed install it replaces.

    A missing ``volatile.base_image`` (no fingerprint recorded) or a
    failed lookup degrades to a miss — the cache is an optimization,
    never a precondition. The lookup's outcome is recorded in the run
    state (``flavour_cache`` — the report and the flavour phase read
    it).
    """
    from . import lxd

    flavor = ctx.manifest.flavor
    if not flavor or not base_fingerprint:
        if flavor:
            ctx.log(
                "flavour cache: the base image recorded no fingerprint — "
                "the seeded-image cache cannot be keyed; the flavour "
                "phase will install without publishing a cache image",
                level="warning")
        return instance
    vm = ctx.manifest.lxd.type == "vm"
    alias = lxd.seed_cache_alias(flavor, base_fingerprint, vm=vm)
    try:
        image = lxd.get_image_by_alias(ctx.client, alias)
    except lxd.LxdError as exc:
        ctx.log(f"flavour cache: looking up '{alias}' failed — treating "
                f"it as a miss (the flavour phase will install): {exc}",
                level="warning")
        image = None
    cache: dict[str, Any] = {
        "hit": image is not None,
        "alias": alias,
        "fingerprint": getattr(image, "fingerprint", None),
        "published": False,
    }
    ctx.update_state(flavour_cache=cache)
    if image is None:
        ctx.log(f"flavour cache: no seeded image for '{alias}' — the "
                "flavour phase will install and publish one")
        return instance
    name = ctx.state["instance"]
    noun = "virtual machine" if vm else "container"
    ctx.log(f"flavour cache: seeded image found ('{alias}') — replacing "
            f"the just-created {noun} with one from the cache")
    try:
        lxd.delete_instance(instance)
    except lxd.LxdError as exc:
        raise PhaseError(
            f"cannot replace {noun} '{name}' with the cached seeded "
            f"image '{alias}': the fresh instance could not be deleted "
            f"first: {exc}"
        ) from exc
    cached_source = {"type": "image", "fingerprint": image.fingerprint}
    on_progress = _provision_progress_emitter(ctx)
    should_abort = ctx.cancel_event.is_set
    try:
        if vm:
            instance = lxd.create_instance(
                ctx.client, name, cached_source, devices=devices,
                instance_type="vm", on_progress=on_progress,
                should_abort=should_abort)
        else:
            instance = lxd.create_instance(
                ctx.client, name, cached_source, on_progress=on_progress,
                should_abort=should_abort)
    except lxd.LxdError as exc:
        raise PhaseError(
            f"cannot create {noun} '{name}' from the cached seeded image "
            f"'{alias}' (is the cache image broken? 'upgrade-verify "
            f"clean --cache' removes it): {exc}"
        ) from exc
    ctx.log(f"flavour cache: {noun} '{name}' created from the seeded "
            f"image '{alias}' — the flavour phase will skip the install")
    return instance


def _phase_provision(ctx: PhaseContext) -> None:
    """Create and start the run's instance; read its base codename.

    The instance gets a unique per-run name (recorded in state.json
    immediately, before the instance exists, so a crash can be traced)
    and inherits the project's ``default`` profile — root disk on the
    resolved pool, eth0 on the host bridge (configured at bootstrap).
    The base codename is read from the guest's ``/etc/os-release``
    (authoritative — it also confirms the image alias derivation).

    ``lxd.type: vm`` provisions a virtual machine instead: the create
    body pins the root disk to the run's pool with
    :data:`upgrade_verify.lxd.VM_ROOT_SIZE` (plus the fixed VM memory
    limit, applied by :func:`upgrade_verify.lxd.create_instance`), and
    first boot waits for the LXD agent and for cloud-init to finish
    (growpart grows the root partition to the pinned size — an upgrade
    does not fit on the stock ~2.5 GiB VM disk).

    The create reports its image download through
    :func:`_provision_progress_emitter`: a slow image fetch surfaces
    ``retrieving image: N%`` substep events from the percents LXD
    publishes (drained from the events stream plus the retained
    operation poll — see :mod:`upgrade_verify.lxd`); an
    already-cached image downloads nothing and emits nothing, and the
    normal log lines still narrate the phase.

    The base image's fingerprint (LXD's ``volatile.base_image`` on the
    created instance) is recorded in the run state, and
    :func:`_cache_lookup_and_maybe_replace` performs the seeded-image
    cache lookup for runs with a flavour (spec F) — on a hit the
    instance comes from the cached seeded image and the flavour phase
    is a no-op.
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    name = f"uv-{uuid.uuid4().hex[:10]}"
    source = {
        "type": "image",
        "protocol": "simplestreams",
        "server": ctx.image.server,
        "alias": ctx.image.alias,
    }
    noun = "virtual machine" if ctx.manifest.lxd.type == "vm" \
        else "container"
    vm = ctx.manifest.lxd.type == "vm"
    devices = None
    if vm:
        # The root device must be given explicitly: the VM sizing (root
        # disk size) is pinned on it, overriding the profile's root.
        devices = {"root": {"type": "disk", "path": "/", "pool": ctx.pool}}
    ctx.update_state(
        instance=name,
        instance_type=manifest_module.lxd_instance_type(ctx.manifest))
    ctx.log(f"creating {noun} '{name}' from '{ctx.manifest.image}' "
            f"on pool '{ctx.pool}'")
    on_progress = _provision_progress_emitter(ctx)
    # The executor's cancel event (a provision timeout, Ctrl-C) ends
    # the create's poll loop promptly — an abandoned worker then stops
    # calling LXD instead of polling until the operation ends on its
    # own. The stop MARKER is intentionally NOT wired here: a marker
    # stop lets the in-flight create finish and lands at the
    # executor's phase-loop head (per the stop increment's spec).
    should_abort = ctx.cancel_event.is_set
    if vm:
        instance = lxd.create_instance(
            ctx.client, name, source, devices=devices, instance_type="vm",
            on_progress=on_progress, should_abort=should_abort)
    else:
        instance = lxd.create_instance(ctx.client, name, source,
                                       on_progress=on_progress,
                                       should_abort=should_abort)
    # The base image LXD actually resolved — the cache's invalidation
    # key. Read (and recorded) BEFORE any cache replacement create
    # replaces the instance's own volatile.base_image with the seeded
    # image's fingerprint.
    base_fingerprint = lxd.instance_image_fingerprint(instance)
    ctx.update_state(base_image_fingerprint=base_fingerprint)
    instance = _cache_lookup_and_maybe_replace(
        ctx, instance, source, devices, base_fingerprint or "")
    ctx.log(f"{noun} '{name}' created — starting")
    lxd.start_instance(instance)  # VM-aware: waits for the LXD agent
    if ctx.manifest.lxd.type == "vm":
        ctx.log(f"virtual machine '{name}' is running (agent reachable) — "
                "waiting for cloud-init to finish (first boot grows the "
                "root disk)")
        lxd.wait_cloud_init(instance, lxd.CLOUD_INIT_WAIT_TIMEOUT)
    ctx.log(f"{noun} '{name}' is running — reading /etc/os-release")
    result = lxd.run_command(
        instance,
        ["sh", "-c", '. /etc/os-release && echo "${VERSION_CODENAME}"'],
    )
    codename = result.stdout.strip()
    if result.exit_code != 0 or not codename:
        raise PhaseError(
            f"cannot read the base codename from /etc/os-release in "
            f"{noun} '{name}' (exit code {result.exit_code})"
        )
    # The architecture actually used (host/LXD-determined, recorded in
    # the result's environment metadata + base block).
    arch = lxd.run_command(instance, ["dpkg", "--print-architecture"])
    arch_value = arch.stdout.strip() if arch.exit_code == 0 else None
    ctx.update_state(base_codename=codename, arch=arch_value)
    ctx.log(f"base codename: {codename}"
            + (f" (architecture {arch_value})" if arch_value else ""))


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
    on_output: Callable[[str], None] | None = None,
) -> Any:
    """Run ``argv`` in the container, append the capture to the run's
    ``logs/<log_name>`` and fail the phase on a non-zero exit code
    (pointing the error message at the log file). ``on_output`` (the
    baseline progress emitter) is forwarded to
    :func:`upgrade_verify.lxd.run_command`; the captured log is
    byte-identical with or without it."""
    from . import lxd

    result = lxd.run_command(instance, argv, environment=env,
                             on_output=on_output)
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
# Preconditions: sources → packages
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


# ---------------------------------------------------------------------------
# Flavour phase (3): unattended seed install + seeded-image cache (spec F)
# ---------------------------------------------------------------------------

#: Debconf preseed for the desktop seeds' classic interactive askers
#: (spec F req 3): ``console-setup`` and ``keyboard-configuration``
#: are the packages that historically hung an ``ubuntu-desktop``
#: install waiting for a keyboard/charmap answer. Piped into
#: ``debconf-set-selections`` before the install, best-effort —
#: ``DEBIAN_FRONTEND=noninteractive`` already guarantees no debconf
#: question can block; the preseed additionally pins the answers
#: instead of accepting the frontend's silent defaults.
FLAVOUR_DEBCONF_PRESEED = (
    "console-setup console-setup/charmap select UTF-8\n"
    "console-setup console-setup/codesetcode string us\n"
    "keyboard-configuration keyboard-configuration/layoutcode string us\n"
    "keyboard-configuration keyboard-configuration/modelcode string pc105\n"
    "keyboard-configuration keyboard-configuration/variantcode string \n"
    "keyboard-configuration keyboard-configuration/optionscode string \n"
)

#: dpkg options that make the seed install unattended on the dpkg side
#: (spec F req 3): ``--force-confdef`` keeps dpkg silent for conffiles
#: the system never modified, and ``--force-confold`` answers the
#: modified ones by keeping the current file — without them a conffile
#: prompt would block the install (LXD exec provides a pty, so dpkg
#: CAN ask).
FLAVOUR_DPKG_OPTIONS = [
    "-o", "Dpkg::Options::=--force-confdef",
    "-o", "Dpkg::Options::=--force-confold",
]


def _preseed_flavour_debconf(ctx: PhaseContext, instance: Any) -> None:
    """Best-effort debconf preseed (see :data:`FLAVOUR_DEBCONF_PRESEED`).

    Captured to ``logs/flavour.log`` like every phase command, but a
    failure only warns: the preseed pins answer *values*, while the
    unattended guarantee comes from ``DEBIAN_FRONTEND=noninteractive``
    and the dpkg options — a missing ``debconf-set-selections`` (an
    extremely stripped-down image) must not fail the phase.
    """
    from . import lxd

    script = (f"printf '%s' {shlex.quote(FLAVOUR_DEBCONF_PRESEED)} "
              "| debconf-set-selections")
    argv = ["sh", "-c", script]
    result = lxd.run_command(instance, argv)
    ctx.store.write_log("flavour.log", _format_command_log(argv, None, result),
                        append=True)
    if result.exit_code != 0:
        ctx.log("flavour: WARNING — could not preseed the debconf defaults "
                f"(best-effort; the install stays unattended): "
                f"{result.stderr.strip() or result.stdout.strip()}",
                level="warning")


def _publish_seeded_image(ctx: PhaseContext, instance: Any) -> None:
    """Publish the seeded instance as the run's cache image (spec F
    req 5) — best-effort: a publish failure is non-fatal (the run
    proceeds; the cache is simply not populated), and the instance is
    restarted either way (LXD refuses to publish a running instance,
    so the wrapper stopped it). Records the outcome in ``flavour_cache``.
    """
    from . import lxd

    cache = dict(ctx.state.get("flavour_cache") or {})
    alias = cache.get("alias")
    if not alias:
        # provision recorded no cache record (no base fingerprint) —
        # nothing to key the image by.
        return
    ctx.log(f"flavour: publishing the seeded instance as cache image "
            f"'{alias}'")
    try:
        image = lxd.publish_instance_as_image(instance, alias)
    except Exception as exc:
        cache.update(published=False)
        ctx.update_state(flavour_cache=cache)
        ctx.log(f"flavour: WARNING — publishing the cache image failed "
                f"(non-fatal; the cache is simply not populated): {exc}",
                level="warning")
        return
    cache.update(published=True, fingerprint=image.fingerprint)
    ctx.update_state(flavour_cache=cache)
    ctx.log(f"flavour: cache image published as '{alias}' "
            f"(fingerprint {image.fingerprint[:12]}…)")


def _phase_flavour(ctx: PhaseContext) -> None:
    """Install the flavour's seed metapackage — unattended, streamed,
    cached (spec F).

    No flavour → a no-op with one log line (no cache work at all).
    A flavour is served either from the seeded-image cache — provision
    created the instance FROM the cached image on a lookup hit, so the
    container already carries the seed and this phase only records the
    ``flavor``/``flavor_seed`` state the checks need — or by installing
    the seed metapackage:

    * a best-effort debconf preseed, then ``apt-get update`` and
      ``apt-get -y -o Dpkg::Options::=--force-confdef
      -o Dpkg::Options::=--force-confold install <seed>`` with
      ``DEBIAN_FRONTEND=noninteractive`` — the three layers that make
      ``ubuntu-desktop`` and similar large flavours install without
      any interactive input;
    * both commands stream their apt output through the baseline
      progress emitter re-targeted at the ``flavour`` phase id
      (noteworthy apt lines as substep events, at most one heartbeat
      line per ~30 s of silence), with the full capture in
      ``logs/flavour.log`` byte-identical to a non-streamed run.

    The phase has NO timeout (spec F decision): a large seed install
    runs as long as it needs, progress lines prove liveness and
    Ctrl-C/``stop`` interrupt it. The stop marker is observed on every
    streamed output chunk (the only hook that runs *while* the
    unbounded install executes — raising there tears down the exec's
    websocket, which ends the command in the container instead of
    waiting for it), between the phase's steps and before the cache
    publish; an install that streams nothing at all is interrupted at
    the next of those. After a successful install the instance is
    published as the cache image for this ``(base image, flavour)``
    pair (best-effort).
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    flavor = ctx.manifest.flavor
    if not flavor:
        ctx.log("no flavour configured — nothing to install")
        return
    seed = flavour_seed(flavor)
    instance = _require_instance(ctx)
    cache = ctx.state.get("flavour_cache") or {}
    if cache.get("hit"):
        ctx.log(f"flavour '{flavor}': served from the seeded-image cache "
                f"('{cache.get('alias')}') — skipping the seed install")
        ctx.update_state(flavor=flavor, flavor_seed=seed)
        ctx.log(f"flavour seed '{seed}' present (from the cache image)")
        return
    ctx.log(f"flavour '{flavor}': installing seed metapackage '{seed}' "
            "(unattended; no timeout — interrupt to stop)")
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    _preseed_flavour_debconf(ctx, instance)
    progress = _BaselineProgress(ctx, phase="flavour")

    def on_output(chunk: str) -> None:
        """The flavour phase's mid-install stop checkpoint (B1): the
        streaming exec's output path is the only hook that runs while
        the unbounded install executes, so the marker is checked on
        every chunk. A ``stop`` raises the same :class:`RunStop` the
        other checkpoints raise; the raise tears down the exec's
        websocket (pylxd/ws4py terminate the connection when the
        handler raises), which kills the install's command in the
        container instead of letting the run block on it."""
        if _stop_requested(ctx):
            raise _raise_stopped(
                ctx, f"stop requested — interrupting the flavour "
                     f"install of '{seed}'")
        progress.on_output(chunk)

    def install_step(step_id: str, step_log: str, argv: list[str],
                      fail_message: str) -> None:
        """One apt step of the install, stop-checked on both sides.

        The head check runs in the main thread, so a ``stop`` lands
        even when the previous step streamed nothing. The ``PhaseError``
        conversion covers the real-LXD abort path: when ``on_output``
        stopped a streaming exec, the killed command exits non-zero —
        with the marker set that failure is the stop, and the run ends
        with verdict ``stopped`` instead of ``fail``."""
        if _stop_requested(ctx):
            raise _raise_stopped(
                ctx, f"stop requested — the run ends before the "
                     f"flavour phase's {step_id} step")
        ctx.log(step_log)
        try:
            _run_logged(ctx, instance, argv, env=env,
                        log_name="flavour.log", fail_message=fail_message,
                        on_output=on_output)
        except PhaseError:
            if _stop_requested(ctx):
                raise _raise_stopped(
                    ctx, f"stop requested — the flavour install of "
                         f"'{seed}' was interrupted") from None
            raise
        progress.flush()

    install_step("apt-get update", "flavour: apt-get update",
                 ["apt-get", "update"],
                 f"flavour '{flavor}': apt-get update failed")
    install_step(f"apt-get install {seed}",
                 f"flavour: apt-get -y install {seed} (unattended)",
                 ["apt-get", "-y", *FLAVOUR_DPKG_OPTIONS, "install", seed],
                 f"flavour '{flavor}': installing the seed metapackage "
                 f"'{seed}' failed")
    # recorded for the increment-7 'flavour seed preserved' check
    ctx.update_state(flavor=flavor, flavor_seed=seed)
    ctx.log(f"flavour seed '{seed}' installed")
    if _stop_requested(ctx):
        # a stop that landed while the install finished: the cache
        # publish (an instance stop/publish/restart) must not begin
        raise _raise_stopped(
            ctx, "stop requested before publishing the seeded image")
    _publish_seeded_image(ctx, instance)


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
        try:
            lxd.push_file(instance, path,
                          sources_module.render_deb822(stanzas))
        except Exception as exc:
            raise PhaseError(
                f"cannot push the rewritten sources file to the "
                f"container (path {path}): {exc}"
            ) from exc
        ctx.log(f"sources: rewrote {path} with the requested changes")
    elif sources_module.has_requests(block):
        ctx.log("sources: the requested changes are already in effect — "
                "nothing to write")

    if block.ppas:
        _add_ppas(ctx, instance)
    if block.proxy:
        try:
            lxd.push_file(instance, sources_module.APT_PROXY_CONF_PATH,
                          sources_module.proxy_conf(block.proxy))
        except Exception as exc:
            raise PhaseError(
                f"cannot push the apt proxy configuration to the "
                f"container (path {sources_module.APT_PROXY_CONF_PATH}): "
                f"{exc}"
            ) from exc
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


def _preconditions_release_prompt(ctx: PhaseContext, instance: Any) -> None:
    """Set the release-upgrader's ``Prompt`` policy to ``normal``.

    A devel upgrade only (``upgrade.kind == "devel"``; validation
    already restricts that to ``upgrader: published``, so the ``-d``
    channel is the one in effect). An LTS base ships ``Prompt=lts`` in
    ``/etc/update-manager/release-upgrades``, and ``do-release-upgrade
    -d`` refuses to offer the devel release unless the policy is
    ``Prompt=normal`` — so the preconditions phase makes the change
    itself, before the pre-upgrade snapshot (it is part of the tested
    state and survives a retry's snapshot restore).

    The file's original content is snapshotted to
    ``logs/release-upgrades.before.txt`` (``(absent)`` when the file
    does not exist) and the result to ``logs/release-upgrades.after.txt``.
    Every *uncommented* ``Prompt=`` line is rewritten to
    ``Prompt=normal`` — the shipped file's commented examples stay
    byte-for-byte, like the rest of the file; a file with no
    uncommented ``Prompt=`` line gets ``Prompt=normal`` appended; an
    absent file is created with a ``[Default]`` section. When the
    effective ``Prompt`` (the last uncommented assignment) is already
    ``normal`` nothing is written at all. The outcome is recorded in
    the run state under ``release_prompt``.
    """
    if ctx.manifest.upgrade.kind != "devel":
        return
    from . import lxd, upgrader  # lazy: keep this module importable without pylxd

    path = upgrader.RELEASE_UPGRADES_PATH
    instance_name = ctx.state["instance"]
    try:
        data = lxd.pull_file(instance, path)
    except Exception as exc:
        raise PhaseError(
            f"cannot read {path} in container "
            f"'{instance_name}': {exc}"
        ) from exc

    if data is None:
        ctx.store.write_log("release-upgrades.before.txt", "(absent)\n")
        content = "[Default]\nPrompt=normal\n"
        ctx.log(f"release-upgrades: {path} is absent — creating it with "
                f"a [Default] section and Prompt=normal")
        changed = True
    else:
        try:
            before = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PhaseError(
                f"cannot read {path} in container "
                f"'{instance_name}': not valid UTF-8 ({exc})"
            ) from exc
        ctx.store.write_log("release-upgrades.before.txt", before)

        def assignment_value(line: str) -> str | None:
            """The ``Prompt`` value an uncommented line assigns, else
            ``None`` (commented examples do not count)."""
            stripped = line.strip()
            if not stripped.startswith("Prompt="):
                return None
            return stripped[len("Prompt="):].strip()

        lines = before.splitlines(keepends=True)
        values = [assignment_value(line) for line in lines]
        assignments = [i for i, value in enumerate(values)
                       if value is not None]
        if assignments and values[assignments[-1]] == "normal":
            content = before
            changed = False
            ctx.log(f"release-upgrades: the effective Prompt in {path} "
                    f"is already 'normal' — nothing to write")
        elif not assignments:
            content = before
            if content and not content.endswith("\n"):
                content += "\n"
            content += "Prompt=normal\n"
            changed = True
            ctx.log(f"release-upgrades: {path} has no uncommented "
                    f"Prompt line — appending 'Prompt=normal'")
        else:
            new_lines = []
            for i, line in enumerate(lines):
                if values[i] is None:
                    new_lines.append(line)
                    continue
                # keep the line's own key/whitespace and terminator,
                # replace only the assigned value
                head, _, tail = line.partition("=")
                if tail.endswith("\r\n"):
                    terminator = "\r\n"
                elif tail.endswith("\n"):
                    terminator = "\n"
                else:
                    terminator = ""
                new_lines.append(f"{head}=normal{terminator}")
            content = "".join(new_lines)
            changed = True
            ctx.log(f"release-upgrades: rewrote the Prompt policy in "
                    f"{path} to 'normal' (was "
                    f"'{values[assignments[-1]]}')")

    if changed:
        try:
            lxd.push_file(instance, path, content)
        except Exception as exc:
            raise PhaseError(
                f"cannot push the rewritten release-upgrades file to "
                f"the container (path {path}): {exc}"
            ) from exc
    ctx.store.write_log("release-upgrades.after.txt", content)
    ctx.update_state(release_prompt={
        "path": path,
        "changed": changed,
        "value": "normal",
    })


def _phase_preconditions(ctx: PhaseContext) -> None:
    """Sources → packages → the devel release prompt (the spec's
    fixed order; the flavour seed moved to its own phase — spec F)."""
    instance = _require_instance(ctx)
    _preconditions_sources(ctx, instance)
    _preconditions_packages(ctx, instance)
    _preconditions_release_prompt(ctx, instance)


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

    Both commands stream their output through a
    :class:`_BaselineProgress` emitter — noteworthy apt lines
    (``Need to get``, ``Get:``, ``Fetched``, ``Unpacking``,
    ``Setting up``) and at most one heartbeat line per
    :data:`BASELINE_HEARTBEAT_SECONDS` surface as baseline-phase
    substep events, so a long download is not a dark window. The log
    capture itself is byte-identical with or without the streaming.
    """
    instance = _require_instance(ctx)
    env = {"DEBIAN_FRONTEND": "noninteractive"}
    progress = _BaselineProgress(ctx)
    ctx.log("baseline: apt-get update")
    _run_logged(ctx, instance, ["apt-get", "update"], env=env,
                log_name="baseline.log",
                fail_message="baseline apt-get update failed",
                on_output=progress.on_output)
    progress.flush()
    ctx.log("baseline: apt-get -y full-upgrade (unattended)")
    _run_logged(ctx, instance, ["apt-get", "-y", "full-upgrade"], env=env,
                log_name="baseline.log",
                fail_message="baseline apt-get full-upgrade failed",
                on_output=progress.on_output)
    progress.flush()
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


# ---------------------------------------------------------------------------
# Snapshots (phases 7 and 10): pre-upgrade / post-upgrade, stateless
# ---------------------------------------------------------------------------


def _make_snapshot_phase(which: str) -> Callable[[PhaseContext], None]:
    """Build the behaviour for one snapshot phase (``"pre"``/``"post"``).

    Creates a stateless snapshot (proposal §4) and records its name in
    the run state under ``snapshots[which]`` — the reference the
    ``restore``/``compare`` verbs (increment 8) resolve. The pre-upgrade
    snapshot is also the retry target of the upgrade phase. The snapshot
    name itself is resolved from :mod:`upgrade_verify.lxd` at run time
    (single source of truth; this module stays importable without pylxd).

    The pre-upgrade phase first collects the container's state to
    ``states/pre.json`` (the compare/checks phases' input — collected
    *around* the pre-upgrade snapshot, so the file describes exactly
    what the snapshot captured); the post-upgrade state is collected by
    the checks phase after the health probe.
    """

    def _snapshot(ctx: PhaseContext) -> None:
        from . import compare, lxd  # lazy import

        snapshot_name = {"pre": lxd.SNAPSHOT_PRE_UPGRADE,
                         "post": lxd.SNAPSHOT_POST_UPGRADE}[which]
        instance = _require_instance(ctx)
        if which == "pre":
            ctx.log("collecting the pre-upgrade state (os-release, "
                    "sources, packages)")
            try:
                data = compare.collect_state(instance)
                compare.write_state_file(ctx.store, "pre", data)
            except compare.StateCollectionError as exc:
                raise PhaseError(str(exc)) from exc
            ctx.log("pre-upgrade state collected to states/pre.json")
        ctx.log(f"creating stateless snapshot '{snapshot_name}' on "
                f"container '{ctx.state.get('instance')}'")
        try:
            lxd.create_snapshot(instance, snapshot_name)
            names = lxd.list_snapshot_names(instance)
        except Exception as exc:
            raise PhaseError(
                f"cannot create snapshot '{snapshot_name}': {exc}"
            ) from exc
        if snapshot_name not in names:
            raise PhaseError(
                f"snapshot '{snapshot_name}' is not listed after "
                f"creation (LXD reported: {', '.join(names) or 'none'})"
            )
        snapshots = dict(ctx.state.get("snapshots") or {})
        snapshots[which] = {
            "name": snapshot_name,
            "created_at": state_module.now_iso(),
        }
        ctx.update_state(snapshots=snapshots)
        ctx.log(f"snapshot '{snapshot_name}' recorded (restore/compare "
                f"reference '{which}')")

    return _snapshot


# ---------------------------------------------------------------------------
# Pre-upgrade assertions (8): evaluate-all-then-abort (spec E)
# ---------------------------------------------------------------------------


def _phase_pre_upgrade_assertions(ctx: PhaseContext) -> None:
    """Evaluate ``assertions.pre_upgrade``; abort before the upgrade on
    any failure (spec E).

    Every entry is evaluated first — ``packages_present``/
    ``packages_absent`` against the collected pre-upgrade state
    (``states/pre.json``, the state the pre-upgrade snapshot captured),
    ``services_active``/``commands`` live in the container — and
    recorded individually in the run state under
    ``pre_upgrade_assertions``. Only then is the outcome decided: any
    failure ends the run with verdict ``fail`` via :class:`RunStop`
    BEFORE the upgrade phase, so a mis-provisioned container fails
    fast while the container, the snapshots and all artifacts are
    kept. An empty block is a no-op (the phase completes without
    touching the container).
    """
    from . import checks as checks_module  # lazy: avoid an import cycle
    from . import compare, lxd  # lazy like every phase behaviour

    block = ctx.manifest.assertions.pre_upgrade
    if not (block.packages_present or block.packages_absent
            or block.services_active or block.commands):
        ctx.log("no pre-upgrade assertions configured — nothing to check")
        return
    try:
        pre = compare.load_state_file(
            compare.state_file_path(ctx.store.run_dir, "pre"))
    except compare.StateCollectionError as exc:
        raise PhaseError(
            f"cannot evaluate the pre-upgrade assertions: {exc}"
        ) from exc
    instance = _require_instance(ctx)
    results = checks_module.evaluate_pre_upgrade_assertions(
        block, state=pre,
        exec_fn=lambda argv: lxd.run_command(instance, argv))
    entries = [
        {"id": entry.id, "status": entry.status, "detail": entry.detail}
        for entry in results
    ]
    ctx.update_state(pre_upgrade_assertions=entries)
    failed = [entry for entry in entries
              if entry["status"] == checks_module.STATUS_FAIL]
    if failed:
        # Evaluate-all-then-abort: every entry was evaluated and
        # recorded; the reason names the failures (capped like the
        # assertions_pass check — the recorded entries carry the full
        # detail, and the summary/report list every failing one).
        quoted = "; ".join(f"{entry['id']}: {entry['detail']}"
                           for entry in failed[:3])
        if len(failed) > 3:
            quoted += f" (+{len(failed) - 3} more)"
        ctx.log(f"pre-upgrade assertions failed: "
                + ", ".join(entry["id"] for entry in failed))
        raise RunStop(
            VERDICT_FAIL,
            f"{len(failed)} of {len(entries)} pre-upgrade assertion(s) "
            f"failed: {quoted}",
        )
    ctx.log(f"pre-upgrade assertions passed ({len(entries)} "
            + ("entry" if len(entries) == 1 else "entries")
            + ") — proceeding to the upgrade")


# ---------------------------------------------------------------------------
# The upgrade phase (9): subjects, detached runner, poll loop, retries
# ---------------------------------------------------------------------------

#: Poll cadence of the upgrade attempt loop in seconds (proposal §5:
#: same cadence as the main.log tail).
POLL_INTERVAL = 2.0

#: apt-term.log line prefixes worth one progress substep each — the
#: beats of the package installation dpkg runs inside
#: ``cache.commit()``. Downloads never appear in apt-term.log (no
#: ``Get:`` lines), so the fetch window keeps its heartbeat-only
#: narration.
APT_TERM_NOTEWORTHY_PREFIXES = (
    "Unpacking", "Setting up", "Preparing to unpack",
    "Processing triggers", "Selecting previously", "dpkg:", "dpkg-deb:",
)

#: Longest stretch (seconds) without a substep event (from either
#: tail) before a liveness heartbeat substep is emitted — mirrors
#: :data:`BASELINE_HEARTBEAT_SECONDS`. Display only: it never extends
#: an attempt deadline nor replaces the poll loop's liveness checks.
UPGRADE_HEARTBEAT_SECONDS = 30.0

#: Attempt outcomes recorded in the run state (state.upgrade.attempts[]).
OUTCOME_SUCCESS = "success"
OUTCOME_FAILED = "failed"
OUTCOME_NO_UPGRADE = "no_upgrade"
OUTCOME_CANCELLED = "cancelled"
#: A stop was requested while the attempt was in flight (inc. "stop").
OUTCOME_STOPPED = "stopped"


def _stop_requested(ctx: PhaseContext) -> bool:
    """Whether an out-of-band stop was requested for this run (the
    ``stop-requested`` marker in the run dir — see
    :func:`upgrade_verify.state.request_stop`)."""
    return state_module.stop_requested(ctx.store.run_dir)


def _raise_stopped(ctx: PhaseContext, reason: str) -> RunStop:
    """Journal one ``log`` line and build the :class:`RunStop` that
    ends the run with verdict ``stopped`` at the calling checkpoint."""
    ctx.log("stop requested — ending the run with verdict 'stopped'")
    return RunStop(VERDICT_STOPPED, reason)


@dataclass(frozen=True)
class _AttemptResult:
    """What one upgrade attempt came to."""

    outcome: str
    exit_code: int | None = None
    error: str | None = None


def _emit_substep(ctx: PhaseContext, step_id: str, msg: str) -> None:
    """Record one upgrade sub-step (renders nested under the upgrade
    phase; see :mod:`upgrade_verify.checklist`)."""
    ctx.notify({
        "ts": state_module.now_iso(),
        "type": "substep",
        "phase": "upgrade",
        "substep": step_id,
        "msg": msg,
    })


def _read_runner_rc(instance: Any) -> tuple[str, Any]:
    """The runner's rc file, as ``(state, value)``.

    ``("present", int)`` — the attempt finished with that exit code;
    ``("malformed", text)`` — present but not parseable (or empty: a
    partial write — fails the attempt immediately, never hangs);
    ``("absent", None)`` — not written yet; ``("unreadable", None)`` —
    the container could not be exec'd into (stopped; the poll loop's
    liveness check reports the real problem).
    """
    from . import lxd, upgrader

    script = (f"if [ -f {upgrader.RUN_RC_PATH} ]; then "
              f"printf 'uv-rc:'; cat {upgrader.RUN_RC_PATH}; fi")
    try:
        result = lxd.run_command(instance, ["sh", "-c", script])
    except Exception:
        return ("unreadable", None)
    text = result.stdout
    marker = "uv-rc:"
    if not text.startswith(marker):
        return ("absent", None)
    content = text[len(marker):].strip()
    if not content:
        return ("malformed", "(empty)")
    try:
        return ("present", int(content))
    except ValueError:
        return ("malformed", content)


def _read_started_marker(instance: Any) -> bool | None:
    """Whether the runner's started marker exists; ``None`` when the
    check itself failed (transient — the poll loop keeps polling)."""
    from . import lxd, upgrader

    try:
        result = lxd.run_command(
            instance, ["sh", "-c", f"test -e {upgrader.RUN_STARTED_MARKER}"])
    except Exception:
        return None
    return result.exit_code == 0


def _parse_main_tail(text: str) -> tuple[str, int]:
    """The ``"<size>\\n---\\n<chunk>"`` exec output of a main.log read:
    the bytes past the offset, plus the file's current size."""
    head, _, rest = text.partition("\n")
    try:
        size = int(head.strip() or "0")
    except ValueError:
        return "", 0
    chunk = rest[4:] if rest.startswith("---\n") else ""
    return chunk, size


def _parse_tail_output(text: str) -> tuple[str, int, str, int]:
    """Parse the combined-tail exec output into
    ``(main_chunk, main_size, term_chunk, term_size)``.

    The script emits the apt-term tail first as base64 (a pty log —
    raw bytes, and its own choice of separators: ``\\r`` as well as
    ``\\n``), then the main.log tail raw in the plain
    ``<size>\\n---\\n<chunk>`` form. The sections are separated by
    header lines (``"uv-term <size>"`` / ``"uv-main <size>"``); the
    header text contains a space and a hyphen, characters the base64
    alphabet does not have, so a base64 line can never impersonate a
    header and the split is unambiguous whatever the logs contain.

    Output that does not start with the ``uv-term`` header is the
    plain main-only form (:func:`_parse_main_tail`) with no apt-term
    data — the same tolerance of empty or malformed exec results the
    original main.log tail had.
    """
    if not text.startswith("uv-term "):
        main = _parse_main_tail(text)
        return main[0], main[1], "", 0
    head, _, rest = text.partition("\n")
    try:
        term_size = int(head[len("uv-term "):].strip())
    except ValueError:
        return "", 0, "", 0
    # The base64 section runs to the "uv-main" header line; a base64
    # line cannot start with the header text (the hyphen and the
    # space are not in the base64 alphabet), so the FIRST header-like
    # line is ours. An empty term tail emits no b64 line at all.
    lines = rest.split("\n")
    main_index = next(
        (i for i, line in enumerate(lines)
         if line.startswith("uv-main ")), -1)
    if main_index < 0:
        # No main section (the exec output was cut short before the
        # header): no main data, but KEEP the already-parsed term size
        # — reporting 0 would make the caller treat the file as
        # truncated, reset the term offset and re-read (and re-emit)
        # the apt-term tail.
        return "", 0, "", term_size
    try:
        term_chunk = base64.b64decode("".join(lines[:main_index])) \
            .decode("utf-8", errors="replace")
    except ValueError:
        # binascii.Error (bad padding/characters) is a ValueError.
        term_chunk = ""
    main_section = (lines[main_index][len("uv-main "):] + "\n"
                    + "\n".join(lines[main_index + 1:]))
    main_chunk, main_size = _parse_main_tail(main_section)
    return main_chunk, main_size, term_chunk, term_size


def _tail_upgrade_logs(
    instance: Any, main_offset: int, term_offset: int
) -> tuple[str, int, str, int]:
    """Byte-offset tails of ``main.log`` AND ``apt-term.log`` in ONE
    exec: ``(main_chunk, main_size, term_chunk, term_size)``.

    Byte-offset tailing with the original main.log recipe (``wc -c``
    for the exact new offset, ``tail -c +N`` for the bytes past it),
    but both files at once — the poll tick must not double its LXD
    round-trips. The apt-term tail is base64-wrapped so its content
    cannot collide with the section separators (see
    :func:`_parse_tail_output`). A missing file yields no bytes and
    its previous offset (reported size 0) — the caller decides what
    a shrinking file means.
    """
    from . import lxd, upgrader

    script = (
        f'echo "uv-term $(wc -c < {upgrader.APT_TERM_LOG_PATH} '
        f'2>/dev/null || echo 0)"; '
        f'tail -c +{term_offset + 1} {upgrader.APT_TERM_LOG_PATH} '
        f'2>/dev/null | base64; '
        f'echo "uv-main $(wc -c < {upgrader.MAIN_LOG_PATH} '
        f'2>/dev/null || echo 0)"; '
        f'echo ---; '
        f'tail -c +{main_offset + 1} {upgrader.MAIN_LOG_PATH} '
        f'2>/dev/null || true'
    )
    result = lxd.run_command(instance, ["sh", "-c", script])
    return _parse_tail_output(result.stdout)


class _AptTermProgress:
    """Byte-offset ``apt-term.log`` tail → throttled progress substeps.

    The pty log separates progress fragments with ``\\r`` as well as
    ``\\n`` (``(Reading database ... 5%\\r...``), so the feed splits on
    both and keeps a trailing partial fragment buffered until one of
    them completes it. Only fragments starting with one of
    :data:`APT_TERM_NOTEWORTHY_PREFIXES` count; each :meth:`feed`
    returns at most ONE line — the most recent meaningful fragment —
    because apt emits roughly one such line per package (1000+ over a
    full upgrade) and the archived ``apt-term.log`` stays the complete
    record. The volume bound is therefore one event per poll tick
    (``POLL_INTERVAL`` = 2 s, so at most ~30 events per minute);
    intermediate lines may be dropped from the events.
    :meth:`flush` surfaces a trailing meaningful fragment at the
    attempt's end.
    """

    def __init__(self) -> None:
        self._pending = ""

    def reset(self) -> None:
        """Forget the buffered partial fragment (the log file was
        truncated/rotated)."""
        self._pending = ""

    def feed(self, chunk: str) -> str | None:
        """Buffer ``chunk``; the LAST meaningful complete fragment in
        it, or ``None`` when it added none."""
        self._pending += chunk
        fragments = re.split("[\r\n]", self._pending)
        self._pending = fragments.pop()  # partial tail — wait for its \r/\n
        return self._last_meaningful(fragments)

    def flush(self) -> str | None:
        """The buffered partial fragment, if it is meaningful."""
        line, self._pending = self._pending, ""
        return self._last_meaningful([line])

    @staticmethod
    def _last_meaningful(fragments: list[str]) -> str | None:
        for fragment in reversed(fragments):
            text = fragment.strip()
            if text.startswith(APT_TERM_NOTEWORTHY_PREFIXES):
                return text
        return None


def _poll_upgrade_attempt(
    ctx: PhaseContext,
    instance: Any,
    deadline: float,
    timeout_seconds: int,
    started: float | None = None,
) -> _AttemptResult:
    """The hardened poll loop (proposal §5) — no path polls forever.

    Every tick, in order: honour the phase's cancel event; observe the
    out-of-band stop marker (→ :data:`OUTCOME_STOPPED`, the caller
    archives and ends the run); read the
    runner's rc (present → done; malformed → immediate failure); tail
    ``main.log`` and ``apt-term.log`` incrementally (sub-step and
    throttled progress events); check container
    liveness (not Running, or the started marker vanished after being
    seen → immediate failure with an unrecoverable exit code); a
    heartbeat progress substep when nothing was emitted for
    :data:`UPGRADE_HEARTBEAT_SECONDS` (display only); finally the
    per-attempt deadline. Transient LXD errors are tolerated within
    the tick loop (the deadline still bounds the attempt).
    """
    from . import lxd, logparse, upgrader

    if started is None:
        started = time.monotonic()
    parser = logparse.IncrementalParser()
    apt_progress = _AptTermProgress()
    offset = 0
    term_offset = 0
    marker_seen = False
    transient_errors = 0
    last_substep = time.monotonic()

    def emitted() -> None:
        # Any substep (milestone, progress or heartbeat) resets the
        # heartbeat clock.
        nonlocal last_substep
        last_substep = time.monotonic()

    def tail() -> None:
        nonlocal offset, term_offset
        chunk, size, term_chunk, term_size = _tail_upgrade_logs(
            instance, offset, term_offset)
        if size < offset:
            # The log shrank (truncated/rotated, e.g. by a snapshot
            # restore): re-parse from the start on the next tick.
            offset = 0
            parser.reset()
        for step in parser.feed(chunk):
            _emit_substep(ctx, step.step_id, step.msg)
            emitted()
        offset = size
        if term_size < term_offset:
            # Same shrinking-file handling as main.log: forget the
            # partial fragment and re-read from the start.
            term_offset = 0
            apt_progress.reset()
        line = apt_progress.feed(term_chunk)
        if line is not None:
            _emit_phase_substep(ctx, "upgrade", line)
            emitted()
        term_offset = term_size

    def heartbeat() -> None:
        quiet = time.monotonic() - last_substep
        if quiet < UPGRADE_HEARTBEAT_SECONDS:
            return
        elapsed = time.monotonic() - started
        _emit_phase_substep(
            ctx, "upgrade",
            f"still working — no new log output for {quiet:.0f}s "
            f"(elapsed {_fmt_seconds(elapsed)})")
        emitted()

    while True:
        # REQUIRED (increment 4 review): observe the cancel event every
        # tick and abort immediately — no LXD call, no state write.
        if ctx.cancel_event.is_set():
            return _AttemptResult(OUTCOME_CANCELLED)
        # Out-of-band stop (inc. "stop"): same immediacy as the cancel
        # check — the attempt ends before any further LXD call, and
        # the caller archives the logs and raises RunStop.
        if _stop_requested(ctx):
            ctx.log("stop requested — ending the upgrade attempt at "
                    "its next checkpoint")
            return _AttemptResult(OUTCOME_STOPPED)

        rc_state, rc_value = _read_runner_rc(instance)
        if rc_state == "present":
            tail()
            for step in parser.flush():
                _emit_substep(ctx, step.step_id, step.msg)
                emitted()
            line = apt_progress.flush()
            if line is not None:
                _emit_phase_substep(ctx, "upgrade", line)
                emitted()
            return _AttemptResult("finished", exit_code=rc_value)
        if rc_state == "malformed":
            return _AttemptResult(
                OUTCOME_FAILED,
                error=f"the runner's rc file {upgrader.RUN_RC_PATH} is "
                      f"malformed: {rc_value!r}",
            )

        try:
            tail()
        except Exception:
            pass  # best-effort: the liveness check below reports the cause

        # Display-only liveness floor: even with both logs quiet (or
        # apt-term.log missing entirely), a heartbeat substep proves
        # the loop is alive. It never extends the deadline below and
        # never masks the liveness checks above.
        heartbeat()

        status: str | None
        try:
            status = lxd.instance_status(instance)
        except Exception as exc:
            transient_errors += 1
            if transient_errors == 1:
                ctx.log(f"transient LXD error while polling the upgrade "
                        f"(will keep retrying until the deadline): {exc}")
            status = None
        else:
            transient_errors = 0
        if status is not None and status != "Running":
            return _AttemptResult(
                OUTCOME_FAILED,
                error=f"container stopped/restarted mid-upgrade "
                      f"(state={status}); exit code unrecoverable "
                      f"(/run is tmpfs)",
            )
        if status == "Running":
            present = _read_started_marker(instance)
            if present:
                marker_seen = True
            elif present is False and marker_seen:
                return _AttemptResult(
                    OUTCOME_FAILED,
                    error="the container rebooted mid-upgrade (the "
                          "started marker vanished from /run); exit code "
                          "unrecoverable",
                )

        if time.monotonic() >= deadline:
            return _AttemptResult(
                OUTCOME_FAILED,
                error=f"upgrade attempt timed out after "
                      f"{manifest_module.format_duration(timeout_seconds)}",
            )
        time.sleep(POLL_INTERVAL)


def _vm_logs_reachable(ctx: PhaseContext, instance: Any, number: int) -> bool:
    """Whether a VM's logs can be pulled right now; try to make it so.

    The LXD files API only works on a RUNNING VM with a live agent
    (unlike a stopped container, which still allows host-side reads) —
    a VM that died mid-attempt cannot be read as-is. This best-effort
    gate attempts one bounded restart (stop a half-dead VM first, then
    start + wait for the agent, both bounded by the agent timeout); a
    VM that cannot be revived is reported with a clear warning and the
    caller skips the per-file pulls (the attempt's rc record is still
    archived — it is written host-side). The restart does not touch
    the disk: the pre-upgrade snapshot restore that may follow is what
    reverts state, strictly after this archive.
    """
    from . import lxd

    def agent_alive() -> bool:
        # An exec proves the agent is up, which is exactly what the
        # files API needs (an agent-dead VM fails exec and files alike).
        try:
            return lxd.run_command(instance, ["echo", "ok"]).exit_code == 0
        except Exception:
            return False

    if agent_alive():
        return True
    ctx.log(f"attempt {number}: the virtual machine is stopped or its "
            "LXD agent is down — attempting a bounded restart so its "
            "logs can be pulled")
    try:
        try:
            status = lxd.instance_status(instance)
        except Exception:
            status = None
        if status in ("Running", "Frozen"):
            # Running-but-agent-dead: power it off before restarting.
            lxd.stop_instance(instance)
        lxd.start_instance(instance)  # start + bounded agent wait
    except Exception as exc:
        ctx.log(
            f"attempt {number}: WARNING — could not restart the virtual "
            f"machine for the log archive ({exc}); its logs cannot be "
            f"pulled while the VM is down (files API needs a running, "
            "agent-alive VM) — archiving only the host-side rc record",
            level="warning",
        )
        return False
    return True


def _archive_attempt_logs(
    ctx: PhaseContext, instance: Any, number: int, *, rc_text: str
) -> None:
    """Best-effort archive of one attempt's evidence to
    ``logs/attempt-N/``: the runner's rc, ``main.log`` and companions,
    the subject's stdout (proposal §5 RunDir).

    Runs for EVERY attempt (including the final one) and — on retries —
    strictly BEFORE the pre-upgrade snapshot restore, which would
    otherwise destroy the attempt's logs. The log files live on the
    root fs, so the LXD files API can pull them even from a stopped
    container (probe-verified); a VM, however, is only readable while
    running with a live agent — :func:`_vm_logs_reachable` handles that
    case (bounded restart attempt, else a clear warning).
    """
    from . import lxd, upgrader

    prefix = f"attempt-{number}"
    ctx.store.write_log(f"{prefix}/rc", rc_text + "\n")
    pullable = (True if ctx.manifest.lxd.type != "vm"
                else _vm_logs_reachable(ctx, instance, number))
    if pullable:
        for name in upgrader.ARCHIVED_LOG_NAMES:
            try:
                data = lxd.pull_file(
                    instance, f"{upgrader.DIST_UPGRADE_LOG_DIR}/{name}")
            except Exception as exc:
                ctx.log(f"attempt {number}: could not pull {name} "
                        f"(best-effort archive): {exc}")
                continue
            if data is not None:
                ctx.store.write_log(
                    f"{prefix}/{name}", data.decode("utf-8", errors="replace"))
    # dpkg-progress logs are only reachable via exec (glob), which
    # needs a running instance — best-effort, concatenated per file.
    try:
        status = lxd.instance_status(instance)
    except Exception:
        status = None
    if status == "Running" and pullable:
        script = ("for f in " + upgrader.DIST_UPGRADE_LOG_DIR +
                  "/dpkg-progress.*.log; do "
                  '[ -f "$f" ] && { echo "=== $f"; cat "$f"; }; done')
        result = lxd.run_command(instance, ["sh", "-c", script])
        if result.stdout.strip():
            ctx.store.write_log(f"{prefix}/dpkg-progress.log", result.stdout)
    ctx.log(f"attempt {number} logs archived to logs/{prefix}/")


def _capture_local_subject(ctx: PhaseContext, checkout: str,
                           number: int) -> None:
    """Record the local checkout's identity at the delivery moment
    (spec C): git repo/commit/branch/dirty (best-effort — a non-git
    checkout or a missing ``git`` binary records the digest only) plus
    the payload digest, and the stored diff at
    ``subject/local.diff`` when the tree is dirty. The capture never
    fails the delivery: any failure logs and records what it got.
    """
    from . import upgrader

    subject: dict[str, Any] = {"type": "local"}
    try:
        subject["digest"] = upgrader.payload_digest(checkout)
    except (OSError, upgrader.SubjectError) as exc:
        ctx.log(f"attempt {number}: could not digest the local subject "
                f"(best-effort): {exc}")
        subject["digest"] = None
    identity = upgrader.git_identity(checkout)
    if identity is not None:
        subject.update(identity)
        if identity["dirty"]:
            diff = upgrader.git_diff(checkout)
            if diff is not None:
                ctx.store.write_file(state_module.SUBJECT_DIFF_RELATIVE,
                                     diff)
                subject["diff"] = state_module.SUBJECT_DIFF_RELATIVE
    # Overwrites any earlier attempt's capture: the identity of the
    # payload at the final delivery is what the run reports (spec C).
    ctx.update_state(subject=subject)
    if identity is None:
        git_state = "not a git checkout"
    else:
        git_state = (f"git {identity['commit']} on {identity['branch']}, "
                     + ("dirty" if identity["dirty"] else "clean"))
    ctx.log(f"attempt {number}: subject identity recorded — {git_state}, "
            f"payload sha256:{subject['digest']}")


def _deliver_local_subject(
    ctx: PhaseContext, instance: Any, number: int
) -> None:
    """Tar the checkout on the host, push it, extract it to ``/subject``
    (proposal §2.5). Runs per attempt: a retry's snapshot restore also
    reverts the previous delivery. Each delivery captures the
    checkout's subject identity first (spec C: identity at the delivery
    moment), overwriting the previous attempt's capture."""
    from . import lxd, upgrader

    local = ctx.manifest.upgrade.local
    assert local is not None  # validated at manifest load
    try:
        tarball = upgrader.tar_local_subject(local.dir)
    except upgrader.SubjectError as exc:
        raise PhaseError(str(exc)) from exc
    _capture_local_subject(ctx, local.dir, number)
    ctx.log(f"attempt {number}: pushing the local subject "
            f"({len(tarball)} bytes) into the container")
    try:
        lxd.push_file(instance, upgrader.SUBJECT_TARBALL_PATH, tarball)
    except Exception as exc:
        raise PhaseError(
            f"cannot push the local subject into the container "
            f"(path {upgrader.SUBJECT_TARBALL_PATH}): {exc}"
        ) from exc
    result = lxd.run_command(instance, ["sh", "-c",
        f"mkdir -p {upgrader.SUBJECT_DIR} && "
        f"tar -xzf {upgrader.SUBJECT_TARBALL_PATH} -C "
        f"{upgrader.SUBJECT_DIR}"])
    if result.exit_code != 0:
        raise PhaseError(
            f"extracting the local subject in the container failed with "
            f"exit code {result.exit_code}: {result.stderr.strip()}"
        )
    ctx.log(f"attempt {number}: local subject delivered to "
            f"{upgrader.SUBJECT_DIR}")


def _exec_or_phase_error(
    instance: Any, argv: list[str], *, what: str
) -> Any:
    """Run one container command, wrapping any raw LXD error in a
    :class:`PhaseError` with a clear message (the poll loop is the
    component designed to diagnose a dead container mid-attempt; these
    calls run before/around it and must not leak cryptic API errors)."""
    from . import lxd

    try:
        return lxd.run_command(instance, argv)
    except Exception as exc:
        raise PhaseError(f"{what} failed: {exc}") from exc


def _run_upgrade_attempt(
    ctx: PhaseContext,
    instance: Any,
    command: manifest_module.UpgraderCommand,
    number: int,
    timeout_seconds: int,
    record: dict[str, Any],
) -> _AttemptResult:
    """One upgrade attempt inside the per-attempt deadline.

    No-op preflight (published/proposed only) → local delivery (local
    only) → detached runner launch → the poll loop → the per-attempt
    log archive. ``record`` (the run-state entry) is updated with the
    attempt's outcome; on cancellation nothing further is touched — the
    executor has already failed the phase. On an out-of-band stop
    (inc. "stop") the attempt is still archived — with the stopped rc
    text — and ends with outcome ``stopped``; no retry restore follows.
    """
    from . import upgrader

    started = time.monotonic()
    deadline = started + timeout_seconds

    def finish(outcome: str, *, exit_code: int | None = None,
               error: str | None = None) -> _AttemptResult:
        record.update(outcome=outcome, exit_code=exit_code, error=error,
                      duration=round(time.monotonic() - started, 1))
        return _AttemptResult(outcome, exit_code, error)

    def cancelled() -> bool:
        return ctx.cancel_event.is_set()

    ctx.log(f"attempt {number}: started")

    # -- no-op preflight (published/proposed only; the local subject's
    #    no-op case was excluded at manifest load via Sources:From) ----
    preflight = upgrader.preflight_argv(ctx.manifest)
    if preflight is not None:
        ctx.log(f"attempt {number}: no-op preflight ({' '.join(preflight)})")
        result = _exec_or_phase_error(
            instance, preflight, what=f"the no-op preflight "
            f"({' '.join(preflight)})")
        ctx.store.write_log(
            f"attempt-{number}/preflight.log",
            _format_command_log(preflight, None, result))
        if cancelled():
            return finish(OUTCOME_CANCELLED)
        if result.exit_code == 1:
            detail = " ".join(result.stdout.split()) or "no new release found"
            return finish(
                OUTCOME_NO_UPGRADE,
                error=f"{' '.join(preflight)} reported no new release: "
                      f"{detail}",
            )
        if result.exit_code != 0:
            return finish(
                OUTCOME_FAILED,
                error=f"the no-op preflight failed with exit code "
                      f"{result.exit_code} (output in "
                      f"logs/attempt-{number}/preflight.log)",
            )

    # -- local subject delivery (per attempt: a retry's snapshot
    #    restore also reverts the previous delivery) --------------------
    if ctx.manifest.upgrade.upgrader == "local":
        _deliver_local_subject(ctx, instance, number)
        if cancelled():
            return finish(OUTCOME_CANCELLED)

    # -- launch the detached runner (returns immediately) ---------------
    _exec_or_phase_error(
        instance,
        ["sh", "-c",
         f"rm -f {upgrader.RUN_RC_PATH} {upgrader.RUN_STARTED_MARKER}"],
        what="clearing the previous attempt's runner markers")
    launch = _exec_or_phase_error(
        instance, upgrader.launch_argv(command),
        what="launching the detached runner")
    if launch.exit_code != 0:
        return finish(
            OUTCOME_FAILED,
            error=f"launching the detached runner failed with exit code "
                  f"{launch.exit_code}: {launch.stderr.strip()}",
        )
    ctx.log(f"attempt {number}: subject launched detached — polling "
            f"{upgrader.RUN_RC_PATH} every {POLL_INTERVAL:.0f}s "
            f"(deadline {manifest_module.format_duration(timeout_seconds)})")

    # -- the poll loop (bounded; observes the cancel event and the
    #    out-of-band stop marker) ------------------------------------------
    poll = _poll_upgrade_attempt(ctx, instance, deadline, timeout_seconds,
                                 started=started)
    if cancelled():
        return finish(OUTCOME_CANCELLED)

    if poll.outcome == OUTCOME_STOPPED:
        # A stop was requested mid-attempt (inc. "stop"). The "every
        # attempt archives" invariant still holds — with the stop
        # reason in place of an exit code — and NO retry snapshot
        # restore follows: the run ends with verdict `stopped`.
        _archive_attempt_logs(
            ctx, instance, number, rc_text="stopped (stop requested)")
        return finish(
            OUTCOME_STOPPED,
            error="stop requested while the upgrade attempt was in "
                  "flight",
        )

    if poll.outcome == "finished":
        exit_code = poll.exit_code
        _emit_substep(ctx, "finished",
                      f"upgrade process exited with code {exit_code}")
        _archive_attempt_logs(ctx, instance, number,
                              rc_text=str(exit_code))
        ctx.log(f"attempt {number}: subject exited with code {exit_code}")
        if exit_code == 0:
            return finish(OUTCOME_SUCCESS, exit_code=0)
        return finish(
            OUTCOME_FAILED, exit_code=exit_code,
            error=f"the upgrade attempt {number} failed: the subject "
                  f"exited with code {exit_code} (logs in "
                  f"logs/attempt-{number}/)",
        )

    # container stopped / restarted / malformed rc / deadline exceeded:
    # all immediate-failure paths — the rc is unrecoverable, so the
    # archive records why instead of a code.
    _archive_attempt_logs(
        ctx, instance, number, rc_text=f"unknown ({poll.error})")
    return finish(OUTCOME_FAILED, error=poll.error)


def _capture_published_subject(
    ctx: PhaseContext, instance: Any, manifest: Manifest
) -> None:
    """Record the installed upgrader's package version + channel (spec C).

    ``dpkg-query -W -f='${Version}' ubuntu-release-upgrader-core`` in
    the container, once at upgrade-phase start — post-baseline,
    pre-launch: the baseline's ``full-upgrade`` can upgrade the package
    after preconditions, and what must be recorded is the version the
    attempt actually runs. Best-effort: a failed query (the package
    may not be installed in a minimal image) records ``version: null``
    and never fails the phase.
    """
    from . import lxd

    version: str | None = None
    try:
        result = lxd.run_command(instance, [
            "dpkg-query", "-W", "-f=${Version}",
            "ubuntu-release-upgrader-core",
        ])
    except Exception as exc:
        ctx.log(f"upgrade phase: cannot determine the upgrader package "
                f"version (best-effort): {exc}")
    else:
        if result.exit_code == 0:
            version = result.stdout.strip() or None
        if version is None:
            detail = result.stderr.strip() or "no version reported"
            ctx.log("upgrade phase: cannot determine the upgrader package "
                    "version (best-effort): dpkg-query exited with code "
                    f"{result.exit_code} ({detail})")
    if manifest.upgrade.upgrader == "proposed":
        channel = "proposed pocket"
    else:
        channel = "release pocket"
    ctx.update_state(subject={
        "type": manifest.upgrade.upgrader,
        "channel": channel,
        "version": version,
    })
    ctx.log(f"upgrade phase: subject identity recorded — "
            f"do-release-upgrade {version or '?'} ({channel})")


def _phase_upgrade(ctx: PhaseContext) -> None:
    """Run the subject, retrying from the pre-upgrade snapshot.

    Per attempt (bounded by ``timeouts.upgrade``): the no-op preflight
    (published/proposed), the local delivery (local), the detached
    runner and the poll loop; every attempt's logs are archived to
    ``logs/attempt-N/`` before any snapshot restore. The subject's
    identity is recorded into the run state (spec C) — for
    published/proposed once at phase start (the installed
    ``do-release-upgrade`` package version + channel, post-baseline,
    pre-launch), for local per delivery (git fields + payload digest,
    the final attempt's capture prevailing). A ``-c`` no-op
    stops the whole run cleanly (verdict ``no_upgrade``); an exhausted
    retry budget fails the phase with the last attempt's error. An
    out-of-band stop (inc. "stop") ends the run cleanly with verdict
    ``stopped`` — mid-attempt (the poll observes it) or between
    attempts (the loop head observes it before any retry restore).
    """
    from . import lxd, upgrader

    instance = _require_instance(ctx)
    manifest = ctx.manifest
    command = upgrader.subject_command(manifest)
    max_attempts = 1 + manifest.retries
    per_attempt = manifest.timeouts.upgrade
    no_op_detection = (
        "manifest-based (the local subject's Sources:From is checked "
        "at manifest load)"
        if manifest.upgrade.upgrader == "local"
        else "runtime (do-release-upgrade -c preflight)"
    )
    attempts: list[dict[str, Any]] = []

    def persist_upgrade(**extra: Any) -> None:
        ctx.update_state(upgrade={
            "argv": command.argv,
            "cwd": command.cwd,
            "env": dict(command.env),
            "no_op_detection": no_op_detection,
            "attempts": attempts,
            "attempts_used": len(attempts),
            "retried": len(attempts) > 1,
            "exit_code": None,
            **extra,
        })

    persist_upgrade()
    ctx.log(f"upgrade phase: subject '{command.argv[0]}', up to "
            f"{max_attempts} attempt(s) (retries: {manifest.retries}), "
            f"per-attempt timeout "
            f"{manifest_module.format_duration(per_attempt)}")

    # -- subject identity, published/proposed (spec C): captured once,
    #    at phase start (post-baseline, pre-launch — see the capture
    #    helper). The guards mirror the attempt-loop head so a
    #    cancelled/already-stopped phase records nothing and execs
    #    nothing; the local subject's identity is captured per attempt
    #    by its delivery instead.
    if (not ctx.cancel_event.is_set()
            and not _stop_requested(ctx)
            and manifest.upgrade.upgrader != "local"):
        _capture_published_subject(ctx, instance, manifest)

    last_error = "the upgrade failed"
    for number in range(1, max_attempts + 1):
        if ctx.cancel_event.is_set():
            return  # the executor already failed this phase (timeout)
        if _stop_requested(ctx):
            # Out-of-band stop (inc. "stop") observed at the attempt-
            # loop head — BEFORE the retry snapshot restore, so a
            # stopped run never reverts the container it is about to
            # leave behind for `restore pre`/`compare`.
            raise _raise_stopped(
                ctx, f"stop requested before attempt {number} started")
        if number > 1:
            ctx.log(f"attempt {number}/{max_attempts}: restoring the "
                    f"pre-upgrade snapshot first (the failed attempt's "
                    f"logs were archived before this restore)")
            try:
                lxd.restore_snapshot(instance, lxd.SNAPSHOT_PRE_UPGRADE)
            except Exception as exc:
                raise PhaseError(
                    f"cannot restore snapshot "
                    f"'{lxd.SNAPSHOT_PRE_UPGRADE}' before retrying the "
                    f"upgrade: {exc}"
                ) from exc
        record: dict[str, Any] = {
            "n": number, "outcome": None, "exit_code": None,
            "error": None, "duration": None,
            "logs": f"logs/attempt-{number}",
        }
        attempts.append(record)
        persist_upgrade()
        result = _run_upgrade_attempt(
            ctx, instance, command, number, per_attempt, record)
        persist_upgrade()
        if ctx.cancel_event.is_set():
            return
        if result.outcome == OUTCOME_SUCCESS:
            persist_upgrade(exit_code=result.exit_code)
            return
        if result.outcome == OUTCOME_NO_UPGRADE:
            raise RunStop(VERDICT_NO_UPGRADE,
                          result.error or "the subject reported no new "
                          "release")
        if result.outcome == OUTCOME_STOPPED:
            # Mid-attempt stop (inc. "stop"): the attempt's logs were
            # archived by the attempt itself; end the run cleanly.
            raise RunStop(VERDICT_STOPPED,
                          result.error or "stop requested while the "
                          "upgrade attempt was in flight")
        last_error = result.error or last_error
        ctx.log(f"attempt {number} failed: {last_error}")
    raise PhaseError(last_error)


# ---------------------------------------------------------------------------
# Health probe (13): container Running, shell reachable, systemd up
# ---------------------------------------------------------------------------

#: Poll cadence of the health probe in seconds (mirrors POLL_INTERVAL).
PROBE_INTERVAL = 2.0

#: One probe attempt: PID 1's name plus systemd's system state, in one
#: exec — a successful exec is itself the "shell is reachable" proof.
#: ``systemctl is-system-running`` exits 0 for ``running`` and 1 for
#: ``degraded`` (both acceptable: a failed non-essential unit is normal
#: in containers — the spec notes snapd is unreliable there).
HEALTH_PROBE_SCRIPT = "cat /proc/1/comm; echo ---; systemctl is-system-running"

#: ``systemctl is-system-running`` states that count as "up".
_PROBE_OK_STATES = ("running", "degraded")


def _phase_health_probe(ctx: PhaseContext) -> None:
    """Confirm the container is Running, a shell is reachable and
    systemd came up — pragmatically, without over-asserting.

    Polls ``systemctl is-system-running`` every :data:`PROBE_INTERVAL`
    seconds (the container may still be booting after the reboot
    emulation; ``starting``/transient exec failures are tolerated)
    until the system state is ``running`` or ``degraded``, bounded by
    ``timeouts.probe`` (the executor's safety net sits above it — see
    :data:`upgrade_verify.manifest.PROBE_PHASE_OVERHEAD`). The result is
    recorded in the run state (the ``health_probe`` check's input).
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    instance = _require_instance(ctx)
    name = ctx.state["instance"]
    status = lxd.instance_status(instance)
    if status != "Running":
        raise PhaseError(
            f"health probe: container '{name}' is not Running after the "
            f"post-upgrade reboot (status: {status})"
        )
    ctx.log(f"health probe: container '{name}' is Running — waiting for "
            "systemd to come up")
    deadline = time.monotonic() + ctx.manifest.timeouts.probe
    observed = "unreachable"
    pid1 = ""
    while True:
        if ctx.cancel_event.is_set():
            return  # the executor already failed this phase (timeout)
        if _stop_requested(ctx):
            # Out-of-band stop (inc. "stop") at the probe loop head —
            # no further exec against the container.
            raise _raise_stopped(
                ctx, "stop requested while the health probe was "
                     "waiting for systemd")
        try:
            result = lxd.run_command(
                instance, ["sh", "-c", HEALTH_PROBE_SCRIPT])
        except Exception as exc:
            # The container can be mid-start after the reboot emulation:
            # exec failures are transient here; the deadline bounds them.
            observed = f"exec failed ({exc})"
        else:
            head, _, tail = result.stdout.partition("---")
            pid1 = head.strip()
            system_state = tail.strip()
            observed = system_state or f"exit code {result.exit_code}"
            if system_state in _PROBE_OK_STATES:
                detail = (f"container Running; shell reachable; systemd "
                          f"system state: {system_state}"
                          + (f" (PID 1: {pid1})" if pid1 else ""))
                ctx.update_state(health_probe={
                    "status": "pass",
                    "system_state": system_state,
                    "pid1": pid1,
                    "detail": detail,
                })
                ctx.log(f"health probe passed: systemd system state "
                        f"'{system_state}'")
                return
        if time.monotonic() >= deadline:
            raise PhaseError(
                f"health probe: the container did not come up within "
                f"{manifest_module.format_duration(ctx.manifest.timeouts.probe)} "
                f"(last observed: {observed})"
            )
        time.sleep(PROBE_INTERVAL)


# ---------------------------------------------------------------------------
# Checks + assertions (14): post-state collection, then the fixed checks
# ---------------------------------------------------------------------------


def _read_final_main_log(ctx: PhaseContext, attempt: int) -> str | None:
    """The final upgrade attempt's archived ``main.log`` text, or ``None``
    when it was never archived (check #7's input)."""
    if attempt < 1:
        return None
    path = ctx.store.logs_path / f"attempt-{attempt}" / "main.log"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _phase_checks(ctx: PhaseContext) -> None:
    """Collect the post-upgrade state, then run the checks+assertions.

    The results are recorded in the run state (``checks`` /
    ``assertions``) — every check and assertion individually — and a
    failing check does NOT fail the phase: the verdict phase combines
    them. Only a broken phase itself (unreachable container, missing
    pre-state) raises.
    """
    from . import checks as checks_module  # lazy: avoid an import cycle
    from . import compare, lxd  # lazy like every phase behaviour

    instance = _require_instance(ctx)
    ctx.log("collecting the post-upgrade state (os-release, sources, "
            "packages)")
    try:
        post = compare.collect_state(instance)
        compare.write_state_file(ctx.store, "post", post)
    except compare.StateCollectionError as exc:
        raise PhaseError(str(exc)) from exc
    ctx.log("post-upgrade state collected to states/post.json")
    try:
        pre = compare.load_state_file(
            compare.state_file_path(ctx.store.run_dir, "pre"))
    except compare.StateCollectionError as exc:
        raise PhaseError(
            f"cannot evaluate the checks: {exc}"
        ) from exc

    # Live evidence: dpkg --audit (transient exec failures still yield
    # a meaningful check result rather than a phase error).
    try:
        audit = lxd.run_command(instance, ["dpkg", "--audit"])
    except Exception as exc:
        ctx.log(f"dpkg --audit could not run: {exc}")
        audit = None

    # Live evidence: the post-upgrade pending-upgrade queries (same
    # transient-exec handling — a failure yields a failing check, not
    # a phase error). LC_ALL=C pins apt's output format: the strict
    # parsers in checks expect the plain ``Listing...`` header and
    # the unlocalized upgradable-line shape.
    try:
        upgradable = lxd.run_command(
            instance, ["apt", "list", "--upgradable"],
            environment={"LC_ALL": "C"})
    except Exception as exc:
        ctx.log(f"'apt list --upgradable' could not run: {exc}")
        upgradable = None
    try:
        holds = lxd.run_command(
            instance, ["apt-mark", "showhold"],
            environment={"LC_ALL": "C"})
    except Exception as exc:
        ctx.log(f"'apt-mark showhold' could not run: {exc}")
        holds = None

    attempt = int((ctx.state.get("upgrade") or {}).get("attempts_used") or 0)
    main_log = _read_final_main_log(ctx, attempt)
    check_results, assertion_results = checks_module.run_checks(
        ctx.manifest,
        pre=pre,
        post=post,
        run_state=ctx.state,
        audit=audit,
        upgradable=upgradable,
        holds=holds,
        main_log_text=main_log,
        exec_fn=lambda argv: lxd.run_command(instance, argv),
    )
    checks = [
        {"id": entry.id, "status": entry.status, "detail": entry.detail}
        for entry in check_results
    ]
    assertions = [
        {"id": entry.id, "status": entry.status, "detail": entry.detail}
        for entry in assertion_results
    ]
    ctx.update_state(checks=checks, assertions=assertions)
    failed = [c["id"] for c in checks if c["status"] == checks_module.STATUS_FAIL]
    failed += [a["id"] for a in assertions
               if a["status"] == checks_module.STATUS_FAIL]
    if failed:
        ctx.log(f"checks completed — failing: {', '.join(failed)}")
    else:
        ctx.log("checks completed — everything enabled passed")


# ---------------------------------------------------------------------------
# Verdict (15): combine the checks+assertions into the run's verdict
# ---------------------------------------------------------------------------


def _phase_verdict(ctx: PhaseContext) -> None:
    """Combine the recorded checks and assertions into the verdict.

    ``pass`` only when no check and no assertion failed (``warn`` is
    acceptable); ``fail`` otherwise. The verdict is recorded in the run
    state — the executor picks it up as the run's authoritative verdict
    (all phases done) and the CLI materializes ``result.json`` and the
    summary from the completed state afterwards.
    """
    from . import checks as checks_module  # lazy: avoid an import cycle

    checks = ctx.state.get("checks") or []
    assertions = ctx.state.get("assertions") or []
    verdict = checks_module.verdict_from(checks, assertions)
    ctx.update_state(verdict=verdict)
    ctx.log(f"verdict: {verdict}")


#: Phase id -> behaviour. Phases without an entry stop the run cleanly
#: (verdict ``aborted``) until their increment registers them here.
_BEHAVIOURS: dict[str, Callable[[PhaseContext], None]] = {
    "provision": _phase_provision,
    "flavour": _phase_flavour,
    "hooks_after_provision": _make_hook_phase("after_provision"),
    "preconditions": _phase_preconditions,
    "baseline": _phase_baseline,
    "reboot_baseline": _phase_reboot,
    "hooks_after_baseline": _make_hook_phase("after_baseline"),
    "snapshot_pre_upgrade": _make_snapshot_phase("pre"),
    "pre_upgrade_assertions": _phase_pre_upgrade_assertions,
    "upgrade": _phase_upgrade,
    "snapshot_post_upgrade": _make_snapshot_phase("post"),
    "hooks_after_upgrade": _make_hook_phase("after_upgrade"),
    "reboot_post_upgrade": _phase_reboot,
    "health_probe": _phase_health_probe,
    "checks": _phase_checks,
    "verdict": _phase_verdict,
}


def phase_specs(manifest: Manifest) -> list[PhaseSpec]:
    """The pipeline's plan data with behaviour attached (data-driven)."""
    budgets = manifest_module.phase_budgets(manifest)
    return [
        PhaseSpec(
            id=phase.id,
            title=phase.title,
            timeout=phase.timeout,
            run=_BEHAVIOURS.get(phase.id),
            budget=budgets[phase.id],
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
                # The phase's real budget in seconds (spec G), recorded
                # at run start — the run's very first state write — so
                # `status`/`status --watch` can render the running
                # phase's `elapsed / budget` without the manifest.
                # ``None`` = no budget (the flavour phase).
                "budget": spec.budget,
            }
            for spec in self.specs
        ]

    # -- event/state plumbing ----------------------------------------------

    def _notify(self, event: dict[str, Any]) -> None:
        """Append + emit an event WITHOUT the PhaseContext cancel guard.

        The executor owns the run's lifecycle bookkeeping, so it must
        stay able to record a timeout failure (and the skips/finish that
        follow) even though it just set the cancel event that silences
        the abandoned worker (which uses the guarded
        :meth:`PhaseContext.notify`).
        """
        self.ctx.store.append_event(event)
        if self.ctx.emit is not None:
            self.ctx.emit(event)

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
            # The start time the live checklist renders the running
            # line's elapsed figure from (spec G); without it the
            # elapsed column stays the bare `…` placeholder.
            "started_at": entry["started_at"],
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

    def _run_phase(
        self, spec: PhaseSpec
    ) -> tuple[str | None, float, bool, RunStop | None]:
        """Execute one phase; ``(error, duration, is_abort, stop)``.

        ``error`` is ``None`` on success. ``is_abort`` marks the clean,
        self-reported stop at a not-yet-implemented phase. ``stop`` is
        a :class:`RunStop` when the phase asked to end the run cleanly
        with a specific verdict (the phase still counts as ``done``).
        """
        if spec.run is None:
            return NOT_IMPLEMENTED_MESSAGE, 0.0, True, None
        started = time.monotonic()
        try:
            self._run_with_timeout(spec)
        except RunStop as exc:
            return None, time.monotonic() - started, False, exc
        except TimeoutError as exc:
            return str(exc), time.monotonic() - started, False, None
        except Exception as exc:
            return _describe_error(exc), time.monotonic() - started, False, None
        return None, time.monotonic() - started, False, None

    # -- the pipeline itself -------------------------------------------------

    def execute(self) -> str:
        """Run all phases in order; persist everything; return the verdict.

        * a phase succeeds → ``done``;
        * a phase raises or times out → ``failed`` (error recorded),
          the remaining phases are marked ``skipped``, verdict ``fail``;
        * a phase is not implemented → ``failed`` with the clearly
          temporary :data:`NOT_IMPLEMENTED_MESSAGE`, remaining phases
          ``skipped``, verdict ``aborted``;
        * a phase raises :class:`RunStop` → ``done``, remaining phases
          ``skipped``, the run finishes cleanly with the carried verdict
          (the upgrade phase's ``no_upgrade`` path; the pre-upgrade
          assertions phase's ``fail`` when an entry failed; from inc.
          "stop" also the ``stopped`` verdict the marker checkpoints
          raise);
        * an out-of-band stop is requested (the ``stop-requested``
          marker) → observed at the phase-loop head: that phase never
          begins, all remaining phases are ``skipped`` and the run
          finishes cleanly with verdict ``stopped``;
        * all phases succeed → verdict ``pass`` (from increment 7 on,
          the verdict phase may instead record ``fail``/``no_upgrade``
          in the run state itself — that value wins).
        """
        state = self.ctx.state
        verdict = VERDICT_PASS
        stop: RunStop | None = None
        for index, spec in enumerate(self.specs):
            if _stop_requested(self.ctx):
                # Out-of-band stop (inc. "stop") at the phase-loop head:
                # this phase never begins (the in-flight blocking call
                # of the previous phase has returned), the rest never
                # runs — the run ends with verdict `stopped`.
                self.ctx.log("stop requested — ending the run before "
                             f"phase '{spec.id}'")
                stop = RunStop(
                    VERDICT_STOPPED,
                    f"stop requested — the run ends before phase "
                    f"'{spec.id}'",
                )
                self._complete(index, spec, PHASE_SKIPPED)
                self._skip_rest(index)
                break
            self._begin(index, spec)
            error, duration, is_abort, phase_stop = self._run_phase(spec)
            if error is None:
                self._complete(index, spec, PHASE_DONE, duration=duration)
                if phase_stop is not None:
                    stop = phase_stop
                    self._skip_rest(index)
                    break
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
        if stop is not None:
            verdict = stop.verdict
            state["verdict_reason"] = stop.reason
        state["finished_at"] = state_module.now_iso()
        state["verdict"] = verdict
        self._persist()
        event: dict[str, Any] = {
            "ts": state_module.now_iso(),
            "type": "run",
            "status": "finished",
            "verdict": verdict,
        }
        if stop is not None:
            event["reason"] = stop.reason
        self._notify(event)
        return verdict

    def finalize_stopped(self, reason: str) -> str:
        """Finish the run as ``stopped`` after an out-of-band
        interruption — the Ctrl-C path of ``run`` (inc. "stop").

        The caller has already set the context's cancel event (the
        abandoned phase worker is thereby silenced). This method leaves
        state.json/events.jsonl exactly as a normally finished run: the
        phase that was in flight is failed with ``reason`` (the
        :meth:`Pipeline.execute` contract cannot be used — the worker
        thread was interrupted, not the phase callable), the remaining
        phases are ``skipped``, the verdict is ``stopped`` with
        ``finished_at`` set and the final ``run`` event is appended —
        so the CLI can build ``result.json`` from the coherent state
        afterwards. A second Ctrl-C during this finalization is not
        caught: it exits immediately.
        """
        state = self.ctx.state
        current = state.get("current_phase")
        index = next(
            (i for i, s in enumerate(self.specs) if s.id == current), -1
        )
        if index >= 0:
            self._complete(index, self.specs[index], PHASE_FAILED,
                           error=reason)
            self._skip_rest(index)
        else:
            # No phase was in flight (interrupted between phases): all
            # of them are pending — everything is skipped.
            self._skip_rest(-1)
        state["verdict_reason"] = reason
        state["finished_at"] = state_module.now_iso()
        state["verdict"] = VERDICT_STOPPED
        self._persist()
        self._notify({
            "ts": state_module.now_iso(),
            "type": "run",
            "status": "finished",
            "verdict": VERDICT_STOPPED,
            "reason": reason,
        })
        return VERDICT_STOPPED
