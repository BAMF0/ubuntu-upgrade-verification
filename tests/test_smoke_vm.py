"""VM-mode smoke test against REAL LXD (pytest marker ``smoke_vm``).

Opt-in and excluded from both the default run and ``-m smoke``: it
creates a real LXD *virtual machine* (needs /dev/kvm) on the dedicated
``upgrade-verify`` pool — never the ``workshop`` or ``default`` pools —
inside a unique temporary project, and points the tool state at a temp
``XDG_CONFIG_HOME``. It asserts the host is exactly as found afterwards
and cleans up after itself even on failure.

Run explicitly: ``.venv/bin/pytest -m smoke_vm -q`` (requires lxd group
membership; ~6–10 min: VM boot + cloud-init + a real baseline).

What it verifies (the VM counterpart of the container smoke's
timeout-and-retry test):

* the bootstrap snapshot-capability probe runs in VM mode and caches
  under the ``|vm`` key on the ``upgrade-verify`` pool;
* ``lxd.type: vm`` provisions a virtual machine with the fixed sizing
  (root disk 20GiB pinned on the root device — verified inside the
  guest), waits for the LXD agent and for cloud-init, and the pipeline
  runs unchanged otherwise;
* the stub upgrader (installed by an ``after_baseline`` hook, exactly
  like the container smoke) sleeps past the per-attempt deadline on
  attempt 1 → the attempt's logs are archived, the pre-upgrade
  snapshot is restored (stop → restore → start → agent-wait: the VM
  comes back BOOTED and AGENT-ALIVE — the test execs into it right
  after the retry started), and attempt 2 succeeds once the test flips
  the ``/run`` mode file;
* the restore really reverted attempt 1's root-fs writes (the stub's
  attempt counter re-reads as 1);
* the verdict is ``pass`` with all checks green, both snapshots exist
  and the VM is Running at the end.
"""

from __future__ import annotations

import json
import subprocess
import time

import pytest

from upgrade_verify import cli, config, lxd
from tests.test_smoke import (
    _cli_argv,
    _force_delete_project_with_retries,
    _smoke_project,
    _wait_for_run_dir,
    stub_hook,
)

#: The dedicated VM-capable pool for this smoke (the tool config
#: persists it too); `workshop` and `default` must stay untouched.
POOL = "upgrade-verify"

#: Per-attempt upgrade timeout: long enough for the stub to launch and
#: start polling, short enough to keep the smoke's wall time bounded.
UPGRADE_TIMEOUT = "20s"


@pytest.mark.smoke_vm
def test_vm_stub_upgrade_timeout_retry_and_restore(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    (testing_dir / "upgrade-test.yaml").write_text(
        f"lxd:\n"
        f"  project: {project}\n"
        f"  type: vm\n"
        'image: "ubuntu:24.04"\n'
        "upgrade:\n"
        "  kind: lts\n"
        "  upgrader: published\n"
        "hooks:\n"
        f"  after_baseline:\n    - \"{stub_hook(ok_mode=False)}\"\n"
        "  after_upgrade:\n    - \"echo after-upgrade-hook-ok\"\n"
        "retries: 1\n"
        f"timeouts:\n  upgrade: {UPGRADE_TIMEOUT}\n",
        encoding="utf-8",
    )

    host_client = lxd.connect()
    before_projects = sorted(p.name for p in host_client.projects.all())
    before_volumes = sorted(
        volume.name for volume in
        host_client.storage_pools.get(POOL).volumes.all()
    )
    tool_client = lxd.connect(project=project)
    run_proc = None
    try:
        run_proc = subprocess.Popen(
            _cli_argv("run", "--dir", str(testing_dir)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        run_dir = _wait_for_run_dir(testing_dir, run_proc)
        state_path = run_dir / "state.json"

        def read_state():
            return json.loads(state_path.read_text())

        # -- the VM appears and boots; wait for attempt 1 to run -------
        def vm_probe(instance) -> bool:
            """True once the stub's attempt counter file exists. Exec
            fails while the VM is mid-start (reboot emulations, the
            retry's restore) — expected, never abort the poll."""
            try:
                return lxd.run_command(instance, ["sh", "-c",
                        "test -f /var/log/dist-upgrade/uv-attempt"]
                ).exit_code == 0
            except Exception:
                return False

        instance = None
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            assert run_proc.poll() is None, \
                f"run exited early:\n{run_proc.stderr.read()}"
            state = read_state()
            if state.get("instance"):
                instances = lxd.project_instances(tool_client)
                if instances:
                    assert len(instances) == 1
                    instance = instances[0]
                    if vm_probe(instance):
                        break
            time.sleep(1.0)
        assert instance is not None, "the virtual machine never appeared"
        assert instance.type == "virtual-machine"
        state = read_state()
        assert state["instance_type"] == "virtual-machine"
        # the stub's counter exists: attempt 1 (or already the retry) is
        # running inside the VM — flipping the mode file any earlier
        # would let attempt 1 succeed and defeat the forced-retry scenario
        assert vm_probe(instance), (
            "the stub upgrader never started within the wait budget "
            "(provision/baseline too slow?)"
        )

        # -- the VM root disk really got the fixed 20GiB ---------------
        root_disk = lxd.run_command(instance, ["sh", "-c",
            "lsblk -bdno SIZE | sort -n | tail -1"]).stdout.strip()
        assert int(root_disk) == 20 * 1024 ** 3, (
            f"the VM root disk must be pinned to 20GiB, got {root_disk} "
            "bytes"
        )

        # attempt 1's stub is now sleeping past its 20s deadline. WAIT
        # FOR THE RETRY: attempt 1 times out, its logs are archived, the
        # pre-upgrade snapshot restore stops the VM, restores, starts it
        # again and waits for the agent — then attempt 2's stub starts
        # polling (the counter file, reverted by the restore, re-appears).
        attempt2 = time.monotonic() + 300
        while time.monotonic() < attempt2:
            assert run_proc.poll() is None, \
                f"run exited early:\n{run_proc.stderr.read()}"
            state = read_state()
            if state.get("upgrade", {}).get("attempts_used", 0) >= 2 \
                    and vm_probe(instance):
                break
            time.sleep(1.0)
        # the retry's restore left the VM BOOTED and AGENT-ALIVE: this
        # exec (and the stub's own relaunch before it) only works with
        # the agent up — flip the mode file NOW; the running attempt-2
        # stub takes the ok branch and exits 0.
        for remaining_attempts in range(3):
            try:
                flip = lxd.run_command(
                    instance, ["sh", "-c", "echo ok > /run/uv-mode"])
                break
            except Exception:
                assert remaining_attempts < 2, \
                    "the VM's agent never answered after the restore"
                time.sleep(5.0)
        assert flip.exit_code == 0

        # -- the run finishes (attempt 2 succeeds; probe, checks,
        #    verdict all complete) --------------------------------------
        run_rc = run_proc.wait(timeout=1200)
        run_out, run_err = run_proc.communicate()
        assert run_rc == cli.EXIT_PASS, run_err
        assert "[✓]  1/14  provision virtual machine (image: ubuntu:24.04)" \
            in run_out
        assert "instance: virtual machine (root disk 20GiB, memory 4GiB)" \
            in run_out
        assert "verdict: pass" in run_out

        state = read_state()
        assert state["verdict"] == "pass"
        assert state["instance_type"] == "virtual-machine"
        assert state["pool"] == POOL
        upgrade = state["upgrade"]
        assert upgrade["attempts_used"] == 2
        assert upgrade["retried"] is True
        assert upgrade["exit_code"] == 0
        first, second = upgrade["attempts"]
        assert first["outcome"] == "failed"
        assert f"timed out after {UPGRADE_TIMEOUT}" in first["error"]
        assert second["outcome"] == "success"
        assert second["exit_code"] == 0
        assert {c["status"] for c in state["checks"]} == {"pass"}
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert state["snapshots"]["post"]["name"] == "post-upgrade"

        # -- the bootstrap probe cached under the |vm key --------------
        probe_cache = config.read_state(config.state_file())["probe_cache"]
        vm_entry = probe_cache[f"{lxd.server_version(host_client)}"
                               f"|{POOL}|vm"]
        assert vm_entry["capable"] is True

        # -- per-attempt logs: attempt 1 archived BEFORE the restore ---
        logs = run_dir / "logs"
        rc1 = (logs / "attempt-1" / "rc").read_text()
        assert rc1.startswith(f"unknown (upgrade attempt timed out "
                              f"after {UPGRADE_TIMEOUT})")
        assert not (logs / "attempt-1" / "main.log").exists()
        assert (logs / "attempt-2" / "rc").read_text() == "0\n"
        main2 = (logs / "attempt-2" / "main.log").read_text()
        assert "Upgrading from noble to resolute" in main2
        assert "cache.commit() returned True" in main2
        assert "after-upgrade-hook-ok" in \
            (logs / "hooks" / "after_upgrade.1.log").read_text()

        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        messages = [e["msg"] for e in events if e["type"] == "log"]
        assert messages.index(
            "attempt 1 logs archived to logs/attempt-1/"
        ) < messages.index(
            "attempt 2/2: restoring the pre-upgrade snapshot first "
            "(the failed attempt's logs were archived before this restore)"
        ) < messages.index("attempt 2 logs archived to logs/attempt-2/")

        # -- the VM: snapshots exist, Running, the restore really
        #    reverted attempt 1's root-fs write ------------------------
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        assert instances[0].name == state["instance"]
        assert lxd.instance_status(instances[0]) == "Running"
        assert instance.type == "virtual-machine"
        snapshot_names = lxd.list_snapshot_names(instances[0])
        assert "pre-upgrade" in snapshot_names
        assert "post-upgrade" in snapshot_names
        counter = lxd.run_command(instances[0], ["sh", "-c",
                "cat /var/log/dist-upgrade/uv-attempt"]).stdout.strip()
        assert counter == "1", (
            "the retry must have restored the pre-upgrade snapshot "
            "(attempt 2 would have counted to 2 without the restore); "
            f"got {counter!r}"
        )
        # the stub's release identity is in place (agent alive post-run)
        assert lxd.run_command(instances[0], ["sh", "-c",
            ". /etc/os-release && echo $VERSION_CODENAME"]
        ).stdout.strip() == "resolute"

        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "pass"
        assert result["upgrades"] == {"attempts": 2, "retried": True}
    finally:
        # self-cleaning safety net (a VM can be mid start/stop when a
        # failing test aborts the run process — same retry recipe as
        # the container smokes).
        if run_proc is not None and run_proc.poll() is None:
            run_proc.terminate()
            try:
                run_proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                run_proc.kill()
                run_proc.wait(timeout=30)
        _force_delete_project_with_retries(tool_client, project)

    # -- the host is exactly as found ------------------------------------
    after_projects = sorted(p.name for p in host_client.projects.all())
    assert after_projects == before_projects, "host must be left as found"
    after_volumes = sorted(
        volume.name for volume in
        host_client.storage_pools.get(POOL).volumes.all()
    )
    assert after_volumes == before_volumes, (
        f"the {POOL} pool must be left exactly as found "
        f"(before: {before_volumes}, after: {after_volumes})"
    )
