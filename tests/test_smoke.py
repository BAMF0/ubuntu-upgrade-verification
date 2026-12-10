"""Smoke tests against REAL LXD (pytest marker ``smoke``; proposal §8).

These bootstrap a UNIQUE temporary project and point the tool state
(``XDG_CONFIG_HOME``) at a temp directory, so they never touch the user's
real projects, the default ``upgrade-verifications`` project, or the
real ``~/.config/upgrade-verify/``. They assert the host is exactly as
found afterwards and clean up after themselves even on failure.

Run explicitly: ``.venv/bin/pytest -m smoke -q`` (requires lxd group
membership). The default ``pytest -q`` run deselects them.
"""

from __future__ import annotations

import os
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
