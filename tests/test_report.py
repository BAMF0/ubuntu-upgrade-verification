"""Unit tests for result.json and the human summary
(:mod:`upgrade_verify.report`)."""

from __future__ import annotations

import json

import pytest

from upgrade_verify import __version__
from upgrade_verify import compare, report
from upgrade_verify import state as state_module


def complete_state(tmp_path, *, verdict="pass", checks=None,
                   assertions=None, phase_error=None) -> dict:
    """A run state as the pipeline leaves it, plus collected states on
    disk (built with the compare module's own parser)."""
    phases = [
        {"id": phase_id, "title": phase_id, "status": "done",
         "started_at": None, "finished_at": None, "duration": 1.0,
         "error": None}
        for phase_id in ("provision", "baseline", "reboot_baseline",
                         "upgrade", "reboot_post_upgrade", "health_probe",
                         "checks", "verdict")
    ]
    if phase_error:
        phases[3] = dict(phases[3], status="failed", error=phase_error)
    return {
        "schema_version": state_module.STATE_SCHEMA_VERSION,
        "run_id": "noble-lts-2026-12-11T09-00-00",
        "manifest": {"path": "/x/upgrade-test.yaml", "sha256": "ab"},
        "image": "ubuntu:24.04",
        "image_server": "https://cloud-images.ubuntu.com/releases/",
        "image_alias": "24.04",
        "project": "upgrade-verifications",
        "pool": "workshop",
        "instance": "uv-abc",
        "base_release": "24.04",
        "base_codename": "noble",
        "upgrade_kind": "lts",
        "upgrader": "published",
        "lxd_version": "6.10.3",
        "arch": "amd64",
        "started_at": "2026-12-11T09:00:00+00:00",
        "finished_at": "2026-12-11T09:42:00+00:00",
        "current_phase": "verdict",
        "verdict": verdict,
        "phases": phases,
        "health_probe": {"status": "pass", "detail": "systemd up"},
        "upgrade": {
            "argv": ["do-release-upgrade", "-f",
                     "DistUpgradeViewNonInteractive"],
            "attempts_used": 1, "retried": False, "exit_code": 0,
        },
        "snapshots": {"pre": {"name": "pre-upgrade",
                              "created_at": "2026-12-11T09:20:00+00:00"},
                      "post": {"name": "post-upgrade",
                               "created_at": "2026-12-11T09:40:00+00:00"}},
        "checks": checks if checks is not None else [
            {"id": "release_changed", "status": "pass",
             "detail": "base 24.04 (noble) -> 26.04 (resolute)"},
            {"id": "sources_rewritten", "status": "pass", "detail": "ok"},
        ],
        "assertions": assertions if assertions is not None else [
            {"id": "essential_preserved", "status": "pass", "detail": "ok"},
        ],
    }


def write_states(run_dir) -> None:
    pre = compare.parse_collected_output(
        "uv:os-release\nVERSION_ID=24.04\nVERSION_CODENAME=noble\n"
        "uv:packages\nii |bash|1\nuv:essential\nuv:manual\nuv:sources\n"
        "Suites: noble noble-updates\n")
    post = compare.parse_collected_output(
        "uv:os-release\nVERSION_ID=26.04\nVERSION_CODENAME=resolute\n"
        "uv:packages\nii |bash|2\nuv:essential\nuv:manual\nuv:sources\n"
        "Suites: resolute resolute-updates\n")
    state_module.RunStore(run_dir).write_json("states/pre.json", pre)
    state_module.RunStore(run_dir).write_json("states/post.json", post)


@pytest.fixture
def run_dir(tmp_path):
    run_dir = tmp_path / "noble-lts-2026-12-11T09-00-00"
    run_dir.mkdir()
    write_states(run_dir)
    return run_dir


class TestBuildResult:
    def test_schema_per_proposal_section_5(self, run_dir, tmp_path):
        state = complete_state(tmp_path)
        result = report.build_result(state, run_dir)

        assert result["schema_version"] == report.RESULT_SCHEMA_VERSION
        # the tool version that produced this run (spec A req 7)
        assert result["tool_version"] == __version__
        assert result["run_id"] == "noble-lts-2026-12-11T09-00-00"
        assert result["started_at"] == state["started_at"]
        assert result["finished_at"] == state["finished_at"]
        # base from the collected pre-state (authoritative), arch +
        # image from the run state
        assert result["base"] == {
            "release": "24.04", "codename": "noble", "arch": "amd64",
            "image": "ubuntu:24.04",
        }
        # target from the collected post-state
        assert result["target"] == {"release": "26.04",
                                    "codename": "resolute"}
        assert result["upgrader"] == {
            "kind": "lts", "type": "published",
            "argv": ["do-release-upgrade", "-f",
                     "DistUpgradeViewNonInteractive"],
            "exit_code": 0,
        }
        assert result["upgrades"] == {"attempts": 1, "retried": False}
        # the subject identity passes through verbatim (spec C); a
        # run that never reached the upgrade phase carries null
        assert result["subject"] is None
        # the invocation is likewise absent for a state without one
        assert result["invocation"] is None
        assert result["verdict"] == "pass"
        assert result["errors"] == []
        assert result["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert result["snapshots"]["post"]["name"] == "post-upgrade"
        assert [c["id"] for c in result["checks"]] == \
            ["release_changed", "sources_rewritten"]
        assert result["artifacts"]["result"] == "result.json"
        assert result["artifacts"]["states"]["pre"] == "states/pre.json"
        # environment metadata: arch actually used, image string, LXD
        assert result["environment"]["arch"] == "amd64"
        assert result["environment"]["image"] == "ubuntu:24.04"
        assert result["environment"]["lxd_version"] == "6.10.3"
        assert result["environment"]["pool"] == "workshop"

    def test_early_failure_falls_back_to_derived_base(self, tmp_path):
        """A run that failed before any state was collected still gets
        a coherent result: derived base, empty target/checks, the
        failed phase under errors."""
        run_dir = tmp_path / "run"
        run_dir.mkdir()
        state = complete_state(
            tmp_path, verdict="fail",
            checks=None,
            phase_error="the upgrade attempt failed: subject exited 1")
        state["checks"] = []
        state["assertions"] = []
        state["upgrade"] = {"argv": ["do-release-upgrade", "-f", "x"],
                            "attempts_used": 1, "retried": False,
                            "exit_code": 1}
        result = report.build_result(state, run_dir)
        assert result["base"]["release"] == "24.04"       # derived
        assert result["base"]["codename"] == "noble"      # derived
        assert result["target"] == {"release": None, "codename": None}
        assert result["verdict"] == "fail"
        assert result["errors"] == [{
            "phase": "upgrade",
            "error": "the upgrade attempt failed: subject exited 1",
        }]

    def test_subject_passes_through_verbatim(self, run_dir, tmp_path):
        """The captured identity makes result.json self-contained for
        the report renderer (spec C req 8 renders it from the result)."""
        state = complete_state(tmp_path)
        state["subject"] = {
            "type": "local",
            "repo": "https://git.example.invalid/uru.git",
            "commit": "9f2c6a1d4e5b6c7d8a9b0c1d2e3f4a5b6c7d8e9f",
            "branch": "fix/foo",
            "dirty": True,
            "digest": "0123456789abcdef0123456789abcdef"
                      "0123456789abcdef0123456789abcdef",
            "diff": "subject/local.diff",
        }
        result = report.build_result(state, run_dir)
        assert result["subject"] == state["subject"]

    def test_published_subject_passes_through_verbatim(self, run_dir,
                                                       tmp_path):
        state = complete_state(tmp_path)
        state["subject"] = {"type": "proposed", "channel": "proposed pocket",
                            "version": "1:24.04.10"}
        result = report.build_result(state, run_dir)
        assert result["subject"] == state["subject"]

    def test_invocation_passes_through_verbatim(self, run_dir, tmp_path):
        """The run's own CLI invocation (spec A req 12) reaches
        result.json unchanged, so the report renderer needs no other
        input to render the exact command."""
        state = complete_state(tmp_path)
        state["invocation"] = ["upgrade-verify", "--quiet", "run",
                               "--dir", "/x/testing"]
        result = report.build_result(state, run_dir)
        assert result["invocation"] == state["invocation"]

    def test_verdict_reason_lands_in_errors(self, run_dir, tmp_path):
        state = complete_state(tmp_path, verdict="no_upgrade")
        state["verdict_reason"] = "do-release-upgrade -c reported no " \
                                  "new release"
        state["checks"] = []
        state["assertions"] = []
        result = report.build_result(state, run_dir)
        assert result["errors"][0]["error"].startswith(
            "do-release-upgrade -c reported")

    def test_phase_boundary_stop_reason_is_not_attributed_to_a_completed_phase(
        self, run_dir, tmp_path
    ):
        """A marker stop observed at the executor's phase-loop head
        has NO phase at fault: `current_phase` is the last phase that
        BEGAN — here `provision`, which completed successfully — and
        naming it would mislead (the reason reads 'ends before phase
        baseline' yet the error lists 'provision'). The run-level
        entry carries ``phase: None`` instead."""
        reason = ("stop requested — the run ends before phase "
                  "'baseline'")
        state = complete_state(tmp_path, verdict="stopped")
        state["current_phase"] = "provision"  # completed, not at fault
        state["verdict_reason"] = reason
        state["checks"] = []
        state["assertions"] = []
        result = report.build_result(state, run_dir)
        assert result["errors"] == [{"phase": None, "error": reason}]
        # the completed provision phase is not named as the culprit
        assert all(entry["phase"] is None for entry in result["errors"])

    def test_interrupted_reason_is_not_duplicated(self, run_dir, tmp_path):
        """The Ctrl-C path already fails the in-flight phase WITH the
        reason — that genuine phase error carries it, and the run-level
        verdict_reason entry must not repeat it."""
        reason = "interrupted by the user (Ctrl-C)"
        state = complete_state(tmp_path, verdict="stopped",
                               phase_error=reason)
        state["verdict_reason"] = reason
        state["checks"] = []
        state["assertions"] = []
        result = report.build_result(state, run_dir)
        assert result["errors"] == [{"phase": "upgrade", "error": reason}]


class TestResultFile:
    def test_write_and_read_round_trip(self, run_dir, tmp_path):
        store = state_module.RunStore(run_dir)
        result = report.build_result(complete_state(tmp_path), run_dir)
        path = report.write_result(store, result)
        assert path == run_dir / "result.json"
        assert report.read_result(run_dir) == result
        # pretty, sorted JSON on disk
        text = path.read_text(encoding="utf-8")
        assert json.loads(text) == result
        assert text.startswith("{\n  \"")

    def test_read_missing_result_is_a_clear_error(self, tmp_path):
        with pytest.raises(state_module.StateError) as excinfo:
            report.read_result(tmp_path)
        assert "result not found" in str(excinfo.value)


class TestFormatSummary:
    def test_summary_of_a_passing_run(self, run_dir, tmp_path):
        result = report.build_result(complete_state(tmp_path), run_dir)
        text = report.format_summary(result, run_dir)
        assert "verdict: pass" in text
        assert "base:     24.04 (noble) on amd64 (image ubuntu:24.04)" \
            in text
        assert "target:   26.04 (resolute)" in text
        assert "upgrader: published (kind lts), exit code 0, 1 attempt(s)" \
            in text
        assert "checks:   2 pass, 0 warn, 0 fail, 0 skipped" in text
        assert "assertions: 1 pass, 0 fail, 0 skipped" in text
        # no failing items are listed
        assert "[✗]" not in text
        # artifact paths
        assert f"result:   {run_dir / 'result.json'}" in text
        assert f"logs:     {run_dir / 'logs'}/" in text

    def test_summary_lists_the_failing_items(self, run_dir, tmp_path):
        state = complete_state(
            tmp_path, verdict="fail",
            checks=[
                {"id": "release_changed", "status": "pass", "detail": "ok"},
                {"id": "sources_rewritten", "status": "fail",
                 "detail": "still reference the base codename 'noble'"},
            ],
            assertions=[
                {"id": "commands[0]", "status": "fail",
                 "detail": "exit code 1, expected 0"},
            ])
        result = report.build_result(state, run_dir)
        text = report.format_summary(result, run_dir)
        assert "verdict: fail" in text
        assert "checks:   1 pass, 0 warn, 1 fail, 0 skipped" in text
        assert "[✗] sources_rewritten — still reference the base " \
            "codename 'noble'" in text
        assert "[✗] commands[0] — exit code 1, expected 0" in text

    def test_summary_without_a_run_dir_omits_artifacts(self, tmp_path):
        result = report.build_result(complete_state(tmp_path))
        text = report.format_summary(result)
        assert "artifacts:" not in text

    def test_summary_renders_a_run_level_error_without_a_phase(self):
        """A clean-stop reason (``phase: None``) is not padded with a
        misleading ``?:`` phase prefix — it is the run's reason."""
        result = {
            "run_id": "r",
            "verdict": "stopped",
            "errors": [{"phase": None, "error": "stop requested — the "
                                                "run ends before phase "
                                                "'baseline'"}],
            "checks": [],
            "assertions": [],
        }
        text = report.format_summary(result)
        assert "errors:" in text
        assert ("  - stop requested — the run ends before phase "
                "'baseline'") in text
        assert "?:" not in text
