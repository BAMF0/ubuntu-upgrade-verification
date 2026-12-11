"""Unit tests for the main.log incremental parser (logparse.py)."""

from __future__ import annotations

from pathlib import Path

from upgrade_verify import logparse
from tests.conftest import FIXTURES

MAIN_LOG = (FIXTURES / "main.log").read_text(encoding="utf-8")
MAIN_FAILURE_LOG = (FIXTURES / "main-failure.log").read_text(encoding="utf-8")


class TestSubStepMapping:
    """The marker→sub-step mapping (proposal §2.4), against the fixture
    main.log captures (real format: asctime LEVEL message)."""

    def test_fixture_maps_to_the_expected_sub_step_sequence(self):
        steps = logparse.parse_substeps(MAIN_LOG)
        assert [(s.step_id, s.msg) for s in steps] == [
            ("started", "release-upgrader started"),
            ("frontend", "frontend confirmed: DistUpgradeViewNonInteractive"),
            ("from_to", "upgrading from noble to resolute"),
            ("open_cache", "analyzing the system (apt cache opened)"),
            ("rewrite_sources", "rewriting apt sources"),
            ("calculate", "calculating changes"),
            ("fetch", "fetching packages (retrying after a download error)"),
            ("commit", "installing upgrades (commit returned True)"),
            ("cleanup", "cleaning up (obsolete packages checked)"),
            ("cleanup", "cleaning up (obsolete: libfoo1)"),
        ]

    def test_fixture_log_line_counts(self):
        # the fixture exercises exactly the mapped lines plus a few
        # unmatched ones — one sub-step per mapped line
        assert len(logparse.parse_substeps(MAIN_LOG)) == 10

    def test_every_rule_matches_its_canonical_marker(self):
        # each rule's own canonical line (as written by the upgrader's
        # source) produces its sub-step id
        canonical = {
            "started": "2026-01-01 10:00:00,000 INFO release-upgrader "
                       "version '1:26.04.1' started",
            "frontend": "2026-01-01 10:00:00,000 DEBUG Using "
                        "'DistUpgradeViewNonInteractive' view",
            "from_to": "2026-01-01 10:00:00,000 DEBUG Upgrading from "
                       "noble to resolute",
            "open_cache": "2026-01-01 10:00:00,000 DEBUG openCache()",
            "rewrite_sources": "2026-01-01 10:00:00,000 DEBUG "
                               "updateDeb822Sources()",
            "calculate": "2026-01-01 10:00:00,000 DEBUG About to apply "
                         "the following changes",
            "fetch": "2026-01-01 10:00:00,000 INFO creating snapshot "
                     "'dist-upgrade' (success=True)",
            "commit": "2026-01-01 10:00:00,000 DEBUG cache.commit() "
                      "returned True",
            "cleanup": "2026-01-01 10:00:00,000 DEBUG Finish checking for "
                       "obsolete pkgs",
            "aborted": "2026-01-01 10:00:00,000 DEBUG abort called",
        }
        for step_id, line in canonical.items():
            step = logparse.parse_line(line)
            assert step is not None and step.step_id == step_id, line

    def test_close_variant_open_cache_line_does_not_match(self):
        # "/openCache(), new cache size N" must not read as a new
        # openCache() marker
        step = logparse.parse_line(
            "2026-01-01 10:00:00,000 DEBUG /openCache(), new cache size 5")
        assert step is None

    def test_fetch_give_up_marker(self):
        step = logparse.parse_line(
            "2026-01-01 10:00:00,000 ERROR giving up on fetching after "
            "maximum retries")
        assert step is not None and step.step_id == "fetch"
        assert "gave up" in step.msg

    def test_unrelated_lines_produce_nothing(self):
        for line in ("", "random text without markers",
                     "2026-01-01 10:00:00,000 DEBUG lp:some-package"):
            assert logparse.parse_line(line) is None

    def test_abort_marker_maps_to_aborted(self):
        steps = logparse.parse_substeps(MAIN_FAILURE_LOG)
        assert steps[-1].step_id == "aborted"


class TestErrorExtraction:
    """extract_error_lines — verification check #6's input."""

    def test_extracts_error_and_critical_lines_verbatim(self):
        errors = logparse.extract_error_lines(MAIN_FAILURE_LOG)
        assert errors == [
            "2026-12-11 09:30:07,530 ERROR failed to calculate the upgrade",
            "2026-12-11 09:30:08,740 CRITICAL unresolvable internal "
            "error: boom",
        ]

    def test_clean_log_has_no_errors(self):
        assert logparse.extract_error_lines(MAIN_LOG) == []

    def test_requires_a_timestamped_level_field(self):
        # a bare "ERROR ..." without the log's timestamp prefix does not
        # count (avoids matching message text that quotes the word)
        text = "ERROR something mentioned in passing\n"
        assert logparse.extract_error_lines(text) == []


class TestIncrementalParser:
    def test_chunks_split_mid_line_still_yield_the_sub_step(self):
        parser = logparse.IncrementalParser()
        line = ("2026-01-01 10:00:00,000 DEBUG Using "
                "'DistUpgradeViewNonInteractive' view\n")
        cut = line.index("Dist")
        assert parser.feed(line[:cut]) == []
        steps = parser.feed(line[cut:])
        assert [s.step_id for s in steps] == ["frontend"]

    def test_feed_returns_sub_steps_in_order_across_chunks(self):
        parser = logparse.IncrementalParser()
        first = parser.feed(
            "2026-01-01 10:00:00,000 INFO release-upgrader version "
            "'1' started\n")
        second = parser.feed(
            "2026-01-01 10:00:01,000 DEBUG openCache()\n")
        assert [s.step_id for s in first] == ["started"]
        assert [s.step_id for s in second] == ["open_cache"]

    def test_flush_emits_a_final_line_without_trailing_newline(self):
        parser = logparse.IncrementalParser()
        assert parser.feed("2026-01-01 10:00:00,000 DEBUG abort called") == []
        assert [s.step_id for s in parser.flush()] == ["aborted"]
        assert parser.flush() == []  # buffer consumed

    def test_flush_on_empty_buffer(self):
        parser = logparse.IncrementalParser()
        assert parser.feed("") == []
        assert parser.flush() == []

    def test_reset_forgets_buffered_partial_lines(self):
        parser = logparse.IncrementalParser()
        parser.feed("2026-01-01 10:00:00,000 DEBUG abort")
        parser.reset()
        parser.feed(" called\n")  # would have completed 'abort called'
        assert parser.flush() == []


def test_intended_target_reads_the_last_upgrading_marker():
    """Check #1's reference: the target the upgrader intended, from the
    final attempt's archived main.log."""
    log = ("2026-12-11 09:00:01,401 DEBUG Upgrading from noble to "
           "resolute\n")
    assert logparse.intended_target(log) == "resolute"
    assert logparse.intended_target("no marker here\n") is None
    assert logparse.intended_target("") is None
    # the LAST marker wins (a re-run inside one log)
    twice = log + ("2026-12-11 09:10:01,401 DEBUG Upgrading from noble "
                   "to plucky\n")
    assert logparse.intended_target(twice) == "plucky"


def test_fixture_files_exist():
    for name in ("main.log", "main-failure.log"):
        assert (Path(FIXTURES) / name).is_file()
