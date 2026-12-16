"""Manifest loading, fail-fast validation and plan resolution.

Implements proposal §7 (final schema — no ``frontend`` field, no storage
field) and the ``run --dry-run`` plan of §6. Everything in this module is
pure host-side work: no LXD client is created or imported here, so full
validation runs before any LXD call.

The manifest file (``upgrade-test.yaml``, auto-discovered in the testing
directory) is validated deeply and fail-fast: every problem is reported
with a JSON-pointer-style path (``upgrade.kind: 'devel' is invalid with
upgrader 'proposed'``) and nothing is provisioned until the document is
fully valid.
"""

from __future__ import annotations

import configparser
import copy
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import DEFAULT_PROJECT

#: Manifest file name auto-discovered in the testing directory.
MANIFEST_NAME = "upgrade-test.yaml"

#: Configuration file of the local upgrader checkout (inside its datadir).
DISTUPGRADE_CFG_NAME = "DistUpgrade.cfg"

#: Default entry point of the local upgrader checkout (proposal §2.5).
DEFAULT_LOCAL_SCRIPT = "DistUpgrade/dist-upgrade.py"
#: Default datadir of the local upgrader checkout.
DEFAULT_LOCAL_DATADIR = "data"

#: The only supported frontend (proposal §2.3): always passed explicitly.
FRONTEND_CLASS = "DistUpgradeViewNonInteractive"

VALID_UPGRADERS = ("published", "proposed", "local")
VALID_KINDS = ("lts", "devel")
HOOK_PHASES = ("after_provision", "after_baseline", "after_upgrade")

#: Manifest vocabulary for ``sources.pockets`` (the effective-set
#: fields name the complete set; ``release`` is the bare codename
#: suite).
VALID_POCKETS = ("release", "updates", "security", "backports", "proposed")
#: Manifest vocabulary for ``sources.components``.
VALID_COMPONENTS = ("main", "restricted", "universe", "multiverse")

#: Manifest vocabulary for ``lxd.type`` (the default is the container
#: mode the tool was built around; ``vm`` is opt-in).
VALID_INSTANCE_TYPES = ("container", "vm")
#: ``lxd.type`` → the LXD instance type used in the create body and
#: reported by the API (``instance.type``).
INSTANCE_TYPES: dict[str, str] = {
    "container": "container",
    "vm": "virtual-machine",
}


def lxd_instance_type(manifest: Manifest) -> str:
    """The manifest's instance type mapped to its LXD term."""
    return INSTANCE_TYPES[manifest.lxd.type]

#: The fixed verification-check ids (spec "Verification PASS requires…",
#: implemented by :mod:`upgrade_verify.checks`). ``checks.enabled``
#: accepts ``"all"`` or a subset of these ids; ``checks.exclude``
#: subtracts ids from ``"all"``.
CHECK_IDS = (
    "release_changed",
    "sources_rewritten",
    "packages_clean",
    "packages_upgraded",
    "reboots_ok",
    "health_probe",
    "upgrade_log_clean",
    "assertions_pass",
    "flavor_seed_preserved",
)

#: Named simplestreams remotes and the server URLs they map to (§1).
IMAGE_REMOTES: dict[str, str] = {
    "ubuntu": "https://cloud-images.ubuntu.com/releases/",
    "ubuntu-daily": "https://cloud-images.ubuntu.com/daily/",
}
#: Remote assumed when the image reference carries no remote.
DEFAULT_IMAGE_REMOTE = "ubuntu"

#: Fallback release→codename map used when the ``distro_info`` module is
#: not importable. Only a safety net; ``distro_info`` is preferred.
BUILTIN_RELEASE_CODENAMES: dict[str, str] = {
    "14.04": "trusty",
    "16.04": "xenial",
    "18.04": "bionic",
    "20.04": "focal",
    "22.04": "jammy",
    "24.04": "noble",
    "24.10": "oracular",
    "25.04": "plucky",
    "25.10": "questing",
    "26.04": "resolute",
}

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManifestIssue:
    """A single validation problem, located by a manifest path."""

    path: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


class ManifestLoadError(Exception):
    """The manifest could not be read or parsed at all."""


class ManifestValidationError(Exception):
    """The manifest is structurally invalid; ``errors`` is non-empty."""

    def __init__(self, errors: list[ManifestIssue]):
        super().__init__("invalid manifest:\n" + "\n".join(f"  {e}" for e in errors))
        self.errors = errors


class DistUpgradeCfgError(Exception):
    """The local subject's DistUpgrade.cfg is missing or unparseable."""


# ---------------------------------------------------------------------------
# Dataclass tree mirroring the schema (proposal §7)
# ---------------------------------------------------------------------------


@dataclass
class LxdBlock:
    project: str = DEFAULT_PROJECT
    #: ``container`` (the default, byte-identical to a pre-VM manifest)
    #: or ``vm`` (a LXD virtual machine).
    type: str = "container"


@dataclass
class LocalSubject:
    dir: str = ""
    script: str = DEFAULT_LOCAL_SCRIPT
    datadir: str = DEFAULT_LOCAL_DATADIR


@dataclass
class UpgradeBlock:
    kind: str | None = None
    upgrader: str = ""
    args: list[str] = field(default_factory=list)
    local: LocalSubject | None = None


@dataclass
class SourcesBlock:
    #: The complete pocket set the instance must have; ``None`` leaves
    #: the image's set untouched.
    pockets: list[str] | None = None
    #: The complete component set the instance must have; ``None``
    #: leaves the image's set untouched.
    components: list[str] | None = None
    ppas: list[str] = field(default_factory=list)
    mirror: str | None = None
    proxy: str | None = None


@dataclass
class PackagesBlock:
    install: list[str] = field(default_factory=list)
    remove: list[str] = field(default_factory=list)
    hold: list[str] = field(default_factory=list)


@dataclass
class HooksBlock:
    after_provision: list[str] = field(default_factory=list)
    after_baseline: list[str] = field(default_factory=list)
    after_upgrade: list[str] = field(default_factory=list)


@dataclass
class ChecksBlock:
    #: ``"all"`` or a list of check ids.
    enabled: str | list[str] = "all"
    #: Check ids ``"all"`` runs without (only valid with
    #: ``enabled: all``, never all of them at once; empty when the
    #: field is absent).
    exclude: list[str] = field(default_factory=list)


@dataclass
class CommandAssertion:
    run: str
    expect_rc: int = 0
    expect_stdout_contains: str | None = None


@dataclass
class AssertionSet:
    """One checkpoint's declarative assertion entries (the vocabulary
    shared by the ``pre_upgrade`` and ``post_upgrade`` sub-blocks)."""

    packages_present: list[str] = field(default_factory=list)
    packages_absent: list[str] = field(default_factory=list)
    services_active: list[str] = field(default_factory=list)
    commands: list[CommandAssertion] = field(default_factory=list)


@dataclass
class PostUpgradeAssertions(AssertionSet):
    """The ``post_upgrade`` sub-block: the shared vocabulary plus the
    removal check (post-upgrade only — before the upgrade nothing was
    removed yet, so ``essential_preserved`` has no pre-upgrade
    meaning)."""

    #: No ``Essential: yes`` and no explicitly-installed package may
    #: be removed; ``False`` skips the check.
    essential_preserved: bool = True


@dataclass
class AssertionsBlock:
    """The manifest's ``assertions`` block (spec E): two checkpoint
    sub-blocks plus the top-level fields that configure the
    post-upgrade ``release_changed`` check."""

    expected_target: str | None = None
    #: Enforce ``expected_target`` mismatches (fail) instead of warning.
    strict: bool = False
    #: Evaluated after the baseline phase, before the upgrade.
    pre_upgrade: AssertionSet = field(default_factory=AssertionSet)
    #: Evaluated post-upgrade (the existing declarative entries).
    post_upgrade: PostUpgradeAssertions = field(
        default_factory=PostUpgradeAssertions)


@dataclass
class TimeoutsBlock:
    #: Values are seconds; defaults from proposal §7.
    baseline: int = 30 * 60
    upgrade: int = 4 * 60 * 60
    hook: int = 10 * 60
    probe: int = 5 * 60


@dataclass
class Manifest:
    lxd: LxdBlock = field(default_factory=LxdBlock)
    image: str = ""
    upgrade: UpgradeBlock = field(default_factory=UpgradeBlock)
    flavor: str | None = None
    sources: SourcesBlock = field(default_factory=SourcesBlock)
    packages: PackagesBlock = field(default_factory=PackagesBlock)
    hooks: HooksBlock = field(default_factory=HooksBlock)
    checks: ChecksBlock = field(default_factory=ChecksBlock)
    assertions: AssertionsBlock = field(default_factory=AssertionsBlock)
    timeouts: TimeoutsBlock = field(default_factory=TimeoutsBlock)
    retries: int = 0


@dataclass
class LoadedManifest:
    """A validated manifest plus its provenance and load-time warnings."""

    manifest: Manifest
    path: Path
    dir: Path
    warnings: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure parsers (unit-testable, no I/O)
# ---------------------------------------------------------------------------

_DURATION_RE = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")
_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_BASE_RELEASE_RE = re.compile(r"^\d{1,2}\.\d{2}$")

#: A ``flavor`` value must be safe as a run-directory name segment: it
#: lands verbatim in ``<base>-<kind>-<flavor>-<stamp>`` (spec Feature B).
#: Deliberately conservative — the same shape as :data:`_ALIAS_RE`; it
#: matches every built-in flavour id, but it is a directory-naming rule,
#: not a Debian package-name validator, so an override seed id outside
#: this shape is rejected rather than sanitized.
_FLAVOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_FLAVOR_HELP = ("a flavour id starts with a letter or digit and "
                "continues with letters, digits, '.', '_' or '-'")

_DURATION_HELP = 'expected e.g. "30m", "4h" or "1h30m"'


def parse_duration(value: Any) -> int:
    """Parse a duration string (``30m``, ``4h``, ``1h30m``, ``90s``) to seconds.

    Raises :class:`ValueError` for anything else (including bare integers,
    which YAML would silently produce from ``4h``-less input).
    """
    if isinstance(value, bool) or not isinstance(value, str):
        raise ValueError(f"{value!r} is not a duration string ({_DURATION_HELP})")
    match = _DURATION_RE.match(value.strip())
    if not match or not any(match.groups()):
        raise ValueError(f"{value!r} is not a duration string ({_DURATION_HELP})")
    hours, minutes, seconds = (int(group) if group else 0 for group in match.groups())
    return hours * 3600 + minutes * 60 + seconds


def format_duration(seconds: int) -> str:
    """Render seconds back as a compact duration string (inverse of parse)."""
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    parts = [f"{hours}h" if hours else "", f"{minutes}m" if minutes else "",
             f"{secs}s" if secs else ""]
    return "".join(parts) or "0s"


@dataclass(frozen=True)
class ImageRef:
    #: ``"ubuntu"``, ``"ubuntu-daily"`` or a full simplestreams URL.
    remote: str
    alias: str
    #: The simplestreams server URL the remote resolves to.
    server: str


def parse_image_ref(value: Any) -> ImageRef:
    """Parse an ``[remote:]alias`` image reference (proposal §7).

    The remote must be ``ubuntu`` or ``ubuntu-daily`` or a full
    simplestreams URL (``https://.../:alias``); a bare alias defaults to
    the ``ubuntu`` remote. Raises :class:`ValueError` on bad syntax.
    """
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"{value!r} is not an image reference "
            '(expected "[remote:]alias", e.g. "ubuntu:24.04")'
        )
    text = value.strip()
    if "://" in text:
        # URL remote: the alias follows the last colon and must be a bare
        # name (no path separators).
        remote, sep, alias = text.rpartition(":")
        if not sep or "/" in alias:
            raise ValueError(
                f"'{value}' is invalid: a URL remote needs an ':alias' suffix, "
                'e.g. "https://cloud-images.ubuntu.com/releases/:24.04"'
            )
    else:
        remote, sep, alias = text.partition(":")
        if not sep:
            remote, alias = DEFAULT_IMAGE_REMOTE, text
    if remote not in IMAGE_REMOTES and not remote.startswith(("http://", "https://")):
        raise ValueError(
            f"'{value}' is invalid: unknown remote '{remote}' "
            f"(valid: {', '.join(sorted(IMAGE_REMOTES))}, or a simplestreams URL)"
        )
    if not _ALIAS_RE.match(alias):
        raise ValueError(
            f"'{value}' is invalid: '{alias}' is not a valid image alias"
        )
    return ImageRef(remote=remote, alias=alias, server=IMAGE_REMOTES.get(remote, remote))


def base_release_from_alias(alias: str) -> str | None:
    """Return the base release encoded in an image alias, if any.

    ``24.04`` → ``"24.04"``; ``devel`` → ``None``.
    """
    return alias if _BASE_RELEASE_RE.match(alias) else None


def _codename_from_distro_info(release: str) -> str | None:
    """Resolve a release like ``24.04`` to its codename via ``distro_info``.

    Returns ``None`` when the module is not importable or its API does not
    behave as expected (both old and new ``get_all(result="object")``
    shapes are handled).
    """
    try:
        from distro_info import UbuntuDistroInfo
    except ImportError:
        return None
    try:
        info = UbuntuDistroInfo()
        releases = info.get_all(result="object")
    except Exception:
        return None
    for entry in releases:
        version = getattr(entry, "version", None)
        series = getattr(entry, "series", None)
        if (
            isinstance(version, str)
            and version.split()
            and version.split()[0] == release
            and isinstance(series, str)
            and series
        ):
            return series
    return None


def resolve_codename(release: str) -> str | None:
    """Resolve a release number to its Ubuntu codename, or ``None``.

    Prefers the ``distro_info`` module; falls back to the built-in map.
    """
    codename = _codename_from_distro_info(release)
    if codename is not None:
        return codename
    return BUILTIN_RELEASE_CODENAMES.get(release)


def parse_distupgrade_cfg(path: str | Path) -> tuple[str, list[str]]:
    """Extract ``Sources:To`` and ``Sources:From`` from a DistUpgrade.cfg.

    Returns ``(to, from_list)``. Raises :class:`DistUpgradeCfgError` when
    the file is unreadable, unparseable or lacks the needed keys.
    """
    parser = configparser.ConfigParser(interpolation=None)
    try:
        with open(path, encoding="utf-8") as stream:
            parser.read_file(stream)
    except OSError as exc:
        raise DistUpgradeCfgError(f"cannot read {path}: {exc}") from exc
    except configparser.Error as exc:
        raise DistUpgradeCfgError(f"cannot parse {path}: {exc}") from exc
    if not parser.has_section("Sources"):
        raise DistUpgradeCfgError(f"{path}: missing [Sources] section")
    section = parser["Sources"]
    to = (section.get("To") or "").strip()
    from_raw = (section.get("From") or "").strip()
    if not to:
        raise DistUpgradeCfgError(f"{path}: [Sources] has no 'To'")
    if not from_raw:
        raise DistUpgradeCfgError(f"{path}: [Sources] has no 'From'")
    from_list = [name for name in re.split(r"[,\s]+", from_raw) if name]
    return to, from_list


# ---------------------------------------------------------------------------
# Loading and validation
# ---------------------------------------------------------------------------

_TOP_LEVEL_KEYS = {
    "lxd", "image", "upgrade", "flavor", "sources", "packages", "hooks",
    "checks", "assertions", "timeouts", "retries",
}

_FRONTEND_HINT = (
    "unknown field — 'frontend' was removed in v1: the tool always runs "
    f"{FRONTEND_CLASS}; no manifest field selects the frontend"
)
_POOL_HINT = (
    "unknown field — the storage pool is tool configuration, not manifest "
    "configuration; set it via --pool, $UPV_POOL or 'pool' in "
    "~/.config/upgrade-verify/config.toml"
)

#: Hints for the removed ``sources`` keys, keyed by the removed name.
_SOURCES_REMOVED_HINTS = {
    "replace": (
        "unknown field — 'replace' was removed: 'pockets' and 'components' "
        "now name the complete effective set themselves"
    ),
}

#: A ``sources.pockets``/``sources.components`` value in the removed
#: ``{enable: [], disable: []}`` toggles shape.
_TOGGLES_REMOVED_HINT = (
    "must be a list of names, not a mapping — the additive enable/disable "
    "toggles were removed: list the complete effective set; omit the field "
    "to keep the image's set"
)

#: A present-but-empty ``sources.pockets``/``sources.components``: the
#: list names the complete effective set, so an empty one would strip
#: the image's set — omit the field instead.
_EMPTY_EFFECTIVE_SET_HINT = (
    "must not be empty — a set, when present, is the complete "
    "effective set (omit the field to keep the image's set)"
)

#: Hint for an assertion entry left at the ``assertions`` top level (it
#: moved into a checkpoint sub-block; ``expected_target``/``strict``
#: stay top-level). Keyed by the removed name.
_ASSERTIONS_MOVED_HINTS = {
    name: (
        "unknown field — the declarative assertion entries moved into "
        "the 'pre_upgrade' and 'post_upgrade' sub-blocks "
        "(expected_target and strict stay top-level)"
    )
    for name in ("packages_present", "packages_absent", "essential_preserved",
                 "services_active", "commands")
}

#: Hints for the top-level ``assertions`` fields misplaced inside a
#: sub-block (they configure the post-upgrade ``release_changed``
#: check, not a checkpoint).
_SUB_BLOCK_TOP_LEVEL_HINTS = {
    "expected_target": (
        "unknown field — 'expected_target' is top-level in assertions "
        "(it configures the post-upgrade release_changed check)"
    ),
    "strict": (
        "unknown field — 'strict' is top-level in assertions (it "
        "configures the post-upgrade release_changed check)"
    ),
}

#: Hints for ``assertions.pre_upgrade`` keys that exist but belong
#: elsewhere.
_PRE_UPGRADE_MISPLACED_HINTS = {
    **_SUB_BLOCK_TOP_LEVEL_HINTS,
    "essential_preserved": (
        "unknown field — 'essential_preserved' belongs to "
        "assertions.post_upgrade (it verifies what the upgrade removed)"
    ),
}

#: Hints for ``assertions.post_upgrade`` keys that belong elsewhere.
_POST_UPGRADE_MISPLACED_HINTS = dict(_SUB_BLOCK_TOP_LEVEL_HINTS)

#: A present-but-empty list inside ``assertions.pre_upgrade``: an
#: empty list would assert nothing — omit the field instead (mirrors
#: the ``sources`` effective-set rule).
_EMPTY_PRE_UPGRADE_LIST_HINT = (
    "must not be empty — an empty list would assert nothing (omit the "
    "field when there is nothing to assert)"
)

#: A present-but-empty ``checks.exclude``: an empty exclude list
#: excludes nothing — omit the field to run every check (the same
#: effective-set rule as the ``sources`` fields).
_EMPTY_EXCLUDE_LIST_HINT = (
    "must not be empty — an empty exclude list excludes nothing "
    "(omit the field to run all checks)"
)


def _issue(errors: list[ManifestIssue], path: str, message: str) -> None:
    errors.append(ManifestIssue(path=path, message=message))


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _typename(value: Any) -> str:
    return type(value).__name__


def _check_unknown_keys(
    mapping: dict[Any, Any],
    path: str,
    known: set[str],
    errors: list[ManifestIssue],
    hints: dict[str, str] | None = None,
) -> None:
    """Report every key of ``mapping`` that is not in ``known``."""
    for key in mapping:
        if key in known:
            continue
        key_path = _join(path, str(key))
        hint = (hints or {}).get(key)
        if hint:
            _issue(errors, key_path, hint)
        else:
            valid = ", ".join(sorted(known))
            _issue(errors, key_path, f"unknown field (valid fields: {valid})")


def _section(
    doc: dict[Any, Any],
    key: str,
    errors: list[ManifestIssue],
    known: set[str] | None = None,
    *,
    required: bool = False,
    hints: dict[str, str] | None = None,
) -> dict[Any, Any]:
    """Return the mapping at ``doc[key]``, recording structural errors.

    Absent/``None`` yields ``{}`` (plus a ``required`` error when asked
    for); non-mappings yield ``{}`` plus an error. Unknown keys inside a
    mapping are reported when ``known`` is given.
    """
    value = doc.get(key)
    if value is None:
        if required:
            _issue(errors, key, "required")
        return {}
    if not isinstance(value, dict):
        _issue(errors, key, f"must be a mapping, got {_typename(value)}")
        return {}
    if known is not None:
        _check_unknown_keys(value, key, known, errors, hints)
    return value


def _opt_str(value: Any, path: str, errors: list[ManifestIssue]) -> str | None:
    """Validate an optional non-empty string field; ``None`` when absent."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        _issue(errors, path, f"must be a non-empty string, got {_typename(value)}")
        return None
    return value


def _str_list(
    value: Any, path: str, errors: list[ManifestIssue]
) -> list[str] | None:
    """Validate a list-of-non-empty-strings field; ``None`` on bad shape."""
    if not isinstance(value, list):
        _issue(errors, path, f"must be a list of strings, got {_typename(value)}")
        return None
    result: list[str] = []
    for index, item in enumerate(value):
        item_path = f"{path}[{index}]"
        if not isinstance(item, str) or not item.strip():
            _issue(
                errors, item_path,
                f"must be a non-empty string, got {_typename(item)}",
            )
        else:
            result.append(item)
    return result


def _opt_str_list(
    value: Any, path: str, errors: list[ManifestIssue]
) -> list[str]:
    """Like :func:`_str_list` but absent/``None`` means empty list."""
    if value is None:
        return []
    return _str_list(value, path, errors) or []


def _bool_field(
    value: Any, path: str, errors: list[ManifestIssue], default: bool
) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        _issue(errors, path, f"must be a boolean, got {_typename(value)}")
        return default
    return value


def _nonneg_int(value: Any, path: str, errors: list[ManifestIssue], default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        _issue(
            errors, path,
            f"must be a non-negative integer (got {_typename(value)})",
        )
        return default
    if value < 0:
        _issue(errors, path, f"must be a non-negative integer (got {value})")
        return default
    return value


def _validate_effective_set(
    doc: Any, path: str, valid: tuple[str, ...],
    errors: list[ManifestIssue],
    *,
    empty_hint: str = _EMPTY_EFFECTIVE_SET_HINT,
    dict_hint: str | None = _TOGGLES_REMOVED_HINT,
) -> list[str] | None:
    """Validate an optional list of unique, known names
    (``sources.pockets`` / ``sources.components`` / ``checks.exclude``).

    ``None`` means the field is absent (the image's set stays
    untouched / every check stays enabled). A present value names the
    *complete* set — or the ids to skip — so it must be a non-empty
    list of unique, known names; an empty list or a duplicate entry
    is rejected, not silently normalized. ``empty_hint`` tailors the
    empty-list wording to the field; ``dict_hint`` keeps the sources
    toggles migration hint (``None`` — checks never had toggles —
    falls back to the plain type error below).
    """
    if doc is None:
        return None
    if isinstance(doc, dict) and dict_hint is not None:
        # the removed ``{enable: [], disable: []}`` toggles shape
        _issue(errors, path, dict_hint)
        return None
    if not isinstance(doc, list):
        _issue(errors, path, f"must be a list of strings, got {_typename(doc)}")
        return None
    if not doc:
        _issue(errors, path, empty_hint)
        return None
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(doc):
        item_path = f"{path}[{index}]"
        if not isinstance(item, str) or not item.strip():
            _issue(
                errors, item_path,
                f"must be a non-empty string, got {_typename(item)}",
            )
            continue
        if item in seen:
            _issue(errors, item_path, f"duplicate entry '{item}'")
            continue
        seen.add(item)
        if item not in valid:
            _issue(errors, item_path,
                   f"'{item}' is invalid (valid: {', '.join(valid)})")
            continue
        result.append(item)
    return result


def _validate_local(
    doc: dict[Any, Any], errors: list[ManifestIssue]
) -> LocalSubject | None:
    """Validate the ``upgrade.local`` block (already known to be a mapping).

    Returns ``None`` when ``dir`` is unusable, so the DistUpgrade.cfg
    check is skipped (its errors were already reported).
    """
    _check_unknown_keys(doc, "upgrade.local", {"dir", "script", "datadir"}, errors)
    local_dir = doc.get("dir")
    dir_ok = False
    if local_dir is None:
        _issue(errors, "upgrade.local.dir", "required")
    elif not isinstance(local_dir, str) or not local_dir.strip():
        _issue(errors, "upgrade.local.dir",
               f"must be a non-empty string, got {_typename(local_dir)}")
    elif not Path(local_dir).is_absolute():
        _issue(errors, "upgrade.local.dir",
               f"'{local_dir}' must be an absolute path")
    else:
        dir_ok = True
    script = (_opt_str(doc.get("script"), "upgrade.local.script", errors)
              or DEFAULT_LOCAL_SCRIPT)
    datadir = (_opt_str(doc.get("datadir"), "upgrade.local.datadir", errors)
               or DEFAULT_LOCAL_DATADIR)
    if not dir_ok:
        return None
    return LocalSubject(dir=local_dir, script=script, datadir=datadir)


def _validate_commands(
    value: Any, path: str, errors: list[ManifestIssue],
    *, reject_empty: bool = False,
) -> list[CommandAssertion]:
    """Validate one checkpoint's ``commands`` entries.

    ``path`` is the full manifest path of the ``commands`` field
    (``assertions.pre_upgrade.commands`` /
    ``assertions.post_upgrade.commands``); ``reject_empty`` enforces
    the pre-upgrade no-empty-list rule.
    """
    commands: list[CommandAssertion] = []
    if value is None:
        return commands
    if not isinstance(value, list):
        _issue(errors, path, f"must be a list, got {_typename(value)}")
        return commands
    if reject_empty and not value:
        _issue(errors, path, _EMPTY_PRE_UPGRADE_LIST_HINT)
        return commands
    for index, item in enumerate(value):
        item_path = f"{path}[{index}]"
        if not isinstance(item, dict):
            _issue(errors, item_path, f"must be a mapping, got {_typename(item)}")
            continue
        _check_unknown_keys(
            item, item_path, {"run", "expect_rc", "expect_stdout_contains"}, errors
        )
        run = _opt_str(item.get("run"), _join(item_path, "run"), errors)
        if run is None and "run" not in item:
            _issue(errors, _join(item_path, "run"), "required")
        expect_rc = item.get("expect_rc")
        if expect_rc is not None and (
            isinstance(expect_rc, bool) or not isinstance(expect_rc, int)
        ):
            _issue(errors, _join(item_path, "expect_rc"),
                   f"must be an integer, got {_typename(expect_rc)}")
            expect_rc = None
        contains = _opt_str(
            item.get("expect_stdout_contains"),
            _join(item_path, "expect_stdout_contains"),
            errors,
        )
        if run is not None:
            commands.append(CommandAssertion(
                run=run,
                expect_rc=0 if expect_rc is None else expect_rc,
                expect_stdout_contains=contains,
            ))
    return commands


def _assertion_sub_block(
    doc: dict[Any, Any], key: str, known: set[str],
    errors: list[ManifestIssue],
    hints: dict[str, str] | None = None,
) -> dict[Any, Any]:
    """The mapping at ``assertions.<key>``; errors carry the full
    ``assertions.<key>`` path (like :func:`_section`, but nested one
    level inside ``assertions``)."""
    value = doc.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        _issue(errors, f"assertions.{key}",
               f"must be a mapping, got {_typename(value)}")
        return {}
    _check_unknown_keys(value, f"assertions.{key}", known, errors, hints)
    return value


def _nonempty_str_list(
    value: Any, path: str, errors: list[ManifestIssue]
) -> list[str]:
    """A ``pre_upgrade`` list field: absent means no entry, and a
    present list must be non-empty (the ``sources`` rule — an empty
    list would assert nothing)."""
    if value is None:
        return []
    if isinstance(value, list) and not value:
        _issue(errors, path, _EMPTY_PRE_UPGRADE_LIST_HINT)
        return []
    return _str_list(value, path, errors) or []


def _validate_pre_upgrade(
    doc: dict[Any, Any], errors: list[ManifestIssue]
) -> AssertionSet:
    """Validate ``assertions.pre_upgrade`` (spec E).

    The vocabulary is the shared one minus the post-upgrade-only
    entries: ``essential_preserved`` verifies what the upgrade removed
    and ``expected_target``/``strict`` (top-level) configure the
    post-upgrade ``release_changed`` check — none applies before the
    upgrade. Empty lists are rejected.
    """
    sub = _assertion_sub_block(
        doc, "pre_upgrade",
        {"packages_present", "packages_absent", "services_active",
         "commands"},
        errors, _PRE_UPGRADE_MISPLACED_HINTS,
    )
    return AssertionSet(
        packages_present=_nonempty_str_list(
            sub.get("packages_present"),
            "assertions.pre_upgrade.packages_present", errors),
        packages_absent=_nonempty_str_list(
            sub.get("packages_absent"),
            "assertions.pre_upgrade.packages_absent", errors),
        services_active=_nonempty_str_list(
            sub.get("services_active"),
            "assertions.pre_upgrade.services_active", errors),
        commands=_validate_commands(
            sub.get("commands"), "assertions.pre_upgrade.commands", errors,
            reject_empty=True),
    )


def _validate_post_upgrade(
    doc: dict[Any, Any], errors: list[ManifestIssue]
) -> PostUpgradeAssertions:
    """Validate ``assertions.post_upgrade`` — the existing declarative
    entries, unchanged (empty lists assert nothing and stay valid)."""
    sub = _assertion_sub_block(
        doc, "post_upgrade",
        {"packages_present", "packages_absent", "essential_preserved",
         "services_active", "commands"},
        errors, _POST_UPGRADE_MISPLACED_HINTS,
    )
    return PostUpgradeAssertions(
        packages_present=_opt_str_list(
            sub.get("packages_present"),
            "assertions.post_upgrade.packages_present", errors),
        packages_absent=_opt_str_list(
            sub.get("packages_absent"),
            "assertions.post_upgrade.packages_absent", errors),
        essential_preserved=_bool_field(
            sub.get("essential_preserved"),
            "assertions.post_upgrade.essential_preserved", errors,
            default=True),
        services_active=_opt_str_list(
            sub.get("services_active"),
            "assertions.post_upgrade.services_active", errors),
        commands=_validate_commands(
            sub.get("commands"), "assertions.post_upgrade.commands", errors),
    )


def _check_local_from(
    image: ImageRef,
    local: LocalSubject,
    errors: list[ManifestIssue],
    warnings: list[str],
) -> None:
    """Fail fast when the local subject cannot upgrade this image (§7).

    Parses ``<dir>/<datadir>/DistUpgrade.cfg``, derives the base release
    from the image alias and — when the codename resolves — requires it to
    be listed in ``Sources:From``. Unresolvable codenames only warn.
    """
    cfg_path = Path(local.dir) / local.datadir / DISTUPGRADE_CFG_NAME
    if not cfg_path.is_file():
        _issue(
            errors, "upgrade.local",
            f"DistUpgrade.cfg not found at {cfg_path} (required to determine "
            "the local upgrader's Sources:To/From)",
        )
        return
    try:
        to, from_list = parse_distupgrade_cfg(cfg_path)
    except DistUpgradeCfgError as exc:
        _issue(errors, "upgrade.local", f"invalid DistUpgrade.cfg: {exc}")
        return
    release = base_release_from_alias(image.alias)
    if release is None:
        warnings.append(
            f"image alias '{image.alias}' does not encode a base release; "
            "cannot check it against the local upgrader's Sources:From"
        )
        return
    codename = resolve_codename(release)
    if codename is None:
        warnings.append(
            f"cannot resolve a codename for base release '{release}' "
            "(distro_info is unavailable and it is not in the built-in map); "
            "cannot check it against the local upgrader's Sources:From"
        )
        return
    if codename not in from_list:
        _issue(
            errors, "image",
            f"base release '{release}' has codename '{codename}', which is "
            f"not in the local upgrader's Sources:From "
            f"({', '.join(from_list)})",
        )


def _validate_document(
    doc: dict[Any, Any],
    errors: list[ManifestIssue],
    warnings: list[str],
) -> Manifest:
    """Validate a parsed YAML document and build the :class:`Manifest`."""
    _check_unknown_keys(doc, "", _TOP_LEVEL_KEYS, errors,
                        hints={"frontend": _FRONTEND_HINT})

    # -- lxd ---------------------------------------------------------------
    lxd_doc = _section(doc, "lxd", errors, {"project", "type"},
                       hints={"storage": _POOL_HINT, "pool": _POOL_HINT})
    project = (_opt_str(lxd_doc.get("project"), "lxd.project", errors)
               or DEFAULT_PROJECT)
    instance_type = lxd_doc.get("type")
    if instance_type is None:
        instance_type = "container"
    elif instance_type not in VALID_INSTANCE_TYPES:
        _issue(errors, "lxd.type",
               f"'{instance_type}' is invalid (valid: "
               f"{', '.join(VALID_INSTANCE_TYPES)})")
        instance_type = "container"
    lxd = LxdBlock(project=project, type=instance_type)

    # -- image -------------------------------------------------------------
    image_ref: ImageRef | None = None
    image_value = doc.get("image")
    if image_value is None:
        _issue(errors, "image", "required")
    else:
        try:
            image_ref = parse_image_ref(image_value)
        except ValueError as exc:
            _issue(errors, "image", str(exc))
    image = image_value if isinstance(image_value, str) else ""

    # -- upgrade -----------------------------------------------------------
    # Content is only validated when the section is actually present and
    # is a mapping: a missing/invalid section already has its own error.
    raw_upgrade = doc.get("upgrade")
    upgrade_doc = _section(doc, "upgrade", errors,
                           {"kind", "upgrader", "args", "local"}, required=True,
                           hints={"frontend": _FRONTEND_HINT})
    upgrader = upgrade_doc.get("upgrader") if isinstance(raw_upgrade, dict) else None
    if isinstance(raw_upgrade, dict):
        if upgrader is None:
            _issue(errors, "upgrade.upgrader", "required")
        elif upgrader not in VALID_UPGRADERS:
            _issue(errors, "upgrade.upgrader",
                   f"'{upgrader}' is invalid (valid: {', '.join(VALID_UPGRADERS)})")

    raw_kind = upgrade_doc.get("kind") if isinstance(raw_upgrade, dict) else None
    kind: str | None = None
    if raw_kind is not None and raw_kind not in VALID_KINDS:
        _issue(errors, "upgrade.kind",
               f"'{raw_kind}' is invalid (valid: {', '.join(VALID_KINDS)})")
    elif raw_kind is not None:
        kind = raw_kind
    if upgrader in VALID_UPGRADERS:
        if upgrader == "local":
            if raw_kind is not None:
                _issue(errors, "upgrade.kind",
                       "forbidden for upgrader 'local' (the local upgrader's "
                       "DistUpgrade.cfg decides the target)")
        elif raw_kind is None:
            _issue(errors, "upgrade.kind", f"required for upgrader '{upgrader}'")
        elif kind == "devel" and upgrader == "proposed":
            _issue(errors, "upgrade.kind",
                   "'devel' is invalid with upgrader 'proposed'")

    args = _opt_str_list(upgrade_doc.get("args"), "upgrade.args", errors)

    local_doc = upgrade_doc.get("local")
    local: LocalSubject | None = None
    if upgrader == "local":
        if local_doc is None:
            _issue(errors, "upgrade.local", "required when upgrader is 'local'")
        elif not isinstance(local_doc, dict):
            _issue(errors, "upgrade.local",
                   f"must be a mapping, got {_typename(local_doc)}")
        else:
            local = _validate_local(local_doc, errors)
    elif local_doc is not None and upgrader is not None:
        _issue(errors, "upgrade.local",
               f"forbidden unless upgrader is 'local' (upgrader is '{upgrader}')")

    upgrade = UpgradeBlock(kind=kind, upgrader=upgrader or "", args=args,
                           local=local)

    # -- flavor ------------------------------------------------------------
    # The id must be usable as a run-directory name segment (Feature B),
    # so path-unsafe values are rejected here, not sanitized.
    flavor = _opt_str(doc.get("flavor"), "flavor", errors)
    if flavor is not None and not _FLAVOR_RE.match(flavor):
        _issue(errors, "flavor",
               f"'{flavor}' cannot be used in a run directory name "
               f"({_FLAVOR_HELP})")
        flavor = None

    # -- sources -----------------------------------------------------------
    sources_doc = _section(doc, "sources", errors,
                           {"pockets", "components", "ppas", "mirror",
                            "proxy"},
                           hints=_SOURCES_REMOVED_HINTS)
    pockets = _validate_effective_set(sources_doc.get("pockets"),
                                      "sources.pockets", VALID_POCKETS, errors)
    components = _validate_effective_set(sources_doc.get("components"),
                                         "sources.components",
                                         VALID_COMPONENTS, errors)
    ppas = _opt_str_list(sources_doc.get("ppas"), "sources.ppas", errors)
    mirror = _opt_str(sources_doc.get("mirror"), "sources.mirror", errors)
    proxy = _opt_str(sources_doc.get("proxy"), "sources.proxy", errors)
    sources = SourcesBlock(pockets=pockets, components=components, ppas=ppas,
                           mirror=mirror, proxy=proxy)

    # -- packages ----------------------------------------------------------
    packages_doc = _section(doc, "packages", errors,
                            {"install", "remove", "hold"})
    packages = PackagesBlock(
        install=_opt_str_list(packages_doc.get("install"),
                              "packages.install", errors),
        remove=_opt_str_list(packages_doc.get("remove"),
                             "packages.remove", errors),
        hold=_opt_str_list(packages_doc.get("hold"), "packages.hold", errors),
    )

    # -- hooks -------------------------------------------------------------
    hooks_doc = _section(doc, "hooks", errors)
    for phase in hooks_doc:
        if phase not in HOOK_PHASES:
            _issue(errors, "hooks",
                   f"unknown phase '{phase}' (valid phases: "
                   f"{', '.join(HOOK_PHASES)})")
    hooks = HooksBlock(
        after_provision=_opt_str_list(hooks_doc.get("after_provision"),
                                      "hooks.after_provision", errors),
        after_baseline=_opt_str_list(hooks_doc.get("after_baseline"),
                                      "hooks.after_baseline", errors),
        after_upgrade=_opt_str_list(hooks_doc.get("after_upgrade"),
                                    "hooks.after_upgrade", errors),
    )

    # -- checks ------------------------------------------------------------
    checks_doc = _section(doc, "checks", errors, {"enabled", "exclude"})
    enabled = checks_doc.get("enabled")
    if enabled is None:
        enabled = "all"
    elif isinstance(enabled, str):
        if enabled != "all":
            _issue(errors, "checks.enabled",
                   f"'{enabled}' is invalid (use 'all' or a list of check ids)")
            enabled = "all"
    elif isinstance(enabled, list):
        # A zero-check run must not silently report 'pass' (increment 7
        # review): an empty list enables no verification at all.
        if not enabled:
            _issue(
                errors, "checks.enabled",
                "an empty list enables no checks — the run would report "
                "'pass' without verifying anything (use 'all' or list at "
                "least one check id)",
            )
        enabled = _str_list(enabled, "checks.enabled", errors) or []
        for item in enabled:
            if item not in CHECK_IDS:
                _issue(errors, "checks.enabled",
                       f"unknown check id '{item}' (valid ids: "
                       f"{', '.join(CHECK_IDS)})")
    else:
        _issue(errors, "checks.enabled",
               f"must be 'all' or a list of check ids, got {_typename(enabled)}")
        enabled = "all"
    # ``exclude`` subtracts ids from "all" (the same effective-set
    # rule as the ``sources`` fields: non-empty when present, unique,
    # known names).
    exclude = _validate_effective_set(
        checks_doc.get("exclude"), "checks.exclude", CHECK_IDS, errors,
        empty_hint=_EMPTY_EXCLUDE_LIST_HINT, dict_hint=None,
    ) or []
    if exclude and enabled != "all":
        # An explicit enabled list already names the checks to run;
        # subtracting from it would be a second, conflicting selector.
        _issue(
            errors, "checks.exclude",
            "only valid with enabled: all — an explicit enabled list "
            "already names the checks to run (drop 'exclude' or set "
            "'enabled: all')",
        )
    if len(exclude) == len(CHECK_IDS):
        # Mirrors the empty-enabled-list guard above: excluding every
        # check would leave the run verifying nothing.
        _issue(
            errors, "checks.exclude",
            "excluding every check enables no verification — the run "
            "would report 'pass' without verifying anything (leave at "
            "least one check enabled)",
        )
    checks = ChecksBlock(enabled=enabled, exclude=exclude)

    # -- assertions --------------------------------------------------------
    # Two checkpoint sub-blocks (spec E); expected_target/strict stay
    # top-level (they configure the post-upgrade release_changed
    # check, not a checkpoint).
    assertions_doc = _section(doc, "assertions", errors,
                              {"expected_target", "strict", "pre_upgrade",
                               "post_upgrade"},
                              hints=_ASSERTIONS_MOVED_HINTS)
    assertions = AssertionsBlock(
        expected_target=_opt_str(assertions_doc.get("expected_target"),
                                 "assertions.expected_target", errors),
        strict=_bool_field(assertions_doc.get("strict"),
                           "assertions.strict", errors, default=False),
        pre_upgrade=_validate_pre_upgrade(assertions_doc, errors),
        post_upgrade=_validate_post_upgrade(assertions_doc, errors),
    )

    # -- timeouts ----------------------------------------------------------
    timeouts_doc = _section(doc, "timeouts", errors,
                            {"baseline", "upgrade", "hook", "probe"})
    timeout_values: dict[str, int] = {}
    for key, default in (("baseline", TimeoutsBlock.baseline),
                         ("upgrade", TimeoutsBlock.upgrade),
                         ("hook", TimeoutsBlock.hook),
                         ("probe", TimeoutsBlock.probe)):
        raw = timeouts_doc.get(key)
        if raw is None:
            timeout_values[key] = default
            continue
        try:
            timeout_values[key] = parse_duration(raw)
        except ValueError as exc:
            _issue(errors, f"timeouts.{key}", str(exc))
            timeout_values[key] = default
    timeouts = TimeoutsBlock(**timeout_values)

    # -- retries -----------------------------------------------------------
    retries = _nonneg_int(doc.get("retries"), "retries", errors, default=0)

    # -- local subject: fail fast on Sources:From --------------------------
    if image_ref is not None and upgrader == "local" and local is not None:
        _check_local_from(image_ref, local, errors, warnings)

    return Manifest(
        lxd=lxd,
        image=image,
        upgrade=upgrade,
        flavor=flavor,
        sources=sources,
        packages=packages,
        hooks=hooks,
        checks=checks,
        assertions=assertions,
        timeouts=timeouts,
        retries=retries,
    )


def validate_document(doc: dict[Any, Any]) -> Manifest:
    """Validate an already-built manifest document (the real validator).

    The single validation entry point for callers that assemble a
    document programmatically (``upgrade-verify init``): they get the
    exact same fail-fast checks as a file-loaded manifest — including
    the ``local`` ``Sources:From`` check — without duplicating the
    schema. Raises :class:`ManifestValidationError` when the document
    is invalid; returns the parsed :class:`Manifest` otherwise.
    """
    errors: list[ManifestIssue] = []
    warnings: list[str] = []
    parsed = _validate_document(doc, errors, warnings)
    if errors:
        raise ManifestValidationError(errors)
    return parsed


def load_manifest(
    dir: str | Path, path: str | Path | None = None
) -> LoadedManifest:
    """Load and validate ``upgrade-test.yaml`` from a testing directory.

    ``path`` defaults to ``<dir>/upgrade-test.yaml``. Raises
    :class:`ManifestLoadError` when the file cannot be read or is not a
    mapping at all, and :class:`ManifestValidationError` (carrying every
    issue found) when validation fails. Never touches LXD.
    """
    testing_dir = Path(dir)
    manifest_path = Path(path) if path is not None else testing_dir / MANIFEST_NAME
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ManifestLoadError(f"manifest not found: {manifest_path}") from exc
    except OSError as exc:
        raise ManifestLoadError(f"cannot read manifest {manifest_path}: {exc}") from exc
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestLoadError(f"invalid YAML in {manifest_path}: {exc}") from exc
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise ManifestLoadError(
            f"manifest root must be a mapping, got {_typename(doc)}"
        )
    errors: list[ManifestIssue] = []
    warnings: list[str] = []
    manifest = _validate_document(doc, errors, warnings)
    if errors:
        raise ManifestValidationError(errors)
    return LoadedManifest(manifest=manifest, path=manifest_path,
                          dir=testing_dir, warnings=warnings)


# ---------------------------------------------------------------------------
# Plan resolution (CLI overrides + derived values)
# ---------------------------------------------------------------------------


@dataclass
class UpgraderCommand:
    """The subject command as it will run inside the container."""

    argv: list[str]
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass
class Plan:
    """Everything ``run --dry-run`` prints: the fully resolved run."""

    manifest: Manifest
    manifest_path: Path
    testing_dir: Path
    project: str
    pool: str | None
    pool_source: str | None
    #: The LXD instance type the run provisions (``lxd.type`` mapped
    #: through :data:`INSTANCE_TYPES`).
    instance_type: str
    image: ImageRef
    base_release: str | None
    base_codename: str | None
    local_from: list[str] | None
    local_to: str | None
    command: UpgraderCommand
    phases: list[str]
    warnings: list[str] = field(default_factory=list)


def build_upgrader_command(manifest: Manifest) -> UpgraderCommand:
    """Build the subject's argv/env/cwd for the chosen upgrader (§2/§5).

    * published: ``do-release-upgrade -f DistUpgradeViewNonInteractive``
      (plus ``-d`` for kind=devel)
    * proposed: ``do-release-upgrade -f DistUpgradeViewNonInteractive -p``
    * local: ``python3 /subject/<script> --datadir=. --frontend=…
      --disable-gnu-screen`` with CWD ``/subject/<datadir>`` (§2.5)

    ``upgrade.args`` are appended verbatim after the derived flags.
    """
    upgrade = manifest.upgrade
    extra = list(upgrade.args)
    if upgrade.upgrader == "local":
        local = upgrade.local
        script = f"/subject/{local.script}"
        argv = ["python3", script, "--datadir=.",
                f"--frontend={FRONTEND_CLASS}", "--disable-gnu-screen", *extra]
        return UpgraderCommand(argv=argv, cwd=f"/subject/{local.datadir}")
    if upgrade.upgrader == "proposed":
        return UpgraderCommand(
            argv=["do-release-upgrade", "-f", FRONTEND_CLASS, "-p", *extra])
    argv = ["do-release-upgrade", "-f", FRONTEND_CLASS]
    if upgrade.kind == "devel":
        argv.append("-d")
    return UpgraderCommand(argv=argv + extra)


# ---------------------------------------------------------------------------
# The fixed pipeline (proposal §5)
# ---------------------------------------------------------------------------

#: Default per-phase timeouts for the phases NOT covered by the
#: manifest's ``timeouts`` block (seconds; spec: "per-phase timeouts
#: with sensible defaults"). Provision includes the image download.
#: The flavour phase deliberately has NO timeout (spec F decision):
#: a large seed install (``ubuntu-desktop``) takes an unbounded time,
#: so progress plus manual interruption (Ctrl-C/``stop``) is the
#: liveness mechanism instead of a budget. ``None`` disables the
#: executor's per-phase timeout (see
#: :meth:`upgrade_verify.pipeline.Pipeline._run_with_timeout`).
_PHASE_TIMEOUT_DEFAULTS: dict[str, int | None] = {
    "provision": 30 * 60,
    "flavour": None,
    "preconditions": 10 * 60,
    "reboot": 5 * 60,
    "snapshot": 10 * 60,
    "pre_upgrade_assertions": 10 * 60,
    "checks": 10 * 60,
    "verdict": 60,
}

#: Slack added on top of the upgrade attempts' own budgets when sizing
#: the upgrade phase's executor-level safety-net timeout. The poll loop
#: enforces the real deadline — ``timeouts.upgrade`` PER ATTEMPT
#: (proposal §5: worst case ``(1 + retries) × timeouts.upgrade``); this
#: overhead merely covers the per-attempt preflight/delivery/archive and
#: the snapshot restores between attempts, so the safety-net worker join
#: can never preempt an attempt that is still inside its own budget.
UPGRADE_PHASE_OVERHEAD = 10 * 60

#: Slack added on top of ``timeouts.probe`` when sizing the health
#: probe phase's executor-level safety-net timeout: the probe's own
#: poll loop enforces the real deadline (``timeouts.probe`` from its
#: start), and the safety net must never preempt it — a clean
#: "probe timed out" phase error beats an executor-level timeout.
PROBE_PHASE_OVERHEAD = 60


@dataclass(frozen=True)
class PhaseDef:
    """One phase of the fixed pipeline: identity, title and timeout.

    Pure plan data: the executor (:mod:`upgrade_verify.pipeline`)
    attaches behaviour by :attr:`id` and runs the phases in the order
    :func:`phase_definitions` returns.
    """

    id: str
    title: str
    #: Per-phase timeout in seconds; ``None`` disables the executor's
    #: timeout for this phase (the flavour phase — spec F: progress
    #: plus manual interruption is its liveness mechanism).
    timeout: int | None


def phase_definitions(manifest: Manifest) -> list[PhaseDef]:
    """The fixed 16-phase pipeline (proposal §5 + specs E/F), as plan
    data.

    Titles are annotated with manifest values (image, hook counts,
    flavour/seed, attempts, pre-upgrade assertion entries); timeouts
    come from ``manifest.timeouts`` where the block covers the phase,
    else from :data:`_PHASE_TIMEOUT_DEFAULTS`.
    """

    def count(commands: list[str]) -> str:
        return f"{len(commands)} command" + ("s" if len(commands) != 1 else "")

    def entry_count(block: AssertionSet) -> str:
        total = (len(block.packages_present) + len(block.packages_absent)
                 + len(block.services_active) + len(block.commands))
        return f"{total} " + ("entry" if total == 1 else "entries")

    hooks = manifest.hooks
    timeouts = manifest.timeouts
    # the provision title names what is actually provisioned (the
    # container wording is the historical default, byte-identical)
    provision_noun = ("virtual machine" if manifest.lxd.type == "vm"
                      else "container")
    # the flavour title names the id whose seed metapackage the phase
    # installs (the id → seed mapping lives in pipeline.py); none is
    # the phase's no-op case (spec F: "no flavour → no phase work")
    if manifest.flavor:
        flavour_title = f"flavour seed ({manifest.flavor})"
    else:
        flavour_title = "flavour seed (none)"
    return [
        PhaseDef("provision",
                 f"provision {provision_noun} (image: {manifest.image})",
                 _PHASE_TIMEOUT_DEFAULTS["provision"]),
        # flavour BEFORE the provision hooks: the seeded image the
        # phase publishes after the seed install must capture the
        # instance before any hook touches it, so the hooks apply
        # exactly once in both the cache-miss and the cache-hit run.
        PhaseDef("flavour",
                 flavour_title,
                 _PHASE_TIMEOUT_DEFAULTS["flavour"]),
        PhaseDef("hooks_after_provision",
                 f"after_provision hooks ({count(hooks.after_provision)})",
                 timeouts.hook),
        PhaseDef("preconditions",
                 "preconditions (sources, packages)",
                 _PHASE_TIMEOUT_DEFAULTS["preconditions"]),
        PhaseDef("baseline",
                 "baseline (apt update && apt full-upgrade)",
                 timeouts.baseline),
        PhaseDef("reboot_baseline",
                 "reboot emulation (container stop/start)",
                 _PHASE_TIMEOUT_DEFAULTS["reboot"]),
        PhaseDef("hooks_after_baseline",
                 f"after_baseline hooks ({count(hooks.after_baseline)})",
                 timeouts.hook),
        PhaseDef("snapshot_pre_upgrade",
                 "snapshot pre-upgrade",
                 _PHASE_TIMEOUT_DEFAULTS["snapshot"]),
        PhaseDef("pre_upgrade_assertions",
                 "pre-upgrade assertions ("
                 + entry_count(manifest.assertions.pre_upgrade) + ")",
                 _PHASE_TIMEOUT_DEFAULTS["pre_upgrade_assertions"]),
        PhaseDef("upgrade",
                 f"upgrade (attempts: {1 + manifest.retries})",
                 # safety net only; the poll loop enforces the real
                 # per-attempt budget (see UPGRADE_PHASE_OVERHEAD)
                 (1 + manifest.retries) * timeouts.upgrade
                 + UPGRADE_PHASE_OVERHEAD),
        PhaseDef("snapshot_post_upgrade",
                 "snapshot post-upgrade",
                 _PHASE_TIMEOUT_DEFAULTS["snapshot"]),
        PhaseDef("hooks_after_upgrade",
                 f"after_upgrade hooks ({count(hooks.after_upgrade)})",
                 timeouts.hook),
        PhaseDef("reboot_post_upgrade",
                 "reboot emulation (container stop/start)",
                 _PHASE_TIMEOUT_DEFAULTS["reboot"]),
        PhaseDef("health_probe",
                 "health probe",
                 # safety net only; the probe's poll loop enforces the
                 # real timeouts.probe budget (see PROBE_PHASE_OVERHEAD)
                 timeouts.probe + PROBE_PHASE_OVERHEAD),
        PhaseDef("checks",
                 "checks + assertions",
                 _PHASE_TIMEOUT_DEFAULTS["checks"]),
        PhaseDef("verdict",
                 "verdict (result.json + summary)",
                 _PHASE_TIMEOUT_DEFAULTS["verdict"]),
    ]


def planned_phases(manifest: Manifest) -> list[str]:
    """The fixed pipeline's phase titles, in order (dry-run rendering)."""
    return [phase.title for phase in phase_definitions(manifest)]


def phase_budgets(manifest: Manifest) -> dict[str, int | None]:
    """The REAL per-phase timeout budgets (spec G), in seconds.

    One entry per phase id: the figure a running phase's checklist line
    renders as ``elapsed / budget`` and that ``state.json`` records at
    run start, so ``status``/``status --watch`` — a different process —
    can render it without the manifest. For most phases this equals the
    :class:`PhaseDef` timeout; the two poll-loop phases differ, because
    their ``PhaseDef`` timeout is only the executor's safety net above
    the deadline their own loop enforces:

    * ``upgrade`` — ``timeouts.upgrade`` per attempt (the poll loop's
      deadline), not the attempts × budget + overhead safety net;
    * ``health_probe`` — ``timeouts.probe`` (the probe loop's
      deadline), not ``timeouts.probe`` + overhead.

    ``flavour`` has no budget (``None`` — spec F: progress plus manual
    interruption is the liveness mechanism), so its line shows the
    elapsed time alone.
    """
    budgets = {
        phase.id: phase.timeout for phase in phase_definitions(manifest)
    }
    budgets["upgrade"] = manifest.timeouts.upgrade
    budgets["health_probe"] = manifest.timeouts.probe
    return budgets


def resolve_plan(
    loaded: LoadedManifest,
    *,
    project: str | None = None,
    pool: str | None = None,
    pool_source: str | None = None,
    extra_args: Sequence[str] = (),
) -> Plan:
    """Merge CLI overrides into a validated manifest and derive the plan.

    ``project`` (from ``--project``) overrides ``lxd.project``;
    ``extra_args`` (from ``--arg``) append verbatim to ``upgrade.args``;
    ``pool``/``pool_source`` are the tool-config-resolved storage pool (a
    ``None`` pool means the host default, only determinable via LXD at
    bootstrap time — never resolved here).
    """
    manifest = copy.deepcopy(loaded.manifest)
    if project:
        manifest.lxd.project = project
    if extra_args:
        manifest.upgrade.args = [*manifest.upgrade.args, *extra_args]
    image = parse_image_ref(manifest.image)
    base_release = base_release_from_alias(image.alias)
    base_codename = resolve_codename(base_release) if base_release else None
    local_from: list[str] | None = None
    local_to: str | None = None
    if manifest.upgrade.upgrader == "local":
        local = manifest.upgrade.local
        cfg_path = Path(local.dir) / local.datadir / DISTUPGRADE_CFG_NAME
        try:
            local_to, local_from = parse_distupgrade_cfg(cfg_path)
        except DistUpgradeCfgError as exc:
            # Unreachable after validation unless the checkout changed
            # under us mid-run; surface it as a tool error, not a crash.
            raise ManifestLoadError(str(exc)) from exc
    return Plan(
        manifest=manifest,
        manifest_path=loaded.path,
        testing_dir=loaded.dir,
        project=manifest.lxd.project,
        pool=pool,
        pool_source=pool_source,
        instance_type=lxd_instance_type(manifest),
        image=image,
        base_release=base_release,
        base_codename=base_codename,
        local_from=local_from,
        local_to=local_to,
        command=build_upgrader_command(manifest),
        phases=planned_phases(manifest),
        warnings=list(loaded.warnings),
    )


# ---------------------------------------------------------------------------
# Plan rendering (dry-run output)
# ---------------------------------------------------------------------------


def _fmt_list(values: Sequence[str]) -> str:
    return "[" + ", ".join(values) + "]"


def _fmt_effective_set(values: Sequence[str] | None) -> str:
    """An effective-set field: the list, or the omitted marker."""
    if values is None:
        return "(omitted → image default)"
    return "[" + ", ".join(values) + "]"


def format_plan(plan: Plan, *, trailer: bool = True) -> str:
    """Render the resolved plan as human-readable text (§6 --dry-run).

    ``trailer`` controls the closing ``dry run complete`` line: its
    claim that no LXD resources were touched is only true for a dry
    run, so the real ``run --verbose`` diagnostic renders the same
    block without it (``trailer=False``).
    """
    manifest = plan.manifest
    sources = manifest.sources
    assertions = manifest.assertions
    checks = manifest.checks
    if checks.enabled == "all":
        checks_desc = ("all" if not checks.exclude else
                       "all except " + _fmt_list(checks.exclude))
    else:
        checks_desc = _fmt_list(checks.enabled)
    lines: list[str] = []
    add = lines.append

    add("== upgrade-verify dry run — resolved plan ==")
    add("")
    add(f"manifest:      {plan.manifest_path}")
    add(f"testing dir:   {plan.testing_dir}")
    add(f"LXD project:   {plan.project}")
    if plan.pool:
        origin = f" (from {plan.pool_source})" if plan.pool_source else ""
        add(f"LXD pool:      {plan.pool}{origin}")
    else:
        add("LXD pool:      (host default — resolved at bootstrap via LXD)")
    add(f"instance type: {plan.instance_type}")
    add(f"flavor:        {manifest.flavor or '(none)'}")

    derived = ""
    if plan.base_release:
        derived = (f" (base release {plan.base_release}"
                   + (f", codename {plan.base_codename}" if plan.base_codename
                      else "") + ")")
    add(f"image:         {manifest.image}{derived}")

    upgrade = manifest.upgrade
    add("")
    kind = upgrade.kind or "(none)"
    add(f"upgrade (upgrader: {upgrade.upgrader}, kind: {kind}):")
    if upgrade.upgrader == "local":
        local = upgrade.local
        add(f"  local dir:       {local.dir}")
        add(f"  script:          {local.script}")
        add(f"  datadir:         {local.datadir}")
        add(f"  DistUpgrade.cfg: From={_fmt_list(plan.local_from or [])}"
            f"  To={plan.local_to}")
    command = " ".join(plan.command.argv)
    add(f"  command:         {command}")
    env = "; ".join(f"{key}={value}" for key, value in plan.command.env.items())
    add(f"  env:             {env or '(none)'}")
    add(f"  cwd:             {plan.command.cwd or '(container default)'}")
    add(f"  retries:         {manifest.retries}")

    add("")
    add("sources (requested — the effective set is resolved at provisioning time):")
    add(f"  pockets:     {_fmt_effective_set(sources.pockets)}")
    add(f"  components:  {_fmt_effective_set(sources.components)}")
    add(f"  ppas:        {_fmt_list(sources.ppas)}")
    add(f"  mirror:      {sources.mirror or '(none)'}")
    add(f"  proxy:       {sources.proxy or '(none)'}")

    add("")
    packages = manifest.packages
    add(f"packages:      install={_fmt_list(packages.install)}"
        f"  remove={_fmt_list(packages.remove)}"
        f"  hold={_fmt_list(packages.hold)}")

    hooks = manifest.hooks
    add(f"hooks:         after_provision={len(hooks.after_provision)}"
        f"  after_baseline={len(hooks.after_baseline)}"
        f"  after_upgrade={len(hooks.after_upgrade)}")

    add(f"checks:        {checks_desc}")
    add("assertions:")
    add(f"  expected_target:      {assertions.expected_target or '(none)'}"
        + ("  (strict)" if assertions.strict else "  (warn on mismatch)"))
    pre = assertions.pre_upgrade
    add("  pre_upgrade:")
    add(f"    packages_present:     {_fmt_list(pre.packages_present)}")
    add(f"    packages_absent:      {_fmt_list(pre.packages_absent)}")
    add(f"    services_active:      {_fmt_list(pre.services_active)}")
    add(f"    commands:             {len(pre.commands)}")
    post = assertions.post_upgrade
    add("  post_upgrade:")
    add(f"    packages_present:     {_fmt_list(post.packages_present)}")
    add(f"    packages_absent:      {_fmt_list(post.packages_absent)}")
    add(f"    essential_preserved:  "
        f"{str(post.essential_preserved).lower()}")
    add(f"    services_active:      {_fmt_list(post.services_active)}")
    add(f"    commands:             {len(post.commands)}")

    timeouts = manifest.timeouts
    add(f"timeouts:      baseline={format_duration(timeouts.baseline)}"
        f"  upgrade={format_duration(timeouts.upgrade)}"
        f"  hook={format_duration(timeouts.hook)}"
        f"  probe={format_duration(timeouts.probe)}")
    add(f"retries:       {manifest.retries}")

    add("")
    add("planned phases:")
    for number, phase in enumerate(plan.phases, start=1):
        add(f"  {number}. {phase}")

    if plan.warnings:
        add("")
        add("warnings:")
        for warning in plan.warnings:
            add(f"  - {warning}")

    if trailer:
        add("")
        add("dry run complete — no LXD resources were touched.")
    return "\n".join(lines) + "\n"
