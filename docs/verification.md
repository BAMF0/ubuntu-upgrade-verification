# Verification: checks, assertions and verdicts

After the post-upgrade reboot emulation, the pipeline runs a health probe,
collects the post-upgrade state, and evaluates the eight fixed checks plus
the manifest's declarative assertions. A failing check or assertion does
**not** fail a phase — the verdict phase combines the recorded results, so
one run reports everything that was wrong, not just the first thing.

## The health probe

First, the probe confirms the instance is `Running`, that a shell is
reachable and that systemd came up — pragmatically: it polls
`systemctl is-system-running` every ~2 s, bounded by `timeouts.probe`, until
the system state is `running` **or** `degraded` (a failed non-essential unit
is normal in containers — snapd is unreliable there — so `degraded` does not
over-assert a failure). The observed state is recorded as the
`health_probe` check's input.

## The eight fixed checks

The fixed ids (selectable via `checks.enabled`, in this order):

1. **`release_changed`** — the release changed from the base to the target
   the upgrader intended (the `Upgrading from X to Y` marker of the final
   attempt's archived `main.log`); a missing pre-upgrade codename downgrades
   to a warning ("cannot confirm the release changed") rather than claiming
   success; `assertions.expected_target` is enforced when
   `assertions.strict` is set, otherwise a mismatch only downgrades the
   check to a warning.
2. **`sources_rewritten`** — the post-upgrade apt sources reference the
   resulting codename and no longer the base codename.
3. **`packages_clean`** — `dpkg --audit` is empty and no package is stuck
   unpacked/half-configured/half-installed.
4. **`reboots_ok`** — both stop/start reboot emulations completed.
5. **`health_probe`** — the post-reboot health probe passed.
6. **`upgrade_log_clean`** — no ERROR/CRITICAL lines in the final attempt's
   archived `main.log`.
7. **`assertions_pass`** — every declarative assertion passed.
8. **`flavor_seed_preserved`** — the flavour's seed metapackage is still
   installed (implicit whenever `flavor` is set).

Disabled checks (`checks.enabled`) are recorded as `skipped` and never fail
the run.

The [`report`](commands.md#report) verb renders each of these checks with
its status, a fixed plain-language gloss (the module's `CHECK_GLOSSES`
mapping — one sentence per check id, the same source the tool's own
reference documentation keeps) and the run-specific detail recorded in
`result.json`, so a reader without tool knowledge can follow a run's
verification. Checks the run never evaluated render as `not evaluated`
with the phase that failed.

## Declarative assertions

Each assertion is reported individually with a pass/fail/skipped status
and a concrete detail:

- **`packages_present` / `packages_absent`** (one entry per package) —
  checked against the post-upgrade dpkg state; a held package counts as
  installed.
- **`essential_preserved`** — no `Essential: yes` and no explicitly
  installed package was removed; opt out with `essential_preserved: false`
  (recorded as `skipped`).
- **`services_active`** (one entry per service) — one live
  `systemctl is-active` per service inside the upgraded instance.
- **`commands`** (one entry per command) — one live `sh -c` per entry:
  `run` is required, `expect_rc` defaults to `0`, and
  `expect_stdout_contains` is optional. A command that cannot run at all
  fails its assertion, so the verdict stays meaningful even when the
  instance flakes mid-checks.

### `expected_target`: warn vs strict

`expected_target` names the codename you expect the upgrade to reach (e.g.
`resolute`). It is evaluated inside the `release_changed` check:

- match → the check **passes** (and says so);
- mismatch with `assertions.strict: true` (default `false`) → the check
  **fails**, failing the run;
- mismatch without `strict` → the check only **warns**: the verdict stays
  `pass`, but the summary and `result.json` carry the warning.

Use warn mode while a release is still moving (the upgrader decides the
target, not the manifest); flip to `strict` when the target is frozen and a
surprise should be a hard failure.

## Verdicts

The verdict phase combines the recorded checks and assertions:

- **`pass`** — every enabled check and every declarative assertion passed
  (`warn` and `skipped` entries are acceptable); exit code 0.
- **`fail`** — a check or assertion failed, or a phase failed (error,
  timeout, instance death); the summary names the failing entries; exit
  code 1.
- **`no_upgrade`** — the subject reported there is nothing to upgrade
  (the published/proposed `-c` preflight found no new release);
  environmental, not a failure; exit code 0.
- **`stopped`** — a stop was requested out of band: the `stop` verb from
  another terminal, or Ctrl-C in `run`. The run is a *normal finished
  run* — the phase in flight is failed with a clear error (`interrupted
  by the user (Ctrl-C)` for Ctrl-C), the remaining phases are skipped,
  an interrupted upgrade attempt still archives its logs, and
  `state.json`/`events.jsonl`/`result.json` are coherent — but it is
  never read as a pass: the exit code is 1. The `verdict_reason` lands
  at the head of `result.json`'s `errors`, so the summary explains the
  stop.
- **`aborted`** — a defensive verdict for a run stopped at a phase with no
  behaviour registered; with the pipeline complete it should not occur — a
  phase failure is `fail`.

A corrupted check record (a missing or unknown status in the run state)
counts as `fail`, never as a silent pass.

## `result.json` and the summary

Every finished run — `pass`, `fail`, `no_upgrade`, `stopped`, even an
early phase failure — writes `result.json` into its run directory and
prints the human-readable summary. The result carries the environment metadata (LXD
version, project/pool/instance, architecture, image string/server/alias —
the provenance to cite), the `base`/`target` releases, the upgrader command
record, the attempt count, and every check and assertion with its status and
detail. See [commands.md](commands.md#run-artifacts) for the full field
list and the run directory layout.

The [`report`](commands.md#report) verb renders the same records (plus
`state.json` and the archived `manifest.yaml`) as a self-contained
Markdown document for a ticket or an attached file.
