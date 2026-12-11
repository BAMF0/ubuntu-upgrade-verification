"""Tests for CLI parsing: verbs, flags, exit codes, run and status (no real LXD)."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from upgrade_verify import cli, config
from tests import fake_lxd
from tests.conftest import FIXTURES, MINIMAL_MANIFEST_YAML, write_manifest

VERBS = ["run", "status", "restore", "compare", "clean"]
GLOBAL_FLAGS = ["--dir", "--manifest", "--pool"]
#: Verbs that are still not-implemented stubs (clean landed in inc. 3;
#: run and status landed in inc. 4).
STUB_VERBS = ["restore", "compare"]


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
        {"id": "preconditions", "title": "preconditions (flavour seed, sources, packages)",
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


# ---------------------------------------------------------------------------
# run (real pipeline against fake LXD)
# ---------------------------------------------------------------------------


class TestRunVerb:
    """The full non-dry run against the fake pylxd client.

    Provision through the post-upgrade reboot emulation really execute
    (fake instance create/start/exec/snapshot); the run then stops
    cleanly at the first not-yet-implemented phase (``health_probe``,
    increment 7) with verdict ``aborted``, exit code 1, and coherent
    state/events.

    The fake container's scripted exec results make the upgrade attempt
    succeed: after the provision/preconditions reads are consumed, the
    instance's default exec result reports the detached runner's rc file
    as present with exit code 0, which is exactly what the poll loop's
    first tick reads.
    """

    def _fake_connect(self, monkeypatch, tmp_path, tool_client, host):
        from upgrade_verify import lxd

        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv(config.POOL_ENV_VAR, raising=False)

        def connect(endpoint=None, project=None):
            return host if project is None else tool_client

        monkeypatch.setattr(lxd, "connect", connect)

    def _tool_client(self, project="uv-tests"):
        fixture = (FIXTURES / "ubuntu.sources").read_text(encoding="utf-8")
        return fake_lxd.FakeClient(
            project=project,
            # scripted: /etc/os-release + the two sources reads; after
            # those, every exec reports the runner's rc file as
            # "uv-rc:0" with exit code 0 (baseline apt, reboot markers,
            # no-op preflight, launch, the poll's rc read…)
            create_instance_kwargs={
                "stdout": "uv-rc:0\n",
                "exec_results": [
                    fake_lxd.FakeExecResult(0, "noble\n"),  # /etc/os-release
                    fake_lxd.FakeExecResult(0, fixture),     # sources read
                    fake_lxd.FakeExecResult(0, fixture),    # sources read-back
                ],
            },
        )

    def test_run_walks_the_implemented_phases_then_aborts_cleanly(
        self, tmp_path, capsys, monkeypatch
    ):
        # the minimal manifest: every implemented phase is a no-op-ish
        # happy path against the fake container, so the run walks all
        # eleven of them and stops at the first not-yet-implemented one
        manifest_dir = tmp_path / "testing"
        manifest_dir.mkdir()
        write_manifest(manifest_dir, MINIMAL_MANIFEST_YAML)

        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                            fake_lxd.host_client())
        code = cli.main(["run", "--dir", str(manifest_dir)])
        assert code == cli.EXIT_FAIL

        captured = capsys.readouterr()
        out, err = captured.out, captured.err
        # streamed checklist: the implemented phases done, abort at probes
        assert "starting run noble-lts-" in out
        assert "provision container (image: ubuntu:24.04)" in out
        assert "baseline (apt update && apt full-upgrade)" in out
        assert "reboot emulation (container stop/start)" in out
        assert "snapshot pre-upgrade" in out
        assert "upgrade (attempts: 1)" in out
        assert "snapshot post-upgrade" in out
        assert "aborted at phase 'health_probe'" in err
        assert "not implemented" in err
        assert "expected at the current stage" in err
        # the upgrade sub-steps streamed nested under the upgrade phase
        assert "        - upgrade process exited with code 0" in out

        # run directory + files
        runs = sorted((manifest_dir / "runs").iterdir())
        assert len(runs) == 1
        run_dir = runs[0]
        assert run_dir.name.startswith("noble-lts-")
        assert (run_dir / "logs" / "baseline.log").is_file()
        # the upgrade attempt archived its (final) attempt logs
        assert (run_dir / "logs" / "attempt-1" / "rc").read_text() == "0\n"
        assert (run_dir / "logs" / "attempt-1" / "preflight.log"
                ).read_text().startswith("$ do-release-upgrade -c")

        # coherent state: eleven phases done, abort point failed, rest
        # skipped
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "aborted"
        assert state["finished_at"]
        assert state["instance"] in tool.instances_map
        assert state["base_codename"] == "noble"  # from /etc/os-release
        assert state["pool"] == "default"  # fake host default (dir pool)
        assert state["project"] == "upgrade-verifications"  # manifest default
        assert state["manifest"]["sha256"]
        # the preconditions phase recorded the effective sources set
        assert state["sources"]["effective"]["pockets"] == [
            "backports", "release", "security", "updates",
        ]
        # increment 6: snapshots + the upgrade record
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert state["snapshots"]["post"]["name"] == "post-upgrade"
        upgrade = state["upgrade"]
        assert upgrade["argv"] == ["do-release-upgrade", "-f",
                                   "DistUpgradeViewNonInteractive"]
        assert upgrade["attempts_used"] == 1
        assert upgrade["retried"] is False
        assert upgrade["exit_code"] == 0
        assert upgrade["attempts"][0]["outcome"] == "success"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        for implemented in ("provision", "hooks_after_provision",
                            "preconditions", "baseline", "reboot_baseline",
                            "hooks_after_baseline", "snapshot_pre_upgrade",
                            "upgrade", "snapshot_post_upgrade",
                            "hooks_after_upgrade", "reboot_post_upgrade"):
            assert statuses[implemented] == "done", implemented
        assert statuses["health_probe"] == "failed"
        assert "not implemented" in \
            next(p["error"] for p in state["phases"]
                 if p["id"] == "health_probe")
        assert sum(1 for s in statuses.values() if s == "skipped") == 2

        # coherent events: running/done ×11, then the abort + skips;
        # the upgrade's sub-step events are nested under its phase
        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        phase_events = [e for e in events if e["type"] == "phase"]
        assert [e["status"] for e in phase_events[:22]] == \
            ["running", "done"] * 11
        assert [e["status"] for e in phase_events[22:24]] == \
            ["running", "failed"]
        assert [e["status"] for e in phase_events[24:]] == ["skipped"] * 2
        substeps = [e for e in events if e["type"] == "substep"]
        assert substeps and all(e["phase"] == "upgrade" for e in substeps)
        assert substeps[-1]["substep"] == "finished"
        assert events[-1]["type"] == "run"
        assert events[-1]["verdict"] == "aborted"

        # the status verb renders the same run from its state
        assert cli.main(["status", "--dir", str(manifest_dir)]) == cli.EXIT_PASS
        status_out = capsys.readouterr().out
        assert "verdict: aborted" in status_out
        assert "- upgrade process exited with code 0" in status_out

    def test_run_exit_code_is_exactly_one(self, tmp_path, manifest_dir,
                                          capsys, monkeypatch):
        self._fake_connect(monkeypatch, tmp_path, self._tool_client(),
                           fake_lxd.host_client())
        assert cli.main(["run", "--dir", str(manifest_dir)]) == 1

    def test_run_creates_a_unique_instance_per_invocation(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        cli.main(["run", "--dir", str(manifest_dir)])
        capsys.readouterr()
        first = tool.instances.created[0].name
        cli.main(["run", "--dir", str(manifest_dir)])
        capsys.readouterr()
        second = tool.instances.created[1].name
        assert first != second
        # the second invocation waited out the same-second collision
        assert len(list((manifest_dir / "runs").iterdir())) == 2

    def test_run_records_pool_from_the_environment(
        self, tmp_path, manifest_dir, capsys, monkeypatch
    ):
        tool = self._tool_client()
        self._fake_connect(monkeypatch, tmp_path, tool,
                           fake_lxd.host_client())
        monkeypatch.setenv(config.POOL_ENV_VAR, "workshop")
        assert cli.main(["run", "--dir", str(manifest_dir)]) == cli.EXIT_FAIL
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
