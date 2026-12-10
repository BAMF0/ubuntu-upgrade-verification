"""Tests for CLI parsing: verbs, flags, exit codes and `run --dry-run` (no LXD)."""

import importlib.util
import sys
from pathlib import Path

import pytest

from upgrade_verify import cli
from tests.conftest import MINIMAL_MANIFEST_YAML, write_manifest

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

    def test_run_only_flags_defaults(self):
        args = cli.build_parser().parse_args(["run"])
        assert args.project is None
        assert args.arg == []

    def test_project_and_repeatable_arg(self):
        args = cli.build_parser().parse_args(
            ["run", "--project", "p1", "--arg", "first", "--arg=--second"]
        )
        assert args.project == "p1"
        assert args.arg == ["first", "--second"]

    def test_arg_rejects_bare_dash_values_like_argparse_does(self):
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["run", "--arg", "--second"])

    def test_arg_default_not_shared_between_parses(self):
        first = cli.build_parser().parse_args(["run", "--arg", "a"])
        second = cli.build_parser().parse_args(["run"])
        assert first.arg == ["a"]
        assert second.arg == []

    def test_project_is_run_only(self):
        args = cli.build_parser().parse_args(["status"])
        assert not hasattr(args, "project")
        assert not hasattr(args, "arg")


class TestRunDryRun:
    def test_valid_manifest_prints_plan_and_exits_zero(
        self, manifest_dir, capsys, monkeypatch
    ):
        # Guard: any attempt to import pylxd during the dry run would fail.
        monkeypatch.setitem(sys.modules, "pylxd", None)
        assert cli.main(["run", "--dry-run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "== upgrade-verify dry run — resolved plan ==" in out
        assert "LXD project:   uv-tests" in out
        assert "image:         ubuntu:24.04 (base release 24.04, codename noble)" in out
        assert "command:         do-release-upgrade -f DistUpgradeViewNonInteractive" in out
        assert "planned phases:" in out
        assert "dry run complete — no LXD resources were touched." in out
        assert sys.modules.get("pylxd") is None

    def test_dry_run_makes_no_lxd_imports(self, manifest_dir, monkeypatch):
        monkeypatch.setitem(sys.modules, "pylxd", None)
        monkeypatch.setitem(sys.modules, "upgrade_verify.lxd", None)
        assert cli.main(["run", "--dry-run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS

    def test_lxd_wrapper_module_does_not_exist_yet(self):
        assert importlib.util.find_spec("upgrade_verify.lxd") is None

    def test_dry_run_honours_project_and_arg_overrides(
        self, manifest_dir, capsys
    ):
        assert cli.main(
            ["run", "--dry-run", "--dir", str(manifest_dir),
             "--project", "ovr", "--arg=--extra"]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD project:   ovr" in out
        assert "command:         do-release-upgrade -f " \
               "DistUpgradeViewNonInteractive --allow-third-party --extra" in out

    def test_dry_run_local_manifest_shows_from_to(
        self, local_manifest_dir, capsys
    ):
        assert cli.main(
            ["run", "--dry-run", "--dir", str(local_manifest_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "DistUpgrade.cfg: From=[noble, oracular, plucky, questing]  To=resolute" in out
        assert "cwd:             /subject/data" in out

    def test_invalid_manifest_exits_two_with_precise_errors(
        self, tmp_path, capsys
    ):
        write_manifest(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: devel\n'
            "  upgrader: proposed\n",
        )
        assert cli.main(["run", "--dry-run", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade-verify: invalid manifest:" in err
        assert "upgrade.kind: 'devel' is invalid with upgrader 'proposed'" in err

    def test_missing_manifest_exits_two(self, tmp_path, capsys):
        assert cli.main(["run", "--dry-run", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        assert "manifest not found" in capsys.readouterr().err

    def test_manifest_flag_selects_the_file(self, tmp_path, capsys):
        other = tmp_path / "other"
        other.mkdir()
        write_manifest(other, MINIMAL_MANIFEST_YAML, name="mine.yaml")
        write_manifest(tmp_path, "image: broken\n")  # would-be default
        assert cli.main(
            ["run", "--dry-run", "--dir", str(tmp_path),
             "--manifest", str(other / "mine.yaml")]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD project:   upgrade-verifications" in out

    def test_run_without_dry_run_is_still_a_stub(self, capsys):
        assert cli.main(["run"]) == cli.EXIT_ERROR
        assert "not implemented" in capsys.readouterr().err
