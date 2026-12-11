# upgrade-verify

`upgrade-verify` is a standalone, YAML-manifest-driven CLI tool that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXC container,
isolated in its own LXD project. It prints a human-readable summary, writes a
JSON result, shows a real-time checklist, and supports restoring/comparing
pre/post states of the upgraded container.

> **Status: increment 7 (pipeline complete).** The CLI parses all
> verbs/flags, the tool configuration resolves pool/socket/project,
> and `run --dry-run` loads, validates and prints a fully resolved
> plan. The LXD wrapper (`upgrade_verify.lxd`) bootstraps the tool
> project and probes snapshot capability, and `clean` tears the
> project down (scaffolding scope: the project's instances, then the
> project; `--force` force-deletes it). A real `run` bootstraps LXD,
> provisions the container and executes the fixed 14-phase pipeline
> with full run state (`state.json` + `events.jsonl` +
> `result.json` in `runs/<base>-<kind>-<timestamp>/`), streaming a
> live checklist: provisioning, hooks (all three phases),
> preconditions (flavour seed, deb822 sources with effective-set
> read-back, packages), the unattended baseline (apt update + apt
> full-upgrade), the stop/start reboot emulations, pre/post-upgrade
> snapshots with pre/post state collection, the upgrade itself
> (detached runner + poll loop, per-attempt log archiving, retries
> from the pre-upgrade snapshot, upgrade sub-steps from the upgrader's
> `main.log`, and the `do-release-upgrade -c` no-op preflight that
> ends a run cleanly with verdict `no_upgrade`, exit 0), the health
> probe, the checks + declarative assertions, and the verdict phase.
> A finished run prints a human-readable summary and writes
> `result.json` (schema per the technical proposal §5); `compare`
> diffs a run's collected pre/post states (`--json` for the
> machine-readable form). `status`/`status --watch` render a run's
> checklist from its state/events, appending the summary for finished
> runs. `restore` is not implemented yet — it exits with code 2 and a
> "not implemented" message (increment 8).

## Install (development)

```
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

## Usage

```
.venv/bin/upgrade-verify --help
```

Verbs: `run`, `status`, `restore`, `compare`, `clean`. Global flags: `--dir`,
`--manifest`, `--pool` (accepted before or after the verb; a value given after
the verb wins). `run` additionally accepts `--dry-run`, `--project` (overrides
`lxd.project`) and `--arg` (repeatable; appended verbatim to the upgrader
command — use `--arg=VALUE` for values starting with `-`). `status` accepts
`--watch` and an optional `RUN` argument, `compare` accepts `--json` and an
optional `RUN` argument (run id / directory name; defaults to the newest run
in the testing directory).

Exit codes: `0` pass, `1` fail, `2` tool/usage error.

### Dry run

`run --dry-run` reads `upgrade-test.yaml` from the testing directory
(`--dir`, default: current directory; or point `--manifest` at a file),
validates it fail-fast and prints the resolved plan — manifest values,
LXD project/pool, upgrader argv/env, derived From/To for
`upgrader: local`, and the ordered phases — without touching LXD:

```
.venv/bin/upgrade-verify run --dry-run --dir path/to/testing-dir
```

An invalid manifest exits 2 with one path-precise error per problem, e.g.
`upgrade.kind: 'devel' is invalid with upgrader 'proposed'`.

Manifest reference: see the schema in the technical proposal (§7). Notable
v1 decisions: no `frontend` field (the tool always runs
`DistUpgradeViewNonInteractive`), no storage field in `lxd` (the pool is
tool config), and `timeouts` are duration strings (`30m`, `4h`).

### Run

`run` executes the fixed 14-phase pipeline for real: it connects to LXD,
resolves the storage pool, ensures the tool project, verifies snapshot
capability, then provisions the container and walks the phases, streaming a
live checklist:

```
.venv/bin/upgrade-verify run --dir path/to/testing-dir
[▶]  1/14  provision container (image: ubuntu:24.04)  running 2.1s
  · creating container 'uv-…' from 'ubuntu:24.04' on pool 'workshop'
[✓]  1/14  provision container (image: ubuntu:24.04)  done 9.8s
[✓]  2/14  after_provision hooks (1 command)  done 0.4s
[▶]  3/14  preconditions (flavour seed, sources, packages)  running 1.2s
  · sources: effective pockets ['release', 'security', 'updates'], …
[✓]  8/14  upgrade (attempts: 1)  done 3m12s
        - release-upgrader started
        - upgrading from noble to resolute
        - rewriting apt sources
        - calculating changes
        - installing upgrades (commit returned True)
        - upgrade process exited with code 0
[✓] 12/14  health probe  done 6.4s
[✓] 13/14  checks + assertions  done 4.1s
[✓] 14/14  verdict (result.json + summary)  done 0.1s

== upgrade-verify summary — run noble-lts-2026-12-11T09-42-11 ==
verdict: pass
…
```

Every phase transition is appended to the run's `events.jsonl` and
atomically written to its `state.json`, so any other process can follow
the run live. When the pipeline finishes, `run` prints the
human-readable summary (verdict, the base→target releases, the
upgrader's exit code and attempt count, the failing checks/assertions
if any, and the artifact paths) and writes `result.json` — uniformly,
so an early phase failure or the `no_upgrade` clean stop still produce
both. The verdict is `pass` only when every enabled check and every
declarative assertion passed; a `warn` (an `expected_target` mismatch
without `assertions.strict`) does not fail the run.

One special verdict exits 0: when the subject reports there is nothing
to upgrade (`do-release-upgrade -c` for the published/proposed subject),
the run stops cleanly with verdict `no_upgrade` — environmental, not a
failure.

Each run owns a directory `<testing-dir>/runs/<base>-<kind>-<timestamp>/`
(base derived from the image, e.g. `noble`; kind from the manifest, or
the upgrader for `local` runs) containing:

- `state.json` — run id, manifest path/sha256, project/pool/instance,
  start/finish times, per-phase `{id, status, started_at, finished_at,
  duration, error}` and the verdict; atomically replaced on every
  transition. The preconditions phase also records the flavour seed
  (`flavor_seed`) and the sources record (`sources`: the requested
  changes and the effective pocket/component set read back from the
  container); the snapshot phases record `snapshots.pre`/`snapshots.post`
  (name + creation time — the `restore`/`compare` references); the
  upgrade phase records `upgrade` (argv/cwd/env, the no-op-detection
  mode, `attempts_used`, `retried`, `exit_code` and one entry per
  attempt: `n`, `outcome`, `exit_code`, `error`, `duration`, `logs`);
  the health probe records `health_probe` (systemd system state) and
  the checks phase records `checks`/`assertions` (one entry per check
  and per assertion, with status and detail);
- `events.jsonl` — append-only event log (`phase` transitions, `log`
  progress lines, `substep` lines for the upgrade's sub-steps parsed
  from the upgrader's `main.log`, and the final `run` event carrying
  the verdict);
- `result.json` — the verification result (written when the run
  finishes): `schema_version`, run id, timestamps, environment
  metadata (LXD version, project/pool, the architecture actually used,
  the image string), `base`/`target` (release + codename), the
  `upgrader` command record, `upgrades` (attempts, retried), the
  individually reported `checks` and `assertions`, `verdict`,
  `errors`, `snapshots` and the `artifacts` paths;
- `states/pre.json` / `states/post.json` — the collected container
  states around the upgrade (parsed `/etc/os-release`, every apt
  sources file, the dpkg package set with status abbreviations, the
  `Essential: yes` and the explicitly-installed packages) — the
  checks' and `compare`'s input;
- `logs/` — captured command output per phase: `baseline.log`
  (apt update + full-upgrade), `flavour.log`, `packages.log`,
  `sources.log` (PPA additions), `sources.before.txt` /
  `sources.after.txt` (snapshots of the container's deb822 sources
  file around the change), `reboot.log`, one
  `hooks/<phase>.<n>.log` per hook command, and — one directory per
  upgrade attempt, the final attempt included —
  `attempt-N/{rc, preflight.log, main.log, apt.log, apt-term.log,
  uv-stdout.log}` (plus `dpkg-progress.log` when the upgrader wrote
  those): `rc` is the detached runner's recorded exit code (or
  `unknown (…)` with the reason when it was unrecoverable), and the
  log files are pulled from the container's root fs — which survives
  container stops, so a dead attempt's evidence is still archived.

The provisioned container gets a unique per-run instance name (recorded
in `state.json`), is created in the tool project on the resolved pool,
and its base codename is read from the container's `/etc/os-release`
and recorded in the run state.

The preconditions phase then applies, in order: the flavour's seed
metapackage (when `flavor` is set; short ids like `kubuntu` map to
their `-desktop` seed, and an unknown id is used as the package name
verbatim), the `sources` block against the container's deb822
`/etc/apt/sources.list.d/ubuntu.sources` (additive pocket/component
toggles, PPAs via `add-apt-repository`, an apt proxy snippet and the
authoritative `replace` mode; the file is snapshotted to
`logs/sources.before.txt` / `sources.after.txt`, and the effective
pocket/component set is read back into the run state), and finally the
`packages` block (unattended `apt-get install`/`remove` and
`apt-mark hold`). The baseline phase follows with `apt-get update` and
an unattended `apt-get -y full-upgrade`, and the reboot emulation
stops and starts the container — clearing `/run` (tmpfs), which is
what satisfies do-release-upgrade's reboot-required guard.

### The upgrade phase

The upgrade phase takes a stateless `pre-upgrade` snapshot first (the
pipeline phase before it runs the `after_baseline` hooks) and a
`post-upgrade` snapshot after the subject exits. The subject itself
runs *detached* inside the container — `nohup sh -c '…' &` with the
exit code recorded in `/run/uv-upgrade.rc` and stdout redirected to
`/var/log/dist-upgrade/uv-stdout.log` (root fs: pullable even after a
container stop) — and a poll loop (~2 s ticks, bounded by
`timeouts.upgrade` per attempt) watches for the rc file, tails
`/var/log/dist-upgrade/main.log` incrementally for the live sub-step
checklist, checks container liveness, and aborts immediately when the
container stops or restarts mid-attempt (the rc file lives on tmpfs,
so its loss means the code is unrecoverable). Every attempt — the
final one included — archives its evidence to `logs/attempt-N/`, and a
retry (`retries: N`) restores the `pre-upgrade` snapshot *after*
archiving, then re-runs the subject. `timeouts.upgrade` bounds each
attempt, so the worst case is `(1 + retries) × timeouts.upgrade`.

No-op detection is subject-specific: the published/proposed subject is
preflighted with `do-release-upgrade -c` (mirroring its own `-d`/`-p`
channel), and a NO_RELEASE_AVAILABLE exit stops the run cleanly with
verdict `no_upgrade` and exit code 0; the local subject has no runtime
preflight — its no-op case is excluded at manifest load via the
`Sources:From` validation, which the run state records under
`upgrade.no_op_detection`.

### Health probe, checks, assertions and verdict

After the post-upgrade reboot emulation, the health probe confirms the
container is `Running`, that a shell is reachable and that systemd
came up — pragmatically: it polls `systemctl is-system-running` (one
exec also proves the shell) every ~2 s, bounded by `timeouts.probe`,
until the system state is `running` or `degraded` (a failed
non-essential unit is normal in containers — the spec notes snapd is
unreliable there — so `degraded` does not over-assert a failure). The
observed state is recorded in the run state and surfaces in the
`health_probe` check.

The checks phase first collects the post-upgrade state
(`states/post.json` — the pre-upgrade one was collected around the
pre-upgrade snapshot), then evaluates the eight fixed checks
(`checks.enabled` accepts `all` or a list of these ids; disabled ones
are recorded as `skipped`):

1. `release_changed` — the release changed from the base to the target
   the upgrader intended (the `Upgrading from X to Y` marker of the
   final attempt's archived `main.log`); `assertions.expected_target`
   is enforced when `assertions.strict` is set, otherwise a mismatch
   only downgrades the check to a warning;
2. `sources_rewritten` — the post-upgrade apt sources reference the
   resulting codename and no longer the base codename;
3. `packages_clean` — `dpkg --audit` is empty and no package is stuck
   unpacked/half-configured/half-installed;
4. `reboots_ok` — both stop/start reboot emulations completed;
5. `health_probe` — the post-reboot health probe passed;
6. `upgrade_log_clean` — no ERROR/CRITICAL lines in the final
   attempt's archived `main.log`;
7. `assertions_pass` — every declarative assertion passed;
8. `flavor_seed_preserved` — the flavour's seed metapackage is still
   installed (implicit whenever `flavor` is set).

The declarative assertions are evaluated and reported individually:
`packages_present`/`packages_absent` (one entry per package, against
the post-upgrade dpkg state — a held package counts as installed),
`essential_preserved` (no `Essential: yes` and no explicitly-installed
package removed by the upgrade; opt out with
`essential_preserved: false`), `services_active` (one live
`systemctl is-active` per service) and `commands` (one live `sh -c`
per command, exit code plus optional `expect_stdout_contains`).

A failing check or assertion does not fail a phase — the verdict phase
combines the recorded results: `pass` only when nothing failed
(warn/skipped are acceptable), `fail` otherwise, with the
`no_upgrade`/`aborted` verdicts decided earlier by the upgrade phase /
the executor. The exit codes follow the verdict: 0 for `pass` and
`no_upgrade`, 1 for `fail`, 2 for tool/usage errors.

### Compare

`compare` diffs a run's collected pre/post states — the os-release
field changes, the apt sources change (with the codenames each side
references) and the installed-package set added/removed/upgraded — and
exits 0 whether or not anything changed (a diff is a result, not a
failure):

```
.venv/bin/upgrade-verify compare --dir path/to/testing-dir
.venv/bin/upgrade-verify compare --dir … noble-lts-2026-12-11T09-42-11 --json
```

It defaults to the newest run and accepts a `RUN` argument (exact
directory name or unambiguous prefix), like `status`.

### Status

`status` renders a run's checklist (phases, timings, errors, verdict)
from its `state.json`/`events.jsonl`; a finished run with a
`result.json` also gets the human-readable summary appended (the same
block `run` prints at the end). It defaults to the newest run and
accepts a `RUN` argument (exact directory name or unambiguous prefix):

```
.venv/bin/upgrade-verify status --dir path/to/testing-dir
.venv/bin/upgrade-verify status --dir … noble-lts-2026-12-11T09-45-12
```

`status --watch` re-renders the checklist every second until the run
finishes (clearing the screen on a TTY) — usable from a second terminal
while `run` is executing, since the state file is replaced atomically
and the event log is append-only.

### Clean

`clean` removes the tool's LXD project: it resolves the project from the
testing directory's manifest (`lxd.project`; a missing manifest falls back
to the default project name `upgrade-verifications`), lists the pool it
resolved and the instances it found, deletes the instances (stopping them
first) and then the now-empty project. It is idempotent — when the
project is absent it reports "nothing to clean" and exits 0:

```
.venv/bin/upgrade-verify clean --dir path/to/testing-dir
```

`clean --force` skips the per-instance deletion and issues a raw
`?force=1` project deletion (like `lxc project delete -f`): the project
and everything in it are removed in one step. Run-scoped cleaning
(`runs/` directories, `--all`) arrives with a later increment.

## LXD project bootstrap and snapshot-capability probe

All LXD operations run in a dedicated, tool-managed project
(`lxd.project`, default `upgrade-verifications`). On first use the tool
creates it with `features.images=false` (shared global image cache),
`features.networks=false` (host `lxdbr0`) and `features.profiles=true`,
then configures the project's otherwise-empty `default` profile: `root`
disk on the resolved storage pool and `eth0` on the host bridge used by
the default project's default profile.

Whether a pool can snapshot/restore is decided **empirically** (no driver
denylist): at bootstrap the tool creates a tiny scratch instance on the
pool (an *empty* instance — no image download), snapshots it, restores
it and deletes it. The result is cached per (LXD version, pool) in
`~/.config/upgrade-verify/state.json` and re-checked from the cache
before every run. When the probe fails, the tool fails clearly with an
actionable remediation, e.g.:

```
upgrade-verify: storage pool 'default' (driver 'dir') cannot
snapshot/restore: LXDAPIException: snapshots not supported
Fix: point the tool at a snapshot-capable pool, e.g.
  upgrade-verify run --pool workshop
or persist it:  echo 'pool = "workshop"' >> ~/.config/upgrade-verify/config.toml
Available pools: default(dir), workshop(zfs)
```

(On this host both pools pass the probe on LXD 6.10.3; zfs
`workshop` is faster.)

## Tests

```
.venv/bin/pytest -q            # unit tests (no LXD; smoke deselected)
.venv/bin/pytest -m smoke -q   # real-LXD smoke test (needs lxd group)
```

Unit tests are hermetic — the LXD wrapper is tested against a fake pylxd
client (`tests/fake_lxd.py`), the deb822 sources engine against a
verbatim copy of the stock image's `ubuntu.sources`, the `main.log`
parser against captured fixture logs, and the run pipeline/status/
compare against fake clients and fabricated run directories. The
`smoke`-marked tests hit real LXD: one bootstraps a *unique temporary*
project (never the default `upgrade-verifications` project, never the
user's other projects), points the tool state at a temp directory,
asserts the capability probe passes on the zfs pool, runs `clean`
end-to-end and verifies the host is exactly as it found it; the others
provision real ubuntu:24.04 containers and walk the FULL pipeline —
one streams the live checklist via a separate `status --watch`
process, one exercises the preconditions/baseline/reboot phases (a
no-op hook, a disabled apt pocket with effective-set read-back,
package install+hold, the unattended baseline), one drives the
upgrade phase's hardened paths (a FORCED per-attempt timeout, then a
RETRY from the pre-upgrade snapshot), and one drives a failing
declarative assertion to a `fail` verdict and diffs the run's
collected pre/post states with `compare`. The smoke runs install a
STUB upgrader into the container (via an `after_baseline` hook) so no
real release upgrade happens — the stub writes the upgrader's real
`main.log` marker lines and emulates the release change's observable
effects (rewriting `/etc/os-release` and the apt suites to the
26.04/resolute identity) so the checks verify something real. A REAL
upgrade smoke is a separate opt-in script, not part of the smoke
suite:

```
.venv/bin/python tests/real_upgrade_smoke.py   # real do-release-upgrade
```

All smoke tests are self-cleaning even on failure and leave the host
exactly as found.

## Configuration

- Tool config/state lives in `~/.config/upgrade-verify/` — `config.toml`
  (hand-edited pool setting) and `state.json` (probe cache);
  `XDG_CONFIG_HOME` is honoured.
- LXD storage-pool resolution order:
  `--pool` flag > `UPV_POOL` env var > `pool` key in `config.toml` > host
  default (the root-disk pool of the default project's default profile,
  queried via LXD; used when nothing else is configured).
- LXD socket autodetect: prefer `/var/snap/lxd/common/lxd/unix.socket` (snap)
  when it exists, else `/var/lib/lxd/unix.socket` (deb).
- All LXD operations run in the project from the manifest's `lxd.project`
  (default `upgrade-verifications`).

Example `~/.config/upgrade-verify/config.toml`:

```toml
pool = "workshop"
```

Requirements: Python 3.11+, an LXD host reachable via its unix socket, and
membership of the `lxd` group (no root needed).
