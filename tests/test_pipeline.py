"""Unit tests for the pipeline executor (:mod:`upgrade_verify.pipeline`).

Hermetic: phases run against trivial callables and the provision phase
runs against the fake pylxd client — no LXD, no sockets.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from upgrade_verify import manifest as manifest_module
from upgrade_verify import pipeline, state as state_module
from tests import fake_lxd
from tests.conftest import VALID_MANIFEST_YAML, write_manifest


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
            "provision", "hooks_after_provision", "preconditions",
            "baseline", "reboot_baseline", "hooks_after_baseline",
            "snapshot_pre_upgrade", "upgrade", "snapshot_post_upgrade",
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
        assert by_id["upgrade"].timeout == m.timeouts.upgrade
        assert by_id["hooks_after_provision"].timeout == m.timeouts.hook
        assert by_id["hooks_after_baseline"].timeout == m.timeouts.hook
        assert by_id["health_probe"].timeout == m.timeouts.probe
        # phases without a manifest timeout get sensible defaults
        assert by_id["provision"].timeout >= 10 * 60
        assert by_id["verdict"].timeout == 60

    def test_only_provision_has_behaviour_so_far(self, tmp_path: Path):
        m = load_manifest(tmp_path)
        specs = pipeline.phase_specs(m)
        assert specs[0].run is not None  # provision (increment 4)
        assert all(s.run is None for s in specs[1:])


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
            project="uv-unit", create_instance_kwargs={"stdout": "noble\n"}
        )
        store = make_store(tmp_path)
        m = load_manifest(tmp_path)
        ctx = make_context(store, client=client, manifest=m)
        ctx.image = manifest_module.parse_image_ref(m.image)
        pipeline._BEHAVIOURS["provision"](ctx)

        # instance created from the image ref's simplestreams source
        body, wait = client.instances.create_calls[0]
        assert wait is True
        assert body["name"].startswith("uv-")
        assert body["source"] == {
            "type": "image",
            "protocol": "simplestreams",
            "server": "https://cloud-images.ubuntu.com/releases/",
            "alias": "24.04",
        }
        # ... started, and asked for its base codename
        instance = client.instances.created[0]
        assert ("start", 30, True, True) in instance.calls
        argv = instance.execute_calls[0][0]
        assert "os-release" in " ".join(argv)
        # unique name recorded in state before anything else
        assert ctx.state["instance"] == body["name"]
        # base codename read from /etc/os-release
        assert ctx.state["base_codename"] == "noble"
        # progress lines were journalled
        messages = [e["msg"] for e in store.read_events()
                    if e["type"] == "log"]
        assert any("creating container" in msg for msg in messages)
        assert "base codename: noble" in messages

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
