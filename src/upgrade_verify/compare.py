"""Pre/post container-state collection and diffing (proposal §5).

The pipeline collects the container's observable state twice —
``states/pre.json`` around the pre-upgrade snapshot and
``states/post.json`` after the health probe — and the ``compare`` verb
diffs the two files on demand. The collected state is exactly what the
verification checks need to reason about before/after:

* ``os_release`` — the parsed ``/etc/os-release`` fields (release,
  codename, pretty name);
* ``sources`` — the raw text of every apt sources file (the deb822
  ``ubuntu.sources`` the tool itself edits, plus the legacy files);
* ``packages`` — one ``{status, version}`` entry per package known to
  dpkg (``dpkg-query -W`` with the status abbreviation), from which
  :func:`installed_packages` derives the installed set;
* ``essential`` — the ``Essential: yes`` packages;
* ``manual`` — the explicitly-installed packages (``apt-mark
  showmanual``).

Collection is one ``sh -c`` exec whose output is split by section
markers, so a container costs one round trip per state. The parsers
are pure functions (unit-tested without LXD); :func:`collect_state`
is the only function that touches a container. The diff
(:func:`diff_states`) and its rendering (:func:`format_diff`) are pure
as well — ``compare`` exit code is 0 whether or not anything changed
(a diff is a result, not a failure).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from . import state as state_module


class StateCollectionError(Exception):
    """A container state could not be collected, parsed or loaded."""


#: The one-shot collection script (runs inside the container as root).
#: Each section starts with its own marker line; ``cat``/``dpkg-query``
#: failures are silenced per section so partial data still collects.
#: The trailing ``echo uv:end`` guarantees exit code 0: the ``for``
#: loop's last ``[ -f … ]`` test fails when a glob matches nothing
#: (e.g. no legacy ``*.list`` files), and the script's status is its
#: last command's.
COLLECT_SCRIPT = (
    "echo uv:os-release; cat /etc/os-release 2>/dev/null; "
    "echo uv:packages; "
    "dpkg-query -W "
    "-f='${db:Status-Abbrev}|${Package}|${Version}\\n' 2>/dev/null; "
    "echo uv:essential; "
    "dpkg-query -W -f='${Package}|${Essential}\\n' 2>/dev/null; "
    "echo uv:manual; apt-mark showmanual 2>/dev/null; "
    "echo uv:sources; "
    "for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.sources "
    "/etc/apt/sources.list.d/*.list; do "
    '[ -f "$f" ] && { echo "### $f"; cat "$f"; }; done; '
    "echo uv:end"
)

#: Section marker → collected-state key (order irrelevant; parsing is
#: driven by the markers, not the script order).
_SECTION_MARKERS = {
    "uv:os-release": "os_release",
    "uv:packages": "packages",
    "uv:essential": "essential",
    "uv:manual": "manual",
    "uv:sources": "sources",
}


# ---------------------------------------------------------------------------
# Parsing (pure)
# ---------------------------------------------------------------------------


def _parse_os_release(text: str) -> dict[str, str]:
    """Parse an ``/etc/os-release`` body into a flat field dict.

    Shell-style quoting (``KEY="value"``) is stripped; comments and
    blank lines are ignored.
    """
    fields: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        fields[key.strip()] = value
    return fields


def _parse_packages(text: str) -> dict[str, dict[str, str]]:
    """Parse ``dpkg-query -W -f='${db:Status-Abbrev}|${Package}|${Version}'``
    output into ``{name: {"status": abbrev, "version": version}}``.

    The abbreviation's second character is the package state (``i`` =
    installed, ``c`` = config-files, ``n`` = not-installed; ``u``/``f``/
    ``h`` = unpacked/half-configured/half-installed) — mirroring the
    two-letter codes of ``dpkg -l``.
    """
    packages: dict[str, dict[str, str]] = {}
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 3 or not parts[1]:
            continue
        packages[parts[1]] = {"status": parts[0], "version": parts[2]}
    return packages


def _parse_essential(text: str) -> list[str]:
    """Parse ``dpkg-query -W -f='${Package}|${Essential}'`` output into
    the list of ``Essential: yes`` packages."""
    essential: list[str] = []
    for line in text.splitlines():
        name, sep, flag = line.partition("|")
        if sep and flag.strip() == "yes" and name.strip():
            essential.append(name.strip())
    return essential


def parse_collected_output(text: str) -> dict[str, Any]:
    """Split one collection script's output into the state dict.

    Every line starting with ``uv:`` is a section marker: known ones
    switch the target section, unknown ones (e.g. the script's
    trailing ``uv:end``) drop the lines that follow until the next
    known marker.
    """
    sections: dict[str, list[str]] = {key: [] for key in _SECTION_MARKERS.values()}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("uv:"):
            current = sections.get(_SECTION_MARKERS.get(line, ""))
            continue
        if current is not None:
            current.append(line)
    return {
        "os_release": _parse_os_release("\n".join(sections["os_release"])),
        "packages": _parse_packages("\n".join(sections["packages"])),
        "essential": _parse_essential("\n".join(sections["essential"])),
        "manual": sorted(
            line.strip() for line in sections["manual"] if line.strip()
        ),
        "sources": "\n".join(sections["sources"]).strip(),
    }


def installed_packages(state: dict[str, Any]) -> dict[str, str]:
    """``{name: version}`` for the packages installed in ``state``
    (status abbreviation's state character is ``i`` — a held package
    counts: its abbreviation is ``hi``)."""
    installed: dict[str, str] = {}
    for name, info in (state.get("packages") or {}).items():
        status = (info or {}).get("status") or ""
        if len(status) >= 2 and status[1] == "i":
            installed[name] = info.get("version") or ""
    return installed


def broken_packages(state: dict[str, Any]) -> list[str]:
    """Packages stuck in an unpacked / half-configured / half-installed
    state (the status abbreviation's state character)."""
    broken = []
    for name, info in (state.get("packages") or {}).items():
        status = (info or {}).get("status") or ""
        if len(status) >= 2 and status[1] in "ufh":
            broken.append(name)
    return sorted(broken)


#: Codenames as referenced by apt sources: the ``Suite:``/``Suites:``
#: field of deb822 stanzas and the suite field of legacy one-line
#: entries, with any pocket suffix (``-updates``) stripped, so
#: ``noble-updates`` counts as a reference to ``noble``.
_SUITES_RE = re.compile(r"^Suites?:(.*)$")
_DEB_LINE_RE = re.compile(r"^(?:deb|deb-src)(?:\s+\[[^\]]*\])?\s+\S+\s+(\S+)")


def referenced_codenames(sources_text: str) -> set[str]:
    """The codenames referenced by a sources file's active lines.

    Comments are ignored; a pocket-qualified suite (``resolute-security``)
    counts as its base codename (``resolute``). Used by the
    sources-rewritten check and handy when eyeballing a diff.
    """
    codenames: set[str] = set()

    def add_suite(suite: str) -> None:
        if suite:
            codenames.add(suite.split("-")[0])

    for line in sources_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _SUITES_RE.match(stripped)
        if match is not None:
            for suite in match.group(1).split():
                add_suite(suite)
            continue
        match = _DEB_LINE_RE.match(stripped)
        if match is not None:
            add_suite(match.group(1))
    return codenames


# ---------------------------------------------------------------------------
# Collection and persistence
# ---------------------------------------------------------------------------


def collect_state(instance: Any) -> dict[str, Any]:
    """Collect the container's state (one exec) and return it.

    Raises :class:`StateCollectionError` when the exec fails or the
    output has no os-release section (an empty/blank container is not
    a collectable state).
    """
    from . import lxd  # lazy: keep this module importable without pylxd

    result = lxd.run_command(instance, ["sh", "-c", COLLECT_SCRIPT])
    if result.exit_code != 0:
        raise StateCollectionError(
            f"collecting the container state failed with exit code "
            f"{result.exit_code}: {result.stderr.strip() or '(no output)'}"
        )
    data = parse_collected_output(result.stdout)
    if not data["os_release"]:
        raise StateCollectionError(
            "the collected container state has no os-release section "
            "(empty output?)"
        )
    data["collected_at"] = state_module.now_iso()
    return data


def write_state_file(store: Any, which: str, data: dict[str, Any]) -> Path:
    """Write one collected state to the run dir (``states/<which>.json``)."""
    if which not in ("pre", "post"):
        raise StateCollectionError(f"unknown state slot '{which}'")
    return store.write_json(f"states/{which}.json", data)


def state_file_path(run_dir: str | Path, which: str) -> Path:
    """The run dir's ``states/<which>.json`` path."""
    return state_module.states_dir(run_dir) / f"{which}.json"


def load_state_file(path: str | Path) -> dict[str, Any]:
    """Load a collected state file; :class:`StateCollectionError` when
    missing or malformed (the compare verb's and the checks phase's
    clear-error path)."""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StateCollectionError(
            f"collected state not found: {file_path} (was this run's "
            "phase reached?)"
        ) from exc
    except OSError as exc:
        raise StateCollectionError(f"cannot read {file_path}: {exc}") from exc
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise StateCollectionError(
            f"{file_path} is not valid JSON ({exc})"
        ) from exc
    if not isinstance(data, dict):
        raise StateCollectionError(f"{file_path} must contain a JSON object")
    return data


# ---------------------------------------------------------------------------
# Pre/post diff (pure)
# ---------------------------------------------------------------------------


def _os_release_change(pre: dict[str, Any], post: dict[str, Any]) -> dict[str, Any]:
    fields = sorted(
        set(pre.get("os_release") or {}) | set(post.get("os_release") or {})
    )
    changed = {
        field: [pre["os_release"].get(field), post["os_release"].get(field)]
        for field in fields
        if pre.get("os_release", {}).get(field)
        != post.get("os_release", {}).get(field)
    }
    return {
        "pre": pre.get("os_release") or {},
        "post": post.get("os_release") or {},
        "changed": changed,
    }


def diff_states(pre: dict[str, Any], post: dict[str, Any]) -> dict[str, Any]:
    """Diff two collected states: os-release changes, the apt sources
    change, and the installed-package set added/removed/upgraded."""
    pre_installed = installed_packages(pre)
    post_installed = installed_packages(post)
    added = {
        name: version for name, version in post_installed.items()
        if name not in pre_installed
    }
    removed = {
        name: version for name, version in pre_installed.items()
        if name not in post_installed
    }
    upgraded = {
        name: [pre_installed[name], post_installed[name]]
        for name in set(pre_installed) & set(post_installed)
        if pre_installed[name] != post_installed[name]
    }
    pre_sources = pre.get("sources") or ""
    post_sources = post.get("sources") or ""
    return {
        "os_release": _os_release_change(pre, post),
        "sources": {
            "changed": pre_sources != post_sources,
            "pre_codenames": sorted(referenced_codenames(pre_sources)),
            "post_codenames": sorted(referenced_codenames(post_sources)),
        },
        "packages": {
            "added": added,
            "removed": removed,
            "upgraded": upgraded,
            "counts": {
                "pre": len(pre_installed),
                "post": len(post_installed),
                "added": len(added),
                "removed": len(removed),
                "upgraded": len(upgraded),
            },
        },
    }


def format_diff(diff: dict[str, Any], run_id: str = "") -> str:
    """Render :func:`diff_states` output as human-readable text."""
    lines: list[str] = []
    add = lines.append
    header = "== upgrade-verify compare"
    if run_id:
        header += f" — run {run_id}"
    add(header + " ==")
    add("")

    os_change = diff.get("os_release", {})
    changed = os_change.get("changed") or {}
    add(f"os-release: {'changed' if changed else 'unchanged'}")
    if changed:
        for field, (before, after) in changed.items():
            add(f"  {field}: {before!r} -> {after!r}")
    add("")

    sources = diff.get("sources", {})
    add(f"apt sources: {'changed' if sources.get('changed') else 'unchanged'}"
        f" (pre codenames: {', '.join(sources.get('pre_codenames') or []) or 'none'};"
        f" post codenames: {', '.join(sources.get('post_codenames') or []) or 'none'})")
    add("")

    packages = diff.get("packages", {})
    counts = packages.get("counts", {})
    add(f"packages: {counts.get('pre', '?')} installed before, "
        f"{counts.get('post', '?')} after — "
        f"{counts.get('added', 0)} added, {counts.get('removed', 0)} removed, "
        f"{counts.get('upgraded', 0)} upgraded")

    def section(title: str, entries: dict[str, Any], formatter: Any) -> None:
        if not entries:
            return
        add(f"  {title} ({len(entries)}):")
        for name in sorted(entries)[:50]:
            add(f"    {formatter(name, entries[name])}")
        if len(entries) > 50:
            add(f"    … and {len(entries) - 50} more")

    section("added", packages.get("added") or {},
            lambda name, ver: f"{name} {ver}")
    section("removed", packages.get("removed") or {},
            lambda name, ver: f"{name} {ver}")
    section("upgraded", packages.get("upgraded") or {},
            lambda name, ver: f"{name} {ver[0]} -> {ver[1]}")
    return "\n".join(lines) + "\n"
