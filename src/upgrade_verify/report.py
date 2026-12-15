"""``result.json`` (proposal §5), the human-readable summary and the
Markdown report (spec A).

The result file is the run's machine-readable artifact; the summary is
its human-readable rendering, printed by ``run`` when the pipeline
finishes and appended by ``status`` for finished runs. Both are built
from the run's state (``state.json``) plus the two collected states
(``states/pre.json`` / ``states/post.json``), so a run that stopped
early (a failed phase, ``no_upgrade``) still yields a coherent — if
emptier — result: the checks list is empty and the failed phase's error
appears under ``errors``.

:func:`format_report` is a separate, second rendering: a self-contained
Markdown document of a *finished* run (the ``report`` verb) — verdict in
words, tested/run/subject lines, what the manifest prepared, the eight
fixed checks with their :data:`~upgrade_verify.checks.CHECK_GLOSSES`
glosses, every assertion, failures as bullets, and the recorded command
plus archived manifest for reproduction. It reads ``result.json`` +
``state.json`` and the run's ``manifest.yaml`` archive and touches
nothing: no clocks (the duration comes from the recorded timestamps), so
repeated invocations are byte-identical.

Schema (``schema_version`` 1): run identity and timestamps, the tool
version (``upgrade_verify.__version__``), the run's own CLI
invocation (passed through from ``state.json``; spec A req 12), the
environment metadata (LXD version, project/pool, the architecture
actually used, the image string), ``base``/``target`` (release,
codename), the ``upgrader`` command record, the ``upgrades`` attempt
count, the ``subject`` identity (spec C: the local checkout's git
repo/commit/branch/dirty + payload digest, or the installed upgrader's
version + channel — ``null`` for runs that never reached the upgrade
phase), the ``flavour_cache`` record (spec F: whether the flavour seed
was served from the seeded-image cache or installed — and published
back; ``null`` when no flavour is configured), the individually
reported ``checks`` and ``assertions`` (the
two checkpoints' entries in evaluation order, ids prefixed
``pre_upgrade.``/``post_upgrade.`` — spec E), the
``verdict``, ``errors``, the ``snapshots`` and the ``artifacts`` paths.
(A stopped run's ``verdict_reason`` explains the stop under ``errors``
as a run-level entry — ``phase: null``, since a clean stop has no
phase at fault; the schema version is informational — readers never
gate on it.)
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

import yaml

from . import __version__ as TOOL_VERSION
from . import checks as checks_module
from . import compare, state as state_module
from .manifest import CHECK_IDS, format_duration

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
        # Spec F: whether the flavour seed was served from the
        # seeded-image cache, installed (and published back), or never
        # reached — None when the manifest sets no flavour.
        "flavour_cache": state.get("flavour_cache"),
        "checks": state.get("checks") or [],
        # Spec E: the assertion entries of both checkpoints, in
        # evaluation order (pre-upgrade first) — the ids carry their
        # checkpoint prefix (``pre_upgrade.…``/``post_upgrade.``), so
        # the summary and the report's Assertions section render one
        # list. A run that failed pre-upgrade never recorded
        # post-upgrade entries; the pre-upgrade ones stand alone.
        "assertions": [
            *(state.get("pre_upgrade_assertions") or []),
            *(state.get("assertions") or []),
        ],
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


# ---------------------------------------------------------------------------
# Markdown report (the `report` verb)
# ---------------------------------------------------------------------------

#: The header word per verdict (spec A req 5): the internal verdict
#: vocabulary as words a reader understands without the tool — the
#: verdict ``stopped`` deliberately reads "interrupted" and
#: ``no_upgrade`` "no upgrade available".
VERDICT_WORDS: dict[str, str] = {
    "pass": "pass",
    "fail": "fail",
    "no_upgrade": "no upgrade available",
    "stopped": "interrupted",
    "aborted": "aborted",
}


def _one_line(text: Any) -> str:
    """Flatten a recorded detail to one line (details are recorded
    prose; an embedded newline would break the bullet structure)."""
    return " ".join(str(text or "").split())


def _release_text(block: dict[str, Any]) -> str | None:
    """One ``release (codename)`` text; ``None`` when neither value is
    recorded (an early-failed run has no collected state)."""
    release = block.get("release")
    codename = block.get("codename")
    if not release and not codename:
        return None
    return f"{release or '?'} ({codename or '?'})"


def _subject_text(subject: dict[str, Any]) -> str:
    """One line describing the tested subject's identity (spec C):
    the installed upgrader's version + channel for published/proposed,
    or the local checkout's git identity + payload digest."""
    if subject.get("type") in ("published", "proposed"):
        version = subject.get("version") or "version unknown"
        channel = subject.get("channel") or "channel unknown"
        return f"do-release-upgrade {version} ({channel})"
    head: list[str] = []
    if subject.get("repo") and subject.get("commit"):
        head.append(f"{subject['repo']} @ {subject['commit']}")
    elif subject.get("commit"):
        head.append(f"commit {subject['commit']}")
    elif subject.get("repo"):
        head.append(str(subject["repo"]))
    if subject.get("branch"):
        branch = f"branch {subject['branch']}"
        if subject.get("dirty"):
            branch += ", dirty"
            if subject.get("diff"):
                branch += f" — diff archived at {subject['diff']}"
        else:
            branch += ", clean"
        head.append(f"({branch})")
    text = " ".join(head)
    if subject.get("digest"):
        digest = f"payload sha256 {subject['digest']}"
        text = f"{text}, {digest}" if text else digest
    return text


def _read_manifest_archive(run_dir: str | Path) -> str | None:
    """The run's archived manifest text; ``None`` when missing or
    unreadable (spec A edge case — the caller renders a note, never
    fails: the report is read-only and still exit 0)."""
    try:
        return state_module.manifest_archive_path(run_dir).read_text(
            encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _setup_bullets(
    manifest_doc: dict[str, Any], run_state: dict[str, Any]
) -> list[str]:
    """The Setup section's bullets: what the manifest prepared, one
    bullet per category, each only when the manifest sets it (spec A
    req 8 — a default-only manifest yields no section at all).

    The apt-sources bullet names the *effective* pocket/component set
    recorded in the run state (read back from the instance), not the
    manifest's request; the request only stands in when the run ended
    before preconditions could read the set back.

    The flavour bullet carries its cache provenance (spec F req 8):
    served from the seeded-image cache, or installed — and whether the
    run published a seeded image back. The wording keys on the
    RECORDED outcome, not on the cache record alone: the flavour phase
    records its `flavor`/`flavor_seed` state only once the seed is
    actually in place (a cache hit, or a completed install), so a run
    that failed, was stopped mid-install or ended before the flavour
    phase reports the seed as not installed — the Failures section
    names the phase error where there is one.
    """
    bullets: list[str] = []

    flavor = manifest_doc.get("flavor")
    if isinstance(flavor, str) and flavor:
        cache = run_state.get("flavour_cache") or {}
        if cache.get("hit"):
            bullets.append(
                f"- flavour: `{flavor}` — seed served from the "
                "seeded-image cache (install skipped)")
        elif run_state.get("flavor"):
            # the flavour phase records this only after the seed is in
            # place — anything else means the install never finished
            if cache.get("published"):
                bullets.append(
                    f"- flavour: `{flavor}` — seed installed; seeded "
                    "image published to the cache")
            else:
                bullets.append(f"- flavour: `{flavor}` — seed installed")
        elif cache:
            bullets.append(
                f"- flavour: `{flavor}` — seed not installed (the run "
                "ended before the flavour phase finished)")
        else:
            bullets.append(f"- flavour: `{flavor}`")

    packages = manifest_doc.get("packages")
    if isinstance(packages, dict):
        parts = []
        for key in ("install", "remove", "hold"):
            names = packages.get(key) or []
            if names:
                listed = ", ".join(f"`{name}`" for name in names)
                parts.append(f"{key} {listed}")
        if parts:
            bullets.append("- packages: " + "; ".join(parts))

    sources = manifest_doc.get("sources")
    if isinstance(sources, dict):
        pockets = sources.get("pockets")
        components = sources.get("components")
        ppas = sources.get("ppas") or []
        mirror = sources.get("mirror")
        proxy = sources.get("proxy")
        if pockets or components or ppas or mirror or proxy:
            parts = []
            effective = (run_state.get("sources") or {}).get(
                "effective") or {}
            if pockets or components or effective:
                sub = []
                if pockets or effective.get("pockets"):
                    values = effective.get("pockets") or pockets or []
                    sub.append("pockets ["
                               + ", ".join(str(v) for v in values) + "]")
                if components or effective.get("components"):
                    values = effective.get("components") or components or []
                    sub.append("components ["
                               + ", ".join(str(v) for v in values) + "]")
                label = ("effective set" if effective
                         else "requested; the run ended before the "
                              "effective set was recorded")
                parts.append(", ".join(sub) + f" ({label})")
            if ppas:
                parts.append("PPAs " + ", ".join(f"`{ppa}`" for ppa in ppas))
            if mirror:
                parts.append(f"mirror `{mirror}`")
            if proxy:
                parts.append(f"proxy `{proxy}`")
            bullets.append("- apt sources: " + "; ".join(parts))

    hooks = manifest_doc.get("hooks")
    if isinstance(hooks, dict):
        parts = []
        for phase in ("after_provision", "after_baseline",
                      "after_upgrade"):
            commands = hooks.get(phase) or []
            if commands:
                listed = ", ".join(f"`{command}`" for command in commands)
                parts.append(f"{phase} → {listed}")
        if parts:
            bullets.append("- hooks: " + "; ".join(parts))

    return bullets


def _not_evaluated_reason(errors: list[dict[str, Any]]) -> str:
    """Why the checks never ran, named from the result's ``errors``
    (spec A edge case: an early phase failure shows the errored phase)."""
    phase_error = next((entry for entry in errors
                        if isinstance(entry, dict) and entry.get("phase")),
                       None)
    if phase_error is not None:
        reason = f"the run failed at phase '{phase_error['phase']}'"
        message = _one_line(phase_error.get("error"))
        if message:
            reason += f": {message}"
        return reason
    any_error = next((entry for entry in errors
                      if isinstance(entry, dict)), None)
    if any_error is not None:
        message = _one_line(any_error.get("error"))
        if message:
            return message
    return "the run ended before the checks phase"


def format_report(
    result: dict[str, Any],
    run_state: dict[str, Any],
    run_dir: str | Path,
) -> str:
    """Render a finished run as a self-contained Markdown document
    (spec A; the ``report`` verb — for a JIRA/Mattermost comment or an
    attached file). Pure and deterministic: everything comes from the
    recorded ``result`` (``result.json``), ``run_state`` (``state.json``)
    and the run's archived ``manifest.yaml`` — no render-time clocks, so
    rendering the same run twice is byte-identical.

    Sections: a header naming the verdict in words; Tested/Run (and,
    when captured, Subject) lines; Setup (only when the manifest set
    something beyond the defaults — with the *effective* apt sources
    from the run state); Checks (all eight fixed ids in order with
    their :data:`~upgrade_verify.checks.CHECK_GLOSSES` glosses; ids the
    run never evaluated render as not evaluated with the phase that
    failed); Assertions (every declared entry); Failures (only when
    something failed); Reproduce (the recorded CLI invocation, the
    archived manifest and its sha256).
    """
    lines: list[str] = []
    add = lines.append
    run_id = str(result.get("run_id") or "?")
    verdict = str(result.get("verdict") or "?")
    add(f"# Upgrade verification: {VERDICT_WORDS.get(verdict, verdict)}"
        f" — run {run_id}")
    add("")

    # -- Tested line (spec A req 6) ----------------------------------------
    env = result.get("environment") or {}
    base = result.get("base") or {}
    target = result.get("target") or {}
    upgrader = result.get("upgrader") or {}
    image = base.get("image") or env.get("image") or "unknown"
    base_text = _release_text(base) or "unknown"
    target_text = _release_text(target) or "unknown"
    kind = upgrader.get("kind") or "?"
    upgrader_type = upgrader.get("type") or "?"
    arch = base.get("arch") or env.get("arch") or "?"
    add(f"**Tested:** image `{image}`, base {base_text} → target "
        f"{target_text}, {kind} upgrade with the `{upgrader_type}` "
        f"upgrader, architecture `{arch}`")
    add("")

    # -- Run line (spec A req 7) -------------------------------------------
    started = result.get("started_at") or "unknown"
    tool_version = result.get("tool_version") or "unknown"
    duration_text = "unknown"
    if result.get("started_at") and result.get("finished_at"):
        try:
            seconds = (state_module.parse_ts(str(result["finished_at"]))
                       - state_module.parse_ts(str(result["started_at"]))
                       ).total_seconds()
            duration_text = format_duration(max(0, int(seconds)))
        except ValueError:
            duration_text = "unknown"
    add(f"**Run:** id `{run_id}`, started {started}, "
        f"tool version {tool_version}, duration {duration_text}")
    add("")

    # -- Subject line (spec A req 8 via Feature C) -------------------------
    subject = result.get("subject")
    if subject:
        add(f"**Subject:** {_subject_text(subject)}")
        add("")

    # -- Setup section (spec A req 8) ---------------------------------------
    manifest_text = _read_manifest_archive(run_dir)
    manifest_doc: dict[str, Any] = {}
    if manifest_text is not None:
        try:
            doc = yaml.safe_load(manifest_text)
        except yaml.YAMLError:
            doc = None
        manifest_doc = doc if isinstance(doc, dict) else {}
    setup_bullets = _setup_bullets(manifest_doc, run_state)
    if setup_bullets:
        add("## Setup")
        add("")
        lines.extend(setup_bullets)
        add("")

    # -- Checks section (spec A req 9) --------------------------------------
    checks = [entry for entry in result.get("checks") or []
              if isinstance(entry, dict)]
    by_id = {entry.get("id"): entry for entry in checks}
    errors = [entry for entry in result.get("errors") or []
              if isinstance(entry, dict)]
    not_evaluated = _not_evaluated_reason(errors)
    add("## Checks")
    add("")
    for check_id in CHECK_IDS:
        gloss = checks_module.CHECK_GLOSSES[check_id]
        entry = by_id.get(check_id)
        if entry is None:
            add(f"- **{check_id}** — not evaluated: {gloss} "
                f"({not_evaluated})")
            continue
        status = str(entry.get("status") or "fail")
        bullet = f"- **{check_id}** — {status}: {gloss}"
        detail = _one_line(entry.get("detail"))
        if detail:
            bullet += f" ({detail})"
        add(bullet)
    add("")

    # -- Assertions section (spec A req 10) ---------------------------------
    assertions = [entry for entry in result.get("assertions") or []
                  if isinstance(entry, dict)]
    add("## Assertions")
    add("")
    if not assertions:
        add("No declarative assertions were recorded for this run.")
    else:
        for entry in assertions:
            entry_id = str(entry.get("id") or "?")
            status = str(entry.get("status") or "fail")
            detail = _one_line(entry.get("detail"))
            if detail:
                add(f"- **{entry_id}** — {status}: {detail}")
            else:
                add(f"- **{entry_id}** — {status}")
    add("")

    # -- Failures section (spec A req 11) -----------------------------------
    failed_checks = _failing(checks)
    failed_assertions = _failing(assertions)
    if failed_checks or failed_assertions:
        add("## Failures")
        add("")
        for kind_word, failing in (("check", failed_checks),
                                   ("assertion", failed_assertions)):
            for entry in failing:
                bullet = f"- **{entry.get('id')}** ({kind_word})"
                detail = _one_line(entry.get("detail"))
                if detail:
                    bullet += f": {detail}"
                add(bullet)
        add("")

    # -- Reproduce section (spec A req 12) ----------------------------------
    add("## Reproduce")
    add("")
    invocation = result.get("invocation")
    if invocation:
        add("Recorded command:")
        add("")
        add("```")
        # shlex.join keeps the argv copy-pasteable: a value containing
        # spaces is quoted instead of silently split
        add(shlex.join(str(part) for part in invocation))
        add("```")
        add("")
    else:
        add("The run did not record its CLI invocation.")
        add("")
    sha = (run_state.get("manifest") or {}).get("sha256")
    if manifest_text is not None:
        sha_text = f" (sha256 `{sha}`)" if sha else ""
        add(f"The run's manifest as archived in the run directory"
            f"{sha_text}:")
        add("")
        add("```yaml")
        add(manifest_text.rstrip("\n"))
        add("```")
    else:
        note = ("The manifest archive is missing or unreadable in the "
                "run directory."
                + (f" Its recorded sha256 is `{sha}`." if sha else ""))
        add(note)
    return "\n".join(lines) + "\n"
