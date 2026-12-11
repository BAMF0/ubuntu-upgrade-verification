# upgrade-verify

`upgrade-verify` is a standalone, YAML-manifest-driven CLI tool that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXC container,
isolated in its own LXD project. It prints a human-readable summary, writes a
JSON result, shows a real-time checklist, and supports restoring/comparing
pre/post states of the upgraded container.

> **Status: increment 5.** The CLI parses all verbs/flags, the tool
> configuration resolves pool/socket/project, and `run --dry-run`
> loads, validates and prints a fully resolved plan. The LXD wrapper
> (`upgrade_verify.lxd`) bootstraps the tool project and probes snapshot
> capability, and `clean` tears the project down (scaffolding scope:
> the project's instances, then the project; `--force` force-deletes
> it). A real `run` bootstraps LXD, provisions the container, executes
> the fixed 14-phase pipeline with full run state
> (`state.json` + `events.jsonl` in `runs/<base>-<kind>-<timestamp>/`)
> and streams a live checklist; `status` / `status --watch` render a
> run's checklist from that state. Through the baseline reboot
> emulation the implemented phases are: provisioning, hooks (all three
> phases), preconditions (flavour seed, deb822 sources with
> effective-set read-back, packages), the unattended baseline
> (apt update + apt full-upgrade) and the stop/start reboot emulation.
> The pipeline stops cleanly at the first phase that is not
> implemented yet (verdict `aborted`, exit code 1) — snapshots,
> upgrade, checks and verdict land with later increments. `restore`
> and `compare` are not implemented yet — each exits with code 2 and a
> "not implemented" message.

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
`--watch` and an optional `RUN` argument (run id / directory name; defaults to
the newest run in the testing directory).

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
[✗]  7/14  snapshot pre-upgrade  failed
      └ phase not implemented yet — …
```

Every phase transition is appended to the run's `events.jsonl` and
atomically written to its `state.json`, so any other process can follow
the run live. Phases whose behaviour has not landed yet stop the run
cleanly: the phase is marked `failed` with a clearly temporary
"not implemented yet" error, the remaining phases are `skipped`, the
verdict is `aborted` and the exit code is 1 — state and events stay
coherent (this is the expected behaviour at the current stage of
implementation; later increments fill the phases in).

Each run owns a directory `<testing-dir>/runs/<base>-<kind>-<timestamp>/`
(base derived from the image, e.g. `noble`; kind from the manifest, or
the upgrader for `local` runs) containing:

- `state.json` — run id, manifest path/sha256, project/pool/instance,
  start/finish times, per-phase `{id, status, started_at, finished_at,
  duration, error}` and the verdict; atomically replaced on every
  transition. The preconditions phase also records the flavour seed
  (`flavor_seed`) and the sources record (`sources`: the requested
  changes and the effective pocket/component set read back from the
  container);
- `events.jsonl` — append-only event log (`phase` transitions, `log`
  progress lines, and from increment 6 `substep` lines);
- `logs/` — captured command output per phase: `baseline.log`
  (apt update + full-upgrade), `flavour.log`, `packages.log`,
  `sources.log` (PPA additions), `sources.before.txt` /
  `sources.after.txt` (snapshots of the container's deb822 sources
  file around the change), `reboot.log`, and one
  `hooks/<phase>.<n>.log` per hook command.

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

### Status

`status` renders a run's checklist (phases, timings, errors, verdict)
from its `state.json`/`events.jsonl`; it defaults to the newest run and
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
verbatim copy of the stock image's `ubuntu.sources`, and the run
pipeline/status against fake clients and fabricated run directories.
The `smoke`-marked tests hit real LXD: one bootstraps a *unique
temporary* project (never the default `upgrade-verifications` project,
never the user's other projects), points the tool state at a temp
directory, asserts the capability probe passes on the zfs pool, runs
`clean` end-to-end and verifies the host is exactly as it found it;
the second provisions an ubuntu:24.04 container, streams the checklist
live via a separate `status --watch` process and aborts cleanly at the
first unimplemented phase; the third exercises the increment-5 phases
for real (a no-op hook, a disabled apt pocket with effective-set
read-back, package install+hold, the unattended baseline and the
stop/start reboot emulation) before the clean abort. All are
self-cleaning even on failure and leave the host exactly as found.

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
