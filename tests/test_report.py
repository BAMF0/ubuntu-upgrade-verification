"""Unit tests for result.json, the human summary and the Markdown
report (:mod:`upgrade_verify.report`)."""

from __future__ import annotations

import json

import pytest

from upgrade_verify import __version__
from upgrade_verify import checks as checks_module
from upgrade_verify import compare, report
from upgrade_verify import state as state_module
from upgrade_verify.manifest import CHECK_IDS


def complete_state(tmp_path, *, verdict="pass", checks=None,
                   assertions=None, pre_upgrade_assertions=None,
                   phase_error=None) -> dict:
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
            {"id": "post_upgrade.essential_preserved", "status": "pass",
             "detail": "ok"},
        ],
        # Spec E: recorded by the pre-upgrade assertions phase (a run
        # that failed there records no post-upgrade entries at all).
        "pre_upgrade_assertions": pre_upgrade_assertions,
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

    def test_pre_upgrade_assertions_merge_before_the_post_ones(
        self, run_dir, tmp_path
    ):
        """Spec E: result.json carries one assertions list — the
        pre-upgrade checkpoint's entries first (evaluation order), the
        post-upgrade ones after; the ids carry their checkpoint
        prefix."""
        state = complete_state(
            tmp_path,
            pre_upgrade_assertions=[
                {"id": "pre_upgrade.packages_present[0]", "status": "pass",
                 "detail": "'bash' is installed before the upgrade"},
            ],
            assertions=[
                {"id": "post_upgrade.essential_preserved", "status": "pass",
                 "detail": "ok"},
            ],
        )
        result = report.build_result(state, run_dir)
        assert [entry["id"] for entry in result["assertions"]] == [
            "pre_upgrade.packages_present[0]",
            "post_upgrade.essential_preserved",
        ]

    def test_a_pre_upgrade_failure_stands_alone_without_post_entries(
        self, run_dir, tmp_path
    ):
        """A run that failed pre-upgrade never reached the checks phase:
        its pre-upgrade entries are the whole assertions list, and the
        verdict_reason explains the abort."""
        state = complete_state(
            tmp_path, verdict="fail",
            pre_upgrade_assertions=[
                {"id": "pre_upgrade.packages_present[1]", "status": "fail",
                 "detail": "'uv-never-installed' is NOT installed before "
                           "the upgrade"},
            ],
            assertions=[],
        )
        state["verdict_reason"] = (
            "1 of 1 pre-upgrade assertion(s) failed: "
            "pre_upgrade.packages_present[1]: 'uv-never-installed' is "
            "NOT installed before the upgrade"
        )
        result = report.build_result(state, run_dir)
        assert [entry["id"] for entry in result["assertions"]] == [
            "pre_upgrade.packages_present[1]",
        ]
        assert result["errors"][0] == {
            "phase": None, "error": state["verdict_reason"],
        }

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
                {"id": "post_upgrade.commands[0]", "status": "fail",
                 "detail": "exit code 1, expected 0"},
            ])
        result = report.build_result(state, run_dir)
        text = report.format_summary(result, run_dir)
        assert "verdict: fail" in text
        assert "checks:   1 pass, 0 warn, 1 fail, 0 skipped" in text
        assert "[✗] sources_rewritten — still reference the base " \
            "codename 'noble'" in text
        assert ("[✗] post_upgrade.commands[0] — exit code 1, "
                "expected 0") in text

    def test_summary_counts_and_lists_pre_upgrade_assertions(
        self, run_dir, tmp_path
    ):
        """Spec E: a run that failed pre-upgrade reports its entries —
        the counts line includes them and every failing one is listed
        with its prefixed id."""
        state = complete_state(
            tmp_path, verdict="fail",
            checks=[],
            pre_upgrade_assertions=[
                {"id": "pre_upgrade.packages_present[0]", "status": "pass",
                 "detail": "'bash' is installed before the upgrade"},
                {"id": "pre_upgrade.packages_present[1]", "status": "fail",
                 "detail": "'uv-never-installed' is NOT installed before "
                           "the upgrade"},
            ],
            assertions=[],
        )
        state["verdict_reason"] = (
            "1 of 2 pre-upgrade assertion(s) failed: "
            "pre_upgrade.packages_present[1]: 'uv-never-installed' is "
            "NOT installed before the upgrade"
        )
        result = report.build_result(state, run_dir)
        text = report.format_summary(result, run_dir)
        assert "assertions: 1 pass, 1 fail, 0 skipped" in text
        assert ("[✗] pre_upgrade.packages_present[1] — "
                "'uv-never-installed' is NOT installed before the "
                "upgrade") in text
        # the run-level reason names the abort
        assert "errors:" in text
        assert "1 of 2 pre-upgrade assertion(s) failed" in text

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


# ---------------------------------------------------------------------------
# format_report: the Markdown document of a finished run (the report verb)
# ---------------------------------------------------------------------------


#: A default-only manifest archive: nothing the Setup section lists.
DEFAULT_ONLY_MANIFEST_YAML = (
    'image: "ubuntu:24.04"\n'
    "upgrade:\n"
    "  kind: lts\n"
    "  upgrader: published\n"
)

#: A manifest archive exercising every Setup category.
RICH_MANIFEST_YAML = """\
image: "ubuntu:24.04"
upgrade:
  kind: lts
  upgrader: published
flavor: ubuntu-desktop
sources:
  pockets: [release, updates]
  components: [main, restricted, universe, multiverse]
  ppas: ["ppa:owner/name"]
  mirror: "http://archive.ubuntu.com/ubuntu"
packages:
  install: [ubuntu-desktop]
  remove: [cups]
  hold: [bash]
hooks:
  after_provision: ["echo provisioned"]
  after_upgrade: ["echo upgraded"]
"""


def all_checks(status="pass", detail_suffix=" as expected"):
    """The eight fixed check entries as the checks phase records them."""
    return [
        {"id": check_id, "status": status,
         "detail": f"detail {check_id}{detail_suffix}"}
        for check_id in CHECK_IDS
    ]


class TestFormatReport:
    """Spec A: pure, deterministic rendering over fabricated finished
    runs — section presence per verdict, the effective sources, the
    fixed check order with the shared glosses, every assertion,
    failures as bullets."""

    @staticmethod
    def reportable_state(tmp_path, run_dir, *, verdict="pass", checks=None,
                         assertions=None, pre_upgrade_assertions=None,
                         phase_error=None):
        """A finished run state carrying everything the report reads:
        the recorded invocation (INC-4), the effective-sources record
        (INC-1), a published subject (INC-3) and the pre-upgrade
        assertion entries (INC-6)."""
        state = complete_state(tmp_path, verdict=verdict, checks=checks,
                               assertions=assertions,
                               pre_upgrade_assertions=pre_upgrade_assertions,
                               phase_error=phase_error)
        state["invocation"] = ["upgrade-verify", "run",
                               "--dir", str(run_dir.parent)]
        state["sources"] = {
            "requested": {"pockets": ["release", "updates"],
                          "components": None, "ppas": [], "mirror": None,
                          "proxy": None},
            "effective": {"pockets": ["release", "security", "updates"],
                          "components": ["main", "restricted"]},
        }
        state["subject"] = {"type": "published", "channel": "release pocket",
                            "version": "1:24.04.10"}
        return state

    def render(self, tmp_path, run_dir, state):
        result = report.build_result(state, run_dir)
        return report.format_report(result, state, run_dir)

    def test_passing_run_renders_all_sections_in_order(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(
            tmp_path, run_dir, checks=all_checks(),
            assertions=[{"id": "post_upgrade.essential_preserved",
                         "status": "pass", "detail": "nothing removed"}])
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        assert text.startswith(
            "# Upgrade verification: pass — run "
            "noble-lts-2026-12-11T09-00-00\n")
        # the sections render in the fixed order; Failures only when
        # something failed — a passing run has none
        order = ["## Setup", "## Checks", "## Assertions", "## Reproduce"]
        positions = [text.index(section) for section in order]
        assert positions == sorted(positions)
        assert "## Failures" not in text

    def test_tested_line_image_base_target_kind_upgrader_arch(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        text = self.render(tmp_path, run_dir, state)
        assert ("**Tested:** image `ubuntu:24.04`, base 24.04 (noble) "
                "→ target 26.04 (resolute), lts upgrade with the "
                "`published` upgrader, architecture `amd64`") in text

    def test_run_line_id_start_tool_version_duration(self, run_dir,
                                                     tmp_path):
        state = self.reportable_state(tmp_path, run_dir)
        text = self.render(tmp_path, run_dir, state)
        # duration from the RECORDED timestamps (no render-time clock)
        assert ("**Run:** id `noble-lts-2026-12-11T09-00-00`, started "
                "2026-12-11T09:00:00+00:00, tool version "
                f"{__version__}, duration 42m") in text

    def test_published_subject_line(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir)
        text = self.render(tmp_path, run_dir, state)
        assert ("**Subject:** do-release-upgrade 1:24.04.10 "
                "(release pocket)") in text

    def test_local_subject_line(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir)
        state["subject"] = {
            "type": "local",
            "repo": "https://git.example.invalid/uru.git",
            "commit": "9f2c6a1d4e5b",
            "branch": "fix/foo",
            "dirty": True,
            "digest": "0123456789abcdef",
            "diff": "subject/local.diff",
        }
        text = self.render(tmp_path, run_dir, state)
        assert ("**Subject:** https://git.example.invalid/uru.git @ "
                "9f2c6a1d4e5b (branch fix/foo, dirty — diff archived at "
                "subject/local.diff), payload sha256 0123456789abcdef") \
            in text

    def test_a_run_without_a_subject_renders_no_subject_line(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        del state["subject"]  # a run that never reached the upgrade phase
        text = self.render(tmp_path, run_dir, state)
        assert "**Subject:**" not in text

    def test_non_default_manifest_renders_the_setup_section(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        assert "## Setup" in text
        assert "- flavour: `ubuntu-desktop`" in text
        assert ("- packages: install `ubuntu-desktop`; remove `cups`; "
                "hold `bash`") in text
        assert ("- hooks: after_provision → `echo provisioned`; "
                "after_upgrade → `echo upgraded`") in text

    def test_setup_flavour_bullet_carries_the_cache_provenance(
        self, run_dir, tmp_path
    ):
        """Spec F req 8: the Setup section's flavour bullet reports the
        RECORDED outcome — served from the seeded-image cache, installed
        (and published back), installed without publishing, or not
        installed at all (a run that failed, was stopped mid-install or
        ended before the flavour phase; the flavour phase records its
        flavour state only once the seed is in place)."""
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")

        def flavour_line(state):
            text = self.render(tmp_path, run_dir, state)
            return next(part for part in text.splitlines()
                        if part.startswith("- flavour:"))

        # cache hit: the flavour phase skipped the install
        state = self.reportable_state(tmp_path, run_dir)
        state["flavour_cache"] = {
            "hit": True, "alias": "uv-seed-container-ubuntu-desktop-" + "a" * 64,
            "fingerprint": "a" * 64, "published": False,
        }
        assert flavour_line(state) == (
            "- flavour: `ubuntu-desktop` — seed served from the "
            "seeded-image cache (install skipped)"
        )

        # cache miss that installed and published: the caching unit ran
        # in full — the flavour state is the recorded-outcome key
        state = self.reportable_state(tmp_path, run_dir)
        state["flavor"] = "ubuntu-desktop"
        state["flavor_seed"] = "ubuntu-desktop"
        state["flavour_cache"] = {
            "hit": False, "alias": "uv-seed-container-ubuntu-desktop-" + "a" * 64,
            "fingerprint": "a" * 64, "published": True,
        }
        assert flavour_line(state) == (
            "- flavour: `ubuntu-desktop` — seed installed; seeded image "
            "published to the cache"
        )

        # cache miss that installed but published nothing (a failed,
        # best-effort publish)
        state = self.reportable_state(tmp_path, run_dir)
        state["flavor"] = "ubuntu-desktop"
        state["flavor_seed"] = "ubuntu-desktop"
        state["flavour_cache"] = {
            "hit": False, "alias": "uv-seed-container-ubuntu-desktop-" + "a" * 64,
            "fingerprint": None, "published": False,
        }
        assert flavour_line(state) == \
            "- flavour: `ubuntu-desktop` — seed installed"

        # a run that ended before the seed was in place (failed or
        # stopped during the flavour install, or earlier): NOT
        # "installed"
        state = self.reportable_state(tmp_path, run_dir)
        state["flavour_cache"] = {
            "hit": False, "alias": "uv-seed-container-ubuntu-desktop-" + "a" * 64,
            "fingerprint": None, "published": False,
        }
        assert flavour_line(state) == (
            "- flavour: `ubuntu-desktop` — seed not installed (the run "
            "ended before the flavour phase finished)"
        )

        # no cache record at all (the run ended before provision's
        # lookup): the plain bullet
        state = self.reportable_state(tmp_path, run_dir)
        assert flavour_line(state) == "- flavour: `ubuntu-desktop`"

    def test_default_only_manifest_omits_the_setup_section(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        (run_dir / "manifest.yaml").write_text(
            DEFAULT_ONLY_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        assert "## Setup" not in text

    def test_apt_sources_line_shows_the_effective_set_not_the_delta(
        self, run_dir, tmp_path
    ):
        """The manifest requests pockets [release, updates] and
        components [main, restricted, universe, multiverse]; the run
        state records the effective set [release, security, updates] /
        [main, restricted] — the report shows the effective set."""
        state = self.reportable_state(tmp_path, run_dir)
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        line = next(part for part in text.splitlines()
                    if part.startswith("- apt sources:"))
        assert "pockets [release, security, updates]" in line
        assert "components [main, restricted]" in line
        assert "(effective set)" in line
        assert "universe" not in line  # the requested delta is not shown

    def test_missing_effective_set_falls_back_to_the_request(
        self, run_dir, tmp_path
    ):
        """A run that ended before preconditions recorded no effective
        set: the requested sets render, labelled as requested (spec A
        edge case — the report still explains what was prepared)."""
        state = self.reportable_state(tmp_path, run_dir)
        del state["sources"]
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        line = next(part for part in text.splitlines()
                    if part.startswith("- apt sources:"))
        assert "pockets [release, updates]" in line
        assert "components [main, restricted, universe, multiverse]" \
            in line
        assert "(requested" in line

    def test_checks_render_in_the_fixed_order_with_the_shared_glosses(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir,
                                      checks=all_checks())
        text = self.render(tmp_path, run_dir, state)
        for check_id in CHECK_IDS:
            assert (f"- **{check_id}** — pass: "
                    f"{checks_module.CHECK_GLOSSES[check_id]} "
                    f"(detail {check_id} as expected)") in text
        positions = [text.index(f"**{check_id}**") for check_id in
                     CHECK_IDS]
        assert positions == sorted(positions)  # CHECK_IDS order

    def test_disabled_checks_render_their_skipped_status(self, run_dir,
                                                         tmp_path):
        state = self.reportable_state(
            tmp_path, run_dir,
            checks=all_checks()[:2] + [
                {"id": check_id, "status": "skipped",
                 "detail": "not enabled (checks.enabled)"}
                for check_id in CHECK_IDS[2:]
            ])
        text = self.render(tmp_path, run_dir, state)
        assert ("- **health_probe** — skipped: "
                f"{checks_module.CHECK_GLOSSES['health_probe']} "
                "(not enabled (checks.enabled))") in text

    def test_empty_checks_render_not_evaluated_with_the_errored_phase(
        self, run_dir, tmp_path
    ):
        """An early phase failure leaves the checks list empty: all
        eight ids render as not evaluated, naming the failed phase and
        its error (spec A edge case)."""
        state = self.reportable_state(
            tmp_path, run_dir, verdict="fail", checks=[], assertions=[],
            phase_error="the upgrade attempt failed: subject exited 1")
        text = self.render(tmp_path, run_dir, state)
        reason = ("the run failed at phase 'upgrade': the upgrade "
                  "attempt failed: subject exited 1")
        for check_id in CHECK_IDS:
            assert (f"- **{check_id}** — not evaluated: "
                    f"{checks_module.CHECK_GLOSSES[check_id]} "
                    f"({reason})") in text

    def test_no_upgrade_run_names_the_run_level_reason(self, run_dir,
                                                        tmp_path):
        """A run-level reason (``phase: None`` — the no_upgrade clean
        stop) names the reason itself, not a phase."""
        state = self.reportable_state(
            tmp_path, run_dir, verdict="no_upgrade", checks=[],
            assertions=[])
        state["verdict_reason"] = \
            "do-release-upgrade -c reported no new release"
        text = self.render(tmp_path, run_dir, state)
        line = next(part for part in text.splitlines()
                    if part.startswith("- **release_changed**"))
        assert "not evaluated: " in line
        assert ("(do-release-upgrade -c reported no new release)") \
            in line

    def test_every_declared_assertion_is_listed(self, run_dir, tmp_path):
        assertions = [
            {"id": "post_upgrade.packages_present[0]", "status": "pass",
             "detail": "'ubuntu-desktop' is installed after the upgrade"},
            {"id": "post_upgrade.packages_absent[1]", "status": "pass",
             "detail": "'cups' is absent after the upgrade"},
            {"id": "post_upgrade.commands[0]", "status": "fail",
             "detail": "'lsb_release -cs': exit code 1, expected 0"},
        ]
        state = self.reportable_state(
            tmp_path, run_dir, verdict="fail",
            checks=all_checks(status="fail", detail_suffix=" broken"),
            assertions=assertions)
        text = self.render(tmp_path, run_dir, state)
        for entry in assertions:
            assert (f"- **{entry['id']}** — {entry['status']}: "
                    f"{entry['detail']}") in text

    def test_pre_upgrade_assertions_render_in_the_assertions_section(
        self, run_dir, tmp_path
    ):
        """Spec E: the Assertions section lists the pre-upgrade
        checkpoint's entries (first — evaluation order) alongside the
        post-upgrade ones; a failing one also lands in Failures."""
        state = self.reportable_state(
            tmp_path, run_dir, verdict="fail",
            checks=all_checks()[:1],
            pre_upgrade_assertions=[
                {"id": "pre_upgrade.packages_present[0]", "status": "pass",
                 "detail": "'bash' is installed before the upgrade"},
                {"id": "pre_upgrade.services_active[0]", "status": "fail",
                 "detail": "service 'sshd': systemctl is-active exited 3 "
                           "(inactive)"},
            ],
            assertions=[
                {"id": "post_upgrade.essential_preserved", "status": "pass",
                 "detail": "nothing removed"},
            ])
        text = self.render(tmp_path, run_dir, state)
        assertions = text.split("## Assertions", 1)[1].split("##", 1)[0]
        assert ("- **pre_upgrade.packages_present[0]** — pass: "
                "'bash' is installed before the upgrade") in assertions
        assert ("- **pre_upgrade.services_active[0]** — fail: "
                "service 'sshd': systemctl is-active exited 3 "
                "(inactive)") in assertions
        # the pre-upgrade entry precedes the post-upgrade one
        assert assertions.index("pre_upgrade.packages_present[0]") < \
            assertions.index("post_upgrade.essential_preserved")
        # the failing pre-upgrade entry is a Failures bullet too
        failures = text.split("## Failures", 1)[1]
        assert ("**pre_upgrade.services_active[0]** (assertion)") \
            in failures

    def test_no_assertions_render_a_note(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir,
                                      checks=all_checks(), assertions=[])
        text = self.render(tmp_path, run_dir, state)
        assert "## Assertions" in text
        assert ("No declarative assertions were recorded for this "
                "run.") in text

    def test_failures_render_as_bullets(self, run_dir, tmp_path):
        checks = all_checks()
        checks[1] = {"id": "sources_rewritten", "status": "fail",
                     "detail": "still reference the base codename "
                               "'noble'"}
        state = self.reportable_state(
            tmp_path, run_dir, verdict="fail", checks=checks,
            assertions=[{"id": "post_upgrade.commands[0]",
                         "status": "fail",
                         "detail": "exit code 1, expected 0"}])
        text = self.render(tmp_path, run_dir, state)
        assert "## Failures" in text
        assert ("- **sources_rewritten** (check): still reference the "
                "base codename 'noble'") in text
        assert ("- **post_upgrade.commands[0]** (assertion): exit "
                "code 1, expected 0") in text

    def test_no_failures_section_when_nothing_failed(self, run_dir,
                                                     tmp_path):
        state = self.reportable_state(
            tmp_path, run_dir, checks=all_checks(),
            assertions=[{"id": "post_upgrade.essential_preserved",
                         "status": "pass", "detail": "ok"}])
        text = self.render(tmp_path, run_dir, state)
        assert "## Failures" not in text

    @pytest.mark.parametrize("verdict, word", [
        ("pass", "pass"),
        ("fail", "fail"),
        ("no_upgrade", "no upgrade available"),
        ("stopped", "interrupted"),
        ("aborted", "aborted"),
    ])
    def test_distinct_headers_per_verdict(self, run_dir, tmp_path,
                                          verdict, word):
        state = self.reportable_state(tmp_path, run_dir, verdict=verdict)
        text = self.render(tmp_path, run_dir, state)
        assert text.startswith(f"# Upgrade verification: {word} — run ")

    def test_reproduce_section_renders_invocation_manifest_and_sha(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        reproduce = text.split("## Reproduce", 1)[1]
        # the recorded CLI invocation (spec A req 12, coordinator Q1)
        assert ("upgrade-verify run --dir "
                f"{run_dir.parent}") in reproduce
        # the archived manifest, fenced as yaml, and its sha256
        assert "```yaml" in reproduce
        assert RICH_MANIFEST_YAML.rstrip("\n") in reproduce
        sha = state["manifest"]["sha256"]
        assert f"sha256 `{sha}`" in reproduce

    def test_missing_invocation_renders_a_note(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir)
        del state["invocation"]  # a run older than the recording
        text = self.render(tmp_path, run_dir, state)
        assert "The run did not record its CLI invocation." in text

    def test_reproduce_command_quotes_values_with_spaces(self, run_dir,
                                                         tmp_path):
        """The recorded argv renders copy-pasteable: a value containing
        spaces is quoted, not silently split."""
        state = self.reportable_state(tmp_path, run_dir)
        state["invocation"] = ["upgrade-verify", "run", "--arg",
                               "value with spaces"]
        text = self.render(tmp_path, run_dir, state)
        assert "upgrade-verify run --arg 'value with spaces'" in text

    def test_manifest_archive_missing_renders_the_sha_and_a_note(
        self, run_dir, tmp_path
    ):
        state = self.reportable_state(tmp_path, run_dir)
        # no manifest.yaml written into the run dir
        text = self.render(tmp_path, run_dir, state)
        assert ("The manifest archive is missing or unreadable in the "
                "run directory.") in text
        assert f"Its recorded sha256 is `{state['manifest']['sha256']}`." \
            in text
        assert "```yaml" not in text
        assert "## Setup" not in text  # nothing to render it from

    def test_unreadable_archive_renders_the_same_note(self, run_dir,
                                                      tmp_path):
        """A corrupt archive (invalid UTF-8) must not crash the render —
        the sha256 + note path is the graceful result."""
        state = self.reportable_state(tmp_path, run_dir)
        (run_dir / "manifest.yaml").write_bytes(b"\xff\xfe not utf-8")
        text = self.render(tmp_path, run_dir, state)
        assert ("The manifest archive is missing or unreadable in the "
                "run directory.") in text
        assert f"Its recorded sha256 is `{state['manifest']['sha256']}`." \
            in text

    def test_rendering_is_deterministic(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir,
                                      checks=all_checks())
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        first = self.render(tmp_path, run_dir, state)
        second = self.render(tmp_path, run_dir, state)
        assert first == second

    def test_no_emoji_anywhere(self, run_dir, tmp_path):
        state = self.reportable_state(tmp_path, run_dir,
                                      checks=all_checks(),
                                      assertions=[{"id": "x", "status":
                                                   "fail", "detail": "d"}])
        (run_dir / "manifest.yaml").write_text(
            RICH_MANIFEST_YAML, encoding="utf-8")
        text = self.render(tmp_path, run_dir, state)
        for symbol in ("✓", "✗", "▶"):
            assert symbol not in text  # status in words, not glyphs

