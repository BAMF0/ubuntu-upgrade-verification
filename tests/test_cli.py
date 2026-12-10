"""Tests for CLI parsing: verbs, flags, exit codes and `run --dry-run` (no LXD)."""

import importlib.util
import sys
from pathlib import Path

import pytest

from upgrade_verify import cli, config
from tests import fake_lxd
from tests.conftest import MINIMAL_MANIFEST_YAML, write_manifest

VERBS = ["run", "status", "restore", "compare", "clean"]
GLOBAL_FLAGS = ["--dir", "--manifest", "--pool"]
#: Verbs that are still not-implemented stubs (clean landed in inc. 3).
STUB_VERBS = ["run", "status", "restore", "compare"]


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
    @pytest.mark.parametrize("verb", STUB_VERBS)
    def test_stub_verbs_exit_two(self, verb, capsys):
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

    def test_lxd_wrapper_module_exists_and_is_importable(self):
        # Increment 3: the pylxd wrapper exists; the dry-run path still
        # never imports it (see test_dry_run_makes_no_lxd_imports).
        assert importlib.util.find_spec("upgrade_verify.lxd") is not None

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


class TestCleanVerb:
    """Unit tests for the scaffolding clean (fake LXD, never a socket)."""

    def _fake_connect(self, monkeypatch, tmp_path, tool_client, host):
        """Route lxd.connect() to fakes: project-scoped -> tool, no
        project -> the default-project view of the host. Tool config
        lookups (config.toml) are pointed at an empty temp dir so the
        tests never read the user's real ~/.config."""
        from upgrade_verify import lxd

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

        def connect(endpoint=None, project=None):
            return host if project is None else tool_client

        monkeypatch.setattr(lxd, "connect", connect)

    def test_clean_reports_and_removes_the_project(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        # manifest_dir's manifest declares lxd.project: uv-tests
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        scratch = tool.add_instance("scratch-1", status="Running")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(manifest_dir)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning LXD project 'uv-tests'" in out
        assert "- scratch-1 (Running)" in out
        # the running instance was stopped, then deleted with the project
        assert ("stop", 30, True, True) in scratch.calls
        assert ("delete", True) in scratch.calls
        assert tool.instances_map == {}
        assert "uv-tests" not in tool.projects.projects
        assert "project 'uv-tests' deleted." in out

    def test_clean_is_idempotent_when_the_project_is_absent(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(manifest_dir)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning LXD project 'uv-tests'" in out
        assert "project is absent — nothing to clean." in out

    def test_clean_without_manifest_uses_the_default_project(
        self, tmp_path, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="upgrade-verifications")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning LXD project 'upgrade-verifications'" in out
        assert "no manifest found" in out

    def test_clean_force_skips_instance_deletion(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        scratch = tool.add_instance("scratch-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--force", "--dir", str(manifest_dir)]) \
            == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "force-deleting project 'uv-tests'" in out
        assert tool.force_deletes == [("uv-tests", {"force": 1})]
        # the raw force path never stopped/deleted instances itself
        assert ("delete", True) not in scratch.calls

    def test_clean_pool_labels_reflect_true_provenance(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.setenv(config.POOL_ENV_VAR, "from-env")
        assert cli.main(["clean", "--dir", str(manifest_dir)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD pool: from-env " \
               "(from $UPV_POOL environment variable)" in out

    def test_clean_host_default_pool_provenance(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.delenv(config.POOL_ENV_VAR, raising=False)
        assert cli.main(["clean", "--dir", str(manifest_dir)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD pool: default (from host default" in out

    def test_clean_lxd_errors_exit_two(
        self, manifest_dir, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        def connect(endpoint=None, project=None):
            raise lxd.LxdError("cannot connect to LXD at /nope: boom")

        monkeypatch.setattr(lxd, "connect", connect)
        assert cli.main(["clean", "--dir", str(manifest_dir)]) == cli.EXIT_ERROR
        assert "cannot connect to LXD" in capsys.readouterr().err

    def test_clean_invalid_manifest_exits_two(
        self, tmp_path, capsys, monkeypatch
    ):
        write_manifest(tmp_path, 'image: "ubuntu:24.04"\nupgrade: {}\n')
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        assert "invalid manifest" in capsys.readouterr().err
