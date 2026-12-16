"""Unit tests for the pipeline executor (:mod:`upgrade_verify.pipeline`).

Hermetic: phases run against trivial callables, and the provision,
hooks, preconditions, baseline and reboot phases run against the fake
pylxd client — no LXD, no network (the only socket is the fake
events stream's in-process socketpair).
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path

import pytest

from upgrade_verify import checklist
from upgrade_verify import lxd
from upgrade_verify import manifest as manifest_module
from upgrade_verify import pipeline, sources as sources_module
from upgrade_verify import state as state_module
from upgrade_verify import upgrader
from upgrade_verify.manifest import PackagesBlock, SourcesBlock
from tests import fake_lxd
from tests.conftest import (
    FIXTURES,
    VALID_MANIFEST_YAML,
    collector_output,
    holds_output,
    upgradable_output,
    write_manifest,
)

#: The stock noble-image deb822 file, as `cat` would return it.
NOBLE_SOURCES = (FIXTURES / "ubuntu.sources").read_text(encoding="utf-8")


def render_with(block: SourcesBlock) -> str:
    """The fixture after the pure engine applied ``block`` (an oracle for
    the phase's read-back scripting)."""
    stanzas = sources_module.parse_deb822(NOBLE_SOURCES)
    sources_module.transform_sources(stanzas, "noble", block)
    return sources_module.render_deb822(stanzas)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_store(tmp_path: Path) -> state_module.RunStore:
    _, run_dir = state_module.new_run_dir(tmp_path, "noble", "lts")
    return state_module.RunStore(run_dir)


def make_context(
    store: state_module.RunStore,
    *,
    client: object | None = None,
    manifest=None,
) -> pipeline.PhaseContext:
    return pipeline.PhaseContext(
        client=client,
        project="uv-unit",
        pool="workshop",
        manifest=manifest,
        image=None,
        run_id=store.run_dir.name,
        store=store,
        state={"run_id": store.run_dir.name},
    )


def spec(id: str, run=None, timeout=None) -> pipeline.PhaseSpec:
    return pipeline.PhaseSpec(id=id, title=f"{id} phase", timeout=timeout,
                             run=run)


def load_manifest(tmp_path: Path, text: str = VALID_MANIFEST_YAML):
    write_manifest(tmp_path, text)
    return manifest_module.load_manifest(tmp_path).manifest


# ---------------------------------------------------------------------------
# Phase registry (data-driven definitions)
# ---------------------------------------------------------------------------


class TestPhaseSpecs:
    def test_specs_follow_the_fixed_pipeline_order(self, tmp_path: Path):
        m = load_manifest(tmp_path)
        specs = pipeline.phase_specs(m)
        assert [s.id for s in specs] == [
            "provision", "flavour", "hooks_after_provision",
            "preconditions",
            "baseline", "reboot_baseline", "hooks_after_baseline",
            "snapshot_pre_upgrade", "pre_upgrade_assertions", "upgrade",
            "snapshot_post_upgrade",
            "hooks_after_upgrade", "reboot_post_upgrade", "health_probe",
            "checks", "verdict",
        ]
        # titles identical to the dry-run plan's phase list
        assert [s.title for s in specs] == \
            manifest_module.planned_phases(m)

    def test_timeouts_come_from_the_manifest_block(self, tmp_path: Path):
        m = load_manifest(tmp_path)
        by_id = {s.id: s for s in pipeline.phase_specs(m)}
        assert by_id["baseline"].timeout == m.timeouts.baseline
        # the upgrade phase's executor-level timeout is a SAFETY NET
        # over the poll loop's real per-attempt budget: attempts ×
        # timeouts.upgrade + fixed overhead (proposal §5)
        assert by_id["upgrade"].timeout == (
            (1 + m.retries) * m.timeouts.upgrade
            + manifest_module.UPGRADE_PHASE_OVERHEAD
        )
        assert by_id["hooks_after_provision"].timeout == m.timeouts.hook
        assert by_id["hooks_after_baseline"].timeout == m.timeouts.hook
        # same pattern for the health probe: the phase's own poll loop
        # enforces timeouts.probe; the executor join sits above it
        assert by_id["health_probe"].timeout == (
            m.timeouts.probe + manifest_module.PROBE_PHASE_OVERHEAD
        )
        # the flavour phase deliberately has NO timeout (spec F):
        # progress plus manual interruption is the liveness mechanism
        assert by_id["flavour"].timeout is None
        # phases without a manifest timeout get sensible defaults
        assert by_id["provision"].timeout >= 10 * 60
        assert by_id["pre_upgrade_assertions"].timeout == 10 * 60
        assert by_id["verdict"].timeout == 60

    def test_budgets_are_the_real_per_phase_budgets(self, tmp_path: Path):
        """Spec G: ``PhaseSpec.budget`` is the phase's REAL budget — the
        poll-loop deadline for the two safety-net phases (not the
        executor's wrapper timeout), the plain phase timeout otherwise,
        and ``None`` for the timeout-less flavour phase."""
        m = load_manifest(tmp_path)
        by_id = {s.id: s for s in pipeline.phase_specs(m)}
        assert by_id["upgrade"].budget == m.timeouts.upgrade
        assert by_id["health_probe"].budget == m.timeouts.probe
        assert by_id["baseline"].budget == m.timeouts.baseline
        assert by_id["hooks_after_provision"].budget == m.timeouts.hook
        assert by_id["provision"].budget == by_id["provision"].timeout
        assert by_id["verdict"].budget == by_id["verdict"].timeout
        # the flavour phase deliberately has NO budget (spec F)
        assert by_id["flavour"].budget is None

    def test_the_upgrade_budget_stays_per_attempt_with_retries(
        self, tmp_path: Path
    ):
        """The upgrade phase's displayed budget is the per-attempt poll
        deadline even with retries configured — the executor-level
        timeout remains the attempts × budget + overhead safety net."""
        m = load_manifest(tmp_path, VALID_MANIFEST_YAML + "retries: 2\n")
        by_id = {s.id: s for s in pipeline.phase_specs(m)}
        assert by_id["upgrade"].timeout == (
            3 * m.timeouts.upgrade
            + manifest_module.UPGRADE_PHASE_OVERHEAD
        )
        assert by_id["upgrade"].budget == m.timeouts.upgrade

    def test_all_sixteen_phases_have_behaviours(self, tmp_path: Path):
        """Increment 7 completes the pipeline (spec E added the
        pre-upgrade assertions phase, spec F the flavour phase): every
        phase of the fixed 16-phase order is implemented (nothing stops
        with verdict ``aborted`` any more)."""
        m = load_manifest(tmp_path)
        specs = pipeline.phase_specs(m)
        assert [s.id for s in specs] == [
            "provision", "flavour", "hooks_after_provision",
            "preconditions",
            "baseline", "reboot_baseline", "hooks_after_baseline",
            "snapshot_pre_upgrade", "pre_upgrade_assertions", "upgrade",
            "snapshot_post_upgrade",
            "hooks_after_upgrade", "reboot_post_upgrade", "health_probe",
            "checks", "verdict",
        ]
        assert all(s.run is not None for s in specs)
        assert set(pipeline._BEHAVIOURS) == {s.id for s in specs}


# ---------------------------------------------------------------------------
# Executor: ordering, success, failure, timeout, abort
# ---------------------------------------------------------------------------


class TestExecutorOrdering:
    def test_phases_run_in_order_and_all_done(self, tmp_path: Path):
        calls: list[str] = []
        specs = [
            spec("one", run=lambda ctx: calls.append("one")),
            spec("two", run=lambda ctx: calls.append("two")),
            spec("three", run=lambda ctx: calls.append("three")),
        ]
        store = make_store(tmp_path)
        ctx = make_context(store)
        executor = pipeline.Pipeline(ctx, specs)
        assert ctx.state["phases"][0]["status"] == pipeline.PHASE_PENDING
        verdict = executor.execute()
        assert calls == ["one", "two", "three"]
        assert verdict == pipeline.VERDICT_PASS
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE
        ] * 3
        assert ctx.state["verdict"] == pipeline.VERDICT_PASS
        assert ctx.state["finished_at"]

    def test_state_persists_on_every_transition(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: None),
                 spec("two", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        # every transition rewrote state.json; the final content must be
        # readable and coherent (atomic writes never tear it)
        persisted = store.read_state()
        assert persisted["verdict"] == pipeline.VERDICT_PASS
        assert [p["status"] for p in persisted["phases"]] == ["done", "done"]
        assert persisted["current_phase"] == "two"

    def test_events_record_running_then_done_per_phase(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        events = store.read_events()
        statuses = [(e["type"], e.get("status")) for e in events]
        assert statuses == [
            ("phase", "running"), ("phase", "done"), ("run", "finished"),
        ]
        assert events[-1]["verdict"] == pipeline.VERDICT_PASS

    def test_running_events_carry_started_at(self, tmp_path: Path):
        """Spec G: the begin event carries the phase's ``started_at``,
        so the live checklist renders the running line's elapsed figure
        (not the ``…`` placeholder)."""
        specs = [spec("one", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        begin = next(e for e in store.read_events()
                     if e.get("status") == pipeline.PHASE_RUNNING)
        assert begin["started_at"] == ctx.state["phases"][0]["started_at"]
        assert state_module.parse_ts(begin["started_at"])

    def test_state_records_the_per_phase_budgets_at_run_start(
        self, tmp_path: Path
    ):
        """Spec G: the Pipeline constructor seeds every phase's real
        budget into the state dict, so the run's very first state write
        carries them — `status`/`status --watch` (different processes)
        render the running phase's `elapsed / budget` from state.json
        alone, with no manifest read."""
        m = load_manifest(tmp_path)
        specs = pipeline.phase_specs(m)
        store = make_store(tmp_path)
        ctx = make_context(store, manifest=m)
        pipeline.Pipeline(ctx, specs)
        store.write_state(ctx.state)  # the run's very first state write
        budgets = {p["id"]: p["budget"]
                   for p in store.read_state()["phases"]}
        assert len(budgets) == 16
        # the real budgets — not the executor's safety-net timeouts
        assert budgets["upgrade"] == m.timeouts.upgrade
        assert budgets["health_probe"] == m.timeouts.probe
        assert budgets["baseline"] == m.timeouts.baseline
        assert budgets["flavour"] is None

    def test_durations_are_recorded(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: time.sleep(0.05))]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        assert ctx.state["phases"][0]["duration"] >= 0.05


class TestExecutorFailure:
    def test_phase_exception_fails_the_run(self, tmp_path: Path):
        def boom(ctx):
            raise RuntimeError("kaboom")

        specs = [spec("one", run=lambda ctx: None), spec("two", run=boom),
                 spec("three", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        verdict = pipeline.Pipeline(ctx, specs).execute()
        assert verdict == pipeline.VERDICT_FAIL
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_FAILED, pipeline.PHASE_SKIPPED,
        ]
        assert ctx.state["phases"][1]["error"] == "kaboom"
        assert ctx.state["current_phase"] == "two"
        assert ctx.state["finished_at"]
        # the failed transition and the skips are all in the event log
        statuses = [(e["phase"], e["status"]) for e in store.read_events()
                    if e["type"] == "phase"]
        assert statuses == [
            ("one", "running"), ("one", "done"),
            ("two", "running"), ("two", "failed"),
            ("three", "skipped"),
        ]

    def test_exception_without_message_keeps_its_type(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: (_ for _ in ()).throw(KeyError()))]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        assert ctx.state["phases"][0]["error"] == "KeyError"

    def test_phase_error_carries_the_clean_message(self, tmp_path: Path):
        def boom(ctx):
            raise pipeline.PhaseError("clean, user-facing failure")

        specs = [spec("one", run=boom)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        assert ctx.state["phases"][0]["error"] == "clean, user-facing failure"


class TestExecutorTimeout:
    def test_overrunning_phase_times_out_and_fails(self, tmp_path: Path):
        def slow(ctx):
            time.sleep(5)

        specs = [spec("one", run=slow, timeout=0.05),
                 spec("two", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        started = time.monotonic()
        verdict = pipeline.Pipeline(ctx, specs).execute()
        assert time.monotonic() - started < 4  # did not wait for the sleep
        assert verdict == pipeline.VERDICT_FAIL
        assert ctx.state["phases"][0]["status"] == pipeline.PHASE_FAILED
        assert "timed out after" in ctx.state["phases"][0]["error"]
        assert ctx.state["phases"][1]["status"] == pipeline.PHASE_SKIPPED

    def test_timeout_sets_the_cancel_event(self, tmp_path: Path):
        def slow(ctx):
            time.sleep(5)

        specs = [spec("one", run=slow, timeout=0.05)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        assert ctx.cancel_event.is_set()

    def test_no_timeout_runs_to_completion(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: None, timeout=None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_PASS


class TestExecutorAbort:
    def test_not_implemented_phase_stops_the_run_cleanly(self, tmp_path: Path):
        specs = [spec("one", run=lambda ctx: None), spec("two"),
                 spec("three", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        verdict = pipeline.Pipeline(ctx, specs).execute()
        assert verdict == pipeline.VERDICT_ABORTED
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_FAILED, pipeline.PHASE_SKIPPED,
        ]
        error = ctx.state["phases"][1]["error"]
        assert "not implemented yet" in error
        assert "later increment" in error
        assert ctx.state["finished_at"]
        assert store.read_state()["verdict"] == pipeline.VERDICT_ABORTED

    def test_events_stay_jsonl_coherent_on_abort(self, tmp_path: Path):
        specs = [spec("one"), spec("two")]
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline.Pipeline(ctx, specs).execute()
        events = store.read_events()
        assert [(e["type"], e.get("status")) for e in events] == [
            ("phase", "running"), ("phase", "failed"),
            ("phase", "skipped"), ("run", "finished"),
        ]
        assert events[-1]["verdict"] == pipeline.VERDICT_ABORTED


class TestPhaseContext:
    def test_update_state_persists_immediately(self, tmp_path: Path):
        store = make_store(tmp_path)
        ctx = make_context(store)
        ctx.update_state(instance="uv-abc")
        assert store.read_state()["instance"] == "uv-abc"

    def test_log_appends_an_event_and_notifies(self, tmp_path: Path):
        store = make_store(tmp_path)
        seen: list[dict] = []
        ctx = make_context(store)
        ctx.emit = seen.append
        ctx.log("something happened")
        event = store.read_events()[0]
        assert event["type"] == "log"
        assert event["msg"] == "something happened"
        assert seen == [event]

    def test_notify_appends_then_emits(self, tmp_path: Path):
        store = make_store(tmp_path)
        seen: list[dict] = []
        ctx = make_context(store)
        ctx.emit = seen.append
        event = {"type": "log", "msg": "m"}
        ctx.notify(event)
        assert store.read_events() == [event]
        assert seen == [event]


class TestPhaseContextCancelGuards:
    """REQUIRED (increment 4 review): once the phase's cancel event is
    set — an abandoned timeout worker — update_state and notify must be
    no-ops, so the worker can no longer mutate the run's state/events."""

    def test_update_state_is_a_noop_once_cancelled(self, tmp_path: Path):
        store = make_store(tmp_path)
        ctx = make_context(store)
        ctx.update_state(instance="uv-abc")
        ctx.cancel_event.set()
        ctx.update_state(instance="uv-hijacked", verdict="fail")
        state = store.read_state()
        assert state["instance"] == "uv-abc"
        assert "verdict" not in state

    def test_notify_is_a_noop_once_cancelled(self, tmp_path: Path):
        store = make_store(tmp_path)
        seen: list[dict] = []
        ctx = make_context(store)
        ctx.emit = seen.append
        ctx.cancel_event.set()
        ctx.notify({"type": "log", "msg": "too late"})
        ctx.log("also too late")
        assert store.read_events() == []
        assert seen == []


class TestExecutorAbandonedWorker:
    """The timeout path itself: the abandoned worker's late mutations
    must not corrupt the run the executor already finished."""

    def test_abandoned_worker_cannot_mutate_state_after_timeout(
        self, tmp_path: Path
    ):
        def slow_then_mutate(ctx):
            time.sleep(0.3)
            ctx.update_state(hijacked=True)
            ctx.log("hijack")

        specs = [spec("one", run=slow_then_mutate, timeout=0.05),
                 spec("two", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_FAIL
        # wait out the abandoned worker's sleep, then verify it could
        # not write anything
        time.sleep(0.5)
        state = store.read_state()
        assert "hijacked" not in state
        assert "hijack" not in [e.get("msg") for e in store.read_events()]
        # the executor's own bookkeeping WAS written (bypassing the guard)
        assert state["verdict"] == pipeline.VERDICT_FAIL
        assert state["phases"][0]["status"] == pipeline.PHASE_FAILED
        assert "timed out" in state["phases"][0]["error"]


class TestExecutorRunStop:
    """RunStop: a phase ends the run cleanly with a carried verdict
    (the upgrade phase's no_upgrade path)."""

    def test_run_stop_marks_the_phase_done_and_carries_the_verdict(
        self, tmp_path: Path
    ):
        def stop(ctx):
            raise pipeline.RunStop(pipeline.VERDICT_NO_UPGRADE,
                                   "no new release found")

        specs = [spec("one", run=lambda ctx: None), spec("two", run=stop),
                 spec("three", run=lambda ctx: None)]
        store = make_store(tmp_path)
        ctx = make_context(store)
        verdict = pipeline.Pipeline(ctx, specs).execute()
        assert verdict == pipeline.VERDICT_NO_UPGRADE
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_DONE, pipeline.PHASE_SKIPPED,
        ]
        assert ctx.state["verdict"] == pipeline.VERDICT_NO_UPGRADE
        assert ctx.state["verdict_reason"] == "no new release found"
        # the stop phase itself carries no error
        assert ctx.state["phases"][1]["error"] is None
        events = store.read_events()
        assert events[-1]["verdict"] == pipeline.VERDICT_NO_UPGRADE
        assert events[-1]["reason"] == "no new release found"
        statuses = [(e["type"], e.get("status")) for e in events]
        assert statuses == [
            ("phase", "running"), ("phase", "done"),
            ("phase", "running"), ("phase", "done"),
            ("phase", "skipped"), ("run", "finished"),
        ]


class TestExecutorStop:
    """The out-of-band stop marker (verb `stop`, inc. "stop") observed
    at the executor's phase-loop head — and the Ctrl-C finalization."""

    def test_marker_present_before_execute_skips_every_phase(
        self, tmp_path: Path
    ):
        ran: list[str] = []
        specs = [
            spec("one", run=lambda ctx: ran.append("one")),
            spec("two", run=lambda ctx: ran.append("two")),
            spec("three", run=lambda ctx: ran.append("three")),
        ]
        store = make_store(tmp_path)
        ctx = make_context(store)
        state_module.request_stop(store.run_dir)

        verdict = pipeline.Pipeline(ctx, specs).execute()

        assert verdict == pipeline.VERDICT_STOPPED
        assert ran == []  # nothing executed at all
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_SKIPPED, pipeline.PHASE_SKIPPED,
            pipeline.PHASE_SKIPPED,
        ]
        assert ctx.state["verdict"] == pipeline.VERDICT_STOPPED
        assert "stop requested" in ctx.state["verdict_reason"]
        # the final run event carries the stopped verdict + reason
        events = store.read_events()
        assert events[-1]["type"] == "run"
        assert events[-1]["status"] == "finished"
        assert events[-1]["verdict"] == pipeline.VERDICT_STOPPED
        assert events[-1]["reason"] == ctx.state["verdict_reason"]
        # the stop was journalled as a log line before the skips
        messages = [e["msg"] for e in events if e["type"] == "log"]
        assert any("stop requested" in msg for msg in messages)

    def test_marker_written_mid_run_stops_before_the_next_phase(
        self, tmp_path: Path
    ):
        def first(ctx):
            state_module.request_stop(store.run_dir)

        ran: list[str] = []
        specs = [
            spec("one", run=first),
            spec("two", run=lambda ctx: ran.append("two")),
        ]
        store = make_store(tmp_path)
        ctx = make_context(store)

        verdict = pipeline.Pipeline(ctx, specs).execute()

        assert verdict == pipeline.VERDICT_STOPPED
        assert ran == []  # phase two never began
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_SKIPPED,
        ]
        events = store.read_events()
        assert events[-1]["verdict"] == pipeline.VERDICT_STOPPED

    def test_finalize_stopped_yields_a_coherent_finished_state(
        self, tmp_path: Path
    ):
        """The Ctrl-C path: the interrupted phase is failed with the
        interrupt error, the rest skipped, verdict/finished_at set and
        the final run event recorded — so result.json can be built."""
        specs = [spec("one", run=lambda ctx: None), spec("two"),
                 spec("three")]
        store = make_store(tmp_path)
        ctx = make_context(store)
        executor = pipeline.Pipeline(ctx, specs)
        # phase one completed; phase two is in flight when Ctrl-C hits
        executor._begin(0, specs[0])
        executor._complete(0, specs[0], pipeline.PHASE_DONE, duration=1.0)
        executor._begin(1, specs[1])

        assert executor.finalize_stopped(
            pipeline.INTERRUPTED_MESSAGE) == pipeline.VERDICT_STOPPED

        state = store.read_state()
        assert state["verdict"] == pipeline.VERDICT_STOPPED
        assert state["verdict_reason"] == pipeline.INTERRUPTED_MESSAGE
        assert state["finished_at"]
        assert [p["status"] for p in state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_FAILED,
            pipeline.PHASE_SKIPPED,
        ]
        interrupted = state["phases"][1]
        assert interrupted["error"] == pipeline.INTERRUPTED_MESSAGE
        assert interrupted["finished_at"]
        events = store.read_events()
        assert events[-1] == {
            "ts": events[-1]["ts"], "type": "run",
            "status": "finished", "verdict": pipeline.VERDICT_STOPPED,
            "reason": pipeline.INTERRUPTED_MESSAGE,
        }

    def test_finalize_stopped_without_a_phase_in_flight_skips_all(
        self, tmp_path: Path
    ):
        specs = [spec("one"), spec("two")]
        store = make_store(tmp_path)
        ctx = make_context(store)
        executor = pipeline.Pipeline(ctx, specs)
        # interrupted before any phase began: current_phase is None
        assert executor.finalize_stopped("x") == pipeline.VERDICT_STOPPED
        assert [p["status"] for p in store.read_state()["phases"]] == \
            [pipeline.PHASE_SKIPPED, pipeline.PHASE_SKIPPED]


# ---------------------------------------------------------------------------
# The provision phase (fake LXD)
# ---------------------------------------------------------------------------


class TestProvisionPhase:
    def _run_provision(self, tmp_path: Path, **client_kwargs):
        client = fake_lxd.FakeClient(project="uv-unit", **client_kwargs)
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        image = manifest_module.parse_image_ref(m.image)
        ctx.image = image
        provision = pipeline._BEHAVIOURS["provision"]
        return ctx, provision(ctx)

    def test_provision_creates_starts_and_reads_os_release(
        self, tmp_path: Path
    ):
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "noble\n"),   # os-release
                fake_lxd.FakeExecResult(0, "amd64\n"),   # architecture
            ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)

        # instance created from the image ref's simplestreams source —
        # via the raw POST + polled create operation (the progress
        # path), not the blocking manager create
        body, target = client.instance_post_calls[0]
        assert client.instances.create_calls == []
        assert body["name"].startswith("uv-")
        assert body["source"] == {
            "type": "image",
            "protocol": "simplestreams",
            "server": "https://cloud-images.ubuntu.com/releases/",
            "alias": "24.04",
        }
        # ... started, and asked for its base codename + architecture
        instance = client.instances.created[0]
        assert ("start", 30, True, True) in instance.calls
        argv = instance.execute_calls[0][0]
        assert "os-release" in " ".join(argv)
        assert list(instance.execute_calls[1][0]) == \
            ["dpkg", "--print-architecture"]
        # unique name recorded in state before anything else
        assert ctx.state["instance"] == body["name"]
        # base codename read from /etc/os-release; arch actually used
        assert ctx.state["base_codename"] == "noble"
        assert ctx.state["arch"] == "amd64"
        # progress lines were journalled
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("creating container" in msg for msg in messages)
        assert "base codename: noble (architecture amd64)" in messages

    def test_arch_read_failure_is_tolerated(self, tmp_path: Path):
        """The arch is metadata, not a gate: a failing read records
        ``arch: None`` and the phase still completes."""
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "noble\n"),
                fake_lxd.FakeExecResult(127, "", "dpkg-query: not found"),
            ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)
        assert ctx.state["base_codename"] == "noble"
        assert ctx.state["arch"] is None

    def test_instance_names_are_unique_per_run(self, tmp_path: Path):
        names = set()
        for _ in range(3):
            client = fake_lxd.FakeClient(
                project="uv-unit",
                create_instance_kwargs={"stdout": "noble\n"},
            )
            store = make_store(tmp_path)
            m = load_manifest(tmp_path)
            ctx = make_context(store, client=client, manifest=m)
            ctx.image = manifest_module.parse_image_ref(m.image)
            pipeline._BEHAVIOURS["provision"](ctx)
            names.add(ctx.state["instance"])
        assert len(names) == 3

    def test_unreadable_os_release_fails_the_phase(self, tmp_path: Path):
        client = fake_lxd.FakeClient(
            project="uv-unit", create_instance_kwargs={"stdout": ""}
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["provision"](ctx)
        assert "cannot read the base codename" in str(excinfo.value)

    def test_nonzero_exit_code_fails_the_phase(self, tmp_path: Path):
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"stdout": "noble\n", "exit_code": 2},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        with pytest.raises(pipeline.PhaseError):
            pipeline._BEHAVIOURS["provision"](ctx)


# ---------------------------------------------------------------------------
# The provision phase in VM mode (fake LXD)
# ---------------------------------------------------------------------------

#: The fixture manifest with the instance type switched to ``vm``.
VM_MANIFEST_YAML = VALID_MANIFEST_YAML.replace(
    "lxd:\n  project: uv-tests\n",
    "lxd:\n  project: uv-tests\n  type: vm\n",
)


class TestProvisionPhaseVm:
    def _run_vm_provision(self, tmp_path: Path, **client_kwargs):
        client = fake_lxd.FakeClient(project="uv-unit", **client_kwargs)
        store = make_store(tmp_path)
        m = load_manifest(tmp_path, VM_MANIFEST_YAML)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)
        return ctx, store, client

    def test_vm_provision_pins_type_config_and_root_size(self, tmp_path):
        # exec sequence: agent probe (start), cloud-init status,
        # os-release, architecture
        ctx, store, client = self._run_vm_provision(
            tmp_path, create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "ok"),
                fake_lxd.FakeExecResult(0, "status: done\n"),
                fake_lxd.FakeExecResult(0, "noble\n"),
                fake_lxd.FakeExecResult(0, "amd64\n"),
            ]})
        body, target = client.instance_post_calls[0]
        assert client.instances.create_calls == []
        assert body["type"] == "virtual-machine"
        assert body["config"] == {"limits.memory": "4GiB"}
        assert body["devices"]["root"] == {
            "type": "disk", "path": "/", "pool": "workshop",
            "size": "20GiB",
        }
        instance = client.instances.created[0]
        assert instance.type == "virtual-machine"
        assert ("start", 30, True, True) in instance.calls
        # the agent and cloud-init waits really ran, before the
        # os-release/architecture reads
        executed = [call[0] for call in instance.execute_calls]
        assert executed == [
            ("echo", "ok"),
            ("cloud-init", "status"),
            ("sh", "-c", '. /etc/os-release && echo "${VERSION_CODENAME}"'),
            ("dpkg", "--print-architecture"),
        ]
        assert ctx.state["instance_type"] == "virtual-machine"
        assert ctx.state["base_codename"] == "noble"
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("creating virtual machine" in msg for msg in messages)
        assert any("waiting for cloud-init" in msg for msg in messages)

    def test_container_provision_body_stays_bare(self, tmp_path):
        """The default manifest must keep producing the exact pre-VM
        create body (no type/config keys) and no cloud-init wait."""
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "noble\n"),
                fake_lxd.FakeExecResult(0, "amd64\n"),
            ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)
        body, _ = client.instance_post_calls[0]
        assert "type" not in body and "config" not in body
        executed = [call[0] for call in client.instances.created[0]
                    .execute_calls]
        assert ("cloud-init", "status") not in executed
        assert ctx.state["instance_type"] == "container"


# ---------------------------------------------------------------------------
# Provision download progress (inc. "progress"): throttled substeps
# ---------------------------------------------------------------------------


def provision_progress_env(
    tmp_path: Path, operations: list[fake_lxd.FakeOperation], **client_kwargs
):
    """A provision context whose fake LXD answers the polled create
    operation with the scripted sequence; the created instance answers
    the os-release/architecture reads."""
    client = fake_lxd.FakeClient(project="uv-unit", **client_kwargs)
    client.operations.script = list(operations)
    store = make_store(tmp_path)
    m = load_manifest(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.image = manifest_module.parse_image_ref(m.image)
    return ctx, store, client


#: The os-release/architecture reads a successful provision needs.
_PROVISION_EXEC_RESULTS = {
    "create_instance_kwargs": {"exec_results": [
        fake_lxd.FakeExecResult(0, "noble\n"),   # os-release
        fake_lxd.FakeExecResult(0, "amd64\n"),   # architecture
    ]},
}


class TestProvisionProgress:
    def test_image_download_emits_throttled_substeps(self, tmp_path,
                                                     monkeypatch):
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        ctx, store, client = provision_progress_env(
            tmp_path,
            [
                fake_lxd.FakeOperation(
                    "Running", {"download_progress": "10%"}),
                fake_lxd.FakeOperation(
                    "Running", {"download_progress": "14%"}),
                fake_lxd.FakeOperation(
                    "Running", {"download_progress": "27%"}),
                fake_lxd.FakeOperation(
                    "Running", {"download_progress": "100%"}),
                fake_lxd.FakeOperation("Success"),
            ],
            **_PROVISION_EXEC_RESULTS,
        )
        pipeline._BEHAVIOURS["provision"](ctx)

        # only the ≥10% steps were journalled — 4 readings, 3 events,
        # each nested under the provision phase (bounded volume)
        substeps = [(e["phase"], e["msg"])
                    for e in store.read_events() if e["type"] == "substep"]
        assert substeps == [
            ("provision", "retrieving image: 10%"),
            ("provision", "retrieving image: 27%"),
            ("provision", "retrieving image: 100%"),
        ]
        # the phase itself completed as before
        assert ctx.state["base_codename"] == "noble"
        assert ctx.state["instance"] == \
            client.instance_post_calls[0][0]["name"]

    def test_cached_image_emits_no_substeps_at_all(self, tmp_path,
                                                   monkeypatch):
        """An operation without download_progress (the image is
        already in LXD's cache) never calls back: no substeps, the
        normal log lines narrate the phase."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        ctx, store, client = provision_progress_env(
            tmp_path,
            [fake_lxd.FakeOperation("Running"),
             fake_lxd.FakeOperation("Success")],
            **_PROVISION_EXEC_RESULTS,
        )
        pipeline._BEHAVIOURS["provision"](ctx)
        assert [e for e in store.read_events()
                if e["type"] == "substep"] == []
        assert ctx.state["base_codename"] == "noble"

    def test_events_stream_percents_reach_the_provision_substeps(
        self, tmp_path, monkeypatch
    ):
        """On this host's LXD 6.10.3 the percents travel ONLY on the
        events websocket (the polled metadata stays empty —
        probe-verified), so the provision substeps must surface from
        the events feed alone: a REST script with NO download_progress
        still yields the throttled ``retrieving image: N%`` lines, and
        the stream's leading "metadata: 100%" stage reading (the
        image's metadata-file fetch) does not hijack the throttle."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        ctx, store, client = provision_progress_env(
            tmp_path,
            [fake_lxd.FakeOperation("Running"),
             fake_lxd.FakeOperation("Success")],
            **_PROVISION_EXEC_RESULTS,
        )

        def op_event(progress: str) -> dict:
            return {"type": "operation", "metadata": {
                "id": "instance-create-1", "status": "Running",
                "metadata": {"download_progress": progress,
                             "entity_url": "/1.0/instances/uv-x"},
            }}

        client.events_stream.feed(
            op_event("metadata: 100% (626.73MB/s)"),
            op_event("rootfs: 10% (5.5MB/s)"),
            op_event("rootfs: 15% (30.3MB/s)"),
            op_event("rootfs: 25% (53.4MB/s)"),
            op_event("rootfs: 25% (55.9MB/s)"),
        )
        pipeline._BEHAVIOURS["provision"](ctx)

        substeps = [(e["phase"], e["msg"])
                    for e in store.read_events() if e["type"] == "substep"]
        assert substeps == [
            ("provision", "retrieving image: 10%"),
            ("provision", "retrieving image: 25%"),
        ]
        assert ctx.state["base_codename"] == "noble"

    def test_failed_create_operation_fails_the_phase(self, tmp_path,
                                                     monkeypatch):
        """The polled create replicates wait_for_operation's failure
        semantics: a Failure operation surfaces as LxdError carrying
        the operation's err."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        ctx, store, client = provision_progress_env(
            tmp_path,
            [fake_lxd.FakeOperation(
                "Running", {"download_progress": "40%"}),
             fake_lxd.FakeOperation(
                 "Failure", err="Image download failed: 404")],
        )
        with pytest.raises(lxd.LxdError) as excinfo:
            pipeline._BEHAVIOURS["provision"](ctx)
        message = str(excinfo.value)
        assert "cannot create instance" in message
        assert "Image download failed: 404" in message


class TestProvisionAbort:
    """The create's poll loop observes the executor's cancel event
    (a provision timeout / Ctrl-C): BOTH the container and the VM
    create are handed the phase's cancel condition, so an abandoned
    worker stops polling LXD promptly. The stop MARKER is not wired
    here by design — a marker stop lets the in-flight create finish."""

    def _capture_create(self, monkeypatch):
        recorded: list[dict] = []
        original = lxd.create_instance

        def recording_create(client, name, source, **kwargs):
            recorded.append(dict(kwargs))
            return original(client, name, source, **kwargs)

        monkeypatch.setattr(lxd, "create_instance", recording_create)
        return recorded

    def test_container_create_receives_the_cancel_condition(
        self, tmp_path: Path, monkeypatch
    ):
        recorded = self._capture_create(monkeypatch)
        ctx, store, client = provision_progress_env(
            tmp_path, [], **_PROVISION_EXEC_RESULTS)
        pipeline._BEHAVIOURS["provision"](ctx)

        (kwargs,) = recorded
        should_abort = kwargs["should_abort"]
        assert callable(should_abort)
        assert should_abort() is False      # the event is unset ...
        ctx.cancel_event.set()
        assert should_abort() is True       # ... and tracks the event

    def test_vm_create_receives_the_cancel_condition(
        self, tmp_path: Path, monkeypatch
    ):
        recorded = self._capture_create(monkeypatch)
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "ok"),          # agent probe
                fake_lxd.FakeExecResult(0, "status: done\n"),  # cloud-init
                fake_lxd.FakeExecResult(0, "noble\n"),     # os-release
                fake_lxd.FakeExecResult(0, "amd64\n"),     # architecture
            ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path, VM_MANIFEST_YAML)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)

        (kwargs,) = recorded
        assert kwargs["should_abort"]() is False
        ctx.cancel_event.set()
        assert kwargs["should_abort"]() is True


# ---------------------------------------------------------------------------
# Per-attempt log archive on a dead VM (bounded restart or clear warning)
# ---------------------------------------------------------------------------


class TestArchiveAttemptLogsVm:
    def _vm_ctx(self, tmp_path: Path, instance):
        write_manifest(tmp_path, VM_MANIFEST_YAML)
        m = manifest_module.load_manifest(tmp_path).manifest
        client = fake_lxd.FakeClient(project="uv-unit")
        client.instances_map[instance.name] = instance
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = instance.name
        return ctx, store

    @staticmethod
    def _exec_only_when_running(instance):
        """Make the fake's exec behave like real LXD: exec into a
        stopped instance fails (the agent/agent-APIs need it Running)."""
        original = instance.execute

        def execute(commands, environment=None, **kwargs):
            if instance._status != "Running":
                raise fake_lxd.api_error("Instance is not running")
            return original(commands, environment, **kwargs)

        instance.execute = execute

    def test_dead_vm_is_restarted_so_its_logs_can_be_pulled(self, tmp_path):
        instance = fake_lxd.FakeInstance(
            "uv-vm", status="Stopped", instance_type="virtual-machine")
        instance.files.stored["/var/log/dist-upgrade/main.log"] = \
            b"2026-12-11 09:00:01,101 INFO release-upgrader version\n"
        self._exec_only_when_running(instance)
        ctx, store = self._vm_ctx(tmp_path, instance)

        pipeline._archive_attempt_logs(
            ctx, instance, 1, rc_text="unknown (vm stopped mid-upgrade)")

        # the bounded restart happened: start + agent probe, then the
        # pull succeeded
        assert ("start", 30, True, True) in instance.calls
        assert instance.execute_calls[0][0] == ("echo", "ok")
        assert (store.logs_path / "attempt-1" / "rc").read_text() == \
            "unknown (vm stopped mid-upgrade)\n"
        assert (store.logs_path / "attempt-1" / "main.log"
                ).read_text().startswith("2026-12-11")
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("bounded restart" in msg for msg in messages)

    def test_agent_dead_running_vm_is_stopped_then_restarted(self, tmp_path):
        instance = fake_lxd.FakeInstance(
            "uv-vm", status="Running", instance_type="virtual-machine",
            # the agent probe fails once (agent down); after the
            # restart the default (rc 0) answers
            exec_results=[fake_lxd.FakeExecResult(1, "", "agent down")])
        instance.files.stored["/var/log/dist-upgrade/main.log"] = b"log\n"
        ctx, store = self._vm_ctx(tmp_path, instance)

        pipeline._archive_attempt_logs(ctx, instance, 1, rc_text="unknown")

        # running-but-agent-dead: powered off first, then restarted
        actions = [call[0] for call in instance.calls]
        assert actions[:3] == ["state", "stop", "start"]
        assert (store.logs_path / "attempt-1" / "main.log"
                ).read_text() == "log\n"

    def test_unrevivable_vm_warns_and_skips_the_pulls(self, tmp_path,
                                                     monkeypatch):
        instance = fake_lxd.FakeInstance(
            "uv-vm", status="Stopped", instance_type="virtual-machine")
        instance.files.stored["/var/log/dist-upgrade/main.log"] = b"log\n"
        self._exec_only_when_running(instance)

        def broken_start(**kwargs):
            raise fake_lxd.api_error("simulated start failure")

        monkeypatch.setattr(instance, "start", broken_start)
        ctx, store = self._vm_ctx(tmp_path, instance)

        pipeline._archive_attempt_logs(ctx, instance, 1, rc_text="unknown")

        # clear warning; no per-file pulls were attempted; the
        # host-side rc record is still archived
        events = store.read_events()
        warnings = [e["msg"] for e in events
                    if e["type"] == "log" and e.get("level") == "warning"]
        assert any("could not restart the virtual machine" in msg
                   for msg in warnings)
        assert not (store.logs_path / "attempt-1" / "main.log").exists()
        assert (store.logs_path / "attempt-1" / "rc").read_text() == \
            "unknown\n"

    def test_container_archive_never_restarts(self, tmp_path):
        """A stopped container keeps the pre-VM behaviour: its rootfs
        is host-readable, so no restart is attempted."""
        instance = fake_lxd.FakeInstance("uv-c", status="Stopped")
        instance.files.stored["/var/log/dist-upgrade/main.log"] = b"log\n"
        write_manifest(tmp_path, VALID_MANIFEST_YAML)
        m = manifest_module.load_manifest(tmp_path).manifest
        client = fake_lxd.FakeClient(project="uv-unit")
        client.instances_map[instance.name] = instance
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = instance.name

        pipeline._archive_attempt_logs(ctx, instance, 1, rc_text="0")

        # no restart was attempted (a stopped container's rootfs is
        # host-readable); the pull worked straight away
        assert ("stop", 30, True, True) not in instance.calls
        assert ("start", 30, True, True) not in instance.calls
        assert instance.execute_calls == []
        assert (store.logs_path / "attempt-1" / "main.log"
                ).read_text() == "log\n"


# ---------------------------------------------------------------------------
# The hooks runner (phases after_provision / after_baseline / after_upgrade)
# ---------------------------------------------------------------------------


def hooks_env(
    tmp_path: Path,
    commands: list[str],
    *,
    phase: str = "after_provision",
    instance_kwargs: dict | None = None,
):
    """A context whose manifest wires ``commands`` into one hook phase."""
    m = load_manifest(tmp_path)
    setattr(m.hooks, phase, commands)
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-hooks", **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-hooks"
    return ctx, store, instance


class TestHooksPhase:
    def test_empty_hook_list_completes_without_touching_the_container(
        self, tmp_path: Path
    ):
        ctx, store, instance = hooks_env(tmp_path, [])
        pipeline._BEHAVIOURS["hooks_after_provision"](ctx)
        assert instance.execute_calls == []
        messages = [e["msg"] for e in store.read_events() if e["type"] == "log"]
        assert "no 'after_provision' hooks configured — nothing to run" in messages

    def test_hooks_run_in_order_and_each_output_is_captured(
        self, tmp_path: Path
    ):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "one\n"),
            fake_lxd.FakeExecResult(0, "two\n", "warn"),
        ]}
        ctx, store, instance = hooks_env(tmp_path, ["echo one", "echo two"],
                                           instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["hooks_after_provision"](ctx)
        assert [call[0] for call in instance.execute_calls] == [
            ("sh", "-c", "echo one"), ("sh", "-c", "echo two"),
        ]
        assert all(call[1] == {} for call in instance.execute_calls)  # as root, no env
        first = (store.logs_path / "hooks" / "after_provision.1.log")
        second = (store.logs_path / "hooks" / "after_provision.2.log")
        log1 = first.read_text(encoding="utf-8")
        assert log1.startswith("$ sh -c echo one\n")
        assert "exit code: 0" in log1
        assert "one" in log1
        assert "warn" in second.read_text(encoding="utf-8")

    def test_failing_hook_fails_the_phase_and_names_the_hook(
        self, tmp_path: Path
    ):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "ok\n"),
            fake_lxd.FakeExecResult(3, "boom\n", "exploded"),
        ]}
        ctx, store, instance = hooks_env(
            tmp_path, ["echo one", "false", "echo three"],
            instance_kwargs=instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["hooks_after_provision"](ctx)
        message = str(excinfo.value)
        assert "hook 2/3" in message
        assert "exit code 3" in message
        assert "logs/hooks/after_provision.2.log" in message
        # the third hook never ran, and the failure was captured first
        assert len(instance.execute_calls) == 2
        assert "exploded" in (store.logs_path / "hooks" /
                              "after_provision.2.log").read_text(encoding="utf-8")

    def test_the_runner_is_generic_across_hook_phases(self, tmp_path: Path):
        ctx, store, instance = hooks_env(
            tmp_path, ["echo after-baseline"], phase="after_baseline")
        pipeline._BEHAVIOURS["hooks_after_baseline"](ctx)
        assert (store.logs_path / "hooks" /
                "after_baseline.1.log").read_text(encoding="utf-8") \
            .startswith("$ sh -c echo after-baseline\n")


# ---------------------------------------------------------------------------
# Preconditions: sources → packages → devel release prompt
# ---------------------------------------------------------------------------


def preconditions_env(
    tmp_path: Path,
    mutator=None,
    *,
    instance_kwargs: dict | None = None,
):
    """A context with a clean flavour/sources/packages slate (the fixture
    manifest's values are reset), optionally mutated by ``mutator``."""
    m = load_manifest(tmp_path)
    m.flavor = None
    m.sources = SourcesBlock()
    m.packages = PackagesBlock()
    if mutator is not None:
        mutator(m)
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-inst", **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-inst"
    ctx.state["base_codename"] = "noble"
    return ctx, store, instance


def exec_argv_and_env(instance):
    return [(list(call[0]), call[1]) for call in instance.execute_calls]


class TestFlavourSeed:
    def test_built_in_mapping(self):
        assert pipeline.flavour_seed("ubuntu-desktop") == "ubuntu-desktop"
        assert pipeline.flavour_seed("ubuntu-server") == "ubuntu-server"
        assert pipeline.flavour_seed("kubuntu") == "kubuntu-desktop"
        assert pipeline.flavour_seed("xubuntu") == "xubuntu-desktop"
        assert pipeline.flavour_seed("lubuntu") == "lubuntu-desktop"
        assert pipeline.flavour_seed("ubuntu-mate") == "ubuntu-mate-desktop"
        assert pipeline.flavour_seed("ubuntu-studio") == "ubuntustudio-desktop"

    def test_unknown_flavour_id_is_used_as_the_seed_verbatim(self):
        assert pipeline.flavour_seed("my-custom-seed") == "my-custom-seed"

    def test_overrides_win_over_the_built_in_mapping(self):
        assert pipeline.flavour_seed("kubuntu",
                                     overrides={"kubuntu": "kubuntu-full"}) \
            == "kubuntu-full"

    def test_preconditions_no_longer_touches_apt_for_the_flavour(
        self, tmp_path: Path
    ):
        """Spec F: the seed install moved to its own ``flavour`` phase;
        ``preconditions`` only applies the sources block and the
        packages operations."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}

        def set_flavour(m):
            m.flavor = "kubuntu"

        ctx, store, instance = preconditions_env(
            tmp_path, set_flavour, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert all(argv[0] == "cat" for argv in argvs)  # only sources reads

    def test_no_flavour_skips_apt_entirely(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert all(argv[0] == "cat" for argv in argvs)  # only sources reads


# ---------------------------------------------------------------------------
# Flavour phase (spec F): unattended install, streamed, cached
# ---------------------------------------------------------------------------

#: A base-image fingerprint as LXD records it in
#: ``volatile.base_image`` (the cache's invalidation key).
BASE_FP = "12a0de07e1683f41b169af0612897eae462efdeb84322281e91724c97e32fe0d"


def flavour_env(
    tmp_path: Path,
    mutator=None,
    *,
    instance_kwargs: dict | None = None,
    cache_hit: bool = False,
    base_fingerprint: str = BASE_FP,
):
    """A context for the flavour phase: a flavour-configured manifest,
    a running instance and the run-state fields provision would have
    recorded (``instance``, ``base_image_fingerprint``, and the
    ``flavour_cache`` lookup outcome — a miss by default, or a hit
    pointing at a cached image)."""
    m = load_manifest(tmp_path)
    m.flavor = "kubuntu"
    m.sources = SourcesBlock()
    m.packages = PackagesBlock()
    if mutator is not None:
        mutator(m)
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-inst", status="Running",
                                   **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-inst"
    ctx.state["base_codename"] = "noble"
    if not m.flavor:
        return ctx, store, instance
    ctx.state["base_image_fingerprint"] = base_fingerprint
    alias = lxd.seed_cache_alias(m.flavor, base_fingerprint)
    if cache_hit:
        fingerprint = "a" * 64
        client.add_image(fingerprint, aliases=[
            {"name": alias, "description": "", "target": fingerprint}])
        ctx.state["flavour_cache"] = {
            "hit": True, "alias": alias,
            "fingerprint": fingerprint, "published": False,
        }
    else:
        ctx.state["flavour_cache"] = {
            "hit": False, "alias": alias, "fingerprint": None,
            "published": False,
        }
    return ctx, store, instance


class TestFlavourPhase:
    def test_no_flavour_is_a_no_op(self, tmp_path: Path):
        """Spec F: no flavour → no phase work, no cache."""
        ctx, store, instance = flavour_env(
            tmp_path, mutator=lambda m: setattr(m, "flavor", None))
        pipeline._BEHAVIOURS["flavour"](ctx)
        assert instance.execute_calls == []      # nothing ran
        assert instance.calls == []              # nothing published
        assert "flavour_cache" not in ctx.state
        assert "flavor" not in ctx.state
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert "no flavour configured — nothing to install" in messages

    def test_cache_hit_skips_the_install_and_records_the_flavour_state(
        self, tmp_path: Path
    ):
        ctx, store, instance = flavour_env(tmp_path, cache_hit=True)
        pipeline._BEHAVIOURS["flavour"](ctx)
        # no apt ran, nothing published — the container already carries
        # the seed (provision created it from the cached image)
        assert instance.execute_calls == []
        assert instance.calls == []
        # the flavour state the `flavor_seed_preserved` check needs is
        # recorded either way
        assert ctx.state["flavor"] == "kubuntu"
        assert ctx.state["flavor_seed"] == "kubuntu-desktop"
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("served from the seeded-image cache" in msg
                   for msg in messages)

    def test_cache_miss_installs_the_seed_unattended(self, tmp_path: Path):
        """The three unattended layers (spec F req 3): debconf
        preseed, ``DEBIAN_FRONTEND=noninteractive``, and the
        ``--force-confdef``/``--force-confold`` dpkg options."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, "Need to get 45.7 MB\n"),  # update
            fake_lxd.FakeExecResult(
                0, "Unpacking kubuntu-desktop (…)\nSetting up kubuntu-desktop (…)\n"),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["flavour"](ctx)
        argvs, envs = zip(*exec_argv_and_env(instance))
        # the preseed pipes the debconf defaults into debconf-set-selections
        assert "debconf-set-selections" in argvs[0][2]
        assert "console-setup/charmap select UTF-8" in argvs[0][2]
        assert list(argvs[1]) == ["apt-get", "update"]
        assert list(argvs[2]) == [
            "apt-get", "-y",
            "-o", "Dpkg::Options::=--force-confdef",
            "-o", "Dpkg::Options::=--force-confold",
            "install", "kubuntu-desktop",
        ]
        # every apt command runs with the noninteractive frontend
        assert all(env == {"DEBIAN_FRONTEND": "noninteractive"}
                   for _, env in exec_argv_and_env(instance)[1:])
        # flavour state recorded for the checks
        assert ctx.state["flavor"] == "kubuntu"
        assert ctx.state["flavor_seed"] == "kubuntu-desktop"
        # the full capture went to logs/flavour.log (preseed included)
        flavour_log = (store.logs_path / "flavour.log").read_text(
            encoding="utf-8")
        assert flavour_log.count("exit code: 0") == 3
        assert "debconf-set-selections" in flavour_log
        assert "Setting up kubuntu-desktop" in flavour_log

    def test_apt_output_streams_as_flavour_phase_substeps(
        self, tmp_path: Path
    ):
        """Spec F req 2: the install's noteworthy apt lines surface as
        throttled progress substeps nested under the ``flavour``
        phase."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, "Need to get 45.7 MB\n"),
            fake_lxd.FakeExecResult(0, "Setting up kubuntu-desktop\n"),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["flavour"](ctx)
        substeps = [e for e in store.read_events()
                    if e["type"] == "substep"]
        assert [(e["phase"], e["msg"]) for e in substeps] == [
            ("flavour", "Need to get 45.7 MB"),
            ("flavour", "Setting up kubuntu-desktop"),
        ]
        assert all(e["progress"] is True for e in substeps)

    def test_a_failing_install_fails_the_phase(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, ""),                    # update
            fake_lxd.FakeExecResult(100, "", "E: Unable to locate package"),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["flavour"](ctx)
        message = str(excinfo.value)
        assert "installing the seed metapackage 'kubuntu-desktop' failed" \
            in message
        assert "logs/flavour.log" in message
        # the failure was captured; nothing was published
        assert instance.calls == []

    def test_missing_instance_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance = flavour_env(tmp_path)
        del ctx.state["instance"]
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["flavour"](ctx)
        assert "no container was provisioned" in str(excinfo.value)


class TestFlavourPublish:
    def test_successful_install_publishes_the_seeded_image(
        self, tmp_path: Path
    ):
        """Spec F req 5: a miss installs and publishes a cache image
        keyed by (base fingerprint, flavour) — a second run with the
        same pair finds it."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, ""),                    # update
            fake_lxd.FakeExecResult(0, "Setting up kubuntu-desktop\n"),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["flavour"](ctx)
        # the instance was stopped for the publish and brought back
        assert ("publish", False, True) in instance.calls
        assert instance._status == "Running"
        # the published image is registered with the cache alias
        alias = lxd.seed_cache_alias("kubuntu", BASE_FP)
        image = lxd.get_image_by_alias(ctx.client, alias)
        assert image.type == "container"
        assert image.aliases[0]["name"] == alias
        assert image.aliases[0]["description"] == lxd.SEED_CACHE_DESCRIPTION
        # the run state records the publish + the image's fingerprint
        assert ctx.state["flavour_cache"] == {
            "hit": False,
            "alias": alias,
            "fingerprint": image.fingerprint,
            "published": True,
        }
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any(f"cache image published as '{alias}'" in msg
                   for msg in messages)

    def test_publish_failure_is_non_fatal_and_restarts_the_instance(
        self, tmp_path: Path, monkeypatch
    ):
        """Spec F edge case: a publish failure (e.g. LXD's "image
        already exists") must not fail the run; the instance still
        comes back Running for the phases that follow."""
        from upgrade_verify import lxd as lxd_module

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, ""),                    # update
            fake_lxd.FakeExecResult(0, ""),
        ]}

        def failing_publish(instance, alias, **kwargs):
            # stopped for the attempt, never published, never restarted
            raise lxd_module.LxdError("The image already exists")

        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        monkeypatch.setattr(lxd_module, "publish_instance_as_image",
                            failing_publish)
        pipeline._BEHAVIOURS["flavour"](ctx)  # no raise
        assert instance._status == "Running"
        assert ctx.state["flavour_cache"]["published"] is False
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("publishing the cache image failed (non-fatal"
                   in msg for msg in messages)

    def test_publish_without_a_cache_record_is_skipped(self, tmp_path: Path):
        """No ``flavour_cache`` record (no base fingerprint — the
        lookup could not be keyed): the install ran, but there is
        nothing to key a published image by."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                    # preseed
            fake_lxd.FakeExecResult(0, ""),                    # update
            fake_lxd.FakeExecResult(0, ""),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        del ctx.state["flavour_cache"]
        pipeline._BEHAVIOURS["flavour"](ctx)
        assert instance.calls == []          # nothing published
        assert "flavour_cache" not in ctx.state


class TestFlavourStop:
    """The out-of-band stop marker observed inside the no-timeout
    flavour phase (B1): on every streamed output chunk (the only hook
    that runs while the unbounded install executes — raising there
    aborts the exec instead of waiting for it), between the phase's
    steps, and before the cache publish. A stopped phase ends the run
    with verdict `stopped` via RunStop — never a phase failure."""

    @staticmethod
    def _planting_run_command(store, monkeypatch, match, *, after=False):
        """Wrap ``lxd.run_command`` so the first call whose argv matches
        drops the stop marker — simulating `stop` from another
        terminal. ``match`` receives the argv; ``after=True`` plants
        once the call has RETURNED (a stop landing after the step)."""
        original = lxd.run_command
        planted = {"done": False}

        def run_command(instance, argv, **kwargs):
            plant = not planted["done"] and match(list(argv))
            planted["done"] = planted["done"] or plant
            if plant and not after:
                state_module.request_stop(store.run_dir)
            result = original(instance, argv, **kwargs)
            if plant and after:
                state_module.request_stop(store.run_dir)
            return result

        monkeypatch.setattr(lxd, "run_command", run_command)

    def test_stop_mid_install_interrupts_the_streaming_exec(
        self, tmp_path: Path, monkeypatch
    ):
        """A `stop` during the flavour install lands on the next
        streamed output chunk: the run ends with verdict `stopped` (the
        phase counts as done, like every RunStop checkpoint), the seed
        install never completes and nothing is published."""
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs={
                "stdout": "Get: line one\nSetting up line two\n"})
        self._planting_run_command(
            store, monkeypatch,
            lambda argv: argv[:2] == ["apt-get", "update"])

        specs = [pipeline.PhaseSpec(
            id="flavour", title="flavour seed", timeout=None,
            run=pipeline._BEHAVIOURS["flavour"])]
        verdict = pipeline.Pipeline(ctx, specs).execute()

        assert verdict == pipeline.VERDICT_STOPPED
        assert [p["status"] for p in ctx.state["phases"]] == \
            [pipeline.PHASE_DONE]
        assert "stop requested" in ctx.state["verdict_reason"]
        # the install was interrupted: only the preseed and the apt-get
        # update began (the update raised mid-stream), the seed
        # install never ran, no flavour state, no publish
        assert [call[0][:2] for call in instance.execute_calls] == [
            ("sh", "-c"), ("apt-get", "update")]
        assert "flavor" not in ctx.state
        assert instance.publish_calls == 0
        # the stop was journalled like at every other checkpoint
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("stop requested" in msg for msg in messages)

    def test_stop_between_the_apt_steps_never_runs_apt(
        self, tmp_path: Path, monkeypatch
    ):
        """A `stop` landing while the debconf preseed runs is observed
        at the step head — before any apt command executes."""
        ctx, store, instance = flavour_env(tmp_path)
        self._planting_run_command(
            store, monkeypatch,
            lambda argv: argv[0] == "sh")     # the preseed call

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["flavour"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "the run ends before the flavour phase's" \
            in excinfo.value.reason
        # the preseed ran; no apt step began
        assert [call[0][:2] for call in instance.execute_calls] == \
            [("sh", "-c")]

    def test_stop_that_killed_the_command_stops_instead_of_failing(
        self, tmp_path: Path, monkeypatch
    ):
        """The real-LXD abort path: the interrupted exec's killed
        command exits non-zero (no output was streamed after the stop,
        so the chunk checkpoint never fired) — the marker converts the
        PhaseError into the clean stop, and the partial capture still
        lands in logs/flavour.log."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                  # preseed
            fake_lxd.FakeExecResult(137, ""),                 # update
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        self._planting_run_command(
            store, monkeypatch,
            lambda argv: argv[:2] == ["apt-get", "update"])

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["flavour"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "the flavour install of 'kubuntu-desktop' was " \
            "interrupted" in excinfo.value.reason
        assert "flavor" not in ctx.state
        assert instance.publish_calls == 0
        flavour_log = (store.logs_path / "flavour.log").read_text(
            encoding="utf-8")
        assert "exit code: 137" in flavour_log

    def test_stop_after_the_install_skips_the_cache_publish(
        self, tmp_path: Path, monkeypatch
    ):
        """A `stop` landing while the finished install's result returns
        is observed before the cache publish: the flavour state is
        recorded (the install did complete) but the instance is never
        published."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                  # preseed
            fake_lxd.FakeExecResult(0, "Need to get 45.7 MB\n"),
            fake_lxd.FakeExecResult(0, "Setting up kubuntu-desktop\n"),
        ]}
        ctx, store, instance = flavour_env(
            tmp_path, instance_kwargs=instance_kwargs)
        self._planting_run_command(
            store, monkeypatch,
            lambda argv: "install" in argv, after=True)  # the seed install

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["flavour"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "before publishing the seeded image" in excinfo.value.reason
        # the install finished and recorded its state; only the publish
        # was skipped
        assert ctx.state["flavor"] == "kubuntu"
        assert ctx.state["flavor_seed"] == "kubuntu-desktop"
        assert instance.publish_calls == 0
        assert instance.calls == []


class TestFlavourCacheLookup:
    """The provision-side half: choose the create source (spec F
    req 7 — the cache decision spans provision and flavour)."""

    def _lookup_env(self, tmp_path, *, flavor="kubuntu", vm=False,
                    fingerprint=BASE_FP, cached_fingerprint=None):
        m = load_manifest(tmp_path)
        m.flavor = flavor
        if vm:
            m.lxd.type = "vm"
        client = fake_lxd.FakeClient(project="uv-unit")
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-fresh"
        instance = client.add_instance("uv-fresh")
        alias = lxd.seed_cache_alias(flavor, fingerprint, vm=vm)
        if cached_fingerprint is not None:
            client.add_image(cached_fingerprint, aliases=[
                {"name": alias, "description": "",
                 "target": cached_fingerprint}])
        return ctx, store, instance, alias

    def _run_lookup(self, ctx, instance, fingerprint):
        return pipeline._cache_lookup_and_maybe_replace(
            ctx, instance, {"type": "image", "protocol": "simplestreams"},
            {"root": {"type": "disk", "path": "/", "pool": "workshop"}}
            if ctx.manifest.lxd.type == "vm" else None,
            fingerprint)

    def test_miss_keeps_the_instance_and_records_it(
        self, tmp_path: Path
    ):
        ctx, store, instance, alias = self._lookup_env(tmp_path)
        result = self._run_lookup(ctx, instance, BASE_FP)
        assert result is instance
        assert ctx.state["flavour_cache"] == {
            "hit": False, "alias": alias,
            "fingerprint": None, "published": False,
        }
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("no seeded image for" in msg for msg in messages)

    def test_hit_replaces_the_instance_with_one_from_the_cache(
        self, tmp_path: Path
    ):
        cached_fp = "b" * 64
        ctx, store, instance, alias = self._lookup_env(
            tmp_path, cached_fingerprint=cached_fp)
        result = self._run_lookup(ctx, instance, BASE_FP)
        # the fresh instance was deleted and created anew from the
        # cached image's fingerprint, same name
        assert ("delete", True) in instance.calls
        bodies = [body for body, _ in ctx.client.instance_post_calls]
        assert len(bodies) == 1
        assert bodies[0]["name"] == "uv-fresh"
        assert bodies[0]["source"] == {"type": "image",
                                       "fingerprint": cached_fp}
        # the replacement carries the cached image as its base image
        assert result is not instance
        assert result.config["volatile.base_image"] == cached_fp
        # the lookup outcome is recorded for the flavour phase
        assert ctx.state["flavour_cache"] == {
            "hit": True, "alias": alias,
            "fingerprint": cached_fp, "published": False,
        }
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("created from the seeded image" in msg
                   for msg in messages)

    def test_hit_pins_the_vm_type_and_root_device(self, tmp_path: Path):
        cached_fp = "c" * 64
        ctx, store, instance, alias = self._lookup_env(
            tmp_path, vm=True, cached_fingerprint=cached_fp)
        result = self._run_lookup(ctx, instance, BASE_FP)
        body, _ = ctx.client.instance_post_calls[0]
        assert body["type"] == "virtual-machine"
        assert body["devices"]["root"]["pool"] == "workshop"
        assert result.type == "virtual-machine"

    def test_the_fingerprint_is_the_invalidation_key(self, tmp_path: Path):
        """Spec F: a base-image update resolves to a new fingerprint →
        a new alias → the old cache entry no longer matches."""
        cached_fp = "b" * 64
        old_fp = "0" * 64
        ctx, store, instance, alias = self._lookup_env(tmp_path)
        # the only cached image was seeded from an OLDER base image
        old_alias = lxd.seed_cache_alias("kubuntu", old_fp)
        ctx.client.add_image(cached_fp, aliases=[
            {"name": old_alias, "description": "", "target": cached_fp}])
        result = self._run_lookup(ctx, instance, BASE_FP)
        assert result is instance         # today's fingerprint misses
        assert ctx.state["flavour_cache"]["hit"] is False
        assert ctx.state["flavour_cache"]["alias"] == alias
        assert ctx.state["flavour_cache"]["alias"] != old_alias

    def test_a_failed_lookup_degrades_to_a_miss(
        self, tmp_path: Path, monkeypatch
    ):
        from upgrade_verify import lxd as lxd_module

        ctx, store, instance, alias = self._lookup_env(tmp_path)

        def failing_lookup(client, alias):
            raise lxd_module.LxdError("connection reset by peer")

        monkeypatch.setattr(lxd_module, "get_image_by_alias", failing_lookup)
        result = self._run_lookup(ctx, instance, BASE_FP)
        assert result is instance
        assert ctx.state["flavour_cache"]["hit"] is False
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("treating it as a miss" in msg for msg in messages)

    def test_no_flavour_never_touches_the_cache(self, tmp_path: Path):
        ctx, store, instance, alias = self._lookup_env(tmp_path, flavor=None)
        result = self._run_lookup(ctx, instance, BASE_FP)
        assert result is instance
        assert "flavour_cache" not in ctx.state

    def test_no_fingerprint_disables_the_cache_with_a_warning(
        self, tmp_path: Path
    ):
        ctx, store, instance, alias = self._lookup_env(tmp_path)
        self._run_lookup(ctx, instance, "")
        assert "flavour_cache" not in ctx.state
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("recorded no fingerprint" in msg for msg in messages)


class TestProvisionRecordsTheBaseFingerprint:
    def test_provision_records_the_resolved_base_fingerprint(
        self, tmp_path: Path
    ):
        """The created instance's ``volatile.base_image`` (what LXD
        resolved the manifest image alias to) lands in the run state —
        the seeded-image cache's invalidation key."""
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={
                "config": {"volatile.base_image": BASE_FP},
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "noble\n"),   # os-release
                    fake_lxd.FakeExecResult(0, "amd64\n"),   # architecture
                ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        m.flavor = None    # the fixture manifest sets ubuntu-desktop
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)
        assert ctx.state["base_image_fingerprint"] == BASE_FP
        # no flavour in this manifest → no cache lookup at all
        assert "flavour_cache" not in ctx.state

    def test_flavourless_provision_never_publishes_or_looks_up(
        self, tmp_path: Path
    ):
        """The acceptance criterion "no flavour → no cache, no phase
        work": a flavourless manifest leaves the image store alone."""
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "noble\n"),
                    fake_lxd.FakeExecResult(0, "amd64\n"),
                ]},
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        m.flavor = None    # the fixture manifest sets ubuntu-desktop
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)
        pipeline._BEHAVIOURS["flavour"](ctx)
        assert ctx.client.images_map == {}
        assert "flavour_cache" not in ctx.state


class TestPreconditionsSources:
    def test_applies_changes_and_records_requested_and_effective_sets(
        self, tmp_path: Path
    ):
        # the effective set drops backports: the file's pocket set
        # becomes exactly the requested list
        block = SourcesBlock(pockets=["release", "updates", "security"])

        def set_sources(m):
            m.sources = block

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, render_with(block)),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_sources, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)

        # the rewritten file was pushed and holds exactly the set
        pushed = instance.files.pushed[sources_module.APT_SOURCES_PATH]
        assert "noble-backports" not in pushed
        assert "noble-updates" in pushed
        # requested + effective sets recorded for the JSON result
        assert ctx.state["sources"]["requested"]["pockets"] \
            == ["release", "updates", "security"]
        assert ctx.state["sources"]["requested"]["components"] is None
        assert ctx.state["sources"]["effective"]["pockets"] \
            == ["release", "security", "updates"]
        assert ctx.state["sources"]["effective"]["components"] == [
            "main", "multiverse", "restricted", "universe",
        ]
        # before/after snapshots of the sources file
        before = (store.logs_path / "sources.before.txt").read_text(encoding="utf-8")
        after = (store.logs_path / "sources.after.txt").read_text(encoding="utf-8")
        assert "noble-backports" in before
        assert "noble-backports" not in after

    def test_component_set_is_applied_and_recorded(self, tmp_path: Path):
        block = SourcesBlock(components=["main", "universe"])

        def set_sources(m):
            m.sources = block

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, render_with(block)),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_sources, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)

        pushed = instance.files.pushed[sources_module.APT_SOURCES_PATH]
        components_lines = [line for line in pushed.splitlines()
                            if line.startswith("Components:")]
        assert components_lines == ["Components: main universe",
                                    "Components: main universe"]
        assert ctx.state["sources"]["requested"]["pockets"] is None
        assert ctx.state["sources"]["requested"]["components"] \
            == ["main", "universe"]
        assert ctx.state["sources"]["effective"]["components"] == [
            "main", "universe",
        ]

    def test_without_requests_nothing_is_written_but_sets_are_recorded(
        self, tmp_path: Path
    ):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        assert instance.files.pushed == {}
        assert ctx.state["sources"]["effective"]["pockets"] == [
            "backports", "release", "security", "updates",
        ]
        assert ctx.state["sources"]["requested"]["pockets"] is None
        assert ctx.state["sources"]["requested"]["components"] is None

    def test_proxy_is_pushed_as_an_apt_conf_snippet(self, tmp_path: Path):
        def set_proxy(m):
            m.sources.proxy = "http://proxy.example.com:3128"

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_proxy, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        pushed = instance.files.pushed[sources_module.APT_PROXY_CONF_PATH]
        assert pushed == sources_module.proxy_conf("http://proxy.example.com:3128")

    def test_ppas_are_added_via_add_apt_repository(self, tmp_path: Path):
        def set_ppas(m):
            m.sources.ppas = ["ppa:owner/name"]

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read
            fake_lxd.FakeExecResult(0, ""),             # tool probe (present)
            fake_lxd.FakeExecResult(0, "added"),        # add-apt-repository
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read-back
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_ppas, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert argvs[2] == ["add-apt-repository", "--yes", "--no-update",
                            "ppa:owner/name"]
        sources_log = (store.logs_path / "sources.log").read_text(encoding="utf-8")
        assert "add-apt-repository" in sources_log

    def test_missing_add_apt_repository_is_installed_first(self, tmp_path: Path):
        def set_ppas(m):
            m.sources.ppas = ["ppa:owner/name"]

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read
            fake_lxd.FakeExecResult(1, ""),             # tool probe (missing)
            fake_lxd.FakeExecResult(0, ""),             # apt-get update
            fake_lxd.FakeExecResult(0, ""),             # install s-p-common
            fake_lxd.FakeExecResult(0, ""),             # add-apt-repository
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read-back
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_ppas, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert argvs[3] == sources_module.SOFTWARE_PROPERTIES_INSTALL

    def test_unreadable_sources_file_fails_the_phase(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(1, "", "cat: No such file or directory"),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        assert "cannot read /etc/apt/sources.list.d/ubuntu.sources" \
            in str(excinfo.value)

    def test_malformed_sources_file_fails_the_phase(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "this is not a deb822 file\n"),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        assert "cannot apply the requested sources changes" in str(excinfo.value)
        assert "malformed deb822" in str(excinfo.value)

    def test_push_failure_fails_the_phase_with_a_clear_message(
        self, tmp_path: Path, monkeypatch
    ):
        """Increment 5 review follow-up: a failing sources push must be
        a clean PhaseError, not a cryptic raw API exception."""
        from upgrade_verify import lxd as lxd_module

        block = SourcesBlock(pockets=["release", "updates", "security"])

        def set_sources(m):
            m.sources = block

        def failing_push(instance, path, data):
            raise RuntimeError("connection reset by peer")

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_sources, instance_kwargs=instance_kwargs)
        monkeypatch.setattr(lxd_module, "push_file", failing_push)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        message = str(excinfo.value)
        assert "cannot push the rewritten sources file" in message
        assert sources_module.APT_SOURCES_PATH in message
        assert "connection reset by peer" in message

    def test_proxy_push_failure_fails_the_phase_with_a_clear_message(
        self, tmp_path: Path, monkeypatch
    ):
        from upgrade_verify import lxd as lxd_module

        def set_proxy(m):
            m.sources.proxy = "http://proxy.example.com:3128"

        def failing_push(instance, path, data):
            raise RuntimeError("boom")

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_proxy, instance_kwargs=instance_kwargs)
        monkeypatch.setattr(lxd_module, "push_file", failing_push)
        # the sources file itself needs no push; the proxy push raises
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        assert "cannot push the apt proxy configuration" in str(excinfo.value)


class TestPreconditionsPackages:
    def test_install_remove_hold_run_in_order_unattended(
        self, tmp_path: Path
    ):
        def set_packages(m):
            m.packages = PackagesBlock(install=["sl"], remove=["cowsay"],
                                       hold=["sl"])

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_packages, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, envs = zip(*exec_argv_and_env(instance))
        assert list(argvs[2:]) == [
            ["apt-get", "update"],
            ["apt-get", "-y", "install", "sl"],
            ["apt-get", "-y", "remove", "cowsay"],
            ["apt-mark", "hold", "sl"],
        ]
        assert all(env == {"DEBIAN_FRONTEND": "noninteractive"}
                   for env in envs[2:])
        packages_log = (store.logs_path / "packages.log").read_text(encoding="utf-8")
        assert packages_log.count("exit code: 0") == 4
        assert "$ apt-mark hold sl" in packages_log

    def test_failing_operation_fails_the_phase_with_the_log_pointer(
        self, tmp_path: Path
    ):
        def set_packages(m):
            m.packages.install = ["nonexistent-package"]

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, ""),             # apt-get update
            fake_lxd.FakeExecResult(100, "", "E: Unable to locate package"),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_packages, instance_kwargs=instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        message = str(excinfo.value)
        assert "'install' operation failed with exit code 100" in message
        assert "logs/packages.log" in message
        assert "Unable to locate package" \
            in (store.logs_path / "packages.log").read_text(encoding="utf-8")

    def test_no_packages_means_no_apt_calls(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert all(argv[0] == "cat" for argv in argvs)


#: The release-upgrades file an LTS base ships: commented examples
#: (which must survive) around the effective ``Prompt=lts`` policy.
RELEASE_UPGRADES_LTS = """\
# Default behavior and configuration for release-upgrade.

[Default]
# Prompt values:
#   lts      - only Long Term Support (LTS) releases are offered
#   normal   - any release
#Prompt=lts
Prompt=lts
"""


class TestPreconditionsReleasePrompt:
    """The preconditions phase's third step (devel runs only): the
    release-upgrader's ``Prompt`` policy is set to ``normal`` so
    ``do-release-upgrade -d`` can offer the devel release."""

    def devel_env(self, tmp_path: Path, *, release_upgrades: str | None = None):
        """A preconditions context for a devel manifest. ``release_upgrades``
        seeds the container's policy file through the files API (the
        fake's pull/push surface); ``None`` leaves it absent."""
        def set_devel(m):
            m.upgrade.kind = "devel"

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),  # sources read-back
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_devel, instance_kwargs=instance_kwargs)
        if release_upgrades is not None:
            instance.files.stored[upgrader.RELEASE_UPGRADES_PATH] = \
                release_upgrades.encode("utf-8")
        return ctx, store, instance

    def test_devel_rewrites_lts_to_normal_preserving_comments(
        self, tmp_path: Path
    ):
        ctx, store, instance = self.devel_env(
            tmp_path, release_upgrades=RELEASE_UPGRADES_LTS)
        pipeline._BEHAVIOURS["preconditions"](ctx)

        pushed = instance.files.pushed[upgrader.RELEASE_UPGRADES_PATH]
        # every line survives byte-for-byte — commented examples
        # included — except the one uncommented assignment
        assert pushed.splitlines(keepends=True) == [
            "# Default behavior and configuration for release-upgrade.\n",
            "\n",
            "[Default]\n",
            "# Prompt values:\n",
            "#   lts      - only Long Term Support (LTS) releases "
            "are offered\n",
            "#   normal   - any release\n",
            "#Prompt=lts\n",
            "Prompt=normal\n",
        ]
        # the outcome is recorded in the run state …
        assert ctx.state["release_prompt"] == {
            "path": upgrader.RELEASE_UPGRADES_PATH,
            "changed": True,
            "value": "normal",
        }
        # … described in an event line …
        assert any("release-upgrades" in e["msg"]
                   for e in store.read_events() if e["type"] == "log")
        # … and snapshotted before/after
        before = (store.logs_path / "release-upgrades.before.txt"
                  ).read_text(encoding="utf-8")
        after = (store.logs_path / "release-upgrades.after.txt"
                 ).read_text(encoding="utf-8")
        assert before == RELEASE_UPGRADES_LTS
        assert after == pushed

    def test_devel_appends_when_there_is_no_uncommented_prompt_line(
        self, tmp_path: Path
    ):
        ctx, store, instance = self.devel_env(
            tmp_path, release_upgrades="#Prompt=normal\n[Default]\n")
        pipeline._BEHAVIOURS["preconditions"](ctx)
        pushed = instance.files.pushed[upgrader.RELEASE_UPGRADES_PATH]
        assert pushed == "#Prompt=normal\n[Default]\nPrompt=normal\n"
        assert ctx.state["release_prompt"]["changed"] is True

    def test_devel_already_normal_file_is_not_written(self, tmp_path: Path):
        already = RELEASE_UPGRADES_LTS.replace("Prompt=lts\n",
                                               "Prompt=normal\n")
        ctx, store, instance = self.devel_env(
            tmp_path, release_upgrades=already)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        assert instance.files.pushed == {}
        assert ctx.state["release_prompt"] == {
            "path": upgrader.RELEASE_UPGRADES_PATH,
            "changed": False,
            "value": "normal",
        }
        assert any("already 'normal'" in e["msg"]
                   for e in store.read_events() if e["type"] == "log")
        # the "after" snapshot still records the effective content
        after = (store.logs_path / "release-upgrades.after.txt"
                 ).read_text(encoding="utf-8")
        assert after == already

    def test_devel_missing_file_is_created(self, tmp_path: Path):
        ctx, store, instance = self.devel_env(tmp_path)
        pipeline._BEHAVIOURS["preconditions"](ctx)
        pushed = instance.files.pushed[upgrader.RELEASE_UPGRADES_PATH]
        assert pushed == "[Default]\nPrompt=normal\n"
        assert ctx.state["release_prompt"]["changed"] is True
        # the "before" snapshot marks the file as absent
        before = (store.logs_path / "release-upgrades.before.txt"
                  ).read_text(encoding="utf-8")
        assert before == "(absent)\n"
        assert any("absent" in e["msg"]
                   for e in store.read_events() if e["type"] == "log")

    def test_lts_kind_leaves_the_file_untouched(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        # kind: lts — the fixture manifest's own value
        ctx, store, instance = preconditions_env(
            tmp_path, instance_kwargs=instance_kwargs)
        instance.files.stored[upgrader.RELEASE_UPGRADES_PATH] = \
            RELEASE_UPGRADES_LTS.encode("utf-8")
        pipeline._BEHAVIOURS["preconditions"](ctx)
        assert instance.files.pushed == {}
        assert "release_prompt" not in ctx.state
        assert not (store.logs_path / "release-upgrades.before.txt").exists()
        assert not (store.logs_path / "release-upgrades.after.txt").exists()

    def test_local_subject_leaves_the_file_untouched(self, tmp_path: Path):
        def set_local(m):
            # upgrader: local — no kind at all (forbidden by validation)
            m.upgrade.kind = None
            m.upgrade.upgrader = "local"
            m.upgrade.local = manifest_module.LocalSubject(dir=str(tmp_path))

        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
            fake_lxd.FakeExecResult(0, NOBLE_SOURCES),
        ]}
        ctx, store, instance = preconditions_env(
            tmp_path, set_local, instance_kwargs=instance_kwargs)
        instance.files.stored[upgrader.RELEASE_UPGRADES_PATH] = \
            RELEASE_UPGRADES_LTS.encode("utf-8")
        pipeline._BEHAVIOURS["preconditions"](ctx)
        assert instance.files.pushed == {}
        assert "release_prompt" not in ctx.state
        assert not (store.logs_path / "release-upgrades.before.txt").exists()
        assert not (store.logs_path / "release-upgrades.after.txt").exists()

    def test_read_failure_fails_the_phase_with_a_clear_message(
        self, tmp_path: Path, monkeypatch
    ):
        from upgrade_verify import lxd as lxd_module

        def failing_pull(instance, path):
            raise RuntimeError("connection reset by peer")

        ctx, store, instance = self.devel_env(tmp_path)
        monkeypatch.setattr(lxd_module, "pull_file", failing_pull)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        message = str(excinfo.value)
        assert f"cannot read {upgrader.RELEASE_UPGRADES_PATH} " \
            "in container 'uv-inst'" in message
        assert "connection reset by peer" in message

    def test_push_failure_fails_the_phase_with_a_clear_message(
        self, tmp_path: Path, monkeypatch
    ):
        from upgrade_verify import lxd as lxd_module

        def failing_push(instance, path, data):
            raise RuntimeError("connection reset by peer")

        ctx, store, instance = self.devel_env(
            tmp_path, release_upgrades=RELEASE_UPGRADES_LTS)
        monkeypatch.setattr(lxd_module, "push_file", failing_push)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["preconditions"](ctx)
        message = str(excinfo.value)
        assert "cannot push the rewritten release-upgrades file " \
            "to the container" in message
        assert upgrader.RELEASE_UPGRADES_PATH in message
        assert "connection reset by peer" in message


# ---------------------------------------------------------------------------
# Baseline: apt update + unattended full-upgrade
# ---------------------------------------------------------------------------


class TestBaselinePhase:
    def _baseline_env(self, tmp_path: Path, **instance_kwargs):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance("uv-base", **instance_kwargs)
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-base"
        return ctx, store, instance

    def test_runs_update_then_full_upgrade_unattended(self, tmp_path: Path):
        ctx, store, instance = self._baseline_env(tmp_path)
        pipeline._BEHAVIOURS["baseline"](ctx)
        argvs, envs = zip(*exec_argv_and_env(instance))
        assert list(argvs) == [["apt-get", "update"],
                               ["apt-get", "-y", "full-upgrade"]]
        assert all(env == {"DEBIAN_FRONTEND": "noninteractive"} for env in envs)
        log = (store.logs_path / "baseline.log").read_text(encoding="utf-8")
        assert "$ apt-get update" in log
        assert "$ apt-get -y full-upgrade" in log
        assert log.count("exit code: 0") == 2

    def test_update_failure_fails_before_full_upgrade_runs(self, tmp_path: Path):
        ctx, store, instance = self._baseline_env(tmp_path, exit_code=100)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["baseline"](ctx)
        assert "baseline apt-get update failed with exit code 100" \
            in str(excinfo.value)
        assert "logs/baseline.log" in str(excinfo.value)
        assert len(instance.execute_calls) == 1

    def test_full_upgrade_failure_fails_the_phase(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "All packages are up to date.\n"),
            fake_lxd.FakeExecResult(100, "", "E: broken"),
        ]}
        ctx, store, instance = self._baseline_env(tmp_path,
                                                   **instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["baseline"](ctx)
        assert "baseline apt-get full-upgrade failed with exit code 100" \
            in str(excinfo.value)


# ---------------------------------------------------------------------------
# Baseline download progress (inc. "progress"): streamed apt lines
# ---------------------------------------------------------------------------


class TestBaselineProgress:
    #: apt-get update transcript: noteworthy download beats around one
    #: quiet progress line (which must NOT narrate).
    UPDATE_OUTPUT = (
        "Reading package lists...\n"
        "Need to get 45.7 MB of archives.\n"
        "Get:1 http://archive.ubuntu.com/ubuntu noble InRelease [256 kB]\n"
        "Fetched 45.7 MB in 4s (11.4 MB/s)\n"
        "Progress: [ 12%]\n"
    )
    #: full-upgrade transcript: quiet progress stretch, then the
    #: unpack/configure beats.
    UPGRADE_OUTPUT = (
        "Progress: [  8%]\n"
        "Unpacking libc6 (2.39-0ubuntu8) ...\n"
        "Setting up libc6 (2.39-0ubuntu8) ...\n"
    )

    def _baseline_env(self, tmp_path: Path, stdout: str):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance(
            "uv-base", exec_results=[
                fake_lxd.FakeExecResult(0, stdout),   # apt-get update
                fake_lxd.FakeExecResult(0, stdout),   # full-upgrade
            ])
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-base"
        return ctx, store, instance

    def test_noteworthy_lines_become_substeps_and_the_log_stays_whole(
        self, tmp_path: Path
    ):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance(
            "uv-base", exec_results=[
                fake_lxd.FakeExecResult(0, self.UPDATE_OUTPUT),
                fake_lxd.FakeExecResult(0, self.UPGRADE_OUTPUT),
            ])
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-base"
        pipeline._BEHAVIOURS["baseline"](ctx)
        # only the noteworthy apt lines were journalled (bounded: 8
        # output lines → 5 events), each under the baseline phase
        substeps = [(e["phase"], e["msg"])
                    for e in store.read_events() if e["type"] == "substep"]
        assert substeps == [
            ("baseline", "Need to get 45.7 MB of archives."),
            ("baseline",
             "Get:1 http://archive.ubuntu.com/ubuntu noble InRelease "
             "[256 kB]"),
            ("baseline", "Fetched 45.7 MB in 4s (11.4 MB/s)"),
            ("baseline", "Unpacking libc6 (2.39-0ubuntu8) ..."),
            ("baseline", "Setting up libc6 (2.39-0ubuntu8) ..."),
        ]
        # every one of them is flagged as a self-updating progress line
        assert all(e.get("progress") is True
                   for e in store.read_events() if e["type"] == "substep")
        # the streaming did not touch the capture: both command logs
        # carry the FULL output — the quiet lines included
        log = (store.logs_path / "baseline.log").read_text(encoding="utf-8")
        assert "Progress: [ 12%]" in log
        assert "Progress: [  8%]" in log
        assert log.count("exit code: 0") == 2

    def test_quiet_lines_heartbeat_at_most_once_per_interval(
        self, tmp_path: Path, monkeypatch
    ):
        quiet = "Progress: [ 12%]\nProgress: [ 48%]\n"
        # default interval: a fast run emits nothing for quiet lines
        ctx, store, instance = self._baseline_env(tmp_path, quiet)
        pipeline._BEHAVIOURS["baseline"](ctx)
        assert [e for e in store.read_events()
                if e["type"] == "substep"] == []

        # interval elapsed (simulated): every quiet line heartbeats,
        # still one event per line — not per chunk
        monkeypatch.setattr(pipeline, "BASELINE_HEARTBEAT_SECONDS", 0.0)
        ctx, store, instance = self._baseline_env(tmp_path, quiet)
        pipeline._BEHAVIOURS["baseline"](ctx)
        msgs = [e["msg"] for e in store.read_events()
                if e["type"] == "substep"]
        assert msgs == ["Progress: [ 12%]", "Progress: [ 48%]",
                        "Progress: [ 12%]", "Progress: [ 48%]"]

    def test_status_render_nests_the_progress_lines(self, tmp_path,
                                                    monkeypatch):
        """A full checklist render — what ``status``/``status --watch``
        rebuild from state + events — nests the download-progress
        substeps under their own phases."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(
            project="uv-unit",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(0, "noble\n"),   # os-release
                fake_lxd.FakeExecResult(0, "amd64\n"),   # arch
                fake_lxd.FakeExecResult(                    # apt update
                    0, "Need to get 45.7 MB of archives.\n"),
                fake_lxd.FakeExecResult(                    # full-upgrade
                    0, "Unpacking libc6 (2.39-0ubuntu8) ...\n"),
            ]},
        )
        client.operations.script = [
            fake_lxd.FakeOperation(
                "Running", {"download_progress": "40%"}),
            fake_lxd.FakeOperation("Success"),
        ]
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        specs = pipeline.phase_specs(m)
        executor = pipeline.Pipeline(ctx, specs)
        executor._begin(0, specs[0])  # 1/15 provision
        pipeline._BEHAVIOURS["provision"](ctx)
        executor._complete(0, specs[0], pipeline.PHASE_DONE, duration=12.0)
        executor._begin(3, specs[3])  # 4/15 baseline
        pipeline._BEHAVIOURS["baseline"](ctx)
        executor._complete(3, specs[3], pipeline.PHASE_DONE, duration=31.0)

        text = checklist.render(store.read_state(), store.read_events())
        lines = text.splitlines()
        image_line = lines.index("        - retrieving image: 40%")
        unpack_line = lines.index(
            "        - Unpacking libc6 (2.39-0ubuntu8) ...")
        provision_line = next(i for i, ln in enumerate(lines)
                              if "provision container" in ln)
        baseline_line = next(i for i, ln in enumerate(lines)
                             if "baseline (apt update" in ln)
        upgrade_line = next(i for i, ln in enumerate(lines)
                            if "upgrade (attempts" in ln)
        # each progress line nests under ITS phase: the image percent
        # under provision, the apt lines under baseline — before the
        # upgrade phase, whose substeps they must not leak into
        assert provision_line < image_line < baseline_line
        assert baseline_line < unpack_line < upgrade_line
        # a phase's progress substeps collapse to the LAST one — the
        # superseded "Need to get" line no longer renders at all
        assert "Need to get 45.7 MB" not in text

    def test_progress_substeps_carry_the_flag_milestones_do_not(
            self, tmp_path: Path):
        """The two substep emitters differ by one marker: progress
        substeps (``progress: True``) render as one self-updating
        line; the upgrade's milestone substeps stay unflagged so they
        keep rendering as a bounded list."""
        store = make_store(tmp_path)
        ctx = make_context(store)
        pipeline._emit_phase_substep(ctx, "baseline", "Get:1 something")
        pipeline._emit_substep(ctx, "started", "analyzing")
        events = [e for e in store.read_events()
                  if e["type"] == "substep"]
        assert [(e["phase"], e["msg"]) for e in events] == [
            ("baseline", "Get:1 something"),
            ("upgrade", "analyzing"),
        ]
        assert events[0].get("progress") is True
        assert "progress" not in events[1]


# ---------------------------------------------------------------------------
# Reboot emulation: stop/start, Running, /run cleared
# ---------------------------------------------------------------------------


class TestRebootPhase:
    def _reboot_env(self, tmp_path: Path, **instance_kwargs):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance("uv-reb", status="Running",
                                       **instance_kwargs)
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-reb"
        return ctx, store, instance

    def test_stop_start_and_run_cleared(self, tmp_path: Path):
        ctx, store, instance = self._reboot_env(tmp_path)
        pipeline._BEHAVIOURS["reboot_baseline"](ctx)
        assert ("stop", 30, True, True) in instance.calls
        assert ("start", 30, True, True) in instance.calls
        assert instance._status == "Running"
        argvs, _ = zip(*exec_argv_and_env(instance))
        assert list(argvs) == [
            ["touch", pipeline.REBOOT_MARKER_PATH],
            ["test", "!", "-e", pipeline.REBOOT_MARKER_PATH],
        ]
        log = (store.logs_path / "reboot.log").read_text(encoding="utf-8")
        assert log.count("exit code: 0") == 2
        messages = [e["msg"] for e in store.read_events() if e["type"] == "log"]
        assert "reboot emulation complete — /run cleared" in messages

    def test_uncleared_run_fails_the_phase(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),
            fake_lxd.FakeExecResult(1, ""),  # marker still there
        ]}
        ctx, store, instance = self._reboot_env(tmp_path, **instance_kwargs)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["reboot_baseline"](ctx)
        assert "/run was not cleared" in str(excinfo.value)
        # the stop/start cycle still happened before the check failed
        assert ("stop", 30, True, True) in instance.calls


# ---------------------------------------------------------------------------
# Snapshots (phases 7 and 9): pre-upgrade / post-upgrade (fake LXD)
# ---------------------------------------------------------------------------


class TestSnapshotPhase:
    def _snapshot_env(self, tmp_path: Path, **instance_kwargs):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance("uv-snap", status="Running",
                                       **instance_kwargs)
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-snap"
        return ctx, store, instance

    def test_pre_snapshot_creates_and_records(self, tmp_path: Path):
        # the pre phase first collects the container state
        ctx, store, instance = self._snapshot_env(tmp_path, exec_results=[
            fake_lxd.FakeExecResult(0, collector_output()),
        ])
        pipeline._BEHAVIOURS["snapshot_pre_upgrade"](ctx)
        assert instance.snapshot_names == ["pre-upgrade"]
        assert ("snapshot-create", "pre-upgrade", False, True) \
            in instance.calls
        assert ctx.state["snapshots"]["pre"]["name"] == "pre-upgrade"
        # the restore/compare reference is what later increments resolve
        assert store.read_state()["snapshots"]["pre"]["created_at"]
        # the collected pre-state landed in states/pre.json
        pre = json.loads((store.run_dir / "states" / "pre.json")
                         .read_text(encoding="utf-8"))
        assert pre["os_release"]["VERSION_CODENAME"] == "noble"
        assert pre["os_release"]["VERSION_ID"] == "24.04"
        assert pre["packages"]["sl"]["version"] == "1.0.0"
        assert pre["essential"] == ["bash"]
        assert "noble-updates" in pre["sources"]

    def test_pre_snapshot_collection_failure_fails_the_phase(
        self, tmp_path: Path
    ):
        ctx, store, instance = self._snapshot_env(tmp_path, exec_results=[
            fake_lxd.FakeExecResult(1, "", "dpkg-query: boom"),
        ])
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["snapshot_pre_upgrade"](ctx)
        assert "collecting the container state failed" in str(excinfo.value)
        assert instance.snapshot_names == []  # nothing was snapshotted

    def test_post_snapshot_creates_and_records(self, tmp_path: Path):
        ctx, store, instance = self._snapshot_env(tmp_path)
        pipeline._BEHAVIOURS["snapshot_post_upgrade"](ctx)
        assert instance.snapshot_names == ["post-upgrade"]
        assert ctx.state["snapshots"]["post"]["name"] == "post-upgrade"
        # the post phase collects nothing (the checks phase does)
        assert instance.execute_calls == []

    def test_pre_and_post_snapshots_coexist_in_one_run(self, tmp_path: Path):
        ctx, store, instance = self._snapshot_env(tmp_path, exec_results=[
            fake_lxd.FakeExecResult(0, collector_output()),
        ])
        pipeline._BEHAVIOURS["snapshot_pre_upgrade"](ctx)
        pipeline._BEHAVIOURS["snapshot_post_upgrade"](ctx)
        assert sorted(instance.snapshot_names) == ["post-upgrade",
                                                  "pre-upgrade"]
        assert set(ctx.state["snapshots"]) == {"pre", "post"}

    def test_snapshot_failure_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance = self._snapshot_env(
            tmp_path, fail_snapshot=True, exec_results=[
                fake_lxd.FakeExecResult(0, collector_output()),
            ])
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["snapshot_pre_upgrade"](ctx)
        assert "cannot create snapshot 'pre-upgrade'" in str(excinfo.value)
        assert "snapshots" not in ctx.state


# ---------------------------------------------------------------------------
# Pre-upgrade assertions (8): evaluate-all-then-abort (spec E)
# ---------------------------------------------------------------------------

#: A manifest whose pre-upgrade block passes against the fixture
#: pre-state (bash installed, cowsay absent, ssh active).
PRE_PASSING_MANIFEST_YAML = (
    'image: "ubuntu:24.04"\n'
    "upgrade:\n"
    "  kind: lts\n"
    "  upgrader: published\n"
    "assertions:\n"
    "  pre_upgrade:\n"
    "    packages_present: [bash]\n"
    "    packages_absent: [cowsay]\n"
    "    services_active: [ssh]\n"
    "    commands:\n"
    "      - run: \"echo pre-ok\"\n"
)

#: A manifest whose pre-upgrade block has one failing package and one
#: failing service entry (the other entries pass — proving all were
#: evaluated before the abort).
PRE_FAILING_MANIFEST_YAML = (
    'image: "ubuntu:24.04"\n'
    "upgrade:\n"
    "  kind: lts\n"
    "  upgrader: published\n"
    "assertions:\n"
    "  pre_upgrade:\n"
    "    packages_present: [bash, uv-never-installed]\n"
    "    services_active: [ssh, broken]\n"
)


def pre_upgrade_env(
    tmp_path: Path,
    manifest_yaml: str,
    *,
    instance_kwargs: dict | None = None,
    seed_pre_state: bool = True,
):
    """A context + fake running container for the pre-upgrade
    assertions phase. ``states/pre.json`` is seeded as the snapshot
    phase would have written it (the package lists' input); tests that
    want the missing-file error pass ``seed_pre_state=False``."""
    from upgrade_verify import compare as compare_module

    write_manifest(tmp_path, manifest_yaml)
    m = manifest_module.load_manifest(tmp_path).manifest
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-pre", status="Running",
                                   **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-pre"
    ctx.state["base_codename"] = "noble"
    if seed_pre_state:
        pre = compare_module.parse_collected_output(collector_output())
        store.write_json("states/pre.json", pre)
    return ctx, store, instance, m


class TestPreUpgradeAssertionsPhase:
    def test_no_block_is_a_no_op(self, tmp_path: Path):
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n'
                      "  upgrader: published\n",
        )
        pipeline._BEHAVIOURS["pre_upgrade_assertions"](ctx)
        # nothing evaluated, nothing recorded, no exec at all
        assert ctx.state.get("pre_upgrade_assertions") is None
        assert instance.execute_calls == []
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert "no pre-upgrade assertions configured — nothing to check" \
            in messages

    def test_passing_block_records_every_entry(self, tmp_path: Path):
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, PRE_PASSING_MANIFEST_YAML, instance_kwargs={
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "active\n"),   # is-active
                    fake_lxd.FakeExecResult(0, "pre-ok\n"),    # sh -c
                ]})
        pipeline._BEHAVIOURS["pre_upgrade_assertions"](ctx)
        entries = ctx.state["pre_upgrade_assertions"]
        assert [(e["id"], e["status"]) for e in entries] == [
            ("pre_upgrade.packages_present[0]", "pass"),
            ("pre_upgrade.packages_absent[0]", "pass"),
            ("pre_upgrade.services_active[0]", "pass"),
            ("pre_upgrade.commands[0]", "pass"),
        ]
        # the live checks ran in the container; the packages were read
        # from states/pre.json (no dpkg collection exec)
        assert [call[0] for call in instance.execute_calls] == [
            ("systemctl", "is-active", "ssh"),
            ("sh", "-c", "echo pre-ok"),
        ]
        # persisted, and the phase completed (no raise)
        assert len(store.read_state()["pre_upgrade_assertions"]) == 4
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any(msg.startswith("pre-upgrade assertions passed (4 "
                                  "entries)") for msg in messages)

    def test_failing_block_aborts_with_verdict_fail(
        self, tmp_path: Path
    ):
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, PRE_FAILING_MANIFEST_YAML, instance_kwargs={
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "active\n"),   # ssh
                    fake_lxd.FakeExecResult(3, "inactive\n"),   # broken
                ]})
        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["pre_upgrade_assertions"](ctx)
        # evaluate-all-then-abort: BOTH failures recorded and named
        assert excinfo.value.verdict == pipeline.VERDICT_FAIL
        reason = excinfo.value.reason
        assert reason.startswith(
            "2 of 4 pre-upgrade assertion(s) failed: ")
        assert "pre_upgrade.packages_present[1]: " \
            "'uv-never-installed' is NOT installed" in reason
        assert "pre_upgrade.services_active[1]: " in reason
        # every entry was evaluated and persisted — including the
        # passing ones after the first failure
        entries = store.read_state()["pre_upgrade_assertions"]
        assert [(e["id"], e["status"]) for e in entries] == [
            ("pre_upgrade.packages_present[0]", "pass"),
            ("pre_upgrade.packages_present[1]", "fail"),
            ("pre_upgrade.services_active[0]", "pass"),
            ("pre_upgrade.services_active[1]", "fail"),
        ]
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert ("pre-upgrade assertions failed: "
                "pre_upgrade.packages_present[1], "
                "pre_upgrade.services_active[1]") in messages

    def test_the_executor_ends_the_run_before_the_upgrade_phase(
        self, tmp_path: Path
    ):
        """A failing pre-upgrade assertion ends the run with verdict
        ``fail`` before the upgrade: the phase itself counts as done,
        the upgrade phase is skipped and the verdict_reason names the
        failures."""
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, PRE_FAILING_MANIFEST_YAML, instance_kwargs={
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "active\n"),
                    fake_lxd.FakeExecResult(3, "inactive\n"),
                ]})

        def must_not_run(ctx):
            raise AssertionError("the upgrade phase must not run")

        specs = [
            pipeline.PhaseSpec(
                id="pre_upgrade_assertions",
                title="pre-upgrade assertions", timeout=None,
                run=pipeline._BEHAVIOURS["pre_upgrade_assertions"]),
            pipeline.PhaseSpec(id="upgrade", title="upgrade",
                               timeout=None, run=must_not_run),
        ]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_FAIL
        assert [p["status"] for p in ctx.state["phases"]] == [
            pipeline.PHASE_DONE, pipeline.PHASE_SKIPPED,
        ]
        assert ctx.state["verdict"] == pipeline.VERDICT_FAIL
        assert ctx.state["verdict_reason"].startswith(
            "2 of 4 pre-upgrade assertion(s) failed")

    def test_missing_pre_state_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, PRE_PASSING_MANIFEST_YAML, seed_pre_state=False)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["pre_upgrade_assertions"](ctx)
        assert "cannot evaluate the pre-upgrade assertions" \
            in str(excinfo.value)

    def test_missing_instance_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance, m = pre_upgrade_env(
            tmp_path, PRE_PASSING_MANIFEST_YAML)
        del ctx.state["instance"]
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["pre_upgrade_assertions"](ctx)
        assert "no container was provisioned" in str(excinfo.value)


# ---------------------------------------------------------------------------
# The upgrade phase (9), against the fake pylxd client
# ---------------------------------------------------------------------------

#: A published-lts manifest with a tiny per-attempt budget (the poll
#: loop's deadline paths are exercised without real waiting).
UPGRADE_MANIFEST_YAML = (
    'image: "ubuntu:24.04"\n'
    "upgrade:\n"
    "  kind: lts\n"
    "  upgrader: published\n"
    "timeouts:\n"
    "  upgrade: 0s\n"
)


def upgrade_env(
    tmp_path: Path,
    manifest_yaml: str = UPGRADE_MANIFEST_YAML,
    *,
    instance_kwargs: dict | None = None,
):
    """A context + fake running container for upgrade-phase tests."""
    write_manifest(tmp_path, manifest_yaml)
    m = manifest_module.load_manifest(tmp_path).manifest
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-upg", status="Running",
                                   **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-upg"
    ctx.state["base_codename"] = "noble"
    return ctx, store, instance, m


def seed_container_logs(instance, *, main_log: str = "") -> None:
    """Container-side /var/log/dist-upgrade contents, as the LXD files
    API would return them (root fs — pullable even when stopped)."""
    if main_log:
        instance.files.stored["/var/log/dist-upgrade/main.log"] = \
            main_log.encode("utf-8")
    instance.files.stored["/var/log/dist-upgrade/uv-stdout.log"] = \
        b"dpkg noise from the pty\n"


class TestUpgradePhaseSuccess:
    def test_published_success_archives_logs_and_emits_substeps(
        self, tmp_path: Path
    ):
        main_log = ("2026-12-11 09:00:01,101 INFO release-upgrader "
                    "version '1' started\n"
                    "2026-12-11 09:00:01,201 DEBUG Using "
                    "'DistUpgradeViewNonInteractive' view\n"
                    "2026-12-11 09:00:01,401 DEBUG Upgrading from noble "
                    "to resolute\n")
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(0, "New release '26.04' available.\n"),
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),             # rc read
            fake_lxd.FakeExecResult(                            # main.log
                0, f"{len(main_log.encode())}\n---\n{main_log}"),
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]}
        ctx, store, instance, m = upgrade_env(tmp_path,
                                                instance_kwargs=instance_kwargs)
        seed_container_logs(instance, main_log=main_log)
        pipeline._BEHAVIOURS["upgrade"](ctx)

        # the run state's upgrade record
        upgrade = ctx.state["upgrade"]
        assert upgrade["argv"] == ["do-release-upgrade", "-f",
                                  "DistUpgradeViewNonInteractive"]
        assert upgrade["cwd"] is None
        assert upgrade["no_op_detection"].startswith("runtime")
        assert upgrade["attempts_used"] == 1
        assert upgrade["retried"] is False
        assert upgrade["exit_code"] == 0
        assert upgrade["attempts"] == [{
            "n": 1, "outcome": "success", "exit_code": 0, "error": None,
            "duration": upgrade["attempts"][0]["duration"],
            "logs": "logs/attempt-1",
        }]
        # the subject identity: the installed upgrader's version +
        # channel, captured once at phase start (spec C)
        assert ctx.state["subject"] == {
            "type": "published", "channel": "release pocket",
            "version": "1:24.04.10",
        }
        # the no-op preflight really ran first (after the capture)
        assert list(instance.execute_calls[1][0]) == \
            ["do-release-upgrade", "-c"]
        # the runner was launched detached (one exec that returns at once)
        launch_argv = instance.execute_calls[3][0]
        assert launch_argv[0] == "sh" and launch_argv[1] == "-c"
        assert "nohup" in launch_argv[2] and launch_argv[2].endswith("&")
        # per-attempt logs archived for the FINAL attempt too
        assert (store.logs_path / "attempt-1" / "rc").read_text() == "0\n"
        assert (store.logs_path / "attempt-1" / "main.log"
                ).read_text() == main_log
        assert (store.logs_path / "attempt-1" / "uv-stdout.log"
                ).read_text() == "dpkg noise from the pty\n"
        assert (store.logs_path / "attempt-1" / "preflight.log"
                ).read_text().startswith("$ do-release-upgrade -c")
        # sub-steps from the incremental main.log tail
        substeps = [(e["substep"], e["msg"])
                    for e in store.read_events() if e["type"] == "substep"]
        assert substeps == [
            ("started", "release-upgrader started"),
            ("frontend", "frontend confirmed: "
                         "DistUpgradeViewNonInteractive"),
            ("from_to", "upgrading from noble to resolute"),
            ("finished", "upgrade process exited with code 0"),
        ]

    def test_nonzero_exit_code_fails_the_attempt(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:3\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]}
        ctx, store, instance, m = upgrade_env(tmp_path,
                                              instance_kwargs=instance_kwargs)
        seed_container_logs(instance)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "exited with code 3" in str(excinfo.value)
        assert "logs/attempt-1" in str(excinfo.value)
        attempt = ctx.state["upgrade"]["attempts"][0]
        assert attempt["outcome"] == "failed"
        assert attempt["exit_code"] == 3
        # the attempt's evidence was archived before the phase failed
        assert (store.logs_path / "attempt-1" / "rc").read_text() == "3\n"

    def test_local_subject_is_delivered_per_attempt(self, tmp_path,
                                                    local_subject):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  upgrader: local\n"
            f"  local:\n    dir: {local_subject}\n"
        )
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, ""),                      # extract
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        pipeline._BEHAVIOURS["upgrade"](ctx)
        # the tarball was pushed and extracted to /subject
        assert "/subject/uv-subject.tar.gz" in instance.files.pushed
        tarball = instance.files.pushed["/subject/uv-subject.tar.gz"]
        import io as _io
        import tarfile as _tarfile
        with _tarfile.open(fileobj=_io.BytesIO(tarball), mode="r:gz") as tar:
            assert "DistUpgrade/dist-upgrade.py" in tar.getnames()
            assert "data/DistUpgrade.cfg" in tar.getnames()
        extract_argv = instance.execute_calls[0][0]
        assert extract_argv[0] == "sh" and extract_argv[1] == "-c"
        assert "tar -xzf /subject/uv-subject.tar.gz -C /subject" \
            in extract_argv[2]
        # no runtime no-op preflight for the local subject
        assert all("do-release-upgrade" not in " ".join(call[0])
                   for call in instance.execute_calls)
        # the subject identity: digest only — the fixture checkout is
        # not a git repository (spec C: best-effort, non-fatal)
        subject = ctx.state["subject"]
        assert subject == {"type": "local",
                           "digest": upgrader.payload_digest(local_subject)}
        assert not (store.run_dir / "subject").exists()
        upgrade = ctx.state["upgrade"]
        assert upgrade["argv"] == [
            "python3", "/subject/DistUpgrade/dist-upgrade.py",
            "--datadir=.", "--frontend=DistUpgradeViewNonInteractive",
            "--disable-gnu-screen",
        ]
        assert upgrade["cwd"] == "/subject/data"
        assert upgrade["no_op_detection"].startswith("manifest-based")

    def test_missing_local_checkout_fails_clearly(self, tmp_path,
                                                  local_subject):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  upgrader: local\n"
            f"  local:\n    dir: {local_subject}\n"
        )
        ctx, store, instance, m = upgrade_env(tmp_path, manifest_yaml)
        # the checkout vanished between manifest load and the phase
        import shutil as _shutil
        _shutil.rmtree(local_subject)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "does not exist" in str(excinfo.value)


class TestUpgradePollLoopPaths:
    """Every poll-loop failure path is immediate — no path polls
    indefinitely (proposal §5); each test bounds its wall time."""

    def _launched_env(self, tmp_path: Path, *, extra_exec=(),
                      manifest_yaml=UPGRADE_MANIFEST_YAML):
        """An env whose subject is already launched; ``extra_exec``
        scripts the poll's exec results (rc reads, tails, markers)."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            *extra_exec,
        ]}
        return upgrade_env(tmp_path, manifest_yaml,
                           instance_kwargs=instance_kwargs)

    def test_container_stopped_mid_attempt_fails_immediately(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.05)
        ctx, store, instance, m = self._launched_env(tmp_path)
        seed_container_logs(instance)
        instance._status = "Stopped"  # the container died mid-attempt
        started = time.monotonic()
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert time.monotonic() - started < 1  # failed at the next tick
        assert "container stopped/restarted mid-upgrade (state=Stopped)" \
            in str(excinfo.value)
        assert "exit code unrecoverable" in str(excinfo.value)
        attempt = ctx.state["upgrade"]["attempts"][0]
        assert attempt["outcome"] == "failed"
        # best-effort log pull still archived the attempt
        assert (store.logs_path / "attempt-1" / "rc").read_text() \
            .startswith("unknown (")
        assert (store.logs_path / "attempt-1" / "uv-stdout.log").is_file()

    def test_started_marker_vanishing_detects_a_mid_attempt_restart(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.05)
        # a real per-attempt budget: the restart is detected on tick 2,
        # long before the deadline would fire
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        extra = [
            fake_lxd.FakeExecResult(0, ""),   # t1: rc absent
            fake_lxd.FakeExecResult(0, ""),   # t1: tail
            fake_lxd.FakeExecResult(0, ""),   # t1: marker present
            fake_lxd.FakeExecResult(0, ""),   # t2: rc absent
            fake_lxd.FakeExecResult(0, ""),   # t2: tail
            fake_lxd.FakeExecResult(1, ""),   # t2: marker gone
        ]
        ctx, store, instance, m = self._launched_env(
            tmp_path, extra_exec=extra, manifest_yaml=manifest_yaml)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "the container rebooted mid-upgrade" in str(excinfo.value)
        assert "started marker vanished" in str(excinfo.value)

    def test_deadline_exceeded_times_out_the_attempt(self, tmp_path: Path):
        # timeouts.upgrade = 0s (UPGRADE_MANIFEST_YAML): the first tick
        # is already past the deadline
        ctx, store, instance, m = self._launched_env(tmp_path)
        started = time.monotonic()
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert time.monotonic() - started < 1
        assert "upgrade attempt timed out after 0s" in str(excinfo.value)
        assert (store.logs_path / "attempt-1" / "rc").read_text() \
            .startswith("unknown (upgrade attempt timed out")

    def test_malformed_rc_fails_instead_of_hanging(self, tmp_path: Path):
        extra = [fake_lxd.FakeExecResult(0, "uv-rc:oops\n")]
        ctx, store, instance, m = self._launched_env(tmp_path,
                                                     extra_exec=extra)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "malformed" in str(excinfo.value)
        assert "'oops'" in str(excinfo.value)

    def test_empty_rc_fails_instead_of_hanging(self, tmp_path: Path):
        extra = [fake_lxd.FakeExecResult(0, "uv-rc:\n")]
        ctx, store, instance, m = self._launched_env(tmp_path,
                                                     extra_exec=extra)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "malformed" in str(excinfo.value)
        assert "(empty)" in str(excinfo.value)

    def test_transient_lxd_errors_are_tolerated_until_the_deadline(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.05)
        # one flaky status read, then the container keeps Running; the
        # deadline (0s → hit at the first tick) still bounds the attempt
        flaky = {"fail_next": True}

        import upgrade_verify.lxd as lxd_module

        def flaky_status(instance):
            if flaky["fail_next"]:
                flaky["fail_next"] = False
                raise RuntimeError("socket hiccup")
            return "Running"

        monkeypatch.setattr(lxd_module, "instance_status", flaky_status)
        ctx, store, instance, m = self._launched_env(tmp_path)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "timed out after 0s" in str(excinfo.value)
        # the hiccup was reported as a log line, not treated as death
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("transient LXD error" in msg for msg in messages)


class TestUpgradePollLoopCancel:
    """REQUIRED (increment 4 review): the poll loop checks
    ctx.cancel_event every tick and aborts immediately."""

    def test_cancelled_before_launch_returns_without_polling(
        self, tmp_path: Path
    ):
        ctx, store, instance, m = upgrade_env(tmp_path)
        ctx.cancel_event.set()
        pipeline._BEHAVIOURS["upgrade"](ctx)
        # nothing ran: no preflight, no launch, no attempt record
        assert instance.execute_calls == []
        assert "upgrade" not in ctx.state

    def test_cancelled_mid_poll_aborts_immediately(self, tmp_path: Path):
        ctx, store, instance, m = upgrade_env(tmp_path)
        instance.snapshot_names.append("pre-upgrade")
        ctx.cancel_event.set()
        result = pipeline._poll_upgrade_attempt(
            ctx, instance, deadline=time.monotonic() + 3600,
            timeout_seconds=3600)
        assert result.outcome == pipeline.OUTCOME_CANCELLED
        # no LXD call was made after the cancel was observed
        assert instance.execute_calls == []


class TestUpgradeStop:
    """The out-of-band stop marker (verb `stop`, inc. "stop") observed
    by the upgrade phase: at the poll-tick head (mid-attempt, the
    attempt still archives its logs) and at the attempt-loop head
    (before any retry snapshot restore)."""

    @staticmethod
    def _planting_run_command(store, monkeypatch):
        """Wrap ``lxd.run_command`` so the first attempt-scoped container
        exec also drops the stop marker — simulating `stop` from another
        terminal while the poll loop is between ticks. The
        subject-identity dpkg-query runs before the attempt loop; the
        marker must land INSIDE attempt 1 (a marker planted at the
        capture would be observed at the loop head, before any
        attempt)."""
        from upgrade_verify import lxd

        original = lxd.run_command
        planted = {"done": False}

        def run_command(instance, argv, **kwargs):
            if not planted["done"] and argv[0] != "dpkg-query":
                planted["done"] = True
                state_module.request_stop(store.run_dir)
            return original(instance, argv, **kwargs)

        monkeypatch.setattr(lxd, "run_command", run_command)

    def test_poll_loop_returns_outcome_stopped_mid_poll(
        self, tmp_path: Path, monkeypatch
    ):
        ctx, store, instance, m = upgrade_env(tmp_path)
        self._planting_run_command(store, monkeypatch)

        result = pipeline._poll_upgrade_attempt(
            ctx, instance, deadline=time.monotonic() + 3600,
            timeout_seconds=3600)

        assert result.outcome == pipeline.OUTCOME_STOPPED
        # the stop was journalled as a log line
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("stop requested" in msg for msg in messages)

    def test_mid_attempt_stop_archives_and_raises_runstop(
        self, tmp_path: Path, monkeypatch
    ):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, instance_kwargs=instance_kwargs)
        seed_container_logs(instance)
        self._planting_run_command(store, monkeypatch)

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "stop requested" in excinfo.value.reason
        # the "every attempt archives" invariant holds — with the
        # stop reason in place of an exit code
        assert (store.logs_path / "attempt-1" / "rc").read_text() \
            == "stopped (stop requested)\n"
        assert (store.logs_path / "attempt-1" / "uv-stdout.log").is_file()
        attempt = ctx.state["upgrade"]["attempts"][0]
        assert attempt["outcome"] == pipeline.OUTCOME_STOPPED
        assert "stop requested" in attempt["error"]
        assert attempt["exit_code"] is None

    def test_stop_during_a_retry_raises_runstop_without_a_restore(
        self, tmp_path: Path, monkeypatch
    ):
        """Attempt 1 fails, `stop` lands while its logs are archived:
        the attempt-loop head observes the marker BEFORE the retry's
        pre-upgrade snapshot restore — no restore, clean RunStop."""
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n"
            "retries: 1\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            # attempt 1: subject exits 3
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:3\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        seed_container_logs(instance)
        instance.snapshot_names.append("pre-upgrade")

        original_archive = pipeline._archive_attempt_logs

        def archive(ctx, instance, number, *, rc_text):
            # `stop` from another terminal while the archive runs
            if number == 1:
                state_module.request_stop(store.run_dir)
            return original_archive(ctx, instance, number, rc_text=rc_text)

        monkeypatch.setattr(pipeline, "_archive_attempt_logs", archive)

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "stop requested before attempt 2" in excinfo.value.reason
        # NO snapshot restore happened after the marker appeared
        assert not [call for call in instance.calls
                    if call[0] == "restore"]
        # the failed attempt's evidence was still archived (with its
        # own rc text), and no second attempt was recorded
        assert (store.logs_path / "attempt-1" / "rc").read_text() == "3\n"
        attempts = ctx.state["upgrade"]["attempts"]
        assert len(attempts) == 1
        assert attempts[0]["outcome"] == pipeline.OUTCOME_FAILED


class TestUpgradeRetry:
    def test_retry_restores_pre_upgrade_after_archiving_attempt_logs(
        self, tmp_path: Path
    ):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n"
            "retries: 1\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            # attempt 1: subject exits 3
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:3\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
            # attempt 2 (after the snapshot restore): subject exits 0
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        seed_container_logs(instance, main_log="attempt log line\n")
        instance.snapshot_names.append("pre-upgrade")  # from phase 7

        pipeline._BEHAVIOURS["upgrade"](ctx)

        # the pre-upgrade snapshot was restored exactly once, between
        # the two attempts
        restores = [call for call in instance.calls
                    if call[0] == "restore"]
        assert restores == [("restore", "pre-upgrade", True)]
        # both attempts archived their logs (attempt 1 BEFORE the
        # restore — the restore would have destroyed them)
        assert (store.logs_path / "attempt-1" / "rc").read_text() == "3\n"
        assert (store.logs_path / "attempt-1" / "main.log"
                ).read_text() == "attempt log line\n"
        assert (store.logs_path / "attempt-2" / "rc").read_text() == "0\n"
        # the event log proves the archive happened before the restore
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert messages.index(
            "attempt 1 logs archived to logs/attempt-1/"
        ) < messages.index(
            "attempt 2/2: restoring the pre-upgrade snapshot first "
            "(the failed attempt's logs were archived before this restore)"
        ) < messages.index("attempt 2 logs archived to logs/attempt-2/")
        # the run state records both attempts and the retry
        upgrade = ctx.state["upgrade"]
        assert upgrade["attempts_used"] == 2
        assert upgrade["retried"] is True
        assert upgrade["exit_code"] == 0
        assert [a["outcome"] for a in upgrade["attempts"]] == \
            ["failed", "success"]
        assert [a["exit_code"] for a in upgrade["attempts"]] == [3, 0]
        assert [a["n"] for a in upgrade["attempts"]] == [1, 2]

    def test_exhausted_retries_fail_the_phase_with_the_last_error(
        self, tmp_path: Path
    ):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n"
            "retries: 1\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        failing = [
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:9\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query (once per phase)
            *failing, *failing,
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        instance.snapshot_names.append("pre-upgrade")
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "exited with code 9" in str(excinfo.value)
        assert ctx.state["upgrade"]["attempts_used"] == 2
        assert [a["outcome"] for a in ctx.state["upgrade"]["attempts"]] \
            == ["failed", "failed"]

    def test_retry_without_pre_upgrade_snapshot_fails_clearly(
        self, tmp_path: Path
    ):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n"
            "retries: 1\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        failing = [
            fake_lxd.FakeExecResult(0, ""),                      # -c
            fake_lxd.FakeExecResult(0, ""),                      # rm
            fake_lxd.FakeExecResult(0, ""),                      # launch
            fake_lxd.FakeExecResult(0, "uv-rc:9\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
        ]
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query (once per phase)
            *failing, *failing,
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        # no pre-upgrade snapshot exists (phase 7 never ran)
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["upgrade"](ctx)
        assert "cannot restore snapshot 'pre-upgrade'" in str(excinfo.value)


class TestUpgradeNoOpDetection:
    def test_no_op_preflight_stops_the_run_with_verdict_no_upgrade(
        self, tmp_path: Path
    ):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(
                1, "No new release found.\n"),                   # -c
        ]}
        ctx, store, instance, m = upgrade_env(tmp_path,
                                              instance_kwargs=instance_kwargs)
        # run the behaviour through a real executor: the carried
        # verdict must end the run cleanly (phase done, rest skipped)
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        executor = pipeline.Pipeline(ctx, specs)
        verdict = executor.execute()
        assert verdict == pipeline.VERDICT_NO_UPGRADE
        assert [p["status"] for p in ctx.state["phases"]] == \
            [pipeline.PHASE_DONE]
        assert ctx.state["verdict_reason"] == \
            "do-release-upgrade -c reported no new release: " \
            "No new release found."
        # the subject identity was still captured at phase start
        assert ctx.state["subject"] == {
            "type": "published", "channel": "release pocket",
            "version": "1:24.04.10",
        }
        # the subject was never launched
        assert all("nohup" not in " ".join(call[0])
                   for call in instance.execute_calls)
        attempt = ctx.state["upgrade"]["attempts"][0]
        assert attempt["outcome"] == "no_upgrade"
        assert attempt["exit_code"] is None
        # the preflight evidence was archived
        assert (store.logs_path / "attempt-1" / "preflight.log"
                ).read_text().startswith("$ do-release-upgrade -c")

    def test_devel_preflight_mirrors_the_d_channel(self, tmp_path: Path):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: devel\n"
            "  upgrader: published\n"
            "timeouts:\n"
            "  upgrade: 0s\n"
        )
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:23.10.1\n"),     # dpkg-query
            fake_lxd.FakeExecResult(1, "No new release found.\n"),  # -c
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_NO_UPGRADE
        assert list(instance.execute_calls[1][0]) == \
            ["do-release-upgrade", "-c", "-d"]

    def test_proposed_preflight_mirrors_the_p_channel(self, tmp_path: Path):
        manifest_yaml = (
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: proposed\n"
            "timeouts:\n"
            "  upgrade: 0s\n"
        )
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(1, "No new release found.\n"),  # -c
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_NO_UPGRADE
        assert list(instance.execute_calls[1][0]) == \
            ["do-release-upgrade", "-c", "-p"]
        # the proposed channel is the subject's identity channel
        assert ctx.state["subject"] == {
            "type": "proposed", "channel": "proposed pocket",
            "version": "1:24.04.10",
        }

    def test_preflight_failure_is_not_a_no_op(self, tmp_path: Path):
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(0, "1:24.04.10\n"),   # dpkg-query
            fake_lxd.FakeExecResult(2, "something is broken\n"),  # -c
        ]}
        ctx, store, instance, m = upgrade_env(tmp_path,
                                              instance_kwargs=instance_kwargs)
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_FAIL
        assert "preflight failed with exit code 2" \
            in ctx.state["phases"][0]["error"]


class TestSubjectIdentity:
    """Feature C: the upgrade subject's identity is captured at run
    time — published/proposed once at phase start (dpkg-query,
    best-effort), local per delivery (git fields + payload digest, the
    diff stored under ``subject/`` when the tree is dirty)."""

    @staticmethod
    def _local_manifest(checkout: Path) -> str:
        return ('image: "ubuntu:24.04"\n'
                "upgrade:\n"
                "  upgrader: local\n"
                f"  local:\n    dir: {checkout}\n")

    LOCAL_SUCCESS_EXEC = [
        fake_lxd.FakeExecResult(0, ""),                      # extract
        fake_lxd.FakeExecResult(0, ""),                      # rm
        fake_lxd.FakeExecResult(0, ""),                      # launch
        fake_lxd.FakeExecResult(0, "uv-rc:0\n"),             # rc read
        fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
        fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
    ]

    def test_dirty_local_delivery_records_identity_and_stores_the_diff(
        self, tmp_path: Path, git_subject: Path
    ):
        """The dirty acceptance case: one tracked modification plus one
        untracked file — the digest covers both (both are packed), the
        stored diff only the tracked one (spec C's accepted asymmetry:
        the digest is authoritative, the diff a convenience)."""
        (git_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
            "#!/usr/bin/env python3\n# modified mid-branch\n",
            encoding="utf-8")
        (git_subject / "DistUpgrade" / "untracked.py").write_text(
            "never committed\n", encoding="utf-8")
        ctx, store, instance, m = upgrade_env(
            tmp_path, self._local_manifest(git_subject),
            instance_kwargs={"exec_results": list(self.LOCAL_SUCCESS_EXEC)})
        pipeline._BEHAVIOURS["upgrade"](ctx)

        subject = ctx.state["subject"]
        assert subject["type"] == "local"
        assert subject["repo"] == \
            "https://git.example.invalid/ubuntu-release-upgrader.git"
        assert subject["commit"]
        assert subject["branch"] == "uv-tests"
        assert subject["dirty"] is True
        assert subject["digest"] == upgrader.payload_digest(git_subject)
        # the untracked file IS in the digest (it ships in the tarball)
        (git_subject / "DistUpgrade" / "untracked.py").unlink()
        assert upgrader.payload_digest(git_subject) != subject["digest"]
        # the diff landed in the run dir and only has the tracked change
        diff_path = store.run_dir / state_module.SUBJECT_DIFF_RELATIVE
        diff = diff_path.read_text(encoding="utf-8")
        assert "+# modified mid-branch" in diff
        assert "untracked.py" not in diff
        # the state names the stored artifact (like an attempt's logs)
        assert subject["diff"] == state_module.SUBJECT_DIFF_RELATIVE

    def test_clean_local_delivery_marks_clean(self, tmp_path: Path,
                                              git_subject: Path):
        ctx, store, instance, m = upgrade_env(
            tmp_path, self._local_manifest(git_subject),
            instance_kwargs={"exec_results": list(self.LOCAL_SUCCESS_EXEC)})
        pipeline._BEHAVIOURS["upgrade"](ctx)

        subject = ctx.state["subject"]
        assert subject["dirty"] is False
        assert "diff" not in subject
        # a clean tree stores no diff artifact at all
        assert not (store.run_dir / state_module.SUBJECT_DIFF_RELATIVE).exists()
        assert not (store.run_dir / "subject").exists()

    def test_a_retrys_delivery_overwrites_the_earlier_capture(
        self, tmp_path: Path, git_subject: Path, monkeypatch
    ):
        """B2: each delivery overwrites the subject state, so the FINAL
        attempt's identity prevails — attempt 1 delivers a clean tree,
        the checkout is dirtied between attempts, and the recorded
        identity is attempt 2's (dirty, with the new diff)."""
        manifest_yaml = self._local_manifest(git_subject) + (
            "retries: 1\n"
            "timeouts:\n"
            "  upgrade: 30s\n"
        )
        instance_kwargs = {"exec_results": [
            # attempt 1: subject exits 9
            *self.LOCAL_SUCCESS_EXEC[:3],
            fake_lxd.FakeExecResult(0, "uv-rc:9\n"),             # rc read
            fake_lxd.FakeExecResult(0, "0\n---\n"),              # tail
            fake_lxd.FakeExecResult(0, ""),                      # dpkg glob
            # attempt 2: subject exits 0
            *self.LOCAL_SUCCESS_EXEC,
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, manifest_yaml, instance_kwargs=instance_kwargs)
        instance.snapshot_names.append("pre-upgrade")

        original_restore = lxd.restore_snapshot

        def dirtying_restore(instance_arg, name, **kwargs):
            # the checkout changes between the two deliveries
            (git_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
                "#!/usr/bin/env python3\n# dirtied between attempts\n",
                encoding="utf-8")
            return original_restore(instance_arg, name, **kwargs)

        monkeypatch.setattr(lxd, "restore_snapshot", dirtying_restore)
        pipeline._BEHAVIOURS["upgrade"](ctx)

        subject = ctx.state["subject"]
        assert subject["dirty"] is True  # attempt 2's capture stands
        diff = (store.run_dir / state_module.SUBJECT_DIFF_RELATIVE
                ).read_text(encoding="utf-8")
        assert "+# dirtied between attempts" in diff

    def test_missing_git_binary_records_digest_only(
        self, tmp_path: Path, local_subject: Path, monkeypatch
    ):
        """A missing git binary degrades to digest-only — the delivery
        and the run proceed (spec C: best-effort, non-fatal)."""
        def no_git(*args, **kwargs):
            raise FileNotFoundError("git: not found")

        real_identity = upgrader.git_identity
        monkeypatch.setattr(
            upgrader, "git_identity",
            lambda checkout: real_identity(checkout, run=no_git))
        ctx, store, instance, m = upgrade_env(
            tmp_path, self._local_manifest(local_subject),
            instance_kwargs={"exec_results": list(self.LOCAL_SUCCESS_EXEC)})
        pipeline._BEHAVIOURS["upgrade"](ctx)

        assert ctx.state["subject"] == {
            "type": "local",
            "digest": upgrader.payload_digest(local_subject),
        }

    def test_failed_dpkg_query_records_a_null_version(
        self, tmp_path: Path
    ):
        """do-release-upgrade's package may be absent from a minimal
        image: version null, phase never fails (the no-op preflight
        still ends the run cleanly with verdict no_upgrade)."""
        instance_kwargs = {"exec_results": [
            fake_lxd.FakeExecResult(                    # dpkg-query
                1, "", "dpkg-query: no packages found"),
            fake_lxd.FakeExecResult(1, "No new release found.\n"),  # -c
        ]}
        ctx, store, instance, m = upgrade_env(
            tmp_path, instance_kwargs=instance_kwargs)
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_NO_UPGRADE
        assert ctx.state["subject"] == {
            "type": "published", "channel": "release pocket",
            "version": None,
        }
        # the best-effort failure was journalled
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("cannot determine the upgrader package version" in msg
                   for msg in messages)

    def test_a_broken_exec_during_the_capture_records_a_null_version(
        self, tmp_path: Path, monkeypatch
    ):
        """Even a raising exec (dead container API mid-query) records
        the null version and lets the phase run its course."""
        original = lxd.run_command

        def exploding(instance, argv, **kwargs):
            if argv[0] == "dpkg-query":
                raise RuntimeError("container exec broke")
            return original(instance, argv, **kwargs)

        monkeypatch.setattr(lxd, "run_command", exploding)
        ctx, store, instance, m = upgrade_env(tmp_path, instance_kwargs={
            "exec_results": [
                fake_lxd.FakeExecResult(1, "No new release found.\n"),  # -c
            ]})
        specs = [pipeline.PhaseSpec(
            id="upgrade", title="upgrade", timeout=None,
            run=pipeline._BEHAVIOURS["upgrade"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_NO_UPGRADE
        assert ctx.state["subject"]["version"] is None
        assert ctx.state["subject"]["channel"] == "release pocket"


class TestAptTermTail:
    """Unit tests for the combined tail: parse and apt-term splitting."""

    def test_combined_output_parses_both_sections(self):
        """The structured format: a base64-wrapped apt-term section in
        front of the plain main.log section, however binary the pty
        content."""
        term_bytes = (b"(Reading database ... \r"
                      b"(Reading database ... 5%\r"
                      b"Preparing to unpack .../libc6.deb ...\r\n"
                      b"Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...\r")
        main = "2026-12-14 10:00:00,1 DEBUG openCache()\n"
        b64 = base64.b64encode(term_bytes).decode("ascii")
        text = (f"uv-term {len(term_bytes)}\n{b64}\n"
                f"uv-main {len(main.encode())}\n---\n{main}")
        main_chunk, main_size, term_chunk, term_size = \
            pipeline._parse_tail_output(text)
        assert main_chunk == main
        assert main_size == len(main.encode())
        assert term_chunk == term_bytes.decode("utf-8", errors="replace")
        assert term_size == len(term_bytes)

    def test_multiline_base64_wrapping_is_joinable(self):
        """base64 wraps long output; the parse joins the lines."""
        term_bytes = b"Setting up libc6 (2.44-1ubuntu2.2) ...\n" * 3
        wrapped = base64.encodebytes(term_bytes).decode("ascii")
        text = (f"uv-term {len(term_bytes)}\n{wrapped}"
                f"uv-main 0\n---\n")
        _, _, term_chunk, term_size = pipeline._parse_tail_output(text)
        assert term_chunk == term_bytes.decode()
        assert term_size == len(term_bytes)

    def test_legacy_main_only_output_still_parses(self):
        """An exec result without the structured header is the plain
        main-only form — the poll loop's original tail format."""
        main = "2026-12-14 10:00:00,1 DEBUG openCache()\n"
        main_chunk, main_size, term_chunk, term_size = \
            pipeline._parse_tail_output(f"21\n---\n{main}")
        assert (main_chunk, main_size) == (main, 21)
        assert (term_chunk, term_size) == ("", 0)

    def test_empty_and_garbage_output_yields_no_data(self):
        for text in ("", "oops\n", "uv-term notanumber\n"):
            assert pipeline._parse_tail_output(text) == ("", 0, "", 0)

    def test_missing_uv_main_header_keeps_the_parsed_term_size(self):
        """A truncated exec result (uv-term header parsed, uv-main
        never arrived) must NOT report term size 0: that would make
        the poll loop treat the file as truncated, reset the term
        offset and re-read (re-emitting) the apt-term tail."""
        term = b"Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...\r"
        b64 = base64.b64encode(term).decode()
        text = f"uv-term {len(term)}\n{b64}\nno uv-main header follows"
        main_chunk, main_size, term_chunk, term_size = \
            pipeline._parse_tail_output(text)
        # the parsed size is preserved: the caller keeps its byte
        # offset and never re-reads the already-consumed bytes
        assert term_size == len(term)
        assert main_chunk == "" and main_size == 0
        # no term chunk either — the b64 section's end is unknown
        # without the header, so nothing is decoded and re-fed
        assert term_chunk == ""



class TestAptTermProgressFeed:
    """Unit tests for the throttled apt-term progress emitter."""

    def test_splits_on_carriage_return_and_newline_and_filters(self):
        feed = pipeline._AptTermProgress()
        chunk = ("(Reading database ... \r"
                 "(Reading database ... 5%\r"
                 "(Reading database ... 44404 files and directories "
                 "currently installed.)\r"
                 "Preparing to unpack .../libc6.deb ...\r"
                 "Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...\r"
                 "Log started: 2026-12-14  14:16:33\n"
                 "Setting up libc6:amd64 (2.44-1ubuntu2.2) ...\n"
                 "dpkg: error processing foo configured to not "
                 "installed\r")
        # exactly ONE line back: the most recent meaningful fragment,
        # however many fragments the chunk carried
        assert feed.feed(chunk) == ("dpkg: error processing foo "
                                    "configured to not installed")
        assert feed.feed("\r\n dpkg-deb: building package 'bar'\n") == \
            "dpkg-deb: building package 'bar'"

    def test_prefix_filter_matches_the_meaningful_beats(self):
        feed = pipeline._AptTermProgress()
        meaningful = [
            "Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...",
            "Setting up libc6:amd64 (2.44-1ubuntu2.2) ...",
            "Preparing to unpack .../libc6_2.44_amd64.deb ...",
            "Processing triggers for libc-bin (2.44-1ubuntu2.2) ...",
            "Selecting previously unselected package libssl4:amd64.",
            "dpkg: error processing blah",
            "dpkg-deb: building package 'baz'",
        ]
        noise = [
            "(Reading database ... 5%)",
            "Log started: 2026-12-14  14:16:33",
            "Get:1 http://archive.ubuntu.com/…",  # downloads: absent
        ]
        for line in meaningful:
            assert pipeline._AptTermProgress().feed(line + "\n") == \
                line
        for line in noise:
            assert pipeline._AptTermProgress().feed(line + "\n") is None

    def test_throttle_at_most_one_event_per_feed(self):
        """One chunk with hundreds of package lines yields ONE line —
        the most recent — so the per-tick event volume is bounded."""
        feed = pipeline._AptTermProgress()
        chunk = "".join(
            f"Unpacking pkg{i} (1.0) ...\n" for i in range(500)
        ) + "Setting up lastpkg (1.0) ...\n"
        assert feed.feed(chunk) == "Setting up lastpkg (1.0) ..."

    def test_partial_fragment_is_buffered_until_completed(self):
        feed = pipeline._AptTermProgress()
        assert feed.feed("Unpacking lib") is None
        assert feed.feed("c6 (2.44-1ubuntu2.2) over (2.39) ...\r") == \
            "Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ..."

    def test_flush_surfaces_a_trailing_meaningful_fragment(self):
        feed = pipeline._AptTermProgress()
        # the \r\n completes the first fragment; the second line is
        # partial and stays buffered
        assert feed.feed(
            "Unpacking a (1) ...\r\nSetting up b (2) ...") == \
            "Unpacking a (1) ..."
        assert feed.flush() == "Setting up b (2) ..."
        # quiet tails: no leftover state
        assert feed.flush() is None

    def test_reset_drops_a_buffered_partial_fragment(self):
        """reset() forgets a buffered partial fragment: the following
        feed must not stitch the stale fragment onto fresh bytes, and
        flush() must not surface it either."""
        feed = pipeline._AptTermProgress()
        # the \r completes the first fragment (returned); the second
        # line is partial and stays buffered
        assert feed.feed("Setting up libc6 (2.44) ...\r\n"
                         "Unpacking lib") == "Setting up libc6 (2.44) ..."
        feed.reset()
        # the stale partial must not join the new chunk's fragments
        # nor reappear at the attempt's end
        assert feed.feed("Setting up libc-bin (2.44) ...\r\n") == \
            "Setting up libc-bin (2.44) ..."
        assert feed.flush() is None



class TestUpgradeInstallProgress:
    """The poll loop surfaces the package installation live."""

    @staticmethod
    def _combined(main: str = "", term: bytes = b"") -> str:
        """The combined-tail exec result for (main, term) tails."""
        b64 = base64.b64encode(term).decode("ascii")
        out = f"uv-term {len(term)}\n"
        if b64:
            out += b64 + "\n"
        out += f"uv-main {len(main.encode())}\n---\n{main}"
        return out

    def _poll(self, tmp_path, monkeypatch, extra_exec):
        """A one-shot poll loop env: fast ticks, no heartbeats (the
        interval is pinned far above any test runtime), scriptable
        exec results."""
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.0)
        monkeypatch.setattr(pipeline, "UPGRADE_HEARTBEAT_SECONDS", 3600.0)
        ctx, store, instance, m = upgrade_env(tmp_path)
        instance.exec_results.extend(extra_exec)
        result = pipeline._poll_upgrade_attempt(
            ctx, instance, deadline=time.monotonic() + 3600,
            timeout_seconds=3600)
        return ctx, store, instance, result

    def test_install_progress_events_carry_phase_and_progress_flag(
        self, tmp_path: Path, monkeypatch
    ):
        term1 = (b"(Reading database ... 5%\r"
                 b"Preparing to unpack .../libc6.deb ...\r"
                 b"Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...\r")
        term2 = (b"Setting up libc6:amd64 (2.44-1ubuntu2.2) ...\r"
                 b"Selecting previously unselected pkg libssl4:amd64.\r"
                 b"dpkg-deb: building package 'core'\r")
        extra = [
            fake_lxd.FakeExecResult(0, ""),   # t1: rc absent
            fake_lxd.FakeExecResult(          # t1: combined tail
                0, self._combined(term=term1)),
            fake_lxd.FakeExecResult(0, ""),   # t1: marker present
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),  # t2: rc present
            fake_lxd.FakeExecResult(          # t2: combined tail
                0, self._combined(term=term2)),
        ]
        ctx, store, instance, result = self._poll(tmp_path, monkeypatch, extra)
        assert result.outcome == "finished" and result.exit_code == 0
        progress = [e for e in store.read_events()
                    if e["type"] == "substep" and e.get("progress")]
        # exactly one progress event per tick, the most recent line:
        assert [e["msg"] for e in progress] == [
            "Unpacking libc6 (2.44-1ubuntu2.2) over (2.39) ...",
            "dpkg-deb: building package 'core'",
        ]
        assert all(e["phase"] == "upgrade" for e in progress)

    def test_one_event_per_tick_with_dropped_intermediates(
        self, tmp_path: Path, monkeypatch
    ):
        """The throttle: a tick seeing many meaningful lines emits ONE
        event; the archived apt-term.log stays the complete record."""
        many = b"".join(f"Unpacking pkg{i} (1.0) ...\n".encode()
                        for i in range(300))
        extra = [
            fake_lxd.FakeExecResult(0, ""),   # t1: rc absent
            fake_lxd.FakeExecResult(0, self._combined(term=many)),
            fake_lxd.FakeExecResult(0, ""),   # t1: marker present
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),  # t2: rc present
            fake_lxd.FakeExecResult(0, ""),
        ]
        ctx, store, instance, result = self._poll(
            tmp_path, monkeypatch, extra)
        progress = [e for e in store.read_events()
                    if e["type"] == "substep" and e.get("progress")]
        assert [e["msg"] for e in progress] == \
            ["Unpacking pkg299 (1.0) ..."]

    def test_one_tail_exec_per_tick(self, tmp_path: Path, monkeypatch):
        """The two tails ride ONE exec per tick — the combined-tail
        script carries main.log AND apt-term.log in a single
        round-trip."""
        extra = [
            fake_lxd.FakeExecResult(0, ""),   # t1: rc absent
            fake_lxd.FakeExecResult(          # t1: combined tail
                0, self._combined(main="x", term=b"Unpacking a (1) ...\r")),
            fake_lxd.FakeExecResult(0, ""),   # t1: marker present
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),  # t2: rc present
            fake_lxd.FakeExecResult(0, self._combined()),
        ]
        ctx, store, instance, result = self._poll(
            tmp_path, monkeypatch, extra)
        # t1 (rc, tail, marker) + t2 (rc, tail): five execs, one of
        # which is the combined tail — never one exec per file
        assert len(instance.execute_calls) == 5
        tails = [argv for argv, _ in instance.execute_calls
                 if "uv-term" in argv[2]]
        assert len(tails) == 2

    def test_missing_or_empty_apt_term_yields_no_progress_events(
        self, tmp_path: Path, monkeypatch
    ):
        main = ("2026-12-14 10:00:00,1 DEBUG openCache()\n"
                "2026-12-14 10:00:05,2 DEBUG cache.commit() returned "
                "True\n")
        extra = [
            fake_lxd.FakeExecResult(0, ""),   # t1: rc absent
            fake_lxd.FakeExecResult(0, self._combined(main=main)),
            fake_lxd.FakeExecResult(0, ""),   # t1: marker present
            fake_lxd.FakeExecResult(0, "uv-rc:0\n"),  # t2: rc present
            fake_lxd.FakeExecResult(0, self._combined()),
        ]
        ctx, store, instance, result = self._poll(tmp_path, monkeypatch, extra)
        events = [e for e in store.read_events()
                  if e["type"] == "substep"]
        # milestones parsed from main.log; none flagged progress
        assert [(e["substep"], e["msg"]) for e in events] == [
            ("open_cache", "analyzing the system (apt cache opened)"),
            ("commit", "installing upgrades (commit returned True)"),
        ]
        assert all("progress" not in e for e in events)


class TestUpgradeHeartbeat:
    """The upgrade heartbeat: a progress substep when NEITHER tail
    produced a substep for UPGRADE_HEARTBEAT_SECONDS — the guaranteed
    liveness floor (apt-term.log may be missing or not written live).

    A fake clock (each time.monotonic() call advances 10 s) makes the
    30 s interval testable without real waiting."""

    STEP = 10.0  # seconds advanced per time.monotonic() call

    def _quiet_ticks(self, count: int, *, final_rc: str = "uv-rc:0\n"):
        """``count`` quiet ticks' exec results (rc, empty tail,
        marker) plus a final tick whose rc read finishes the attempt."""
        extra = [
            result
            for _ in range(count)
            for result in (
                fake_lxd.FakeExecResult(0, ""),   # rc absent
                fake_lxd.FakeExecResult(0, ""),   # tail: nothing new
                fake_lxd.FakeExecResult(0, ""),   # marker present
            )
        ]
        extra.append(fake_lxd.FakeExecResult(0, final_rc))  # rc present
        extra.append(fake_lxd.FakeExecResult(0, ""))        # final tail
        return extra

    def _run_poll(self, tmp_path, monkeypatch, extra, *, started=0.0):
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.0)
        step = {"t": 0.0}

        def monotonic():
            step["t"] += self.STEP
            return step["t"]

        monkeypatch.setattr(time, "monotonic", monotonic)
        ctx, store, instance, m = upgrade_env(tmp_path)
        instance.exec_results.extend(extra)
        result = pipeline._poll_upgrade_attempt(
            ctx, instance, deadline=float("inf"), timeout_seconds=3600,
            started=started)
        return store, result

    @staticmethod
    def _heartbeats(store) -> list[str]:
        return [e["msg"] for e in store.read_events()
                if e["type"] == "substep" and e.get("progress")]

    def test_heartbeat_fires_on_quiet_stretch_with_elapsed(
        self, tmp_path: Path, monkeypatch
    ):
        """Quiet ticks: heartbeats carry the upgrade phase, the
        progress flag, the quiet stretch and the elapsed time."""
        monkeypatch.setattr(pipeline, "UPGRADE_HEARTBEAT_SECONDS", 25.0)
        store, result = self._run_poll(
            tmp_path, monkeypatch, self._quiet_ticks(4))
        assert result.outcome == "finished"
        beats = self._heartbeats(store)
        assert beats, "quiet ticks must produce heartbeats"
        assert all("still working" in msg and "elapsed" in msg
                   for msg in beats)

    def test_heartbeat_resets_when_a_substep_is_emitted(
        self, tmp_path: Path, monkeypatch
    ):
        """A main.log milestone resets the clock: the heartbeat's
        quiet stretch counts from the LAST substep, not the run's
        start — the second heartbeat reports ~30 s again (a missing
        reset would report ~50 s, measured from the first heartbeat).
        The timeline is exact under the 10 s-per-call fake clock:
        ticks are (rc, tail, marker) execs; monotonic calls per tick
        are the heartbeat's quiet check, [elapsed when it fires] and
        the deadline check."""
        monkeypatch.setattr(pipeline, "UPGRADE_HEARTBEAT_SECONDS", 25.0)
        main = "2026-12-11 09:00:01,101 INFO release-upgrader " \
               "version '1' started\n"

        def tail_result(text: str = "") -> fake_lxd.FakeExecResult:
            return fake_lxd.FakeExecResult(
                0, f"uv-term 0\nuv-main {len(text)}\n---\n{text}")

        def tick(tail_text: str = "") -> list:
            return [
                fake_lxd.FakeExecResult(0, ""),  # rc absent
                tail_result(tail_text),          # combined tail
                fake_lxd.FakeExecResult(0, ""),  # marker present
            ]

        extra = [*tick(), *tick(), *tick(main), *tick(), *tick()]
        extra += [fake_lxd.FakeExecResult(0, "uv-rc:0\n"),   # rc present
                  fake_lxd.FakeExecResult(0, "")]             # final tail
        store, result = self._run_poll(tmp_path, monkeypatch, extra)
        assert result.outcome == "finished"
        events = [e for e in store.read_events() if e["type"] == "substep"]
        milestones = [e for e in events if not e.get("progress")]
        beats = self._heartbeats(store)
        assert [(e["substep"], e["msg"]) for e in milestones] == [
            ("started", "release-upgrader started")]
        # both heartbeats report a quiet stretch measured from the
        # LAST substep: the first from the run's start, the second
        # from the t3 milestone — proving the clock resets
        assert beats == [
            "still working — no new log output for 30s (elapsed 50.0s)",
            "still working — no new log output for 30s (elapsed 2m00s)",
        ]

    def test_heartbeat_fires_when_apt_term_is_missing_or_empty(
        self, tmp_path: Path, monkeypatch
    ):
        """The guaranteed floor: no apt-term data at all (the file
        missing or empty) still heartbeats — driven by nothing but
        the absence of substeps."""
        # tail results that carry a main.log tail but NO term bytes
        monkeypatch.setattr(pipeline, "UPGRADE_HEARTBEAT_SECONDS", 0.0)
        ctx, store, instance, m = upgrade_env(tmp_path)
        extra = [item for _ in range(2)
                 for item in (
                     fake_lxd.FakeExecResult(0, ""),      # rc absent
                     fake_lxd.FakeExecResult(0, "uv-term 0\nuv-main 0\n"
                                            "---\n"),     # no term bytes
                     fake_lxd.FakeExecResult(0, ""),      # marker
                 )]
        extra += [fake_lxd.FakeExecResult(0, "uv-rc:0\n"),
                  fake_lxd.FakeExecResult(0, "")]
        monkeypatch.setattr(pipeline, "POLL_INTERVAL", 0.0)
        instance.exec_results.extend(extra)
        result = pipeline._poll_upgrade_attempt(
            ctx, instance, deadline=float("inf"), timeout_seconds=3600)
        assert result.outcome == "finished"
        beats = self._heartbeats(store)
        assert beats, "the heartbeat is the floor when logs are absent"
        assert all("still working" in msg for msg in beats)


# ---------------------------------------------------------------------------
# Increment 7: health probe, checks (+ assertions), verdict
# ---------------------------------------------------------------------------

#: A manifest for the checks/verdict phases: one command assertion whose
#: script lets the test pass/fail it on demand.
CHECKS_MANIFEST_YAML = (
    'image: "ubuntu:24.04"\n'
    "upgrade:\n"
    "  kind: lts\n"
    "  upgrader: published\n"
    "timeouts:\n"
    "  probe: 1s\n"
    "assertions:\n"
    "  post_upgrade:\n"
    "    packages_present: [bash]\n"
    "    commands:\n"
    "      - run: \"echo probe-ok\"\n"
    "        expect_rc: 0\n"
)


def checks_env(
    tmp_path: Path,
    manifest_yaml: str = CHECKS_MANIFEST_YAML,
    *,
    instance_kwargs: dict | None = None,
):
    """A context + fake running container for the increment-7 phases.

    The run state is seeded with everything the earlier phases would
    have recorded: phases (all done — both reboots), a passing health
    probe, the flavour seed, the upgrade record and states/pre.json on
    disk. The final attempt's main.log is seeded on the run's logs dir.
    """
    write_manifest(tmp_path, manifest_yaml)
    m = manifest_module.load_manifest(tmp_path).manifest
    client = fake_lxd.FakeClient(project="uv-unit")
    instance = client.add_instance("uv-inc7", status="Running",
                                   **(instance_kwargs or {}))
    store = make_store(tmp_path)
    ctx = make_context(store, client=client, manifest=m)
    ctx.state["instance"] = "uv-inc7"
    ctx.state["base_codename"] = "noble"
    ctx.state["arch"] = "amd64"
    ctx.state["phases"] = [
        {"id": phase_id, "title": phase_id, "status": "done",
         "started_at": None, "finished_at": None, "duration": 1.0,
         "error": None}
        for phase_id in ("provision", "hooks_after_provision",
                         "preconditions", "baseline", "reboot_baseline",
                         "hooks_after_baseline", "snapshot_pre_upgrade",
                         "pre_upgrade_assertions", "upgrade",
                         "snapshot_post_upgrade",
                         "hooks_after_upgrade", "reboot_post_upgrade",
                         "health_probe", "checks", "verdict")
    ]
    ctx.state["health_probe"] = {
        "status": "pass", "system_state": "running", "pid1": "systemd",
        "detail": "container Running; shell reachable; systemd system "
                  "state: running",
    }
    ctx.state["flavor"] = None
    ctx.state["upgrade"] = {"attempts_used": 1, "retried": False,
                            "exit_code": 0}
    compare_module = __import__("upgrade_verify.compare", fromlist=["x"])
    pre = compare_module.parse_collected_output(collector_output())
    store.write_json("states/pre.json", pre)
    main_log = ("2026-12-11 09:00:01,101 INFO release-upgrader version "
                "'1' started\n"
                "2026-12-11 09:00:01,401 DEBUG Upgrading from noble "
                "to resolute\n")
    store.write_log("attempt-1/main.log", main_log)
    return ctx, store, instance, m


class TestHealthProbePhase:
    def _probe_env(self, tmp_path: Path, **instance_kwargs):
        m = load_manifest(tmp_path)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance("uv-hp", status="Running",
                                       **instance_kwargs)
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-hp"
        return ctx, store, instance

    def test_pass_on_first_poll_records_the_result(self, tmp_path: Path):
        ctx, store, instance = self._probe_env(tmp_path, exec_results=[
            fake_lxd.FakeExecResult(0, "systemd\n---\nrunning\n"),
        ])
        pipeline._BEHAVIOURS["health_probe"](ctx)
        probe = ctx.state["health_probe"]
        assert probe["status"] == "pass"
        assert probe["system_state"] == "running"
        assert probe["pid1"] == "systemd"
        assert "shell reachable" in probe["detail"]
        # the health_probe check's input is exactly this record
        assert store.read_state()["health_probe"]["status"] == "pass"

    def test_degraded_is_accepted_after_polling(self, tmp_path: Path):
        # a container still booting reports "starting" first: the probe
        # polls (degraded is acceptable — failed non-essential units are
        # normal in containers and must not over-assert a failure)
        ctx, store, instance = self._probe_env(tmp_path, exec_results=[
            fake_lxd.FakeExecResult(0, "systemd\n---\nstarting\n"),
            fake_lxd.FakeExecResult(1, "systemd\n---\ndegraded\n"),
        ])
        pipeline._BEHAVIOURS["health_probe"](ctx)
        assert ctx.state["health_probe"]["system_state"] == "degraded"

    def test_not_running_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance = self._probe_env(tmp_path)
        instance._status = "Stopped"
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["health_probe"](ctx)
        assert "is not Running after the post-upgrade reboot" \
            in str(excinfo.value)
        assert "health_probe" not in ctx.state

    def test_never_coming_up_fails_within_the_probe_budget(
        self, tmp_path: Path
    ):
        # every poll reports "starting": bounded by timeouts.probe (1s
        # in this manifest), never the executor's safety net
        m = load_manifest(tmp_path, CHECKS_MANIFEST_YAML)
        client = fake_lxd.FakeClient(project="uv-unit")
        instance = client.add_instance(
            "uv-hp2", status="Running",
            stdout="systemd\n---\nstarting\n")
        store = make_store(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.state["instance"] = "uv-hp2"
        started = time.monotonic()
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["health_probe"](ctx)
        assert time.monotonic() - started < 5
        assert "did not come up within 1s" in str(excinfo.value)
        assert "starting" in str(excinfo.value)

    def test_cancelled_probe_returns_without_raising(self, tmp_path: Path):
        ctx, store, instance = self._probe_env(tmp_path)
        ctx.cancel_event.set()
        pipeline._BEHAVIOURS["health_probe"](ctx)
        assert "health_probe" not in ctx.state

    def test_stop_requested_mid_probe_ends_the_phase_cleanly(
        self, tmp_path: Path, monkeypatch
    ):
        """The probe's loop head observes the stop marker (inc.
        "stop"): no further exec, the run ends via RunStop instead of
        a phase failure."""
        monkeypatch.setattr(pipeline, "PROBE_INTERVAL", 0.05)
        ctx, store, instance = self._probe_env(tmp_path)
        from upgrade_verify import lxd

        original = lxd.run_command
        planted = {"done": False}

        def run_command(instance, argv, **kwargs):
            if not planted["done"]:
                planted["done"] = True
                state_module.request_stop(store.run_dir)
            return original(instance, argv, **kwargs)

        monkeypatch.setattr(lxd, "run_command", run_command)

        with pytest.raises(pipeline.RunStop) as excinfo:
            pipeline._BEHAVIOURS["health_probe"](ctx)

        assert excinfo.value.verdict == pipeline.VERDICT_STOPPED
        assert "stop requested" in excinfo.value.reason
        assert "health_probe" not in ctx.state


class TestChecksPhase:
    def test_all_checks_pass_and_are_recorded(self, tmp_path: Path):
        post = collector_output(codename="resolute", release="26.04",
                                package_versions={"bash": "5.4-1"})
        ctx, store, instance, m = checks_env(tmp_path, instance_kwargs={
            "exec_results": [
                fake_lxd.FakeExecResult(0, post),    # post-state collect
                fake_lxd.FakeExecResult(0, ""),      # dpkg --audit
                fake_lxd.FakeExecResult(
                    0, upgradable_output()),   # apt list --upgradable
                fake_lxd.FakeExecResult(0, holds_output()),  # apt-mark
                fake_lxd.FakeExecResult(0, "probe-ok\n"),  # command assert
            ]})
        pipeline._BEHAVIOURS["checks"](ctx)

        checks = {c["id"]: c for c in ctx.state["checks"]}
        assert list(checks) == list(manifest_module.CHECK_IDS)
        assert all(c["status"] == "pass" for c in checks.values())
        # spot-check the details the checks reasoned from
        assert "noble" in checks["release_changed"]["detail"]
        assert "resolute" in checks["release_changed"]["detail"]
        assert "matches the target the upgrader intended" \
            in checks["release_changed"]["detail"]
        assert checks["sources_rewritten"]["status"] == "pass"
        # the pending-upgrade evidence was gathered live as two
        # separate queries (LC_ALL=C pins apt's output format) and
        # reasoned into packages_upgraded
        argv_envs = [(list(argv), env)
                      for argv, env in instance.execute_calls]
        assert (["apt", "list", "--upgradable"], {"LC_ALL": "C"}) \
            in argv_envs
        assert (["apt-mark", "showhold"], {"LC_ALL": "C"}) in argv_envs
        assert "no non-held package is left with a newer available " \
            "version" in checks["packages_upgraded"]["detail"]
        # states/post.json was written; assertions recorded individually
        post_state = json.loads((store.run_dir / "states" / "post.json")
                                .read_text(encoding="utf-8"))
        assert post_state["os_release"]["VERSION_CODENAME"] == "resolute"
        assertion_ids = [a["id"] for a in ctx.state["assertions"]]
        assert assertion_ids == ["post_upgrade.packages_present[0]",
                                 "post_upgrade.essential_preserved",
                                 "post_upgrade.commands[0]"]
        assert all(a["status"] == "pass"
                   for a in ctx.state["assertions"])
        # a passing checks phase is done — the verdict phase decides
        assert ctx.state.get("verdict") is None

    def test_failing_checks_are_recorded_not_raised(self, tmp_path: Path):
        # the stub-equivalent container did NOT change release: the
        # release/sources checks fail, but the phase completes and the
        # failures are recorded for the verdict phase.
        ctx, store, instance, m = checks_env(tmp_path, instance_kwargs={
            "exec_results": [
                fake_lxd.FakeExecResult(0, collector_output()),
                fake_lxd.FakeExecResult(0, "bash with problems!"),  # audit
                # a package the upgrade left behind (the solver3
                # scenario packages_upgraded exists for)
                fake_lxd.FakeExecResult(
                    0, upgradable_output(upgradable=("bash",))),
                fake_lxd.FakeExecResult(0, holds_output()),
                fake_lxd.FakeExecResult(0, "probe-ok\n"),
            ]})
        pipeline._BEHAVIOURS["checks"](ctx)
        checks = {c["id"]: c for c in ctx.state["checks"]}
        assert checks["release_changed"]["status"] == "fail"
        assert "did not change" in checks["release_changed"]["detail"]
        assert checks["sources_rewritten"]["status"] == "fail"
        assert checks["packages_clean"]["status"] == "fail"
        assert "dpkg --audit reported" in checks["packages_clean"]["detail"]
        assert checks["packages_upgraded"]["status"] == "fail"
        assert "1 installed package(s) still have a newer available " \
            "version" in checks["packages_upgraded"]["detail"]
        assert "(bash)" in checks["packages_upgraded"]["detail"]
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any(m.startswith("checks completed — failing")
                   for m in messages)

    def test_missing_pre_state_fails_the_phase(self, tmp_path: Path):
        ctx, store, instance, m = checks_env(tmp_path, instance_kwargs={
            "exec_results": [
                fake_lxd.FakeExecResult(0, collector_output()),
            ]})
        (store.run_dir / "states" / "pre.json").unlink()
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["checks"](ctx)
        assert "cannot evaluate the checks" in str(excinfo.value)

    def test_post_state_collection_failure_fails_the_phase(
        self, tmp_path: Path
    ):
        ctx, store, instance, m = checks_env(tmp_path, instance_kwargs={
            "exec_results": [fake_lxd.FakeExecResult(1, "", "boom")],
        })
        with pytest.raises(pipeline.PhaseError) as excinfo:
            pipeline._BEHAVIOURS["checks"](ctx)
        assert "collecting the container state failed" in str(excinfo.value)

    def test_missing_final_main_log_fails_the_log_check(
        self, tmp_path: Path
    ):
        ctx, store, instance, m = checks_env(tmp_path, instance_kwargs={
            "exec_results": [
                fake_lxd.FakeExecResult(0, collector_output(
                    codename="resolute", release="26.04")),
                fake_lxd.FakeExecResult(0, ""),
                fake_lxd.FakeExecResult(0, upgradable_output()),
                fake_lxd.FakeExecResult(0, holds_output()),
                fake_lxd.FakeExecResult(0, "probe-ok\n"),
            ]})
        (store.logs_path / "attempt-1" / "main.log").unlink()
        pipeline._BEHAVIOURS["checks"](ctx)
        checks = {c["id"]: c for c in ctx.state["checks"]}
        assert checks["upgrade_log_clean"]["status"] == "fail"
        assert "no main.log was archived" in checks["upgrade_log_clean"]["detail"]

    def test_disabled_checks_are_recorded_as_skipped(self, tmp_path: Path):
        manifest_yaml = CHECKS_MANIFEST_YAML + (
            "checks:\n  enabled: [release_changed, assertions_pass]\n"
        )
        ctx, store, instance, m = checks_env(
            tmp_path, manifest_yaml, instance_kwargs={
                "exec_results": [
                    fake_lxd.FakeExecResult(0, collector_output(
                        codename="resolute", release="26.04")),
                    fake_lxd.FakeExecResult(0, ""),
                    fake_lxd.FakeExecResult(0, upgradable_output()),
                    fake_lxd.FakeExecResult(0, holds_output()),
                    fake_lxd.FakeExecResult(0, "probe-ok\n"),
                ]})
        pipeline._BEHAVIOURS["checks"](ctx)
        checks = {c["id"]: c for c in ctx.state["checks"]}
        assert checks["release_changed"]["status"] == "pass"
        assert checks["assertions_pass"]["status"] == "pass"
        for disabled in ("sources_rewritten", "packages_clean",
                         "packages_upgraded", "reboots_ok",
                         "health_probe", "upgrade_log_clean",
                         "flavor_seed_preserved"):
            assert checks[disabled]["status"] == "skipped"


class TestVerdictPhase:
    def test_all_passing_yields_pass(self, tmp_path: Path):
        ctx, store, instance, m = checks_env(tmp_path)
        ctx.state["checks"] = [
            {"id": cid, "status": "pass", "detail": "ok"}
            for cid in manifest_module.CHECK_IDS
        ]
        ctx.state["assertions"] = [
            {"id": "essential_preserved", "status": "pass", "detail": "ok"}
        ]
        pipeline._BEHAVIOURS["verdict"](ctx)
        assert ctx.state["verdict"] == "pass"
        assert store.read_state()["verdict"] == "pass"

    def test_one_failing_check_yields_fail(self, tmp_path: Path):
        ctx, store, instance, m = checks_env(tmp_path)
        ctx.state["checks"] = [
            {"id": "release_changed", "status": "pass", "detail": "ok"},
            {"id": "sources_rewritten", "status": "fail", "detail": "stale"},
        ]
        ctx.state["assertions"] = []
        pipeline._BEHAVIOURS["verdict"](ctx)
        assert ctx.state["verdict"] == "fail"

    def test_warn_and_skipped_do_not_fail_the_verdict(self, tmp_path: Path):
        ctx, store, instance, m = checks_env(tmp_path)
        ctx.state["checks"] = [
            {"id": "release_changed", "status": "warn", "detail": "mismatch"},
            {"id": "sources_rewritten", "status": "pass", "detail": "ok"},
            {"id": "packages_clean", "status": "skipped", "detail": "off"},
        ]
        ctx.state["assertions"] = [
            {"id": "essential_preserved", "status": "skipped",
             "detail": "disabled"},
        ]
        pipeline._BEHAVIOURS["verdict"](ctx)
        assert ctx.state["verdict"] == "pass"

    def test_failing_assertion_yields_fail(self, tmp_path: Path):
        ctx, store, instance, m = checks_env(tmp_path)
        ctx.state["checks"] = []
        ctx.state["assertions"] = [
            {"id": "commands[0]", "status": "fail", "detail": "rc 1"},
        ]
        pipeline._BEHAVIOURS["verdict"](ctx)
        assert ctx.state["verdict"] == "fail"

    def test_the_executor_honours_the_verdict_phase_decision(
        self, tmp_path: Path
    ):
        """A full pass through Pipeline.execute(): the verdict phase's
        recorded verdict wins over the default all-phases-done 'pass'
        (the executor's documented increment-7 contract)."""
        ctx, store, instance, m = checks_env(tmp_path)
        ctx.state["checks"] = [
            {"id": "release_changed", "status": "fail", "detail": "stale"},
        ]
        ctx.state["assertions"] = []
        specs = [pipeline.PhaseSpec(
            id="verdict", title="verdict", timeout=None,
            run=pipeline._BEHAVIOURS["verdict"])]
        assert pipeline.Pipeline(ctx, specs).execute() == \
            pipeline.VERDICT_FAIL
