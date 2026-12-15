"""Deb822-aware apt sources manipulation for the preconditions phase.

Modern Ubuntu images keep their archive configuration in a deb822 file
(``/etc/apt/sources.list.d/ubuntu.sources``: paragraphs of
``Field: token…`` stanzas with ``Suites``/``Components`` lists). This
module is the *pure* transformation engine for that file — parsing,
rendering, the manifest's sources block semantics, and the effective-set
read-back:

* ``pockets``: the complete pocket set the instance must have —
  missing suites are added, suites outside the set are removed. The
  pocket ``release`` is the bare codename suite; every other pocket
  ``p`` is the ``<codename>-<p>`` suite. Adding targets the canonical
  stanza (``security`` → the ``security.ubuntu.com`` stanza, anything
  else → the ``archive.ubuntu.com``/``ports.ubuntu.com`` stanza, each
  falling back to the first field-bearing stanza); removal drops the
  suite from every stanza, and a stanza left without suites
  disappears. An absent ``pockets`` leaves the image's set untouched.
* ``components``: the complete component set — every stanza that
  declares ``Components`` gets exactly this list. An absent
  ``components`` leaves the image's set untouched.
* ``mirror``: rewrites the URIs of the official Ubuntu stanzas
  (archive/security/ports hosts) to the given mirror.
* ``ppas``/``proxy``: exposed as command/config builders — PPAs need
  ``add-apt-repository`` (key fetching) inside the container, and the
  proxy becomes an ``apt.conf.d`` snippet.

No I/O lives here: the pipeline phase reads/pushes the file via
:mod:`upgrade_verify.lxd` and calls into this module.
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
# Request recording
# ---------------------------------------------------------------------------


def requested_changes(block: SourcesBlock) -> dict[str, Any]:
    """The manifest's sources block as a run-state record (verbatim).

    An absent ``pockets``/``components`` records as ``None`` — the
    image's set is left untouched, which is a different request from
    an (invalid) empty one.
    """
    return {
        "pockets": list(block.pockets) if block.pockets is not None else None,
        "components": (list(block.components)
                       if block.components is not None else None),
        "ppas": list(block.ppas),
        "mirror": block.mirror,
        "proxy": block.proxy,
    }


def has_requests(block: SourcesBlock) -> bool:
    """Whether the block asks for any change at all."""
    return bool(
        block.pockets
        or block.components
        or block.ppas
        or block.mirror
        or block.proxy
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


def _set_pocket_suites(
    stanzas: list[Stanza], codename: str, pockets: list[str]
) -> None:
    """Make the file's pocket set exactly ``pockets``.

    Missing suites are added first (a stanza the filter below would
    empty may be the only possible host for an added suite), then every
    suite outside the set is removed — from every stanza, third-party
    ones included.
    """
    for pocket in pockets:
        _enable_pocket(stanzas, codename, pocket)
    allowed = {pocket_suite(codename, pocket) for pocket in pockets}
    for stanza in stanzas:
        if "Suites" in stanza.fields:
            stanza.fields["Suites"] = [s for s in stanza.fields["Suites"]
                                       if s in allowed]


def _set_components(stanzas: list[Stanza], components: list[str]) -> None:
    """Give every stanza that declares ``Components`` exactly this list."""
    for stanza in stanzas:
        if "Components" in stanza.fields:
            stanza.fields["Components"] = list(components)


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

    ``pockets``/``components`` name the complete effective set: missing
    entries are added, extra entries removed. An absent field leaves
    the image's set untouched. Returns whether the rendered file
    actually changed. Raises :class:`SourcesError` when a pocket needs
    adding but the file has no stanza to host its suite.
    """
    before = render_deb822(stanzas)
    if block.pockets is not None:
        _set_pocket_suites(stanzas, codename, block.pockets)
    if block.components is not None:
        _set_components(stanzas, block.components)
    if block.pockets is not None:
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
