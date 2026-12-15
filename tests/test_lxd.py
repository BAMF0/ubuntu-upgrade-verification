"""Unit tests for the pylxd wrapper (:mod:`upgrade_verify.lxd`).

Hermetic: every test runs against the fake pylxd client in
``tests/fake_lxd.py`` — no LXD, no network; the only socket is the
in-process ``FakeEvents`` socketpair (so the events drain's real
``select`` guard runs). The real-LXD behaviour is covered by the
``smoke`` marker (tests/test_smoke.py).
"""

from __future__ import annotations

from typing import Any

import pytest
from pylxd import EventType

from upgrade_verify import config, lxd
from tests import fake_lxd


def make_tool_client(**kwargs) -> fake_lxd.FakeClient:
    """A fake client as ``lxd.connect(project=…)`` would return it."""
    return fake_lxd.FakeClient(project="uv-unit", **kwargs)


# ---------------------------------------------------------------------------
# Client factory
# ---------------------------------------------------------------------------


class TestConnect:
    def test_no_socket_found_is_a_clear_error(self, monkeypatch):
        monkeypatch.setattr(config, "resolve_socket", lambda **kw: None)
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.connect()
        assert "no LXD unix socket found" in str(excinfo.value)
        assert config.SNAP_LXD_SOCKET in str(excinfo.value)


# ---------------------------------------------------------------------------
# Host defaults (default-project-scoped client)
# ---------------------------------------------------------------------------


class TestHostDefaults:
    def test_pool_comes_from_default_profiles_root_disk(self):
        client = fake_lxd.host_client()
        assert lxd.host_default_pool(client) == "default"

    def test_missing_root_disk_is_a_clear_error(self):
        client = fake_lxd.FakeClient(default_profile_devices={})
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.host_default_pool(client)
        assert "no root disk device" in str(excinfo.value)
        assert "--pool" in str(excinfo.value)

    def test_bridge_from_network_key(self):
        assert lxd.host_bridge(fake_lxd.host_client()) == "lxdbr0"

    def test_bridge_from_legacy_parent_key(self):
        client = fake_lxd.FakeClient(default_profile_devices={
            "eth0": {"type": "nic", "name": "eth0", "parent": "br0"},
        })
        assert lxd.host_bridge(client) == "br0"

    def test_missing_eth0_is_a_clear_error(self):
        client = fake_lxd.FakeClient(default_profile_devices={})
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.host_bridge(client)
        assert "no eth0 device" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Project bootstrap
# ---------------------------------------------------------------------------


class TestEnsureProject:
    def test_creates_project_with_restricted_features(self):
        client = make_tool_client()
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        assert len(client.projects.create_calls) == 1
        call = client.projects.create_calls[0]
        assert call["name"] == "uv-unit"
        assert call["config"] == {
            "features.images": "false",
            "features.networks": "false",
            "features.profiles": "true",
        }
        assert call["description"]

    def test_configures_the_empty_default_profile(self):
        client = make_tool_client()
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        devices = client.default_profile().devices
        assert devices == {
            "root": {"type": "disk", "path": "/", "pool": "workshop"},
            "eth0": {"type": "nic", "name": "eth0", "network": "lxdbr0"},
        }

    def test_profile_save_waits_for_the_async_operation(self):
        client = make_tool_client()
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        profile = client.default_profile()
        assert profile.save_count == 1
        assert profile.save_waits == [True]

    def test_idempotent_when_project_and_profile_already_correct(self):
        client = make_tool_client()
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        created = client.projects.create_calls
        profile = client.default_profile()
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        # No second create, no second save.
        assert client.projects.create_calls == created
        assert profile.save_count == 1

    def test_existing_project_is_not_recreated(self):
        client = make_tool_client()
        client.add_project("uv-unit")
        creates = len(client.projects.create_calls)
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        assert len(client.projects.create_calls) == creates

    def test_corrects_a_foreign_default_profile(self):
        client = make_tool_client()
        client.add_project("uv-unit")
        client.default_profile().devices = {"root": {"type": "disk", "path": "/",
                                                     "pool": "default"}}
        lxd.ensure_project(client, "uv-unit", "workshop", "lxdbr0")
        assert client.default_profile().devices["root"]["pool"] == "workshop"


# ---------------------------------------------------------------------------
# Snapshot-capability probe
# ---------------------------------------------------------------------------


class TestProbe:
    def test_cache_miss_probes_and_caches(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        result = lxd.probe_pool(client, "workshop", state_path=state_path)
        assert result.capable is True
        assert result.cached is False
        assert result.driver == "zfs"
        assert result.detail.startswith("snapshot+restore")
        # the scratch instance exercised snapshot + restore and is gone
        assert client.instances.create_calls == [(
            {
                "name": lxd.PROBE_INSTANCE,
                "devices": {"root": {"type": "disk", "path": "/",
                                     "pool": "workshop"}},
                "source": {"type": "none"},
            },
            True,
        )]
        instance = client.instances.created[0]
        assert ("snapshot-create", lxd.PROBE_SNAPSHOT, False, True) \
            in instance.calls
        assert ("restore", lxd.PROBE_SNAPSHOT, True) in instance.calls
        assert ("delete", True) in instance.calls
        assert client.instances_map == {}
        # the result is persisted per (server version, pool)
        state = config.read_state(state_path)
        entry = state["probe_cache"][f"{fake_lxd.SERVER_VERSION}|workshop"]
        assert entry["capable"] is True
        assert entry["driver"] == "zfs"

    def test_cache_hit_skips_the_probe(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        first = lxd.probe_pool(client, "workshop", state_path=state_path)
        assert first.cached is False
        creates = len(client.instances.create_calls)
        second = lxd.probe_pool(client, "workshop", state_path=state_path)
        assert second.cached is True
        assert second.capable is True
        assert len(client.instances.create_calls) == creates

    def test_force_reprobes_despite_the_cache(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        lxd.probe_pool(client, "workshop", state_path=state_path)
        creates = len(client.instances.create_calls)
        result = lxd.probe_pool(client, "workshop", state_path=state_path,
                                force=True)
        assert result.cached is False
        assert len(client.instances.create_calls) == creates + 1

    def test_failing_probe_cleans_up_and_caches_the_failure(self, tmp_path):
        client = make_tool_client()
        original = client.instances.create

        def create_fail_snapshot(config, wait=False, target=None):
            instance = original(config, wait, target)
            instance.fail_snapshot = True
            return instance

        client.instances.create = create_fail_snapshot
        state_path = tmp_path / "state.json"
        result = lxd.probe_pool(client, "workshop", state_path=state_path)
        assert result.capable is False
        assert result.cached is False
        assert "simulated snapshot failure" in result.detail
        # the scratch instance is deleted even though the probe failed
        assert client.instances_map == {}
        state = config.read_state(state_path)
        entry = state["probe_cache"][f"{fake_lxd.SERVER_VERSION}|workshop"]
        assert entry["capable"] is False
        assert "simulated snapshot failure" in entry["error"]

    def test_failing_probe_caches_inability(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        # seed the cache with an incapable result, as a failed probe would
        config.write_state(
            {
                "probe_cache": {
                    f"{fake_lxd.SERVER_VERSION}|workshop": {
                        "capable": False,
                        "driver": "zfs",
                        "probed_at": "2026-12-10T00:00:00+00:00",
                        "error": "snapshots not supported",
                    }
                }
            },
            state_path,
        )
        cached = lxd.probe_pool(client, "workshop", state_path=state_path)
        assert cached.capable is False
        assert cached.cached is True

    def test_check_pool_capability_raises_with_remediation(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        config.write_state(
            {
                "probe_cache": {
                    f"{fake_lxd.SERVER_VERSION}|workshop": {
                        "capable": False,
                        "driver": "zfs",
                        "probed_at": "2026-12-10T00:00:00+00:00",
                        "error": "snapshots not supported",
                    }
                }
            },
            state_path,
        )
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.check_pool_capability(client, "workshop", state_path=state_path)
        message = str(excinfo.value)
        # the fail-clearly remediation is actionable (proposal §3.3)
        assert "storage pool 'workshop'" in message
        assert "driver 'zfs'" in message
        assert "upgrade-verify run --pool" in message
        assert "config.toml" in message
        assert "Available pools: default(dir), workshop(zfs)" in message

    def test_capable_pool_passes_the_preflight(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        result = lxd.check_pool_capability(client, "workshop",
                                          state_path=state_path)
        assert result.capable is True

    def test_missing_pool_is_a_clear_error(self, tmp_path):
        client = make_tool_client()
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.probe_pool(client, "nope", state_path=tmp_path / "state.json")
        assert "storage pool 'nope' does not exist" in str(excinfo.value)

    def test_vm_probe_creates_an_empty_vm_and_caches_under_the_vm_key(
        self, tmp_path
    ):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        result = lxd.probe_pool(client, "workshop", state_path=state_path,
                                vm=True)
        assert result.capable is True
        assert result.cached is False
        assert "virtual machine" in result.detail
        body, wait = client.instances.create_calls[0]
        assert wait is True
        assert body == {
            "name": lxd.PROBE_INSTANCE,
            "type": "virtual-machine",
            "devices": {"root": {"type": "disk", "path": "/",
                                  "pool": "workshop"}},
            "source": {"type": "none"},
        }
        state = config.read_state(state_path)
        assert state["probe_cache"][
            f"{fake_lxd.SERVER_VERSION}|workshop|vm"]["capable"] is True

    def test_vm_and_container_probes_are_cached_independently(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        lxd.probe_pool(client, "workshop", state_path=state_path, vm=True)
        lxd.probe_pool(client, "workshop", state_path=state_path)
        cache = config.read_state(state_path)["probe_cache"]
        assert sorted(cache) == [
            f"{fake_lxd.SERVER_VERSION}|workshop",
            f"{fake_lxd.SERVER_VERSION}|workshop|vm",
        ]
        # both scratch instances were cleaned up
        assert client.instances_map == {}

    def test_vm_capability_preflight_uses_the_vm_cache(self, tmp_path):
        client = make_tool_client()
        state_path = tmp_path / "state.json"
        result = lxd.check_pool_capability(client, "workshop",
                                           state_path=state_path, vm=True)
        assert result.capable is True
        assert config.read_state(state_path)["probe_cache"][
            f"{fake_lxd.SERVER_VERSION}|workshop|vm"]["capable"] is True

    def test_probe_cache_key_vm_suffix(self):
        client = make_tool_client()
        assert lxd.probe_cache_key(client, "workshop") == \
            f"{fake_lxd.SERVER_VERSION}|workshop"
        assert lxd.probe_cache_key(client, "workshop", vm=True) == \
            f"{fake_lxd.SERVER_VERSION}|workshop|vm"


# ---------------------------------------------------------------------------
# Instance lifecycle
# ---------------------------------------------------------------------------


class TestInstanceLifecycle:
    def test_create_instance_body_and_stopped_default(self):
        client = make_tool_client()
        instance = lxd.create_instance(
            client, "c1", {"type": "image", "fingerprint": "abc"},
            devices={"root": {"type": "disk", "path": "/", "pool": "workshop"}},
        )
        assert client.instances.create_calls == [(
            {
                "name": "c1",
                "source": {"type": "image", "fingerprint": "abc"},
                "devices": {"root": {"type": "disk", "path": "/",
                                     "pool": "workshop"}},
            },
            True,
        )]
        assert lxd.instance_status(instance) == "Stopped"

    def test_create_vm_body_pins_type_memory_and_root_size(self):
        client = make_tool_client()
        instance = lxd.create_instance(
            client, "vm1", {"type": "image", "fingerprint": "abc"},
            devices={"root": {"type": "disk", "path": "/",
                              "pool": "upgrade-verify"}},
            instance_type="vm",
        )
        body, wait = client.instances.create_calls[0]
        assert wait is True
        assert body == {
            "name": "vm1",
            "source": {"type": "image", "fingerprint": "abc"},
            "type": "virtual-machine",
            "config": {"limits.memory": lxd.VM_MEMORY},
            "devices": {"root": {"type": "disk", "path": "/",
                                  "pool": "upgrade-verify",
                                  "size": lxd.VM_ROOT_SIZE}},
        }
        # the created instance reports its type (the wrapper's VM
        # detection relies on it)
        assert instance.type == "virtual-machine"
        assert lxd.VM_ROOT_SIZE == "20GiB"
        assert lxd.VM_MEMORY == "4GiB"

    def test_create_container_body_has_no_type_or_config_keys(self):
        """A container manifest must behave byte-identically to the
        pre-VM tool: no ``type``/``config`` keys sneak into the body."""
        client = make_tool_client()
        lxd.create_instance(client, "c1", {"type": "image", "alias": "24.04"})
        body, _ = client.instances.create_calls[0]
        assert body == {"name": "c1",
                        "source": {"type": "image", "alias": "24.04"}}
        assert "type" not in body and "config" not in body

    def test_create_container_config_passthrough(self):
        client = make_tool_client()
        lxd.create_instance(client, "c1", {"type": "image", "alias": "24.04"},
                            config={"user.x": "y"})
        body, _ = client.instances.create_calls[0]
        assert body["config"] == {"user.x": "y"}
        assert "type" not in body

    def test_unknown_instance_type_is_rejected(self):
        client = make_tool_client()
        with pytest.raises(ValueError, match="instance_type"):
            lxd.create_instance(client, "c1", {"type": "none"},
                                instance_type="qemu")

    def test_start_and_stop_wait(self):
        client = make_tool_client()
        instance = client.add_instance("c1")
        lxd.start_instance(instance)
        assert ("start", 30, True, True) in instance.calls
        lxd.stop_instance(instance)
        assert ("stop", 30, True, True) in instance.calls

    def test_delete_stops_a_running_instance_first(self):
        client = make_tool_client()
        instance = client.add_instance("c1", status="Running")
        lxd.delete_instance(instance)
        actions = [call[0] for call in instance.calls]
        assert actions == ["state", "stop", "delete"]
        assert ("delete", True) in instance.calls

    def test_delete_does_not_stop_a_stopped_instance(self):
        client = make_tool_client()
        instance = client.add_instance("c1", status="Stopped")
        lxd.delete_instance(instance)
        assert ("stop", 30, True, True) not in instance.calls
        assert ("delete", True) in instance.calls


# ---------------------------------------------------------------------------
# Virtual machines: agent/cloud-init waits, type-aware start and restore
# ---------------------------------------------------------------------------


class TestVmWaits:
    def test_start_instance_waits_for_the_agent_on_a_vm(self):
        instance = fake_lxd.FakeInstance("vm1", instance_type="virtual-machine")
        lxd.start_instance(instance, agent_timeout=5)
        assert ("start", 30, True, True) in instance.calls
        # the agent poll ran (exec ["echo", "ok"]) and succeeded
        assert instance.execute_calls[0][0] == ("echo", "ok")

    def test_start_instance_does_not_exec_into_a_container(self):
        instance = fake_lxd.FakeInstance("c1")
        lxd.start_instance(instance)
        assert ("start", 30, True, True) in instance.calls
        assert instance.execute_calls == []

    def test_wait_agent_ready_polls_until_exec_succeeds(self):
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine",
            exec_results=[fake_lxd.FakeExecResult(1, "", "agent starting")],
        )
        lxd.wait_agent_ready(instance, timeout=5, poll=0.0)
        # first poll failed, second succeeded — both were agent probes
        assert [call[0] for call in instance.execute_calls] == \
            [("echo", "ok"), ("echo", "ok")]

    def test_wait_agent_ready_tolerates_exec_errors(self, monkeypatch):
        instance = fake_lxd.FakeInstance("vm1", instance_type="virtual-machine")
        original = instance.execute
        calls = {"n": 0}

        def execute(commands, environment=None, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise fake_lxd.api_error("LXD VM agent is not currently "
                                         "running")
            return original(commands, environment, **kwargs)

        monkeypatch.setattr(instance, "execute", execute)
        lxd.wait_agent_ready(instance, timeout=5, poll=0.0)
        assert calls["n"] == 2

    def test_wait_agent_ready_times_out_with_a_clear_error(self):
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine", exit_code=1)
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.wait_agent_ready(instance, timeout=0.05, poll=0.01)
        assert "agent in virtual machine 'vm1'" in str(excinfo.value)
        assert "did not become reachable" in str(excinfo.value)

    def test_wait_cloud_init_waits_for_status_done(self):
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine",
            exec_results=[fake_lxd.FakeExecResult(0, "status: running\n"),
                          fake_lxd.FakeExecResult(0, "status: done\n")],
        )
        lxd.wait_cloud_init(instance, timeout=5, poll=0.0)
        assert len(instance.execute_calls) == 2
        assert list(instance.execute_calls[0][0]) == ["cloud-init", "status"]

    def test_wait_cloud_init_fails_fast_on_error(self):
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine",
            exec_results=[fake_lxd.FakeExecResult(0, "status: error\n")],
        )
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.wait_cloud_init(instance, timeout=5, poll=0.0)
        assert "cloud-init reported 'status: error'" in str(excinfo.value)

    def test_wait_cloud_init_timeout_names_the_last_status(self):
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine",
            exec_results=[fake_lxd.FakeExecResult(0, "status: running\n")],
            exit_code=0, stdout="status: running\n",
        )
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.wait_cloud_init(instance, timeout=0.05, poll=0.01)
        assert "did not finish" in str(excinfo.value)
        assert "running" in str(excinfo.value)


class TestRestoreSnapshotVm:
    def _vm(self, **kwargs) -> fake_lxd.FakeInstance:
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine", **kwargs)
        instance.snapshot_names = ["pre-upgrade"]
        return instance

    def test_running_vm_restore_stops_restores_starts_and_waits(self):
        instance = self._vm(status="Running")
        lxd.restore_snapshot(instance, "pre-upgrade")
        actions = [call[0] for call in instance.calls]
        assert actions == ["state", "stop", "restore", "start"]
        assert ("restore", "pre-upgrade", True) in instance.calls
        # the VM came back booted AND agent-alive: the start's agent
        # wait ran an exec probe that succeeded
        assert lxd.instance_status(instance) == "Running"
        assert instance.execute_calls[0][0] == ("echo", "ok")

    def test_stopped_vm_restore_only_restores(self):
        instance = self._vm(status="Stopped")
        lxd.restore_snapshot(instance, "pre-upgrade")
        actions = [call[0] for call in instance.calls]
        assert actions == ["state", "restore"]
        assert lxd.instance_status(instance) == "Stopped"
        assert instance.execute_calls == []

    def test_failed_vm_restore_restarts_and_wraps_the_error(self):
        instance = self._vm(status="Running", restore_errors=[
            'Snapshot "pre-upgrade" cannot be restored due to '
            "subsequent snapshot(s). Set zfs.remove_snapshots to override"
        ])
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.restore_snapshot(instance, "pre-upgrade")
        message = str(excinfo.value)
        assert "cannot restore snapshot 'pre-upgrade' on virtual machine " \
            "'vm1'" in message
        assert "cannot be restored due to subsequent snapshot" in message
        # the pre-restore state was preserved: the stopped-for-restore VM
        # was started again (best effort) even though the restore failed
        actions = [call[0] for call in instance.calls]
        assert actions == ["state", "stop", "start"]
        assert lxd.instance_status(instance) == "Running"

    def test_container_restore_stays_passthrough(self):
        instance = fake_lxd.FakeInstance("c1", status="Running")
        instance.snapshot_names = ["pre-upgrade"]
        lxd.restore_snapshot(instance, "pre-upgrade")
        assert [call[0] for call in instance.calls] == ["restore"]
        assert instance.execute_calls == []


# ---------------------------------------------------------------------------
# Snapshots
# ---------------------------------------------------------------------------


class TestSnapshots:
    def test_create_snapshot_is_stateless_and_waits(self):
        instance = fake_lxd.FakeInstance("c1")
        lxd.create_snapshot(instance, lxd.SNAPSHOT_PRE_UPGRADE)
        assert instance.snapshot_names == [lxd.SNAPSHOT_PRE_UPGRADE]
        assert ("snapshot-create", "pre-upgrade", False, True) in instance.calls

    def test_vm_snapshot_flushes_the_guest_first(self):
        """A running VM's snapshot only captures the host-side disk —
        guest page-cache writes must be flushed (sync) into it first,
        or a restore resurrects files with empty/stale bodies."""
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine")
        lxd.create_snapshot(instance, "pre-upgrade")
        assert instance.execute_calls[0][0] == ("sync",)
        assert ("snapshot-create", "pre-upgrade", False, True) \
            in instance.calls

    def test_vm_snapshot_proceeds_when_sync_cannot_run(self):
        """The stopped, agent-less scratch VM of the capability probe
        cannot be exec'd into — the snapshot must still happen."""
        instance = fake_lxd.FakeInstance(
            "vm1", instance_type="virtual-machine", exit_code=1)

        def broken_execute(commands, environment=None, **kwargs):
            raise fake_lxd.api_error("LXD VM agent is not currently running")

        instance.execute = broken_execute
        lxd.create_snapshot(instance, "pre-upgrade")
        assert instance.snapshot_names == ["pre-upgrade"]

    def test_container_snapshot_never_execs_into_the_instance(self):
        instance = fake_lxd.FakeInstance("c1")
        lxd.create_snapshot(instance, "pre-upgrade")
        assert instance.execute_calls == []

    def test_list_snapshot_names_demangles_pylxd_warts(self):
        instance = fake_lxd.FakeInstance("c1")
        instance.snapshot_names = [lxd.SNAPSHOT_PRE_UPGRADE,
                                   lxd.SNAPSHOT_POST_UPGRADE]
        # the fake mimics pylxd: "pre-upgrade?project=uv-unit"
        assert lxd.list_snapshot_names(instance) == ["pre-upgrade",
                                                    "post-upgrade"]

    def test_restore_snapshot_forwards_name_and_wait(self):
        instance = fake_lxd.FakeInstance("c1")
        instance.snapshot_names = ["pre-upgrade"]
        lxd.restore_snapshot(instance, "pre-upgrade")
        assert ("restore", "pre-upgrade", True) in instance.calls

    def test_restore_snapshot_failure_is_wrapped_in_lxd_error(self):
        # increment 8: the raw pylxd failure — notably the
        # copy-on-write pools' refusal to roll back past a newer
        # snapshot — must surface as LxdError, never a raw exception
        instance = fake_lxd.FakeInstance("c1", restore_errors=[
            'Snapshot "pre-upgrade" cannot be restored due to '
            "subsequent snapshot(s). Set zfs.remove_snapshots to override"
        ])
        instance.snapshot_names = ["pre-upgrade"]
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.restore_snapshot(instance, "pre-upgrade")
        message = str(excinfo.value)
        assert "cannot restore snapshot 'pre-upgrade' on instance 'c1'" \
            in message
        assert "cannot be restored due to subsequent snapshot" in message

    def test_delete_snapshot_removes_the_snapshot(self):
        instance = fake_lxd.FakeInstance("c1")
        instance.snapshot_names = ["pre-upgrade", "post-upgrade"]
        lxd.delete_snapshot(instance, "post-upgrade")
        assert instance.snapshot_names == ["pre-upgrade"]
        assert ("snapshot-delete", "post-upgrade", True) in instance.calls

    def test_delete_missing_snapshot_raises_lxd_error(self):
        instance = fake_lxd.FakeInstance("c1")
        instance.snapshot_names = ["pre-upgrade"]
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.delete_snapshot(instance, "post-upgrade")
        assert "cannot delete snapshot 'post-upgrade' of instance 'c1'" \
            in str(excinfo.value)

    def test_snapshot_name_constants(self):
        assert lxd.SNAPSHOT_PRE_UPGRADE == "pre-upgrade"
        assert lxd.SNAPSHOT_POST_UPGRADE == "post-upgrade"


# ---------------------------------------------------------------------------
# Exec and file push
# ---------------------------------------------------------------------------


class TestExecAndFiles:
    def test_run_command_captures_exit_code_and_output(self):
        instance = fake_lxd.FakeInstance("c1", exit_code=3, stdout="out\n",
                                         stderr="err\n")
        result = lxd.run_command(instance, ["lsb_release", "-cs"],
                                 environment={"FOO": "bar"})
        assert result == lxd.CommandResult(exit_code=3, stdout="out\n",
                                           stderr="err\n")
        assert instance.execute_calls == [(("lsb_release", "-cs"),
                                           {"FOO": "bar"})]

    def test_run_command_without_environment_passes_empty_dict(self):
        instance = fake_lxd.FakeInstance("c1")
        lxd.run_command(instance, ["true"])
        assert instance.execute_calls == [(("true",), {})]

    def test_push_file_uses_files_put(self):
        instance = fake_lxd.FakeInstance("c1")
        lxd.push_file(instance, "/tmp/marker.txt", b"data\n")
        assert instance.files.pushed == {"/tmp/marker.txt": b"data\n"}


# ---------------------------------------------------------------------------
# Polled instance creation (download progress) and streamed exec
# ---------------------------------------------------------------------------


class TestCreateInstanceProgress:
    def _script(self, client, *readings, status="Success", err=""):
        """Queue the polled create operation's results: one Running
        poll per changed ``download_progress`` reading, then the
        terminal operation."""
        client.operations.script = [
            fake_lxd.FakeOperation("Running", {"download_progress": value})
            for value in readings
        ]
        client.operations.script.append(
            fake_lxd.FakeOperation(status, err=err))

    def test_on_progress_emits_each_changed_reading_and_returns_the_instance(
        self, monkeypatch
    ):
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        self._script(client, "10%", "48%", "48%", "100%")
        seen: list[str] = []
        instance = lxd.create_instance(
            client, "c1", {"type": "image", "alias": "24.04"},
            on_progress=seen.append)
        # each CHANGED reading was handed over verbatim (the repeated
        # "48%" was not), and the created instance came back, stopped
        assert seen == ["10%", "48%", "100%"]
        assert instance is client.instances_map["c1"]
        assert lxd.instance_status(instance) == "Stopped"
        # the raw POST was used — not the blocking manager create
        body, target = client.instance_post_calls[0]
        assert body == {"name": "c1",
                        "source": {"type": "image", "alias": "24.04"}}
        assert client.instances.create_calls == []

    def test_cached_image_never_calls_the_callback(self, monkeypatch):
        """An operation without download_progress (the image is already
        in LXD's cache) reports nothing — the caller's cue to fall
        back to a generic message."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.operations.script = [
            fake_lxd.FakeOperation("Running"),
            fake_lxd.FakeOperation("Success"),
        ]
        seen: list[str] = []
        instance = lxd.create_instance(client, "c1", {"type": "image"},
                                       on_progress=seen.append)
        assert seen == []
        assert instance is client.instances_map["c1"]

    def test_failure_operation_raises_the_ops_err(self, monkeypatch):
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        self._script(client, status="Failure",
                     err="Image download failed: 404")
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.create_instance(client, "c1", {"type": "image"},
                                 on_progress=lambda percent: None)
        message = str(excinfo.value)
        assert "cannot create instance 'c1'" in message
        assert "the create operation failed" in message
        assert "Image download failed: 404" in message

    def test_post_api_error_is_wrapped_in_lxd_error(self):
        client = make_tool_client()

        def broken_post(json=None, target=None):
            raise fake_lxd.api_error("invalid source: nope")

        client.api.instances.post = broken_post
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.create_instance(client, "c1", {"type": "image"},
                                 on_progress=lambda percent: None)
        message = str(excinfo.value)
        assert "cannot create instance 'c1'" in message
        assert "invalid source: nope" in message

    def test_on_progress_none_still_uses_the_blocking_manager_create(self):
        """The default path is byte-identical to before: one
        ``instances.create(body, wait=True)``, no raw POST."""
        client = make_tool_client()
        lxd.create_instance(client, "c1", {"type": "image", "alias": "24.04"})
        assert client.instance_post_calls == []
        assert client.instances.create_calls == [(
            {"name": "c1", "source": {"type": "image", "alias": "24.04"}},
            True,
        )]
        # no events subscription either — nothing beyond the plain create
        assert client.events_calls == []

    def test_should_abort_ends_the_poll_loop_promptly(self, monkeypatch):
        """A cancel condition observed at a tick's head stops the
        poll PROMPTLY — no further ``operations.get`` call or sleep —
        so an executor-abandoned worker (a provision timeout, Ctrl-C)
        does not keep polling LXD until the operation ends on its own."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        self._script(client, "10%")
        state = {"aborted": False}

        def should_abort() -> bool:
            return state["aborted"]

        seen: list[str] = []

        def on_progress(percent: str) -> None:
            state["aborted"] = True  # flip the condition mid-download
            seen.append(percent)

        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.create_instance(client, "c1", {"type": "image"},
                                on_progress=on_progress,
                                should_abort=should_abort)
        assert "cannot create instance 'c1'" in str(excinfo.value)
        assert "provision aborted" in str(excinfo.value)
        assert seen == ["10%"]  # the first tick ran, reported, and…
        # …the second tick's head saw the abort and stopped BEFORE any
        # further operation poll: exactly one operations.get happened.
        assert len(client.operations.got) == 1
        # the events stream of the aborted create was closed exactly
        # once — the abort path still reaches the finally's guarded
        # terminate, and the guard keeps it from firing twice
        assert client.events_stream.terminated is True
        assert client.events_stream.terminate_calls == 1

    def test_should_abort_none_keeps_polling_to_the_terminal_status(
        self, monkeypatch
    ):
        """Without a cancel condition the loop is unchanged: it polls
        until the operation reaches its terminal status."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        self._script(client, "10%", "90%")
        seen: list[str] = []
        instance = lxd.create_instance(
            client, "c1", {"type": "image"}, on_progress=seen.append)
        assert seen == ["10%", "90%"]
        assert instance is client.instances_map["c1"]
        assert len(client.operations.got) == 3  # both polls + Success

    def test_wait_false_with_on_progress_is_rejected(self):
        """The progress callback implies wait=True (the poll ends only
        at a terminal operation status) — a silently ignored ``wait``
        would be a misleading signature, so it is an explicit error."""
        client = make_tool_client()
        with pytest.raises(AssertionError, match="wait=True"):
            lxd.create_instance(client, "c1", {"type": "image"},
                                on_progress=lambda percent: None,
                                wait=False)
        # nothing was created — the guard fired before the raw POST
        assert client.instance_post_calls == []


def op_event(operation_id: str,
             download_progress: str | None = None) -> dict[str, Any]:
    """One LXD operation event, as pylxd's events websocket client
    delivers it — the probe-verified envelope:
    ``{"type": "operation", "metadata": {"id": <op id>,
    "metadata": {"download_progress": <reading>}}}``."""
    inner: dict[str, Any] = {
        "entity_url": "/1.0/instances/c1?project=uv-unit"
    }
    if download_progress is not None:
        inner["download_progress"] = download_progress
    return {
        "type": "operation",
        "metadata": {
            "id": operation_id,
            "class": "task",
            "status": "Running",
            "metadata": inner,
        },
    }


class TestCreateInstanceProgressEvents:
    """The EVENTS-stream feed of the polled create.

    Probe-verified on this host's LXD 6.10.3: the image-download
    percents travel ONLY over ``/1.0/events`` (the REST-polled
    operation metadata stays ``entity_url``-only), so the polled
    create drains pylxd's synchronous Operation-events websocket on
    its own poll thread. Exercised hermetically against
    :class:`tests.fake_lxd.FakeEvents` — a ``socketpair``, so the
    wrapper's real ``select`` guard runs; it is the only socket these
    tests ever touch. The create's operation id in the fake is
    ``instance-create-1`` (first raw POST).
    """

    def _script(self, client, running: int, status: str = "Success",
                err: str = "") -> None:
        """Queue the REST poll's answers: ``running`` ticks of an
        operation without ``download_progress`` (the 6.10.3 shape —
        the percents arrive via events, not REST), then the terminal
        one."""
        client.operations.script = [
            fake_lxd.FakeOperation("Running") for _ in range(running)
        ]
        client.operations.script.append(
            fake_lxd.FakeOperation(status, err=err))

    def test_events_percents_fire_the_callback(self, monkeypatch):
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("instance-create-1", "rootfs: 10% (5.5MB/s)"),
            op_event("instance-create-1", "rootfs: 48% (53.4MB/s)"),
        )
        self._script(client, running=2)
        seen: list[str] = []
        instance = lxd.create_instance(client, "c1", {"type": "image"},
                                       on_progress=seen.append)
        # the events readings surfaced as normalized "N%" percents
        assert seen == ["10%", "48%"]
        assert instance is client.instances_map["c1"]
        # subscribed to Operation events only, once, and the stream was
        # closed exactly once on the way out
        assert client.events_calls[0] == {EventType.Operation}
        assert client.events_stream.terminated is True
        assert client.events_stream.terminate_calls == 1

    def test_events_for_other_operations_are_ignored(self, monkeypatch):
        """A concurrent LXD task streams its own operation events on
        the same socket — only the CREATE operation's readings count."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("some-other-operation", "rootfs: 77% (9MB/s)"),
            op_event("instance-create-1", "rootfs: 21% (2MB/s)"),
        )
        self._script(client, running=2)
        seen: list[str] = []
        lxd.create_instance(client, "c1", {"type": "image"},
                            on_progress=seen.append)
        assert seen == ["21%"]

    def test_events_same_percent_at_different_speed_fires_once(
        self, monkeypatch
    ):
        """The stream repeats a percent whenever the transfer speed
        changes ("rootfs: 48% (5.0MB/s)", "rootfs: 48% (53.4MB/s)"):
        normalized, they are ONE reading — the dedup collapses them."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("instance-create-1", "rootfs: 48% (5.0MB/s)"),
            op_event("instance-create-1", "rootfs: 48% (53.4MB/s)"),
            op_event("instance-create-1", "rootfs: 60% (53.5MB/s)"),
        )
        self._script(client, running=2)
        seen: list[str] = []
        lxd.create_instance(client, "c1", {"type": "image"},
                            on_progress=seen.append)
        assert seen == ["48%", "60%"]

    def test_events_non_percent_readings_fire_nothing_and_do_not_crash(
        self, monkeypatch
    ):
        """Readings without a percent figure (the byte-count form) and
        non-dict messages surface nothing — and never break the
        create, which finishes as usual."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("instance-create-1", "rootfs: 45.7MB/45.7MB"),
            "not-a-dict-message",
            op_event("instance-create-1", "rootfs: 61% (5MB/s)"),
        )
        self._script(client, running=2)
        seen: list[str] = []
        instance = lxd.create_instance(client, "c1", {"type": "image"},
                                       on_progress=seen.append)
        assert seen == ["61%"]
        assert instance is client.instances_map["c1"]

    def test_events_metadata_stage_reading_is_dropped(self, monkeypatch):
        """Probe-verified on 6.10.3: LXD first fetches the image's
        metadata file ("metadata: 100% (626.73MB/s)") and only then
        the rootfs ("rootfs: N% (…)"). The metadata-stage reading must
        NOT reach the callback — its instant "100%" would pin the
        pipeline's ≥10-percent-step throttle at 100 and swallow every
        real rootfs percent after it."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("instance-create-1", "metadata: 100% (626.73MB/s)"),
            op_event("instance-create-1", "rootfs: 5% (30.32MB/s)"),
            op_event("instance-create-1", "rootfs: 15% (40.1MB/s)"),
        )
        self._script(client, running=2)
        seen: list[str] = []
        lxd.create_instance(client, "c1", {"type": "image"},
                            on_progress=seen.append)
        assert seen == ["5%", "15%"]

    def test_events_connect_failure_degrades_to_the_rest_poll(
        self, monkeypatch
    ):
        """A refused websocket handshake costs nothing: the create
        proceeds with the retained REST poll alone — exactly the
        pre-events behaviour — and no stream is left to terminate."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.fail_connect = True
        client.operations.script = [
            fake_lxd.FakeOperation("Running", {"download_progress": "10%"}),
            fake_lxd.FakeOperation("Running", {"download_progress": "90%"}),
            fake_lxd.FakeOperation("Success"),
        ]
        seen: list[str] = []
        instance = lxd.create_instance(client, "c1", {"type": "image"},
                                       on_progress=seen.append)
        assert seen == ["10%", "90%"]
        assert instance is client.instances_map["c1"]
        assert client.events_stream.connect_calls == 1
        assert client.events_stream.terminated is False  # never opened

    def test_events_stream_dying_mid_download_keeps_earlier_readings(
        self, monkeypatch
    ):
        """A stream that dies mid-download goes silent — no crash, the
        readings already reported stay reported, the reading that was
        queued LXD-side but never surfaced is lost, and the create
        still finishes through the retained REST poll."""
        monkeypatch.setattr(lxd, "CREATE_POLL_INTERVAL", 0.0)
        client = make_tool_client()
        client.events_stream.feed(
            op_event("instance-create-1", "rootfs: 30% (5MB/s)"))
        self._script(client, running=3)
        seen: list[str] = []

        def on_progress(percent: str) -> None:
            seen.append(percent)
            if len(seen) == 1:  # the stream dies with a reading pending
                client.events_stream.feed(
                    op_event("instance-create-1", "rootfs: 60% (5MB/s)"))
                client.events_stream.dead = True

        instance = lxd.create_instance(client, "c1", {"type": "image"},
                                       on_progress=on_progress)
        assert seen == ["30%"]  # the queued 60% never surfaced
        assert instance is client.instances_map["c1"]
        # the dead stream is still closed once, best-effort
        assert client.events_stream.terminated is True
        assert client.events_stream.terminate_calls == 1


class TestRunCommandStreaming:
    def test_on_output_receives_chunks_and_stdout_stays_byte_identical(self):
        text = ("Reading package lists...\n"
                "Need to get 45.7 MB of archives.\n"
                "Fetched 45.7 MB in 4s")
        streamed_instance = fake_lxd.FakeInstance("c1", stdout=text)
        chunks: list[str] = []
        streamed = lxd.run_command(streamed_instance, ["apt-get", "update"],
                                   on_output=chunks.append)
        # the chunks were delivered live (the fake streams line-by-line
        # — the trailing partial line is a chunk of its own) ...
        assert chunks == ["Reading package lists...\n",
                          "Need to get 45.7 MB of archives.\n",
                          "Fetched 45.7 MB in 4s"]
        # ... and the capture is byte-identical to the buffered run:
        # pylxd empties its own buffer once a handler is installed, so
        # the accumulation in run_command is what restores the stdout
        buffered = lxd.run_command(
            fake_lxd.FakeInstance("c2", stdout=text), ["apt-get", "update"])
        assert streamed.exit_code == buffered.exit_code == 0
        assert streamed.stdout == buffered.stdout == text
        assert streamed.stderr == buffered.stderr == ""

    def test_streaming_exec_asks_pylxd_for_raw_bytes(self):
        """The streamed path passes decode=False: pylxd's default
        decodes EVERY websocket message separately and strictly, which
        is exactly what must not happen (see the split-character
        test below)."""
        instance = fake_lxd.FakeInstance("c1", stdout="out\n")
        lxd.run_command(instance, ["true"], on_output=lambda chunk: None)
        assert instance.execute_options[0]["decode"] is False
        assert callable(instance.execute_options[0]["stdout_handler"])

    def test_a_multibyte_character_split_across_chunks_does_not_raise(self):
        """pylxd decodes every websocket message separately with a
        STRICT decoder; a multi-byte UTF-8 character split across two
        messages (e.g. localized apt output) would raise
        UnicodeDecodeError inside its client thread. The incremental
        decoder in run_command must reassemble it instead: no raise,
        the callback receives the correct text (no U+FFFD), and the
        accumulated stdout stays byte-identical to the buffered run."""
        text = "Grüße aus München — Package: naïve\n"
        raw = text.encode("utf-8")
        instance = fake_lxd.FakeInstance(
            "c1", stdout=text,
            # boundaries chosen to split multi-byte characters (the
            # fake hands these over verbatim, like pylxd's messages)
            stdout_chunks=[raw[:3], raw[3:9], raw[9:14], raw[14:]])
        received: list[str] = []
        result = lxd.run_command(instance, ["apt-get", "update"],
                                 on_output=received.append)
        assert "".join(received) == text
        assert "\ufffd" not in "".join(received)
        assert result.exit_code == 0
        assert result.stdout == text
        # byte-identical to the buffered path (which decodes the
        # joined output once)
        buffered = lxd.run_command(
            fake_lxd.FakeInstance("c2", stdout=text), ["apt-get", "update"])
        assert result.stdout == buffered.stdout == text

    def test_a_last_chunk_ending_mid_character_is_flushed_to_the_callback(self):
        """The incremental decoder only ever sees the websocket
        messages; when the LAST one ends inside a multi-byte
        character, the continuation bytes never arrive. run_command
        must flush the decoder once execute() returns, so the live
        callback still receives the trailing replacement text — and
        the captured stdout must decode tolerantly (U+FFFD, no
        UnicodeDecodeError), byte-identical to the buffered path."""
        # "Grüße" truncated inside the "ß": b"Gr" + "ü" + a lone 0xC3
        raw = b"Gr\xc3\xbc\xc3"
        streamed_instance = fake_lxd.FakeInstance(
            "c1", stdout=raw, stdout_chunks=[raw[:2], raw[2:]])
        received: list[str] = []
        result = lxd.run_command(streamed_instance, ["apt-get", "update"],
                                 on_output=received.append)
        # no raise, and the callback saw the whole text INCLUDING the
        # flushed replacement for the incomplete character
        assert received == ["Gr", "ü", "\ufffd"]
        assert "".join(received) == result.stdout == "Grü\ufffd"
        assert result.exit_code == 0
        # ... and the capture matches the buffered path, which decodes
        # the same malformed bytes once with errors="replace"
        buffered = lxd.run_command(
            fake_lxd.FakeInstance("c2", stdout=raw), ["apt-get", "update"])
        assert result.exit_code == buffered.exit_code
        assert result.stdout == buffered.stdout == "Grü\ufffd"

    def test_without_on_output_nothing_is_streamed(self):
        instance = fake_lxd.FakeInstance("c1", stdout="out\n")
        result = lxd.run_command(instance, ["true"])
        # the buffered result came back whole — no handler was wired
        assert result.stdout == "out\n"

    def test_stderr_is_never_streamed(self):
        instance = fake_lxd.FakeInstance("c1", stdout="out\n",
                                        stderr="E: broken\n")
        result = lxd.run_command(instance, ["apt-get", "update"],
                                 on_output=lambda chunk: None)
        assert result.stderr == "E: broken\n"


# ---------------------------------------------------------------------------
# Project deletion
# ---------------------------------------------------------------------------


class TestDeleteProject:
    def test_plain_delete_waits_on_the_operation(self):
        client = make_tool_client()
        project = client.add_project("uv-unit")
        lxd.delete_project(client, "uv-unit")
        assert project.delete_calls == [True]
        assert "uv-unit" not in client.projects.projects

    def test_nonempty_project_hint_points_at_force(self):
        client = make_tool_client()
        client.add_project("uv-unit")
        client.add_instance("leftover")
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.delete_project(client, "uv-unit")
        message = str(excinfo.value)
        assert "cannot delete project 'uv-unit'" in message
        assert "clean --force" in message

    def test_force_delete_uses_raw_api_and_waits(self):
        client = make_tool_client()
        client.add_project("uv-unit")
        client.add_instance("leftover")
        lxd.delete_project(client, "uv-unit", force=True)
        assert client.force_deletes == [("uv-unit", {"force": 1})]
        assert client.operations.waited == ["/1.0/operations/uv-unit-force"]


# ---------------------------------------------------------------------------
# Server version / cache key
# ---------------------------------------------------------------------------


class TestServerVersion:
    def test_version_comes_from_host_info(self):
        client = make_tool_client()
        assert lxd.server_version(client) == fake_lxd.SERVER_VERSION
        assert lxd.probe_cache_key(client, "workshop") == \
            f"{fake_lxd.SERVER_VERSION}|workshop"


# ---------------------------------------------------------------------------
# Seeded-image cache (spec F)
# ---------------------------------------------------------------------------


class TestSeedCacheAlias:
    def test_the_alias_encodes_the_whole_cache_key(self):
        fp = "12a0de07e1683f41b169af0612897eae462efdeb84322281e91724c97e32fe0d"
        assert lxd.seed_cache_alias("kubuntu", fp) == \
            f"uv-seed-container-kubuntu-{fp}"
        # the instance type keeps container and VM images apart
        assert lxd.seed_cache_alias("kubuntu", fp, vm=True) == \
            f"uv-seed-vm-kubuntu-{fp}"
        # the flavour id lands verbatim (validated path-safe upstream)
        assert lxd.seed_cache_alias("my.seed_v1", "a" * 64).startswith(
            "uv-seed-container-my.seed_v1-")

    def test_the_fingerprint_is_the_invalidation_key(self):
        """A base-image update changes the fingerprint, hence the alias:
        the old cache entry stops matching (spec F)."""
        old = lxd.seed_cache_alias("kubuntu", "0" * 64)
        new = lxd.seed_cache_alias("kubuntu", "1" * 64)
        assert old != new


class TestInstanceImageFingerprint:
    def test_read_from_volatile_base_image(self):
        fp = "12a0de07e1683f41b169af0612897eae462efdeb84322281e91724c97e32fe0d"
        instance = fake_lxd.FakeInstance("c1")
        instance.config["volatile.base_image"] = fp
        assert lxd.instance_image_fingerprint(instance) == fp

    def test_missing_config_yields_none(self):
        assert lxd.instance_image_fingerprint(fake_lxd.FakeInstance("c1")) \
            is None
        instance = fake_lxd.FakeInstance("c1")
        instance.config["volatile.base_image"] = ""
        assert lxd.instance_image_fingerprint(instance) is None


class TestGetImageByAlias:
    def test_present_alias_returns_the_image(self):
        client = make_tool_client()
        image = client.add_image("a" * 64, aliases=[
            {"name": "uv-seed-container-kubuntu-" + "b" * 64,
             "description": "", "target": "a" * 64}])
        found = lxd.get_image_by_alias(
            client, "uv-seed-container-kubuntu-" + "b" * 64)
        assert found is image

    def test_missing_alias_is_a_miss_not_an_error(self):
        client = make_tool_client()
        assert lxd.get_image_by_alias(client, "uv-seed-absent") is None


class TestSeedCacheImages:
    def test_only_prefixed_images_match(self):
        client = make_tool_client()
        seeded = client.add_image("a" * 64, aliases=[
            {"name": "uv-seed-container-kubuntu-" + "a" * 64,
             "description": "", "target": "a" * 64}])
        client.add_image("b" * 64, aliases=[
            {"name": "my-own-image", "description": "", "target": "b" * 64}])
        client.add_image("c" * 64)     # no aliases at all
        assert lxd.seed_cache_images(client) == [seeded]

    def test_an_empty_store_yields_no_images(self):
        assert lxd.seed_cache_images(make_tool_client()) == []


class TestDeleteImage:
    def test_delete_removes_the_image_and_its_aliases(self):
        client = make_tool_client()
        image = client.add_image("a" * 64, aliases=[
            {"name": "uv-seed-container-kubuntu-" + "a" * 64,
             "description": "", "target": "a" * 64}])
        lxd.delete_image(image)
        assert image.deleted
        assert client.images_map == {}
        assert lxd.get_image_by_alias(
            client, "uv-seed-container-kubuntu-" + "a" * 64) is None

    def test_api_failures_wrap_into_lxd_error(self):
        client = make_tool_client()
        image = client.add_image("a" * 64)

        def failing_delete(wait=False):
            raise fake_lxd.api_error("storage is busy")

        image.delete = failing_delete
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.delete_image(image)
        assert "cannot delete image" in str(excinfo.value)


class TestPublishInstanceAsImage:
    def _alias(self, fingerprint):
        return f"uv-seed-container-kubuntu-{fingerprint}"

    def test_publish_stops_adds_the_alias_and_restarts(self):
        client = make_tool_client()
        instance = client.add_instance("c1", status="Running")
        image = lxd.publish_instance_as_image(
            instance, self._alias("a" * 64))
        # a running instance is stopped for the publish (LXD refuses
        # it otherwise) and brought back afterwards
        assert ("stop", 30, True, True) in instance.calls
        assert ("publish", False, True) in instance.calls
        assert ("start", 30, True, True) in instance.calls
        assert instance._status == "Running"
        # the image carries the cache alias and is registered
        assert image.aliases[0]["name"] == self._alias("a" * 64)
        assert image.aliases[0]["description"] == lxd.SEED_CACHE_DESCRIPTION
        assert client.images_map[image.fingerprint] is image
        assert lxd.get_image_by_alias(client, self._alias("a" * 64)) \
            is image

    def test_a_stopped_instance_is_published_as_found(self):
        client = make_tool_client()
        instance = client.add_instance("c1", status="Stopped")
        lxd.publish_instance_as_image(instance, self._alias("a" * 64))
        assert ("stop", 30, True, True) not in instance.calls
        assert ("start", 30, True, True) not in instance.calls
        assert instance._status == "Stopped"

    def test_a_publish_failure_still_restarts_the_instance(self):
        """Non-fatal by contract: the caller logs and continues, but the
        instance must never be left stopped."""
        client = make_tool_client()
        instance = client.add_instance("c1", status="Running")

        def failing_publish(*args, **kwargs):
            raise fake_lxd.api_error("The image already exists")

        instance.publish = failing_publish
        with pytest.raises(lxd.LxdError) as excinfo:
            lxd.publish_instance_as_image(instance, self._alias("a" * 64))
        assert "cannot publish instance 'c1'" in str(excinfo.value)
        assert ("stop", 30, True, True) in instance.calls
        assert ("start", 30, True, True) in instance.calls
        assert instance._status == "Running"

    def test_a_running_vm_waits_for_its_agent_again(self):
        client = make_tool_client()
        instance = client.add_instance(
            "vm1", status="Running", instance_type="virtual-machine")
        lxd.publish_instance_as_image(
            instance, self._alias("a" * 64))
        # the restart is the VM-aware one: publish, start, then the
        # agent probe exec
        assert ("publish", False, True) in instance.calls
        assert ("start", 30, True, True) in instance.calls
        assert instance.execute_calls          # the agent probe ran
        assert instance._status == "Running"
