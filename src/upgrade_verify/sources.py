"""Deb822-aware apt sources manipulation for the preconditions phase.

Modern Ubuntu images keep their archive configuration in a deb822 file
(``/etc/apt/sources.list.d/ubuntu.sources``: paragraphs of
``Field: token…`` stanzas with ``Suites``/``Components`` lists). This
module is the *pure* transformation engine for that file — parsing,
rendering, the manifest's sources block semantics, and the effective-set
read-back:

* ``pockets``: additive ``enable``/``disable`` of pockets. The pocket
  ``release`` is the bare codename suite; every other pocket ``p`` is
  the ``<codename>-<p>`` suite. Enabling targets the canonical stanza
  (``security`` → the ``security.ubuntu.com`` stanza, anything else →
  the ``archive.ubuntu.com``/``ports.ubuntu.com`` stanza, each falling
  back to the first field-bearing stanza); disabling removes the suite
  from every stanza.
* ``components``: additive ``enable``/``disable`` applied to every
  stanza that declares ``Components``.
* ``replace``: authoritative mode — the ``enable`` lists (plus the
  ``release`` pocket) *are* the complete set; every unlisted suite and
  component is dropped, and stanzas emptied of suites disappear.
* ``mirror``: rewrites the URIs of the official Ubuntu stanzas
  (archive/security/ports hosts) to the given mirror.
* ``ppas``/``proxy``: exposed as command/config builders — PPAs need
  ``add-apt-repository`` (key fetching) inside the container, and the
  proxy becomes an ``apt.conf.d`` snippet.

No I/O lives here: the pipeline phase reads/pushes the file via
:mod:`upgrade_verify.lxd` and calls into this module. A pocket or
component appearing in *both* ``enable`` and ``disable`` is rejected
(also enforced at manifest load — defense in depth for direct callers).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from .manifest import SourcesBlock

#: The container's deb822 sources file (modern images; the legacy
#: one-line ``sources.list`` layout is not supported).
APT_SOURCES_PATH = "/etc/apt/sources.list.d/ubuntu.sources"

#: Where the requested apt proxy is installed inside the container.
APT_PROXY_CONF_PATH = "/etc/apt/apt.conf.d/99upgrade-verify-proxy"

#: Official archive hosts (suites other than ``<codename>-security``
#: canonically live here; ``ports`` serves non-x86 hosts).
OFFICIAL_ARCHIVE_HOSTS = ("archive.ubuntu.com", "ports.ubuntu.com")
#: Official security host (the ``<codename>-security`` pocket).
OFFICIAL_SECURITY_HOSTS = ("security.ubuntu.com",)
ALL_OFFICIAL_HOSTS = OFFICIAL_ARCHIVE_HOSTS + OFFICIAL_SECURITY_HOSTS

#: The pocket id of the bare-codename suite itself.
RELEASE_POCKET = "release"

#: Command that says whether ``add-apt-repository`` exists in the
#: container (exit code 0 = present).
ADD_APT_REPOSITORY_PROBE = ["sh", "-c", "command -v add-apt-repository"]

#: Fallback install when the probe fails (needs ``apt-get update`` first).
SOFTWARE_PROPERTIES_INSTALL = ["apt-get", "-y", "install",
                               "software-properties-common"]


class SourcesError(ValueError):
    """An unparseable sources file or an invalid sources request."""


# ---------------------------------------------------------------------------
# The deb822 stanza model
# ---------------------------------------------------------------------------


@dataclass
class Stanza:
    """One deb822 paragraph.

    Every field's value is kept as its whitespace-split token list
    (``Suites: noble noble-updates`` → ``["noble", "noble-updates"]``);
    comment lines seen before/between the stanza's fields are preserved
    verbatim and rendered back ahead of it.
    """

    fields: dict[str, list[str]] = field(default_factory=dict)
    comments: list[str] = field(default_factory=list)


def parse_deb822(text: str) -> list[Stanza]:
    """Parse deb822 content into :class:`Stanza` objects.

    Blank lines separate stanzas; lines starting with ``#`` are comments
    (kept, attached to the stanza they precede); indented lines continue
    the previous field. Anything else must be ``Field: value`` — a line
    without a colon is a hard error (the file is not deb822, and a
    rewrite would destroy it).
    """
    stanzas: list[Stanza] = []
    current: Stanza | None = None
    pending_comments: list[str] = []

    def start_stanza() -> Stanza:
        nonlocal current, pending_comments
        stanza = Stanza(comments=pending_comments)
        pending_comments = []
        stanzas.append(stanza)
        current = stanza
        return stanza

    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\n")
        if line.lstrip().startswith("#"):
            comment = raw_line
            if current is not None:
                current.comments.append(comment)
            else:
                pending_comments.append(comment)
            continue
        if not line.strip():
            current = None  # paragraph break; comments carry over
            continue
        if line[0] in (" ", "\t"):
            if current is None:
                raise SourcesError(
                    f"malformed deb822 line {number}: continuation outside "
                    f"any stanza: {raw_line!r}"
                )
            last_field = next(reversed(current.fields), None)
            if last_field is None:
                raise SourcesError(
                    f"malformed deb822 line {number}: continuation without "
                    f"a field: {raw_line!r}"
                )
            current.fields[last_field].extend(line.split())
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise SourcesError(
                f"malformed deb822 line {number}: not a ``Field: value`` "
                f"line: {raw_line!r}"
            )
        if current is None:
            start_stanza()
        current.fields[key.strip()] = value.split()
    if pending_comments:
        # orphan trailing comments (no stanza follows) — keep them
        stanzas.append(Stanza(comments=pending_comments))
    return stanzas


def render_deb822(stanzas: list[Stanza]) -> str:
    """Render stanzas back to deb822 text (fields with empty token lists
    are omitted; a blank line separates stanzas)."""
    lines: list[str] = []
    for index, stanza in enumerate(stanzas):
        if index:
            lines.append("")
        lines.extend(stanza.comments)
        for key, values in stanza.fields.items():
            if values:
                lines.append(f"{key}: {' '.join(values)}")
    return "\n".join(lines) + "\n" if lines else ""


def _host_of(uri: str) -> str:
    return (urlsplit(uri).hostname or "").lower()


def _stanza_hosts(stanza: Stanza) -> set[str]:
    return {_host_of(uri) for uri in stanza.fields.get("URIs", [])}


def pocket_suite(codename: str, pocket: str) -> str:
    """The suite of ``pocket`` for ``codename`` (``release`` → codename)."""
    return codename if pocket == RELEASE_POCKET else f"{codename}-{pocket}"


# ---------------------------------------------------------------------------
# Request validation and recording
# ---------------------------------------------------------------------------


def _reject_overlap(kind: str, enable: list[str], disable: list[str]) -> None:
    overlap = sorted(set(enable) & set(disable))
    if overlap:
        raise SourcesError(
            f"{kind} '{overlap[0]}' appears in both enable and disable"
        )


def requested_changes(block: SourcesBlock) -> dict[str, Any]:
    """The manifest's sources block as a run-state record (verbatim)."""
    return {
        "pockets": {
            "enable": list(block.pockets.enable),
            "disable": list(block.pockets.disable),
        },
        "components": {
            "enable": list(block.components.enable),
            "disable": list(block.components.disable),
        },
        "ppas": list(block.ppas),
        "mirror": block.mirror,
        "proxy": block.proxy,
        "replace": block.replace,
    }


def has_requests(block: SourcesBlock) -> bool:
    """Whether the block asks for any change at all."""
    return bool(
        block.pockets.enable
        or block.pockets.disable
        or block.components.enable
        or block.components.disable
        or block.ppas
        or block.mirror
        or block.proxy
        or block.replace
    )


# ---------------------------------------------------------------------------
# Transformations (mutate the stanza list in place)
# ---------------------------------------------------------------------------


def _target_stanza(stanzas: list[Stanza], pocket: str) -> Stanza:
    """The stanza a newly enabled pocket's suite belongs to."""
    hosts = (OFFICIAL_SECURITY_HOSTS if pocket == "security"
             else OFFICIAL_ARCHIVE_HOSTS)
    for stanza in stanzas:
        if _stanza_hosts(stanza) & set(hosts):
            return stanza
    for stanza in stanzas:
        if stanza.fields:
            return stanza
    raise SourcesError(
        f"cannot enable pocket '{pocket}': {APT_SOURCES_PATH} has no "
        "stanza to add the suite to"
    )


def _enable_pocket(stanzas: list[Stanza], codename: str, pocket: str) -> None:
    suite = pocket_suite(codename, pocket)
    suites = _target_stanza(stanzas, pocket).fields.setdefault("Suites", [])
    if suite not in suites:
        suites.append(suite)


def _disable_pocket(stanzas: list[Stanza], codename: str, pocket: str) -> None:
    suite = pocket_suite(codename, pocket)
    for stanza in stanzas:
        if "Suites" in stanza.fields:
            stanza.fields["Suites"] = [s for s in stanza.fields["Suites"]
                                       if s != suite]


def _apply_components(
    stanzas: list[Stanza], enable: list[str], disable: list[str]
) -> None:
    for stanza in stanzas:
        components = stanza.fields.get("Components")
        if components is None:
            continue
        for component in enable:
            if component not in components:
                components.append(component)
        if disable:
            stanza.fields["Components"] = [c for c in components
                                           if c not in disable]


def _apply_replace(
    stanzas: list[Stanza],
    codename: str,
    pockets_enable: list[str],
    components_enable: list[str],
) -> None:
    """Authoritative mode: the enable lists are the complete sets."""
    allowed_suites = {pocket_suite(codename, pocket)
                      for pocket in (RELEASE_POCKET, *pockets_enable)}
    allowed_components = set(components_enable)
    for stanza in stanzas:
        if "Suites" in stanza.fields:
            stanza.fields["Suites"] = [s for s in stanza.fields["Suites"]
                                       if s in allowed_suites]
        if "Components" in stanza.fields:
            stanza.fields["Components"] = [
                c for c in stanza.fields["Components"]
                if c in allowed_components
            ]


def _drop_emptied_stanzas(stanzas: list[Stanza]) -> list[Stanza]:
    """Drop stanzas whose ``Suites`` list the changes emptied.

    A stanza without suites would be rendered as a bogus *flat*
    repository on the same URIs — removing it is the only sane result.
    Stanzas that never had a ``Suites`` field are left alone.
    """
    return [stanza for stanza in stanzas
            if not ("Suites" in stanza.fields
                    and not stanza.fields["Suites"])]


def _apply_mirror(stanzas: list[Stanza], mirror: str) -> None:
    uri = mirror if mirror.endswith("/") else mirror + "/"
    for stanza in stanzas:
        if _stanza_hosts(stanza) & set(ALL_OFFICIAL_HOSTS):
            stanza.fields["URIs"] = [uri]


def transform_sources(
    stanzas: list[Stanza], codename: str, block: SourcesBlock
) -> bool:
    """Apply the manifest's sources block to ``stanzas`` (in place).

    Returns whether the rendered file actually changed. Raises
    :class:`SourcesError` when the request is invalid (a pocket or
    component both enabled and disabled, or an enable with no stanza to
    target).
    """
    _reject_overlap("pocket", block.pockets.enable, block.pockets.disable)
    _reject_overlap("component", block.components.enable,
                    block.components.disable)
    before = render_deb822(stanzas)
    for pocket in block.pockets.enable:
        _enable_pocket(stanzas, codename, pocket)
    for pocket in block.pockets.disable:
        _disable_pocket(stanzas, codename, pocket)
    _apply_components(stanzas, block.components.enable,
                      block.components.disable)
    if block.replace:
        _apply_replace(stanzas, codename, block.pockets.enable,
                       block.components.enable)
    if block.pockets.enable or block.pockets.disable or block.replace:
        # only in response to suite edits: a stanza whose Suites list
        # those edits emptied would otherwise render as a bogus flat
        # repository on the same URIs
        stanzas[:] = _drop_emptied_stanzas(stanzas)
    if block.mirror:
        _apply_mirror(stanzas, block.mirror)
    return render_deb822(stanzas) != before


# ---------------------------------------------------------------------------
# Effective-set read-back
# ---------------------------------------------------------------------------


def effective_sets(stanzas: list[Stanza], codename: str) -> dict[str, list[str]]:
    """The pockets and components the file effectively provides.

    Read back *from the file* (not from the request): a suite equal to
    the codename yields the ``release`` pocket, ``<codename>-<suffix>``
    yields ``suffix``; components are the union over all stanzas. Both
    sets are sorted, so run-state/result records are deterministic.
    """
    pockets: set[str] = set()
    components: set[str] = set()
    prefix = codename + "-"
    for stanza in stanzas:
        for suite in stanza.fields.get("Suites", []):
            if suite == codename:
                pockets.add(RELEASE_POCKET)
            elif suite.startswith(prefix):
                pockets.add(suite[len(prefix):])
        components.update(stanza.fields.get("Components", []))
    return {"pockets": sorted(pockets), "components": sorted(components)}


# ---------------------------------------------------------------------------
# PPA / proxy builders (executed or pushed by the pipeline phase)
# ---------------------------------------------------------------------------


def ppa_argv(ppa: str) -> list[str]:
    """The container command that installs one PPA (deb822-aware, key
    fetched by ``add-apt-repository``; ``--no-update`` because the
    baseline phase refreshes the lists anyway)."""
    return ["add-apt-repository", "--yes", "--no-update", ppa]


def proxy_conf(proxy: str) -> str:
    """The ``apt.conf.d`` snippet routing apt through ``proxy``."""
    escaped = proxy.replace('"', '\\"')
    return (f'Acquire::http::Proxy "{escaped}";\n'
            f'Acquire::https::Proxy "{escaped}";\n')
