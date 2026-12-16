# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); the project versions
with [SemVer](https://semver.org/spec/v2.0.0.html).

## Unreleased

- **Added** — a ninth fixed check, `packages_upgraded`, enabled by the
  default `checks.enabled: all`: the checks phase now also queries
  `apt list --upgradable` in the container after the upgrade and fails
  the run when any installed package still has a newer available
  candidate, subtracting the explicitly held packages
  (`apt-mark showhold`). The query is solver-independent — it compares
  installed and candidate versions from apt's cache without running the
  resolver — so it catches the scenario where the release upgrader
  reports success under `APT::Solver "3.0"` but leaves packages on
  their old versions: a run that previously passed with most packages
  unupgraded now fails, with a detail naming the count and a sample.
  Explicit `checks.enabled` lists are unaffected (the check only
  joins `all`), and `checks.exclude` opts out of it like any other
  check.
- **Added** — a `kind: devel` upgrade sets `Prompt=normal` in the
  instance's `/etc/update-manager/release-upgrades` automatically (the
  preconditions phase, before the pre-upgrade snapshot): an LTS base ships
  `Prompt=lts`, which makes `do-release-upgrade -d` refuse to offer the
  devel release — previously this needed a manual `sed` inside the
  instance. Uncommented `Prompt=` lines are rewritten in place, comments
  preserved byte-for-byte; a file with no uncommented `Prompt=` line gets
  `Prompt=normal` appended, and a missing file is created with a
  `[Default]` section. An already-`normal` policy is not written at all.
  The before/after contents are snapshotted to
  `logs/release-upgrades.before.txt` / `.after.txt` and the outcome
  recorded in `state.json` under `release_prompt`.
- **Added** — `checks.exclude` opts individual checks out of
  `checks.enabled: all` without enumerating the rest: a list of check ids
  subtracted from the fixed set, valid only alongside `enabled: all` (or an
  omitted `enabled`). A present list must be non-empty and name unique
  known ids; pairing it with an explicit `enabled` list, or excluding every
  check, is rejected — a run must still verify something. Excluded checks
  are recorded as `skipped` with an "excluded (checks.exclude)" reason, and
  `run --dry-run` renders the effective set (`all except [id, …]`).

## 1.0.0 — 2026-12-15

First stable release: a standalone, YAML-manifest-driven CLI that verifies
one Ubuntu release upgrade end-to-end in a disposable LXD container or VM,
isolated in its own LXD project.

- One `upgrade-test.yaml` per testing directory describes the run, validated
  fail-fast with path-precise errors before anything is provisioned.
- `run --dry-run` prints the resolved plan without touching LXD; `init`
  scaffolds a new manifest interactively, from `--yes` defaults or as a
  fully commented `--annotated` template.
- Three upgrade subjects: `published`, `proposed` and `local`. The first two
  run `do-release-upgrade`; `local` runs an `ubuntu-release-upgrader`
  checkout inside the instance.
- The pipeline is fixed at 16 phases, from provision to verdict. The
  flavour seed is phase 2, immediately after provision, and is the only
  phase without a timeout.
- A successful flavour seed install is published as a local LXD image,
  cached by base image fingerprint, flavour and instance type, so later
  runs with the same setup provision from it and skip the install.
- Eight fixed checks plus declarative assertions in two checkpoints, before
  and after the upgrade, each entry reported individually.
- A failed check or post-upgrade assertion does not stop the run: the
  verdict phase combines all results, so one run reports every problem.
- A failed pre-upgrade assertion instead ends the run with verdict `fail`
  before the upgrade, keeping the container, snapshots and artifacts.
- Five verdicts: `pass`, `fail`, `no_upgrade`, `stopped` and `aborted`, with
  exit codes 0/1/0/1/1; tool and usage errors exit 2.
- `run` streams a live per-phase checklist, with the upgrade's sub-steps
  parsed from the upgrader's log; `status` re-renders any run's checklist
  and `status --watch` refreshes it every second until the run finishes.
- `stop`, or Ctrl-C, ends an in-flight run at its next checkpoint with
  verdict `stopped`, which keeps the artifacts but never counts as a pass.
- `restore` switches a finished run's instance between its pre- and
  post-upgrade snapshots; `compare` diffs the recorded pre/post states.
- `clean` tears down instances and, once empty, the project, with `--all`
  and `--force` variants; the cached seeded images survive every form of
  `clean` until `--cache` is passed.
- `lxd.type: vm` provisions a real Ubuntu VM, with kernel, systemd and
  cloud-init boot, on a fixed 20 GiB root disk and 4 GiB of memory, when
  a container is not enough.
- Every finished run writes `result.json` and prints a summary; `report`
  renders a finished run as a self-contained Markdown document.
- A lean README plus a full documentation set under `docs/`: configuration,
  commands, verification, instances and troubleshooting. The test suite
  validates every documented manifest example.
