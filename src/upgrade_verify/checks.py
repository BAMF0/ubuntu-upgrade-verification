"""The fixed verification checks and the declarative assertions.

The spec's "Verification PASS requires ALL enabled checks AND
assertions", realized as nine fixed checks (:data:`CHECK_IDS`, defined
with the manifest vocabulary since ``checks.enabled`` and
``checks.exclude`` select them at manifest load) plus the manifest's
declarative assertions. Every check
and every assertion is reported individually with a pass/fail status
and a concrete detail; the verdict (proposal §5) is ``pass`` only when
nothing reports ``fail`` (a ``warn`` — e.g. an ``expected_target``
mismatch without ``assertions.strict`` — does not fail the run).

All functions here are pure logic over collected inputs: the pipeline
gathers the live evidence (one :class:`~upgrade_verify.lxd.CommandResult`
for ``dpkg --audit``, one each for the post-upgrade ``apt list
--upgradable`` and ``apt-mark showhold`` queries, the final attempt's
archived ``main.log`` text, an ``exec_fn`` for the live assertion
commands) and passes it in, so the whole module is unit-testable
without LXD.

Checks (one-line summaries; their plain-language report glosses live in
:data:`CHECK_GLOSSES` below — the single mapping the ``report`` verb
renders, kept alongside this list so the two cannot drift):

1. ``release_changed`` — the release actually changed from the base to
   the target the upgrader intended (the ``Upgrading from X to Y``
   marker of the final attempt's ``main.log``), matching
   ``assertions.expected_target`` strictly or warn-only;
2. ``sources_rewritten`` — the post-upgrade apt sources reference the
   resulting codename and no longer the base codename;
3. ``packages_clean`` — ``dpkg --audit`` is empty and no package is
   stuck unpacked/half-configured/half-installed;
4. ``packages_upgraded`` — no installed package still has a newer
   available candidate after the upgrade (``apt list --upgradable``
   minus the explicitly held packages — a solver-independent query,
   so it catches an upgrade that reports success while leaving
   packages on their old versions);
5. ``reboots_ok`` — both stop/start reboot emulations completed;
6. ``health_probe`` — the post-reboot health probe passed;
7. ``upgrade_log_clean`` — no ERROR/CRITICAL lines in the final
   attempt's archived ``main.log``;
8. ``assertions_pass`` — every declarative assertion passed;
9. ``flavor_seed_preserved`` — the flavour's seed metapackage is still
   installed (implicit whenever ``flavor`` is set).

The manifest's ``assertions`` block holds two checkpoint sub-blocks
(spec E): ``pre_upgrade`` (evaluated after the baseline phase, before
the upgrade — the pipeline records its entries and ends the run with
verdict ``fail`` when any failed) and ``post_upgrade`` (evaluated by
the checks phase, feeding ``assertions_pass``). Every entry is
reported individually with its checkpoint-prefixed id
(``pre_upgrade.packages_present[0]``,
``post_upgrade.essential_preserved``, …).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from . import compare, logparse
from .manifest import (
    AssertionSet,
    Manifest,
    PostUpgradeAssertions,
    CHECK_IDS,
)

#: Check/assertion statuses (result.json records these verbatim).
STATUS_PASS = "pass"
STATUS_FAIL = "fail"
#: Acceptable but noteworthy (does not fail the verdict).
STATUS_WARN = "warn"
#: Not evaluated: disabled via the manifest, or not applicable.
STATUS_SKIPPED = "skipped"

#: Signature of the live-command runner the assertions receive: the
#: pipeline passes ``lambda argv: lxd.run_command(instance, argv)``.
ExecFn = Callable[[list[str]], Any]

#: One plain-language sentence per fixed check id (the report's Checks
#: section renders each gloss next to the check's status and run
#: detail, so a reader needs no tool knowledge to follow a run). Keyed
#: — and ordered — by the fixed :data:`~upgrade_verify.manifest.CHECK_IDS`.
CHECK_GLOSSES: dict[str, str] = {
    "release_changed": (
        "the release actually changed from the base to the target the "
        "upgrader intended"
    ),
    "sources_rewritten": (
        "the post-upgrade apt sources reference the resulting codename "
        "and no longer the base codename"
    ),
    "packages_clean": (
        "dpkg --audit reports no problems and no package is stuck "
        "unpacked, half-configured or half-installed"
    ),
    "packages_upgraded": (
        "no installed package is left on an older version when a newer "
        "one is available (explicitly held packages do not count)"
    ),
    "reboots_ok": (
        "both stop/start reboot emulations completed"
    ),
    "health_probe": (
        "the post-reboot health probe passed"
    ),
    "upgrade_log_clean": (
        "no ERROR or CRITICAL lines appear in the final attempt's "
        "archived main.log"
    ),
    "assertions_pass": (
        "every declarative assertion declared in the manifest passed"
    ),
    "flavor_seed_preserved": (
        "the flavour's seed metapackage is still installed after the "
        "upgrade"
    ),
}


@dataclass(frozen=True)
class CheckResult:
    """One check's outcome (mirrored into result.json verbatim)."""

    id: str
    status: str
    detail: str


@dataclass(frozen=True)
class AssertionResult:
    """One declarative assertion's outcome (result.json)."""

    id: str
    status: str
    detail: str


# ---------------------------------------------------------------------------
# The individual checks (pure)
# ---------------------------------------------------------------------------


def check_release_changed(
    pre: dict[str, Any],
    post: dict[str, Any],
    *,
    intended: str | None,
    expected_target: str | None,
    strict: bool,
) -> CheckResult:
    """Check #1: the release changed from the base to the intended target.

    The resulting release comes from the post-upgrade ``os-release``;
    the intended target from the final attempt's ``Upgrading from X to
    Y`` marker. ``expected_target`` (if set) is enforced when
    ``strict``, otherwise a mismatch only downgrades the check to a
    warning. A pre-upgrade ``os-release`` without a codename cannot
    confirm the change either — the check warns instead of passing
    (increment 7 review: no silent PASS on missing evidence).
    """
    pre_os = pre.get("os_release") or {}
    post_os = post.get("os_release") or {}
    pre_codename = pre_os.get("VERSION_CODENAME")
    post_codename = post_os.get("VERSION_CODENAME")
    if not post_codename:
        return CheckResult(
            "release_changed", STATUS_FAIL,
            "cannot read the resulting codename from the post-upgrade "
            "os-release",
        )
    base = f"{pre_os.get('VERSION_ID') or '?'} ({pre_codename or '?'})"
    result = f"{post_os.get('VERSION_ID') or '?'} ({post_codename})"
    if pre_codename and post_codename == pre_codename:
        return CheckResult(
            "release_changed", STATUS_FAIL,
            f"the release did not change: the container still reports "
            f"{result} (base {base})",
        )
    if not pre_codename:
        # Increment 7 review (false confidence): without a pre-upgrade
        # codename the change cannot be confirmed — never a silent PASS.
        return CheckResult(
            "release_changed", STATUS_WARN,
            "cannot confirm the release changed: the pre-upgrade "
            "os-release does not record a codename; the post-upgrade "
            f"release is {result}",
        )
    status = STATUS_PASS
    details = [f"base {base} -> {result}"]
    if intended:
        if intended != post_codename:
            return CheckResult(
                "release_changed", STATUS_FAIL,
                f"the upgrader intended target '{intended}' but the "
                f"resulting codename is '{post_codename}' ({details[0]})",
            )
        details.append(f"matches the target the upgrader intended "
                       f"('{intended}')")
    if expected_target:
        if expected_target == post_codename:
            details.append(f"matches expected_target '{expected_target}'")
        elif strict:
            return CheckResult(
                "release_changed", STATUS_FAIL,
                f"expected_target '{expected_target}' does not match the "
                f"resulting codename '{post_codename}' (strict; {details[0]})",
            )
        else:
            status = STATUS_WARN
            details.append(
                f"expected_target '{expected_target}' does not match the "
                f"resulting codename '{post_codename}' — warn-only (set "
                "assertions.strict to enforce)"
            )
    return CheckResult("release_changed", status, "; ".join(details))


def check_sources_rewritten(
    pre: dict[str, Any], post: dict[str, Any]
) -> CheckResult:
    """Check #2: the apt sources were rewritten for the new release."""
    post_sources = post.get("sources") or ""
    pre_codename = (pre.get("os_release") or {}).get("VERSION_CODENAME")
    post_codename = (post.get("os_release") or {}).get("VERSION_CODENAME")
    if not post_sources:
        return CheckResult(
            "sources_rewritten", STATUS_FAIL,
            "no apt sources were collected after the upgrade — cannot "
            "verify they were rewritten",
        )
    codenames = compare.referenced_codenames(post_sources)
    problems = []
    if post_codename and post_codename not in codenames:
        problems.append(
            f"the post-upgrade sources do not reference the resulting "
            f"codename '{post_codename}' (referenced: "
            f"{', '.join(sorted(codenames)) or 'none'})"
        )
    if pre_codename and pre_codename in codenames:
        problems.append(
            f"the post-upgrade sources still reference the base codename "
            f"'{pre_codename}'"
        )
    if problems:
        return CheckResult("sources_rewritten", STATUS_FAIL,
                           "; ".join(problems))
    return CheckResult(
        "sources_rewritten", STATUS_PASS,
        f"post-upgrade sources reference '{post_codename or '?'}' suites; "
        f"no stale references to '{pre_codename or '?'}'",
    )


def check_packages_clean(
    audit: Any, post: dict[str, Any]
) -> CheckResult:
    """Check #3: no broken or half-configured packages.

    ``audit`` is the live ``dpkg --audit`` command result (or ``None``
    when it could not be executed); the collected post-state's status
    abbreviations are the second opinion.
    """
    problems: list[str] = []
    if audit is None:
        problems.append("dpkg --audit could not be executed in the container")
    else:
        output = (getattr(audit, "stdout", "") or "").strip()
        if getattr(audit, "exit_code", 1) != 0:
            problems.append(
                f"dpkg --audit exited with code {audit.exit_code}")
        if output:
            problems.append("dpkg --audit reported: "
                            + "; ".join(output.splitlines()[:5]))
    broken = compare.broken_packages(post)
    if broken:
        problems.append("packages stuck unpacked/half-configured in the "
                        "post-upgrade state: " + ", ".join(broken[:10]))
    if problems:
        return CheckResult("packages_clean", STATUS_FAIL,
                           "; ".join(problems))
    return CheckResult(
        "packages_clean", STATUS_PASS,
        "dpkg --audit is clean; no broken or half-configured packages",
    )


#: The strict ``apt list --upgradable`` entry shape: ``name/suite
#: version arch [upgradable from: ver]`` — the package name runs to
#: the first ``/``, then the suite, the version and the architecture,
#: with only the ``[upgradable from: ver]`` suffix allowed after
#: them. The pattern is anchored end-to-end, so a line matching just
#: a prefix (a missing architecture, trailing junk) is rejected. The
#: pipeline runs the query with ``LC_ALL=C``, which pins this format
#: in practice; the parser accepts ONLY this complete shape, so
#: localized or corrupted output is rejected rather than misread.
_UPGRADABLE_LINE = re.compile(
    r"^(?P<name>[^/\s]+)/\S+\s+\S+\s+\S+"
    r"(?:\s+\[upgradable from: \S+\])?$")


def parse_upgradable_names(text: str) -> set[str]:
    """Parse ``apt list --upgradable`` output into the upgradable
    package names.

    Output with no non-blank line at all raises :class:`ValueError`
    ("empty output") — a genuinely empty listing still carries the
    ``Listing...`` header, which is skipped like blank lines. Every
    other line must be COMPLETELY shaped ``name/suite version arch
    [upgradable from: ver]`` — the name is the text before the first
    ``/``. Any other non-empty line raises :class:`ValueError`
    quoting it, so :func:`check_packages_upgraded` can fail on
    unrecognised output instead of silently passing (the pipeline's
    ``LC_ALL=C`` prevents localized output in practice; this
    validation is the safety net).
    """
    if not text.strip():
        raise ValueError("empty output")
    names: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line or line == "Listing...":
            continue
        match = _UPGRADABLE_LINE.match(line)
        if match is None:
            raise ValueError(f"unrecognised line: {line!r}")
        names.add(match.group("name"))
    return names


def parse_held_names(text: str) -> set[str]:
    """Parse ``apt-mark showhold`` output into the held package names
    (one per line)."""
    return {line.strip() for line in text.splitlines() if line.strip()}


def check_packages_upgraded(upgradable: Any, holds: Any) -> CheckResult:
    """Check #4: no installed package still has a newer available
    candidate after the upgrade.

    ``upgradable`` is the live ``apt list --upgradable`` command result
    and ``holds`` the live ``apt-mark showhold`` result (each ``None``
    when its exec raised; the pipeline runs both with ``LC_ALL=C``).
    A leftover upgradable package — one with a newer candidate that is
    not explicitly held — means the upgrade did not fully upgrade the
    system, whatever the upgrader's own exit code said.
    """
    if upgradable is None:
        return CheckResult(
            "packages_upgraded", STATUS_FAIL,
            "the set of upgradable packages could not be determined "
            "after the upgrade (the 'apt list --upgradable' query "
            "could not be executed)",
        )
    if holds is None:
        return CheckResult(
            "packages_upgraded", STATUS_FAIL,
            "the explicitly held packages could not be determined "
            "after the upgrade (the 'apt-mark showhold' query could "
            "not be executed)",
        )
    for result, query in ((upgradable, "apt list --upgradable"),
                          (holds, "apt-mark showhold")):
        exit_code = getattr(result, "exit_code", 1)
        if exit_code != 0:
            excerpt = ((getattr(result, "stderr", "") or "").strip()
                       or (getattr(result, "stdout", "") or "").strip()
                       or "(no output)")
            return CheckResult(
                "packages_upgraded", STATUS_FAIL,
                f"the '{query}' query exited with code {exit_code} "
                f"({excerpt[:120]})",
            )
    try:
        names = parse_upgradable_names(
            getattr(upgradable, "stdout", "") or "")
    except ValueError as exc:
        return CheckResult(
            "packages_upgraded", STATUS_FAIL,
            f"could not parse the 'apt list --upgradable' output "
            f"({exc})",
        )
    held = parse_held_names(getattr(holds, "stdout", "") or "")
    leftover = sorted(names - held)
    if leftover:
        sample = ", ".join(leftover[:10])
        if len(leftover) > 10:
            sample += f" (+{len(leftover) - 10} more)"
        return CheckResult(
            "packages_upgraded", STATUS_FAIL,
            f"{len(leftover)} installed package(s) still have a newer "
            f"available version after the upgrade ({sample}); the "
            f"upgrade did not complete",
        )
    # A hold that is not pending is simply at its newest version —
    # only the pending holds are exemptions, so the count comes from
    # the intersection, not from every hold.
    detail = "no non-held package is left with a newer available version"
    exempt = names & held
    if exempt:
        detail += f"; {len(exempt)} explicitly held package(s) are exempt"
    return CheckResult("packages_upgraded", STATUS_PASS, detail)


def check_reboots(phases: list[dict[str, Any]] | None) -> CheckResult:
    """Check #5: both reboot emulations (baseline and post-upgrade)
    completed successfully."""
    by_id = {entry.get("id"): entry for entry in (phases or [])}
    required = ("reboot_baseline", "reboot_post_upgrade")
    bad = [
        phase_id for phase_id in required
        if not by_id.get(phase_id)
        or by_id[phase_id].get("status") != "done"
    ]
    if bad:
        return CheckResult(
            "reboots_ok", STATUS_FAIL,
            "reboot emulation(s) did not complete: " + ", ".join(bad),
        )
    return CheckResult(
        "reboots_ok", STATUS_PASS,
        "both reboot emulations completed (baseline, post-upgrade)",
    )


def check_health_probe(probe: Any) -> CheckResult:
    """Check #6: the post-reboot health probe passed."""
    if not isinstance(probe, dict) or not probe:
        return CheckResult(
            "health_probe", STATUS_FAIL,
            "the health probe did not record a result",
        )
    detail = probe.get("detail") or probe.get("system_state") or "no detail"
    if probe.get("status") != STATUS_PASS:
        return CheckResult("health_probe", STATUS_FAIL,
                           f"the health probe did not pass: {detail}")
    return CheckResult("health_probe", STATUS_PASS,
                       f"the health probe passed: {detail}")


def check_upgrade_log(main_log_text: str | None, attempt: int) -> CheckResult:
    """Check #7: no ERROR/CRITICAL lines in the final attempt's archived
    ``main.log`` (:func:`upgrade_verify.logparse.extract_error_lines`)."""
    if main_log_text is None:
        return CheckResult(
            "upgrade_log_clean", STATUS_FAIL,
            f"no main.log was archived for the final upgrade attempt "
            f"(attempt {attempt}) — cannot scan it for ERROR/CRITICAL lines",
        )
    errors = logparse.extract_error_lines(main_log_text)
    if errors:
        quoted = "; ".join(line.strip() for line in errors[:3])
        if len(errors) > 3:
            quoted += f" (+{len(errors) - 3} more)"
        return CheckResult(
            "upgrade_log_clean", STATUS_FAIL,
            f"the final attempt's main.log (attempt {attempt}) contains "
            f"{len(errors)} ERROR/CRITICAL line(s): {quoted}",
        )
    return CheckResult(
        "upgrade_log_clean", STATUS_PASS,
        f"no ERROR or CRITICAL lines in the final attempt's main.log "
        f"(attempt {attempt})",
    )


def check_assertions(assertions: list[AssertionResult]) -> CheckResult:
    """Check #8: all declarative assertions passed."""
    if not assertions:
        return CheckResult("assertions_pass", STATUS_PASS,
                           "no declarative assertions were configured")
    failing = [entry for entry in assertions if entry.status == STATUS_FAIL]
    if failing:
        quoted = "; ".join(
            f"{entry.id}: {entry.detail}" for entry in failing[:3])
        if len(failing) > 3:
            quoted += f" (+{len(failing) - 3} more)"
        return CheckResult(
            "assertions_pass", STATUS_FAIL,
            f"{len(failing)} of {len(assertions)} declarative "
            f"assertion(s) failed: {quoted}",
        )
    return CheckResult(
        "assertions_pass", STATUS_PASS,
        f"all {len(assertions)} declarative assertion(s) passed",
    )


def check_flavor_seed(
    flavor: str | None, seed: str | None, post_installed: dict[str, str]
) -> CheckResult:
    """Check #9: the flavour's seed metapackage survived the upgrade
    (implicit from ``flavor``; vacuously passes without a flavour)."""
    if not flavor:
        return CheckResult("flavor_seed_preserved", STATUS_PASS,
                           "no flavour configured — nothing to verify")
    seed = seed or flavor
    if seed not in post_installed:
        return CheckResult(
            "flavor_seed_preserved", STATUS_FAIL,
            f"the flavour seed metapackage '{seed}' (flavour '{flavor}') "
            "is not installed after the upgrade",
        )
    return CheckResult(
        "flavor_seed_preserved", STATUS_PASS,
        f"the flavour seed metapackage '{seed}' is still installed",
    )


# ---------------------------------------------------------------------------
# Declarative assertions (each reported individually)
# ---------------------------------------------------------------------------

#: When a checkpoint's package assertions were evaluated, by checkpoint
#: id (the recorded detail names it; the post-upgrade wording is the
#: historical one).
_CHECKPOINT_WORDS: dict[str, str] = {
    "pre_upgrade": "before the upgrade",
    "post_upgrade": "after the upgrade",
}


def _assert_packages_present(
    block: AssertionSet, *, checkpoint: str, installed: dict[str, str]
) -> list[AssertionResult]:
    """One entry per package that must be installed at the checkpoint."""
    results = []
    word = _CHECKPOINT_WORDS[checkpoint]
    for index, name in enumerate(block.packages_present):
        ok = name in installed
        results.append(AssertionResult(
            f"{checkpoint}.packages_present[{index}]",
            STATUS_PASS if ok else STATUS_FAIL,
            f"'{name}' is {'installed' if ok else 'NOT installed'} "
            f"{word}",
        ))
    return results


def _assert_packages_absent(
    block: AssertionSet, *, checkpoint: str, installed: dict[str, str]
) -> list[AssertionResult]:
    """One entry per package that must not be installed at the
    checkpoint."""
    results = []
    word = _CHECKPOINT_WORDS[checkpoint]
    for index, name in enumerate(block.packages_absent):
        ok = name not in installed
        if ok:
            state_word = "absent"
        elif checkpoint == "post_upgrade":
            state_word = "still installed"  # the historical wording
        else:
            state_word = "installed"
        results.append(AssertionResult(
            f"{checkpoint}.packages_absent[{index}]",
            STATUS_PASS if ok else STATUS_FAIL,
            f"'{name}' is {state_word} {word}",
        ))
    return results


def _assert_services_active(
    block: AssertionSet, *, checkpoint: str, exec_fn: ExecFn
) -> list[AssertionResult]:
    """One live ``systemctl is-active`` per service."""
    results = []
    for index, service in enumerate(block.services_active):
        try:
            result = exec_fn(["systemctl", "is-active", service])
            active = result.exit_code == 0 and result.stdout.strip() == "active"
            results.append(AssertionResult(
                f"{checkpoint}.services_active[{index}]",
                STATUS_PASS if active else STATUS_FAIL,
                f"service '{service}': systemctl is-active exited "
                f"{result.exit_code} "
                f"({result.stdout.strip() or 'no output'})",
            ))
        except Exception as exc:
            results.append(AssertionResult(
                f"{checkpoint}.services_active[{index}]", STATUS_FAIL,
                f"service '{service}': could not run systemctl "
                f"is-active ({exc})",
            ))
    return results


def _assert_commands(
    block: AssertionSet, *, checkpoint: str, exec_fn: ExecFn
) -> list[AssertionResult]:
    """One live ``sh -c`` per command: exit code plus the optional
    stdout-contains. A command that cannot run at all fails its
    assertion (the verdict stays meaningful even when the container
    flakes mid-checks)."""
    results = []
    for index, command in enumerate(block.commands):
        try:
            result = exec_fn(["sh", "-c", command.run])
        except Exception as exc:
            results.append(AssertionResult(
                f"{checkpoint}.commands[{index}]", STATUS_FAIL,
                f"could not run {command.run!r} ({exc})"))
            continue
        problems = []
        if result.exit_code != command.expect_rc:
            problems.append(f"exit code {result.exit_code}, expected "
                            f"{command.expect_rc}")
        if (command.expect_stdout_contains is not None
                and command.expect_stdout_contains not in result.stdout):
            problems.append(
                f"stdout does not contain "
                f"{command.expect_stdout_contains!r} "
                f"(got: {result.stdout.strip()[:120] or '(no output)'!r})")
        results.append(AssertionResult(
            f"{checkpoint}.commands[{index}]",
            STATUS_PASS if not problems else STATUS_FAIL,
            f"{command.run!r}: " + ("as expected" if not problems
                                    else "; ".join(problems)),
        ))
    return results


def _essential_preserved_assertion(
    *, pre: dict[str, Any], post: dict[str, Any]
) -> AssertionResult:
    """The post-upgrade removal check: no ``Essential: yes`` and no
    explicitly-installed package may be removed."""
    pre_installed = compare.installed_packages(pre)
    post_installed = compare.installed_packages(post)
    removed_essential = sorted(
        name for name in (pre.get("essential") or [])
        if name in pre_installed and name not in post_installed
    )
    removed_manual = sorted(
        name for name in (pre.get("manual") or [])
        if name in pre_installed and name not in post_installed
    )
    if removed_essential or removed_manual:
        parts = []
        if removed_essential:
            parts.append("essential: " + ", ".join(removed_essential))
        if removed_manual:
            parts.append("explicitly-installed: " + ", ".join(removed_manual))
        return AssertionResult(
            "post_upgrade.essential_preserved", STATUS_FAIL,
            "the upgrade removed packages it should have preserved ("
            + "; ".join(parts) + ")",
        )
    return AssertionResult(
        "post_upgrade.essential_preserved", STATUS_PASS,
        "no essential or explicitly-installed packages were removed by "
        "the upgrade",
    )


def evaluate_pre_upgrade_assertions(
    block: AssertionSet,
    *,
    state: dict[str, Any],
    exec_fn: ExecFn,
) -> list[AssertionResult]:
    """Evaluate the ``assertions.pre_upgrade`` sub-block (spec E).

    ``packages_present``/``packages_absent`` are checked against the
    collected pre-upgrade state (the state the pre-upgrade snapshot
    captured); ``services_active``/``commands`` run live in the
    container. Every entry is reported individually with its
    ``pre_upgrade.``-prefixed id — the caller decides what a failure
    means (the pipeline evaluates all entries, then ends the run with
    verdict ``fail`` before the upgrade).
    """
    installed = compare.installed_packages(state)
    return [
        *_assert_packages_present(block, checkpoint="pre_upgrade",
                                  installed=installed),
        *_assert_packages_absent(block, checkpoint="pre_upgrade",
                                 installed=installed),
        *_assert_services_active(block, checkpoint="pre_upgrade",
                                 exec_fn=exec_fn),
        *_assert_commands(block, checkpoint="pre_upgrade",
                          exec_fn=exec_fn),
    ]


def evaluate_post_upgrade_assertions(
    block: PostUpgradeAssertions,
    *,
    pre: dict[str, Any],
    post: dict[str, Any],
    exec_fn: ExecFn,
) -> list[AssertionResult]:
    """Evaluate the ``assertions.post_upgrade`` sub-block — the
    existing declarative entries, unchanged, now with
    ``post_upgrade.``-prefixed ids.

    ``packages_present``/``packages_absent`` are checked against the
    collected post-upgrade state, ``essential_preserved`` compares the
    pre/post states (no essential or explicitly-installed package
    removed; a ``False`` block skips the check), and
    ``services_active``/``commands`` run live in the container.
    """
    installed = compare.installed_packages(post)
    results = [
        *_assert_packages_present(block, checkpoint="post_upgrade",
                                  installed=installed),
        *_assert_packages_absent(block, checkpoint="post_upgrade",
                                 installed=installed),
    ]
    if not block.essential_preserved:
        results.append(AssertionResult(
            "post_upgrade.essential_preserved", STATUS_SKIPPED,
            "disabled in the manifest "
            "(assertions.post_upgrade.essential_preserved: false)"))
    else:
        results.append(_essential_preserved_assertion(pre=pre, post=post))
    results.extend(_assert_services_active(block, checkpoint="post_upgrade",
                                           exec_fn=exec_fn))
    results.extend(_assert_commands(block, checkpoint="post_upgrade",
                                    exec_fn=exec_fn))
    return results


# ---------------------------------------------------------------------------
# Driver + verdict
# ---------------------------------------------------------------------------


def enabled_checks(manifest: Manifest) -> list[str]:
    """The enabled check ids (``"all"`` expands to the fixed set minus
    ``checks.exclude``; a list is validated at manifest load)."""
    enabled = manifest.checks.enabled
    if enabled == "all":
        excluded = set(manifest.checks.exclude)
        return [check_id for check_id in CHECK_IDS
                if check_id not in excluded]
    return list(enabled)


def run_checks(
    manifest: Manifest,
    *,
    pre: dict[str, Any],
    post: dict[str, Any],
    run_state: dict[str, Any],
    audit: Any,
    upgradable: Any,
    holds: Any,
    main_log_text: str | None,
    exec_fn: ExecFn,
) -> tuple[list[CheckResult], list[AssertionResult]]:
    """Run all checks (disabled or excluded ones recorded as ``skipped``)
    and all declarative assertions; return ``(checks, assertions)`` in
    the fixed :data:`CHECK_IDS` order.

    ``run_state`` is the run's state.json content (phases, the health
    probe record, the flavour seed); ``audit`` the live ``dpkg --audit``
    command result; ``upgradable`` and ``holds`` the live
    ``apt list --upgradable`` / ``apt-mark showhold`` command results
    (each ``None`` when the exec raised); ``main_log_text`` the final
    attempt's archived main.log (``None`` when it was never archived).
    """
    assertions = evaluate_post_upgrade_assertions(
        manifest.assertions.post_upgrade, pre=pre, post=post,
        exec_fn=exec_fn)
    upgrade = run_state.get("upgrade") or {}
    attempt = int(upgrade.get("attempts_used") or 0)
    intended = logparse.intended_target(main_log_text or "") or None
    post_installed = compare.installed_packages(post)

    by_id = {
        "release_changed": check_release_changed(
            pre, post,
            intended=intended,
            expected_target=manifest.assertions.expected_target,
            strict=manifest.assertions.strict,
        ),
        "sources_rewritten": check_sources_rewritten(pre, post),
        "packages_clean": check_packages_clean(audit, post),
        "packages_upgraded": check_packages_upgraded(upgradable, holds),
        "reboots_ok": check_reboots(run_state.get("phases")),
        "health_probe": check_health_probe(run_state.get("health_probe")),
        "upgrade_log_clean": check_upgrade_log(main_log_text, attempt),
        "assertions_pass": check_assertions(assertions),
        "flavor_seed_preserved": check_flavor_seed(
            run_state.get("flavor"), run_state.get("flavor_seed"),
            post_installed,
        ),
    }
    enabled = set(enabled_checks(manifest))
    # ``checks.exclude`` (only ever set alongside ``enabled: all``)
    # reads as excluded; a check merely absent from an explicit
    # ``enabled`` list keeps the not-enabled wording.
    excluded = (set(manifest.checks.exclude)
                if manifest.checks.enabled == "all" else set())
    checks = [
        by_id[check_id] if check_id in enabled else
        CheckResult(check_id, STATUS_SKIPPED,
                    "excluded (checks.exclude)"
                    if check_id in excluded
                    else "not enabled (checks.enabled)")
        for check_id in CHECK_IDS
    ]
    return checks, assertions


def _entry_status(entry: Any) -> str:
    """The entry's status, defaulting to ``fail`` when it is missing or
    not one of the known statuses (increment 7 review: a corrupted check
    record must fail loudly, never slip through as non-fail)."""
    if isinstance(entry, dict):
        status = entry.get("status")
    else:
        status = getattr(entry, "status", None)
    status = str(status or "")
    if status in (STATUS_PASS, STATUS_FAIL, STATUS_WARN, STATUS_SKIPPED):
        return status
    return STATUS_FAIL


def verdict_from(checks: list[Any], assertions: list[Any]) -> str:
    """:data:`VERDICT_PASS` when no check and no assertion failed.

    Accepts :class:`CheckResult`/:class:`AssertionResult` objects or the
    plain dicts recorded in the run state (the verdict phase re-reads
    them from state.json). ``warn`` and ``skipped`` entries are
    acceptable; an entry whose status is missing or unknown counts as
    ``fail`` (a corrupted record fails loudly). The ``no_upgrade``/
    ``aborted`` verdicts are decided earlier (the upgrade phase / the
    executor) and never here.
    """
    for entry in list(checks) + list(assertions):
        if _entry_status(entry) == STATUS_FAIL:
            return "fail"
    return "pass"
