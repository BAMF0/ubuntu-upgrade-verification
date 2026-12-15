"""Unit tests for checklist rendering (:mod:`upgrade_verify.checklist`)."""

from __future__ import annotations

import datetime
import io
import os
import re
import sys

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
        phase("skipped", id="flavour", title="flavour seed (none)"),
        phase("skipped", id="preconditions",
              title="preconditions (sources, packages)"),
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
        assert "[✓]  1/5  provision container (image: ubuntu:24.04)" in text
        assert "done 9.8s" in text
        assert "[✗]  2/5  after_provision hooks (1 command)" in text
        assert "failed 0.1s" in text
        assert "[·]  3/5  flavour seed (none)" in text
        assert "[·]  4/5  preconditions (sources, packages)" in text
        assert "skipped" in text
        assert "[ ]  5/5  baseline (apt update && apt full-upgrade)" in text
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

    def test_running_phase_shows_elapsed_over_budget(self):
        """Spec G: the running phase's line renders ``elapsed / budget``
        — e.g. ``running 3m12s / 4h`` — from the budget the run
        recorded in its state."""
        now = utc_now()
        state = {
            "run_id": "r",
            "phases": [
                phase("running", id="upgrade",
                      title="upgrade (attempts: 1)",
                      started_at=(now
                                  - datetime.timedelta(seconds=192)
                                  ).isoformat(),
                      budget=4 * 60 * 60),
            ],
            "verdict": None,
        }
        text = checklist.render(state, now=now)
        assert "running 3m12s / 4h" in text

    @pytest.mark.parametrize(
        "budget, expected",
        [
            (60, "1m"),
            (300, "5m"),
            (600, "10m"),
            (1800, "30m"),
            (14400, "4h"),
        ],
    )
    def test_budget_renders_compact(self, budget, expected):
        """The budget half of the figure is the compact duration string
        (``4h``, ``30m`` — :func:`upgrade_verify.manifest.format_duration`),
        not the zero-padded elapsed format."""
        now = utc_now()
        line = checklist.phase_line(
            1, 1, phase("running", started_at=now.isoformat(),
                        budget=budget),
            now=now,
        )
        assert line.endswith(f"/ {expected}")

    def test_running_phase_without_a_budget_shows_elapsed_only(self):
        """A phase with no budget (the flavour phase) keeps the plain
        elapsed figure — no ``/ budget`` tail."""
        now = utc_now()
        state = {
            "run_id": "r",
            "phases": [
                phase("running", id="flavour",
                      title="flavour seed (ubuntu-desktop)",
                      started_at=(now
                                  - datetime.timedelta(seconds=45)
                                  ).isoformat(),
                      budget=None),
            ],
            "verdict": None,
        }
        text = checklist.render(state, now=now)
        assert "running 45.0s" in text
        assert " / " not in text

    def test_finished_phases_never_show_the_budget(self):
        """state.json records a budget for every phase, but only the
        running line renders it — finished and skipped phases render
        exactly as before."""
        state = {
            "run_id": "r",
            "started_at": "2026-12-11T09:45:13+00:00",
            "phases": [
                phase("done", duration=9.8, budget=30 * 60),
                phase("failed", id="baseline",
                      title="baseline (apt update && apt full-upgrade)",
                      duration=0.1, budget=30 * 60),
                phase("skipped", id="preconditions",
                      title="preconditions (sources, packages)",
                      budget=10 * 60),
            ],
            "verdict": "fail",
        }
        text = checklist.render(state)
        assert "done 9.8s" in text
        assert "failed 0.1s" in text
        assert "skipped" in text
        assert " / " not in text

    def test_pre_change_state_without_budgets_renders_unchanged(self):
        """A run recorded before spec G (phases without a ``budget``
        key) renders gracefully — no budget, no crash."""
        now = utc_now()
        state = {
            "run_id": "r",
            "phases": [
                phase("running", started_at=(now
                                              - datetime.timedelta(seconds=30)
                                              ).isoformat()),
            ],
            "verdict": None,
        }
        assert "budget" not in state["phases"][0]
        text = checklist.render(state, now=now)
        assert "running 30.0s" in text
        assert " / " not in text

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

    def test_progress_substeps_collapse_to_the_last_one(self):
        """A phase's progress sub-steps supersede each other — the
        bounded render keeps exactly the last one."""
        events = [
            {"type": "substep", "phase": "baseline", "progress": True,
             "msg": "Need to get 45.7 MB of archives."},
            {"type": "substep", "phase": "baseline", "progress": True,
             "msg": "Get:1 http://… InRelease [256 kB]"},
            {"type": "substep", "phase": "baseline", "progress": True,
             "msg": "Unpacking libc6 (2.39-0ubuntu8) ..."},
        ]
        state = {
            "run_id": "r",
            "phases": [
                phase("done", id="baseline",
                      title="baseline (apt update && apt full-upgrade)"),
            ],
            "verdict": "pass",
        }
        text = checklist.render(state, events)
        assert "- Unpacking libc6 (2.39-0ubuntu8) ..." in text
        assert "Need to get" not in text
        assert "InRelease" not in text

    def test_milestones_survive_around_the_collapsed_progress_line(self):
        """Milestone sub-steps all render, in order; a progress
        sub-step collapses to its last occurrence while keeping its
        position between the milestones."""
        events = [
            {"type": "substep", "phase": "upgrade", "msg": "started",
             "status": "done"},
            {"type": "substep", "phase": "upgrade", "progress": True,
             "msg": "Get:1 libc6"},
            {"type": "substep", "phase": "upgrade", "progress": True,
             "msg": "Get:42 linux-image"},
            {"type": "substep", "phase": "upgrade", "msg": "frontend",
             "status": "done"},
            {"type": "substep", "phase": "upgrade", "msg": "commit",
             "status": "done"},
        ]
        state = {
            "run_id": "r",
            "phases": [
                phase("running", id="upgrade", title="upgrade (attempts: 1)"),
            ],
            "verdict": None,
        }
        text = checklist.render(state, events)
        lines = [ln for ln in text.splitlines()
                 if ln.startswith("        - ")]
        assert lines == [
            "        - started — done",
            "        - Get:42 linux-image",
            "        - frontend — done",
            "        - commit — done",
        ]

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

    def test_running_lines_carry_the_phase_budget(self, capsys):
        """Spec G: the live checklist renders ``elapsed / budget`` on
        the running line — the budget coming from the phase specs, the
        elapsed from the event's ``started_at``."""
        specs = [
            pipeline.PhaseSpec("provision", "provision container", 60,
                               run=lambda ctx: None, budget=30 * 60),
            pipeline.PhaseSpec("flavour", "flavour seed", None,
                               budget=None),
        ]
        live = checklist.LiveChecklist(specs)
        started_at = (utc_now()
                      - datetime.timedelta(seconds=3)).isoformat()
        live({"type": "phase", "phase": "provision", "status": "running",
              "started_at": started_at})
        live({"type": "phase", "phase": "flavour", "status": "running",
              "started_at": started_at})
        out = capsys.readouterr().out
        assert re.search(r"\[▶\]  1/2  provision container"
                         r"\s+running \S+ / 30m", out)
        # a phase without a budget (the flavour phase) shows the
        # elapsed figure alone
        assert re.search(r"\[▶\]  2/2  flavour seed"
                         r"\s+running \S+\n", out)
        assert out.count(" / ") == 1

    def test_done_lines_do_not_carry_the_budget(self, capsys):
        """The budget is only for the running line: a spec with a
        budget renders its completion exactly as before."""
        specs = [
            pipeline.PhaseSpec("provision", "provision container", 60,
                               run=lambda ctx: None, budget=30 * 60),
        ]
        live = checklist.LiveChecklist(specs)
        live({"type": "phase", "phase": "provision", "status": "done",
              "duration": 9.8})
        out = capsys.readouterr().out
        assert out.strip().endswith("done 9.8s")
        assert " / " not in out

    def test_log_events_stream_as_bullet_lines(self, capsys):
        live = checklist.LiveChecklist(self.specs())
        live({"type": "log", "msg": "container 'uv-x' created"})
        assert capsys.readouterr().out == \
            "  · container 'uv-x' created\n"

    def test_run_events_are_left_to_the_summary(self, capsys):
        live = checklist.LiveChecklist(self.specs())
        live({"type": "run", "status": "finished", "verdict": "aborted"})
        assert capsys.readouterr().out == ""


# ---------------------------------------------------------------------------
# Live progress sub-steps (in-place line on a TTY, appended when piped)
# ---------------------------------------------------------------------------


class FakeTty(io.StringIO):
    """A stdout that claims to be a terminal — progress sub-steps
    rewrite one line in place only when ``isatty()`` is true."""

    def isatty(self) -> bool:
        return True


class TestLiveChecklistProgress:
    def specs(self):
        return [
            pipeline.PhaseSpec("provision", "provision container", 60,
                               run=lambda ctx: None),
            pipeline.PhaseSpec("baseline", "baseline", 60),
        ]

    @staticmethod
    def progress(msg: str) -> dict:
        return {"type": "substep", "phase": "baseline", "msg": msg,
                "progress": True}

    def test_tty_rewrites_the_progress_line_in_place(self, monkeypatch):
        """On a terminal, consecutive progress events rewrite ONE line:
        ``\r`` + text + erase-to-end-of-line, no newline in between."""
        out = FakeTty()
        monkeypatch.setattr(sys, "stdout", out)
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 libc6"))
        live(self.progress("Get:2 perl-base"))
        live(self.progress("Get:3 apt"))
        assert out.getvalue() == (
            "\r        - Get:1 libc6\x1b[K"
            "\r        - Get:2 perl-base\x1b[K"
            "\r        - Get:3 apt\x1b[K"
        )
        assert live._progress_open

    def test_tty_truncates_to_the_terminal_width(self, monkeypatch):
        """A progress line longer than the terminal is cut (with an
        ellipsis) so it cannot wrap and break the one-line rewrite."""
        monkeypatch.setattr(checklist.shutil, "get_terminal_size",
                            lambda: os.terminal_size((20, 24)))
        out = FakeTty()
        monkeypatch.setattr(sys, "stdout", out)
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 http://archive.ubuntu.com/ubuntu "
                           "noble InRelease"))
        text = out.getvalue()
        assert text.startswith("\r")
        assert text.endswith("\x1b[K")
        visible = text[1:-len("\x1b[K")]
        assert len(visible) == 20  # exactly one terminal line
        assert visible.endswith("…")
        assert "Get:1" in visible

    @pytest.mark.parametrize(
        "followup",
        [
            # each of these must first terminate the open progress line
            pytest.param({"type": "log", "msg": "baseline: full-upgrade"},
                         id="log"),
            pytest.param({"type": "substep", "phase": "baseline",
                          "msg": "Setting up libc6"}, id="milestone"),
            pytest.param({"type": "phase", "phase": "baseline",
                          "status": "done", "duration": 31.0},
                         id="phase"),
        ],
    )
    def test_tty_terminates_the_line_before_any_other_line(
            self, monkeypatch, followup):
        out = FakeTty()
        monkeypatch.setattr(sys, "stdout", out)
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 libc6"))
        live(followup)
        text = out.getvalue()
        # the progress line's newline comes FIRST, then the new line
        assert "\n" in text
        head, _, rest = text.partition("\n")
        assert head == "\r        - Get:1 libc6\x1b[K"
        assert rest != ""  # something was printed after the newline

    def test_tty_finish_terminates_the_open_line(self, monkeypatch):
        """The defensive close: even with no terminating event, the
        open progress line ends with a newline (run summary safety)."""
        out = FakeTty()
        monkeypatch.setattr(sys, "stdout", out)
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 libc6"))
        live.finish()
        assert out.getvalue().endswith("\x1b[K\n")
        assert not live._progress_open

    def test_piped_output_appends_one_line_per_progress_event(
            self, capsys):
        """Not a TTY: today's behaviour — every progress event appends
        its own nested line, and no ANSI escape is ever emitted."""
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 libc6"))
        live(self.progress("Unpacking libc6 (2.39-0ubuntu8) ..."))
        live({"type": "substep", "phase": "baseline", "msg": "started",
              "substep": "started"})
        live({"type": "log", "msg": "baseline complete"})
        out = capsys.readouterr().out
        assert out == (
            "        - Get:1 libc6\n"
            "        - Unpacking libc6 (2.39-0ubuntu8) ...\n"
            "        - started\n"
            "  · baseline complete\n"
        )
        assert "\r" not in out  # no in-place rewrites
        assert "\x1b" not in out  # no ANSI escapes

    def test_piped_progress_is_untouched_by_finish(self, capsys):
        """finish() is a no-op when no in-place line is open (the
        non-TTY path never opens one)."""
        live = checklist.LiveChecklist(self.specs())
        live(self.progress("Get:1 libc6"))
        live.finish()
        out = capsys.readouterr().out
        assert out == "        - Get:1 libc6\n"
