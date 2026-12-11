"""Incremental parsing of the upgrader's ``main.log`` (proposal §2.4).

Q6 resolution: the only supported frontend
(``DistUpgradeViewNonInteractive``) prints nothing parseable to stdout,
so the upgrade phase instead tails the upgrader's DEBUG-complete log at
``/var/log/dist-upgrade/main.log`` (written by *both* the published and
the local subject, stable single-line format, fixed path) — mapping
marker lines to checklist sub-steps. The same log is the input for
verification check #6 (no ERROR/CRITICAL lines), which is why
:func:`extract_error_lines` is exposed separately.

Log format (``DistUpgradeMain``): ``"%(asctime)s %(levelname)s
%(message)s"`` — e.g. ``2026-12-11 10:00:01,123 DEBUG openCache()``.
Each line maps to at most one sub-step (first matching rule wins); lines
without a known marker produce nothing. This module is pure text
processing — no LXD, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The marker→sub-step mapping (proposal §2.4, verified against the
#: checkout's source lines). Each rule is ``(regex, step id, message
#: template)``; the first matching rule wins for a line. ``{0}``/``{1}``
#: in a template are filled from the regex groups.
MARKER_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r"release-upgrader version .* started"),
     "started", "release-upgrader started"),
    (re.compile(r"Using '(?P<view>[^']*)' view"),
     "frontend", "frontend confirmed: {view}"),
    (re.compile(r"Upgrading from (?P<from>\S+) to (?P<to>\S+)"),
     "from_to", "upgrading from {from} to {to}"),
    # the close-variant "/openCache(), new cache size N" must not match
    (re.compile(r"openCache\(\)$"),
     "open_cache", "analyzing the system (apt cache opened)"),
    (re.compile(r"updateDeb822Sources\(\)$"),
     "rewrite_sources", "rewriting apt sources"),
    (re.compile(r"About to apply the following changes"),
     "calculate", "calculating changes"),
    (re.compile(r"creating snapshot '(?P<snap>[^']*)'"),
     "fetch", "fetching packages (btrfs snapshot '{snap}' created)"),
    (re.compile(r"IOError in cache\.commit\(\).*Retrying"),
     "fetch", "fetching packages (retrying after a download error)"),
    (re.compile(r"giving up on fetching after maximum retries"),
     "fetch", "fetching packages gave up after maximum retries"),
    (re.compile(r"cache\.commit\(\) returned (?P<res>\S+)"),
     "commit", "installing upgrades (commit returned {res})"),
    (re.compile(r"Finish checking for obsolete pkgs"),
     "cleanup", "cleaning up (obsolete packages checked)"),
    (re.compile(r"Obsolete: (?P<obsolete>.*)"),
     "cleanup", "cleaning up (obsolete: {obsolete})"),
    (re.compile(r"abort called"),
     "aborted", "aborted by the upgrader"),
)

#: Log levels that verification check #6 treats as failures.
_ERROR_LEVELS = ("ERROR", "CRITICAL")

_LEVEL_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}(?:,\d+)?"
    rf"\s+(?:{'|'.join(_ERROR_LEVELS)})\s+"
)


@dataclass(frozen=True)
class SubStep:
    """One recognised marker line, as a checklist sub-step."""

    #: Stable sub-step id (also the events.jsonl ``substep`` field).
    step_id: str
    #: Human-readable line (the checklist renders this verbatim).
    msg: str


def parse_substeps(text: str) -> list[SubStep]:
    """All sub-steps recognised in ``text`` (one line → at most one)."""
    steps: list[SubStep] = []
    for line in text.splitlines():
        step = parse_line(line)
        if step is not None:
            steps.append(step)
    return steps


def parse_line(line: str) -> SubStep | None:
    """The sub-step one log line maps to, or ``None`` for unknown lines."""
    for pattern, step_id, template in MARKER_RULES:
        match = pattern.search(line)
        if match is None:
            continue
        return SubStep(step_id=step_id, msg=template.format(**match.groupdict()))
    return None


def extract_error_lines(text: str) -> list[str]:
    """The full ERROR/CRITICAL lines of ``text`` (check #6 input).

    A line counts when its level field (third whitespace token, per the
    log format) is ``ERROR`` or ``CRITICAL``; the whole raw line is
    returned so the check can quote it verbatim.
    """
    return [line for line in text.splitlines()
            if _LEVEL_RE.match(line) is not None]


#: The ``Upgrading from X to Y`` marker (a sub-step AND the record of the
#: target the upgrader intended — the release check's reference).
_UPGRADING_RE = re.compile(r"Upgrading from (?P<from>\S+) to (?P<to>\S+)")


def intended_target(text: str) -> str | None:
    """The codename the upgrader intended to reach, or ``None``.

    The ``to`` codename of the LAST ``Upgrading from X to Y`` marker in
    the final attempt's archived ``main.log`` (both subjects log it;
    verified in the checkout's Controller). Used by the release check
    to compare the intended target against the resulting release.
    """
    match = None
    for match in _UPGRADING_RE.finditer(text):
        pass
    return match.group("to") if match is not None else None


class IncrementalParser:
    """Feeds text chunks in, yields complete-line sub-steps.

    The upgrade phase tails ``main.log`` in byte-offset increments; a
    chunk can end mid-line, so the trailing partial line is buffered
    until the next chunk completes it. :meth:`flush` parses whatever is
    buffered at the end of an attempt (a final marker line without its
    trailing newline still becomes an event).
    """

    def __init__(self) -> None:
        self._buffer = ""

    def reset(self) -> None:
        """Forget buffered text and any parsing progress (used when the
        log file was truncated, e.g. by a snapshot restore)."""
        self._buffer = ""

    def feed(self, chunk: str) -> list[SubStep]:
        """Buffer ``chunk`` and return the sub-steps of lines completed
        by it."""
        if not chunk:
            return []
        self._buffer += chunk
        lines = self._buffer.split("\n")
        self._buffer = lines.pop()
        return [step for line in lines
                if (step := parse_line(line)) is not None]

    def flush(self) -> list[SubStep]:
        """Sub-steps of the buffered partial line (if any); clears it."""
        remainder = self._buffer
        self._buffer = ""
        if not remainder.strip():
            return []
        step = parse_line(remainder)
        return [step] if step is not None else []
