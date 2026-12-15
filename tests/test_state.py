"""Unit tests for run-state persistence (:mod:`upgrade_verify.state`).

Hermetic: plain filesystem against tmp_path — no LXD, no pipeline.
"""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from upgrade_verify import state


class TestNewRunDir:
    def test_name_layout_and_logs_dir(self, tmp_path: Path):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        run_id, run_dir = state.new_run_dir(
            tmp_path, "noble", "lts", now_fn=lambda: moment
        )
        assert run_id == "noble-lts-2026-12-11T09-45-12"
        assert run_dir == tmp_path / "runs" / run_id
        assert run_dir.is_dir()
        assert (run_dir / "logs").is_dir()

    def test_flavor_sits_between_kind_and_stamp(self, tmp_path: Path):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        run_id, run_dir = state.new_run_dir(
            tmp_path, "noble", "lts", flavor="ubuntu-server",
            now_fn=lambda: moment,
        )
        assert run_id == "noble-lts-ubuntu-server-2026-12-11T09-45-12"
        assert run_dir == tmp_path / "runs" / run_id
        assert (run_dir / "logs").is_dir()

    def test_local_kind_with_flavor_keeps_the_segment_order(
        self, tmp_path: Path
    ):
        # upgrader: local — the kind segment falls back to the upgrader
        # name, and the flavor still precedes the stamp
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        run_id, _ = state.new_run_dir(
            tmp_path, "noble", "local", flavor="ubuntu-server",
            now_fn=lambda: moment,
        )
        assert run_id == "noble-local-ubuntu-server-2026-12-11T09-45-12"

    def test_explicit_none_flavor_keeps_the_three_part_shape(
        self, tmp_path: Path
    ):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        run_id, _ = state.new_run_dir(
            tmp_path, "noble", "lts", flavor=None, now_fn=lambda: moment,
        )
        assert run_id == "noble-lts-2026-12-11T09-45-12"

    def test_creates_the_runs_directory(self, tmp_path: Path):
        assert not (tmp_path / "runs").exists()
        _, run_dir = state.new_run_dir(tmp_path, "a", "b")
        assert run_dir.is_dir()

    def test_same_second_collision_retries_with_new_stamp(self, tmp_path: Path):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        (tmp_path / "runs" / "noble-lts-2026-12-11T09-45-12").mkdir(
            parents=True
        )
        moments = iter([moment, moment.replace(second=13)])
        run_id, _ = state.new_run_dir(
            tmp_path, "noble", "lts", now_fn=lambda: next(moments),
            sleep_fn=lambda _s: None,
        )
        assert run_id == "noble-lts-2026-12-11T09-45-13"

    def test_same_second_collision_with_flavor_retries(self, tmp_path: Path):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        # the colliding directory is a flavored one — same second, and
        # the retry keeps the flavor and moves the stamp on
        (tmp_path / "runs" /
         "noble-lts-ubuntu-server-2026-12-11T09-45-12").mkdir(parents=True)
        moments = iter([moment, moment.replace(second=13)])
        run_id, _ = state.new_run_dir(
            tmp_path, "noble", "lts", flavor="ubuntu-server",
            now_fn=lambda: next(moments), sleep_fn=lambda _s: None,
        )
        assert run_id == "noble-lts-ubuntu-server-2026-12-11T09-45-13"

    def test_persistent_collision_is_a_clear_error(self, tmp_path: Path):
        moment = datetime.datetime(2026, 12, 11, 9, 45, 12)
        (tmp_path / "runs" / "noble-lts-2026-12-11T09-45-12").mkdir(
            parents=True
        )
        with pytest.raises(state.StateError) as excinfo:
            state.new_run_dir(
                tmp_path, "noble", "lts", now_fn=lambda: moment,
                sleep_fn=lambda _s: None,
            )
        assert "cannot create a unique run directory" in str(excinfo.value)

    def test_unwritable_location_is_a_clear_error(self, tmp_path: Path):
        blocker = tmp_path / "runs"
        blocker.write_text("not a directory", encoding="utf-8")
        with pytest.raises(state.StateError):
            state.new_run_dir(tmp_path, "noble", "lts")


class TestStateJson:
    def _run_dir(self, tmp_path: Path) -> Path:
        _, run_dir = state.new_run_dir(tmp_path, "noble", "lts")
        return run_dir

    def test_write_and_read_roundtrip(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        payload = {"run_id": "r", "verdict": None, "phases": [{"id": "p"}]}
        state.write_state(run_dir, payload)
        assert state.read_state(run_dir) == payload

    def test_write_is_atomic_no_tmp_left_behind(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        state.write_state(run_dir, {"a": 1})
        state.write_state(run_dir, {"a": 2})
        assert state.read_state(run_dir) == {"a": 2}
        assert not (run_dir / "state.json.tmp").exists()
        # one atomic replacement per write, not an append
        assert (run_dir / "state.json").read_text().count('"a"') == 1

    def test_read_missing_state_is_a_clear_error(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        with pytest.raises(state.StateError) as excinfo:
            state.read_state(run_dir)
        assert "run state not found" in str(excinfo.value)

    def test_read_malformed_state_is_a_clear_error(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        (run_dir / "state.json").write_text("{oops", encoding="utf-8")
        with pytest.raises(state.StateError) as excinfo:
            state.read_state(run_dir)
        assert "not valid JSON" in str(excinfo.value)

    def test_read_non_object_state_is_a_clear_error(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        (run_dir / "state.json").write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(state.StateError) as excinfo:
            state.read_state(run_dir)
        assert "JSON object" in str(excinfo.value)

    def test_write_unencodable_state_is_a_clear_error(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        with pytest.raises(state.StateError) as excinfo:
            state.write_state(run_dir, {"a": {"set"}})
        assert "cannot encode" in str(excinfo.value)


class TestEventsJsonl:
    def _run_dir(self, tmp_path: Path) -> Path:
        _, run_dir = state.new_run_dir(tmp_path, "noble", "lts")
        return run_dir

    def test_append_and_read_preserve_order(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        first = {"ts": "t1", "type": "phase", "phase": "provision",
                 "status": "running"}
        second = {"ts": "t2", "type": "phase", "phase": "provision",
                  "status": "done", "duration": 1.5}
        state.append_event(run_dir, first)
        state.append_event(run_dir, second)
        assert state.read_events(run_dir) == [first, second]

    def test_events_file_is_one_json_object_per_line(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        state.append_event(run_dir, {"type": "log", "msg": "hello"})
        text = (run_dir / "events.jsonl").read_text(encoding="utf-8")
        assert text.endswith("\n")
        assert len(text.strip().splitlines()) == 1
        assert json.loads(text) == {"type": "log", "msg": "hello"}

    def test_read_events_on_missing_file_is_empty(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        assert state.read_events(run_dir) == []

    def test_read_events_tolerates_partial_trailing_line(self, tmp_path: Path):
        # A concurrent watcher can catch an append mid-write; the torn
        # trailing fragment must be ignored, earlier lines kept.
        run_dir = self._run_dir(tmp_path)
        events_path = run_dir / "events.jsonl"
        events_path.write_text(
            '{"type": "log", "msg": "one"}\n{"type": "log", "ms',
            encoding="utf-8",
        )
        assert state.read_events(run_dir) == [{"type": "log", "msg": "one"}]

    def test_append_failure_is_a_clear_error(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        (run_dir / "events.jsonl").mkdir()  # a directory, not a file
        with pytest.raises(state.StateError) as excinfo:
            state.append_event(run_dir, {"type": "log"})
        assert "cannot append" in str(excinfo.value)


class TestRunSelection:
    @staticmethod
    def _make_run(testing_dir: Path, name: str) -> Path:
        run_dir = testing_dir / "runs" / name
        run_dir.mkdir(parents=True)
        (run_dir / "state.json").write_text("{}", encoding="utf-8")
        return run_dir

    def test_resolve_run_defaults_to_the_newest(self, tmp_path: Path):
        self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        newest = self._make_run(tmp_path, "noble-lts-2026-12-11T10-30-00")
        assert state.resolve_run(tmp_path) == newest

    def test_newest_ignores_the_base_in_the_name(self, tmp_path: Path):
        # Sorting must use the timestamp, not the whole name.
        self._make_run(tmp_path, "resolute-lts-2026-12-11T09-45-00")
        newest = self._make_run(tmp_path, "devel-devel-2026-12-12T08-00-00")
        assert state.resolve_run(tmp_path) == newest

    def test_mixed_flavored_and_unflavored_runs_sort_by_timestamp(
        self, tmp_path: Path
    ):
        # Feature B: the stamp stays the trailing segment for both
        # shapes, so ordering interleaves them chronologically.
        unflavored_old = self._make_run(
            tmp_path, "noble-lts-2026-12-11T09-42-00")
        flavored = self._make_run(
            tmp_path, "noble-lts-ubuntu-server-2026-12-11T10-05-00")
        unflavored_new = self._make_run(
            tmp_path, "noble-lts-2026-12-11T11-00-00")
        flavored_newest = self._make_run(
            tmp_path, "noble-lts-ubuntu-desktop-2026-12-11T12-00-00")
        assert state.list_runs(tmp_path) == [
            unflavored_old, flavored, unflavored_new, flavored_newest,
        ]
        assert state.resolve_run(tmp_path) == flavored_newest

    def test_old_shape_names_resolve_among_flavored_ones(
        self, tmp_path: Path
    ):
        # Pre-flavor runs keep working: exact name and unambiguous
        # prefix resolution are unchanged.
        old = self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        self._make_run(
            tmp_path, "noble-lts-ubuntu-server-2026-12-11T10-30-00")
        assert state.resolve_run(tmp_path, old.name) == old
        assert state.resolve_run(tmp_path, "noble-lts-2") == old

    def test_resolve_run_by_exact_name(self, tmp_path: Path):
        older = self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        self._make_run(tmp_path, "noble-lts-2026-12-11T10-30-00")
        assert state.resolve_run(tmp_path, older.name) == older

    def test_resolve_run_by_unique_prefix(self, tmp_path: Path):
        target = self._make_run(tmp_path, "noble-devel-2026-12-11T09-45-00")
        self._make_run(tmp_path, "noble-lts-2026-12-11T10-30-00")
        assert state.resolve_run(tmp_path, "noble-devel") == target

    def test_ambiguous_prefix_is_a_clear_error(self, tmp_path: Path):
        self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        self._make_run(tmp_path, "noble-lts-2026-12-11T10-30-00")
        with pytest.raises(state.StateError) as excinfo:
            state.resolve_run(tmp_path, "noble-lts")
        assert "ambiguous" in str(excinfo.value)

    def test_unknown_reference_is_a_clear_error(self, tmp_path: Path):
        self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        with pytest.raises(state.StateError) as excinfo:
            state.resolve_run(tmp_path, "nope")
        assert "no run matching 'nope'" in str(excinfo.value)

    def test_no_runs_at_all_is_a_clear_error(self, tmp_path: Path):
        with pytest.raises(state.StateError) as excinfo:
            state.resolve_run(tmp_path)
        assert "no runs found" in str(excinfo.value)
        assert "upgrade-verify run" in str(excinfo.value)

    def test_list_runs_skips_stray_files(self, tmp_path: Path):
        self._make_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        (tmp_path / "runs" / "stray.txt").write_text("x", encoding="utf-8")
        runs = state.list_runs(tmp_path)
        assert len(runs) == 1
        assert runs[0].name == "noble-lts-2026-12-11T09-45-00"


class TestRunStore:
    def test_store_wraps_the_module_functions(self, tmp_path: Path):
        _, run_dir = state.new_run_dir(tmp_path, "noble", "lts")
        store = state.RunStore(run_dir)
        assert store.state_path == run_dir / "state.json"
        assert store.events_path == run_dir / "events.jsonl"
        assert store.logs_path == run_dir / "logs"
        assert store.states_path == run_dir / "states"
        assert store.subject_path == run_dir / "subject"
        assert store.result_path == run_dir / "result.json"
        assert store.manifest_archive_path == run_dir / "manifest.yaml"
        store.write_state({"run_id": "x"})
        assert store.read_state() == {"run_id": "x"}
        store.append_event({"type": "log", "msg": "m"})
        assert store.read_events() == [{"type": "log", "msg": "m"}]

    def test_write_json_creates_parents_and_writes_pretty_json(
        self, tmp_path: Path
    ):
        _, run_dir = state.new_run_dir(tmp_path, "noble", "lts")
        store = state.RunStore(run_dir)
        path = store.write_json("states/pre.json", {"b": 1, "a": [2]})
        assert path == run_dir / "states" / "pre.json"
        text = path.read_text(encoding="utf-8")
        assert json.loads(text) == {"a": [2], "b": 1}  # sorted keys
        assert text.endswith("\n")
        # writing again replaces atomically (no leftover tmp file)
        store.write_json("states/pre.json", {"a": 3})
        assert json.loads(path.read_text(encoding="utf-8")) == {"a": 3}
        assert not list(run_dir.glob("*.tmp"))

    def test_write_file_writes_raw_text_outside_logs(self, tmp_path: Path):
        """The stored local diff lands at ``subject/local.diff`` — raw
        text, no JSON encoding, parents created (spec C, B1)."""
        _, run_dir = state.new_run_dir(tmp_path, "noble", "local")
        store = state.RunStore(run_dir)
        path = store.write_file(state.SUBJECT_DIFF_RELATIVE,
                                "--- a\n+++ b\n@@\n-x\n+y\n")
        assert path == run_dir / "subject" / "local.diff"
        assert path.parent == state.subject_dir(run_dir)
        assert path.read_text(encoding="utf-8") == \
            "--- a\n+++ b\n@@\n-x\n+y\n"
        # writing again replaces the earlier capture
        store.write_file(state.SUBJECT_DIFF_RELATIVE, "second\n")
        assert path.read_text(encoding="utf-8") == "second\n"


class TestStopMarker:
    """The out-of-band stop-request marker (verb `stop`, inc. "stop"):
    created once, observed by existence only."""

    def _run_dir(self, tmp_path: Path) -> Path:
        _, run_dir = state.new_run_dir(tmp_path, "noble", "lts")
        return run_dir

    def test_request_stop_creates_the_marker_once(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        path = state.request_stop(run_dir)
        assert path == run_dir / state.STOP_MARKER_NAME
        assert state.stop_requested(run_dir) is True
        original = path.read_text(encoding="utf-8")
        # the marker records a real timestamp of the FIRST request …
        state.parse_ts(original.strip())
        # … and a second request leaves that timestamp in place
        state.request_stop(run_dir)
        assert path.read_text(encoding="utf-8") == original

    def test_stop_requested_is_false_without_a_marker(self, tmp_path: Path):
        run_dir = self._run_dir(tmp_path)
        assert state.stop_requested(run_dir) is False
        state.request_stop(run_dir)
        assert state.stop_requested(run_dir) is True


class TestTimestamps:
    def test_now_iso_is_parseable_and_utc(self):
        parsed = state.parse_ts(state.now_iso())
        assert parsed.tzinfo is not None

    def test_parse_ts_treats_naive_as_utc(self):
        parsed = state.parse_ts("2026-12-11T09:45:12")
        assert parsed.utcoffset() == datetime.timedelta(0)
