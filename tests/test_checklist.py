"""Unit tests for checklist rendering (:mod:`upgrade_verify.checklist`)."""

from __future__ import annotations

import datetime

import pytest

from upgrade_verify import checklist, pipeline
from upgrade_verify.state import utc_now


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------


class TestFmtSeconds:
    @pytest.mark.parametrize(
        "value, expected",
        [
            (0, "0.0s"),
            (9.87, "9.9s"),
            (59.4, "59.4s"),
            (63, "1m03s"),
            (3600, "1h00m00s"),
            (7500.0, "2h05m00s"),
            (None, "—"),
            (-5, "0.0s"),
        ],
    )
    def test_cases(self, value, expected):
        assert checklist.fmt_seconds(value) == expected


# ---------------------------------------------------------------------------
# Full render (status / status --watch)
# ---------------------------------------------------------------------------


def phase(status, **extra):
    entry = {
        "id": extra.pop("id", "provision"),
        "title": extra.pop("title", "provision container (image: ubuntu:24.04)"),
        "status": status,
        "started_at": None,
        "finished_at": None,
        "duration": None,
        "error": None,
    }
    entry.update(extra)
    return entry


FINISHED_STATE = {
    "run_id": "noble-lts-2026-12-11T09-45-12",
    "image": "ubuntu:24.04",
    "project": "uv-tests",
    "pool": "workshop",
    "instance": "uv-abc123",
    "started_at": "2026-12-11T09:45:13+00:00",
    "finished_at": "2026-12-11T09:45:29+00:00",
    "manifest": {"path": "/tmp/upgrade-test.yaml", "sha256": "deadbeef"},
    "phases": [
        phase("done", duration=9.8),
        phase("failed", id="hooks_after_provision",
              title="after_provision hooks (1 command)", duration=0.1,
              error="phase not implemented yet — arrives with a later increment"),
        phase("skipped", id="preconditions",
              title="preconditions (flavour seed, sources, packages)"),
        phase("pending", id="baseline",
              title="baseline (apt update && apt full-upgrade)"),
    ],
    "verdict": "aborted",
}


class TestRender:
    def test_header_covers_the_run_identity(self):
        text = checklist.render(FINISHED_STATE)
        assert "== upgrade-verify run noble-lts-2026-12-11T09-45-12 ==" in text
        assert "image: ubuntu:24.04" in text
        assert "project: uv-tests" in text
        assert "pool: workshop" in text
        assert "instance: uv-abc123" in text
        assert "manifest: /tmp/upgrade-test.yaml (sha256:deadbeef)" in text
        assert "finished: 2026-12-11T09:45:29+00:00" in text

    def test_every_phase_status_is_rendered_with_marks_and_timings(self):
        text = checklist.render(FINISHED_STATE)
        assert "[✓]  1/4  provision container (image: ubuntu:24.04)" in text
        assert "done 9.8s" in text
        assert "[✗]  2/4  after_provision hooks (1 command)" in text
        assert "failed 0.1s" in text
        assert "[·]  3/4  preconditions (flavour seed, sources, packages)" in text
        assert "skipped" in text
        assert "[ ]  4/4  baseline (apt update && apt full-upgrade)" in text
        assert "verdict: aborted" in text

    def test_error_is_indented_under_its_phase(self):
        text = checklist.render(FINISHED_STATE)
        lines = text.splitlines()
        failed_index = next(
            i for i, line in enumerate(lines) if "✗" in line
        )
        assert lines[failed_index + 1].startswith("      └")
        assert "not implemented yet" in lines[failed_index + 1]

    def test_running_phase_shows_elapsed_time(self):
        now = utc_now()
        state = {
            "run_id": "r",
            "started_at": "2026-12-11T09:45:13+00:00",
            "phases": [
                phase("running", started_at=(now
                                             - datetime.timedelta(seconds=30)
                                             ).isoformat()),
            ],
            "verdict": None,
        }
        text = checklist.render(state, now=now)
        assert "▶" in text
        assert "running 30.0s" in text
        assert "verdict: — (run in progress)" in text

    def test_substep_events_render_under_their_phase(self):
        events = [
            {"type": "substep", "phase": "upgrade", "status": "done",
             "msg": "analyzing system"},
            {"type": "substep", "phase": "upgrade", "status": "running",
             "msg": "fetching packages"},
            {"type": "substep", "phase": "verdict", "status": "done",
             "msg": "unrelated"},
        ]
        state = {
            "run_id": "r",
            "phases": [
                phase("running", id="upgrade", title="upgrade (attempts: 1)"),
            ],
            "verdict": None,
        }
        text = checklist.render(state, events)
        assert "- analyzing system — done" in text
        assert "- fetching packages — running" in text
        assert "unrelated" not in text  # only under the matching phase

    def test_unknown_status_does_not_crash(self):
        state = {"run_id": "r", "phases": [phase("weird")]}
        text = checklist.render(state)
        # unknown statuses degrade to the pending mark, still rendering
        assert "provision container (image: ubuntu:24.04)" in text
        assert "[ ]  1/1" in text

    def test_verdict_reason_renders_as_a_reason_line(self):
        """A run stopped out of band (the marker / Ctrl-C) shows WHY it
        stopped — one indented ``reason:`` line under the verdict."""
        reason = ("stop requested — the run ends before phase "
                  "'hooks_after_provision'")
        state = dict(FINISHED_STATE, verdict="stopped",
                     verdict_reason=reason)
        text = checklist.render(state)
        lines = text.splitlines()
        assert lines[lines.index("verdict: stopped") + 1] == \
            f"  reason: {reason}"
        # it is the LAST content line — nothing renders after it
        assert text.rstrip("\n").endswith(f"  reason: {reason}")

    def test_no_reason_line_without_a_verdict_reason(self):
        text = checklist.render(FINISHED_STATE)
        assert "verdict: aborted" in text
        assert "reason:" not in text
        # a falsy reason is equally silent
        text = checklist.render(dict(FINISHED_STATE, verdict_reason=None))
        assert "reason:" not in text


# ---------------------------------------------------------------------------
# Live printer (run streaming)
# ---------------------------------------------------------------------------


class TestLiveChecklist:
    def specs(self):
        return [
            pipeline.PhaseSpec("provision", "provision container", 60,
                               run=lambda ctx: None),
            pipeline.PhaseSpec("hooks_after_provision", "after_provision hooks",
                               60),
        ]

    def test_transitions_stream_in_order(self, capsys):
        live = checklist.LiveChecklist(self.specs())
        live({"type": "phase", "phase": "provision", "status": "running"})
        live({"type": "phase", "phase": "provision", "status": "done",
              "duration": 9.8})
        live({"type": "phase", "phase": "hooks_after_provision",
              "status": "failed", "error": "not implemented yet"})
        live({"type": "phase", "phase": "unknown-phase", "status": "done"})
        out = capsys.readouterr().out
        lines = out.splitlines()
        assert "[▶]  1/2  provision container" in lines[0]
        assert "[✓]  1/2  provision container" in lines[1]
        assert "done 9.8s" in lines[1]
        assert "[✗]  2/2  after_provision hooks" in lines[2]
        assert lines[3].startswith("      └")
        assert "not implemented yet" in lines[3]
        assert len(lines) == 4  # unknown phase ids are ignored

    def test_log_events_stream_as_bullet_lines(self, capsys):
        live = checklist.LiveChecklist(self.specs())
        live({"type": "log", "msg": "container 'uv-x' created"})
        assert capsys.readouterr().out == \
            "  · container 'uv-x' created\n"

    def test_run_events_are_left_to_the_summary(self, capsys):
        live = checklist.LiveChecklist(self.specs())
        live({"type": "run", "status": "finished", "verdict": "aborted"})
        assert capsys.readouterr().out == ""
