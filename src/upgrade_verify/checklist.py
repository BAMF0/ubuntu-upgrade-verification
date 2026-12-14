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
"""

from __future__ import annotations

import datetime
import textwrap
from collections.abc import Iterable, Sequence
from typing import Any

from . import state as state_module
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
    """Right-hand column: status word plus its timing."""
    status = phase.get("status") or PHASE_PENDING
    if status == PHASE_DONE:
        return f"done {fmt_seconds(phase.get('duration'))}"
    if status == PHASE_FAILED:
        return f"failed {fmt_seconds(phase.get('duration'))}".rstrip()
    if status == PHASE_RUNNING:
        elapsed = _elapsed(phase.get("started_at"), now)
        timing = fmt_seconds(elapsed) if elapsed is not None else "…"
        return f"running {timing}"
    if status == PHASE_SKIPPED:
        return "skipped"
    return "pending"


def phase_line(
    index: int, total: int, phase: dict[str, Any], *, now: datetime.datetime | None = None
) -> str:
    """One checklist line: mark, index, title, status word and timing."""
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
    """Nested sub-step lines for one phase (upgrade sub-steps, inc. 6)."""
    lines: list[str] = []
    for event in events:
        if event.get("type") != "substep" or event.get("phase") != phase_id:
            continue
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
    """

    def __init__(self, specs: Sequence[Any]):
        self._positions: dict[str, tuple[int, str]] = {
            spec.id: (position, spec.title)
            for position, spec in enumerate(specs, start=1)
        }
        self._total = len(specs)

    def __call__(self, event: dict[str, Any]) -> None:
        kind = event.get("type")
        if kind == "phase":
            entry = self._positions.get(str(event.get("phase")))
            if entry is None:
                return
            position, title = entry
            phase = {"title": title, "status": event.get("status")}
            for key in ("duration", "error", "started_at"):
                if key in event:
                    phase[key] = event[key]
            print(phase_line(position, self._total, phase), flush=True)
            error = event.get("error")
            if error:
                for line in _detail_lines(str(error)):
                    print(line, flush=True)
        elif kind == "log":
            print(f"  · {event.get('msg', '')}", flush=True)
        elif kind == "substep":
            # Upgrade sub-steps (increment 6): streamed with the same
            # indent the full render nests them under (see
            # _substeps_for); only events of a known phase print.
            if str(event.get("phase")) in self._positions:
                msg = str(event.get("msg") or event.get("substep") or "")
                print(f"        - {msg}", flush=True)
        # "run" events: the caller prints the final summary itself.
