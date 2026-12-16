"""Tests for CLI parsing: verbs, flags, exit codes, run and status (no real LXD)."""

import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from upgrade_verify import __version__, cli, config
from tests import fake_lxd
from tests.conftest import (
    FIXTURES,
    MINIMAL_MANIFEST_YAML,
    collector_output,
    holds_output,
    upgradable_output,
    write_manifest,
)

VERBS = ["run", "status", "restore", "compare", "report", "stop", "clean"]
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

    def test_status_help_lists_watch_and_run_argument(self, capsys):
        assert cli.main(["status", "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "--watch" in out
        assert "RUN" in out

    def test_restore_help_lists_the_snapshot_selector_and_run_argument(
        self, capsys
    ):
        assert cli.main(["restore", "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "{pre,post}" in out
        assert "RUN" in out

    def test_clean_help_lists_all_force_dry_run_and_run_argument(self, capsys):
        assert cli.main(["clean", "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        for flag in ("--all", "--force", "--dry-run"):
            assert flag in out
        assert "RUN" in out

    def test_stop_help_lists_wait_the_run_argument_and_the_follow_ups(
        self, capsys
    ):
        assert cli.main(["stop", "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "--wait" in out
        assert "RUN" in out
        # the spec-pinned help: the verdict, the kept resources, the
        # follow-ups and the in-guest subject caveat
        assert "'stopped' (exit 1)" in out
        assert "restore pre" in out
        assert "clean [RUN]" in out
        assert "may keep running" in out

    # -- --version / the global options group / the new flags ----------

    def test_version_flag_prints_the_version_and_exits_zero(self, capsys):
        assert cli.main(["--version"]) == cli.EXIT_PASS
        assert capsys.readouterr().out == f"upgrade-verify {__version__}\n"

    def test_version_is_main_parser_only(self, capsys):
        # the subparsers deliberately do not repeat --version
        assert cli.main(["run", "--version"]) == cli.EXIT_ERROR

    def test_main_help_lists_the_version_string(self, capsys):
        assert cli.main(["--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "--version" in out
        assert __version__ in out

    def test_main_help_keeps_the_examples_epilog(self, capsys):
        assert cli.main(["--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "Examples:" in out
        assert "upgrade-verify run --dry-run" in out
        assert "upgrade-verify status --watch" in out
        assert "Exit codes: 0 pass, 1 fail, 2 tool/usage error." in out

    @pytest.mark.parametrize("argv", [["--help"], ["run", "--help"]])
    def test_global_flags_are_grouped_under_global_options(self, argv,
                                                            capsys):
        assert cli.main(argv) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "global options:" in out
        # every global flag (old and new) renders in that group, not in
        # the default one
        section = out.split("global options:", 1)[1]
        for flag in GLOBAL_FLAGS + ["--quiet", "--verbose"]:
            assert flag in section

    def test_quiet_and_verbose_are_listed_in_help(self, capsys):
        for argv in (["--help"], ["run", "--help"], ["status", "--help"]):
            assert cli.main(argv) == cli.EXIT_PASS
            out = capsys.readouterr().out
            assert "--quiet" in out
            assert "--verbose" in out


class TestExitCodes:
    def test_missing_verb_is_usage_error(self, capsys):
        assert cli.main([]) == cli.EXIT_ERROR
        assert "required" in capsys.readouterr().err

    def test_unknown_verb_is_usage_error(self, capsys):
        assert cli.main(["explode"]) == cli.EXIT_ERROR
        assert "invalid choice" in capsys.readouterr().err

    def test_unknown_flag_is_usage_error(self, capsys):
        assert cli.main(["run", "--bogus"]) == cli.EXIT_ERROR

    def test_restore_requires_the_snapshot_selector(self, capsys):
        assert cli.main(["restore"]) == cli.EXIT_ERROR
        assert "required" in capsys.readouterr().err

    def test_restore_rejects_an_unknown_selector(self, capsys):
        assert cli.main(["restore", "sideways"]) == cli.EXIT_ERROR
        assert "invalid choice" in capsys.readouterr().err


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

    # -- --quiet / --verbose ---------------------------------------------

    def test_quiet_and_verbose_default_false(self):
        args = cli.build_parser().parse_args(["status"])
        assert args.quiet is False
        assert args.verbose is False

    def test_quiet_and_verbose_are_accepted_before_and_after_the_verb(self):
        args = cli.build_parser().parse_args(["--quiet", "status"])
        assert args.quiet is True
        assert args.verbose is False
        args = cli.build_parser().parse_args(["status", "--verbose"])
        assert args.verbose is True
        assert args.quiet is False
        # one before and one after the verb still add up
        args = cli.build_parser().parse_args(["--verbose", "run", "--quiet"])
        assert args.quiet is True
        assert args.verbose is True

    def test_quiet_and_verbose_cannot_be_combined(self, capsys):
        assert cli.main(["--quiet", "--verbose", "status"]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade-verify: --quiet and --verbose cannot be combined" \
            in err
        # after the verb just the same
        assert cli.main(["status", "--quiet", "--verbose"]) == cli.EXIT_ERROR
        assert "--quiet and --verbose cannot be combined" \
            in capsys.readouterr().err

    # -- restore --run: the flag form of the positional RUN ---------------

    def test_restore_run_flag_parses(self):
        args = cli.build_parser().parse_args(
            ["restore", "pre", "--run", "noble-lts"]
        )
        assert args.which == "pre"
        assert args.run is None       # the positional was not given
        assert args.run_flag == "noble-lts"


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

    def test_unsafe_flavor_exits_two_before_any_run(
        self, tmp_path, capsys, monkeypatch
    ):
        # Feature B: a path-unsafe flavor id is rejected at manifest
        # load — the real-run path exits 2 before any LXD import and
        # before any run directory is created.
        monkeypatch.setitem(sys.modules, "pylxd", None)
        write_manifest(tmp_path, MINIMAL_MANIFEST_YAML + 'flavor: "a/b"\n')
        assert cli.main(["run", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade-verify: invalid manifest:" in err
        assert "flavor: 'a/b' cannot be used in a run directory name" in err
        assert not (tmp_path / "runs").exists()
        assert sys.modules.get("pylxd") is None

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

    def test_run_without_dry_run_and_without_manifest_exits_two(
        self, tmp_path, capsys, monkeypatch
    ):
        # A missing manifest fails fast before any LXD connection: the
        # pylxd import guard proves the real-run path never got there.
        monkeypatch.setitem(sys.modules, "pylxd", None)
        assert cli.main(["run", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        assert "manifest not found" in capsys.readouterr().err
        assert sys.modules.get("pylxd") is None


class TestCleanVerb:
    """Unit tests for the complete clean (fake LXD, never a socket).

    Increment 8: bare ``clean`` is run-scoped (default: the newest
    run), ``--all``/``--force`` tear the whole tool project down, and
    ``--dry-run`` lists without removing.
    """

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

    def _cleanable_run(self, testing_dir, name="noble-lts-2026-12-11T09-45-00",
                       *, project="uv-tests", instance="uv-run01"):
        """A finished run whose state records a container + snapshots."""
        from upgrade_verify import state as run_state

        run_dir = testing_dir / "runs" / name
        run_dir.mkdir(parents=True)
        run_state.write_state(run_dir, {
            "schema_version": 1,
            "run_id": name,
            "project": project,
            "pool": "workshop",
            "instance": instance,
            "started_at": "2026-12-11T09:45:13+00:00",
            "finished_at": "2026-12-11T09:59:00+00:00",
            "current_phase": "verdict",
            "phases": [],
            "verdict": "pass",
            "snapshots": {
                "pre": {"name": "pre-upgrade",
                        "created_at": "2026-12-11T09:50:00+00:00"},
                "post": {"name": "post-upgrade",
                         "created_at": "2026-12-11T09:55:00+00:00"},
            },
        })
        return run_dir

    def _run_container(self, tool, name="uv-run01", *, running=True,
                       snapshots=("pre-upgrade", "post-upgrade")):
        instance = tool.add_instance(
            name, status="Running" if running else "Stopped")
        instance.snapshot_names = list(snapshots)
        return instance

    # -- project scope: --all / --force ---------------------------------

    def test_clean_all_reports_and_removes_the_project(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        # manifest_dir's manifest declares lxd.project: uv-tests
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        scratch = tool.add_instance("scratch-1", status="Running")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning LXD project 'uv-tests'" in out
        assert "- container 'scratch-1' (Running)" in out
        # the running instance was stopped, then deleted with the project
        assert ("stop", 30, True, True) in scratch.calls
        assert ("delete", True) in scratch.calls
        assert tool.instances_map == {}
        assert "uv-tests" not in tool.projects.projects
        assert "project 'uv-tests' deleted." in out

    def test_clean_all_is_idempotent_when_the_project_is_absent(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning LXD project 'uv-tests'" in out
        assert "project is absent — nothing to clean." in out

    def test_clean_all_without_manifest_uses_the_default_project(
        self, tmp_path, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="upgrade-verifications")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--all", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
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

    def test_clean_all_dry_run_changes_nothing(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        scratch = self._run_container(tool, "scratch-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--dry-run", "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "would remove (1):" in out
        assert "- container 'scratch-1' (Running) with snapshots: " \
            "pre-upgrade, post-upgrade" in out
        assert "dry run — nothing is removed." in out
        assert "would be deleted afterwards" in out
        # nothing was actually removed
        assert tool.instances_map == {"scratch-1": scratch}
        assert "uv-tests" in tool.projects.projects
        assert scratch.calls == [("state",)]  # only the status read

    def test_clean_force_dry_run_lists_the_force_deletion(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._run_container(tool, "scratch-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--force", "--dry-run", "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "would be force-deleted" in out
        assert tool.force_deletes == []
        assert tool.instances_map

    def test_clean_pool_labels_reflect_true_provenance(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.setenv(config.POOL_ENV_VAR, "from-env")
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD pool: from-env " \
               "(from $UPV_POOL environment variable)" in out

    def test_clean_pool_line_needs_no_project_absence_prefix(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        # increment 3 review follow-up: the pool provenance line is
        # printed with the resources that exist — not when the project
        # is absent
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.setenv(config.POOL_ENV_VAR, "from-env")
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD pool" not in out

    def test_clean_host_default_pool_provenance(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.delenv(config.POOL_ENV_VAR, raising=False)
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "LXD pool: default (from host default" in out

    def test_clean_lxd_errors_exit_two(
        self, manifest_dir, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        def connect(endpoint=None, project=None):
            raise lxd.LxdError("cannot connect to LXD at /nope: boom")

        monkeypatch.setattr(lxd, "connect", connect)
        assert cli.main(["clean", "--all", "--dir", str(manifest_dir)]) == \
            cli.EXIT_ERROR
        assert "cannot connect to LXD" in capsys.readouterr().err

    def test_clean_invalid_manifest_exits_two(
        self, tmp_path, capsys, monkeypatch
    ):
        write_manifest(tmp_path, 'image: "ubuntu:24.04"\nupgrade: {}\n')
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--all", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        assert "invalid manifest" in capsys.readouterr().err

    # -- flag conflicts ---------------------------------------------------

    def test_clean_all_with_run_argument_is_rejected(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--dir", str(manifest_dir), "some-run"]
        ) == cli.EXIT_ERROR
        assert "cannot be combined with a RUN argument" \
            in capsys.readouterr().err

    def test_clean_force_with_run_argument_is_rejected(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--force", "--dir", str(manifest_dir), "some-run"]
        ) == cli.EXIT_ERROR
        assert "cannot be combined with a RUN argument" \
            in capsys.readouterr().err

    # -- run scope (the default) ------------------------------------------

    def test_clean_removes_the_newest_run_container_and_the_empty_project(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, "noble-lts-2026-12-11T09-45-00",
                            instance="uv-old")
        self._cleanable_run(testing_dir, "noble-devel-2026-12-11T10-30-00",
                            instance="uv-new")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._run_container(tool, "uv-new")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        # no RUN argument: the NEWEST run is the target
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning run noble-devel-2026-12-11T10-30-00 " \
            "(LXD project 'uv-tests')" in out
        assert "removing container 'uv-new' (Running) with snapshots: " \
            "pre-upgrade, post-upgrade" in out
        assert ("stop", 30, True, True) in container.calls
        assert ("delete", True) in container.calls
        assert tool.instances_map == {}
        assert "deleting the now-empty project 'uv-tests'" in out
        assert "project 'uv-tests' deleted." in out

    def test_clean_run_argument_targets_that_run(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, "noble-lts-2026-12-11T09-45-00",
                            instance="uv-old")
        self._cleanable_run(testing_dir, "noble-devel-2026-12-11T10-30-00",
                            instance="uv-new")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        old = self._run_container(tool, "uv-old")
        new = self._run_container(tool, "uv-new")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir), "noble-lts"]) \
            == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning run noble-lts-2026-12-11T09-45-00" in out
        assert ("delete", True) in old.calls
        assert ("delete", True) not in new.calls
        # the newer run's container keeps the project alive
        assert "still contains 1 instance(s): uv-new — kept" in out
        assert "uv-tests" in tool.projects.projects

    def test_clean_run_keeps_the_project_when_other_instances_remain(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, instance="uv-run01")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._run_container(tool, "uv-run01")
        tool.add_instance("orphan-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "container 'uv-run01' removed" in out
        assert "still contains 1 instance(s): orphan-1 — kept" in out
        assert "uv-tests" in tool.projects.projects

    def test_clean_run_is_idempotent_when_the_container_is_gone(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        run_dir = self._cleanable_run(testing_dir, instance="uv-run01")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "container 'uv-run01' is already gone" in out
        # the (now empty) project is still torn down
        assert "project 'uv-tests' deleted." in out
        # and the run's artifacts on disk are untouched
        assert run_dir.joinpath("state.json").is_file()

    def test_clean_run_is_idempotent_when_the_project_is_absent(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, instance="uv-run01")
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cleaning run noble-lts-2026-12-11T09-45-00" in out
        assert "project is absent — nothing to clean." in out

    def test_clean_run_dry_run_changes_nothing(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, instance="uv-run01")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._run_container(tool, "uv-run01")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dry-run", "--dir", str(testing_dir)]) \
            == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "dry run — would remove:" in out
        assert "- container 'uv-run01' (Running) with snapshots: " \
            "pre-upgrade, post-upgrade" in out
        assert "project 'uv-tests' would be deleted (empty afterwards)" \
            in out
        assert "dry run — nothing is removed." in out
        assert tool.instances_map == {"uv-run01": container}
        assert "uv-tests" in tool.projects.projects
        assert container.calls == [("state",)]

    def test_clean_run_dry_run_keeps_the_project_verdict_honest(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        self._cleanable_run(testing_dir, instance="uv-run01")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._run_container(tool, "uv-run01")
        tool.add_instance("orphan-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dry-run", "--dir", str(testing_dir)]) \
            == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "still contains 1 instance(s): orphan-1 — kept" in out
        assert "would be deleted" not in out

    def test_clean_without_runs_hints_at_all(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "empty-testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "no runs found" in err
        assert "clean --all" in err

    def test_clean_run_without_a_recorded_project_exits_two(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import state as run_state

        testing_dir = tmp_path / "testing"
        run_dir = testing_dir / "runs" / "noble-lts-2026-12-11T09-45-00"
        run_dir.mkdir(parents=True)
        run_state.write_state(run_dir, {
            "run_id": run_dir.name, "instance": "uv-x",
            "finished_at": "2026-12-11T09:59:00+00:00", "phases": [],
        })
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        assert "records no LXD project" in capsys.readouterr().err

    # -- --cache: the seeded-image cache (spec F) --------------------------

    def _seeded_image(self, tool, alias, fingerprint=None):
        """Register a cached seeded image in the fake's image store
        (distinct fingerprints per alias — the store is keyed by
        fingerprint, so two aliases must not share one)."""
        fingerprint = fingerprint or (
            "d" * 60 + alias[-4:].replace("-", "0"))
        return tool.add_image(fingerprint, aliases=[
            {"name": alias, "description": "cache",
             "target": fingerprint}])

    def test_plain_run_scoped_clean_keeps_the_cache(
        self, tmp_path, capsys, monkeypatch
    ):
        """Spec F acceptance: plain clean (run-scoped) preserves the
        cached seeded images."""
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._cleanable_run(testing_dir)
        self._run_container(tool)
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        # the run's container went; the seeded image stayed
        assert tool.instances_map == {}
        assert tool.images_map[seeded.fingerprint] is seeded
        out = capsys.readouterr().out
        assert "seeded image" not in out

    def test_plain_all_clean_keeps_the_cache(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        """Spec F acceptance: --all (and --force) preserve the cache —
        the images live in the shared image store, not the project."""
        from upgrade_verify import lxd

        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("kubuntu", "b" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--force", "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        assert tool.images_map[seeded.fingerprint] is seeded

    def test_clean_cache_removes_only_the_seeded_images(
        self, tmp_path, capsys, monkeypatch
    ):
        """``clean --cache`` removes every image carrying the tool's
        alias prefix — and nothing else in the store."""
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._cleanable_run(testing_dir)
        self._run_container(tool)
        seeded_a = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        seeded_b = self._seeded_image(
            tool, lxd.seed_cache_alias("kubuntu", "b" * 64, vm=True))
        foreign = tool.add_image("e" * 64, aliases=[
            {"name": "my-own-image", "description": "",
             "target": "e" * 64}])
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--cache", "--dir", str(testing_dir)]
                        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cached seeded images to remove (2):" in out
        assert seeded_a.fingerprint[:16] in out
        assert seeded_b.fingerprint[:16] in out
        assert "2 cached seeded image(s) removed" in out
        # both cache entries gone; the foreign image untouched
        assert tool.images_map == {foreign.fingerprint: foreign}
        # the run's container went too (the scope work still ran)
        assert tool.instances_map == {}

    def test_clean_all_cache_removes_the_project_and_the_cache(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--cache", "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        assert tool.images_map == {}
        assert "uv-tests" not in tool.projects.projects

    def test_clean_cache_works_when_the_project_is_already_gone(
        self, tmp_path, capsys, monkeypatch
    ):
        """The seeded images outlive the tool project (they live in the
        shared store) — --cache must still remove them."""
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._cleanable_run(testing_dir)
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--cache", "--dir", str(testing_dir)]
                        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "project is absent" in out
        assert tool.images_map == {}
        assert seeded.deleted

    def test_clean_cache_dry_run_lists_without_removing(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._cleanable_run(testing_dir)
        self._run_container(tool)
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--cache", "--dry-run", "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cached seeded images that would be removed (1):" in out
        assert "dry run — nothing is removed." in out
        assert not seeded.deleted
        assert tool.images_map[seeded.fingerprint] is seeded
        assert tool.instances_map          # the container stayed too

    def test_clean_cache_without_any_cache_is_an_idempotent_pass(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._cleanable_run(testing_dir)
        self._run_container(tool)
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["clean", "--cache", "--dir", str(testing_dir)]
                        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cached seeded images to remove (0):" in out
        assert "(none)" in out

    def test_clean_cache_with_run_argument_still_cleans_the_run(
        self, tmp_path, capsys, monkeypatch
    ):
        """--cache composes with an explicit RUN: both the run's
        container and the cache images go."""
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._cleanable_run(testing_dir)
        container = self._run_container(tool)
        seeded = self._seeded_image(
            tool, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "noble-lts-2026-12-11T09-45-00", "--cache",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        assert ("delete", True) in container.calls
        assert tool.images_map == {}
        assert seeded.deleted

    def test_clean_cache_without_any_runs_removes_the_images(
        self, tmp_path, capsys, monkeypatch
    ):
        """Review M1: --cache is orthogonal to the run scope — with
        zero run directories it still removes the seeded images and
        exits 0 (no run's recorded project is needed). The seeded
        images live in the shared image store, so the project-less
        client sees them: in the fake that is the HOST client (the
        tool client has no run to resolve its project from, and the
        two fakes model the two project views of one global store)."""
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()          # no runs/ directory at all
        host = fake_lxd.host_client()
        seeded = self._seeded_image(
            host, lxd.seed_cache_alias("kubuntu", "b" * 64, vm=True))
        self._fake_connect(monkeypatch, tmp_path,
                           fake_lxd.FakeClient(project="uv-tests"), host)
        assert cli.main(["clean", "--cache", "--dir", str(testing_dir)]
                        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cached seeded images to remove (1):" in out
        assert "1 cached seeded image(s) removed" in out
        assert seeded.deleted
        assert host.images_map == {}

    def test_clean_cache_without_any_runs_dry_run_lists_only(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        host = fake_lxd.host_client()
        seeded = self._seeded_image(
            host, lxd.seed_cache_alias("ubuntu-desktop", "a" * 64))
        self._fake_connect(monkeypatch, tmp_path,
                           fake_lxd.FakeClient(project="uv-tests"), host)
        assert cli.main(
            ["clean", "--cache", "--dry-run", "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "cached seeded images that would be removed (1):" in out
        assert not seeded.deleted

    # -- --quiet: the destructive clean goes silent; results stay ---------

    def test_clean_all_quiet_removes_everything_in_silence(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        scratch = tool.add_instance("scratch-1", status="Running")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--quiet", "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        captured = capsys.readouterr()
        # narration silenced: nothing on stdout, the exit code carries it
        assert captured.out == ""
        assert "cleaning LXD project" not in captured.out
        # the deletion still happened
        assert ("stop", 30, True, True) in scratch.calls
        assert ("delete", True) in scratch.calls
        assert tool.instances_map == {}
        assert "uv-tests" not in tool.projects.projects

    def test_clean_quiet_does_not_suppress_the_dry_run_listing(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._run_container(tool, "scratch-1")
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(
            ["clean", "--all", "--dry-run", "--quiet",
             "--dir", str(manifest_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        # --dry-run's listing IS the requested result — never suppressed
        assert "would remove (1):" in out
        assert "- container 'scratch-1' (Running)" in out
        assert "dry run — nothing is removed." in out
        assert tool.instances_map


# ---------------------------------------------------------------------------
# status / status --watch (fabricated run directories; no LXD anywhere)
# ---------------------------------------------------------------------------


def fabricate_run(testing_dir: Path, name: str, *, finished=True) -> Path:
    """Create a run directory with a minimal coherent state + events."""
    from upgrade_verify import state as run_state

    run_dir = testing_dir / "runs" / name
    run_dir.mkdir(parents=True)
    phases = [
        {"id": "provision", "title": "provision container (image: ubuntu:24.04)",
         "status": "done", "started_at": "2026-12-11T09:45:13+00:00",
         "finished_at": "2026-12-11T09:45:20+00:00", "duration": 7.0,
         "error": None},
        {"id": "hooks_after_provision", "title": "after_provision hooks (0 commands)",
         "status": "failed", "started_at": "2026-12-11T09:45:20+00:00",
         "finished_at": "2026-12-11T09:45:20+00:00", "duration": 0.0,
         "error": "phase not implemented yet — arrives with a later increment"},
        {"id": "preconditions", "title": "preconditions (sources, packages)",
         "status": "skipped", "started_at": None, "finished_at": None,
         "duration": None, "error": None},
    ]
    state = {
        "schema_version": 1,
        "run_id": name,
        "image": "ubuntu:24.04",
        "project": "uv-fabricated",
        "pool": "workshop",
        "instance": "uv-fabricated01",
        "started_at": "2026-12-11T09:45:13+00:00",
        "finished_at": "2026-12-11T09:45:21+00:00" if finished else None,
        "current_phase": "hooks_after_provision",
        "phases": phases,
        "verdict": "aborted" if finished else None,
    }
    run_state.write_state(run_dir, state)
    run_state.append_event(run_dir, {
        "ts": "2026-12-11T09:45:13+00:00", "type": "phase",
        "phase": "provision", "status": "running",
    })
    return run_dir


class TestStatusVerb:
    def test_no_runs_is_a_clear_error(self, tmp_path, capsys):
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        assert "no runs found" in capsys.readouterr().err

    def test_renders_the_newest_run_by_default(self, tmp_path, capsys):
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        fabricate_run(tmp_path, "noble-devel-2026-12-11T10-30-00")
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "noble-devel-2026-12-11T10-30-00" in out
        assert "noble-lts-2026-12-11T09-45-00" not in out

    def test_run_argument_selects_by_name_and_prefix(self, tmp_path, capsys):
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        fabricate_run(tmp_path, "noble-devel-2026-12-11T10-30-00")
        for ref in ("noble-lts-2026-12-11T09-45-00", "noble-lts"):
            assert cli.main(["status", "--dir", str(tmp_path), ref]) == \
                cli.EXIT_PASS
            out = capsys.readouterr().out
            assert "noble-lts-2026-12-11T09-45-00" in out
            assert "provision container (image: ubuntu:24.04)" in out
            assert "after_provision hooks (0 commands)" in out
            assert "not implemented yet" in out
            assert "verdict: aborted" in out

    def test_rendered_checklist_matches_the_recorded_state(self, tmp_path, capsys):
        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        state = json.loads((run_dir / "state.json").read_text())
        for entry in state["phases"]:
            assert entry["title"] in out
        assert "done 7.0s" in out
        assert "skipped" in out
        assert "pool: workshop" in out

    def test_running_phase_renders_its_budget_from_the_state_alone(
        self, tmp_path, capsys
    ):
        """Spec G: `status` renders `elapsed / budget` for the running
        phase from state.json alone — the per-phase budgets a run
        records at start; no manifest exists for this run at all."""
        from upgrade_verify import state as run_state

        run_dir = tmp_path / "runs" / "noble-lts-2026-12-11T09-45-00"
        run_dir.mkdir(parents=True)
        state = {
            "schema_version": 1,
            "run_id": run_dir.name,
            "image": "ubuntu:24.04",
            "project": "uv-fabricated",
            "pool": "workshop",
            "instance": "uv-fabricated01",
            "started_at": "2026-12-11T09:45:13+00:00",
            "finished_at": None,
            "current_phase": "upgrade",
            "phases": [
                {"id": "provision",
                 "title": "provision container (image: ubuntu:24.04)",
                 "status": "done",
                 "started_at": "2026-12-11T09:45:13+00:00",
                 "finished_at": "2026-12-11T09:45:20+00:00",
                 "duration": 7.0, "error": None, "budget": 30 * 60},
                {"id": "upgrade", "title": "upgrade (attempts: 1)",
                 "status": "running",
                 "started_at": "2026-12-11T09:45:20+00:00",
                 "finished_at": None, "duration": None, "error": None,
                 "budget": 4 * 60 * 60},
                {"id": "health_probe", "title": "health probe",
                 "status": "pending", "started_at": None,
                 "finished_at": None, "duration": None, "error": None,
                 "budget": 5 * 60},
            ],
            "verdict": None,
        }
        run_state.write_state(run_dir, state)
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        # the running phase shows its real (4h) budget — elapsed being
        # however far it is now — and only the running line does
        assert re.search(r"upgrade \(attempts: 1\)\s+running \S+ / 4h", out)
        assert "done 7.0s" in out
        assert "[ ]  3/3  health probe" in out  # pending: no budget shown
        assert out.count(" / ") == 1

    def test_pre_change_state_renders_without_a_budget(self, tmp_path, capsys):
        """fabricate_run writes phases without a ``budget`` key — a run
        recorded before spec G renders exactly as before."""
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00",
                      finished=False)
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert " / " not in out
        assert "run in progress" in out

    def test_unknown_run_reference_exits_two(self, tmp_path, capsys):
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        assert cli.main(["status", "--dir", str(tmp_path), "nope"]) == \
            cli.EXIT_ERROR
        assert "no run matching 'nope'" in capsys.readouterr().err

    def test_corrupt_state_exits_two(self, tmp_path, capsys):
        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        (run_dir / "state.json").write_text("{oops", encoding="utf-8")
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        assert "not valid JSON" in capsys.readouterr().err

    def test_watch_renders_until_the_run_finishes(self, tmp_path, capsys,
                                                   monkeypatch):
        from upgrade_verify import state as run_state

        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00",
                                finished=False)
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(_seconds)
            if len(sleeps) == 1:
                # the run finishes while we are watching
                state = run_state.read_state(run_dir)
                state["finished_at"] = "2026-12-11T09:45:21+00:00"
                state["verdict"] = "aborted"
                run_state.write_state(run_dir, state)

        monkeypatch.setattr(cli.time, "sleep", fake_sleep)
        assert cli.main(["status", "--watch", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        # first render: still running; second render: finished + verdict
        assert "run in progress" in out
        assert "verdict: aborted" in out
        assert sleeps  # actually polled between renders

    def test_watch_on_a_finished_run_renders_once_and_exits(
        self, tmp_path, capsys, monkeypatch
    ):
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        sleeps: list[float] = []
        monkeypatch.setattr(cli.time, "sleep",
                            lambda s: sleeps.append(s))
        assert cli.main(["status", "--watch", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "verdict: aborted" in out
        assert sleeps == []  # finished immediately, no polling

    def test_watch_exits_gracefully_on_interrupt(self, tmp_path, capsys,
                                                  monkeypatch):
        fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00",
                      finished=False)

        def fake_sleep(_seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr(cli.time, "sleep", fake_sleep)
        assert cli.main(["status", "--watch", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS

    # -- --json: the machine-readable form --------------------------------

    def test_json_prints_the_recorded_state(self, tmp_path, capsys):
        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        assert cli.main(["status", "--json", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        state = json.loads((run_dir / "state.json").read_text())
        assert json.loads(out) == state
        # machine-clean stdout: nothing but the state.json content
        # (serialized the same way the state file itself is written)
        assert out == (run_dir / "state.json").read_text(encoding="utf-8")

    def test_json_on_a_corrupt_state_exits_two(self, tmp_path, capsys):
        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        (run_dir / "state.json").write_text("{oops", encoding="utf-8")
        assert cli.main(["status", "--json", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        assert "not valid JSON" in capsys.readouterr().err

    def test_json_watch_emits_the_state_once_the_run_finishes(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import state as run_state

        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00",
                                finished=False)
        sleeps = []

        def fake_sleep(_seconds):
            sleeps.append(_seconds)
            if len(sleeps) == 1:
                # the run finishes while we are watching
                state = run_state.read_state(run_dir)
                state["finished_at"] = "2026-12-11T09:45:21+00:00"
                state["verdict"] = "aborted"
                run_state.write_state(run_dir, state)

        monkeypatch.setattr(cli.time, "sleep", fake_sleep)
        assert cli.main(
            ["status", "--json", "--watch", "--dir", str(tmp_path)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        state = json.loads((run_dir / "state.json").read_text())
        assert json.loads(out) == state
        # one-shot: the JSON appears exactly once, and no checklist
        # rendering ever hit stdout while the run was live
        assert out.count('"run_id"') == 1
        assert "run in progress" not in out
        assert sleeps  # actually polled while the run was live

    # -- --verbose: diagnostics on stderr, result untouched -----------

    def test_verbose_adds_the_run_directory_to_stderr_only(
        self, tmp_path, capsys
    ):
        run_dir = fabricate_run(tmp_path, "noble-lts-2026-12-11T09-45-00")
        assert cli.main(["status", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        plain = capsys.readouterr()
        assert cli.main(["status", "--verbose", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        verbose = capsys.readouterr()
        # the diagnostic lands on stderr (and only there) …
        assert f"run directory: {run_dir.resolve()}" in verbose.err
        assert plain.err == ""
        # … while the checklist — the verb's result — is unchanged
        assert verbose.out == plain.out
        assert "verdict: aborted" in verbose.out


# ---------------------------------------------------------------------------
# stop: out-of-band stop request (marker file; pylxd-free)
# ---------------------------------------------------------------------------


class TestStopVerb:
    """``stop [RUN] [--wait]`` (inc. "stop"): drop the stop-requested
    marker for the resolved run — and every edge case around it."""

    @staticmethod
    def _run(testing_dir, name="noble-lts-2026-12-11T09-45-00", *,
             finished=False, pid):
        """A fabricated run directory whose state carries the
        ``pid`` field (``finished_at``/verdict per ``finished``)."""
        from upgrade_verify import state as run_state

        run_dir = testing_dir / "runs" / name
        run_dir.mkdir(parents=True)
        (run_dir / "logs").mkdir()
        state = {
            "schema_version": run_state.STATE_SCHEMA_VERSION,
            "run_id": name,
            "pid": pid,
            "instance": "uv-stop01",
            "started_at": "2026-12-11T09:45:13+00:00",
            "finished_at": "2026-12-11T09:46:00+00:00" if finished else None,
            "current_phase": "verdict" if finished else "upgrade",
            "verdict": "stopped" if finished else None,
        }
        run_state.write_state(run_dir, state)
        return run_dir

    def test_stop_on_an_in_flight_run_requests_the_marker(
        self, tmp_path, capsys
    ):
        run_dir = self._run(tmp_path, pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        captured = capsys.readouterr()
        out = captured.out
        assert "stop requested for run noble-lts-2026-12-11T09-45-00" in out
        assert "'stopped' (exit 1)" in out
        # the guidance names the follow-ups and the in-guest caveat
        assert "restore pre" in out
        assert "clean [RUN]" in out
        assert "may keep running" in out
        # the result is on stdout, nothing on stderr; the marker exists
        assert captured.err == ""
        assert (run_dir / "stop-requested").is_file()

    def test_stop_on_a_finished_run_exits_zero_without_a_marker(
        self, tmp_path, capsys
    ):
        run_dir = self._run(tmp_path, finished=True, pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "already finished" in out
        assert "nothing to stop" in out
        assert not (run_dir / "stop-requested").exists()

    def test_stop_resolution_errors_exit_two(self, tmp_path, capsys):
        # no runs at all
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        assert "no runs found" in capsys.readouterr().err
        # unknown reference
        self._run(tmp_path, pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path), "nope"]) == \
            cli.EXIT_ERROR
        assert "no run matching 'nope'" in capsys.readouterr().err
        # ambiguous prefix
        self._run(tmp_path, "noble-lts-2026-12-11T10-30-00",
                  pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path), "noble-lts"]) == \
            cli.EXIT_ERROR
        assert "ambiguous" in capsys.readouterr().err

    def test_stop_before_the_first_state_write_reports_clearly(
        self, tmp_path, capsys, monkeypatch
    ):
        """B1: new_run_dir() creates the directory before the first
        write_state — `stop` must not crash on it."""
        from upgrade_verify import state as run_state

        run_id, run_dir = run_state.new_run_dir(tmp_path, "noble", "lts")
        sleeps: list[float] = []
        monkeypatch.setattr(cli.time, "sleep",
                            lambda s: sleeps.append(s))
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert f"run {run_id} has not initialised its state yet" in err
        assert "try again" in err
        assert sleeps  # it retried briefly before giving up
        assert not (run_dir / "stop-requested").exists()

    def test_stop_on_a_dead_pid_reports_a_stale_run(
        self, tmp_path, capsys
    ):
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait()  # reaped: the pid no longer exists
        run_dir = self._run(tmp_path, pid=child.pid)
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert f"the run process (pid {child.pid}) is gone" in err
        assert "state stale" in err
        assert "upgrade-verify clean [RUN]" in err
        # no marker for a run that can never observe it
        assert not (run_dir / "stop-requested").exists()

    def test_stop_treats_a_permission_error_as_an_alive_run(
        self, tmp_path, capsys, monkeypatch
    ):
        """S2: the run exists but belongs to another user — report the
        request (exit 0) instead of failing."""
        run_dir = self._run(tmp_path, pid=12345)

        def refusing_kill(pid, sig):
            raise PermissionError

        monkeypatch.setattr(cli.os, "kill", refusing_kill)
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "stop requested for run" in out
        assert (run_dir / "stop-requested").is_file()

    def test_repeat_stop_reports_the_existing_request(
        self, tmp_path, capsys
    ):
        run_dir = self._run(tmp_path, pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        first = capsys.readouterr()
        assert "stop requested for run" in first.out
        original = (run_dir / "stop-requested").read_text(encoding="utf-8")

        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        second = capsys.readouterr()
        assert "a stop was already requested" in second.out
        # the marker still records the FIRST request's timestamp
        assert (run_dir / "stop-requested").read_text(
            encoding="utf-8") == original

    def test_stop_wait_polls_until_the_run_finishes(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import state as run_state

        run_dir = self._run(tmp_path, pid=os.getpid())
        assert cli.main(["stop", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        capsys.readouterr()

        sleeps: list[float] = []

        def fake_sleep(_seconds):
            sleeps.append(_seconds)
            if len(sleeps) == 1:
                # the run finishes while `stop --wait` is watching
                state = run_state.read_state(run_dir)
                state["finished_at"] = "2026-12-11T09:47:00+00:00"
                state["verdict"] = "stopped"
                run_state.write_state(run_dir, state)

        monkeypatch.setattr(cli.time, "sleep", fake_sleep)
        assert cli.main(["stop", "--wait", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        captured = capsys.readouterr()
        # the marker was already there: the repeat request is reported …
        assert "a stop was already requested" in captured.out
        # … the wait actually polled, and the finished verdict printed
        assert sleeps
        assert "finished — verdict: stopped" in captured.out
        assert "result:" in captured.out


# ---------------------------------------------------------------------------
# run (real pipeline against fake LXD)
class TestRunVerb:
    """The full non-dry run against the fake pylxd client.

    Increment 7: every phase executes — the fake container's scripted
    exec results walk the whole pipeline (provision through the verdict
    phase), the stub-like "upgrade" succeeds with rc 0, the collected
    post-state describes a container upgraded from noble to resolute,
    and the run finishes with verdict ``pass``, exit code 0,
    ``result.json`` in the run dir and the human-readable summary on
    stdout. A second variant keeps the post-state unchanged (the
    "upgrade" did nothing): the release/sources checks fail, the
    verdict is ``fail`` and the exit code is 1.
    """

    #: A base-image fingerprint for flavoured runs: the fake instance
    #: records it as LXD's ``volatile.base_image``, so the seeded-image
    #: cache has a key and the flavour phase publishes into the fake's
    #: image store.
    BASE_FP = "12a0de07e1683f41b169af0612897eae462efdeb84322281e91724c97e32fe0d"

    #: The fake upgrader's main.log: sub-step markers plus the
    #: ``Upgrading from noble to resolute`` line the release check
    #: reads the intended target from.
    MAIN_LOG = (
        "2026-12-11 09:00:01,101 INFO release-upgrader version "
        "'1:26.04.1' started\n"
        "2026-12-11 09:00:01,201 DEBUG Using "
        "'DistUpgradeViewNonInteractive' view\n"
        "2026-12-11 09:00:01,401 DEBUG Upgrading from noble to resolute\n"
        "2026-12-11 09:00:01,501 DEBUG cache.commit() returned True\n"
    )

    def _fake_connect(self, monkeypatch, tmp_path, tool_client, host):
        from upgrade_verify import lxd

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv(config.POOL_ENV_VAR, raising=False)

        def connect(endpoint=None, project=None):
            return host if project is None else tool_client

        monkeypatch.setattr(lxd, "connect", connect)

    def _tool_client(self, *, upgraded: bool = True, no_upgrade: bool = False,
                     flavor: str | None = None):
        """A fake client whose container walks the full pipeline.

        ``upgraded``: the post-state collector describes a resolute
        container (the checks pass) or an unchanged noble one (the
        release/sources checks fail). ``no_upgrade``: the ``-c``
        preflight reports no new release, so the run stops cleanly
        with verdict ``no_upgrade`` before the subject is launched
        (the rest of the scripted results is then never consumed).
        ``flavor``: a flavored manifest's preconditions phase runs the
        seed install first (apt-get update + apt-get install), so two
        extra scripted results lead the preconditions reads; the
        collected pre/post states list the seed as installed (the
        ``flavor_seed_preserved`` check reads the post state).
        """
        from upgrade_verify.pipeline import flavour_seed

        flavour_execs = [
            # the flavour phase: debconf preseed, apt-get update,
            # apt-get install (spec F: its own phase, preconditions)
            fake_lxd.FakeExecResult(0, ""),          # preseed
            fake_lxd.FakeExecResult(0, ""),          # apt-get update
            fake_lxd.FakeExecResult(0, ""),          # apt-get install
        ] if flavor else []
        seed_versions = ({flavour_seed(flavor): "1.0"} if flavor else None)
        pre_state = collector_output(package_versions=seed_versions)
        fixture = (FIXTURES / "ubuntu.sources").read_text(encoding="utf-8")
        main_log = self.MAIN_LOG
        post_state = collector_output(
            codename="resolute" if upgraded else "noble",
            release="26.04" if upgraded else "24.04",
            package_versions=seed_versions,
        )
        preflight = (
            fake_lxd.FakeExecResult(1, "No new release found.\n")
            if no_upgrade
            else fake_lxd.FakeExecResult(0, "New release '26.04' available.\n")
        )
        # a flavoured run records the resolved base image (LXD's
        # volatile.base_image) so the cache lookup has a key and the
        # flavour phase publishes the seeded image into the fake's
        # image store
        flavour_config = (
            {"config": {"volatile.base_image": self.BASE_FP}}
            if flavor else {}
        )
        return fake_lxd.FakeClient(
            project="uv-tests",
            create_instance_kwargs={
                **flavour_config,
                "stored_files": {
                    "/var/log/dist-upgrade/main.log":
                        main_log.encode("utf-8"),
                    "/var/log/dist-upgrade/uv-stdout.log":
                        b"dpkg noise from the pty\n",
                },
                "exec_results": [
                    # provision
                    fake_lxd.FakeExecResult(0, "noble\n"),   # os-release
                    fake_lxd.FakeExecResult(0, "amd64\n"),   # arch
                    # the flavour phase (a flavored manifest installs
                    # the seed before preconditions applies sources)
                    *flavour_execs,
                    # preconditions (no requests: two reads)
                    fake_lxd.FakeExecResult(0, fixture),     # sources
                    fake_lxd.FakeExecResult(0, fixture),     # read-back
                    # baseline
                    fake_lxd.FakeExecResult(0, ""),          # apt update
                    fake_lxd.FakeExecResult(0, ""),          # full-upgrade
                    # baseline reboot emulation
                    fake_lxd.FakeExecResult(0, ""),          # touch marker
                    fake_lxd.FakeExecResult(0, ""),          # marker gone
                    # pre-upgrade snapshot: state collection
                    fake_lxd.FakeExecResult(0, pre_state),
                    # upgrade: subject-identity version query (spec C),
                    # captured once at phase start, before the preflight
                    fake_lxd.FakeExecResult(0, "1:24.04.10\n"),
                    # upgrade attempt
                    preflight,                               # -c preflight
                    fake_lxd.FakeExecResult(0, ""),          # rm markers
                    fake_lxd.FakeExecResult(0, ""),          # launch
                    fake_lxd.FakeExecResult(0, "uv-rc:0\n"), # poll: rc
                    fake_lxd.FakeExecResult(                 # poll: tail
                        0, f"{len(main_log.encode())}\n---\n{main_log}"),
                    fake_lxd.FakeExecResult(0, ""),          # dpkg glob
                    # post-upgrade reboot emulation
                    fake_lxd.FakeExecResult(0, ""),          # touch marker
                    fake_lxd.FakeExecResult(0, ""),          # marker gone
                    # health probe
                    fake_lxd.FakeExecResult(0,
                                            "systemd\n---\nrunning\n"),
                    # checks: post-state collection + dpkg --audit +
                    # the two pending-upgrade queries
                    fake_lxd.FakeExecResult(0, post_state),
                    fake_lxd.FakeExecResult(0, ""),
                    fake_lxd.FakeExecResult(0, upgradable_output()),
                    fake_lxd.FakeExecResult(0, holds_output()),
                ],
            },
        )

    def test_run_completes_the_pipeline_with_verdict_pass(
        self, tmp_path, capsys, monkeypatch
    ):
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        code = cli.main(["run", "--dir", str(manifest_dir)])
        assert code == cli.EXIT_PASS

        captured = capsys.readouterr()
        out = captured.out
        # the streamed checklist walked all sixteen phases
        assert "starting run noble-lts-" in out
        assert "[✓]  9/16  pre-upgrade assertions (0 entries)" in out
        assert "[✓] 10/16  upgrade (attempts: 1)" in out
        assert "[✓] 14/16  health probe" in out
        assert "[✓] 15/16  checks + assertions" in out
        assert "[✓] 16/16  verdict (result.json + summary)" in out
        # the human-readable summary (run's default output)
        assert "== upgrade-verify summary — run noble-lts-" in out
        assert "verdict: pass" in out
        assert "base:     24.04 (noble) on amd64 (image ubuntu:24.04)" \
            in out
        assert "target:   26.04 (resolute)" in out
        assert "checks:   9 pass, 0 warn, 0 fail, 0 skipped" in out
        assert "assertions: 1 pass, 0 fail, 0 skipped" in out
        assert "[✗]" not in out
        # artifact paths point into the run dir
        assert "run directory: " in out

        # run directory + files
        runs = sorted((manifest_dir / "runs").iterdir())
        assert len(runs) == 1
        run_dir = runs[0]
        assert run_dir.name.startswith("noble-lts-")
        assert (run_dir / "logs" / "baseline.log").is_file()
        assert (run_dir / "logs" / "attempt-1" / "rc").read_text() == "0\n"
        assert (run_dir / "states" / "pre.json").is_file()
        assert (run_dir / "states" / "post.json").is_file()

        # coherent state: all sixteen phases done, verdict pass
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "pass"
        assert state["finished_at"]
        # the running pid is in the very first state write (stop's
        # stale-run detection relies on it)
        assert state["pid"] == os.getpid()
        assert state["instance"] in tool.instances_map
        assert state["base_codename"] == "noble"
        assert state["arch"] == "amd64"
        assert state["lxd_version"] == fake_lxd.SERVER_VERSION
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert len(statuses) == 16
        assert set(statuses.values()) == {"done"}
        # the checks phase recorded every check individually
        assert [c["id"] for c in state["checks"]] == [
            "release_changed", "sources_rewritten", "packages_clean",
            "packages_upgraded", "reboots_ok", "health_probe",
            "upgrade_log_clean", "assertions_pass", "flavor_seed_preserved",
        ]
        assert all(c["status"] == "pass" for c in state["checks"])
        assert [a["id"] for a in state["assertions"]] == \
            ["post_upgrade.essential_preserved"]
        # the collected pre/post states
        pre = json.loads((run_dir / "states" / "pre.json").read_text())
        post = json.loads((run_dir / "states" / "post.json").read_text())
        assert pre["os_release"]["VERSION_CODENAME"] == "noble"
        assert post["os_release"]["VERSION_CODENAME"] == "resolute"

        # result.json (proposal §5 schema)
        result = json.loads((run_dir / "result.json").read_text())
        assert result["schema_version"] == 1
        assert result["run_id"] == run_dir.name
        assert result["verdict"] == "pass"
        assert result["base"] == {"release": "24.04", "codename": "noble",
                                  "arch": "amd64", "image": "ubuntu:24.04"}
        assert result["target"] == {"release": "26.04",
                                    "codename": "resolute"}
        assert result["upgrader"] == {
            "kind": "lts", "type": "published",
            "argv": ["do-release-upgrade", "-f",
                     "DistUpgradeViewNonInteractive"],
            "exit_code": 0,
        }
        assert result["upgrades"] == {"attempts": 1, "retried": False}
        assert result["errors"] == []
        assert result["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert result["snapshots"]["post"]["name"] == "post-upgrade"
        assert len(result["checks"]) == 9
        assert result["environment"]["lxd_version"] == \
            fake_lxd.SERVER_VERSION
        assert result["artifacts"]["states"]["pre"] == "states/pre.json"

        # the final run event carries the verdict
        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        assert events[-1] == {"ts": events[-1]["ts"], "type": "run",
                              "status": "finished", "verdict": "pass"}

        # the status verb renders the run and appends the summary
        assert cli.main(["status", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        status_out = capsys.readouterr().out
        assert "verdict: pass" in status_out
        assert "== upgrade-verify summary — run noble-lts-" in status_out
        assert "checks:   9 pass, 0 warn, 0 fail, 0 skipped" in status_out

    def test_run_with_flavor_carries_it_in_the_run_name(
        self, tmp_path, capsys, monkeypatch
    ):
        """Feature B: a set flavor lands verbatim between the kind and
        the timestamp of the run directory's name, and the run's own
        output uses that name unchanged."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir,
                       MINIMAL_MANIFEST_YAML + "flavor: ubuntu-server\n")

        tool = self._tool_client(flavor="ubuntu-server")
        self._fake_connect(monkeypatch, tmp_path, tool,
                            fake_lxd.host_client())
        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS

        captured = capsys.readouterr()
        out = captured.out
        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        assert re.fullmatch(
            r"noble-lts-ubuntu-server-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}",
            run_dir.name,
        )
        # the name appears unchanged in the run's own output
        assert f"starting run {run_dir.name}" in out
        assert f"== upgrade-verify summary — run {run_dir.name} ==" in out
        assert f"run directory: {run_dir}" in out
        state = json.loads((run_dir / "state.json").read_text())
        assert state["run_id"] == run_dir.name
        # the flavour phase ran (its own phase — spec F: the seed
        # install no longer happens inside preconditions)
        assert state["flavor"] == "ubuntu-server"
        assert state["flavor_seed"] == "ubuntu-server"

        # status renders the same name for this run
        assert cli.main(["status", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        status_out = capsys.readouterr().out
        assert f"== upgrade-verify summary — run {run_dir.name} ==" \
            in status_out

    def test_run_archives_the_manifest_and_records_the_invocation(
        self, tmp_path, capsys, monkeypatch
    ):
        """Spec A reqs 12-13: the run dir holds the manifest's exact
        bytes (state.json's manifest.sha256 describes that copy), and
        the state records the run's CLI invocation verbatim — every
        flag and value, a global flag before the verb included. The
        result carries the tool version and the same invocation, so it
        is self-contained for the report renderer."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        manifest_path = write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        argv = ["--quiet", "run", "--dir", str(manifest_dir)]
        assert cli.main(argv) == cli.EXIT_PASS
        capsys.readouterr()

        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        # the archive: the manifest file's exact bytes, and the sha
        # the state records describes them
        archive = run_dir / "manifest.yaml"
        assert archive.read_bytes() == manifest_path.read_bytes()
        state = json.loads((run_dir / "state.json").read_text())
        assert state["manifest"]["sha256"] == \
            hashlib.sha256(archive.read_bytes()).hexdigest()
        # the invocation: the exact argv, program name normalised
        assert state["invocation"] == ["upgrade-verify", *argv]
        # result.json: tool version + the invocation passed through
        result = json.loads((run_dir / "result.json").read_text())
        assert result["tool_version"] == __version__
        assert result["invocation"] == state["invocation"]

    def test_run_early_failure_still_archives_the_manifest(
        self, tmp_path, capsys, monkeypatch
    ):
        """The archive is written before the first state write, so a
        run whose FIRST phase fails still leaves manifest.yaml (its
        sha matches), a coherent result.json and the recorded
        invocation (spec A req 13, the early-aborted edge case)."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        manifest_path = write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        # provision fails: the very first exec (the os-release read)
        # exits non-zero
        tool = fake_lxd.FakeClient(
            project="uv-tests",
            create_instance_kwargs={"exec_results": [
                fake_lxd.FakeExecResult(1, ""),
            ]},
        )
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_FAIL
        capsys.readouterr()

        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        archive = run_dir / "manifest.yaml"
        assert archive.read_bytes() == manifest_path.read_bytes()
        state = json.loads((run_dir / "state.json").read_text())
        assert state["manifest"]["sha256"] == \
            hashlib.sha256(archive.read_bytes()).hexdigest()
        assert state["invocation"] == \
            ["upgrade-verify", "run", "--dir", str(manifest_dir)]
        # a finished-but-failed run still gets a coherent result
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "fail"
        assert result["tool_version"] == __version__
        assert result["invocation"] == state["invocation"]
        assert result["checks"] == []

    def test_run_failing_checks_yield_verdict_fail_exit_one(
        self, tmp_path, capsys, monkeypatch
    ):
        """The "upgrade" left the container unchanged: the release and
        sources checks fail, the verdict is fail, the exit code is 1 —
        and the summary names the failing checks."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client(upgraded=False)
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_FAIL

        captured = capsys.readouterr()
        assert "verdict: fail" in captured.out
        assert "checks:   7 pass, 0 warn, 2 fail, 0 skipped" in captured.out
        assert "[✗] release_changed —" in captured.out
        assert "[✗] sources_rewritten —" in captured.out

        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "fail"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        # the checks phase COMPLETED — a failing check is a recorded
        # result, not a phase error
        assert statuses["checks"] == "done"
        assert statuses["verdict"] == "done"
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "fail"
        failing = {c["id"] for c in result["checks"]
                   if c["status"] == "fail"}
        assert failing == {"release_changed", "sources_rewritten"}

    def test_run_failing_pre_upgrade_assertion_aborts_before_the_upgrade(
        self, tmp_path, capsys, monkeypatch
    ):
        """Spec E: a ``pre_upgrade`` assertion that cannot hold ends
        the run with verdict ``fail`` BEFORE the upgrade — the upgrade
        phase is skipped, no attempt runs, the container and the
        snapshots are kept, and every pre-upgrade entry is reported."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML + (
            "assertions:\n"
            "  pre_upgrade:\n"
            "    packages_present: [bash, uv-never-installed]\n"
        ))

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                            fake_lxd.host_client())
        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_FAIL

        captured = capsys.readouterr()
        assert "verdict: fail" in captured.out
        assert "assertions: 1 pass, 1 fail, 0 skipped" in captured.out
        assert ("[✗] pre_upgrade.packages_present[1] — "
                "'uv-never-installed' is NOT installed before the "
                "upgrade") in captured.out

        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "fail"
        assert state["verdict_reason"].startswith(
            "1 of 2 pre-upgrade assertion(s) failed:")
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert statuses["pre_upgrade_assertions"] == "done"
        assert statuses["upgrade"] == "skipped"
        assert statuses["verdict"] == "skipped"
        # both entries were evaluated and recorded (evaluate-all)
        assert [a["id"] for a in state["pre_upgrade_assertions"]] == [
            "pre_upgrade.packages_present[0]",
            "pre_upgrade.packages_present[1]",
        ]
        # the upgrade never launched: no attempt logs, container kept
        assert not (run_dir / "logs" / "attempt-1").exists()
        assert state["instance"] in tool.instances_map
        assert (run_dir / "states" / "pre.json").is_file()
        # the snapshot the aborted run kept is restorable
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        # result.json: the run-level reason + the recorded entries
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "fail"
        assert result["errors"][0]["phase"] is None
        assert result["errors"][0]["error"] == state["verdict_reason"]
        assert [a["id"] for a in result["assertions"]] == [
            "pre_upgrade.packages_present[0]",
            "pre_upgrade.packages_present[1]",
        ]

    def test_run_creates_a_unique_instance_per_invocation(
        self, tmp_path, capsys, monkeypatch
    ):
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)
        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                            fake_lxd.host_client())
        cli.main(["run", "--dir", str(manifest_dir)])
        capsys.readouterr()
        first = tool.instances.created[0].name
        # a SECOND run gets a fresh client (its scripted exec list was
        # consumed by the first) and its own instance name
        tool2 = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool2,
                           fake_lxd.host_client())
        cli.main(["run", "--dir", str(manifest_dir)])
        capsys.readouterr()
        second = tool2.instances.created[0].name
        assert first != second
        # the second invocation waited out the same-second collision
        assert len(list((manifest_dir / "runs").iterdir())) == 2

    def test_run_records_pool_from_the_environment(
        self, tmp_path, capsys, monkeypatch
    ):
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)
        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.setenv(config.POOL_ENV_VAR, "workshop")
        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS
        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["pool"] == "workshop"
        out = capsys.readouterr().out
        assert "pool 'workshop' (from $UPV_POOL environment variable)" in out

    def test_run_lxd_connection_error_exits_two(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        def connect(endpoint=None, project=None):
            raise lxd.LxdError("cannot connect to LXD at /nope: boom")

        monkeypatch.setattr(lxd, "connect", connect)
        assert cli.main(["run", "--dir", str(manifest_dir)]) == cli.EXIT_ERROR
        assert "cannot connect to LXD" in capsys.readouterr().err
        # failed bootstrap records no run at all
        assert not (manifest_dir / "runs").exists()

    def test_run_incapable_pool_exits_two_before_any_run(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        from upgrade_verify import config as config_module
        from upgrade_verify import lxd

        tool = self._tool_client()
        host = fake_lxd.host_client()
        self._fake_connect(monkeypatch, tmp_path, tool, host)
        # seed the probe cache: the pool cannot snapshot
        config_module.write_state(
            {
                "probe_cache": {
                    f"{fake_lxd.SERVER_VERSION}|default": {
                        "capable": False,
                        "driver": "dir",
                        "probed_at": "2026-12-11T00:00:00+00:00",
                        "error": "snapshots not supported",
                    }
                }
            },
            config_module.state_file(),
        )
        assert cli.main(["run", "--dir", str(manifest_dir)]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "cannot snapshot/restore" in err
        assert "upgrade-verify run --pool" in err
        assert not (manifest_dir / "runs").exists()
        # no instance was provisioned
        assert tool.instances.created == []

    # -- --quiet / --verbose (results stay, only narration/diagnostics
    #    move) ------------------------------------------------------------

    def test_run_quiet_suppresses_the_stream_but_keeps_the_summary(
        self, tmp_path, capsys, monkeypatch
    ):
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["run", "--quiet", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS

        out = capsys.readouterr().out
        # no live checklist, no banner, no lifecycle lines
        assert "[✓] 14/16  health probe" not in out
        assert "[▶]" not in out
        assert "starting run" not in out
        assert "run dir:" not in out
        assert "run directory:" not in out
        # the result output stays: the summary block …
        assert "== upgrade-verify summary — run noble-lts-" in out
        assert "verdict: pass" in out
        # … and the artifacts were still written
        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "pass"
        state = json.loads((run_dir / "state.json").read_text())
        assert state["finished_at"]

    def test_run_verbose_writes_the_plan_to_stderr(
        self, tmp_path, capsys, monkeypatch
    ):
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["run", "--verbose", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS

        captured = capsys.readouterr()
        # the resolved plan is a stderr diagnostic; stdout is untouched
        assert "== upgrade-verify dry run — resolved plan ==" in captured.err
        assert "planned phases:" in captured.err
        assert f"testing directory: {manifest_dir.resolve()}" \
            in captured.err
        assert "resolved plan" not in captured.out
        # this is a REAL run: the plan content is there, but the
        # dry-run trailer (a false claim while LXD resources are
        # being created) is not
        assert "dry run complete" not in captured.err
        assert "no LXD resources were touched" not in captured.err
        # the default stdout output is all still there
        assert "starting run noble-lts-" in captured.out
        assert "[✓] 14/16  health probe" in captured.out
        assert "verdict: pass" in captured.out

    def test_run_quiet_still_prints_the_no_upgrade_result(
        self, tmp_path, capsys, monkeypatch
    ):
        """The ``no_upgrade`` lines are result output, not narration:
        ``--quiet`` keeps them (and the run still exits 0)."""
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client(no_upgrade=True)
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        assert cli.main(["run", "--quiet", "--dir", str(manifest_dir)]) == \
            cli.EXIT_PASS

        out = capsys.readouterr().out
        # the narration is silenced …
        assert "starting run" not in out
        assert "[▶]" not in out
        assert "run directory:" not in out
        # … but the no_upgrade result lines still print
        assert "no upgrade available — do-release-upgrade -c reported " \
            "no new release: No new release found." in out
        assert "verdict: no_upgrade" in out
        # the artifacts were still written
        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "no_upgrade"

    # -- Ctrl-C: the run finalizes as verdict `stopped` (inc. "stop") --

    def test_ctrl_c_during_the_pipeline_stops_the_run(
        self, tmp_path, capsys, monkeypatch
    ):
        """Ctrl-C while a phase is in flight: the phase is failed with
        the interrupt error, the rest are skipped, the verdict is
        `stopped`, result.json is written exactly once (after the
        finalization) and the exit code is 1."""
        from upgrade_verify import pipeline

        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())

        # Ctrl-C strikes the MAIN thread while the baseline phase is in
        # flight (KeyboardInterrupt is a BaseException: it skips the
        # executor's per-phase error handling, exactly like the real
        # interrupt delivered by the signal)
        original = pipeline.Pipeline._run_with_timeout

        def interrupting_run(self, spec):
            if spec.id == "baseline":
                raise KeyboardInterrupt
            return original(self, spec)

        monkeypatch.setattr(pipeline.Pipeline, "_run_with_timeout",
                            interrupting_run)

        assert cli.main(["run", "--dir", str(manifest_dir)]) == \
            cli.EXIT_FAIL

        out = capsys.readouterr().out
        assert "run stopped — interrupted by the user (Ctrl-C)" in out
        assert "verdict: stopped" in out
        assert "result:" in out

        run_dir = sorted((manifest_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "stopped"
        assert state["finished_at"]
        assert state["verdict_reason"] == \
            "interrupted by the user (Ctrl-C)"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert statuses["provision"] == "done"
        assert statuses["baseline"] == "failed"
        assert statuses["upgrade"] == "skipped"
        assert statuses["verdict"] == "skipped"
        baseline = next(p for p in state["phases"]
                        if p["id"] == "baseline")
        assert baseline["error"] == "interrupted by the user (Ctrl-C)"

        # result.json reflects the finished stopped state (so the
        # finalization completed before the normal single write)
        result = json.loads((run_dir / "result.json").read_text())
        assert result["schema_version"] == 1
        assert result["verdict"] == "stopped"
        assert result["errors"][0] == {
            "phase": "baseline",
            "error": "interrupted by the user (Ctrl-C)",
        }


# ---------------------------------------------------------------------------
# compare: pre/post state diff of a finished run
# ---------------------------------------------------------------------------


def make_finished_run(testing_dir, name="noble-lts-2026-12-11T09-00-00",
                      *, with_states=True):
    """A fabricated finished run: state.json + result.json and (unless
    ``with_states``) the collected pre/post states."""
    run_dir = testing_dir / "runs" / name
    (run_dir / "states").mkdir(parents=True)
    (run_dir / "logs").mkdir()
    state = {
        "run_id": name, "verdict": "pass", "finished_at":
        "2026-12-11T09:42:00+00:00", "phases": [], "instance": "uv-x",
    }
    (run_dir / "state.json").write_text(json.dumps(state), encoding="utf-8")
    if with_states:
        from upgrade_verify import compare

        pre = compare.parse_collected_output(collector_output())
        post = compare.parse_collected_output(collector_output(
            codename="resolute", release="26.04",
            package_versions={"bash": "5.4-1"}))
        (run_dir / "states" / "pre.json").write_text(
            json.dumps(pre), encoding="utf-8")
        (run_dir / "states" / "post.json").write_text(
            json.dumps(post), encoding="utf-8")
    return run_dir


class TestCompareVerb:
    def test_diff_is_printed_and_exits_zero(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        run_dir = make_finished_run(testing_dir)
        assert cli.main(["compare", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "== upgrade-verify compare — run noble-lts-" in out
        assert "os-release: changed" in out
        assert "VERSION_CODENAME: 'noble' -> 'resolute'" in out
        assert "apt sources: changed" in out
        assert "0 added, 0 removed, 1 upgraded" in out  # bash 5.2-1 -> 5.4-1
        # a diff is a result, not a failure — even an empty one exits 0

    def test_identical_states_exit_zero(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        make_finished_run(testing_dir)
        # same collected output twice: write post == pre
        run_dir = testing_dir / "runs" / "noble-lts-2026-12-11T09-00-00"
        (run_dir / "states" / "post.json").write_text(
            (run_dir / "states" / "pre.json").read_text(), encoding="utf-8")
        assert cli.main(["compare", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        assert "os-release: unchanged" in capsys.readouterr().out

    def test_json_output_is_machine_readable(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        make_finished_run(testing_dir)
        assert cli.main(["compare", "--json", "--dir", str(testing_dir)]) \
            == cli.EXIT_PASS
        diff = json.loads(capsys.readouterr().out)
        assert diff["os_release"]["changed"]["VERSION_CODENAME"] == \
            ["noble", "resolute"]
        assert diff["sources"]["changed"] is True
        assert diff["packages"]["upgraded"]["bash"] == ["5.2-1", "5.4-1"]

    def test_run_argument_selects_by_name_and_prefix(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        make_finished_run(testing_dir, "noble-lts-2026-12-11T09-00-00")
        make_finished_run(testing_dir, "noble-devel-2026-12-11T10-00-00")
        assert cli.main(
            ["compare", "--dir", str(testing_dir), "noble-devel"]
        ) == cli.EXIT_PASS
        assert "run noble-devel-2026-12-11T10-00-00" \
            in capsys.readouterr().out
        # no RUN argument: the newest run
        assert cli.main(["compare", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        assert "run noble-devel-2026-12-11T10-00-00" \
            in capsys.readouterr().out

    def test_missing_states_exit_two_with_a_clear_error(
        self, tmp_path, capsys
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        make_finished_run(testing_dir, with_states=False)
        assert cli.main(["compare", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "collected state not found" in err
        assert "states/pre.json" in err

    def test_no_runs_at_all_exits_two(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        assert cli.main(["compare", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        assert "no runs found" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# restore: switch a run's container to its recorded pre/post snapshot
# ---------------------------------------------------------------------------


def fabricate_restorable_run(
    testing_dir: Path,
    name: str = "noble-lts-2026-12-11T09-45-00",
    *,
    project: str = "uv-tests",
    instance: str | None = "uv-run01",
    snapshots: dict | None = None,
    finished: bool = True,
) -> Path:
    """A finished run whose state records a container and both
    snapshots (the restore verb's inputs)."""
    from upgrade_verify import state as run_state

    run_dir = testing_dir / "runs" / name
    run_dir.mkdir(parents=True)
    if snapshots is None:
        snapshots = {
            "pre": {"name": "pre-upgrade",
                    "created_at": "2026-12-11T09:50:00+00:00"},
            "post": {"name": "post-upgrade",
                     "created_at": "2026-12-11T09:55:00+00:00"},
        }
    run_state.write_state(run_dir, {
        "schema_version": 1,
        "run_id": name,
        "project": project,
        "pool": "workshop",
        "instance": instance,
        "started_at": "2026-12-11T09:45:13+00:00",
        "finished_at": "2026-12-11T09:59:00+00:00" if finished else None,
        "current_phase": "verdict",
        "phases": [],
        "verdict": "pass" if finished else None,
        "snapshots": snapshots,
    })
    return run_dir


class TestRestoreVerb:
    """restore {pre|post} against fabricated runs + fake LXD."""

    def _fake_connect(self, monkeypatch, tmp_path, tool_client):
        from upgrade_verify import lxd

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.setattr(
            lxd, "connect",
            lambda endpoint=None, project=None: tool_client)

    def _container(self, tool, name="uv-run01", *, running=True,
                   snapshots=("pre-upgrade", "post-upgrade"),
                   restore_errors=None):
        instance = tool.add_instance(
            name, status="Running" if running else "Stopped",
            restore_errors=restore_errors)
        instance.snapshot_names = list(snapshots)
        return instance

    def test_restore_pre_switches_to_the_pre_upgrade_snapshot(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        run_dir = fabricate_restorable_run(testing_dir)
        before = (run_dir / "state.json").read_bytes()
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._container(tool)
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "restored container 'uv-run01' to snapshot 'pre-upgrade' " \
            "(pre-upgrade, run noble-lts-2026-12-11T09-45-00)" in out
        assert ("restore", "pre-upgrade", True) in container.calls
        assert "LXD restarted it" in out  # the container was Running
        # non-destructive: the run's state is untouched
        assert (run_dir / "state.json").read_bytes() == before

    def test_restore_post_uses_the_post_upgrade_snapshot(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._container(tool)
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "post", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        assert ("restore", "post-upgrade", True) in container.calls
        out = capsys.readouterr().out
        assert "to snapshot 'post-upgrade' (post-upgrade" in out

    def test_restore_of_a_stopped_container_prints_no_restart_note(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._container(tool, running=False)
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        assert "restarted" not in capsys.readouterr().out

    def test_restore_defaults_to_the_newest_run(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir, "noble-lts-2026-12-11T09-45-00",
                                 instance="uv-old")
        fabricate_restorable_run(testing_dir, "noble-devel-2026-12-11T10-30-00",
                                 instance="uv-new")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        old = self._container(tool, "uv-old")
        new = self._container(tool, "uv-new")
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        assert ("restore", "pre-upgrade", True) in new.calls
        assert ("restore", "pre-upgrade", True) not in old.calls

    def test_restore_run_argument_selects_by_prefix(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir, "noble-lts-2026-12-11T09-45-00",
                                 instance="uv-old")
        fabricate_restorable_run(testing_dir, "noble-devel-2026-12-11T10-30-00",
                                 instance="uv-new")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        old = self._container(tool, "uv-old")
        self._container(tool, "uv-new")
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(
            ["restore", "pre", "--dir", str(testing_dir), "noble-lts"]
        ) == cli.EXIT_PASS
        assert ("restore", "pre-upgrade", True) in old.calls
        out = capsys.readouterr().out
        assert "run noble-lts-2026-12-11T09-45-00" in out

    def test_restore_run_flag_selects_the_named_run(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir, "noble-lts-2026-12-11T09-45-00",
                                 instance="uv-old")
        fabricate_restorable_run(testing_dir, "noble-devel-2026-12-11T10-30-00",
                                 instance="uv-new")
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        old = self._container(tool, "uv-old")
        new = self._container(tool, "uv-new")
        self._fake_connect(monkeypatch, tmp_path, tool)
        # --run is the flag form of the positional RUN argument
        assert cli.main(
            ["restore", "pre", "--run", "noble-devel",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        assert ("restore", "pre-upgrade", True) in new.calls
        assert ("restore", "pre-upgrade", True) not in old.calls
        out = capsys.readouterr().out
        assert "run noble-devel-2026-12-11T10-30-00" in out

    def test_restore_positional_and_run_flag_are_rejected_together(
        self, tmp_path, capsys
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        assert cli.main(
            ["restore", "pre", "noble-lts", "--run", "noble-devel",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade-verify: give the run either positionally or with " \
            "--run, not both" in err

    def test_restore_refuses_while_the_run_is_in_flight(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import lxd

        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir, finished=False)
        # the refusal must happen before any LXD contact at all
        def connect(endpoint=None, project=None):
            raise AssertionError("connect must not be called")

        monkeypatch.setattr(lxd, "connect", connect)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "still in flight" in err
        assert "wait for it to finish" in err

    def test_restore_rejects_a_run_without_that_snapshot(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        # the run failed between the two snapshots: only 'pre' exists
        fabricate_restorable_run(testing_dir, snapshots={
            "pre": {"name": "pre-upgrade",
                    "created_at": "2026-12-11T09:50:00+00:00"},
        })
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._container(tool, snapshots=("pre-upgrade",))
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "post", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "records no post-upgrade snapshot" in err
        assert "snapshot phase never completed" in err

    def test_restore_rejects_a_run_without_a_container(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir, instance=None)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        assert "provisioned no container" in capsys.readouterr().err

    def test_restore_clear_error_when_the_container_is_gone(
        self, tmp_path, capsys, monkeypatch
    ):
        # e.g. after 'clean': the run records the container, LXD no
        # longer has it
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "instance 'uv-run01' not found in project 'uv-tests'" in err
        assert "was it deleted" in err

    def test_restore_clear_error_when_the_snapshot_is_gone(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._container(tool, snapshots=("pre-upgrade",))
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "post", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "snapshot 'post-upgrade' does not exist on container " \
            "'uv-run01'" in err
        assert "available: pre-upgrade" in err

    def test_restore_no_runs_exits_two(self, tmp_path, capsys):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        assert "no runs found" in capsys.readouterr().err

    # -- copy-on-write pools (zfs) cannot roll back past a newer
    #    snapshot; the real-LXD wording is stable since LXD 4.0 -------

    ZFS_LINEAGE_ERROR = (
        'Failed restoring snapshot rootfs: Snapshot "pre-upgrade" cannot '
        "be restored due to subsequent snapshot(s). Set "
        "zfs.remove_snapshots to override"
    )

    def test_restore_pre_refused_past_a_newer_snapshot(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        self._container(tool, restore_errors=[self.ZFS_LINEAGE_ERROR])
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "cannot be restored due to subsequent snapshot" in err
        assert "--remove-newer-snapshots" in err
        assert "snapshot(s) on the container: post-upgrade" in err
        # without the flag nothing was deleted
        instance = tool.instances_map["uv-run01"]
        assert ("snapshot-delete", "post-upgrade", True) not in instance.calls
        assert instance.snapshot_names == ["pre-upgrade", "post-upgrade"]

    def test_restore_refusal_names_snapshots_the_run_did_not_record(
        self, tmp_path, capsys, monkeypatch
    ):
        # a snapshot created by hand also blocks a zfs rollback: the
        # refusal must name it too (not just the run's recorded one)
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        instance = self._container(
            tool,
            snapshots=("pre-upgrade", "post-upgrade", "manual-snap"),
            restore_errors=[self.ZFS_LINEAGE_ERROR],
        )
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert ("snapshot(s) on the container: post-upgrade, "
                "manual-snap") in err
        assert "remove any other listed snapshot manually" in err
        # the refused restore deleted nothing
        assert instance.snapshot_names == \
            ["pre-upgrade", "post-upgrade", "manual-snap"]

    def test_restore_pre_with_remove_newer_snapshots_deletes_post_first(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._container(tool)
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(
            ["restore", "pre", "--remove-newer-snapshots",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "removing newer snapshot(s) post-upgrade" in out
        assert ("snapshot-delete", "post-upgrade", True) in container.calls
        assert ("restore", "pre-upgrade", True) in container.calls
        assert container.snapshot_names == ["pre-upgrade"]

    def test_restore_post_with_remove_newer_snapshots_deletes_nothing(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._container(tool)
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(
            ["restore", "post", "--remove-newer-snapshots",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        # post-upgrade IS the newest snapshot: nothing to remove
        assert not [c for c in container.calls if c[0] == "snapshot-delete"]
        assert ("restore", "post-upgrade", True) in container.calls
        assert container.snapshot_names == ["pre-upgrade", "post-upgrade"]

    def test_restore_pre_with_flag_when_post_is_already_gone(
        self, tmp_path, capsys, monkeypatch
    ):
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        fabricate_restorable_run(testing_dir)
        tool = fake_lxd.FakeClient(project="uv-tests")
        tool.add_project("uv-tests")
        container = self._container(tool, snapshots=("pre-upgrade",))
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(
            ["restore", "pre", "--remove-newer-snapshots",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        assert ("restore", "pre-upgrade", True) in container.calls

    def test_restore_of_a_run_without_a_recorded_project_exits_two(
        self, tmp_path, capsys, monkeypatch
    ):
        from upgrade_verify import state as run_state

        testing_dir = tmp_path / "testing"
        run_dir = testing_dir / "runs" / "noble-lts-2026-12-11T09-45-00"
        run_dir.mkdir(parents=True)
        run_state.write_state(run_dir, {
            "run_id": run_dir.name, "instance": "uv-x",
            "finished_at": "2026-12-11T09:59:00+00:00", "phases": [],
            "snapshots": {"pre": {"name": "pre-upgrade"}},
        })
        tool = fake_lxd.FakeClient(project="uv-tests")
        self._fake_connect(monkeypatch, tmp_path, tool)
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        assert "records no LXD project" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# report: render a finished run as self-contained Markdown
# ---------------------------------------------------------------------------


def fabricate_reportable_run(
    testing_dir: Path,
    name: str = "noble-lts-2026-12-11T09-00-00",
    *,
    verdict: str = "pass",
    finished: bool = True,
) -> Path:
    """A finished run holding everything the report verb reads:
    ``state.json`` (manifest sha256, recorded invocation, effective
    sources, verdict), ``result.json`` and the archived
    ``manifest.yaml`` (INC-4)."""
    from upgrade_verify import report as report_module
    from upgrade_verify import state as run_state

    run_dir = testing_dir / "runs" / name
    run_dir.mkdir(parents=True)
    (run_dir / "logs").mkdir()
    manifest_text = (
        'image: "ubuntu:24.04"\n'
        "upgrade:\n"
        "  kind: lts\n"
        "  upgrader: published\n"
    )
    (run_dir / "manifest.yaml").write_text(manifest_text, encoding="utf-8")
    state = {
        "schema_version": run_state.STATE_SCHEMA_VERSION,
        "run_id": name,
        "invocation": ["upgrade-verify", "run", "--dir", str(testing_dir)],
        "manifest": {"path": str(testing_dir / "upgrade-test.yaml"),
                     "sha256": hashlib.sha256(
                         manifest_text.encode("utf-8")).hexdigest()},
        "image": "ubuntu:24.04",
        "project": "uv-tests", "pool": "workshop", "instance": "uv-x",
        "base_release": "24.04", "base_codename": "noble",
        "upgrade_kind": "lts", "upgrader": "published",
        "arch": "amd64",
        "started_at": "2026-12-11T09:00:00+00:00",
        "finished_at": "2026-12-11T09:42:00+00:00" if finished else None,
        "current_phase": "verdict" if finished else "upgrade",
        "verdict": verdict if finished else None,
        "phases": [],
        "checks": [], "assertions": [],
        "sources": {
            "requested": {"pockets": None, "components": None,
                          "ppas": [], "mirror": None, "proxy": None},
            "effective": {"pockets": ["release", "security", "updates"],
                          "components": ["main", "restricted"]},
        },
    }
    run_state.write_state(run_dir, state)
    if finished:
        result = report_module.build_result(state, run_dir)
        report_module.write_result(run_state.RunStore(run_dir), result)
    return run_dir


class TestReportVerb:
    """``report [RUN] [--output FILE]``: resolution and exit codes
    mirror ``status``; the rendered document is the result."""

    def test_report_help_lists_output_and_the_run_argument(self, capsys):
        assert cli.main(["report", "--help"]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "--output" in out
        assert "RUN" in out

    def test_renders_the_newest_finished_run_to_stdout(self, tmp_path,
                                                       capsys):
        fabricate_reportable_run(tmp_path,
                                 "noble-lts-2026-12-11T09-00-00")
        fabricate_reportable_run(tmp_path,
                                "noble-devel-2026-12-11T10-00-00")
        assert cli.main(["report", "--dir", str(tmp_path)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert out.startswith("# Upgrade verification: ")
        assert "run noble-devel-2026-12-11T10-00-00" in out
        assert "run noble-lts-2026-12-11T09-00-00" not in out

    def test_run_argument_selects_by_name_and_prefix(self, tmp_path, capsys):
        fabricate_reportable_run(tmp_path, "noble-lts-2026-12-11T09-00-00")
        fabricate_reportable_run(tmp_path, "noble-devel-2026-12-11T10-00-00")
        for ref in ("noble-lts-2026-12-11T09-00-00", "noble-lts"):
            assert cli.main(["report", "--dir", str(tmp_path), ref]) == \
                cli.EXIT_PASS
            out = capsys.readouterr().out
            assert "run noble-lts-2026-12-11T09-00-00" in out
            assert "noble-devel" not in out

    def test_ambiguous_reference_exits_two(self, tmp_path, capsys):
        fabricate_reportable_run(tmp_path, "noble-lts-2026-12-11T09-00-00")
        fabricate_reportable_run(tmp_path, "noble-devel-2026-12-11T10-00-00")
        assert cli.main(["report", "--dir", str(tmp_path), "noble"]) == \
            cli.EXIT_ERROR
        assert "ambiguous" in capsys.readouterr().err

    def test_no_runs_at_all_exits_two(self, tmp_path, capsys):
        assert cli.main(["report", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        assert "no runs found" in capsys.readouterr().err

    @pytest.mark.parametrize("verdict, word", [
        ("pass", "pass"),
        ("fail", "fail"),
        ("no_upgrade", "no upgrade available"),
        ("stopped", "interrupted"),
        ("aborted", "aborted"),
    ])
    def test_exit_zero_for_every_verdict_with_the_word_in_the_header(
        self, tmp_path, capsys, verdict, word
    ):
        # exit 0 whenever rendered — the verdict is stated, not encoded
        # in the exit code (spec A req 15)
        fabricate_reportable_run(tmp_path, verdict=verdict)
        assert cli.main(["report", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert out.startswith(
            f"# Upgrade verification: {word} — run ")

    def test_in_progress_run_exits_two_pointing_at_status_watch(
        self, tmp_path, capsys
    ):
        fabricate_reportable_run(tmp_path, finished=False)
        assert cli.main(["report", "--dir", str(tmp_path)]) == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "still in progress" in err
        assert "status --watch" in err
        assert capsys.readouterr().out == ""

    def test_unreadable_result_exits_two(self, tmp_path, capsys):
        run_dir = fabricate_reportable_run(tmp_path)
        (run_dir / "result.json").unlink()
        assert cli.main(["report", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "result not found" in err
        # a read failure, not an in-flight refusal
        assert "status --watch" not in err

    def test_corrupt_state_exits_two(self, tmp_path, capsys):
        run_dir = fabricate_reportable_run(tmp_path)
        (run_dir / "state.json").write_text("{oops", encoding="utf-8")
        assert cli.main(["report", "--dir", str(tmp_path)]) == \
            cli.EXIT_ERROR
        assert "not valid JSON" in capsys.readouterr().err

    def test_output_file_writes_the_file_and_prints_nothing(
        self, tmp_path, capsys
    ):
        fabricate_reportable_run(tmp_path)
        output = tmp_path / "run-report.md"
        assert cli.main(
            ["report", "--output", str(output), "--dir", str(tmp_path)]
        ) == cli.EXIT_PASS
        # --output FILE: the file carries the report, stdout stays empty
        assert capsys.readouterr().out == ""
        text = output.read_text(encoding="utf-8")
        assert text.startswith("# Upgrade verification: pass — run ")
        assert "## Reproduce" in text

    def test_output_dash_is_stdout(self, tmp_path, capsys):
        fabricate_reportable_run(tmp_path)
        assert cli.main(
            ["report", "--output", "-", "--dir", str(tmp_path)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert out.startswith("# Upgrade verification: ")

    def test_output_with_a_missing_parent_exits_two(self, tmp_path,
                                                    capsys):
        fabricate_reportable_run(tmp_path)
        missing = tmp_path / "no-such-dir" / "report.md"
        assert cli.main(
            ["report", "--output", str(missing), "--dir", str(tmp_path)]
        ) == cli.EXIT_ERROR
        assert "cannot write" in capsys.readouterr().err

    def test_report_modifies_no_run_artifact(self, tmp_path, capsys):
        run_dir = fabricate_reportable_run(tmp_path)
        before = {
            path.name: path.read_bytes()
            for path in sorted(run_dir.iterdir()) if path.is_file()
        }
        assert cli.main(["report", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        capsys.readouterr()
        after = {
            path.name: path.read_bytes()
            for path in sorted(run_dir.iterdir()) if path.is_file()
        }
        assert after == before  # read-only over the run directory

    def test_quiet_is_a_no_op(self, tmp_path, capsys):
        fabricate_reportable_run(tmp_path)
        assert cli.main(["report", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        plain = capsys.readouterr().out
        assert cli.main(
            ["report", "--quiet", "--dir", str(tmp_path)]
        ) == cli.EXIT_PASS
        # the rendered document IS the result — --quiet changes nothing
        assert capsys.readouterr().out == plain

    def test_verbose_writes_the_run_directory_to_stderr_only(
        self, tmp_path, capsys
    ):
        run_dir = fabricate_reportable_run(tmp_path)
        assert cli.main(
            ["report", "--verbose", "--dir", str(tmp_path)]
        ) == cli.EXIT_PASS
        captured = capsys.readouterr()
        assert f"run directory: {run_dir.resolve()}" in captured.err
        assert captured.out.startswith("# Upgrade verification: ")

    def test_report_composes_with_a_manifest_archive_missing(
        self, tmp_path, capsys
    ):
        run_dir = fabricate_reportable_run(tmp_path)
        (run_dir / "manifest.yaml").unlink()
        assert cli.main(["report", "--dir", str(tmp_path)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        # sha256 + the archive-missing note; still exit 0
        assert "manifest archive is missing" in out
        assert "sha256" in out

