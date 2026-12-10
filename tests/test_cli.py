"""Tests for CLI parsing: verbs, flags and exit codes (no LXD)."""

import pytest

from upgrade_verify import cli

VERBS = ["run", "status", "restore", "compare", "clean"]
GLOBAL_FLAGS = ["--dir", "--manifest", "--pool"]


class TestHelp:
    def test_help_exits_zero_and_lists_verbs_and_global_flags(self, capsys):
        assert cli.main(["--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        for verb in VERBS:
            assert verb in out
        for flag in GLOBAL_FLAGS:
            assert flag in out

    @pytest.mark.parametrize("verb", VERBS)
    def test_verb_help_exits_zero_and_lists_global_flags(self, verb, capsys):
        assert cli.main([verb, "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        for flag in GLOBAL_FLAGS:
            assert flag in out

    def test_run_help_lists_dry_run(self, capsys):
        assert cli.main(["run", "--help"]) == cli.EXIT_PASS
        assert "--dry-run" in capsys.readouterr().out


class TestExitCodes:
    @pytest.mark.parametrize("verb", VERBS)
    def test_verbs_are_stubs_exiting_two(self, verb, capsys):
        assert cli.main([verb]) == cli.EXIT_ERROR
        assert "not implemented" in capsys.readouterr().err

    def test_missing_verb_is_usage_error(self, capsys):
        assert cli.main([]) == cli.EXIT_ERROR
        assert "required" in capsys.readouterr().err

    def test_unknown_verb_is_usage_error(self, capsys):
        assert cli.main(["explode"]) == cli.EXIT_ERROR
        assert "invalid choice" in capsys.readouterr().err

    def test_unknown_flag_is_usage_error(self, capsys):
        assert cli.main(["run", "--bogus"]) == cli.EXIT_ERROR


class TestParsing:
    def test_global_flags_before_verb(self):
        args = cli.build_parser().parse_args(
            [
                "--dir", "/tmp/t",
                "--manifest", "/tmp/t/upgrade-test.yaml",
                "--pool", "zfs-pool",
                "run",
                "--dry-run",
            ]
        )
        assert args.verb == "run"
        assert args.dir == "/tmp/t"
        assert args.manifest == "/tmp/t/upgrade-test.yaml"
        assert args.pool == "zfs-pool"
        assert args.dry_run is True

    def test_global_flags_after_verb(self):
        args = cli.build_parser().parse_args(
            ["status", "--dir", "/tmp/t", "--pool", "zfs-pool"]
        )
        assert args.verb == "status"
        assert args.dir == "/tmp/t"
        assert args.pool == "zfs-pool"
        assert args.manifest is None

    def test_flag_after_verb_wins(self):
        args = cli.build_parser().parse_args(
            ["--pool", "before", "run", "--pool", "after"]
        )
        assert args.pool == "after"

    def test_defaults(self):
        args = cli.build_parser().parse_args(["run"])
        assert args.verb == "run"
        assert args.dir is None
        assert args.manifest is None
        assert args.pool is None
        assert args.dry_run is False

    def test_dry_run_is_run_only(self):
        args = cli.build_parser().parse_args(["status"])
        assert not hasattr(args, "dry_run")
