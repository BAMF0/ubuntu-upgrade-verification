"""Smoke tests against REAL LXD (pytest marker ``smoke``; proposal §8).

These bootstrap a UNIQUE temporary project and point the tool state
(``XDG_CONFIG_HOME``) at a temp directory, so they never touch the user's
real projects, the default ``upgrade-verifications`` project, or the
real ``~/.config/upgrade-verify/``. They assert the host is exactly as
found afterwards and clean up after themselves even on failure.

Run explicitly: ``.venv/bin/pytest -m smoke -q`` (requires lxd group
membership). The default ``pytest -q`` run deselects them.

* ``test_bootstrap_probe_and_clean`` (increment 3): project bootstrap,
  snapshot-capability probe, scaffolding ``clean``.
* ``test_run_provisions_and_status_watches`` (increment 4): a real
  ``run`` provisions an ubuntu:24.04 container, streams the checklist,
  and stops cleanly at the first unimplemented phase (verdict
  ``aborted``); separate ``status`` / ``status --watch`` invocations
  render the run from its state.json/events.jsonl — the watch runs
  concurrently with the run process.
* ``test_run_preconditions_baseline_and_reboot`` (increment 5): a real
  ``run`` walks the implemented phases — after_provision hooks, a
  deb822 sources change with effective-set read-back, package
  install+hold, the unattended baseline (apt update + full-upgrade,
  may download packages) and the stop/start reboot emulation — then
  aborts cleanly at the snapshot phase; the container is left in a
  clean apt state with /run cleared.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid

import pytest

from upgrade_verify import cli, config, lxd

#: zfs pool (fast snapshots); the README recommends persisting it.
POOL = "workshop"


@pytest.mark.smoke
def test_bootstrap_probe_and_clean(tmp_path, monkeypatch, capsys):
    # Tool state (probe cache + config.toml lookups) must stay in tmp.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    project = f"uv-smoke-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)
    try:
        # host-default derivation (this host: default project root disk
        # on the 'default' dir pool, eth0 on lxdbr0)
        assert lxd.host_default_pool(host_client) == "default"
        bridge = lxd.host_bridge(host_client)
        assert bridge == "lxdbr0"

        # bootstrap: project + configured default profile, idempotent
        lxd.ensure_project(tool_client, project, POOL, bridge)
        assert lxd.project_exists(tool_client, project)
        devices = tool_client.profiles.get("default").devices
        assert devices["root"]["pool"] == POOL
        assert devices["eth0"]["network"] == bridge

        # capability probe: cache miss -> empirical probe passes on zfs
        state_path = config.state_file()
        result = lxd.probe_pool(tool_client, POOL, state_path=state_path)
        assert result.capable is True
        assert result.cached is False
        assert result.driver == "zfs"
        # the scratch instance is gone and the result is cached
        assert lxd.project_instances(tool_client) == []
        again = lxd.probe_pool(tool_client, POOL, state_path=state_path)
        assert again.capable is True and again.cached is True
        # per-run preflight passes without raising
        lxd.check_pool_capability(tool_client, POOL, state_path=state_path)

        # leave a scratch instance behind so clean has real work
        lxd.create_instance(tool_client, "uv-smoke-scratch",
                            source={"type": "none"})
        assert len(lxd.project_instances(tool_client)) == 1

        # run the clean verb end-to-end against a manifest naming the
        # temp project; the pool comes from $UPV_POOL
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        (testing_dir / "upgrade-test.yaml").write_text(
            f"lxd:\n  project: {project}\n"
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n",
            encoding="utf-8",
        )
        monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
        assert cli.main(["clean", "--dir", str(testing_dir)]) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert f"cleaning LXD project '{project}'" in out
        assert "uv-smoke-scratch" in out
        assert f"LXD pool: {POOL} (from ${config.POOL_ENV_VAR} environment " \
               "variable)" in out
        assert not lxd.project_exists(tool_client, project)

        # idempotent: a second clean exits 0 and reports the absence
        assert cli.main(["clean", "--dir", str(testing_dir)]) == cli.EXIT_PASS
        out2 = capsys.readouterr().out
        assert "nothing to clean" in out2
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


def _cli_argv(*args: str) -> list[str]:
    """The tool as invoked from a separate process."""
    return [sys.executable, "-m", "upgrade_verify.cli", *args]


@pytest.mark.smoke
def test_run_provisions_and_status_watches(tmp_path, monkeypatch):
    """Increment 4 end-to-end against real LXD.

    ``run`` (subprocess) provisions a real ubuntu:24.04 container in a
    unique temp project on the zfs pool, streams the live checklist, and
    stops cleanly at the first unimplemented phase. While it is still
    running, a SECOND process runs ``status --watch`` and follows it
    live; afterwards a separate ``status`` renders the recorded state.
    The container is left running (the run's verdict is ``aborted``, not
    a failure of provisioning) and removed with the temp project.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = f"uv-smoke-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    (testing_dir / "upgrade-test.yaml").write_text(
        f"lxd:\n  project: {project}\n"
        'image: "ubuntu:24.04"\n'
        "upgrade:\n"
        "  kind: lts\n"
        "  upgrader: published\n",
        encoding="utf-8",
    )

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)

    try:
        # -- the run, as its own process --------------------------------
        run_proc = subprocess.Popen(
            _cli_argv("run", "--dir", str(testing_dir)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        runs_root = testing_dir / "runs"
        deadline = time.monotonic() + 120
        run_dir = None
        while time.monotonic() < deadline:
            entries = sorted(p for p in runs_root.glob("*") if p.is_dir()) \
                if runs_root.is_dir() else []
            if entries:
                run_dir = entries[-1]
                break
            assert run_proc.poll() is None, (
                "run exited before creating a run directory:\n"
                f"{run_proc.stderr.read()}"
            )
            time.sleep(0.2)
        assert run_dir is not None, "run directory never appeared"
        assert run_dir.name.startswith("noble-lts-")

        # -- a second process watches the live run ----------------------
        # (the run now walks the implemented phases through a REAL
        # baseline — apt update + full-upgrade — so the watch must be
        # prepared to follow it for minutes)
        watch = subprocess.run(
            _cli_argv("status", "--watch", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=1500,
        )
        assert watch.returncode == 0, watch.stderr
        watch_out = watch.stdout
        # the watch started while provision was still running, so the
        # first render shows the live phase; the last shows the verdict
        assert "provision container (image: ubuntu:24.04)" in watch_out
        assert "running" in watch_out
        assert "verdict: aborted" in watch_out

        # -- the run finished with the clean, self-reported abort -------
        run_rc = run_proc.wait(timeout=1500)
        run_out, run_err = run_proc.communicate()
        assert run_rc == cli.EXIT_FAIL
        assert "[✓]  1/14  provision container (image: ubuntu:24.04)" \
            in run_out
        assert "done" in run_out
        assert "base codename: noble" in run_out
        assert "aborted at phase 'snapshot_pre_upgrade'" in run_err
        assert "not implemented" in run_err
        assert "expected at the current stage" in run_err

        # -- coherent run state ------------------------------------------
        state = json.loads((run_dir / "state.json").read_text())
        assert state["run_id"] == run_dir.name
        assert state["verdict"] == "aborted"
        assert state["finished_at"]
        assert state["instance"].startswith("uv-")
        assert state["base_codename"] == "noble"  # from /etc/os-release
        assert state["base_release"] == "24.04"
        assert state["pool"] == POOL
        assert state["project"] == project
        assert state["manifest"]["sha256"]
        # the bare manifest's sources are untouched, but the effective
        # set is still read back and recorded
        assert state["sources"]["effective"]["pockets"] == [
            "backports", "release", "security", "updates",
        ]
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        for implemented in ("provision", "hooks_after_provision",
                            "preconditions", "baseline", "reboot_baseline",
                            "hooks_after_baseline"):
            assert statuses[implemented] == "done", implemented
        assert statuses["snapshot_pre_upgrade"] == "failed"
        assert statuses["upgrade"] == "skipped"
        assert sum(1 for s in statuses.values() if s == "skipped") == 7
        failed_entry = next(p for p in state["phases"]
                            if p["id"] == "snapshot_pre_upgrade")
        assert "not implemented" in failed_entry["error"]
        assert (run_dir / "logs").is_dir()

        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        assert events[0]["type"] == "phase"
        assert events[0]["phase"] == "provision"
        assert events[0]["status"] == "running"
        assert events[-1]["type"] == "run"
        assert events[-1]["verdict"] == "aborted"
        phase_events = [e for e in events if e["type"] == "phase"]
        assert [e["status"] for e in phase_events[:12]] == \
            ["running", "done"] * 6                 # the implemented phases
        assert [e["status"] for e in phase_events[12:14]] == \
            ["running", "failed"]                   # snapshot (not implemented)
        assert [e["status"] for e in phase_events[14:]] == \
            ["skipped"] * 7                         # the rest

        # -- the container really exists and runs in the temp project ---
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        assert instances[0].name == state["instance"]
        assert lxd.instance_status(instances[0]) == "Running"

        # -- a separate status invocation renders the finished run ------
        status = subprocess.run(
            _cli_argv("status", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=60,
        )
        assert status.returncode == 0, status.stderr
        assert "noble-lts-" in status.stdout
        assert "[✓]  1/14  provision container (image: ubuntu:24.04)" \
            in status.stdout
        assert "verdict: aborted" in status.stdout
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_run_preconditions_baseline_and_reboot(tmp_path, monkeypatch):
    """Increment 5 end-to-end against real LXD.

    ``run`` (subprocess) provisions ubuntu:24.04 in a unique temp
    project on the zfs pool, runs a no-op after_provision hook (which
    also drops a marker into /run), disables the backports pocket in
    the container's deb822 sources, installs and holds a package, runs
    the unattended baseline (apt update + apt full-upgrade — this may
    download packages), performs the stop/start reboot emulation, runs
    an after_baseline hook, and then aborts cleanly at the snapshot
    phase (not implemented until increment 6). The run's state must be
    coherent, the logs complete, the container in a clean apt state
    with /run cleared by the reboot.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = f"uv-smoke-{os.getpid()}-{uuid.uuid4().hex[:8]}"

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    (testing_dir / "upgrade-test.yaml").write_text(
        f"lxd:\n"
        f"  project: {project}\n"
        'image: "ubuntu:24.04"\n'
        "upgrade:\n"
        "  kind: lts\n"
        "  upgrader: published\n"
        "hooks:\n"
        "  after_provision:\n"
        "    - \"echo provision-hook-ok; touch /run/uv-smoke-hook-marker\"\n"
        "  after_baseline:\n"
        "    - \"echo baseline-hook-ok\"\n"
        "sources:\n"
        "  pockets:\n"
        "    disable: [backports]\n"
        "packages:\n"
        "  install: [sl]\n"
        "  hold: [sl]\n",
        encoding="utf-8",
    )

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)

    try:
        # -- the run, as its own process (baseline may download) -----
        run = subprocess.run(
            _cli_argv("run", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=1500,
        )
        assert run.returncode == cli.EXIT_FAIL  # aborted, not failed
        assert "aborted at phase 'snapshot_pre_upgrade'" in run.stderr
        assert "not implemented" in run.stderr
        # the implemented phases all completed on the live checklist
        assert "[✓]  1/14  provision container (image: ubuntu:24.04)" \
            in run.stdout
        assert "[✓]  2/14  after_provision hooks (1 command)" in run.stdout
        assert "[✓]  3/14  preconditions (flavour seed, sources, " \
            "packages)" in run.stdout
        assert "[✓]  4/14  baseline (apt update && apt full-upgrade)" \
            in run.stdout
        assert "[✓]  5/14  reboot emulation (container stop/start)" \
            in run.stdout
        assert "[✓]  6/14  after_baseline hooks (1 command)" in run.stdout
        assert "base codename: noble" in run.stdout

        # -- coherent run state ----------------------------------------
        runs = sorted(p for p in (testing_dir / "runs").iterdir())
        assert len(runs) == 1
        run_dir = runs[0]
        assert run_dir.name.startswith("noble-lts-")
        state = json.loads((run_dir / "state.json").read_text())
        assert state["run_id"] == run_dir.name
        assert state["verdict"] == "aborted"
        assert state["finished_at"]
        assert state["base_codename"] == "noble"
        assert state["instance"].startswith("uv-")
        # requested + effective sources sets recorded for the result JSON
        assert state["sources"]["requested"]["pockets"]["disable"] \
            == ["backports"]
        assert state["sources"]["effective"]["pockets"] \
            == ["release", "security", "updates"]
        assert state["sources"]["effective"]["components"] == [
            "main", "multiverse", "restricted", "universe",
        ]
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        for implemented in ("provision", "hooks_after_provision",
                            "preconditions", "baseline", "reboot_baseline",
                            "hooks_after_baseline"):
            assert statuses[implemented] == "done", implemented
        assert statuses["snapshot_pre_upgrade"] == "failed"
        assert "not implemented" in next(
            p["error"] for p in state["phases"]
            if p["id"] == "snapshot_pre_upgrade")
        assert sum(1 for s in statuses.values() if s == "skipped") == 7

        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        assert events[-1] == {"ts": events[-1]["ts"], "type": "run",
                              "status": "finished", "verdict": "aborted"}

        # -- per-phase logs ---------------------------------------------
        logs = run_dir / "logs"
        hook1 = (logs / "hooks" / "after_provision.1.log").read_text()
        assert "provision-hook-ok" in hook1
        assert "exit code: 0" in hook1
        assert "baseline-hook-ok" in \
            (logs / "hooks" / "after_baseline.1.log").read_text()
        sources_before = (logs / "sources.before.txt").read_text()
        sources_after = (logs / "sources.after.txt").read_text()
        assert "noble-backports" in sources_before
        assert "noble-backports" not in sources_after
        assert "noble-security" in sources_after  # untouched stanza intact
        packages_log = (logs / "packages.log").read_text()
        assert "$ apt-get -y install sl" in packages_log
        assert "$ apt-mark hold sl" in packages_log
        baseline_log = (logs / "baseline.log").read_text()
        assert "$ apt-get update" in baseline_log
        assert "$ apt-get -y full-upgrade" in baseline_log
        assert baseline_log.count("exit code: 0") == 2
        assert (logs / "reboot.log").is_file()

        # -- the container really is in the expected state -------------
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        instance = instances[0]
        assert instance.name == state["instance"]
        assert lxd.instance_status(instance) == "Running"

        def in_container(command: str) -> lxd.CommandResult:
            return lxd.run_command(instance, ["sh", "-c", command])

        # the hook's /run marker was cleared by the reboot emulation
        assert in_container("test ! -e /run/uv-smoke-hook-marker"
                            ).exit_code == 0
        # the requested package is installed and held (a held package's
        # want-flag is 'hold', so dpkg-query reports 'hold ok installed')
        assert in_container("dpkg-query -W -f='${Status}' sl"
                            ).stdout.strip() == "hold ok installed"
        assert in_container("apt-mark showhold").stdout.strip() == "sl"
        # clean apt/dpkg state after the baseline
        assert in_container("dpkg --audit").stdout.strip() == ""
        assert in_container("apt-get check").exit_code == 0
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"
