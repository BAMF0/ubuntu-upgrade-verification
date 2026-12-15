"""Run-state persistence: run-dir layout, state.json and events.jsonl.

One run of the pipeline owns one directory (proposal §5):

```
<testing-dir>/runs/<base>-<kind>[-<flavor>]-<YYYY-MM-DDTHH-MM-SS>/
├── state.json     # the run's source of truth, atomically replaced
├── events.jsonl   # append-only event log, one JSON object per line
├── manifest.yaml  # the run's archived copy of its manifest file,
│                  # written at run start before the first state write
├── result.json    # the verification result (proposal §5; inc. 7)
├── stop-requested # out-of-band stop marker (verb `stop`; inc. "stop")
├── states/        # collected container states: pre.json / post.json
├── subject/       # subject-identity artifacts: local.diff — the dirty
│                  # local checkout's git diff, written at delivery time
└── logs/          # per-phase logs: baseline.log, flavour.log, packages.log,
                   # sources.before.txt / sources.after.txt, sources.log,
                   # release-upgrades.before.txt / .after.txt,
                   # hooks/<phase>.<n>.log, and — from increment 6 —
                   # attempt-N/{rc, main.log, apt.log, apt-term.log,
                   # uv-stdout.log[, preflight.log][, dpkg-progress.log]},
                   # one directory per upgrade attempt (N = 1 … 1+retries,
                   # the final attempt included; archived before any
                   # snapshot restore)
```

``state.json`` records the run id, the run's own CLI invocation (the
normalized argv — the report's Reproduce section renders it), manifest
path/hash, start/finish times, the current phase, every phase's
``{id, status, started_at, finished_at, duration, error, budget}`` —
``budget`` being the phase's real timeout budget in seconds (spec G),
recorded at run start so ``status``/``status --watch`` can render the
running phase's ``elapsed / budget`` from the state file alone;
``None`` when the phase has no budget (the flavour phase) — and the
verdict. Phases add their own records through the same file: the
flavour seed and its cache outcome (spec F: ``base_image_fingerprint``
from provision, ``flavour_cache`` hit/miss + publish), the sources
record, the snapshots, the upgrade record and the subject identity.
Every mutation goes through :func:`write_state`, which writes a
temporary file and renames it into place, so a concurrent reader
(:verb:`status --watch` from another process) never sees a torn file.

``events.jsonl`` is append-only: one line per phase transition (plus
``log`` lines and, from increment 6, ``substep`` lines — see
:mod:`upgrade_verify.checklist` for how they are rendered).

The ``stop-requested`` marker file is the out-of-band stop signal of
the ``stop`` verb (inc. "stop"): the verb creates it from another
process, the pipeline observes its existence at its checkpoints and
ends the run cleanly with verdict ``stopped``. It records the time of
the *first* request (:func:`request_stop` is idempotent — a repeated
``stop`` reports the existing request instead of rewriting it), and a
stray marker in a finished run's directory is harmless.

This module is pure filesystem work: no LXD, no pipeline knowledge.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

#: Name of the runs directory inside a testing directory.
RUNS_DIR_NAME = "runs"
#: Run-state file (atomically replaced; the run's source of truth).
STATE_FILE_NAME = "state.json"
#: Append-only event log (one JSON object per line).
EVENTS_FILE_NAME = "events.jsonl"
#: Per-run log directory (phase logs land here from later increments).
LOGS_DIR_NAME = "logs"
#: Per-run collected-state directory (proposal §5 RunDir:
#: ``states/{pre,post}.json`` — the compare phase's inputs).
STATES_DIR_NAME = "states"
#: Per-run subject-identity directory (the upgrade subject's identity
#: artifacts; the dirty local checkout's stored git diff lives at
#: ``subject/local.diff``).
SUBJECT_DIR_NAME = "subject"
#: The dirty local checkout's stored ``git diff``, relative to the run
#: directory (written at delivery time via :meth:`RunStore.write_file`).
SUBJECT_DIFF_RELATIVE = f"{SUBJECT_DIR_NAME}/local.diff"
#: Per-run JSON result (written when the run finishes; proposal §5).
RESULT_FILE_NAME = "result.json"
#: The run's archived copy of its manifest file (spec A req 13): the
#: file as loaded, written at run start BEFORE the first state write,
#: so even an early-aborted run keeps it and the recorded
#: ``manifest.sha256`` describes this copy verbatim.
MANIFEST_ARCHIVE_NAME = "manifest.yaml"
#: Out-of-band stop-request marker (verb ``stop``; existence-only —
#: the pipeline never parses it, it only checks that it is there).
STOP_MARKER_NAME = "stop-requested"

#: Local-time stamp in a run directory name. Colons are avoided (they
#: are invalid in LXD instance names and awkward in shell paths).
RUN_STAMP_FORMAT = "%Y-%m-%dT%H-%M-%S"

#: Version of the state.json schema written by this tool. Stays at 1
#: while the tool is unreleased; the initial run state records ``pid``
#: (the running process's id — ``stop``'s stale-run liveness check).
STATE_SCHEMA_VERSION = 1

#: A run directory name ends with this stamp (used to order runs).
_STAMP_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2})$")

#: How many times :func:`new_run_dir` retries when the same second
#: collides with an existing run directory.
_NEW_RUN_DIR_ATTEMPTS = 5


class StateError(Exception):
    """A run directory or its state/events could not be read or written."""


# ---------------------------------------------------------------------------
# Timestamps
# ---------------------------------------------------------------------------


def utc_now() -> datetime.datetime:
    """Timezone-aware current UTC time."""
    return datetime.datetime.now(datetime.timezone.utc)


def now_iso() -> str:
    """Current UTC time as an ISO-8601 string (second precision)."""
    return utc_now().isoformat(timespec="seconds")


def parse_ts(value: str) -> datetime.datetime:
    """Parse a state-file timestamp; naive values are treated as UTC."""
    moment = datetime.datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return moment


# ---------------------------------------------------------------------------
# Run-directory creation and discovery
# ---------------------------------------------------------------------------


def runs_dir(testing_dir: str | Path) -> Path:
    """The ``<testing-dir>/runs`` directory (not created here)."""
    return Path(testing_dir) / RUNS_DIR_NAME


def new_run_dir(
    testing_dir: str | Path,
    base: str,
    kind: str,
    *,
    flavor: str | None = None,
    now_fn: Callable[[], datetime.datetime] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[str, Path]:
    """Create a uniquely named run directory; return ``(run_id, path)``.

    The name is ``<base>-<kind>[-<flavor>]-<YYYY-MM-DDTHH-MM-SS>`` in
    local time: the stamp is human-friendly, sorts chronologically and
    stays the final segment, and the flavor segment — the manifest's
    ``flavor`` id verbatim — is present only when a flavour is set. A
    collision with an existing directory — two runs started in the same
    second — waits for the next second and retries; ``now_fn``/
    ``sleep_fn`` are injectable for tests. The ``logs/`` subdirectory is
    created too.
    """
    moment_fn = now_fn or datetime.datetime.now
    wait = sleep_fn or time.sleep
    root = runs_dir(testing_dir)
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise StateError(f"cannot create {root}: {exc}") from exc
    for _ in range(_NEW_RUN_DIR_ATTEMPTS):
        stamp = moment_fn().strftime(RUN_STAMP_FORMAT)
        run_id = "-".join(part for part in (base, kind, flavor, stamp)
                          if part)
        run_dir = root / run_id
        try:
            run_dir.mkdir()
        except FileExistsError:
            wait(1.0)
            continue
        except OSError as exc:
            raise StateError(f"cannot create {run_dir}: {exc}") from exc
        try:
            (run_dir / LOGS_DIR_NAME).mkdir()
        except OSError as exc:
            raise StateError(f"cannot create {run_dir / LOGS_DIR_NAME}: {exc}") from exc
        return run_id, run_dir
    raise StateError(
        f"cannot create a unique run directory under {root} "
        f"(tried {_NEW_RUN_DIR_ATTEMPTS} times; collision every time)"
    )


def _run_sort_key(path: Path) -> tuple[str, str]:
    """Sort key ordering runs chronologically by their name stamp."""
    match = _STAMP_RE.search(path.name)
    return (match.group(1) if match else "", path.name)


def list_runs(testing_dir: str | Path) -> list[Path]:
    """All run directories under ``<testing-dir>/runs``, oldest first."""
    root = runs_dir(testing_dir)
    if not root.is_dir():
        return []
    return sorted(
        (path for path in root.iterdir() if path.is_dir()),
        key=_run_sort_key,
    )


def resolve_run(testing_dir: str | Path, ref: str | None = None) -> Path:
    """Resolve a run directory: ``ref``, or the newest run by default.

    ``ref`` may be a full run id/directory name or an unambiguous name
    prefix. Raises :class:`StateError` when there are no runs at all,
    the reference matches nothing, or a prefix is ambiguous.
    """
    runs = list_runs(testing_dir)
    if not runs:
        raise StateError(
            f"no runs found under {runs_dir(testing_dir)} — "
            "start one with 'upgrade-verify run'"
        )
    if ref is None:
        return runs[-1]
    for run in runs:
        if run.name == ref:
            return run
    matches = [run for run in runs if run.name.startswith(ref)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = ", ".join(run.name for run in matches)
        raise StateError(f"run reference '{ref}' is ambiguous: matches {names}")
    names = ", ".join(run.name for run in runs)
    raise StateError(f"no run matching '{ref}' under {runs_dir(testing_dir)} "
                     f"(available: {names})")


# ---------------------------------------------------------------------------
# state.json (atomic tmp+rename)
# ---------------------------------------------------------------------------


def state_path(run_dir: str | Path) -> Path:
    return Path(run_dir) / STATE_FILE_NAME


def events_path(run_dir: str | Path) -> Path:
    return Path(run_dir) / EVENTS_FILE_NAME


def logs_dir(run_dir: str | Path) -> Path:
    return Path(run_dir) / LOGS_DIR_NAME


def states_dir(run_dir: str | Path) -> Path:
    """The run's ``states/`` directory (collected pre/post states)."""
    return Path(run_dir) / STATES_DIR_NAME


def subject_dir(run_dir: str | Path) -> Path:
    """The run's ``subject/`` directory (identity artifacts)."""
    return Path(run_dir) / SUBJECT_DIR_NAME


def result_path(run_dir: str | Path) -> Path:
    """The run's ``result.json`` path (proposal §5)."""
    return Path(run_dir) / RESULT_FILE_NAME


def manifest_archive_path(run_dir: str | Path) -> Path:
    """The run's archived manifest copy (spec A req 13)."""
    return Path(run_dir) / MANIFEST_ARCHIVE_NAME


def write_state(run_dir: str | Path, state: dict[str, Any]) -> None:
    """Atomically persist ``state`` as the run's ``state.json``.

    The payload is written to a sibling temporary file and renamed into
    place, so concurrent readers never observe a partial file.
    """
    path = state_path(run_dir)
    tmp_path = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp_path, path)
    except TypeError as exc:
        raise StateError(f"cannot encode run state for {path}: {exc}") from exc
    except OSError as exc:
        raise StateError(f"cannot write {path}: {exc}") from exc


def read_state(run_dir: str | Path) -> dict[str, Any]:
    """Load the run's ``state.json``; :class:`StateError` if unreadable."""
    path = state_path(run_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise StateError(f"run state not found: {path}") from exc
    except OSError as exc:
        raise StateError(f"cannot read {path}: {exc}") from exc
    try:
        state = json.loads(text)
    except ValueError as exc:
        raise StateError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(state, dict):
        raise StateError(f"{path} must contain a JSON object")
    return state


# ---------------------------------------------------------------------------
# events.jsonl (append-only)
# ---------------------------------------------------------------------------


def append_event(run_dir: str | Path, event: dict[str, Any]) -> None:
    """Append one event as a single JSON line to ``events.jsonl``."""
    path = events_path(run_dir)
    try:
        line = json.dumps(event) + "\n"
    except TypeError as exc:
        raise StateError(f"cannot encode event for {path}: {exc}") from exc
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(line)
            # flush so a concurrent `status --watch` sees the event
            # promptly (increment 4 review follow-up)
            stream.flush()
    except OSError as exc:
        raise StateError(f"cannot append to {path}: {exc}") from exc


def read_events(run_dir: str | Path) -> list[dict[str, Any]]:
    """All events from ``events.jsonl``, oldest first.

    Unparseable lines are skipped rather than fatal: the file is written
    by appending one line at a time, so a concurrent reader can catch a
    partially written trailing line (this is exactly what
    :verb:`status --watch` does while a run is live).
    """
    path = events_path(run_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise StateError(f"cannot read {path}: {exc}") from exc
    events: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# stop-requested marker (verb `stop`; observed by the pipeline)
# ---------------------------------------------------------------------------


def stop_marker_path(run_dir: str | Path) -> Path:
    """The run's stop-request marker path."""
    return Path(run_dir) / STOP_MARKER_NAME


def request_stop(run_dir: str | Path) -> Path:
    """Create the run's stop-request marker; idempotent.

    The marker records the time of the FIRST request (exclusive
    create), so a repeated ``stop`` leaves the original timestamp in
    place and reports the existing request instead. Returns the
    marker's path.
    """
    path = stop_marker_path(run_dir)
    try:
        with path.open("x", encoding="utf-8") as stream:
            stream.write(now_iso() + "\n")
    except FileExistsError:
        pass  # already requested: the first request's timestamp stands
    except OSError as exc:
        raise StateError(f"cannot write {path}: {exc}") from exc
    return path


def stop_requested(run_dir: str | Path) -> bool:
    """Whether a stop was requested for this run (existence-only)."""
    return stop_marker_path(run_dir).is_file()


# ---------------------------------------------------------------------------
# RunStore: one run's filesystem handle
# ---------------------------------------------------------------------------


class RunStore:
    """Filesystem handle for one run directory.

    A thin, injectable wrapper over the module-level functions so the
    pipeline executor and the CLI can hold "the run's storage" as one
    object.
    """

    def __init__(self, run_dir: str | Path):
        self.run_dir = Path(run_dir)

    @property
    def state_path(self) -> Path:
        return state_path(self.run_dir)

    @property
    def events_path(self) -> Path:
        return events_path(self.run_dir)

    @property
    def logs_path(self) -> Path:
        return logs_dir(self.run_dir)

    @property
    def states_path(self) -> Path:
        return states_dir(self.run_dir)

    @property
    def subject_path(self) -> Path:
        return subject_dir(self.run_dir)

    @property
    def result_path(self) -> Path:
        return result_path(self.run_dir)

    @property
    def manifest_archive_path(self) -> Path:
        return manifest_archive_path(self.run_dir)

    def write_state(self, state: dict[str, Any]) -> None:
        write_state(self.run_dir, state)

    def write_json(self, relative: str, payload: Any) -> Path:
        """Atomically write ``payload`` as JSON to ``<run-dir>/<relative>``.

        Parent directories are created (``states/``), so the collectors
        and the result writer can drop their artifacts under one call;
        the tmp+rename pattern of :func:`write_state` applies (a
        concurrent reader never sees a torn file).
        """
        path = self.run_dir / relative
        tmp_path = path.with_name(path.name + ".tmp")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp_path, path)
        except TypeError as exc:
            raise StateError(f"cannot encode {path}: {exc}") from exc
        except OSError as exc:
            raise StateError(f"cannot write {path}: {exc}") from exc
        return path

    def write_log(self, relative: str, text: str, *, append: bool = False) -> Path:
        """Write (or append to) ``<run-dir>/logs/<relative>``.

        Parent directories are created (e.g. ``hooks/``), so phases can
        drop their logs under one call; returns the written path.
        """
        path = self.logs_path / relative
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = "a" if append else "w"
            with path.open(mode, encoding="utf-8") as stream:
                stream.write(text)
        except OSError as exc:
            raise StateError(f"cannot write {path}: {exc}") from exc
        return path

    def write_file(self, relative: str, text: str) -> Path:
        """Write raw text to ``<run-dir>/<relative>`` (no ``logs/``
        prefix, no JSON encoding).

        Mirrors :meth:`write_log`'s parent-directory creation for
        artifacts that live outside ``logs/`` — e.g. the local
        subject's stored diff at ``subject/local.diff``; returns the
        written path.
        """
        path = self.run_dir / relative
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as stream:
                stream.write(text)
        except OSError as exc:
            raise StateError(f"cannot write {path}: {exc}") from exc
        return path

    def read_state(self) -> dict[str, Any]:
        return read_state(self.run_dir)

    def append_event(self, event: dict[str, Any]) -> None:
        append_event(self.run_dir, event)

    def read_events(self) -> list[dict[str, Any]]:
        return read_events(self.run_dir)
