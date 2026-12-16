"""Unit tests for the fixed checks and declarative assertions
(:mod:`upgrade_verify.checks`) — pure logic over mocked inputs, no LXD."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from upgrade_verify import checks, logparse
from upgrade_verify.manifest import (
    AssertionsBlock,
    AssertionSet,
    CommandAssertion,
    Manifest,
    PostUpgradeAssertions,
    CHECK_IDS,
)
from tests.conftest import holds_output, upgradable_output


def fake_exec(results: dict[tuple[str, ...], SimpleNamespace]):
    """An exec_fn whose scripted results are keyed by the argv tuple."""
    def run(argv):
        key = tuple(argv)
        if key not in results:
            raise AssertionError(f"unexpected exec: {argv}")
        return results[key]
    return run


def state(*, codename: str, release: str, sources: str,
          packages: dict | None = None, essential: list | None = None,
          manual: list | None = None) -> dict:
    return {
        "os_release": {"VERSION_ID": release, "VERSION_CODENAME": codename},
        "sources": sources,
        "packages": packages or {},
        "essential": essential or [],
        "manual": manual or [],
    }


NOBLE_SOURCES = "Suites: noble noble-updates noble-security\n"
RESOLUTE_SOURCES = "Suites: resolute resolute-updates resolute-security\n"
PRE = state(codename="noble", release="24.04", sources=NOBLE_SOURCES)
POST = state(codename="resolute", release="26.04",
             sources=RESOLUTE_SOURCES)
MAIN_LOG = (
    "2026-12-11 09:00:01,101 INFO release-upgrader version '1' started\n"
    "2026-12-11 09:00:01,401 DEBUG Upgrading from noble to resolute\n"
)


#: The live pending-upgrade queries' results on a fully upgraded
#: container (nothing upgradable, nothing held).
NO_PENDING_UPGRADES = SimpleNamespace(
    exit_code=0, stdout=upgradable_output(), stderr="")
NO_HOLDS = SimpleNamespace(
    exit_code=0, stdout=holds_output(), stderr="")


# ---------------------------------------------------------------------------
# CHECK_GLOSSES: the shared plain-language glosses (the report renders)
# ---------------------------------------------------------------------------


class TestCheckGlosses:
    def test_keys_are_the_fixed_check_ids_in_order(self):
        # the report iterates CHECK_IDS and indexes the dict by id —
        # a missing or extra key would break the renderer
        assert list(checks.CHECK_GLOSSES) == list(CHECK_IDS)

    def test_every_gloss_is_one_plain_language_line(self):
        for check_id, gloss in checks.CHECK_GLOSSES.items():
            assert isinstance(gloss, str) and gloss.strip(), check_id
            assert "\n" not in gloss
            assert gloss == gloss.strip()

    def test_the_docstring_keeps_the_summaries_and_the_pointer(self):
        """The one-line check summaries stay in the docstring, and the
        docstring points at :data:`CHECK_GLOSSES` (spec-review
        resolution: one source for the glosses, no bare pointer)."""
        doc = checks.__doc__
        assert "CHECK_GLOSSES" in doc
        assert "1. ``release_changed``" in doc
        assert "4. ``packages_upgraded``" in doc
        assert "9. ``flavor_seed_preserved``" in doc


# ---------------------------------------------------------------------------
# Check 1: release_changed (incl. expected_target warn vs strict)
# ---------------------------------------------------------------------------


class TestReleaseChanged:
    def test_pass_on_change_matching_the_intended_target(self):
        result = checks.check_release_changed(
            PRE, POST, intended="resolute", expected_target=None,
            strict=False)
        assert (result.status, result.id) == ("pass", "release_changed")
        assert "base 24.04 (noble) -> 26.04 (resolute)" in result.detail
        assert "matches the target the upgrader intended" in result.detail

    def test_fail_when_the_release_did_not_change(self):
        result = checks.check_release_changed(
            PRE, PRE, intended=None, expected_target=None, strict=False)
        assert result.status == "fail"
        assert "did not change" in result.detail

    def test_fail_when_the_result_differs_from_the_intended_target(self):
        post = state(codename="plucky", release="25.04",
                     sources=RESOLUTE_SOURCES)
        result = checks.check_release_changed(
            PRE, post, intended="resolute", expected_target=None,
            strict=False)
        assert result.status == "fail"
        assert "intended target 'resolute'" in result.detail

    def test_fail_when_the_post_os_release_is_unreadable(self):
        result = checks.check_release_changed(
            PRE, {"os_release": {}}, intended=None, expected_target=None,
            strict=False)
        assert result.status == "fail"
        assert "cannot read the resulting codename" in result.detail

    def test_expected_target_match_is_noted(self):
        result = checks.check_release_changed(
            PRE, POST, intended=None, expected_target="resolute",
            strict=False)
        assert result.status == "pass"
        assert "matches expected_target 'resolute'" in result.detail

    def test_expected_target_mismatch_warns_by_default(self):
        result = checks.check_release_changed(
            PRE, POST, intended=None, expected_target="plucky",
            strict=False)
        assert result.status == "warn"
        assert "expected_target 'plucky' does not match" in result.detail
        assert "assertions.strict" in result.detail

    def test_expected_target_mismatch_fails_when_strict(self):
        result = checks.check_release_changed(
            PRE, POST, intended=None, expected_target="plucky",
            strict=True)
        assert result.status == "fail"
        assert "strict" in result.detail

    def test_no_intended_marker_still_verifies_the_change(self):
        result = checks.check_release_changed(
            PRE, POST, intended=None, expected_target=None, strict=False)
        assert result.status == "pass"

    def test_missing_pre_codename_warns_it_cannot_confirm_the_change(self):
        # Increment 7 review (false confidence): without a pre-upgrade
        # codename the change cannot be confirmed — WARN, never PASS.
        pre_unknown = state(codename="", release="24.04",
                             sources=NOBLE_SOURCES)
        pre_unknown["os_release"].pop("VERSION_CODENAME")
        result = checks.check_release_changed(
            pre_unknown, POST, intended="resolute", expected_target=None,
            strict=False)
        assert result.status == "warn"
        assert "cannot confirm the release changed" in result.detail
        assert "26.04 (resolute)" in result.detail


# ---------------------------------------------------------------------------
# Check 2: sources_rewritten
# ---------------------------------------------------------------------------


class TestSourcesRewritten:
    def test_pass_when_rewritten_for_the_new_release(self):
        result = checks.check_sources_rewritten(PRE, POST)
        assert result.status == "pass"
        assert "resolute" in result.detail

    def test_fail_when_still_referencing_the_base_codename(self):
        post = state(codename="resolute", release="26.04",
                     sources=NOBLE_SOURCES)
        result = checks.check_sources_rewritten(PRE, post)
        assert result.status == "fail"
        assert "still reference the base codename 'noble'" in result.detail

    def test_fail_when_the_new_codename_is_missing(self):
        post = state(codename="resolute", release="26.04",
                     sources="Suites: questing questing-updates\n")
        result = checks.check_sources_rewritten(PRE, post)
        assert result.status == "fail"
        assert "do not reference the resulting codename 'resolute'" \
            in result.detail

    def test_fail_when_nothing_was_collected(self):
        post = state(codename="resolute", release="26.04", sources="")
        result = checks.check_sources_rewritten(PRE, post)
        assert result.status == "fail"
        assert "no apt sources were collected" in result.detail

    def test_legacy_one_line_sources_are_understood(self):
        post = state(codename="resolute", release="26.04",
                     sources="deb http://archive.ubuntu.com/ubuntu "
                             "resolute main\n")
        result = checks.check_sources_rewritten(PRE, post)
        assert result.status == "pass"

    def test_comments_do_not_count(self):
        post = state(codename="resolute", release="26.04",
                     sources="# noble was here\n"
                             "Suites: resolute resolute-updates\n")
        result = checks.check_sources_rewritten(PRE, post)
        assert result.status == "pass"


# ---------------------------------------------------------------------------
# Check 3: packages_clean
# ---------------------------------------------------------------------------


class TestPackagesClean:
    def test_pass_on_clean_audit(self):
        audit = SimpleNamespace(exit_code=0, stdout="", stderr="")
        result = checks.check_packages_clean(audit, POST)
        assert result.status == "pass"
        assert "dpkg --audit is clean" in result.detail

    def test_fail_when_audit_reports_packages(self):
        audit = SimpleNamespace(exit_code=0, stdout="bash\n")
        result = checks.check_packages_clean(audit, POST)
        assert result.status == "fail"
        assert "dpkg --audit reported: bash" in result.detail

    def test_fail_when_audit_could_not_run(self):
        result = checks.check_packages_clean(None, POST)
        assert result.status == "fail"
        assert "could not be executed" in result.detail

    def test_fail_on_half_configured_state_entries(self):
        post = dict(POST, packages={
            "bash": {"status": "if", "version": "1"},
            "sl": {"status": "ii", "version": "1"},
        })
        result = checks.check_packages_clean(
            SimpleNamespace(exit_code=0, stdout=""), post)
        assert result.status == "fail"
        assert "half-configured" in result.detail
        assert "bash" in result.detail


# ---------------------------------------------------------------------------
# Check 4: packages_upgraded (+ its pure parsers)
# ---------------------------------------------------------------------------


class TestPackagesUpgraded:
    """The pending-upgrade evidence is solver-independent (``apt list
    --upgradable`` compares installed and candidate versions from
    apt's cache, without the resolver), so the check sees what the
    release upgrader's own solver left behind; explicitly held
    packages are subtracted and never fail the run. The two queries
    are collected separately (``apt list --upgradable``, then
    ``apt-mark showhold``, both with LC_ALL=C): either one failing
    to run, exiting non-zero, or printing empty or unrecognised
    output fails the check."""

    def test_parser_skips_blank_lines_and_the_listing_header(self):
        text = ("Listing...\n\n\n"
                "bash/resolute 5.3-1 amd64 [upgradable from: 5.2-1]\n")
        assert checks.parse_upgradable_names(text) == {"bash"}

    def test_parser_takes_the_name_before_the_first_slash(self):
        # the real line shape: name/suite version arch, with or
        # without the [upgradable from: …] tail
        text = ("apt/resolute 3.0 amd64 [upgradable from: 2.7]\n"
                "libfoo1/resolute-updates 1.2 amd64\n")
        assert checks.parse_upgradable_names(text) == {"apt", "libfoo1"}

    def test_parser_rejects_an_unrecognised_line(self):
        # strict parsing: a line not shaped name/suite version …
        # raises instead of being skipped — unrecognized output can
        # never read as an empty pending set
        with pytest.raises(ValueError) as excinfo:
            checks.parse_upgradable_names("E: could not read lists\n")
        assert "E: could not read lists" in str(excinfo.value)

    def test_hold_parser_takes_one_name_per_line(self):
        assert checks.parse_held_names("sl\ncowsay\n\n") == {"sl", "cowsay"}
        assert checks.parse_held_names("") == set()

    def test_fail_names_the_count_a_sample_and_the_consequence(self):
        names = tuple(f"pkg{i:03d}" for i in range(546))
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0,
                            stdout=upgradable_output(upgradable=names),
                            stderr=""),
            NO_HOLDS)
        assert (result.status, result.id) == ("fail", "packages_upgraded")
        assert "546 installed package(s) still have a newer available " \
            "version after the upgrade" in result.detail
        assert "(pkg000, pkg001, pkg002" in result.detail  # sorted sample
        assert "(+536 more)" in result.detail               # 10 shown
        assert "the upgrade did not complete" in result.detail

    def test_fail_sample_lists_every_name_up_to_ten(self):
        names = tuple(f"p{i}" for i in range(10))
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0,
                            stdout=upgradable_output(upgradable=names),
                            stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "10 installed package(s)" in result.detail
        assert "(+0 more)" not in result.detail
        assert "p0, p1, p2, p3, p4, p5, p6, p7, p8, p9" in result.detail

    def test_held_packages_are_subtracted_and_pass(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0,
                            stdout=upgradable_output(
                                upgradable=("bash", "sl")),
                            stderr=""),
            SimpleNamespace(exit_code=0,
                            stdout=holds_output(holds=("bash", "sl")),
                            stderr=""))
        assert result.status == "pass"
        # the pass wording does NOT claim every package is newest —
        # the pending ones are held, not upgraded
        assert "no non-held package is left with a newer available " \
            "version" in result.detail
        assert "2 explicitly held package(s) are exempt" in result.detail

    def test_a_fully_upgraded_system_passes(self):
        result = checks.check_packages_upgraded(NO_PENDING_UPGRADES,
                                                NO_HOLDS)
        assert result.status == "pass"
        assert result.detail == ("no non-held package is left with a "
                                 "newer available version")

    def test_a_hold_that_is_not_pending_contributes_no_exemption(self):
        # the exemption count comes from the pending ∩ held
        # intersection: a package held but already at its newest
        # version is not an exemption
        result = checks.check_packages_upgraded(
            NO_PENDING_UPGRADES,
            SimpleNamespace(exit_code=0,
                            stdout=holds_output(holds=("cowsay",)),
                            stderr=""))
        assert result.status == "pass"
        assert "exempt" not in result.detail

    def test_missing_upgradable_evidence_fails(self):
        result = checks.check_packages_upgraded(None, NO_HOLDS)
        assert result.status == "fail"
        assert "could not be determined after the upgrade" in result.detail
        assert "'apt list --upgradable'" in result.detail

    def test_missing_hold_evidence_fails(self):
        result = checks.check_packages_upgraded(NO_PENDING_UPGRADES, None)
        assert result.status == "fail"
        assert "could not be determined after the upgrade" in result.detail
        assert "'apt-mark showhold'" in result.detail

    def test_upgradable_non_zero_exit_fails_with_code_and_excerpt(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=100, stdout="",
                            stderr="E: could not read lists\n"
                            + "x" * 200),
            NO_HOLDS)
        assert result.status == "fail"
        assert "exited with code 100" in result.detail
        assert "E: could not read lists" in result.detail

    def test_showhold_non_zero_exit_fails_with_code_and_excerpt(self):
        result = checks.check_packages_upgraded(
            NO_PENDING_UPGRADES,
            SimpleNamespace(exit_code=1, stdout="",
                            stderr="E: dpkg was interrupted"))
        assert result.status == "fail"
        assert "'apt-mark showhold'" in result.detail
        assert "exited with code 1" in result.detail
        assert "E: dpkg was interrupted" in result.detail

    def test_non_zero_exit_falls_back_to_a_stdout_excerpt(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=1, stdout="apt: broken\n",
                            stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "apt: broken" in result.detail

    def test_unrecognised_output_fails_quoting_the_line(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0,
                            stdout="Listing...\ngarbage line\n",
                            stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "garbage line" in result.detail

    def test_empty_upgradable_stdout_fails(self):
        # a successful query with NO output at all proves nothing —
        # a genuine empty listing still carries the Listing... header
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0, stdout="", stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "empty output" in result.detail

    def test_whitespace_only_upgradable_stdout_fails(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0, stdout="\n \n", stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "empty output" in result.detail

    def test_a_listing_header_alone_passes(self):
        # the header alone is a valid empty listing
        result = checks.check_packages_upgraded(
            SimpleNamespace(exit_code=0, stdout="Listing...\n",
                            stderr=""),
            NO_HOLDS)
        assert result.status == "pass"

    def test_trailing_junk_after_the_architecture_fails(self):
        # the entry must match end-to-end: a prefix match is not
        # enough
        result = checks.check_packages_upgraded(
            SimpleNamespace(
                exit_code=0,
                stdout="Listing...\n"
                       "bash/resolute 5.3 amd64 trailing junk\n",
                stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "bash/resolute 5.3 amd64 trailing junk" in result.detail

    def test_a_missing_architecture_field_fails(self):
        result = checks.check_packages_upgraded(
            SimpleNamespace(
                exit_code=0,
                stdout="Listing...\nbash/resolute 5.3\n",
                stderr=""),
            NO_HOLDS)
        assert result.status == "fail"
        assert "bash/resolute 5.3" in result.detail

    def test_a_malformed_line_fails_even_when_the_name_is_held(self):
        # the reviewer's escape: a malformed entry whose name is in
        # the holds output must still fail — a hold cannot exempt a
        # line that never parsed
        result = checks.check_packages_upgraded(
            SimpleNamespace(
                exit_code=0,
                stdout="Listing...\nbash/resolute 5.3\n",
                stderr=""),
            SimpleNamespace(exit_code=0,
                            stdout=holds_output(holds=("bash",)),
                            stderr=""))
        assert result.status == "fail"
        assert "bash/resolute 5.3" in result.detail


# ---------------------------------------------------------------------------
# Checks 5/6: reboots_ok, health_probe
# ---------------------------------------------------------------------------


def phases(**by_id: str) -> list[dict]:
    return [{"id": phase_id, "status": status}
            for phase_id, status in by_id.items()]


class TestRebootsAndProbeChecks:
    def test_pass_when_both_reboots_done(self):
        result = checks.check_reboots(phases(
            reboot_baseline="done", reboot_post_upgrade="done"))
        assert result.status == "pass"

    def test_fail_when_a_reboot_failed(self):
        result = checks.check_reboots(phases(
            reboot_baseline="done", reboot_post_upgrade="failed"))
        assert result.status == "fail"
        assert "reboot_post_upgrade" in result.detail

    def test_fail_when_a_reboot_phase_is_missing(self):
        result = checks.check_reboots(phases(reboot_baseline="done"))
        assert result.status == "fail"
        assert "reboot_post_upgrade" in result.detail

    def test_probe_pass(self):
        result = checks.check_health_probe(
            {"status": "pass", "detail": "systemd up"})
        assert result.status == "pass"
        assert "systemd up" in result.detail

    def test_fail_without_a_probe_record(self):
        assert checks.check_health_probe(None).status == "fail"
        assert checks.check_health_probe({}).status == "fail"

    def test_fail_when_the_probe_record_is_not_a_pass(self):
        result = checks.check_health_probe({"status": "timeout",
                                            "detail": "never came up"})
        assert result.status == "fail"
        assert "never came up" in result.detail


# ---------------------------------------------------------------------------
# Check 7: upgrade_log_clean
# ---------------------------------------------------------------------------


class TestUpgradeLogClean:
    def test_pass_without_error_lines(self):
        result = checks.check_upgrade_log(MAIN_LOG, attempt=1)
        assert result.status == "pass"
        assert "attempt 1" in result.detail

    def test_fail_on_error_and_critical_lines(self):
        log = MAIN_LOG + (
            "2026-12-11 09:01:00,000 ERROR could not calculate the "
            "upgrade\n"
            "2026-12-11 09:01:05,000 CRITICAL abort called\n"
        )
        assert logparse.extract_error_lines(log)  # the reused extractor
        result = checks.check_upgrade_log(log, attempt=2)
        assert result.status == "fail"
        assert "attempt 2" in result.detail
        assert "could not calculate the upgrade" in result.detail
        assert "abort called" in result.detail

    def test_missing_log_fails_clearly(self):
        result = checks.check_upgrade_log(None, attempt=1)
        assert result.status == "fail"
        assert "no main.log was archived" in result.detail


# ---------------------------------------------------------------------------
# Checks 8/9: assertions_pass, flavor_seed_preserved
# ---------------------------------------------------------------------------


class TestAggregatingChecks:
    def test_assertions_pass_when_nothing_is_configured(self):
        result = checks.check_assertions([])
        assert result.status == "pass"

    def test_assertions_pass_aggregates_failures(self):
        assertion = checks.AssertionResult("commands[0]", "fail", "rc 1")
        result = checks.check_assertions(
            [checks.AssertionResult("essential_preserved", "pass", "ok"),
             assertion])
        assert result.status == "fail"
        assert "1 of 2" in result.detail
        assert "commands[0]: rc 1" in result.detail

    def test_flavor_seed_vacuously_passes_without_a_flavour(self):
        result = checks.check_flavor_seed(None, None, {})
        assert result.status == "pass"
        assert "no flavour configured" in result.detail

    def test_flavor_seed_passes_when_still_installed(self):
        result = checks.check_flavor_seed(
            "kubuntu", "kubuntu-desktop", {"kubuntu-desktop": "1.0"})
        assert result.status == "pass"

    def test_flavor_seed_fails_when_removed(self):
        result = checks.check_flavor_seed("kubuntu", "kubuntu-desktop", {})
        assert result.status == "fail"
        assert "'kubuntu-desktop'" in result.detail


# ---------------------------------------------------------------------------
# Declarative assertions
# ---------------------------------------------------------------------------


class TestDeclarativeAssertions:
    """The two checkpoint evaluators: the post-upgrade one keeps the
    existing semantics (ids now prefixed ``post_upgrade.``), the
    pre-upgrade one (spec E) checks the same vocabulary against the
    collected pre-upgrade state."""

    def _post(self, **kwargs) -> PostUpgradeAssertions:
        return PostUpgradeAssertions(**kwargs)

    def _pre(self, **kwargs) -> AssertionSet:
        return AssertionSet(**kwargs)

    def test_post_upgrade_packages_present_and_absent(self):
        post = dict(POST, packages={
            "bash": {"status": "ii", "version": "1"},
            "sl": {"status": "ii", "version": "1"},
        })
        results = checks.evaluate_post_upgrade_assertions(
            self._post(packages_present=["bash", "missing"],
                       packages_absent=["sl", "cowsay"]),
            pre=PRE, post=post, exec_fn=None)
        by_id = {entry.id: entry for entry in results}
        assert by_id["post_upgrade.packages_present[0]"].status == "pass"
        assert by_id["post_upgrade.packages_present[1]"].status == "fail"
        assert "NOT installed after the upgrade" \
            in by_id["post_upgrade.packages_present[1]"].detail
        assert by_id["post_upgrade.packages_absent[0]"].status == "fail"
        assert "still installed after the upgrade" \
            in by_id["post_upgrade.packages_absent[0]"].detail
        assert by_id["post_upgrade.packages_absent[1]"].status == "pass"

    def test_held_packages_count_as_installed(self):
        post = dict(POST, packages={
            "sl": {"status": "hi", "version": "1"},  # hold ok installed
        })
        results = checks.evaluate_post_upgrade_assertions(
            self._post(packages_present=["sl"]),
            pre=PRE, post=post, exec_fn=None)
        assert results[0].status == "pass"

    def test_essential_preserved_detects_removals(self):
        pre = dict(PRE, packages={
            "bash": {"status": "ii", "version": "1"},
            "my-tool": {"status": "ii", "version": "1"},
        }, essential=["bash"], manual=["my-tool"])
        post = dict(POST, packages={})  # both removed
        results = checks.evaluate_post_upgrade_assertions(
            self._post(essential_preserved=True),
            pre=pre, post=post, exec_fn=None)
        entry = results[0]
        assert entry.id == "post_upgrade.essential_preserved"
        assert entry.status == "fail"
        assert "essential: bash" in entry.detail
        assert "explicitly-installed: my-tool" in entry.detail

    def test_essential_preserved_passes_when_nothing_was_removed(self):
        pre = dict(PRE, packages={
            "bash": {"status": "ii", "version": "1"},
        }, essential=["bash"], manual=["bash"])
        post = dict(POST, packages={
            "bash": {"status": "ii", "version": "2"},  # upgraded, kept
        })
        results = checks.evaluate_post_upgrade_assertions(
            self._post(essential_preserved=True),
            pre=pre, post=post, exec_fn=None)
        assert results[0].status == "pass"

    def test_essential_preserved_disabled_is_skipped(self):
        results = checks.evaluate_post_upgrade_assertions(
            self._post(essential_preserved=False),
            pre=PRE, post=POST, exec_fn=None)
        assert results[0].status == "skipped"
        assert "disabled" in results[0].detail
        assert "assertions.post_upgrade.essential_preserved" \
            in results[0].detail

    def test_post_upgrade_entry_order_is_unchanged(self):
        # the recorded order matches the historical flat one:
        # packages_present, packages_absent, essential_preserved,
        # services_active, commands
        exec_fn = fake_exec({
            ("systemctl", "is-active", "ssh"):
                SimpleNamespace(exit_code=0, stdout="active\n", stderr=""),
            ("sh", "-c", "true"):
                SimpleNamespace(exit_code=0, stdout="", stderr=""),
        })
        results = checks.evaluate_post_upgrade_assertions(
            self._post(packages_present=["bash"], packages_absent=["sl"],
                       services_active=["ssh"],
                       commands=[CommandAssertion(run="true")]),
            pre=PRE, post=POST, exec_fn=exec_fn)
        assert [entry.id for entry in results] == [
            "post_upgrade.packages_present[0]",
            "post_upgrade.packages_absent[0]",
            "post_upgrade.essential_preserved",
            "post_upgrade.services_active[0]",
            "post_upgrade.commands[0]",
        ]

    def test_post_upgrade_services_active(self):
        exec_fn = fake_exec({
            ("systemctl", "is-active", "ssh"):
                SimpleNamespace(exit_code=0, stdout="active\n", stderr=""),
            ("systemctl", "is-active", "broken"):
                SimpleNamespace(exit_code=3, stdout="inactive\n", stderr=""),
        })
        results = checks.evaluate_post_upgrade_assertions(
            self._post(services_active=["ssh", "broken"]),
            pre=PRE, post=POST, exec_fn=exec_fn)
        by_id = {entry.id: entry for entry in results}
        assert by_id["post_upgrade.services_active[0]"].status == "pass"
        assert by_id["post_upgrade.services_active[1]"].status == "fail"
        assert "exited 3" in by_id["post_upgrade.services_active[1]"].detail

    def test_services_active_exec_failure_fails_the_assertion(self):
        def boom(argv):
            raise RuntimeError("container gone")

        results = checks.evaluate_post_upgrade_assertions(
            self._post(services_active=["ssh"]),
            pre=PRE, post=POST, exec_fn=boom)
        by_id = {entry.id: entry for entry in results}
        assert by_id["post_upgrade.services_active[0]"].status == "fail"
        assert "container gone" in \
            by_id["post_upgrade.services_active[0]"].detail

    def test_post_upgrade_commands_rc_and_stdout_contains(self):
        exec_fn = fake_exec({
            ("sh", "-c", "lsb_release -cs"):
                SimpleNamespace(exit_code=0, stdout="resolute\n", stderr=""),
            ("sh", "-c", "false"):
                SimpleNamespace(exit_code=1, stdout="", stderr=""),
            ("sh", "-c", "echo nope"):
                SimpleNamespace(exit_code=0, stdout="nope\n", stderr=""),
        })
        block = self._post(commands=[
            CommandAssertion(run="lsb_release -cs", expect_rc=0,
                             expect_stdout_contains="resolute"),
            CommandAssertion(run="false", expect_rc=0),
            CommandAssertion(run="echo nope", expect_rc=0,
                             expect_stdout_contains="resolute"),
        ])
        results = checks.evaluate_post_upgrade_assertions(
            block, pre=PRE, post=POST, exec_fn=exec_fn)
        by_id = {entry.id: entry for entry in results}
        assert by_id["post_upgrade.commands[0]"].status == "pass"
        assert by_id["post_upgrade.commands[1]"].status == "fail"
        assert "exit code 1, expected 0" \
            in by_id["post_upgrade.commands[1]"].detail
        assert by_id["post_upgrade.commands[2]"].status == "fail"
        assert "stdout does not contain 'resolute'" \
            in by_id["post_upgrade.commands[2]"].detail


class TestPreUpgradeAssertions:
    """``evaluate_pre_upgrade_assertions`` (spec E): the shared
    vocabulary against the collected pre-upgrade state — packages from
    the state file, services/commands live, every id prefixed
    ``pre_upgrade.`` — with no ``essential_preserved`` entry (it is
    post-upgrade-only)."""

    def test_packages_checked_against_the_pre_state(self):
        state = dict(PRE, packages={
            "bash": {"status": "ii", "version": "1"},
            "sl": {"status": "ii", "version": "1"},
        })
        results = checks.evaluate_pre_upgrade_assertions(
            AssertionSet(packages_present=["bash", "missing"],
                         packages_absent=["sl", "cowsay"]),
            state=state, exec_fn=None)
        by_id = {entry.id: entry for entry in results}
        assert by_id["pre_upgrade.packages_present[0]"].status == "pass"
        assert "'bash' is installed before the upgrade" \
            in by_id["pre_upgrade.packages_present[0]"].detail
        assert by_id["pre_upgrade.packages_present[1]"].status == "fail"
        assert "'missing' is NOT installed before the upgrade" \
            in by_id["pre_upgrade.packages_present[1]"].detail
        assert by_id["pre_upgrade.packages_absent[0]"].status == "fail"
        assert "'sl' is installed before the upgrade" \
            in by_id["pre_upgrade.packages_absent[0]"].detail
        assert by_id["pre_upgrade.packages_absent[1]"].status == "pass"
        assert "'cowsay' is absent before the upgrade" \
            in by_id["pre_upgrade.packages_absent[1]"].detail

    def test_held_packages_count_as_installed(self):
        state = dict(PRE, packages={
            "sl": {"status": "hi", "version": "1"},  # hold ok installed
        })
        results = checks.evaluate_pre_upgrade_assertions(
            AssertionSet(packages_present=["sl"]),
            state=state, exec_fn=None)
        assert results[0].status == "pass"

    def test_services_active_and_commands_run_live(self):
        exec_fn = fake_exec({
            ("systemctl", "is-active", "ssh"):
                SimpleNamespace(exit_code=0, stdout="active\n", stderr=""),
            ("systemctl", "is-active", "broken"):
                SimpleNamespace(exit_code=3, stdout="inactive\n", stderr=""),
            ("sh", "-c", "test -f /etc/foo"):
                SimpleNamespace(exit_code=0, stdout="", stderr=""),
            ("sh", "-c", "false"):
                SimpleNamespace(exit_code=1, stdout="", stderr=""),
        })
        results = checks.evaluate_pre_upgrade_assertions(
            AssertionSet(services_active=["ssh", "broken"],
                         commands=[CommandAssertion(run="test -f /etc/foo"),
                                   CommandAssertion(run="false")]),
            state=PRE, exec_fn=exec_fn)
        by_id = {entry.id: entry for entry in results}
        assert by_id["pre_upgrade.services_active[0]"].status == "pass"
        assert by_id["pre_upgrade.services_active[1]"].status == "fail"
        assert by_id["pre_upgrade.commands[0]"].status == "pass"
        assert by_id["pre_upgrade.commands[1]"].status == "fail"
        assert "exit code 1, expected 0" \
            in by_id["pre_upgrade.commands[1]"].detail

    def test_live_command_failure_fails_its_assertion(self):
        def boom(argv):
            raise RuntimeError("container gone")

        results = checks.evaluate_pre_upgrade_assertions(
            AssertionSet(commands=[CommandAssertion(run="true")]),
            state=PRE, exec_fn=boom)
        assert results[0].id == "pre_upgrade.commands[0]"
        assert results[0].status == "fail"
        assert "could not run 'true'" in results[0].detail

    def test_empty_block_yields_no_entries(self):
        results = checks.evaluate_pre_upgrade_assertions(
            AssertionSet(), state=PRE, exec_fn=None)
        assert results == []


# ---------------------------------------------------------------------------
# Driver: run_checks + verdict combination
# ---------------------------------------------------------------------------


def minimal_manifest(**assertion_kwargs) -> Manifest:
    manifest = Manifest()
    manifest.image = "ubuntu:24.04"
    manifest.upgrade.upgrader = "published"
    manifest.upgrade.kind = "lts"
    manifest.assertions = AssertionsBlock(**assertion_kwargs)
    return manifest


class TestRunChecksDriver:
    def test_all_nine_checks_in_the_fixed_order(self):
        manifest = minimal_manifest()
        checks_list, assertions = checks.run_checks(
            manifest, pre=PRE, post=POST,
            run_state={"phases": phases(reboot_baseline="done",
                                        reboot_post_upgrade="done"),
                       "health_probe": {"status": "pass", "detail": "up"}},
            audit=SimpleNamespace(exit_code=0, stdout=""),
            upgradable=NO_PENDING_UPGRADES,
            holds=NO_HOLDS,
            main_log_text=MAIN_LOG, exec_fn=None)
        assert [entry.id for entry in checks_list] == list(CHECK_IDS)
        assert all(entry.status == "pass" for entry in checks_list)
        # only the default essential_preserved assertion is configured
        assert [entry.id for entry in assertions] == \
            ["post_upgrade.essential_preserved"]
        assert assertions[0].status == "pass"

    def test_disabled_checks_are_skipped_not_omitted(self):
        manifest = minimal_manifest()
        manifest.checks.enabled = ["release_changed", "health_probe"]
        checks_list, _ = checks.run_checks(
            manifest, pre=PRE, post=POST,
            run_state={"phases": [], "health_probe": None},
            audit=SimpleNamespace(exit_code=0, stdout=""),
            upgradable=NO_PENDING_UPGRADES,
            holds=NO_HOLDS,
            main_log_text=MAIN_LOG, exec_fn=None)
        statuses = {entry.id: entry.status for entry in checks_list}
        assert statuses["release_changed"] == "pass"
        assert statuses["health_probe"] == "fail"
        assert sum(1 for s in statuses.values() if s == "skipped") == 7
        # the skip reason names the selector the manifest used
        skipped = [entry for entry in checks_list
                   if entry.status == "skipped"]
        assert {entry.detail for entry in skipped} == \
            {"not enabled (checks.enabled)"}

    def test_excluded_checks_resolve_to_all_minus_the_excluded_ids(self):
        manifest = minimal_manifest()
        manifest.checks.exclude = ["reboots_ok", "health_probe"]
        assert checks.enabled_checks(manifest) == [
            check_id for check_id in CHECK_IDS
            if check_id not in ("reboots_ok", "health_probe")
        ]

    def test_excluded_checks_are_skipped_with_the_excluded_reason(self):
        manifest = minimal_manifest()
        manifest.checks.exclude = ["health_probe", "reboots_ok"]
        checks_list, _ = checks.run_checks(
            manifest, pre=PRE, post=POST,
            run_state={"phases": [], "health_probe": None},
            audit=SimpleNamespace(exit_code=0, stdout=""),
            upgradable=NO_PENDING_UPGRADES,
            holds=NO_HOLDS,
            main_log_text=MAIN_LOG, exec_fn=None)
        by_id = {entry.id: entry for entry in checks_list}
        for check_id in ("health_probe", "reboots_ok"):
            assert by_id[check_id].status == "skipped"
            assert by_id[check_id].detail == "excluded (checks.exclude)"
        others = [entry for entry in checks_list
                  if entry.id not in ("health_probe", "reboots_ok")]
        assert all(entry.status == "pass" for entry in others)

    def test_run_checks_reads_expected_target_and_strict(self):
        manifest = minimal_manifest(expected_target="plucky")
        checks_list, _ = checks.run_checks(
            manifest, pre=PRE, post=POST, run_state={},
            audit=SimpleNamespace(exit_code=0, stdout=""),
            upgradable=NO_PENDING_UPGRADES,
            holds=NO_HOLDS,
            main_log_text=MAIN_LOG, exec_fn=None)
        assert checks_list[0].status == "warn"  # non-strict mismatch
        manifest.assertions.strict = True
        checks_list, _ = checks.run_checks(
            manifest, pre=PRE, post=POST, run_state={},
            audit=SimpleNamespace(exit_code=0, stdout=""),
            upgradable=NO_PENDING_UPGRADES,
            holds=NO_HOLDS,
            main_log_text=MAIN_LOG, exec_fn=None)
        assert checks_list[0].status == "fail"


class TestVerdictCombination:
    def test_pass_only_when_nothing_failed(self):
        ok = {"id": "x", "status": "pass", "detail": ""}
        warn = {"id": "y", "status": "warn", "detail": ""}
        skipped = {"id": "z", "status": "skipped", "detail": ""}
        assert checks.verdict_from([ok, warn, skipped], [ok]) == "pass"

    def test_failing_check_fails(self):
        ok = {"id": "x", "status": "pass", "detail": ""}
        bad = {"id": "y", "status": "fail", "detail": ""}
        assert checks.verdict_from([ok, bad], []) == "fail"

    def test_failing_assertion_fails(self):
        bad = {"id": "commands[0]", "status": "fail", "detail": ""}
        assert checks.verdict_from([], [bad]) == "fail"

    def test_dataclasses_and_dicts_are_both_accepted(self):
        entry = checks.CheckResult("release_changed", "fail", "boom")
        assert checks.verdict_from([entry], []) == "fail"
        ok = checks.CheckResult("release_changed", "pass", "fine")
        assert checks.verdict_from([{"status": "pass"}], [ok]) == "pass"

    def test_missing_status_fails_loudly(self):
        # Increment 7 review: a corrupted check record (no status at
        # all) must fail the verdict, never slip through as non-fail.
        assert checks.verdict_from([{"id": "x", "detail": ""}], []) == "fail"
        assert checks.verdict_from([], [{"id": "y"}]) == "fail"

    def test_unknown_status_fails_loudly(self):
        corrupt = {"id": "x", "status": "bogus", "detail": ""}
        assert checks.verdict_from([corrupt], []) == "fail"
        assert checks.verdict_from([SimpleNamespace()], []) == "fail"
