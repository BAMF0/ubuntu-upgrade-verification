"""Tool configuration for upgrade-verify.

Covers the host-side tool settings (proposal §3/§5):

* config/state location: ``~/.config/upgrade-verify/`` (honours
  ``XDG_CONFIG_HOME``);
* LXD storage-pool resolution order:
  ``--pool`` flag > ``$UPV_POOL`` > ``config.toml`` > host default;
* LXD socket-path autodetection (snap socket preferred over the deb path);
* the default LXD project name;
* the tool state file (JSON) holding the snapshot-capability probe cache.

Nothing in this module talks to LXD: the "host default" pool (root-disk
pool of the default project's default profile) is supplied by the LXD
wrapper (:mod:`upgrade_verify.lxd`), and the socket is only probed with a
filesystem check.
"""

from __future__ import annotations

import json
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: Tool config/state directory name under the config base.
CONFIG_DIR_NAME = "upgrade-verify"
#: Tool config file name inside the config directory.
CONFIG_FILE_NAME = "config.toml"
#: Tool state file name inside the config directory (probe cache etc.).
STATE_FILE_NAME = "state.json"

#: Environment variable consulted for the storage pool.
POOL_ENV_VAR = "UPV_POOL"

#: Pool provenance labels returned by :func:`resolve_pool_with_source`.
POOL_SOURCE_CLI = "cli"
POOL_SOURCE_ENV = "env"
POOL_SOURCE_CONFIG = "config"
POOL_SOURCE_HOST = "host"

#: Default LXD project all tool operations are scoped to.
DEFAULT_PROJECT = "upgrade-verifications"


class StateError(Exception):
    """The tool state file is unreadable, malformed, or not writable."""

#: LXD unix socket path for a snap-installed LXD (preferred).
SNAP_LXD_SOCKET = "/var/snap/lxd/common/lxd/unix.socket"
#: LXD unix socket path for a deb-installed LXD.
DEB_LXD_SOCKET = "/var/lib/lxd/unix.socket"


def config_dir() -> Path:
    """Return the tool config/state directory (``~/.config/upgrade-verify``).

    ``XDG_CONFIG_HOME`` overrides the ``~/.config`` base when absolute
    (``~`` is expanded first). The directory is not created here; use
    :func:`ensure_config_dir`.
    """
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        expanded = os.path.expanduser(xdg)
        if Path(expanded).is_absolute():
            return Path(expanded) / CONFIG_DIR_NAME
    return Path.home() / ".config" / CONFIG_DIR_NAME


def config_file() -> Path:
    """Return the default path of the tool config file."""
    return config_dir() / CONFIG_FILE_NAME


def ensure_config_dir() -> Path:
    """Create the tool config/state directory if missing and return it."""
    path = config_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def read_config(path: str | Path | None = None) -> dict[str, Any]:
    """Parse the tool config file.

    ``path`` defaults to :func:`config_file`. A missing or empty file yields
    an empty dict; malformed TOML raises ``tomllib.TOMLDecodeError``.
    """
    file_path = Path(path) if path is not None else config_file()
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return tomllib.loads(text)


def resolve_pool(
    cli_pool: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    config_path: str | Path | None = None,
    host_default: str | None = None,
) -> str | None:
    """Resolve the LXD storage pool to use.

    Resolution order (first non-empty wins):

    1. ``cli_pool`` — the ``--pool`` CLI flag;
    2. ``$UPV_POOL`` (``env`` defaults to ``os.environ``);
    3. the ``pool`` key of the tool config file (``config_path`` defaults
       to ``~/.config/upgrade-verify/config.toml``);
    4. ``host_default`` — the host's de-facto default pool, determined via
       LXD by the caller (:func:`upgrade_verify.lxd.host_default_pool`).

    Returns ``None`` when no source provides a pool. Use
    :func:`resolve_pool_with_source` to also learn which source won.
    """
    return resolve_pool_with_source(
        cli_pool, env=env, config_path=config_path, host_default=host_default
    )[0]


def resolve_pool_with_source(
    cli_pool: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    config_path: str | Path | None = None,
    host_default: str | None = None,
) -> tuple[str | None, str | None]:
    """Resolve the storage pool and report which source provided it.

    Same precedence as :func:`resolve_pool`. Returns ``(pool, source)``
    where ``source`` is one of :data:`POOL_SOURCE_CLI`,
    :data:`POOL_SOURCE_ENV`, :data:`POOL_SOURCE_CONFIG`,
    :data:`POOL_SOURCE_HOST` — or ``(None, None)`` when nothing resolves.
    """
    if cli_pool:
        return cli_pool, POOL_SOURCE_CLI
    env_map = os.environ if env is None else env
    env_pool = env_map.get(POOL_ENV_VAR)
    if env_pool:
        return env_pool, POOL_SOURCE_ENV
    file_pool = read_config(config_path).get("pool")
    if isinstance(file_pool, str) and file_pool.strip():
        return file_pool, POOL_SOURCE_CONFIG
    if host_default:
        return host_default, POOL_SOURCE_HOST
    return None, None


def resolve_socket(
    *,
    snap_path: str | Path = SNAP_LXD_SOCKET,
    deb_path: str | Path = DEB_LXD_SOCKET,
) -> str | None:
    """Autodetect the LXD unix socket path.

    Prefers the snap socket when it exists, else falls back to the deb
    path. Returns ``None`` when neither exists.
    """
    for candidate in (snap_path, deb_path):
        if Path(candidate).exists():
            return str(candidate)
    return None


# ---------------------------------------------------------------------------
# Tool state (JSON): snapshot-capability probe cache
# ---------------------------------------------------------------------------


def state_file() -> Path:
    """Return the default path of the tool state file."""
    return config_dir() / STATE_FILE_NAME


def read_state(path: str | Path | None = None) -> dict[str, Any]:
    """Parse the tool state file (probe cache).

    ``path`` defaults to :func:`state_file`. A missing file yields an
    empty dict; malformed JSON or a non-object root raises
    :class:`StateError` (the caller decides whether that is fatal).
    """
    file_path = Path(path) if path is not None else state_file()
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        state = json.loads(text)
    except ValueError as exc:
        raise StateError(
            f"{file_path} is not valid JSON ({exc}); delete or fix the file"
        ) from exc
    if not isinstance(state, dict):
        raise StateError(f"{file_path} must contain a JSON object")
    return state


def write_state(state: Mapping[str, Any], path: str | Path | None = None) -> None:
    """Atomically persist the tool state as JSON (tmp file + rename)."""
    file_path = Path(path) if path is not None else state_file()
    tmp_path = file_path.with_name(file_path.name + ".tmp")
    try:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        os.replace(tmp_path, file_path)
    except OSError as exc:
        raise StateError(f"cannot write tool state {file_path}: {exc}") from exc
