# upgrade-verify

`upgrade-verify` is a standalone, YAML-manifest-driven CLI tool that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXC container,
isolated in its own LXD project. It prints a human-readable summary, writes a
JSON result, shows a real-time checklist, and supports restoring/comparing
pre/post states of the upgraded container.

Every verb is implemented: `run` (with `--dry-run`), `status` (with
`--watch`), `restore {pre,post}`, `compare` and `clean`. The upgrader runs
non-interactively (`DistUpgradeViewNonInteractive` — the only supported
frontend in v1), the pipeline is fixed, and all LXD resources live in one
tool-managed project that `clean` removes.

## Install (development)

```
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
```

Requirements: Python 3.11+, an LXD host reachable via its unix socket
(snap or deb path autodetected), and membership of the `lxd` group (no
root needed). A fresh LXD host may have no storage pool or `lxdbr0`
bridge configured yet — run `lxd init` once to create them; the tool
also needs a snapshot-capable storage pool (see the `--pool` guidance
under [Configuration](#configuration)). Dependencies: `pylxd` and
`PyYAML` (installed by the command above); `python3-apt`/`distro_info`
are optional — the tool falls back to a built-in release→codename map
when they are missing (the project venv deliberately has no system
site-packages).

## Manifest reference

A run is described by `upgrade-test.yaml` in the testing directory
(`--dir`, default: the current directory; `--manifest` points
elsewhere). The document is validated fail-fast — every problem is
reported with a JSON-pointer-style path and nothing is provisioned
until it is fully valid. CLI flags override fields where noted.

```yaml
lxd:
  project: upgrade-verifications   # optional; default "upgrade-verifications"
  type: container                  # container (default) | vm — see VM mode
image: "ubuntu:24.04"              # required
upgrade:                          # required
  kind: lts                       # lts | devel (see rules below)
  upgrader: published             # published | proposed | local
  args: ["--allow-third-party"]    # extra argv, appended verbatim
flavor: ubuntu-desktop            # optional flavour profile id
sources:
  pockets:
    enable: [updates]             # additive pocket toggles
    disable: []                   # (suites like -updates/-security/-backports)
  components:
    enable: [universe]
    disable: []
  ppas: ["ppa:owner/name"]        # PLACEHOLDER — substitute a real PPA
                                  # (e.g. "ppa:ubuntu-toolchain-r/test")
                                  # or use []
  mirror: ~                       # archive mirror override
  proxy: ~                        # apt proxy (written as an apt conf snippet)
  replace: false                  # authoritative mode; true → disable invalid
packages:
  install: [ubuntu-desktop]
  remove: []
  hold: []
hooks:
  after_provision: ["echo provisioned"]
  after_baseline: []
  after_upgrade: ["echo upgraded"]
checks:
  enabled: all                    # "all" or a list of check ids (never empty)
assertions:
  expected_target: resolute       # warn on mismatch (fail with strict: true)
  strict: false
  packages_present: [ubuntu-desktop]
  packages_absent: []
  essential_preserved: true       # default; false skips the check
  services_active: [NetworkManager]
  commands:
    - run: "lsb_release -cs"
      expect_rc: 0
      expect_stdout_contains: resolute
timeouts:
  baseline: 30m                   # duration strings: 90s, 30m, 4h, 1h30m
  upgrade: 4h                     # PER ATTEMPT (worst case: (1+retries)×)
  hook: 10m
  probe: 5m
retries: 0                        # upgrade-phase retries (snapshot restores)
```

The example above tests the published upgrader. To test a dist-upgrade
**checkout** instead — e.g. a bugfix branch of `ubuntu-release-upgrader`
— use `upgrader: local`: drop `kind` (forbidden for `local`; the
checkout's own `DistUpgrade.cfg` decides the target) and point
`local.dir` at the checkout:

```yaml
image: "ubuntu:24.04"
upgrade:
  upgrader: local
  local:
    dir: /abs/host/checkout       # required, absolute path to the checkout
    script: DistUpgrade/dist-upgrade.py   # optional; this default
    datadir: data                 # optional; this default
```

The checkout is tarred, pushed into the container as `/subject` and its
`dist-upgrade.py` is run from `/subject/<datadir>`; the checkout's
`<dir>/<datadir>/DistUpgrade.cfg` must exist and list the image's base
codename in `Sources:From` (a local run that could only be a no-op is
rejected at manifest load — see the `upgrade` field below).

### Fields in detail

- **`lxd.project`** — the dedicated LXD project all operations are scoped
  to (default `upgrade-verifications`). There is no `lxd.storage`/`lxd.pool`
  field on purpose: the storage pool is *tool* configuration, resolved per
  host (see [Configuration](#configuration)).
- **`lxd.type`** — `container` (the default; a manifest without the
  field behaves exactly like the historical tool) or `vm` — provision
  a LXD virtual machine instead of a container (see
  [VM mode](#vm-mode-lxdtype-vm)).
- **`image`** — `[remote:]alias`. The remote must be `ubuntu` or
  `ubuntu-daily` or a full simplestreams URL
  (`https://cloud-images.ubuntu.com/releases/:24.04`); a bare alias
  defaults to `ubuntu`. The base release is *derived* from an `XX.YY`
  alias (e.g. `24.04` → noble) — there are no `base`, `arch` or `target`
  fields. The architecture is whatever the LXD host provides and is
  recorded in the result. The destination release is chosen by the
  upgrader, never declared.
- **`upgrade`** — the merged upgrade block:
  - `upgrader` (required): `published` runs `do-release-upgrade`
    (LTS-to-LTS channel by default), `proposed` runs
    `do-release-upgrade -p` (upgrader from `$distro-proposed`), `local`
    tars the checkout, pushes it into the container and runs
    `python3 /subject/DistUpgrade/dist-upgrade.py --datadir=. `
    `--frontend=DistUpgradeViewNonInteractive --disable-gnu-screen` from
    `/subject/data`.
  - `kind`: `lts` or `devel` — required for `published`/`proposed`
    (`devel` adds `-d`), forbidden for `local` (the checkout's own
    `DistUpgrade.cfg` decides the target), and `devel` + `proposed` is
    invalid (mirroring `do-release-upgrade`'s `-d`/`-p` exclusivity).
  - `args`: appended verbatim *after* the derived flags. Overriding the
    frontend through them is unsupported.
  - `local`: required iff `upgrader: local`, forbidden otherwise.
    `<dir>/<datadir>/DistUpgrade.cfg` must exist and must list the
    image's base codename in `Sources:From` — a local run that could
    only be a no-op is rejected at manifest load, not mid-run.
  - There is **no `frontend` field** (v1 decision): the tool always
    passes `-f DistUpgradeViewNonInteractive` (published/proposed) or
    `--frontend=DistUpgradeViewNonInteractive` (local) — the only
    frontend that is safe unattended.
- **`flavor`** — a semantic profile realized from a small built-in
  flavour→seed table (`ubuntu-desktop`, `ubuntu-server`, `kubuntu`,
  `lubuntu`, `xubuntu`, `ubuntu-mate`, `ubuntu-budgie`, `ubuntu-studio`
  → `ubuntustudio-desktop`, `ubuntu-unity`, `ubuntukylin`,
  `ubuntucinnamon`; short ids map to their `-desktop` seed). An id the
  table does not know is installed as the package name verbatim — that
  is the override path. Selecting a flavour implies the
  `flavor_seed_preserved` check.
- **`sources`** — additive `enable`/`disable` toggles for pockets and
  components (applied to the container's deb822
  `/etc/apt/sources.list.d/ubuntu.sources`), PPAs (added via
  `add-apt-repository` inside the container), a `mirror` and `proxy`
  override, and `replace: true` for authoritative mode — in which case
  any `disable` list is invalid (replace mode rewrites the stanza set
  wholesale, so "disable" is meaningless there). The container's sources
  are snapshotted to `logs/sources.before.txt`/`.after.txt` and the
  effective pocket/component set is read back and recorded.
- **`packages`** — unattended `apt-get install`/`remove` plus
  `apt-mark hold`, applied before the baseline.
- **`hooks`** — shell commands run *inside the container* as root, bound
  to the closed phase set `after_provision`, `after_baseline`,
  `after_upgrade` (an unknown phase is rejected). Each hook's exit code
  and output are captured to `logs/hooks/<phase>.<n>.log`; a non-zero
  hook fails the run. The pre-upgrade snapshot is taken *after* the
  `after_baseline` hooks — install a stub or fixtures there.
- **`checks.enabled`** — `all` (default) or a list of the fixed check
  ids (see below). An **empty list is rejected**: a zero-check run must
  not silently report `pass`. Disabled checks are recorded as
  `skipped`.
- **`assertions`** — declarative, each reported individually:
  `expected_target` (warns on mismatch unless `strict: true` enforces
  it), `packages_present`/`packages_absent` (checked against the
  post-upgrade dpkg state; a held package counts as installed),
  `essential_preserved` (no `Essential: yes` and no explicitly-installed
  package removed; opt out with `false`), `services_active` (one live
  `systemctl is-active` per service) and `commands` (one live
  `sh -c` per entry: `run` is required, `expect_rc` defaults to 0,
  `expect_stdout_contains` is optional).
- **`timeouts`** — duration strings (`90s`, `30m`, `4h`, `1h30m`).
  `upgrade` bounds **each attempt**, so the worst-case wall time is
  `(1 + retries) × timeouts.upgrade`. A timed-out phase fails the run.
- **`retries`** — upgrade-phase only (default 0). Each retry restores
  the pre-upgrade snapshot *after* archiving the failed attempt's logs,
  then re-runs the subject.

### Validation rules (all enforced before any LXD call)

Unknown keys anywhere are rejected with the valid field list (with
dedicated hints for `frontend` and any pool/storage field); the
`kind`/`upgrader` matrix above; `local` iff `upgrader: local`;
`replace: true` + any `disable` invalid; the same name in both `enable`
and `disable` invalid; hook phases must be known; `checks.enabled` must
be `all` or a list of known, non-empty ids; durations must parse;
`retries` must be a non-negative integer; the image reference syntax
above; and for `upgrader: local` the `DistUpgrade.cfg` `Sources:From`
check. Errors print one path-precise line per problem, e.g.
`upgrade.kind: 'devel' is invalid with upgrader 'proposed'`.

## Usage

```
.venv/bin/upgrade-verify --help
```

Verbs: `run`, `status`, `restore`, `compare`, `clean`. Global flags:
`--dir`, `--manifest`, `--pool` (accepted before or after the verb; a
value given after the verb wins). `run` additionally accepts
`--dry-run`, `--project` (overrides `lxd.project`) and `--arg`
(repeatable; appended verbatim to the upgrader command — use
`--arg=VALUE` for values starting with `-`). `status`, `restore`,
`compare` and `clean` accept an optional `RUN` argument (exact run
directory name or unambiguous prefix; default: the newest run in the
testing directory).

Exit codes: `0` pass (and `no_upgrade`), `1` fail, `2` tool/usage
error.

### Dry run

`run --dry-run` reads the manifest, validates it fail-fast and prints
the resolved plan — manifest values, LXD project/pool, upgrader
argv/env, derived From/To for `upgrader: local`, and the ordered
phases — without touching LXD:

```
.venv/bin/upgrade-verify run --dry-run --dir path/to/testing-dir
```

### Run

`run` executes the fixed 14-phase pipeline for real: it connects to
LXD, resolves the storage pool, ensures the tool project, verifies
snapshot capability, then provisions the container and walks the
phases, streaming a live checklist:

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

The pipeline order is fixed: provision → `after_provision` hooks →
preconditions (flavour seed, sources, packages) → baseline (apt update +
unattended full-upgrade) → reboot emulation → `after_baseline` hooks →
pre-upgrade snapshot (+ pre-state collection) → upgrade → post-upgrade
snapshot → `after_upgrade` hooks → reboot emulation → health probe →
checks + assertions → verdict. The baseline and its stop/start reboot
emulation exist because `do-release-upgrade` refuses to start when
upgradable packages are pending or `libc6`/`linux-base`/`linux-image-*`
await a reboot — the full-upgrade clears the first guard, the tmpfs
wipe of `/run` clears the second.

Every phase transition is appended to the run's `events.jsonl` and
atomically written to its `state.json`, so any other process can follow
the run live. When the pipeline finishes, `run` prints the
human-readable summary and writes `result.json` — uniformly, so an
early phase failure or the `no_upgrade` clean stop still produce both.

### The upgrade phase

The subject runs *detached* inside the container — `nohup sh -c '…' &`
with the exit code recorded in `/run/uv-upgrade.rc` and stdout
redirected to `/var/log/dist-upgrade/uv-stdout.log` (root fs: pullable
even after a container stop) — and a poll loop (~2 s ticks, bounded by
`timeouts.upgrade` per attempt) watches for the rc file, tails
`/var/log/dist-upgrade/main.log` incrementally for the live sub-step
checklist, checks container liveness, and aborts immediately when the
container stops or restarts mid-attempt (the rc file lives on tmpfs,
so its loss means the code is unrecoverable). Every attempt — the
final one included — archives its evidence to `logs/attempt-N/`, and a
retry (`retries: N`) restores the `pre-upgrade` snapshot *after*
archiving, then re-runs the subject.

No-op detection is subject-specific: the published/proposed subject is
preflighted with `do-release-upgrade -c`, and a NO_RELEASE_AVAILABLE
exit stops the run cleanly with verdict `no_upgrade` and exit code 0;
the local subject has no runtime preflight — its no-op case is
excluded at manifest load via the `Sources:From` validation.

### Health probe, checks, assertions and verdict

After the post-upgrade reboot emulation, the health probe confirms the
container is `Running`, that a shell is reachable and that systemd came
up — pragmatically: it polls `systemctl is-system-running` every ~2 s,
bounded by `timeouts.probe`, until the system state is `running` or
`degraded` (a failed non-essential unit is normal in containers — the
spec notes snapd is unreliable there — so `degraded` does not
over-assert a failure).

The checks phase first collects the post-upgrade state
(`states/post.json` — the pre-upgrade one was collected around the
pre-upgrade snapshot), then evaluates the eight fixed checks:

1. `release_changed` — the release changed from the base to the target
   the upgrader intended (the `Upgrading from X to Y` marker of the
   final attempt's archived `main.log`); a missing pre-upgrade
   codename downgrades to a warning ("cannot confirm the release
   changed") rather than claiming success; `assertions.expected_target`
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

A failing check or assertion does not fail a phase — the verdict phase
combines the recorded results. The verdicts:

- **`pass`** — every enabled check and every declarative assertion
  passed (`warn` and `skipped` entries are acceptable); exit code 0.
- **`fail`** — a check or assertion failed, or a phase failed (error,
  timeout, container death); the summary names the failing entries;
  exit code 1.
- **`no_upgrade`** — the subject reported there is nothing to upgrade;
  environmental, not a failure; exit code 0.
- (`aborted` is a defensive verdict for a run stopped at a phase with
  no behaviour registered; with the pipeline complete it should not
  occur — a phase failure is `fail`.)

A corrupted check record (a missing or unknown status in the run
state) counts as `fail`, never as a silent pass.

### Status

`status` renders a run's checklist (phases, timings, errors, verdict)
from its `state.json`/`events.jsonl`; a finished run with a
`result.json` also gets the human-readable summary appended (the same
block `run` prints at the end):

```
.venv/bin/upgrade-verify status --dir path/to/testing-dir
.venv/bin/upgrade-verify status --dir … noble-lts-2026-12-11T09-45-12
```

`status --watch` re-renders the checklist every second until the run
finishes (clearing the screen on a TTY) — usable from a second terminal
while `run` is executing, since the state file is replaced atomically
and the event log is append-only.

### Restore

`restore` switches a finished run's container to its pre- or
post-upgrade snapshot — the names the run's snapshot phases recorded
(`snapshots.pre`/`snapshots.post` in its `state.json`):

```
.venv/bin/upgrade-verify restore pre  --dir path/to/testing-dir
.venv/bin/upgrade-verify restore post --dir … noble-lts-2026-12-11T09-45-12
```

Semantics and guard rails:

- it refuses while the run is still in flight (wait for the verdict);
- a run whose snapshot phase never completed records no snapshot for
  that side — a clear error says so;
- if the container or the snapshot no longer exists (e.g. after
  `clean`), the error names what is missing;
- it is **non-destructive to the run's artifacts and state**: only LXD
  is touched, `state.json`/`events.jsonl`/`result.json` are never
  modified, so `status`/`compare` keep describing the run as it
  finished;
- restoring a *running* container keeps it Running, but LXD restarts
  it with the restore — `/run` (tmpfs) is wiped (the tool prints a
  note);
- in VM mode the tool additionally stops the VM before the restore and
  boots it again afterwards (a running VM comes back booted and
  agent-alive — see [VM mode](#vm-mode-lxdtype-vm)).

One pool-shaped caveat: **copy-on-write pools (zfs) cannot roll back
past a newer snapshot.** Restoring `pre` while `post` exists is refused
by LXD itself on such pools (the only server-side override is the
host-shared pool config `zfs.remove_snapshots`, which this tool never
touches). The refusal is reported with an actionable error; re-run with

```
.venv/bin/upgrade-verify restore pre --remove-newer-snapshots …
```

to delete the newer snapshot(s) first (the run's recorded states stay
on disk either way). Directory-backed pools have no such constraint —
there `pre`/`post` can be flipped freely.

This is the manual "look at the before/after" workflow: `restore pre`
to inspect the pre-upgrade system, `restore post` to go back to the
upgraded one, `compare` to diff the recorded states without touching
the container at all.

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

### Clean

`clean` removes LXD resources; it never touches other projects (all
operations are scoped to the tool project) and never deletes the run
directories on disk — the recorded evidence stays inspectable with
`status`/`compare` afterwards.

```
.venv/bin/upgrade-verify clean                 # the NEWEST run only
.venv/bin/upgrade-verify clean noble-lts-…     # one specific run
.venv/bin/upgrade-verify clean --all           # the whole tool project
.venv/bin/upgrade-verify clean --all --dry-run # list, change nothing
```

- **run-scoped (the default)** — removes the target run's container
  and, with it, its snapshots (deleting an LXD instance removes its
  snapshots; there is no separate snapshot entity). Afterwards the
  project is deleted when it has become empty, mirroring the spec's
  "clean removes resources and deletes the project once empty";
  otherwise it is kept and the remaining instances are named. The
  target run defaults to the newest one in the testing directory,
  like `status`/`restore`/`compare`.
- **`--all`** — whole-project teardown: every instance in the tool
  project (every run's container plus anything else left in it), then
  the project. The project name comes from the testing directory's
  manifest (`lxd.project`; a missing manifest falls back to the default
  project name), so this works on a directory that never hosted a run.
- **`--force`** — the escape hatch: a raw `?force=1` project deletion
  (like `lxc project delete -f`) that removes the project and
  everything in it in one step, skipping the per-instance deletion. It
  is a project-level operation and cannot be combined with a `RUN`
  argument (nor can `--all`).
- **`--dry-run`** — lists what would be removed (containers with their
  status and snapshots, and whether the project would be deleted or
  kept) and changes nothing.
- **idempotent** — an absent project, or a run whose container is
  already gone, is reported and exits 0.

## Run artifacts

Every run writes its artifacts under `<testing-dir>/runs/` — that
directory is created inside the `--dir` testing directory on the first
run. Each run owns a directory
`<testing-dir>/runs/<base>-<kind>-<timestamp>/`
(base derived from the image, e.g. `noble`; kind from the manifest, or
the upgrader for `local` runs) containing:

- `state.json` — run id, manifest path/sha256, project/pool/instance,
  start/finish times, per-phase `{id, status, started_at, finished_at,
  duration, error}` and the verdict; atomically replaced on every
  transition. The preconditions phase records the flavour seed and the
  sources record (requested changes + effective pocket/component set);
  the snapshot phases record `snapshots.pre`/`snapshots.post` (name +
  creation time — the `restore` references); the upgrade phase records
  `upgrade` (argv/cwd/env, no-op-detection mode, `attempts_used`,
  `retried`, `exit_code`, one entry per attempt); the health probe
  records `health_probe`; the checks phase records `checks`/
  `assertions` (one entry each with status and detail);
- `events.jsonl` — append-only event log (`phase` transitions, `log`
  progress lines, `substep` lines for the upgrade's sub-steps parsed
  from the upgrader's `main.log`, and the final `run` event carrying
  the verdict);
- `result.json` — the verification result (written whenever the run
  finishes): `schema_version`, run id, timestamps, environment
  metadata (LXD version, project/pool/instance, architecture, image
  string/server/alias), `base`/`target` (release + codename), the
  `upgrader` command record, `upgrades` (attempts, retried), the
  individually reported `checks` and `assertions`, `verdict`,
  `errors`, `snapshots` and `artifacts` paths;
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

The provisioned container gets a unique per-run instance name
(recorded in `state.json`), is created in the tool project on the
resolved pool, and its base codename is read from the container's
`/etc/os-release` and recorded in the run state.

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
before every run; VM runs probe with an empty *virtual machine* and
cache under a separate `|vm` key. When the probe fails, the tool fails
clearly with an actionable remediation, e.g.:

```
upgrade-verify: storage pool 'default' (driver 'dir') cannot
snapshot/restore: LXDAPIException: snapshots not supported
Fix: point the tool at a snapshot-capable pool, e.g.
  upgrade-verify run --pool workshop
or persist it:  echo 'pool = "workshop"' >> ~/.config/upgrade-verify/config.toml
Available pools: default(dir), workshop(zfs)
```

## VM mode (`lxd.type: vm`)

By default the tool verifies inside an LXC **container**. Setting
`lxd.type: vm` in the manifest provisions a LXD **virtual machine**
instead — a real Ubuntu boot (kernel, initramfs, systemd, cloud-init)
that exercises the boot path a container cannot:

```yaml
lxd:
  project: upgrade-verifications
  type: vm
image: "ubuntu:24.04"
upgrade:
  kind: lts
  upgrader: published
```

Everything else in the manifest works identically (hooks, sources,
checks, retries); the differences are in provisioning, restores and
log collection:

- **Host requirements**: `/dev/kvm` must be present, and the resolved
  pool must support snapshots *of VM volumes* — the bootstrap
  capability probe runs a dedicated empty-VM scratch instance and
  caches its result under a separate `|vm` key in the tool state.
- **Fixed sizing, not manifest-configurable in v1**: the VM is created
  with a **20 GiB root disk** (pinned on the root device) and **4 GiB
  of memory**. Stock VM images ship a ~2.5 GiB root disk and under
  1 GiB of RAM — far too small for a release upgrade. Provisioning
  waits for the LXD agent (~10–15 s after every VM start; exec and
  the files API do not work before it) and for first-boot cloud-init
  to finish, whose growpart grows the root partition to the pinned
  size.
- **Restores stop the VM.** Restoring a snapshot on a *running* VM
  "succeeds" but leaves the guest Running-but-agent-dead, so the tool
  always stops the VM first, restores, then starts it again and waits
  for the agent — a running VM comes back booted and agent-alive, a
  stopped VM is only restored. This applies to upgrade retries and
  the `restore` verb alike; callers never branch on the type.
- **Logs of a dead VM are best-effort.** The LXD files API only works
  on a *running, agent-alive* VM — unlike a stopped container, whose
  rootfs the host can still read. When an attempt's logs must be
  archived from a stopped or hung VM, the tool attempts one bounded
  restart and then pulls them; a VM that cannot be revived yields a
  clear warning instead (the attempt's `rc` record is still archived —
  it is written host-side).
- **Pool sizing**: a VM is sparse but large — the 20 GiB root disk, a
  ~600 MiB cached qcow2 image (downloaded once, then reused), and
  real upgrade payloads of several GiB. Give the pool headroom for
  at least run + snapshots; run VMs that are kept for inspection
  accumulate on the pool until `clean` removes them.
- The reboot emulation stays a stop/start in v1 — the tool never
  issues a real `systemctl reboot` inside the guest (a VM could take
  one; that variant is a possible follow-up).

## Limitations

What a `pass` verdict does **not** mean — read this before trusting a
green result:

- **A container is not a real machine.** There is no kernel, initramfs,
  GRUB or actual boot: the "reboot" is a container stop/start
  emulation (which does clear `/run`, satisfying the upgrader's
  reboot-required guard, but exercises none of the boot path). A
  kernel or boot-time regression invisible to userspace checks will
  not be caught. VM mode ([`lxd.type: vm`](#vm-mode-lxdtype-vm))
  removes exactly this limitation — its "reboot" is still a
  stop/start, though, not a guest-initiated one.
- **Interactive UX is not covered.** v1 runs only
  `DistUpgradeViewNonInteractive`: every confirmation is auto-answered
  yes, conffile prompts are auto-answered "no", and no TTY interaction
  happens (the text/GTK/KDE frontends are unsupported). Conffile-prompt
  behaviour and any interactive flow are therefore unverified.
- **Flavour testing is approximate.** A plain Ubuntu container given a
  desktop seed metapackage is not a desktop install; the
  `flavor_seed_preserved` check proves the seed survived, nothing more.
- **snapd is unreliable in containers** (per the spec); the health
  probe accepts a `degraded` systemd state, so a failed non-essential
  unit does not fail the run — including snapd units.
- **PPAs are removed** by the upgrader unless `--allow-third-party` is
  passed (via `upgrade.args`) — the upstream default the tool
  reproduces.
- **Results are point-in-time.** They describe exactly that image (by
  alias and server), that day's archive state and that upgrader
  build; re-running later may differ. The recorded `environment`
  block (image string/server/alias, LXD version, architecture) is the
  provenance to cite. A daily image moves under the same alias.
- **The local subject skips the fetch/packaging wrapper.**
  `upgrader: local` tests `dist-upgrade.py` from a checkout directly —
  the `do-release-upgrade` download/gpgv-verification path is not
  exercised by it (use `upgrader: published` for that).
- **Snapshot pool requirements.** Snapshots and restores need a
  pool that actually supports them; the bootstrap probe verifies this
  empirically and the tool refuses to run otherwise. `dir`-backed pools
  work but snapshot/restore slowly (rsync-based, space-doubling); a
  copy-on-write pool (zfs/btrfs) is much faster — but zfs cannot roll
  an instance *back past a newer snapshot* (LXD refuses; see
  [Restore](#restore)), which limits the pre/post flipping on it. See
  the `--pool` guidance below.

## Tests

```
.venv/bin/pytest -q            # unit tests (no LXD; smoke deselected)
.venv/bin/pytest -m smoke -q   # real-LXD smoke tests (needs lxd group)
.venv/bin/pytest -m smoke_vm -q  # the VM smoke: real LXD + /dev/kvm
```

Unit tests are hermetic — the LXD wrapper is tested against a fake pylxd
client (`tests/fake_lxd.py`), the deb822 sources engine against a
verbatim copy of the stock image's `ubuntu.sources`, the `main.log`
parser against captured fixture logs, and the run pipeline/status/
compare/restore/clean against fake clients and fabricated run
directories. The `smoke`-marked tests hit real LXD: one bootstraps a
*unique temporary* project (never the default `upgrade-verifications`
project, never the user's other projects), points the tool state at a
temp directory, asserts the capability probe passes on the zfs pool,
runs `clean` end-to-end and verifies the host is exactly as it found
it; the others provision real ubuntu:24.04 containers and walk the FULL
pipeline — one streams the live checklist via a separate
`status --watch` process, one exercises the preconditions/baseline/
reboot phases (a no-op hook, a disabled apt pocket with effective-set
read-back, package install+hold, the unattended baseline), one drives
the upgrade phase's hardened paths (a FORCED per-attempt timeout, then
a RETRY from the pre-upgrade snapshot), one drives a failing
declarative assertion to a `fail` verdict and diffs the run's
collected pre/post states with `compare`, and one restores a finished
run's container between its pre/post snapshots (verifying the data
really reverts and reapplies) before the run-scoped `clean` removes
the container and the project. The smoke runs install a STUB upgrader
into the container (via an `after_baseline` hook) so no real release
upgrade happens — the stub writes the upgrader's real `main.log`
marker lines and emulates the release change's observable effects
(rewriting `/etc/os-release` and the apt suites to the 26.04/resolute
identity) so the checks verify something real. A REAL upgrade smoke is
a separate opt-in script, not part of the smoke suite:

```
.venv/bin/python tests/real_upgrade_smoke.py   # real do-release-upgrade
.venv/bin/python tests/real_upgrade_smoke.py --vm   # … inside a real VM
```

All smoke tests are self-cleaning even on failure and leave the host
exactly as found. The `smoke_vm`-marked test is opt-in like the
container smokes but additionally provisions a real virtual machine on
the dedicated `upgrade-verify` pool (never `workshop` or `default`):
it drives the stub upgrader through a forced per-attempt timeout and a
retry whose pre-upgrade snapshot restore brings the VM back booted and
agent-alive, and verifies the 20 GiB root disk, the `|vm` probe cache
entry and the restored state inside the guest.

## Configuration

- Tool config/state lives in `~/.config/upgrade-verify/` — `config.toml`
  (hand-edited pool setting) and `state.json` (probe cache);
  `XDG_CONFIG_HOME` is honoured.
- LXD storage-pool resolution order:
  `--pool` flag > `UPV_POOL` env var > `pool` key in `config.toml` > host
  default (the root-disk pool of the default project's default profile,
  queried via LXD; used when nothing else is configured).
- LXD socket autodetect: prefer `/var/snap/lxd/common/lxd/unix.socket`
  (snap) when it exists, else `/var/lib/lxd/unix.socket` (deb).
- All LXD operations run in the project from the manifest's
  `lxd.project` (default `upgrade-verifications`).

`--pool` guidance: the host default pool is often `dir`-backed —
functional on LXD ≥ 6.x but slow to snapshot/restore (and it doubles
space during an upgrade). If a snapshot-capable copy-on-write pool
exists (e.g. `workshop` on this host), persist it once:

```toml
# ~/.config/upgrade-verify/config.toml
pool = "workshop"
```

or pass `--pool workshop` / set `UPV_POOL=workshop` per invocation.
