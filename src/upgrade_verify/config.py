"""Tool configuration for upgrade-verify.

Covers the host-side tool settings (proposal §3/§5):

* config/state location: ``~/.config/upgrade-verify/`` (honours
  ``XDG_CONFIG_HOME``);
* LXD storage-pool resolution order:
  ``--pool`` flag > ``$UPV_POOL`` > ``config.toml`` > host default;
* LXD socket-path autodetection (snap socket preferred over the deb path);
* the default LXD project name.

Nothing in this module talks to LXD: the "host default" pool (root-disk pool
of the default project's default profile) is supplied by the LXD wrapper
(later increment), and the socket is only probed with a filesystem check.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

#: Tool config/state directory name under the config base.
CONFIG_DIR_NAME = "upgrade-verify"
#: Tool config file name inside the config directory.
CONFIG_FILE_NAME = "config.toml"

#: Environment variable consulted for the storage pool.
POOL_ENV_VAR = "UPV_POOL"

#: Default LXD project all tool operations are scoped to.
DEFAULT_PROJECT = "upgrade-verifications"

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
       LXD by the caller (LXD wrapper, later increment).

    Returns ``None`` when no source provides a pool, meaning the caller
    must query LXD for the host default.
    """
    if cli_pool:
        return cli_pool
    env_map = os.environ if env is None else env
    env_pool = env_map.get(POOL_ENV_VAR)
    if env_pool:
        return env_pool
    file_pool = read_config(config_path).get("pool")
    if isinstance(file_pool, str) and file_pool.strip():
        return file_pool
    return host_default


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
