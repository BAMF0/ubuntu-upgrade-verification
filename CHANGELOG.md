# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); the project versions
with [SemVer](https://semver.org/spec/v2.0.0.html).

## Unreleased

## 1.0.0 — 2026-12-15

First stable release: a standalone, YAML-manifest-driven CLI that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXD container or
virtual machine, isolated in its own LXD project.

- **Manifest and validation** — a run is described by `upgrade-test.yaml` in
  the testing directory: image, upgrade subject, flavour, apt sources,
  packages, hooks, checks, assertions, timeouts and retries. Validation is
  fail-fast and path-precise (JSON-pointer-style issue paths, dedicated hints
  for removed fields such as `frontend`), and nothing is provisioned until
  the document is fully valid. `run --dry-run` prints the resolved plan
  without touching LXD; `init` scaffolds a new manifest without touching it
  either — interactive prompts, flags or `--yes` defaults (per field, flags
  win over `--yes` over prompts over non-TTY defaults), the candidate
  validated with the real manifest validator before anything is written
  (invalid custom entries re-prompt; bad flag values exit 2 with the
  path-precise error), lean output or, with `--annotated`, the full
  commented template. The `sources` vocabulary is effective-set lists:
  `sources.pockets` and `sources.components` each name the complete set the
  instance must have — the transform adds missing suites/components and
  removes extra ones, and a stanza left without suites disappears; an
  omitted field keeps the image's set, and a present list must be non-empty
  and free of duplicates. A set `flavor` lands verbatim as a segment of the
  run directory's name (`noble-lts-ubuntu-server-2026-12-11T09-42-11`); the
  id must be safe in a path segment (a leading letter or digit, then
  letters, digits, `.`, `_` or `-`) — anything else is rejected at manifest
  load with a path-precise error; the value is not sanitized.
- **LXD wrapper and bootstrap** — all LXD access goes through one wrapper
  module, which contains the pylxd quirks. The wrapper autodetects the LXD
  socket (snap or deb install) and bootstraps a dedicated tool project
  with `features.images=false`, `features.networks=false`,
  `features.profiles=true` and a default profile (root disk on the
  resolved pool, eth0 on the host bridge). Snapshot capability is probed
  empirically (empty scratch instance → snapshot → restore → delete). The
  result is cached per (LXD version, pool) with a separate `|vm` variant
  for virtual-machine runs, and the probe is re-checked before every run.
- **Fixed 16-phase pipeline** — provision → flavour seed → `after_provision`
  hooks → preconditions (deb822 sources, packages) → baseline (apt update +
  unattended full-upgrade) → reboot emulation → `after_baseline` hooks →
  pre-upgrade snapshot (with pre-state collection) → pre-upgrade assertions
  → upgrade → post-upgrade snapshot → `after_upgrade` hooks → reboot
  emulation → health probe → checks + assertions → verdict. Every phase has
  a timeout except the flavour seed install, which is its own phase
  immediately after `provision`: it runs unattended (no prompt can block a
  large seed such as `ubuntu-desktop`), streams its apt progress like the
  baseline does, and is interrupted mid-install by Ctrl-C or `stop`. Every
  transition is persisted atomically (`state.json`) and appended
  (`events.jsonl`), so runs can be followed live from another process.
  After a successful seed install the instance is published as a local LXD
  image — the seeded-image cache — keyed by `(base image fingerprint,
  flavour, instance type)`, so a later run with the same base image, flavour
  and instance type provisions from it and skips the install (a
  `ubuntu-desktop` seed is a 30+ minute install; the cache turns the repeat
  into a copy-on-write clone); the hit or miss is recorded under
  `flavour_cache`.
- **Upgrade subjects** — `published` (`do-release-upgrade`), `proposed`
  (`do-release-upgrade -p`) and `local` (an `ubuntu-release-upgrader`
  checkout tarred, pushed into the instance as `/subject` and run from its
  own `DistUpgrade.cfg`-decided target; no-op runs are rejected at manifest
  load via the `Sources:From` check). The subject runs detached with a
  hardened poll loop, per-attempt log archiving, and retries that restore
  the pre-upgrade snapshot; the published/proposed no-op preflight
  (`do-release-upgrade -c`) stops the run cleanly with verdict
  `no_upgrade`. Every run records the identity of the upgrade subject it
  tested: for `published`/`proposed`, the installed `do-release-upgrade`
  package version + channel; for `local`, the checkout's git repo URL,
  commit, branch and dirty flag (when it is a git repository) plus a
  deterministic sha256 content digest of the delivered payload. A dirty
  checkout's `git diff` is stored as `subject/local.diff` in the run
  directory, so the exact tested tree is reconstructible; capture is
  best-effort and read-only, and never fails the run.
- **Checks, assertions, verdict and result** — eight fixed checks
  (`release_changed`, `sources_rewritten`, `packages_clean`, `reboots_ok`,
  `health_probe`, `upgrade_log_clean`, `assertions_pass`,
  `flavor_seed_preserved`) plus declarative assertions in two checkpoints,
  `assertions.pre_upgrade` and `assertions.post_upgrade` (`expected_target`
  with warn/strict semantics, `packages_present`, `packages_absent`,
  `essential_preserved`, `services_active`, `commands`), each reported
  individually with checkpoint-prefixed ids. A failing check or
  post-upgrade assertion does not fail its phase — the verdict phase
  combines the recorded results, so one run reports everything that was
  wrong. The pre-upgrade checkpoint is different: the
  `pre_upgrade_assertions` phase (after the pre-upgrade snapshot, before
  the upgrade) evaluates every entry first, and if any failed the run ends
  with verdict `fail` before the upgrade — the container, the snapshots
  and all artifacts are kept for inspection, so a mis-provisioned container
  fails fast instead of wasting the upgrade (lists inside `pre_upgrade`
  must be non-empty when present; omit the field to assert nothing). Five
  verdicts — `pass`, `fail`, `no_upgrade`, `stopped`, `aborted` — with exit
  codes 0/1/0/1/1 and tool or usage errors at 2; `stopped` is a stop
  requested out of band (`stop` from another terminal, or Ctrl-C) — a
  normal finished run that keeps the container, the snapshots and the
  artifacts, but never a pass. A finished run always writes `result.json`
  — which carries the tool version — and prints a human-readable summary;
  the manifest is archived verbatim as `manifest.yaml` in the run directory
  at run start (from the exact bytes hashed into `state.json`, before the
  first state write, so even an early-aborted run has it), and
  `state.json` records the run's own CLI invocation — every flag and value
  as given, global flags before or after the verb included. `report`
  renders a finished run as a self-contained Markdown document for a ticket
  or an attached file — the verdict in words, Tested/Run/Subject lines, a
  Setup section (flavour with its seeded-image cache provenance, packages,
  hooks and the effective apt sources read back from the instance), all
  eight fixed checks with a plain-language gloss each, every declared
  assertion, a Failures section when something failed, and a Reproduce
  section with the recorded CLI invocation and the archived manifest;
  read-only, deterministic, any verdict, with `--output FILE` writing to a
  file instead of stdout.
- **Live checklist and status** — `run` streams a per-phase checklist with
  the upgrade's sub-steps parsed live from the upgrader's `main.log`;
  `status` renders any run's checklist from its state and `status --watch`
  re-renders it every second until the run finishes. The long waits report
  movement as nested sub-step lines: the provision image fetch and the
  flavour/baseline apt output stream as progress sub-steps (an optional
  `"progress": true` key on their `substep` events in `events.jsonl`), and
  during the upgrade the poll loop tails `/var/log/dist-upgrade/apt-term.log`
  alongside `main.log`, emitting throttled progress sub-steps for
  meaningful install lines (`Unpacking`, `Setting up`, `Preparing to
  unpack`, `Processing triggers`, `Selecting previously …`,
  `dpkg:`/`dpkg-deb:`) — at most one per ~2 s poll tick, the most recent
  line — plus a heartbeat sub-step (`still working — no new log output
  for Ns`) when neither log produces a sub-step for ~30 s (the pty log may
  be absent or not written live), closing the multi-minute dark window
  while `cache.commit()` runs. On a terminal each progress line rewrites
  the previous one in place instead of appending a new line (a long
  upgrade can no longer overrun the checklist) and `status` collapses a
  phase's progress sub-steps to the latest one; piped (non-terminal) output
  keeps one line per event, and the upgrade's milestone sub-steps
  (`started`, `frontend`, `calculate`, `commit`, …) still render as a full
  list. The line of the phase currently running shows `elapsed / budget`
  (e.g. `running 3m12s / 4h`), the budget being the phase's real timeout:
  `timeouts.upgrade` per attempt for the upgrade phase, `timeouts.probe`
  for the health probe, the pipeline default for every other phase, and
  none for the flavour phase, whose line shows the elapsed time alone.
  Every phase's budget is recorded in `state.json` at run start, so
  `status`/`status --watch` render the same figure; a finished phase shows
  only its duration.
- **Restore, compare and clean** — `restore {pre,post}` switches a finished
  run's instance between its recorded snapshots (non-destructive to the
  run's artifacts; `--remove-newer-snapshots` for copy-on-write pools),
  `compare` diffs the collected pre/post states (`--json` for machines),
  and `clean` tears down — run-scoped by default (the project is deleted
  once empty), `--all` for the whole project, `--force` for a raw
  force-delete, `--dry-run` to list only; all idempotent. The cached
  seeded images live in the LXD image store the tool project shares, so
  they survive project teardown and every form of `clean` keeps them;
  `--cache` is the explicit opt-in that removes them.
- **Virtual-machine support** — `lxd.type: vm` provisions a real Ubuntu VM
  (kernel, initramfs, systemd, cloud-init) with fixed 20 GiB root disk and
  4 GiB memory, agent and cloud-init waits, stop→restore→start snapshot
  restores, and best-effort post-mortem log archiving from a dead VM.
- **Documentation** — a lean README plus a full documentation set under
  `docs/` (configuration, commands, verification, instances,
  troubleshooting), guarded by the test suite: every documented manifest
  example is run through the real validator. uv is the canonical workflow
  — dev dependencies live in a PEP 735 `[dependency-groups]` table with
  `uv.lock` committed, and docs use `uv sync` / `uv run pytest` for
  development and `uv tool install .` for installation.
