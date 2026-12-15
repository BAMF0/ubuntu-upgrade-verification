"""Smoke tests against REAL LXD (pytest marker ``smoke``; proposal §8).

These bootstrap a UNIQUE temporary project and point the tool state
(``XDG_CONFIG_HOME``) at a temp directory, so they never touch the user's
real projects, the default ``upgrade-verifications`` project, or the
real ``~/.config/upgrade-verify/``. They assert the host is exactly as
found afterwards and clean up after themselves even on failure.

Run explicitly: ``uv run pytest -m smoke -q`` (requires lxd group
membership). The default ``pytest -q`` run deselects them.

The upgrade phase runs a STUB upgrader (proposal §8: "run a stub
upgrader … without a real release upgrade") — a shell script installed
into the container as ``/usr/local/bin/do-release-upgrade`` by an
``after_baseline`` hook (ahead of ``/usr/bin`` in PATH, so the tool's
derived subject command and its ``-c`` no-op preflight both hit the
stub; the real one is untouched inside the disposable container). The
stub never touches apt/dpkg — it writes the upgrader's real main.log
marker lines (§2.4) and exits 0, or sleeps to force a per-attempt
timeout. A REAL release-upgrade smoke lives in the separate opt-in
script ``tests/real_upgrade_smoke.py`` (not collected by pytest).

* ``test_bootstrap_probe_and_clean`` (increment 3; clean updated to
  ``--all`` in increment 8): project bootstrap, snapshot-capability
  probe, whole-project ``clean --all``.
* ``test_run_provisions_and_status_watches`` (increment 4): a real
  ``run`` provisions an ubuntu:24.04 container, streams the checklist,
  and — with increment 7 in place — completes all sixteen phases with
  verdict ``pass``; separate ``status`` / ``status --watch``
  invocations render the run from its state.json/events.jsonl — the
  watch runs concurrently with the run process.
* ``test_run_preconditions_baseline_and_reboot`` (increment 5): a real
  ``run`` walks the increment-5 phases — after_provision hooks, a
  deb822 sources change with effective-set read-back, package
  install+hold, the unattended baseline (apt update + full-upgrade,
  may download packages) and the stop/start reboot emulation — then
  continues through the upgrade, the post-upgrade reboot, the health
  probe and the checks to a ``pass`` verdict; the container is left
  in a clean apt state.
* ``test_run_upgrade_timeout_retry_and_snapshots`` (increment 6): a
  FORCED per-attempt timeout (the stub sleeps), then a RETRY from the
  pre-upgrade snapshot (the stub succeeds on attempt 2 once the test
  flips a /run mode file mid-attempt — tmpfs survives the snapshot
  restore): per-attempt logs archived for both attempts (attempt 1
  BEFORE the restore), upgrade sub-steps parsed from main.log,
  pre/post snapshots on the container, coherent state/events, the
  after_upgrade hook run, and the post-upgrade reboot clearing /run.
* ``test_run_failing_variant_and_compare`` (increment 7): a
  declarative assertion that cannot hold (a package never installed)
  drives the verdict to ``fail`` with exit code 1 and a result.json
  naming the failing assertion; the ``compare`` verb then diffs the
  run's collected pre/post states (os-release and sources rewritten by
  the stub, package set unchanged).
* ``test_restore_and_clean`` (increment 8): ``restore pre``/``post``
  switch the finished run's container between its snapshots (the
  stub's release identity reverts to noble and reapplies to resolute;
  a post-run marker vanishes with the restore), then the run-scoped
  ``clean`` default removes the run's container and the now-empty
  project — idempotently on a second call, and with a clear error from
  ``restore`` once the container is gone.
* ``test_flavour_seed_caches_and_clean_cache_removes`` (spec F): the
  flavour phase installs a tiny seed unattended (debconf preseed +
  dpkg conf options, captured to ``logs/flavour.log``) and publishes
  the seeded container as a local image keyed by (base fingerprint,
  flavour); a second run provisions from that image and skips the
  install; plain ``clean`` keeps the image, ``clean --cache`` removes
  it.
"""

from __future__ import annotations

import base64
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


# ---------------------------------------------------------------------------
# The stub upgrader (proposal §8): installed by an after_baseline hook
# ---------------------------------------------------------------------------

#: The stub do-release-upgrade. ``-c`` (the tool's no-op preflight)
#: reports a release available; the upgrade itself appends the §2.4
#: marker lines to the upgrader's real log path, EMULATES the release
#: upgrade's observable effects (rewrites /etc/os-release to the
#: 26.04/resolute identity and the apt sources suites — so the
#: increment-7 checks have something real to verify) and either exits 0
#: (once ``/run/uv-mode`` contains "ok") or polls for the mode file
#: past any attempt deadline, forcing the timeout path. Polling for the
#: mode (instead of reading it once) matters: LXD's snapshot restore of
#: a running container internally restarts it and WIPES ``/run`` (probe-
#: verified on 6.10.3), so a mode file written before the retry's
#: launch does not survive — the test flips it while the retry's stub
#: process is already running. The attempt counter on the root fs
#: proves the restore really reverted the previous attempt's writes.
STUB_DO_RELEASE_UPGRADE = """\
#!/bin/sh
if [ "$1" = "-c" ]; then
  echo "New release '26.04' available."
  echo "Run 'do-release-upgrade' to upgrade to it."
  exit 0
fi
mkdir -p /var/log/dist-upgrade
n=$(($(cat /var/log/dist-upgrade/uv-attempt 2>/dev/null || echo 0)+1))
echo "$n" > /var/log/dist-upgrade/uv-attempt
i=0
while [ "$(cat /run/uv-mode 2>/dev/null)" != "ok" ]; do
  i=$((i+1))
  if [ "$i" -gt 300 ]; then
    echo "stub upgrade timed out waiting for the ok mode"
    exit 1
  fi
  sleep 1
done
now() { date "+%Y-%m-%d %H:%M:%S,%3N"; }
{
  echo "$(now) INFO release-upgrader version '1:26.04.1' started"
  echo "$(now) DEBUG Using 'DistUpgradeViewNonInteractive' view"
  echo "$(now) DEBUG Upgrading from noble to resolute"
  echo "$(now) DEBUG openCache()"
  echo "$(now) DEBUG updateDeb822Sources()"
  echo "$(now) DEBUG About to apply the following changes"
  echo "$(now) DEBUG cache.commit() returned True"
  echo "$(now) INFO Finish checking for obsolete pkgs"
} >> /var/log/dist-upgrade/main.log
sed -i 's/^VERSION_CODENAME=.*/VERSION_CODENAME=resolute/; s/^UBUNTU_CODENAME=.*/UBUNTU_CODENAME=resolute/; s/^VERSION_ID=.*/VERSION_ID=26.04/; s/^PRETTY_NAME=.*/PRETTY_NAME="Ubuntu 26.04 LTS"/' /etc/os-release
sed -i 's/noble/resolute/g' /etc/apt/sources.list.d/ubuntu.sources
echo "stub upgrade complete (ok mode)"
exit 0
"""


def stub_hook(*, ok_mode: bool, extra: str = "") -> str:
    """The after_baseline hook command that installs the stub upgrader.

    ``ok_mode`` also writes the /run mode file so the stub succeeds on
    its first attempt; without it the stub polls for the mode file
    (the forced-timeout scenario) until the test flips it.
    """
    blob = base64.b64encode(
        STUB_DO_RELEASE_UPGRADE.encode("utf-8")).decode("ascii")
    mode = "echo ok > /run/uv-mode; " if ok_mode else ""
    return (
        f"printf '%s' '{blob}' | base64 -d > /usr/local/bin/do-release-upgrade"
        f" && chmod +x /usr/local/bin/do-release-upgrade && {mode}"
        f"echo stub-installed{extra}"
    )


def write_run_manifest(
    testing_dir, project: str, *, hooks_after_baseline: list[str],
    retries: int = 0, upgrade_timeout: str = "30s",
    hooks_after_upgrade: list[str] | None = None,
    sources_pockets: list[str] | None = None,
    packages_install: list[str] | None = None,
    packages_hold: list[str] | None = None,
    hooks_after_provision: list[str] | None = None,
    assertions_packages_present: list[str] | None = None,
) -> None:
    """Write a published-lts run manifest with the given knobs."""
    lines = [
        f"lxd:\n  project: {project}\n",
        'image: "ubuntu:24.04"\n',
        "upgrade:\n  kind: lts\n  upgrader: published\n",
    ]
    if sources_pockets:
        lines.append("sources:\n  pockets: "
                     f"{sources_pockets}\n")
    if packages_install or packages_hold:
        lines.append("packages:\n")
        if packages_install:
            lines.append(f"  install: {packages_install}\n")
        if packages_hold:
            lines.append(f"  hold: {packages_hold}\n")
    if assertions_packages_present is not None:
        lines.append("assertions:\n  post_upgrade:\n"
                     "    packages_present: "
                     f"{assertions_packages_present}\n")
    hook_phases = [("after_provision", hooks_after_provision),
                   ("after_baseline", hooks_after_baseline),
                   ("after_upgrade", hooks_after_upgrade)]
    if any(hook_phases):
        lines.append("hooks:\n")
        for phase, commands in hook_phases:
            if commands:
                lines.append(f"  {phase}:\n")
                lines += [f'    - "{command}"\n' for command in commands]
    lines.append(f"retries: {retries}\n")
    lines.append(f"timeouts:\n  upgrade: {upgrade_timeout}\n")
    (testing_dir / "upgrade-test.yaml").write_text(
        "".join(lines), encoding="utf-8")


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

        # -- increment 8: restore against the zfs (copy-on-write) pool --
        # Two snapshots on the scratch instance and a fabricated run
        # state pointing the restore verb at it. LXD refuses to roll a
        # zfs volume back past a newer snapshot: the refusal must be a
        # clear error naming the flag, and with the flag the newer
        # snapshot is deleted and the restore succeeds.
        from upgrade_verify import state as run_state

        scratch = lxd.get_instance(tool_client, "uv-smoke-scratch")
        lxd.create_snapshot(scratch, "pre-upgrade")
        lxd.create_snapshot(scratch, "post-upgrade")
        testing_dir = tmp_path / "testing"
        testing_dir.mkdir()
        run_dir = testing_dir / "runs" / "noble-lts-2026-12-11T09-00-00"
        run_dir.mkdir(parents=True)
        run_state.write_state(run_dir, {
            "run_id": run_dir.name,
            "project": project,
            "pool": POOL,
            "instance": "uv-smoke-scratch",
            "started_at": "2026-12-11T09:45:00+00:00",
            "finished_at": "2026-12-11T09:59:00+00:00",
            "phases": [],
            "verdict": "pass",
            "snapshots": {
                "pre": {"name": "pre-upgrade",
                        "created_at": "2026-12-11T09:50:00+00:00"},
                "post": {"name": "post-upgrade",
                         "created_at": "2026-12-11T09:55:00+00:00"},
            },
        })
        assert cli.main(["restore", "pre", "--dir", str(testing_dir)]) == \
            cli.EXIT_ERROR
        captured = capsys.readouterr()
        assert "cannot be restored due to subsequent snapshot" \
            in captured.err
        assert "--remove-newer-snapshots" in captured.err
        assert "snapshot(s) on the container: post-upgrade" in captured.err
        # nothing was deleted by the refused restore
        assert lxd.list_snapshot_names(scratch) == \
            ["pre-upgrade", "post-upgrade"]
        assert cli.main(
            ["restore", "pre", "--remove-newer-snapshots",
             "--dir", str(testing_dir)]
        ) == cli.EXIT_PASS
        out = capsys.readouterr().out
        assert "removing newer snapshot(s) post-upgrade" in out
        assert "restored container 'uv-smoke-scratch' to snapshot " \
            "'pre-upgrade'" in out
        assert lxd.list_snapshot_names(scratch) == ["pre-upgrade"]
        # the run's recorded artifacts are untouched by restore
        assert json.loads((run_dir / "state.json").read_text())[
            "snapshots"]["post"]["name"] == "post-upgrade"

        # run the clean verb end-to-end against a manifest naming the
        # temp project; the pool comes from $UPV_POOL. Increment 8:
        # the project-wide teardown is 'clean --all' (bare clean is
        # run-scoped and would only target the fabricated run above).
        (testing_dir / "upgrade-test.yaml").write_text(
            f"lxd:\n  project: {project}\n"
            'image: "ubuntu:24.04"\n'
            "upgrade:\n"
            "  kind: lts\n"
            "  upgrader: published\n",
            encoding="utf-8",
        )
        monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
        assert cli.main(["clean", "--all", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
        out = capsys.readouterr().out
        assert f"cleaning LXD project '{project}'" in out
        assert "uv-smoke-scratch" in out
        assert "with snapshots: pre-upgrade" in out
        assert f"LXD pool: {POOL} (from ${config.POOL_ENV_VAR} environment " \
               "variable)" in out
        assert not lxd.project_exists(tool_client, project)

        # idempotent: a second clean exits 0 and reports the absence
        assert cli.main(["clean", "--all", "--dir", str(testing_dir)]) == \
            cli.EXIT_PASS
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


def _smoke_project() -> str:
    return f"uv-smoke-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def _force_delete_project_with_retries(tool_client, project: str) -> None:
    """Force-delete the smoke project, tolerating LXD operation races.

    A raw ``?force=1`` delete can fail while an instance is mid-start
    (the run process may have been terminated by a failing test mid-
    reboot); stopping the instances first and retrying makes the
    safety net actually reliable.
    """
    if not lxd.project_exists(tool_client, project):
        return
    try:
        for instance in lxd.project_instances(tool_client):
            try:
                if lxd.instance_status(instance) == "Running":
                    lxd.stop_instance(instance)
            except Exception:
                pass  # best effort; the force delete below is the net
    except Exception:
        pass
    for attempt in range(5):
        try:
            lxd.delete_project(tool_client, project, force=True)
            return
        except Exception:
            if attempt == 4:
                raise
            time.sleep(5)


def _wait_for_run_dir(testing_dir, run_proc, timeout: float = 120):
    """The run's directory once it appears (the run names it after its
    manifest-resolved base/kind)."""
    runs_root = testing_dir / "runs"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        entries = sorted(p for p in runs_root.glob("*") if p.is_dir()) \
            if runs_root.is_dir() else []
        if entries:
            return entries[-1]
        assert run_proc.poll() is None, (
            "run exited before creating a run directory:\n"
            f"{run_proc.stderr.read()}"
        )
        time.sleep(0.2)
    raise AssertionError("run directory never appeared")


@pytest.mark.smoke
def test_run_provisions_and_status_watches(tmp_path, monkeypatch):
    """Increment 4 end-to-end against real LXD (full pipeline).

    ``run`` (subprocess) provisions a real ubuntu:24.04 container in a
    unique temp project on the zfs pool, streams the live checklist
    through the stub-upgrade upgrade phase, and — increment 7 in place
    — completes all sixteen phases with verdict ``pass``. While it is
    still running, a SECOND process runs ``status --watch`` and
    follows it live; afterwards a separate ``status`` renders the
    recorded state plus the summary. The container is removed with the
    temp project.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_run_manifest(
        testing_dir, project,
        hooks_after_baseline=[stub_hook(ok_mode=True)],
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
        run_dir = _wait_for_run_dir(testing_dir, run_proc)
        assert run_dir.name.startswith("noble-lts-")

        # -- a second process watches the live run ----------------------
        # (the run walks a REAL baseline — apt update + full-upgrade —
        # so the watch must be prepared to follow it for minutes)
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
        assert "verdict: pass" in watch_out

        # -- the run finished: all sixteen phases done, verdict pass --
        run_rc = run_proc.wait(timeout=1500)
        run_out, run_err = run_proc.communicate()
        assert run_rc == cli.EXIT_PASS, run_err
        assert "[✓]  1/16  provision container (image: ubuntu:24.04)" \
            in run_out
        assert "[✓] 14/16  health probe" in run_out
        assert "[✓] 15/16  checks + assertions" in run_out
        assert "[✓] 16/16  verdict (result.json + summary)" in run_out
        assert "        - upgrade process exited with code 0" in run_out
        # the human-readable summary
        assert "== upgrade-verify summary — run noble-lts-" in run_out
        assert "verdict: pass" in run_out
        assert "target:   26.04 (resolute)" in run_out
        assert "checks:   8 pass, 0 warn, 0 fail, 0 skipped" in run_out

        # -- coherent run state ------------------------------------------
        state = json.loads((run_dir / "state.json").read_text())
        assert state["run_id"] == run_dir.name
        assert state["verdict"] == "pass"
        assert state["finished_at"]
        assert state["instance"].startswith("uv-")
        assert state["base_codename"] == "noble"  # from /etc/os-release
        assert state["base_release"] == "24.04"
        assert state["arch"] == "amd64"
        assert state["pool"] == POOL
        assert state["project"] == project
        assert state["manifest"]["sha256"]
        assert state["health_probe"]["status"] == "pass"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert set(statuses.values()) == {"done"}
        assert len(statuses) == 16
        # the checks phase recorded all eight checks, all passing
        assert len(state["checks"]) == 8
        assert all(c["status"] == "pass" for c in state["checks"])
        # the bare manifest's sources are untouched, but the effective
        # set is still read back and recorded
        assert state["sources"]["effective"]["pockets"] == [
            "backports", "release", "security", "updates",
        ]
        # increment 6: snapshots + the upgrade record
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert state["snapshots"]["post"]["name"] == "post-upgrade"
        assert state["upgrade"]["attempts_used"] == 1
        assert state["upgrade"]["exit_code"] == 0
        assert state["upgrade"]["attempts"][0]["outcome"] == "success"
        assert (run_dir / "logs").is_dir()
        # increment 7: the collected states + the result file
        assert (run_dir / "states" / "pre.json").is_file()
        assert (run_dir / "states" / "post.json").is_file()
        result = json.loads((run_dir / "result.json").read_text())
        # informational (readers never gate on the schema version)
        assert result["schema_version"] == 1
        assert result["verdict"] == "pass"
        assert result["base"]["codename"] == "noble"
        assert result["target"] == {"release": "26.04",
                                    "codename": "resolute"}
        assert result["upgrades"] == {"attempts": 1, "retried": False}
        assert result["errors"] == []
        assert result["environment"]["arch"] == "amd64"
        assert result["snapshots"]["pre"]["name"] == "pre-upgrade"

        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        assert events[0]["type"] == "phase"
        assert events[0]["phase"] == "provision"
        assert events[0]["status"] == "running"
        assert events[-1]["type"] == "run"
        assert events[-1]["verdict"] == "pass"
        phase_events = [e for e in events if e["type"] == "phase"]
        assert [e["status"] for e in phase_events] == \
            ["running", "done"] * 16

        # -- the container really exists and runs in the temp project ---
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        instance = instances[0]
        assert instance.name == state["instance"]
        assert lxd.instance_status(instance) == "Running"
        # both snapshots exist on the container
        snapshot_names = lxd.list_snapshot_names(instance)
        assert "pre-upgrade" in snapshot_names
        assert "post-upgrade" in snapshot_names

        # -- a separate status invocation renders the finished run ------
        status = subprocess.run(
            _cli_argv("status", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=60,
        )
        assert status.returncode == 0, status.stderr
        assert "noble-lts-" in status.stdout
        assert "[✓]  1/16  provision container (image: ubuntu:24.04)" \
            in status.stdout
        assert "verdict: pass" in status.stdout
        assert "== upgrade-verify summary — run noble-lts-" in status.stdout
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_run_preconditions_baseline_and_reboot(tmp_path, monkeypatch):
    """Increments 5+7 end-to-end against real LXD.

    ``run`` (subprocess) provisions ubuntu:24.04 in a unique temp
    project on the zfs pool, runs a no-op after_provision hook (which
    also drops a marker into /run), restricts the container's apt
    pockets to release/updates/security (dropping backports from the
    deb822 sources), installs and holds a package, runs
    the unattended baseline (apt update + apt full-upgrade — this may
    download packages), performs the stop/start reboot emulation, runs
    an after_baseline hook (which installs the stub upgrader), then
    walks the remaining phases — pre-upgrade snapshot + state
    collection, stub upgrade (which rewrites os-release and the apt
    suites to the resolute identity), post-upgrade snapshot,
    after_upgrade hooks, post-upgrade reboot, health probe, checks —
    to a ``pass`` verdict with a complete result.json. The run's state
    must be coherent, the per-attempt logs complete, the container in
    a clean apt state with /run cleared by the reboot and the stub's
    release identity in place.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_run_manifest(
        testing_dir, project,
        hooks_after_provision=[
            "echo provision-hook-ok; touch /run/uv-smoke-hook-marker"],
        hooks_after_baseline=[stub_hook(ok_mode=True)],
        hooks_after_upgrade=["echo after-upgrade-hook-ok"],
        sources_pockets=["release", "updates", "security"],
        packages_install=["sl"],
        packages_hold=["sl"],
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
        assert run.returncode == cli.EXIT_PASS, run.stderr
        # all sixteen phases completed on the live checklist
        assert "[✓]  1/16  provision container (image: ubuntu:24.04)" \
            in run.stdout
        assert "[✓]  2/16  flavour seed (none)" in run.stdout
        assert "[✓]  3/16  after_provision hooks (1 command)" in run.stdout
        assert "[✓]  4/16  preconditions (sources, packages)" \
            in run.stdout
        assert "[✓]  5/16  baseline (apt update && apt full-upgrade)" \
            in run.stdout
        assert "[✓]  6/16  reboot emulation (container stop/start)" \
            in run.stdout
        assert "[✓]  7/16  after_baseline hooks (1 command)" in run.stdout
        assert "[✓]  8/16  snapshot pre-upgrade" in run.stdout
        assert "[✓] 10/16  upgrade (attempts: 1)" in run.stdout
        assert "[✓] 11/16  snapshot post-upgrade" in run.stdout
        assert "[✓] 12/16  after_upgrade hooks (1 command)" in run.stdout
        assert "[✓] 13/16  reboot emulation (container stop/start)" \
            in run.stdout
        assert "[✓] 14/16  health probe" in run.stdout
        assert "[✓] 15/16  checks + assertions" in run.stdout
        assert "[✓] 16/16  verdict (result.json + summary)" in run.stdout
        assert "base codename: noble" in run.stdout
        assert "verdict: pass" in run.stdout

        # -- coherent run state ----------------------------------------
        runs = sorted(p for p in (testing_dir / "runs").iterdir())
        assert len(runs) == 1
        run_dir = runs[0]
        assert run_dir.name.startswith("noble-lts-")
        state = json.loads((run_dir / "state.json").read_text())
        assert state["run_id"] == run_dir.name
        assert state["verdict"] == "pass"
        assert state["finished_at"]
        assert state["base_codename"] == "noble"
        assert state["instance"].startswith("uv-")
        # requested + effective sources sets recorded for the result JSON
        assert state["sources"]["requested"]["pockets"] \
            == ["release", "updates", "security"]
        assert state["sources"]["requested"]["components"] is None
        assert state["sources"]["effective"]["pockets"] \
            == ["release", "security", "updates"]
        assert state["sources"]["effective"]["components"] == [
            "main", "multiverse", "restricted", "universe",
        ]
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert set(statuses.values()) == {"done"}
        assert len(statuses) == 16
        # the health probe recorded its result; the checks all passed
        assert state["health_probe"]["status"] == "pass"
        assert {c["status"] for c in state["checks"]} == {"pass"}
        assert len(state["checks"]) == 8

        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        assert events[-1] == {"ts": events[-1]["ts"], "type": "run",
                              "status": "finished", "verdict": "pass"}

        # -- per-phase logs ---------------------------------------------
        logs = run_dir / "logs"
        hook1 = (logs / "hooks" / "after_provision.1.log").read_text()
        assert "provision-hook-ok" in hook1
        assert "exit code: 0" in hook1
        assert "stub-installed" in \
            (logs / "hooks" / "after_baseline.1.log").read_text()
        assert "after-upgrade-hook-ok" in \
            (logs / "hooks" / "after_upgrade.1.log").read_text()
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
        # the upgrade attempt archived its evidence: preflight + rc +
        # the stub's main.log markers + the subject's stdout
        preflight_log = (logs / "attempt-1" / "preflight.log").read_text()
        assert preflight_log.startswith("$ do-release-upgrade -c")
        assert "New release '26.04' available." in preflight_log
        assert (logs / "attempt-1" / "rc").read_text() == "0\n"
        main_log = (logs / "attempt-1" / "main.log").read_text()
        assert "release-upgrader version" in main_log
        assert "Upgrading from noble to resolute" in main_log
        assert "cache.commit() returned True" in main_log
        assert "stub upgrade complete (ok mode)" in \
            (logs / "attempt-1" / "uv-stdout.log").read_text()

        # -- the collected states + the result -------------------------
        pre = json.loads((run_dir / "states" / "pre.json").read_text())
        post = json.loads((run_dir / "states" / "post.json").read_text())
        assert pre["os_release"]["VERSION_CODENAME"] == "noble"
        assert post["os_release"]["VERSION_CODENAME"] == "resolute"
        assert post["os_release"]["VERSION_ID"] == "26.04"
        assert "sl" in post["packages"]
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "pass"
        assert result["base"]["codename"] == "noble"
        assert result["target"]["codename"] == "resolute"
        assert result["errors"] == []

        # -- the container really is in the expected state -------------
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        instance = instances[0]
        assert instance.name == state["instance"]
        assert lxd.instance_status(instance) == "Running"
        snapshot_names = lxd.list_snapshot_names(instance)
        assert "pre-upgrade" in snapshot_names
        assert "post-upgrade" in snapshot_names

        def in_container(command: str) -> lxd.CommandResult:
            return lxd.run_command(instance, ["sh", "-c", command])

        # the hook's /run marker was cleared by the LAST reboot
        # emulation (the post-upgrade one)
        assert in_container("test ! -e /run/uv-smoke-hook-marker"
                            ).exit_code == 0
        # the stub's detached-runner markers were cleared too
        assert in_container("test ! -e /run/uv-upgrade.started"
                            ).exit_code == 0
        # the stub rewrote the release identity + the apt suites
        assert in_container(". /etc/os-release && echo "
                            "$VERSION_CODENAME").stdout.strip() \
            == "resolute"
        assert "resolute-updates" in in_container(
            "cat /etc/apt/sources.list.d/ubuntu.sources").stdout
        # the requested package is installed and held (a held package's
        # want-flag is 'hold', so dpkg-query reports 'hold ok installed')
        assert in_container("dpkg-query -W -f='${Status}' sl"
                            ).stdout.strip() == "hold ok installed"
        assert in_container("apt-mark showhold").stdout.strip() == "sl"
        # clean apt/dpkg state after the baseline (the stub touched
        # no packages)
        assert in_container("dpkg --audit").stdout.strip() == ""
        assert in_container("apt-get check").exit_code == 0
        # the real system do-release-upgrade is untouched inside the
        # disposable container; the stub lives in /usr/local/bin
        assert in_container("command -v do-release-upgrade"
                            ).stdout.strip() == "/usr/local/bin/do-release-upgrade"
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_run_upgrade_timeout_retry_and_snapshots(tmp_path, monkeypatch):
    """Increment 6 end-to-end against real LXD: forced timeout + retry.

    The stub sleeps past the per-attempt deadline on attempt 1 (a
    FORCED timeout, bounded by ``timeouts.upgrade``), the tool archives
    attempt 1's evidence, restores the pre-upgrade snapshot, and
    re-runs; once the test flips the ``/run`` mode file (tmpfs — it
    survives the snapshot restore), attempt 2 succeeds. Asserts:
    per-attempt log archiving (attempt 1 BEFORE the restore), the
    snapshot restore really reverted attempt 1's root-fs writes, the
    §2.4 sub-step events parsed from main.log, both snapshots on the
    container, and coherent state/events through the health probe and
    checks to a ``pass`` verdict.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_run_manifest(
        testing_dir, project,
        # the stub is installed WITHOUT the ok mode file: it sleeps
        hooks_after_baseline=[stub_hook(ok_mode=False)],
        hooks_after_upgrade=["echo after-upgrade-hook-ok"],
        retries=1,
        upgrade_timeout="20s",
    )

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)
    run_proc = None
    try:
        run_proc = subprocess.Popen(
            _cli_argv("run", "--dir", str(testing_dir)),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        run_dir = _wait_for_run_dir(testing_dir, run_proc)
        state_path = run_dir / "state.json"

        # -- wait until attempt 1 is sleeping inside the container -----
        def read_state():
            return json.loads(state_path.read_text())

        def container_probe(instance) -> bool:
            """True once the stub's attempt counter file exists. Exec
            fails while the container is mid-start (the run walks its
            reboot emulations concurrently) — that is expected and
            must not abort the poll."""
            try:
                return lxd.run_command(instance, ["sh", "-c",
                        "test -f /var/log/dist-upgrade/uv-attempt"
                        ]).exit_code == 0
            except Exception:
                return False

        instance = None
        flip_deadline = time.monotonic() + 300
        while time.monotonic() < flip_deadline:
            assert run_proc.poll() is None, \
                f"run exited early:\n{run_proc.stderr.read()}"
            state = read_state()
            if state.get("instance"):
                # the name is recorded in state BEFORE the container
                # exists (a crash can be traced), so it may not be
                # visible here yet — poll until it appears
                instances = lxd.project_instances(tool_client)
                if instances:
                    assert len(instances) == 1
                    instance = instances[0]
                    if container_probe(instance):
                        break
            time.sleep(0.5)
        assert instance is not None, "container never appeared"
        # attempt 1's stub is now polling for the ok mode, past its 20s
        # deadline. WAIT FOR THE RETRY: attempt 1 times out, the tool
        # archives its logs and restores the pre-upgrade snapshot
        # (which also wipes /run), then attempt 2's stub starts
        # polling — the counter file (root fs, reverted by the restore)
        # re-reads as "1" once attempt 2's process has actually begun.
        attempt2_deadline = time.monotonic() + 180
        while time.monotonic() < attempt2_deadline:
            assert run_proc.poll() is None, \
                f"run exited early:\n{run_proc.stderr.read()}"
            state = read_state()
            if state.get("upgrade", {}).get("attempts_used", 0) >= 2 \
                    and container_probe(instance):
                break
            time.sleep(1.0)
        # attempt 2's stub is polling: flip the mode file NOW — the
        # running process takes the ok branch and exits 0
        lxd.run_command(instance, ["sh", "-c", "echo ok > /run/uv-mode"])

        # -- the run finishes (attempt 1 times out, attempt 2 succeeds,
        #    then the health probe, checks and verdict all complete) ----
        run_rc = run_proc.wait(timeout=900)
        run_out, run_err = run_proc.communicate()
        assert run_rc == cli.EXIT_PASS, run_err
        assert "verdict: pass" in run_out

        state = read_state()
        assert state["verdict"] == "pass"
        upgrade = state["upgrade"]
        assert upgrade["attempts_used"] == 2
        assert upgrade["retried"] is True
        assert upgrade["exit_code"] == 0
        assert upgrade["argv"] == ["do-release-upgrade", "-f",
                                   "DistUpgradeViewNonInteractive"]
        first, second = upgrade["attempts"]
        assert first["outcome"] == "failed"
        assert "timed out after 20s" in first["error"]
        assert first["exit_code"] is None
        assert second["outcome"] == "success"
        assert second["exit_code"] == 0
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert state["snapshots"]["post"]["name"] == "post-upgrade"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert set(statuses.values()) == {"done"}
        assert len(statuses) == 16
        # the retry succeeded and the checks ran against attempt 2's
        # result: everything enabled passed
        assert {c["status"] for c in state["checks"]} == {"pass"}
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "pass"
        assert result["upgrades"] == {"attempts": 2, "retried": True}

        # -- per-attempt logs: attempt 1 (timeout) AND attempt 2 --------
        logs = run_dir / "logs"
        rc1 = (logs / "attempt-1" / "rc").read_text()
        assert rc1.startswith("unknown (upgrade attempt timed out after 20s)")
        # attempt 1's stub never reached the ok branch: no main.log
        assert not (logs / "attempt-1" / "main.log").exists()
        assert (logs / "attempt-2" / "rc").read_text() == "0\n"
        main2 = (logs / "attempt-2" / "main.log").read_text()
        assert "Upgrading from noble to resolute" in main2
        assert "cache.commit() returned True" in main2
        assert "stub upgrade complete (ok mode)" in \
            (logs / "attempt-2" / "uv-stdout.log").read_text()
        assert "after-upgrade-hook-ok" in \
            (logs / "hooks" / "after_upgrade.1.log").read_text()

        # -- events: the archive precedes the restore precedes attempt 2
        events = [json.loads(line) for line in
                  (run_dir / "events.jsonl").read_text().splitlines()]
        messages = [e["msg"] for e in events if e["type"] == "log"]
        assert messages.index(
            "attempt 1 logs archived to logs/attempt-1/"
        ) < messages.index(
            "attempt 2/2: restoring the pre-upgrade snapshot first "
            "(the failed attempt's logs were archived before this restore)"
        ) < messages.index("attempt 2 logs archived to logs/attempt-2/")
        # sub-step events: the §2.4 markers parsed from attempt 2's
        # incremental main.log tail, nested under the upgrade phase
        # (provision/baseline emit their own download-progress substeps
        # too — filtered out here; they carry no "substep" id)
        substeps = [e for e in events if e["type"] == "substep"
                    and e["phase"] == "upgrade"]
        ids = [e["substep"] for e in substeps]
        for expected in ("started", "frontend", "from_to", "open_cache",
                         "rewrite_sources", "calculate", "commit",
                         "cleanup", "finished"):
            assert expected in ids, expected
        assert ids.count("finished") == 1
        # attempt 1 wrote no markers, so each marker appears exactly once
        assert ids.count("started") == 1

        # -- the container: snapshots exist; the restore really reverted
        #    attempt 1's root-fs write (counter re-reads as 1, not 2) ---
        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        assert instances[0].name == state["instance"]
        assert lxd.instance_status(instances[0]) == "Running"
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
        # the post-upgrade reboot cleared the runner's /run markers
        assert lxd.run_command(instances[0], ["sh", "-c",
                "test ! -e /run/uv-upgrade.started"]).exit_code == 0
    finally:
        # self-cleaning safety net for any failure above. The run
        # process may still be walking its reboot emulations — a raw
        # project force-delete races LXD's start/stop operations, so
        # terminate it, stop what exists, then retry the delete.
        if run_proc is not None and run_proc.poll() is None:
            run_proc.terminate()
            try:
                run_proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                run_proc.kill()
                run_proc.wait(timeout=30)
        _force_delete_project_with_retries(tool_client, project)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_run_failing_variant_and_compare(tmp_path, monkeypatch):
    """Increment 7 end-to-end against real LXD: a failing variant and
    the ``compare`` verb.

    The run uses the stub upgrade (which emulates the release change)
    but declares a declarative assertion that cannot hold — a package
    that was never installed. Every phase completes, the
    ``packages_present`` assertion fails, the aggregating
    ``assertions_pass`` check fails with it, and the run exits 1 with
    verdict ``fail``; ``result.json`` names the failing assertion and
    check. The ``compare`` verb then diffs the run's collected
    pre/post states: the stub really rewrote the os-release identity
    and the apt suites (the diff shows both), while the installed
    package set is unchanged (the stub touches no packages). A diff is
    a result, not a failure — ``compare`` exits 0.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_run_manifest(
        testing_dir, project,
        hooks_after_baseline=[stub_hook(ok_mode=True)],
        # an assertion that can never hold with the stub in play
        assertions_packages_present=["uv-never-installed"],
    )

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)
    try:
        # -- the failing run -------------------------------------------
        run = subprocess.run(
            _cli_argv("run", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=1500,
        )
        assert run.returncode == cli.EXIT_FAIL
        # the summary names the failing assertion and the aggregating
        # check; the phases themselves all completed
        assert "verdict: fail" in run.stdout
        assert ("[✗] post_upgrade.packages_present[0] — "
                "'uv-never-installed' is NOT "
                "installed after the upgrade") in run.stdout
        assert "[✗] assertions_pass — 1 of 2 declarative assertion(s) " \
            "failed" in run.stdout
        assert "[✓] 15/16  checks + assertions" in run.stdout
        assert "[✓] 16/16  verdict (result.json + summary)" in run.stdout

        run_dir = sorted(p for p in (testing_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "fail"
        statuses = {p["id"]: p["status"] for p in state["phases"]}
        assert set(statuses.values()) == {"done"}
        # the failing assertion + the aggregating check are recorded
        assertion = next(a for a in state["assertions"]
                         if a["id"] == "post_upgrade.packages_present[0]")
        assert assertion["status"] == "fail"
        failed_checks = {c["id"] for c in state["checks"]
                         if c["status"] == "fail"}
        assert failed_checks == {"assertions_pass"}
        result = json.loads((run_dir / "result.json").read_text())
        assert result["verdict"] == "fail"
        assert result["target"] == {"release": "26.04",
                                    "codename": "resolute"}
        assert result["errors"] == []

        # -- compare diffs the run's collected states ------------------
        compare = subprocess.run(
            _cli_argv("compare", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=60,
        )
        assert compare.returncode == 0, compare.stderr
        out = compare.stdout
        assert f"run {run_dir.name}" in out
        assert "os-release: changed" in out
        assert "VERSION_CODENAME: 'noble' -> 'resolute'" in out
        assert "VERSION_ID: '24.04' -> '26.04'" in out
        assert "apt sources: changed" in out
        assert "pre codenames: noble" in out
        assert "post codenames: resolute" in out
        # the stub touched no packages: the installed set is unchanged
        assert "0 added, 0 removed, 0 upgraded" in out
        # the machine-readable form is valid JSON with the same facts
        compare_json = subprocess.run(
            _cli_argv("compare", "--json", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=60,
        )
        assert compare_json.returncode == 0
        diff = json.loads(compare_json.stdout)
        assert diff["os_release"]["changed"]["VERSION_CODENAME"] == \
            ["noble", "resolute"]
        assert diff["sources"]["changed"] is True
        assert diff["packages"]["counts"]["removed"] == 0
    finally:
        # self-cleaning safety net for any failure above
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_restore_and_clean(tmp_path, monkeypatch):
    """Increment 8 end-to-end against real LXD: ``restore`` + ``clean``.

    A full stub-upgrade run finishes with verdict ``pass``, leaving a
    running container with both snapshots. This test uses the ``dir``
    pool on purpose: it restores any snapshot regardless of newer ones
    existing, so the container can genuinely be switched BOTH ways —
    ``restore pre`` reverts the stub's release identity (os-release
    and apt suites back to noble; a post-run marker vanishes) and
    ``restore post`` reapplies the resolute identity. (The zfs pool
    cannot roll back past a newer snapshot — that constraint and the
    ``--remove-newer-snapshots`` escape hatch are covered against real
    LXD in ``test_bootstrap_probe_and_clean``.)

    ``clean`` (run-scoped, defaulting to the newest run) then removes
    the run's container — with its snapshots — and deletes the
    now-empty project; the run's artifacts on disk survive. A second
    ``clean`` is idempotent (project absent), and a ``restore``
    afterwards fails with a clear error (container gone).
    """

    def run_tool(*args: str, timeout: int) -> subprocess.CompletedProcess:
        """Invoke the CLI as its own process, asserting a timely exit."""
        return subprocess.run(
            _cli_argv(*args), capture_output=True, text=True,
            timeout=timeout,
        )

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    # the dir pool: slower snapshots, but restorable in any direction
    # (the zfs POOL cannot roll back past the newer post-upgrade one)
    monkeypatch.setenv(config.POOL_ENV_VAR, "default")
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_run_manifest(
        testing_dir, project,
        hooks_after_baseline=[stub_hook(ok_mode=True)],
    )

    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)
    try:
        # -- a finished run: container running, both snapshots -------
        run = run_tool("run", "--dir", str(testing_dir), timeout=1500)
        assert run.returncode == cli.EXIT_PASS, run.stderr
        assert "verdict: pass" in run.stdout
        run_dir = sorted(p for p in (testing_dir / "runs").iterdir())[0]
        state = json.loads((run_dir / "state.json").read_text())
        assert state["verdict"] == "pass"
        instance_name = state["instance"]
        assert state["snapshots"]["pre"]["name"] == "pre-upgrade"
        assert state["snapshots"]["post"]["name"] == "post-upgrade"

        instances = lxd.project_instances(tool_client)
        assert len(instances) == 1
        instance = instances[0]
        assert instance.name == instance_name
        assert lxd.instance_status(instance) == "Running"
        snapshot_names = lxd.list_snapshot_names(instance)
        assert "pre-upgrade" in snapshot_names
        assert "post-upgrade" in snapshot_names

        def in_container(command: str, timeout: float = 60) -> lxd.CommandResult:
            """Exec with retry: right after a snapshot restore LXD
            restarts the container, so execs fail transiently (the
            runbook's mid-start behaviour) until it settles."""
            deadline = time.monotonic() + timeout
            while True:
                try:
                    return lxd.run_command(instance, ["sh", "-c", command])
                except Exception:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(1.0)

        def codename() -> str:
            return in_container(
                ". /etc/os-release && echo $VERSION_CODENAME").stdout.strip()

        # the stub's post-upgrade identity is in place; drop a marker
        # that postdates BOTH snapshots (it must not survive a restore)
        assert codename() == "resolute"
        assert in_container("echo post-run > /uv-restore-marker"
                            ).exit_code == 0

        # -- restore pre: the data actually reverts --------------------
        restore_pre = run_tool("restore", "pre", "--dir", str(testing_dir),
                               timeout=300)
        assert restore_pre.returncode == cli.EXIT_PASS, restore_pre.stderr
        assert (f"restored container '{instance_name}' to snapshot "
                "'pre-upgrade' (pre-upgrade, run "
                f"{run_dir.name})") in restore_pre.stdout
        assert "LXD restarted it" in restore_pre.stdout
        assert codename() == "noble"
        sources = in_container(
            "cat /etc/apt/sources.list.d/ubuntu.sources").stdout
        assert "noble-updates" in sources
        assert "resolute" not in sources
        # the post-run marker (written after both snapshots) is gone
        assert in_container("test ! -e /uv-restore-marker"
                            ).exit_code == 0

        # -- restore post: the data reapplies -------------------------
        restore_post = run_tool("restore", "post", "--dir", str(testing_dir),
                                timeout=300)
        assert restore_post.returncode == cli.EXIT_PASS, restore_post.stderr
        assert (f"restored container '{instance_name}' to snapshot "
                "'post-upgrade'") in restore_post.stdout
        assert codename() == "resolute"
        assert "resolute-updates" in in_container(
            "cat /etc/apt/sources.list.d/ubuntu.sources").stdout

        # -- clean (run-scoped default): the run's container + the
        #    now-empty project ----------------------------------------
        clean = run_tool("clean", "--dir", str(testing_dir), timeout=300)
        assert clean.returncode == cli.EXIT_PASS, clean.stderr
        clean_out = clean.stdout
        assert (f"cleaning run {run_dir.name} "
                f"(LXD project '{project}')") in clean_out
        assert (f"removing container '{instance_name}' (Running) with "
                "snapshots: pre-upgrade, post-upgrade") in clean_out
        assert f"deleting the now-empty project '{project}'" in clean_out
        assert not lxd.project_exists(tool_client, project)
        # the run's artifacts on disk survive clean
        assert (run_dir / "state.json").is_file()
        assert (run_dir / "result.json").is_file()

        # -- idempotent: the project is already gone ------------------
        clean_again = run_tool("clean", "--dir", str(testing_dir),
                               timeout=300)
        assert clean_again.returncode == cli.EXIT_PASS, clean_again.stderr
        assert "project is absent — nothing to clean." in clean_again.stdout

        # -- restore after clean: a clear error, not a traceback ------
        restore_gone = run_tool("restore", "pre", "--dir", str(testing_dir),
                                timeout=300)
        assert restore_gone.returncode == cli.EXIT_ERROR
        assert f"instance '{instance_name}' not found in project" \
            in restore_gone.stderr
    finally:
        # self-cleaning safety net for any failure above
        _force_delete_project_with_retries(tool_client, project)

    after = sorted(p.name for p in host_client.projects.all())
    assert after == before, "host must be left exactly as found"


@pytest.mark.smoke
def test_flavour_seed_caches_and_clean_cache_removes(tmp_path, monkeypatch):
    """Spec F end-to-end against real LXD: the flavour phase's seeded
    image cache.

    A tiny custom flavour (``flavor: sl`` — the unknown-id override
    path installs the ``sl`` seed verbatim) plus a preconditions
    package that cannot exist, so each run is FAST: the run installs
    the seed, publishes the seeded container as a local image, then
    fails at preconditions (exit 1 — a finished fail run, artifacts
    kept). The second run then:

    * looks the cache up in provision (keyed by the base image's
      fingerprint) and creates its container FROM the cached seeded
      image — proven by the container's ``volatile.base_image``
      matching the published image's fingerprint;
    * skips the seed install in the flavour phase (no ``flavour.log``
      at all) while still recording the flavour state the checks need.

    Afterwards ``clean`` (run-scoped) removes the run's container but
    PRESERVES the cached image — it lives in the shared image store,
    not the project — and ``clean --cache`` removes it explicitly.
    """
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv(config.POOL_ENV_VAR, POOL)
    project = _smoke_project()

    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    manifest_lines = [
        f"lxd:\n  project: {project}\n",
        'image: "ubuntu:24.04"\n',
        "upgrade:\n  kind: lts\n  upgrader: published\n",
        "flavor: sl\n",
        # a package that cannot exist: the run fails at preconditions,
        # AFTER the flavour phase installed the seed and published it
        "packages:\n  install: [uv-nonexistent-flavour-cache-smoke]\n",
    ]
    (testing_dir / "upgrade-test.yaml").write_text(
        "".join(manifest_lines), encoding="utf-8")

    host_client = lxd.connect()
    before_projects = sorted(p.name for p in host_client.projects.all())
    tool_client = lxd.connect(project=project)

    def seeded_images():
        return lxd.seed_cache_images(host_client)

    try:
        # -- run 1: cache miss → install + publish ----------------------
        run1 = subprocess.run(
            _cli_argv("run", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=1500,
        )
        assert run1.returncode == cli.EXIT_FAIL, run1.stderr
        assert "flavour cache: no seeded image for" in run1.stdout
        assert "flavour: cache image published as" in run1.stdout
        runs = sorted(p for p in (testing_dir / "runs").iterdir())
        assert len(runs) == 1
        run1_dir = runs[0]
        assert run1_dir.name.startswith("noble-lts-sl-")
        state1 = json.loads((run1_dir / "state.json").read_text())
        base_fp = state1["base_image_fingerprint"]
        assert state1["flavour_cache"]["hit"] is False
        assert state1["flavour_cache"]["alias"] == \
            lxd.seed_cache_alias("sl", base_fp)
        assert state1["flavour_cache"]["published"] is True
        assert state1["flavor"] == "sl"
        assert state1["flavor_seed"] == "sl"
        # the flavour phase captured its commands (preseed + apt)
        flavour_log = (run1_dir / "logs" / "flavour.log").read_text()
        assert "debconf-set-selections" in flavour_log
        assert "--force-confdef" in flavour_log
        assert "--force-confold" in flavour_log
        assert "install sl" in flavour_log
        # the run failed at preconditions (the nonexistent package)
        assert state1["verdict"] == "fail"
        failed = {p["id"]: p for p in state1["phases"]
                  if p["status"] == "failed"}
        assert list(failed) == ["preconditions"]
        # the seeded image exists in the (shared) image store
        images = seeded_images()
        assert len(images) == 1
        seeded_fp = images[0].fingerprint
        assert images[0].aliases[0]["name"] == \
            lxd.seed_cache_alias("sl", base_fp)
        assert images[0].type == "container"

        # -- run 2: cache hit → the container comes from the image -----
        run2 = subprocess.run(
            _cli_argv("run", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=1500,
        )
        assert run2.returncode == cli.EXIT_FAIL, run2.stderr
        assert "flavour cache: seeded image found" in run2.stdout
        assert "flavour cache: container 'uv-" in run2.stdout
        runs = sorted(p for p in (testing_dir / "runs").iterdir())
        assert len(runs) == 2
        run2_dir = runs[-1]
        assert run2_dir.name.startswith("noble-lts-sl-")
        state2 = json.loads((run2_dir / "state.json").read_text())
        assert state2["base_image_fingerprint"] == base_fp
        assert state2["flavour_cache"]["hit"] is True
        assert state2["flavour_cache"]["fingerprint"] == seeded_fp
        # the flavour state the checks need is recorded without the
        # install ever running (no flavour.log at all)
        assert state2["flavor"] == "sl"
        assert state2["flavor_seed"] == "sl"
        assert not (run2_dir / "logs" / "flavour.log").exists()
        # PROOF the container was created from the cached image: its
        # own volatile.base_image is the seeded image's fingerprint
        instance = lxd.get_instance(tool_client, state2["instance"])
        assert instance.config["volatile.base_image"] == seeded_fp

        # -- plain clean (run-scoped) keeps the cached image -----------
        clean = subprocess.run(
            _cli_argv("clean", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=300,
        )
        assert clean.returncode == cli.EXIT_PASS, clean.stderr
        # run 2's container went, run 1's container (and the project)
        # remain, and the seeded image survived the teardown
        assert lxd.seed_cache_images(host_client) == images
        assert len(lxd.project_instances(tool_client)) == 1

        # -- clean --cache removes it ----------------------------------
        clean_cache = subprocess.run(
            _cli_argv("clean", "--cache", "--dir", str(testing_dir)),
            capture_output=True, text=True, timeout=300,
        )
        assert clean_cache.returncode == cli.EXIT_PASS, clean_cache.stderr
        assert seeded_images() == []
    finally:
        # self-cleaning safety net for any failure above: the project
        # force-deleted, the seeded image removed from the shared store
        if lxd.project_exists(tool_client, project):
            _force_delete_project_with_retries(tool_client, project)
        for image in seeded_images():
            lxd.delete_image(image)

    after_projects = sorted(p.name for p in host_client.projects.all())
    assert after_projects == before_projects, \
        "host must be left exactly as found"
