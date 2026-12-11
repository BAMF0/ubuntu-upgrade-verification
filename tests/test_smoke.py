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
        watch = subprocess.run(
            _cli_argv("status", "--watch", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=240,
        )
        assert watch.returncode == 0, watch.stderr
        watch_out = watch.stdout
        # the watch started while provision was still running, so the
        # first render shows the live phase; the last shows the verdict
        assert "provision container (image: ubuntu:24.04)" in watch_out
        assert "running" in watch_out
        assert "verdict: aborted" in watch_out

        # -- the run finished with the clean, self-reported abort -------
        run_rc = run_proc.wait(timeout=120)
        run_out, run_err = run_proc.communicate()
        assert run_rc == cli.EXIT_FAIL
        assert "[✓]  1/14  provision container (image: ubuntu:24.04)" \
            in run_out
        assert "done" in run_out
        assert "base codename: noble" in run_out
        assert "aborted at phase 'hooks_after_provision'" in run_err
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
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert statuses["provision"] == "done"
        assert statuses["hooks_after_provision"] == "failed"
        assert statuses["upgrade"] == "skipped"
        assert sum(1 for s in statuses.values() if s == "skipped") == 12
        failed_entry = next(p for p in state["phases"]
                            if p["id"] == "hooks_after_provision")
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
        assert [e["status"] for e in phase_events] == [
            "running", "done",           # provision
            "running", "failed",         # after_provision hooks
            *["skipped"] * 12,           # the rest
        ]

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
