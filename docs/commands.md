# Command reference

```
upgrade-verify [--dir DIR] [--manifest PATH] [--pool POOL]
               [--quiet] [--verbose] <verb> [args]
upgrade-verify --version
```

Verbs: `init`, `run`, `status`, `restore`, `compare`, `report`, `stop`, `clean`.
The global flags are accepted **before or after the verb**; a value given
after the verb wins.

| Global flag | Meaning |
|---|---|
| `--dir DIR` | Testing directory holding `upgrade-test.yaml` and `runs/` (default: current directory). |
| `--manifest PATH` | Path to the manifest (default: `DIR/upgrade-test.yaml`). |
| `--pool POOL` | LXD storage pool for the tool project (default: `$UPV_POOL`, then `config.toml`, then the host default — see [configuration.md](configuration.md#storage-pool-resolution)). |
| `--quiet` | Suppress progress narration on stdout while keeping every command's **result** output and all errors (errors are on stderr regardless). The per-verb effects are listed below the table. |
| `--verbose` | Add diagnostics on **stderr only** — stdout, including machine output such as `status --json`, never changes. `run` writes its resolved plan (the same block `run --dry-run` prints) before executing, and every verb logs one line: `run directory: <abs path>` for `status`/`restore`/`compare`/`report` and run-scoped `clean`, `testing directory: <abs path>` for `run` and the whole-project `clean --all`/`--force` (no run is resolved there). |
| `--version` | Print `upgrade-verify <version>` and exit 0 (main parser only — not repeated on the verbs). |

`--quiet` affects each verb as follows:

- `run` skips the live checklist, the `starting run` banner and the
  pre-summary lines, but it still writes `state.json`/`result.json` and
  still prints the final summary (the `no_upgrade` lines stay).
- `clean` prints nothing on success. The exit code carries the outcome. A
  `--dry-run` listing is the requested result and is never suppressed.
- `status`, `compare`, `restore` and `report` are unaffected, because their
  printed output is the result.

`--quiet` and `--verbose` are mutually exclusive; giving both is a usage error
(exit 2).

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success: `run` finished with verdict `pass` or `no_upgrade`; `status`/`compare` produced their output; `stop` recorded its request (including `--wait` seeing the run finish); `clean` finished (including an idempotent nothing-to-do); `report` rendered a finished run — **any** verdict, pass or fail alike. |
| `1` | `run` finished with verdict `fail` (or the defensive `aborted`), or with verdict `stopped` — a stop requested via [`stop`](#stop) or Ctrl-C; a stopped run is a normal finished run, never a pass. |
| `2` | Tool or usage error: invalid manifest, LXD unreachable, untrusted client, a pool that cannot snapshot/restore, an unreadable run, an in-progress run for `report`, a missing snapshot, an ambiguous run reference, a stale (dead-pid) run for `stop`… |

## `init`

```
upgrade-verify init [--image IMAGE] [--type TYPE] [--upgrader UPGRADER]
                    [--kind KIND] [--flavor FLAVOR] [--local-dir DIR]
                    [--annotated] [--yes] [--force]
```

Scaffolds a new `upgrade-test.yaml` in the testing directory (`--dir`,
default: current directory; `--manifest PATH` writes elsewhere — the
same path resolution every verb uses to *read* the manifest). `init`
never touches LXD; like `run --dry-run` it is entirely local work.

The fields and their sources, per field: a flag value, else `--yes`
(the default), else an interactive prompt (when stdin is a TTY), else
the non-TTY fallback — and the no-default fields (`image`;
`upgrade.local.dir` when the upgrader is `local`) are a clear error
when nothing supplies them.

| Flag | Meaning |
|---|---|
| `--image IMAGE` | Image reference to start from (default with `--yes`: the newest LTS alias). |
| `--type TYPE` | LXD instance type: `container` (default) or `vm`. |
| `--upgrader UPGRADER` | Upgrade subject: `published` (default), `proposed` or `local`. |
| `--kind KIND` | Upgrade kind: `lts` (default) or `devel`; only for `published`/`proposed`. |
| `--flavor FLAVOR` | Flavour profile id (see [configuration.md](configuration.md#flavor)); default none. |
| `--local-dir DIR` | Absolute path to the local upgrader checkout (only with `--upgrader local`). |
| `--annotated` | Write the full commented template — every top-level section present, optional fields shown with their defaults as comments — instead of the lean scaffold. |
| `--yes` | Answer every field with its default; never prompt. |
| `--force` | Overwrite an existing manifest (default: an existing file is refused with exit 2). |

The prompts show each field's valid options with the default (a custom
entry is always accepted — the validator catches a bad one and the
field is re-prompted). The candidate document is validated with the
real manifest validator before anything is written, so an invalid
manifest is never written: a bad *flag* value or a local-upgrader
`Sources:From` mismatch is reported with the validator's path-precise
error and exit 2, with nothing written.

The default output is **lean** — only the fields explicitly chosen
(`image` + `upgrade` always; `lxd` and `flavor` only when non-default):

```yaml
image: ubuntu:24.04

upgrade:
  kind: lts
  upgrader: published

flavor: ubuntu-desktop
```

Existing files are refused without `--force`; afterwards the tool
prints the written path and points at `run --dry-run` as the next
step.

## `run`

```
upgrade-verify run [--dry-run] [--project P] [--arg ARG]…
```

| Flag | Meaning |
|---|---|
| `--dry-run` | Load and validate the manifest, print the resolved plan — manifest values, LXD project/pool with provenance, the upgrader argv/env/cwd, the derived `From`/`To` for `upgrader: local`, and the ordered phases — without touching LXD. Exit 0; exit 2 on an invalid manifest. |
| `--project P` | LXD project, overriding `lxd.project` in the manifest. |
| `--arg ARG` | Extra argument appended verbatim to the upgrader command (repeatable; use `--arg=VALUE` for values starting with `-`). |

`run` executes the fixed pipeline for real: it connects to LXD, resolves the
storage pool, ensures the tool project and verifies snapshot capability
(*before* the run directory is created — failures there exit 2 with nothing
recorded), then provisions the instance and walks the phases, streaming a
live checklist:

```
[▶]  1/16  provision container (image: ubuntu:24.04)  running 2.1s / 30m
  · creating container 'uv-…' from 'ubuntu:24.04' on pool 'workshop'
        - retrieving image: 40%
        - retrieving image: 80%
        - retrieving image: 100%
[✓]  1/16  provision container (image: ubuntu:24.04)  done 1m08s
[✓]  2/16  flavour seed (ubuntu-desktop)  done 12m08s
[✓]  3/16  after_provision hooks (1 command)  done 0.4s
[✓]  5/16  baseline (apt update && apt full-upgrade)  done 2m05s
        - Need to get 45.7 MB of archives.
        - Fetched 45.7 MB in 4s (11.4 MB/s)
        - Unpacking libc6 (2.39-0ubuntu8) ...
        - Setting up libc6 (2.39-0ubuntu8) ...
[✓] 10/16  upgrade (attempts: 1)  done 3m12s
        - release-upgrader started
        - upgrading from noble to resolute
        - rewriting apt sources
        - installing upgrades (commit returned True)
        - upgrade process exited with code 0
[✓] 16/16  verdict (result.json + summary)  done 0.1s

== upgrade-verify summary — run noble-lts-2026-12-11T09-42-11 ==
verdict: pass
```

When the pipeline finishes, `run` prints the human-readable summary and
writes `result.json` — uniformly, so an early phase failure or the
`no_upgrade` clean stop still produce both.

**Progress during the long waits.** The three formerly dark windows report
movement as nested sub-step lines: the provision phase follows the
create's image download (`retrieving image: N%`, emitted on ≥10%
steps — the percents are drained from LXD's events stream, with the
operation poll as a fallback), and the flavour and baseline phases
stream noteworthy apt
lines (`Need to get`,
`Get:`, `Fetched`, `Unpacking`, `Setting up`) as they happen, plus at
most one other line per ~30 s as a heartbeat — a throttle on the
lines that *arrive*, not a timer: an apt command producing no output
at all (a stalled fetch) shows nothing and needs Ctrl-C to interrupt.
The percent lines are
best-effort — an already-cached image downloads nothing, so provision
may still stay silent while it fetches; see
[troubleshooting.md](troubleshooting.md). `status`/`status --watch`
render the same lines nested under their phases from the recorded
events, and the captured logs (`logs/flavour.log`,
`logs/baseline.log`) always hold the
full output: the progress lines are narration, not the record.

**The running phase's budget.** The line of the phase currently
executing shows `elapsed / budget` — e.g. `running 3m12s / 4h` — so the
operator can see how close the phase is to its timeout. The budget is
the phase's real one: `timeouts.upgrade` per attempt for the upgrade
phase and `timeouts.probe` for the health probe (the deadlines their
poll loops enforce — the executor's wrapper timeout is only a safety
net above them), the pipeline table's timeout for every other phase,
and none for the flavour phase, whose line shows the elapsed time
alone. Every phase's budget is recorded in `state.json` at run start,
so [`status`](#status)/`status --watch` render the same figure from
the state file alone. In the streamed checklist the line is printed
once, when the phase begins, and is not re-printed on every event —
`status --watch` (1 s refresh) is the live view — and a finished phase
shows only its duration.

**Ctrl-C** ends the run cleanly with verdict `stopped` (exit 1) — the
same outcome as requesting a stop from another terminal with
[`stop`](#stop). The phase that was in flight is failed with the error
`interrupted by the user (Ctrl-C)`, the remaining phases are skipped,
and `state.json`/`events.jsonl`/`result.json` are left exactly as a
normally finished run (the result is written once, after the
finalization). A second Ctrl-C during that finalization exits
immediately. The container, both snapshots and all artifacts are kept;
the detached in-guest upgrade subject may keep running.

### The pipeline

The phase order is fixed. Timeouts come from the manifest's `timeouts` block
where it covers the phase, else from the fixed internal default; the
flavour phase deliberately has **no timeout** (see below):

| # | Phase | Timeout |
|---|---|---|
| 1 | `provision` (includes the image download + the seeded-image cache lookup) | 30m (fixed) |
| 2 | `flavour seed` (installs the flavour's seed; no timeout) | none |
| 3 | `after_provision` hooks | `timeouts.hook` (10m) |
| 4 | `preconditions` (sources, packages) | 10m (fixed) |
| 5 | `baseline` (apt update && apt full-upgrade) | `timeouts.baseline` (30m) |
| 6 | `reboot emulation` (instance stop/start) | 5m (fixed) |
| 7 | `after_baseline` hooks | `timeouts.hook` (10m) |
| 8 | `snapshot pre-upgrade` (+ pre-state collection) | 10m (fixed) |
| 9 | `pre-upgrade assertions` (evaluates `assertions.pre_upgrade`) | 10m (fixed) |
| 10 | `upgrade` (attempts: `1 + retries`) | `timeouts.upgrade` (4h) per attempt |
| 11 | `snapshot post-upgrade` | 10m (fixed) |
| 12 | `after_upgrade` hooks | `timeouts.hook` (10m) |
| 13 | `reboot emulation` (instance stop/start) | 5m (fixed) |
| 14 | `health probe` | `timeouts.probe` (5m) |
| 15 | `checks + assertions` | 10m (fixed) |
| 16 | `verdict` (result.json + summary) | 60s (fixed) |

A failing `pre_upgrade` assertion ends the run at phase 9 with verdict
`fail` before the upgrade — the container, the snapshots and all
artifacts are kept (see
[verification.md](verification.md#the-pre-upgrade-checkpoint)).

The baseline and its reboot emulation exist because `do-release-upgrade`
refuses to start when upgradable packages are pending or
`libc6`/`linux-base`/`linux-image-*` await a reboot — the full-upgrade clears
the first guard, the tmpfs wipe of `/run` clears the second.

### The flavour phase and its image cache

With a `flavor` set, phase 2 (immediately after `provision`) installs
the flavour's seed metapackage inside the instance — **unattended**,
so large seeds (`ubuntu-desktop`) install cleanly without a prompt
blocking anything:

- `DEBIAN_FRONTEND=noninteractive` (debconf never prompts);
- a preseed of the desktop seeds' classic askers (`console-setup`,
  `keyboard-configuration`) piped through `debconf-set-selections` —
  best-effort, it pins the answers rather than relying on the
  frontend's silent defaults;
- `apt-get -y -o Dpkg::Options::=--force-confdef
  -o Dpkg::Options::=--force-confold install <seed>`, so a changed
  conffile can never stop dpkg with a prompt.

The apt output streams as the same nested progress lines the baseline
uses (`logs/flavour.log` holds the full capture), and the phase has
**no timeout** by design: a large seed installs for as long as it
needs, the progress lines prove it is moving, and Ctrl-C / `stop`
interrupt it. `stop` lands on the next streamed output chunk — the
checkpoint inside the install's streaming path, which kills the apt
command in the container instead of waiting for it — or between the
phase's steps; an install that produces no output at all (a
completely stalled fetch) is still interrupted by Ctrl-C. The
remaining phases never begin, and nothing is published to the cache.

The phase is the caching unit: after a successful install the
instance is published as a local LXD image — the *seeded-image cache*
— keyed by `(base image fingerprint, flavour, instance type)` (see
[instances.md](instances.md#the-seeded-image-cache)). The image is
captured after the seed install and before any hook or other phase
touched the instance, so the `after_provision` hooks apply exactly
once in both the cache-miss and the cache-hit run. A later run with
the same pair provisions its instance **from the cached image** (the
lookup happens in `provision`, which is also where LXD resolves the
manifest image's fingerprint) and the flavour phase reduces to a
no-op that only records the flavour state; the run's
`state.json`/`result.json` record the hit or miss under
`flavour_cache`. A base-image update resolves to a new fingerprint, so
the cache misses and the seed installs again. A publish failure is
non-fatal — the run proceeds without populating the cache. No
flavour: the phase is a no-op and nothing is cached.

### The upgrade phase

The subject runs *detached* inside the instance — `nohup sh -c '…' &` with
the exit code recorded in `/run/uv-upgrade.rc` and stdout redirected to
`/var/log/dist-upgrade/uv-stdout.log` (root fs: pullable even after an
instance stop) — and a poll loop (~2 s ticks, bounded by `timeouts.upgrade`
per attempt) watches for the rc file, tails
`/var/log/dist-upgrade/main.log` incrementally for the live sub-step
checklist, checks instance liveness, and aborts immediately when the instance
stops or restarts mid-attempt (the rc file lives on tmpfs, so its loss means
the code is unrecoverable). Every attempt — the final one included —
archives its evidence to `logs/attempt-N/`; a retry (`retries: N`) restores
the `pre-upgrade` snapshot *after* archiving, then re-runs the subject.
A stop requested mid-attempt (see [`stop`](#stop)) ends the attempt at
its next poll tick: the logs are still archived — with
`stopped (stop requested)` as the rc record — and no retry restore
runs.

No-op detection is subject-specific: the published/proposed subject is
preflighted with `do-release-upgrade -c`, and a NO_RELEASE_AVAILABLE exit
stops the run cleanly with verdict `no_upgrade` and exit code 0; the local
subject has no runtime preflight — its no-op case is excluded at manifest
load via the `Sources:From` validation.

## `status`

```
upgrade-verify status [--watch] [--json] [RUN]
```

`status` renders a run's checklist (phases, timings, errors, verdict) from
its `state.json`/`events.jsonl` — including the recorded sub-steps nested
under their phases (the upgrader's progress markers and the
provision/baseline download-progress lines) and the running phase's
`elapsed / budget` figure (from the per-phase budgets recorded at run
start); a finished run with a
`result.json` also
gets the human-readable summary appended (the same block `run` prints at
the end). A run that ended with a carried verdict — `stopped` (the
`stop` verb, Ctrl-C) or `no_upgrade` — shows why under the verdict as a
`reason:` line. Exit 0 whenever the run could be rendered — including a
run whose verdict was `fail`; exit 2 when the run or its state cannot be
read.

`--watch` re-renders the checklist every second until the run finishes
(clearing the screen on a TTY; Ctrl-C exits cleanly) — usable from a second
terminal while `run` is executing, since the state file is replaced
atomically and the event log is append-only.

`--json` prints the run's `state.json` verbatim as pretty JSON instead of
the checklist — the machine-readable form, with nothing else on stdout
(and the usual exit 2 for an unreadable state). Combined with `--watch` the
poll loop behaves the same (a state file that appears shortly is
tolerated; Ctrl-C exits 0), but the JSON is emitted exactly **once**, only
after the run's `finished_at` is set — nothing is streamed while the run
is live.

## `restore`

```
upgrade-verify restore {pre,post} [--remove-newer-snapshots] [--run RUN] [RUN]
```

Switches a finished run's instance to its pre- or post-upgrade snapshot —
the names the run's snapshot phases recorded (`snapshots.pre`/
`snapshots.post` in its `state.json`); the run directory is the only input
(no manifest is read). The run is named by the optional positional `RUN`
argument or by its flag form `--run RUN` — giving both is a usage error
(exit 2); neither means the newest run in the testing directory.

- Refuses while the run is still in flight (wait for the verdict).
- A run whose snapshot phase never completed records no snapshot for that
  side — a clear error says so; a missing instance or snapshot (e.g. after
  `clean`) is named.
- **Non-destructive to the run's artifacts**: only LXD is touched —
  `state.json`/`events.jsonl`/`result.json` are never modified, so
  `status`/`compare` keep describing the run as it finished.
- Restoring a *running* container keeps it Running, but LXD restarts it with
  the restore — `/run` (tmpfs) is wiped (the tool prints a note). In VM
  mode the tool additionally stops the VM before the restore and boots it
  again afterwards (see [instances.md](instances.md)).

**Copy-on-write pools (zfs) cannot roll back past a newer snapshot.**
Restoring `pre` while `post` exists is refused by LXD itself on such pools;
re-run with `--remove-newer-snapshots` to delete the run's newer snapshots
first (the run's recorded states stay on disk either way). Directory-backed
pools have no such constraint — there `pre`/`post` can be flipped freely.

This is the manual "look at the before/after" workflow: `restore pre` to
inspect the pre-upgrade system, `restore post` to go back to the upgraded
one, `compare` to diff the recorded states without touching the instance.

## `compare`

```
upgrade-verify compare [--json] [RUN]
```

Diffs a run's collected pre/post states (`states/pre.json` vs
`states/post.json`): the os-release field changes, the apt sources change
(with the codenames each side references) and the installed-package set
added/removed/upgraded. Exits 0 whether or not anything changed — a diff is
a result, not a failure; exit 2 only when the run or its states cannot be
resolved. `--json` prints the machine-readable form.

## `report`

```
upgrade-verify report [--output FILE] [RUN]
```

Renders a **finished** run as a self-contained Markdown document — for a
JIRA/Mattermost comment or an attached file. A teammate with no access to
the testing directory can read what was tested and how to reproduce it:

- a header naming the verdict in words — `pass`, `fail`, `no upgrade
  available`, `interrupted` (the `stopped` verdict) and `aborted`;
- a **Tested** line (image, base → target with codenames, upgrade kind,
  upgrader type, architecture), a **Run** line (run id, start timestamp,
  tool version, duration) and — when the run captured one — a **Subject**
  line (the tested subject's identity);
- a **Setup** section listing what the manifest prepared — flavour
  (with its seeded-image cache provenance: served from the cache, or
  installed — and published back), packages, hooks, and the
  **effective** apt sources read back from the
  instance (from `state.json`'s `sources.effective` record, not the
  manifest's request) — with each category appearing only when the
  manifest sets it; a default-only manifest renders no Setup section;
- a **Checks** section: all eight fixed checks in their fixed order, each
  with its status, a fixed plain-language gloss and the run-specific
  detail recorded in `result.json`; checks the run never evaluated
  (an early phase failure) render as `not evaluated` with the phase that
  failed;
- an **Assertions** section listing every declared assertion with its
  status and detail;
- a **Failures** section, only when a check or assertion failed, with
  the details reproduced as-is;
- a **Reproduce** section: the run's recorded CLI invocation, the
  archived `manifest.yaml` and its sha256. A missing archive renders the
  sha256 plus a note instead of failing.

Read-only: `report` touches no run artifact and never contacts LXD. The
output is deterministic — rendering the same run twice produces
byte-identical Markdown.

- **RUN** resolves like every other verb (exact name or unambiguous
  prefix; default: the newest run in the testing directory).
- **`--output FILE`** writes the report to `FILE` and prints nothing to
  stdout; `--output -` (the default) writes to stdout. A missing parent
  directory is a tool error (exit 2).
- Exit `0` whenever a report was rendered — regardless of the verdict.
  Exit `2` when the run, its `state.json` or its `result.json` cannot be
  read, or when the run is still in progress (the error points at
  [`status --watch`](#status) instead).
- `--quiet` is a no-op: the rendered document is the result.

## `stop`

```
upgrade-verify stop [--wait] [RUN]
```

Requests that an in-flight run stops. The verb creates a `stop-requested`
marker file in the run's directory. No LXD is contacted, so it is safe
to use from a second terminal while `run` is executing, like
`status --watch`. The pipeline observes the
marker at its checkpoints (the phase-loop head, the upgrade poll-tick
head, the upgrade attempt-loop head *before* any retry snapshot
restore, the health-probe loop head, and inside the no-timeout flavour
phase — between its steps and on every streamed output chunk, where
the raise kills the apt command in the container instead of waiting
for the install to finish) and the run ends cleanly with
verdict `stopped` (exit 1): the container, both snapshots and every
artifact are kept, and `status`/`compare`/`restore`/`clean` compose with
a stopped run as with any finished one.

- **RUN** resolves like every other verb (exact name or unambiguous
  prefix; default: the newest run in the testing directory).
- **Already finished** → reported as such, exit 0, no marker. A stray
  marker in a finished run's directory is harmless.
- **Repeat `stop`** → reports the existing request, exit 0 (the marker
  keeps the first request's timestamp).
- **Run not initialised yet** (the directory exists but `state.json`
  is not written) → retried briefly, then
  *"run \<id\> has not initialised its state yet — try again"*, exit 2.
- **Stale run** (the process recorded as `pid` in the run's very first
  state write is gone) → *"the run process (pid N) is gone — state
  stale; use `upgrade-verify clean [RUN]`"*, exit 2, no marker. A
  permission error from the liveness probe means the process exists
  under another user: the request is recorded normally.
- **`--wait`** blocks until the run finishes (the same poll shape as
  `status --watch`; Ctrl-C stops waiting, exit 0 — the marker stays and
  the run still honors it) and reports the verdict. The exit code stays
  0: the *request* succeeded; the run's own exit code belongs to `run`.
- **The detached in-guest upgrade subject may keep running** — the
  stop ends the verification run, not the process inside the container.
  Follow up with `upgrade-verify restore pre` to inspect the
  pre-upgrade system, or `upgrade-verify clean [RUN]` to remove the
  container (and the subject with it).

## `clean`

```
upgrade-verify clean [RUN]
upgrade-verify clean --all
upgrade-verify clean --force
upgrade-verify clean --cache
upgrade-verify clean --dry-run
```

Removes LXD resources; it never touches other projects (all operations are
scoped to the tool project) and never deletes the run directories on disk —
the recorded evidence stays inspectable with `status`/`compare` afterwards.

- **Run-scoped (the default)** — removes the target run's instance and,
  with it, its snapshots (deleting an LXD instance removes its snapshots;
  there is no separate snapshot entity). Afterwards the project is deleted
  when it has become empty; otherwise it is kept and the remaining
  instances are named. The target run defaults to the newest one in the
  testing directory, like `status`/`restore`/`compare`.
- **`--all`** — whole-project teardown: every instance in the tool project,
  then the project. The project name comes from the testing directory's
  manifest (`lxd.project`; a missing default-location manifest falls back
  to the default project name), so this works on a directory that never
  hosted a run. Cannot be combined with a `RUN` argument.
- **`--force`** — the escape hatch: a raw `?force=1` project deletion
  (like `lxc project delete -f`) that removes the project and everything
  in it in one step, skipping the per-instance deletion. Cannot be combined
  with a `RUN` argument.
- **`--cache`** — additionally removes the tool's cached seeded images
  (every local image whose alias carries the tool's `uv-seed-` prefix;
  the flavour phase publishes them — see
  [instances.md](instances.md#the-seeded-image-cache)). Composable with
  `RUN`, `--all` and `--force`. **Plain `clean` — run-scoped, `--all`,
  `--force` — always keeps them**: the images live in the LXD image store
  the tool project shares, not in the project itself, so they survive
  project teardown, and the point of the cache is to outlive individual
  runs and projects. `--cache` is the explicit opt-in.
- **`--dry-run`** — lists what would be removed (instances with their
  status and snapshots, and whether the project would be deleted or kept)
  and changes nothing.
- **Idempotent** — an absent project, or a run whose instance is already
  gone, is reported and exits 0.

## Run artifacts

Every run writes its artifacts under `<testing-dir>/runs/` — that directory
is created inside the `--dir` testing directory on the first run. Each run
owns a directory `<base>-<kind>[-<flavor>]-<timestamp>/` (base derived
from the image, e.g. `noble`; kind from the manifest, e.g.
`noble-lts-2026-12-11T09-42-11`; for `upgrader: local` runs, which carry
no `kind`, the segment is the literal upgrader name `local`, e.g.
`noble-local-2026-12-11T09-42-11`; a set `flavor` adds its id verbatim
between the kind and the timestamp, e.g.
`noble-lts-ubuntu-server-2026-12-11T09-42-11`) containing:

- **`state.json`** — run id, the running process's `pid` (written in
  the very first state write — `stop`'s stale-run check), the run's own
  CLI invocation (`upgrade-verify` plus every flag and value as given,
  global flags before or after the verb included), manifest
  path/sha256, project/pool/instance,
  start/finish times, per-phase
  `{id, status, started_at, finished_at, duration, error, budget}` —
  `budget` being the phase's real timeout budget in seconds, recorded
  at run start so `status` renders the running phase's
  `elapsed / budget` without the manifest (`null` for the
  timeout-less flavour phase) — and the
  verdict; atomically replaced on every transition. The provision phase
  records the base image fingerprint LXD resolved (`base_image_fingerprint`)
  and, for runs with a flavour, the seeded-image cache lookup outcome
  (`flavour_cache`: hit/miss, the cache alias, the cached image's
  fingerprint); the flavour phase adds `published` to it and records the
  flavour seed; the preconditions phase records the sources record
  (requested changes + effective pocket/component set) and, for a
  `kind: devel` run, the release-prompt outcome (`release_prompt`: the
  path, whether it changed and the value set); the snapshot
  phases record
  `snapshots.pre`/`snapshots.post` (name + creation time — the `restore`
  references); the upgrade phase records `upgrade` (argv/cwd/env,
  no-op-detection mode, `attempts_used`, `retried`, `exit_code`, one entry
  per attempt) and `subject` (the tested subject's identity — see the
  `subject/` bullet below); the health probe records `health_probe`; the
  pre-upgrade assertions phase records `pre_upgrade_assertions` (one
  entry per declared pre-upgrade assertion); the checks phase records
  `checks`/`assertions` (one entry each with status
  and detail).
- **`events.jsonl`** — append-only event log: `phase` transitions, `log`
  progress lines, `substep` lines for the upgrade's sub-steps (parsed from
  the upgrader's `main.log`), and the final `run` event carrying the
  verdict. The provision/baseline download-progress lines are `substep`
  events too, distinguished from the upgrade's discrete sub-steps by an
  optional `"progress": true` key: they repeat and each supersedes the
  last, so the live checklist rewrites them as one in-place line and a
  full render keeps only the last one.
- **`manifest.yaml`** — the run's archived copy of its manifest file,
  written at run start from the exact bytes hashed into `state.json`'s
  `manifest.sha256` — before the first state write, so even an
  early-aborted run has it. CLI overrides (`--project`, `--arg`,
  `--pool`) are not part of it; they live in the resolved plan, not in
  the file.
- **`result.json`** — the verification result (written whenever the run
  finishes — a `stopped` run included): `schema_version`, the tool
  version, run id, timestamps, the run's CLI invocation (passed through
  from `state.json`), environment metadata
  (LXD version, project/pool/instance, architecture, image
  string/server/alias), `base`/`target` (release + codename), the
  `upgrader` command record, the `subject` identity (passed through from
  `state.json`), `flavour_cache` (whether the flavour seed was served
  from the seeded-image cache or installed — and published back; `null`
  when no flavour is configured), `upgrades` (attempts, retried), the
  individually reported `checks` and `assertions` (both checkpoints'
  entries in evaluation order, ids prefixed `pre_upgrade.`/
  `post_upgrade.`), `verdict`, `errors`,
  `snapshots` and `artifacts` paths. Each `errors` entry names the
  phase it belongs to, except a clean-stop reason (`stopped`,
  `no_upgrade`), which is run-level and carries `"phase": null` — no
  phase is at fault there (only a Ctrl-C additionally fails the
  in-flight phase with the interrupt error). Together with `state.json`
  and the archived `manifest.yaml`, this file is the [`report`](#report)
  verb's input.
- **`stop-requested`** — the `stop` verb's marker (inc. "stop"):
  existence-only, recording the first request's timestamp. The pipeline
  observes it at its checkpoints and ends the run with verdict
  `stopped`; a marker stranded in a finished run's directory is
  harmless.
- **`states/pre.json` / `states/post.json`** — the collected instance
  states around the upgrade (parsed `/etc/os-release`, every apt sources
  file, the dpkg package set with status abbreviations, the `Essential:
  yes` and the explicitly-installed packages) — the checks' and
  `compare`'s input.
- **`subject/`** — the tested subject's identity artifacts, recorded at
  delivery/launch time so a finished run is reproducible. For
  `upgrader: local`, `subject/local.diff` stores the checkout's `git
  diff` when the tree is dirty (alongside the identity in `state.json`:
  the git repo/commit/branch/dirty flag plus a deterministic sha256
  content digest of the delivered payload — best-effort, so a non-git
  checkout or a missing `git` records the digest only; capture never
  fails the run). For `published`/`proposed` there is no file here — the
  identity is the installed `do-release-upgrade` package version +
  channel, recorded in `state.json`'s `subject` field.
- **`logs/`** — captured command output per phase: `baseline.log`
  (apt update + full-upgrade), `flavour.log` (the flavour phase's
  debconf preseed and seed install; absent when a seeded-image cache
  hit skipped the install), `packages.log`,
  `sources.log` (PPA additions), `sources.before.txt` /
  `sources.after.txt` (snapshots of the deb822 sources file around the
  change), `release-upgrades.before.txt` / `.after.txt` (the
  `/etc/update-manager/release-upgrades` policy file around the
  `kind: devel` `Prompt=normal` rewrite; absent for other kinds),
  `reboot.log`, one `hooks/<phase>.<n>.log` per hook command, and
  — one directory per upgrade attempt, the final attempt included —
  `attempt-N/{rc, preflight.log, main.log, apt.log, apt-term.log,
  uv-stdout.log}` (plus `dpkg-progress.log` when the upgrader wrote those;
  `preflight.log` only for the published/proposed subjects).
  `rc` is the detached runner's recorded exit code (or `unknown (…)` with
  the reason when it was unrecoverable); the log files are pulled from the
  instance's root fs, which survives instance stops, so a dead attempt's
  evidence is still archived (VM caveat:
  [instances.md](instances.md#vm-specifics)).

The provisioned instance gets a unique per-run name (recorded in
`state.json`), is created in the tool project on the resolved pool, and its
base codename is read from the instance's `/etc/os-release` and recorded in
the run state.

## Examples

The core workflow — validate, run, follow:

```
upgrade-verify run --dry-run      # validate the manifest and print the resolved plan
upgrade-verify run                # run a verification end-to-end
upgrade-verify status --watch     # follow the live checklist from a second terminal
```

More targeted invocations:

```
upgrade-verify status --json                 # a run's state.json, machine-readable (once, with --watch)
upgrade-verify report                        # the newest finished run as Markdown, on stdout
upgrade-verify report --output run.md        # …written to a file instead
upgrade-verify run --quiet                   # no live checklist or banner — just the final summary
upgrade-verify run --verbose                 # the resolved plan and diagnostics, on stderr
upgrade-verify stop --wait                   # request the newest run to stop; wait for its verdict
upgrade-verify restore pre --run noble-lts   # --run: the flag form of the positional RUN
upgrade-verify clean --all --dry-run         # list what a whole-project clean would remove
```
