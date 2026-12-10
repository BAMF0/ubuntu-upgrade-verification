"""Tests for tool config resolution: pool precedence, socket autodetect,
config location (no LXD calls)."""

import tomllib
from pathlib import Path

import pytest

from upgrade_verify import config


def write_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


class TestPoolResolution:
    def test_cli_flag_wins_over_env_file_and_host_default(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert (
            config.resolve_pool(
                "from-cli",
                env={"UPV_POOL": "from-env"},
                config_path=file,
                host_default="from-host",
            )
            == "from-cli"
        )

    def test_env_wins_over_file_and_host_default(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert (
            config.resolve_pool(
                None,
                env={"UPV_POOL": "from-env"},
                config_path=file,
                host_default="from-host",
            )
            == "from-env"
        )

    def test_file_wins_over_host_default(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert (
            config.resolve_pool(None, env={}, config_path=file, host_default="from-host")
            == "from-file"
        )

    def test_host_default_when_nothing_else_set(self, tmp_path):
        file = write_config(tmp_path, "")
        assert (
            config.resolve_pool(None, env={}, config_path=file, host_default="from-host")
            == "from-host"
        )

    def test_none_when_no_source_resolves(self, tmp_path):
        file = write_config(tmp_path, "")
        assert config.resolve_pool(None, env={}, config_path=file, host_default=None) is None

    def test_missing_config_file_is_ignored(self, tmp_path):
        assert (
            config.resolve_pool(
                None, env={}, config_path=tmp_path / "nope.toml", host_default="from-host"
            )
            == "from-host"
        )

    def test_blank_pool_value_in_file_is_ignored(self, tmp_path):
        file = write_config(tmp_path, 'pool = ""\n')
        assert (
            config.resolve_pool(None, env={}, config_path=file, host_default="from-host")
            == "from-host"
        )

    def test_process_env_used_when_env_argument_omitted(self, tmp_path, monkeypatch):
        monkeypatch.setenv(config.POOL_ENV_VAR, "from-env")
        file = write_config(tmp_path, "")
        assert config.resolve_pool(None, config_path=file) == "from-env"


class TestPoolSourceProvenance:
    def test_cli_source(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert config.resolve_pool_with_source(
            "from-cli", env={"UPV_POOL": "from-env"}, config_path=file,
            host_default="from-host",
        ) == ("from-cli", config.POOL_SOURCE_CLI)

    def test_env_source(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert config.resolve_pool_with_source(
            None, env={"UPV_POOL": "from-env"}, config_path=file,
            host_default="from-host",
        ) == ("from-env", config.POOL_SOURCE_ENV)

    def test_config_source(self, tmp_path):
        file = write_config(tmp_path, 'pool = "from-file"\n')
        assert config.resolve_pool_with_source(
            None, env={}, config_path=file, host_default="from-host"
        ) == ("from-file", config.POOL_SOURCE_CONFIG)

    def test_host_source_when_nothing_else(self, tmp_path):
        file = write_config(tmp_path, "")
        assert config.resolve_pool_with_source(
            None, env={}, config_path=file, host_default="from-host"
        ) == ("from-host", config.POOL_SOURCE_HOST)

    def test_no_source_at_all(self, tmp_path):
        file = write_config(tmp_path, "")
        assert config.resolve_pool_with_source(
            None, env={}, config_path=file, host_default=None
        ) == (None, None)


class TestSocketAutodetect:
    def test_prefers_snap_socket_when_present(self, tmp_path):
        snap = tmp_path / "snap.sock"
        deb = tmp_path / "deb.sock"
        snap.touch()
        deb.touch()
        assert config.resolve_socket(snap_path=snap, deb_path=deb) == str(snap)

    def test_falls_back_to_deb_socket(self, tmp_path):
        deb = tmp_path / "deb.sock"
        deb.touch()
        assert (
            config.resolve_socket(snap_path=tmp_path / "missing.sock", deb_path=deb)
            == str(deb)
        )

    def test_none_when_no_socket_exists(self, tmp_path):
        assert (
            config.resolve_socket(
                snap_path=tmp_path / "a.sock", deb_path=tmp_path / "b.sock"
            )
            is None
        )

    def test_default_socket_paths(self):
        assert config.SNAP_LXD_SOCKET == "/var/snap/lxd/common/lxd/unix.socket"
        assert config.DEB_LXD_SOCKET == "/var/lib/lxd/unix.socket"


class TestConfigFile:
    def test_read_config_parses_keys(self, tmp_path):
        file = write_config(tmp_path, 'pool = "workshop"\n')
        assert config.read_config(file) == {"pool": "workshop"}

    def test_read_config_missing_file_returns_empty(self, tmp_path):
        assert config.read_config(tmp_path / "nope.toml") == {}

    def test_malformed_config_file_raises(self, tmp_path):
        file = write_config(tmp_path, 'pool = "unterminated\n')
        with pytest.raises(tomllib.TOMLDecodeError):
            config.read_config(file)


class TestConfigLocation:
    def test_config_dir_honours_xdg_config_home(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        assert config.config_dir() == tmp_path / "upgrade-verify"
        assert config.config_file() == tmp_path / "upgrade-verify" / "config.toml"

    def test_xdg_config_home_supports_tilde(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", "~/xdgcfg")
        assert config.config_dir() == tmp_path / "xdgcfg" / "upgrade-verify"

    def test_relative_xdg_config_home_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", "relative/path")
        assert config.config_dir() == tmp_path / ".config" / "upgrade-verify"

    def test_config_dir_defaults_to_home_config(self, tmp_path, monkeypatch):
        monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        assert config.config_dir() == tmp_path / ".config" / "upgrade-verify"

    def test_ensure_config_dir_creates_directory(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        path = config.ensure_config_dir()
        assert path.is_dir()

    def test_default_project_name(self):
        assert config.DEFAULT_PROJECT == "upgrade-verifications"


class TestToolState:
    def test_state_file_lives_in_the_config_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        assert config.state_file() == tmp_path / "upgrade-verify" / "state.json"

    def test_read_state_missing_file_returns_empty(self, tmp_path):
        assert config.read_state(tmp_path / "nope.json") == {}

    def test_write_and_read_state_round_trip(self, tmp_path):
        path = tmp_path / "state.json"
        config.write_state({"probe_cache": {"6.10.3|workshop": {
            "capable": True, "driver": "zfs"}}}, path)
        assert config.read_state(path) == {"probe_cache": {
            "6.10.3|workshop": {"capable": True, "driver": "zfs"}}}
        # atomic write leaves no temp file behind
        assert not (tmp_path / "state.json.tmp").exists()

    def test_write_state_creates_parent_directory(self, tmp_path):
        path = tmp_path / "deep" / "state.json"
        config.write_state({}, path)
        assert config.read_state(path) == {}

    def test_read_state_rejects_malformed_json(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("{not json", encoding="utf-8")
        with pytest.raises(config.StateError) as excinfo:
            config.read_state(path)
        assert "not valid JSON" in str(excinfo.value)

    def test_read_state_rejects_non_object_root(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(config.StateError):
            config.read_state(path)
