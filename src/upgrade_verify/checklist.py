"""Checklist rendering: phase states, timings and sub-steps.

Two consumers share the same line format:

* during ``run``, :class:`LiveChecklist` prints one line per event as
  the executor emits it (streamed, flushed immediately);
* ``status`` / ``status --watch`` re-render the full checklist from the
  run's ``state.json`` (+ ``events.jsonl``) at any time — including
  from another process while the run is live, because the state file is
  replaced atomically and the event log is append-only.

Upgrade sub-steps (increment 6) need no renderer change: events of type
``substep`` that carry the upgrade phase's id render as nested lines
under that phase. Emitting those events is the whole extension.

Progress sub-steps (the ``progress: True`` events of the provision
image fetch, the baseline apt streaming and the upgrade's install
progress/heartbeat) are different in kind:
they repeat and each one supersedes the last. The live checklist
rewrites a single line in place (TTY only), and the full render keeps
only the last one — otherwise a long upgrade's every ``Get:``/
``Unpacking`` line would overrun the checklist.

The running phase's line also carries its timeout budget (spec G):
``running elapsed / budget`` — e.g. ``running 3m12s / 4h`` — the budget
being the phase's REAL one (for ``upgrade``/``health_probe`` the
poll-loop deadline their own loop enforces, not the executor's
safety-net timeout). The run records one budget per phase in
``state.json`` at start, so the full render works from the state file
alone; the live checklist holds the same values through the phase
specs. Only the running phase shows a budget: finished phases keep
their plain duration, a phase without one (``flavour``) shows the
elapsed time alone, and a run recorded before the field existed
renders unchanged.
"""

from __future__ import annotations

import datetime
import shutil
import sys
import textwrap
from collections.abc import Iterable, Sequence
from typing import Any

from . import state as state_module
from .manifest import format_duration
from .pipeline import (
    PHASE_DONE,
    PHASE_FAILED,
    PHASE_PENDING,
    PHASE_RUNNING,
    PHASE_SKIPPED,
)

#: One-character mark per phase status.
MARKS: dict[str, str] = {
    PHASE_DONE: "✓",
    PHASE_FAILED: "✗",
    PHASE_RUNNING: "▶",
    PHASE_SKIPPED: "·",
    PHASE_PENDING: " ",
}

#: Width of the "mark index title" column before the status word.
_TITLE_COLUMN = 58
#: Wrap width for error and detail lines.
_WRAP = 96


def fmt_seconds(seconds: float | int | None) -> str:
    """Compact human duration: ``9.8s``, ``1m03s``, ``2h05m09s``."""
    if seconds is None:
        return "—"
    value = float(seconds)
    if value < 0:
        value = 0.0
    total = int(round(value))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{value:.1f}s"


def _elapsed(started_at: str | None, now: datetime.datetime) -> str | None:
    if not started_at:
        return None
    try:
        started = state_module.parse_ts(started_at)
    except (ValueError, TypeError):
        return None
    return max(0.0, (now - started).total_seconds())


def _status_word(phase: dict[str, Any], *, now: datetime.datetime) -> str:
    """Right-hand column: status word plus its timing.

    A running phase that carries a ``budget`` (spec G: recorded per
    phase in ``state.json`` at run start) renders
    ``running elapsed / budget`` — e.g. ``running 3m12s / 4h`` — the
    budget being the phase's real one, so the operator can see how
    close the phase is to its timeout. Every other status keeps the
    plain timing; a running phase without a budget (the flavour
    phase, or a run recorded before the field existed) shows the
    elapsed time alone.
    """
    status = phase.get("status") or PHASE_PENDING
    if status == PHASE_DONE:
        return f"done {fmt_seconds(phase.get('duration'))}"
    if status == PHASE_FAILED:
        return f"failed {fmt_seconds(phase.get('duration'))}".rstrip()
    if status == PHASE_RUNNING:
        elapsed = _elapsed(phase.get("started_at"), now)
        timing = fmt_seconds(elapsed) if elapsed is not None else "…"
        budget = phase.get("budget")
        if budget is not None:
            timing = f"{timing} / {format_duration(int(budget))}"
        return f"running {timing}"
    if status == PHASE_SKIPPED:
        return "skipped"
    return "pending"


def phase_line(
    index: int, total: int, phase: dict[str, Any], *, now: datetime.datetime | None = None
) -> str:
    """One checklist line: mark, index, title, status word and timing
    (a running phase with a recorded budget appends ``/ budget``)."""
    now = now or state_module.utc_now()
    status = phase.get("status") or PHASE_PENDING
    mark = MARKS.get(status, " ")
    title = phase.get("title") or phase.get("id") or "?"
    head = f"[{mark}] {index:>2}/{total}  {title}"
    word = _status_word(phase, now=now)
    if not word or word == "pending":
        return head
    return f"{head:<{_TITLE_COLUMN}}  {word}"


def _detail_lines(error: str) -> list[str]:
    return textwrap.wrap(
        error, width=_WRAP, initial_indent="      └ ",
        subsequent_indent="        ",
    ) or ["      └ (no detail)"]


def _substeps_for(
    phase_id: str, events: Iterable[dict[str, Any]]
) -> list[str]:
    """Nested sub-step lines for one phase, kept bounded.

    Milestone sub-steps (increment 6, the upgrade markers) all render,
    in order. Progress sub-steps (``progress: True`` — the provision
    image-fetch percents, the baseline apt lines) collapse to the
    last one: they repeat, each superseding its predecessor, and a
    long upgrade would otherwise print one nested line per apt line.
    The surviving line keeps its event's position, so the ordering
    against the milestones stays truthful.
    """
    nested = [
        event for event in events
        if event.get("type") == "substep" and event.get("phase") == phase_id
    ]
    last_progress = max(
        (index for index, event in enumerate(nested)
         if event.get("progress")),
        default=None,
    )
    lines: list[str] = []
    for index, event in enumerate(nested):
        if event.get("progress") and index != last_progress:
            continue  # a superseded progress line
        msg = str(event.get("msg") or event.get("substep") or "")
        status = event.get("status") or ""
        suffix = f" — {status}" if status else ""
        lines.append(f"        - {msg}{suffix}")
    return lines


def render(
    state: dict[str, Any],
    events: Iterable[dict[str, Any]] = (),
    *,
    now: datetime.datetime | None = None,
) -> str:
    """The full checklist for a run, rendered from its state (+ events).

    Works for a live run (phases running/pending, elapsed timings) and a
    finished one (durations, verdict), from either process.
    """
    now = now or state_module.utc_now()
    events = list(events)
    lines: list[str] = []
    add = lines.append

    add(f"== upgrade-verify run {state.get('run_id', '?')} ==")
    meta = []
    for key in ("image", "project", "pool", "instance"):
        if state.get(key):
            meta.append(f"{key}: {state[key]}")
    if meta:
        add("    " + "   ".join(meta))
    lifecycle = f"    started: {state.get('started_at', '?')}"
    if state.get("finished_at"):
        lifecycle += f"   finished: {state['finished_at']}"
    add(lifecycle)
    manifest_info = state.get("manifest") or {}
    if manifest_info.get("path"):
        digest = manifest_info.get("sha256", "?")
        add(f"    manifest: {manifest_info['path']} (sha256:{digest})")
    add("")

    phases: Sequence[dict[str, Any]] = state.get("phases") or []
    total = len(phases)
    for index, phase in enumerate(phases, start=1):
        add(phase_line(index, total, phase, now=now))
        error = phase.get("error")
        if error:
            lines.extend(_detail_lines(str(error)))
        lines.extend(_substeps_for(phase.get("id", ""), events))

    add("")
    verdict = state.get("verdict")
    if verdict:
        add(f"verdict: {verdict}")
    else:
        add(f"verdict: — (run in progress)")
    reason = state.get("verdict_reason")
    if reason:
        # Why the run ended with a carried verdict — a `stopped` run
        # (the marker/Ctrl-C) or `no_upgrade` explains itself here
        # instead of showing a bare verdict word.
        add(f"  reason: {reason}")
    return "\n".join(lines) + "\n"


class LiveChecklist:
    """Prints each event as one streamed checklist line (used by ``run``).

    Built from the phase specs (for indices/titles) and called once per
    event the executor emits — the same dicts appended to
    ``events.jsonl``, so the streamed output and the persisted log stay
    in lockstep.

    Progress sub-step events (``progress: True``) render as one line
    that updates in place — but only when stdout is a terminal; piped
    output keeps one line per event so the full stream stays in the
    log. Every other printed line first terminates the in-place line,
    so nothing is ever written on top of it.
    """

    #: Marker replacing the tail of a progress line that would exceed
    #: the terminal width (a wrapped line would break the one-line,
    #: rewrite-in-place assumption).
    _ELLIPSIS = "…"

    def __init__(self, specs: Sequence[Any]):
        self._positions: dict[str, tuple[int, str]] = {
            spec.id: (position, spec.title)
            for position, spec in enumerate(specs, start=1)
        }
        self._total = len(specs)
        # The phases' real budgets (spec G), from the same specs the
        # executor records in state.json at run start — the running
        # phase's streamed line renders `elapsed / budget` from these.
        self._budgets: dict[str, int | None] = {
            spec.id: spec.budget for spec in specs
        }
        # Whether an in-place progress line is open (written without a
        # trailing newline; TTY only — non-terminal output never sets it).
        self._progress_open = False

    # -- the in-place progress line --------------------------------------

    def _terminate_progress_line(self) -> None:
        """End the open in-place progress line, if one exists.

        The line is written without a trailing newline, so any other
        output must first emit that newline — otherwise it lands on
        top of the progress text.
        """
        if self._progress_open:
            sys.stdout.write("\n")
            sys.stdout.flush()
            self._progress_open = False

    def _write_progress(self, msg: str) -> None:
        """Print one progress sub-step: in place on a terminal, one
        appended line otherwise (piped output must stay complete)."""
        if not sys.stdout.isatty():
            print(f"        - {msg}", flush=True)
            return
        text = f"        - {msg}"
        columns = shutil.get_terminal_size().columns
        if columns > 0 and len(text) > columns:
            text = text[:columns - 1] + self._ELLIPSIS
        # \r returns to column 0, \x1b[K erases to the end of the line
        # (a previous, longer text must leave no tail); no newline —
        # the next progress event overwrites this very line.
        sys.stdout.write(f"\r{text}\x1b[K")
        sys.stdout.flush()
        self._progress_open = True

    def finish(self) -> None:
        """Terminate an open in-place progress line, if any.

        A phase-completion event already does this on every normal
        path; this is the defensive close for paths where nothing
        printable follows (a crash between events, the run summary).
        """
        self._terminate_progress_line()

    # -- the event callback ------------------------------------------------

    def __call__(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "phase":
            entry = self._positions.get(str(event.get("phase")))
            if entry is None:
                return
            self._terminate_progress_line()
            position, title = entry
            phase = {"title": title, "status": event.get("status")}
            for key in ("duration", "error", "started_at"):
                if key in event:
                    phase[key] = event[key]
            # The running line's `elapsed / budget` (spec G): only the
            # running status renders the budget, so carrying it on every
            # phase event changes nothing else.
            phase["budget"] = self._budgets.get(str(event.get("phase")))
            print(phase_line(position, self._total, phase), flush=True)
            error = event.get("error")
            if error:
                for line in _detail_lines(str(error)):
                    print(line, flush=True)
        elif kind == "log":
            self._terminate_progress_line()
            print(f"  · {event.get('msg', '')}", flush=True)
        elif kind == "substep":
            # Sub-steps of a known phase only; progress ones update the
            # in-place line, milestones (the upgrade markers) list.
            if str(event.get("phase")) in self._positions:
                msg = str(event.get("msg") or event.get("substep") or "")
                if event.get("progress"):
                    self._write_progress(msg)
                else:
                    self._terminate_progress_line()
                    print(f"        - {msg}", flush=True)
        else:
            # "run" events (and anything unrecognized): the caller
            # prints the final summary itself — an open progress line
            # must be terminated before that output follows.
            self._terminate_progress_line()
