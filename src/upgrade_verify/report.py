"""``result.json`` (proposal §5) and the human-readable summary.

The result file is the run's machine-readable artifact; the summary is
its human-readable rendering, printed by ``run`` when the pipeline
finishes and appended by ``status`` for finished runs. Both are built
from the run's state (``state.json``) plus the two collected states
(``states/pre.json`` / ``states/post.json``), so a run that stopped
early (a failed phase, ``no_upgrade``) still yields a coherent — if
emptier — result: the checks list is empty and the failed phase's error
appears under ``errors``.

Schema (``schema_version`` 1): run identity and timestamps, the tool
version (``upgrade_verify.__version__``), the run's own CLI
invocation (passed through from ``state.json``; spec A req 12), the
environment metadata (LXD version, project/pool, the architecture
actually used, the image string), ``base``/``target`` (release,
codename), the ``upgrader`` command record, the ``upgrades`` attempt
count, the ``subject`` identity (spec C: the local checkout's git
repo/commit/branch/dirty + payload digest, or the installed upgrader's
version + channel — ``null`` for runs that never reached the upgrade
phase), the individually reported ``checks`` and ``assertions``, the
``verdict``, ``errors``, the ``snapshots`` and the ``artifacts`` paths.
(A stopped run's ``verdict_reason`` explains the stop under ``errors``
as a run-level entry — ``phase: null``, since a clean stop has no
phase at fault; the schema version is informational — readers never
gate on it.)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import __version__ as TOOL_VERSION
from . import checks as checks_module
from . import compare, state as state_module

#: Version of the result.json schema written by this tool.
#: Informational only — readers never gate on the schema version.
RESULT_SCHEMA_VERSION = 1


def build_result(state: dict[str, Any], run_dir: str | Path | None = None) -> dict[str, Any]:
    """Assemble the result payload from a run's state (+ collected
    states, when ``run_dir`` is given). Never raises on missing
    pieces — an early-failed run simply records what exists."""
    run_dir = Path(run_dir) if run_dir is not None else None
    pre: dict[str, Any] | None = None
    post: dict[str, Any] | None = None
    if run_dir is not None:
        try:
            pre = compare.load_state_file(
                compare.state_file_path(run_dir, "pre"))
        except compare.StateCollectionError:
            pre = None
        try:
            post = compare.load_state_file(
                compare.state_file_path(run_dir, "post"))
        except compare.StateCollectionError:
            post = None

    pre_os = (pre or {}).get("os_release") or {}
    post_os = (post or {}).get("os_release") or {}
    upgrade = state.get("upgrade") or {}
    errors = [
        {"phase": entry.get("id"), "error": entry.get("error")}
        for entry in state.get("phases") or []
        if entry.get("error")
    ]
    if state.get("verdict_reason"):
        reason = str(state["verdict_reason"])
        # A clean stop (the marker observed at a phase boundary, the
        # upgrade phase's no_upgrade/stop RunStops) has NO phase at
        # fault: `current_phase` names the last phase that BEGAN — a
        # phase that may have completed successfully — so attributing
        # the reason to it would mislead (a `stopped` run whose
        # completed `provision` is listed as the error's phase). The
        # run-level entry therefore carries ``phase: None``. Only the
        # Ctrl-C finalization fails a phase with the reason, and that
        # genuine phase error below already carries it — no duplicate.
        if not any(entry.get("error") == reason for entry in errors):
            errors.insert(0, {"phase": None, "error": reason})
    return {
        "schema_version": RESULT_SCHEMA_VERSION,
        # The tool version that produced this result (spec A req 7:
        # the report's Run line renders it).
        "tool_version": TOOL_VERSION,
        "run_id": state.get("run_id"),
        # The run's own CLI invocation (spec A req 12): kept verbatim
        # so result.json is self-contained for the report renderer.
        "invocation": state.get("invocation"),
        "started_at": state.get("started_at"),
        "finished_at": state.get("finished_at"),
        "environment": {
            "lxd_version": state.get("lxd_version"),
            "project": state.get("project"),
            "pool": state.get("pool"),
            "instance": state.get("instance"),
            "arch": state.get("arch"),
            "image": state.get("image"),
            "image_server": state.get("image_server"),
            "image_alias": state.get("image_alias"),
        },
        "base": {
            "release": pre_os.get("VERSION_ID") or state.get("base_release"),
            "codename": pre_os.get("VERSION_CODENAME")
            or state.get("base_codename"),
            "arch": state.get("arch"),
            "image": state.get("image"),
        },
        "target": {
            "release": post_os.get("VERSION_ID"),
            "codename": post_os.get("VERSION_CODENAME"),
        },
        "upgrader": {
            "kind": state.get("upgrade_kind"),
            "type": state.get("upgrader"),
            "argv": upgrade.get("argv"),
            "exit_code": upgrade.get("exit_code"),
        },
        "upgrades": {
            "attempts": upgrade.get("attempts_used"),
            "retried": upgrade.get("retried"),
        },
        # Spec C: the tested subject's identity, captured at
        # delivery/launch time. None when the run never got there
        # (an early phase failure) — kept verbatim so result.json is
        # self-contained for the report renderer.
        "subject": state.get("subject"),
        "checks": state.get("checks") or [],
        "assertions": state.get("assertions") or [],
        "verdict": state.get("verdict"),
        "errors": errors,
        "snapshots": state.get("snapshots") or {},
        "artifacts": {
            "result": state_module.RESULT_FILE_NAME,
            "state": state_module.STATE_FILE_NAME,
            "events": state_module.EVENTS_FILE_NAME,
            "logs": state_module.LOGS_DIR_NAME + "/",
            "states": {
                "pre": f"{state_module.STATES_DIR_NAME}/pre.json",
                "post": f"{state_module.STATES_DIR_NAME}/post.json",
            },
        },
    }


def write_result(store: state_module.RunStore, result: dict[str, Any]) -> Path:
    """Write the result payload to the run dir (atomic tmp+rename)."""
    return store.write_json(state_module.RESULT_FILE_NAME, result)


def read_result(run_dir: str | Path) -> dict[str, Any]:
    """Load a run's ``result.json``; :class:`state_module.StateError`
    when missing or malformed."""
    path = state_module.result_path(run_dir)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise state_module.StateError(f"result not found: {path}") from exc
    except OSError as exc:
        raise state_module.StateError(f"cannot read {path}: {exc}") from exc
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise state_module.StateError(
            f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(result, dict):
        raise state_module.StateError(f"{path} must contain a JSON object")
    return result


# ---------------------------------------------------------------------------
# Human-readable summary
# ---------------------------------------------------------------------------


def _count(entries: list[dict[str, Any]], status: str) -> int:
    return sum(1 for entry in entries
               if entry.get("status") == status)


def _failing(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in entries
            if entry.get("status") == checks_module.STATUS_FAIL]


def format_summary(result: dict[str, Any], run_dir: str | Path | None = None) -> str:
    """Render the result as the human-readable summary (run/status)."""
    lines: list[str] = []
    add = lines.append
    run_id = result.get("run_id") or "?"
    add(f"== upgrade-verify summary — run {run_id} ==")
    add(f"verdict: {result.get('verdict') or '?'}")
    add("")

    base = result.get("base") or {}
    target = result.get("target") or {}
    base_text = "unknown"
    if base.get("release") or base.get("codename"):
        base_text = f"{base.get('release') or '?'} ({base.get('codename') or '?'})"
    if base.get("arch"):
        base_text += f" on {base['arch']}"
    if base.get("image"):
        base_text += f" (image {base['image']})"
    add(f"base:     {base_text}")
    if target.get("release") or target.get("codename"):
        add(f"target:   {target.get('release') or '?'} "
            f"({target.get('codename') or '?'})")
    upgrader = result.get("upgrader") or {}
    upgrades = result.get("upgrades") or {}
    if upgrader.get("type"):
        add(f"upgrader: {upgrader.get('type')}"
            + (f" (kind {upgrader['kind']})" if upgrader.get("kind") else "")
            + f", exit code {upgrader.get('exit_code')}"
            + f", {upgrades.get('attempts') or '?'} attempt(s)"
            + (" — retried" if upgrades.get("retried") else ""))
    add("")

    checks: list[dict[str, Any]] = result.get("checks") or []
    if checks or result.get("verdict"):
        add(f"checks:   {_count(checks, 'pass')} pass, "
            f"{_count(checks, 'warn')} warn, "
            f"{_count(checks, 'fail')} fail, "
            f"{_count(checks, 'skipped')} skipped")
        for entry in _failing(checks):
            add(f"  [✗] {entry.get('id')} — {entry.get('detail')}")
    assertions: list[dict[str, Any]] = result.get("assertions") or []
    if assertions:
        add(f"assertions: {_count(assertions, 'pass')} pass, "
            f"{_count(assertions, 'fail')} fail, "
            f"{_count(assertions, 'skipped')} skipped")
        for entry in _failing(assertions):
            add(f"  [✗] {entry.get('id')} — {entry.get('detail')}")

    errors = result.get("errors") or []
    if errors:
        add("errors:")
        for error in errors:
            phase = error.get("phase")
            if phase:
                add(f"  - {phase}: {error.get('error')}")
            else:
                # A run-level reason (a clean stop / no_upgrade) — no
                # phase is at fault, so none is named.
                add(f"  - {error.get('error')}")

    if run_dir is not None:
        add("")
        add("artifacts:")
        add(f"  result:   {Path(run_dir) / state_module.RESULT_FILE_NAME}")
        add(f"  logs:     {Path(run_dir) / state_module.LOGS_DIR_NAME}/")
        add(f"  states:   {Path(run_dir) / state_module.STATES_DIR_NAME}/"
            "{pre,post}.json")
    return "\n".join(lines) + "\n"
