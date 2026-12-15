# Configuration

A verification run is described by a manifest file, `upgrade-test.yaml`,
auto-discovered in the *testing directory* (the `--dir` flag, default: the
current directory; `--manifest` points elsewhere). The document is validated
fail-fast: every problem is reported with a JSON-pointer-style path and
nothing is provisioned until it is fully valid. CLI flags override manifest
fields where noted.

The manifest describes *what to verify*; *where* it runs (the LXD storage
pool) is tool configuration, resolved per host — see
[Tool configuration](#tool-configuration) at the end of this page.

## Example manifests

### Published upgrader (annotated)

Every field below is optional except `image` and `upgrade`; the comments
give the default.

```yaml
lxd:
  project: upgrade-verifications   # optional; default "upgrade-verifications"
  type: container                  # container (default) | vm
image: "ubuntu:24.04"              # required
upgrade:
  kind: lts                        # lts | devel (required for published)
  upgrader: published              # published | proposed | local
  args: ["--allow-third-party"]    # extra argv, appended verbatim
flavor: ubuntu-desktop             # optional flavour profile id
sources:
  pockets: [release, updates, security]   # the complete set; omit → image default
  components: [main, restricted, universe, multiverse]
  ppas: []                         # e.g. "ppa:ubuntu-toolchain-r/test"
  mirror: ~                        # archive mirror override
  proxy: ~                         # apt proxy (written as an apt conf snippet)
packages:
  install: []                      # additive beyond the flavour seed
  remove: []
  hold: []
hooks:
  after_provision: ["echo provisioned"]
  after_baseline: []
  after_upgrade: ["echo upgraded"]
checks:
  enabled: all                    # "all" or a list of check ids (never empty)
  exclude: ~                      # ids "all" runs without (only with enabled: all)
assertions:
  expected_target: resolute        # warn on mismatch (fail with strict: true)
  strict: false
  pre_upgrade:                     # evaluated after the baseline, before the upgrade
    packages_present: [ubuntu-desktop]
    packages_absent: [cups]
    services_active: [NetworkManager]
    commands:
      - run: "test -f /etc/foo"
  post_upgrade:                    # the post-upgrade assertions
    packages_present: [ubuntu-desktop]
    packages_absent: []
    essential_preserved: true      # default; false skips the check
    services_active: [NetworkManager]
    commands:
      - run: "lsb_release -cs"
        expect_rc: 0
        expect_stdout_contains: resolute
timeouts:
  baseline: 30m                    # duration strings: 90s, 30m, 4h, 1h30m
  upgrade: 4h                       # PER ATTEMPT (worst case: (1+retries)×)
  hook: 10m
  probe: 5m
retries: 0                        # upgrade-phase retries (snapshot restores)
```

### Local upgrader checkout

To test a `ubuntu-release-upgrader` **checkout** — e.g. a bugfix branch —
use `upgrader: local`: drop `kind` (forbidden for `local`; the checkout's own
`DistUpgrade.cfg` decides the target) and point `local.dir` at the checkout:

```yaml
image: "ubuntu:24.04"
upgrade:
  upgrader: local
  local:
    dir: /abs/host/checkout       # required, absolute path to the checkout
    script: DistUpgrade/dist-upgrade.py   # optional; this default
    datadir: data                 # optional; this default
```

The checkout is tarred (`DistUpgrade/`, `data/` and `do-release-upgrade`,
whichever exist), pushed into the instance as `/subject`, and its
`dist-upgrade.py` runs from `/subject/<datadir>`. The checkout's
`<dir>/<datadir>/DistUpgrade.cfg` must exist and list the image's base
codename in `Sources:From` — a local run that could only be a no-op is
rejected at manifest load, not mid-run.

At delivery time the run records the checkout's identity in its
`state.json` (`subject`): the git repo URL, commit, branch and dirty
flag (when the checkout is a git repository) plus a deterministic sha256
content digest of the delivered payload — identical content digests
identically however file metadata differs. A dirty checkout's `git diff`
is stored as `subject/local.diff` in the run directory, so the exact
tested tree is reconstructible (commit + diff); untracked files are
covered by the digest but not by the diff. Capture is best-effort and
read-only over the checkout: a non-git checkout (or a missing `git`
binary) records the digest only, and identity capture never fails the
run. For `published`/`proposed` the recorded identity is instead the
installed `do-release-upgrade` package version + channel (see
[commands.md](commands.md#run-artifacts)).

## Manifest reference

### `lxd`

| Field | Default | Meaning |
|---|---|---|
| `lxd.project` | `upgrade-verifications` | The dedicated LXD project every operation is scoped to. |
| `lxd.type` | `container` | `container` or `vm` — provision a LXD virtual machine instead (see [instances.md](instances.md)). |

The storage pool is tool configuration, resolved per host (see
[Tool configuration](#tool-configuration)). The manifest has no
`lxd.storage`/`lxd.pool` field. A manifest that sets such a field is
rejected with a hint.

### `image` (required)

An `[remote:]alias` reference. The remote must be `ubuntu` (the default when
omitted), `ubuntu-daily`, or a full simplestreams URL
(`https://cloud-images.ubuntu.com/releases/:24.04`). The base release is
*derived* from an `XX.YY` alias (e.g. `24.04` → noble) — there are no `base`,
`arch` or `target` fields. The architecture is whatever the LXD host
provides and is recorded in the result. The destination release is chosen by
the upgrader, never declared.

An alias that does not encode a release number (e.g. `devel`) resolves no
base codename; with `upgrader: local` that downgrades the `Sources:From`
check to a load-time warning instead of an error.

### `upgrade` (required)

- **`upgrader`** (required): `published` runs `do-release-upgrade`
  (LTS-to-LTS channel by default), `proposed` runs `do-release-upgrade -p`
  (upgrader from `$distro-proposed`), `local` tars the checkout, pushes it
  into the instance and runs its `dist-upgrade.py`.
- **`kind`**: `lts` or `devel` — required for `published`/`proposed`
  (`devel` adds `-d`), forbidden for `local` (the checkout's own
  `DistUpgrade.cfg` decides the target), and `devel` + `proposed` is invalid
  (mirroring `do-release-upgrade`'s `-d`/`-p` exclusivity). A `devel` upgrade
  sets `Prompt=normal` in the instance's
  `/etc/update-manager/release-upgrades` before the upgrade: an LTS base
  ships `Prompt=lts`, which makes `do-release-upgrade -d` refuse to offer
  the devel release. The preconditions phase rewrites the uncommented
  `Prompt=` line in place (comments are preserved; a missing file is created
  with a `[Default]` section) and snapshots the file before/after to
  `logs/release-upgrades.before.txt` / `.after.txt`.
- **`args`**: extra argv, appended verbatim *after* the derived flags.
  Overriding the frontend through them is unsupported.
- **`local`**: required iff `upgrader: local`, forbidden otherwise. Fields:
  `dir` (required, absolute host path), `script` (default
  `DistUpgrade/dist-upgrade.py`) and `datadir` (default `data`).
  `<dir>/<datadir>/DistUpgrade.cfg` must exist and list the image's base
  codename in `Sources:From`.
- There is **no `frontend` field** (v1 decision): the tool always passes
  `DistUpgradeViewNonInteractive` — the only frontend that is safe unattended.

The `kind`/`upgrader` matrix and the resulting subject command:

| `upgrader` | `kind` | Command run inside the instance |
|---|---|---|
| `published` | `lts` | `do-release-upgrade -f DistUpgradeViewNonInteractive` |
| `published` | `devel` | `do-release-upgrade -f DistUpgradeViewNonInteractive -d` |
| `proposed` | `lts` only | `do-release-upgrade -f DistUpgradeViewNonInteractive -p` |
| `local` | forbidden | `python3 /subject/<script> --datadir=. --frontend=DistUpgradeViewNonInteractive --disable-gnu-screen`, from `/subject/<datadir>` |

### `flavor`

A semantic profile realized from a small built-in flavour→seed table:
`ubuntu-desktop`, `ubuntu-server`, `kubuntu`, `lubuntu`, `xubuntu`,
`ubuntu-mate`, `ubuntu-budgie`, `ubuntu-studio` (→ `ubuntustudio-desktop`),
`ubuntu-unity`, `ubuntukylin`, `ubuntucinnamon`; short ids map to their
`-desktop` seed. An id the table does not know is installed as the package
name verbatim — that is the override path. Selecting a flavour implies the
`flavor_seed_preserved` check.

The id also lands verbatim as a segment of the run directory's name
(`<base>-<kind>[-<flavor>]-<timestamp>`, see
[commands.md](commands.md#run-artifacts)), so it must be safe in a path
segment: it starts with a letter or digit and continues with letters,
digits, `.`, `_` or `-`. Anything else is rejected at manifest load with
a path-precise error — the value is not sanitized. The rule is
deliberately conservative (it accepts every built-in id above): it is a
directory-naming constraint, not a Debian package-name validator, so an
override seed id outside this shape is rejected.

The seed install is its own pipeline phase (phase 2, `flavour`,
immediately after `provision` and before the `after_provision` hooks
and `preconditions`) with **no timeout**: it runs unattended
(`DEBIAN_FRONTEND=noninteractive`, a debconf preseed of the desktop
seeds' classic askers and `--force-confdef`/`--force-confold` dpkg
options, all captured to `logs/flavour.log`) and streams its apt
progress like the baseline does; Ctrl-C interrupts it immediately,
and `stop` lands on the next streamed output chunk (which kills the
apt command in the container) or between the phase's steps. After
a successful install the instance is published as a local **seeded
image** keyed by `(base image fingerprint, flavour, instance type)`,
captured before any hook touched the instance, so a later run with the
same pair provisions from it, skips the install and applies its hooks
exactly once — the run's state records the cache hit or miss under
`flavour_cache`. See
[instances.md](instances.md#the-seeded-image-cache) for where the
images live, the invalidation key and `clean --cache`.

### `sources`

Applied to the instance's deb822 file
(`/etc/apt/sources.list.d/ubuntu.sources`; the legacy one-line
`sources.list` layout is not supported):

- **`pockets`** — the complete pocket set the instance must have: missing
  suites are added, suites outside the list are removed. The pocket
  `release` is the bare codename suite; every other pocket `p` is the
  `<codename>-<p>` suite. Adding targets the canonical stanza (`security`
  → the `security.ubuntu.com` stanza, anything else → the
  `archive.ubuntu.com`/`ports.ubuntu.com` stanza); removal drops the suite
  from every stanza, and a stanza left without suites disappears. Omit the
  field to keep the image's set. Valid values: `release`, `updates`,
  `security`, `backports`, `proposed`.
- **`components`** — the complete component set: every stanza that declares
  `Components` gets exactly this list. Omit the field to keep the image's
  set. Valid values: `main`, `restricted`, `universe`, `multiverse`.
- **`ppas`** — added via `add-apt-repository --yes --no-update` inside the
  instance (`software-properties-common` is installed first when missing).
- **`mirror`** — rewrites the URIs of the official Ubuntu stanzas
  (archive/security/ports hosts) to the given mirror.
- **`proxy`** — written as an apt conf snippet to
  `/etc/apt/apt.conf.d/99upgrade-verify-proxy` (both `Acquire::http::Proxy`
  and `Acquire::https::Proxy`).

Both `pockets` and `components` are effective-set lists: when present,
each must be a non-empty list of unique, known values — there is no
additive form, and an absent field (not an empty list) is how the image's
set is left untouched.

The instance's sources are snapshotted to `logs/sources.before.txt` /
`.after.txt`, and the effective pocket/component set is read back and
recorded in the run state.

### `packages`

Unattended `apt-get -y install` / `apt-get -y remove` plus `apt-mark hold`
(with an `apt-get update` first), applied before the baseline. Install is
additive beyond the flavour seed.

### `hooks`

Shell commands run *inside the instance* as root (`sh -c`), bound to the
closed phase set `after_provision`, `after_baseline`, `after_upgrade` (an
unknown phase is rejected). Each hook's exit code and output are captured to
`logs/hooks/<phase>.<n>.log`; a non-zero hook fails the run. The pre-upgrade
snapshot is taken *after* the `after_baseline` hooks — install a stub or
fixtures there.

### `checks`

`enabled: all` (the default) or a list of the fixed check ids (see
[verification.md](verification.md)). An **empty list is rejected**: a
zero-check run must not silently report `pass`. Disabled checks are recorded
as `skipped`.

`exclude` opts checks out of `all` without enumerating the rest: a list of
check ids subtracted from the fixed set. It is only valid with
`enabled: all` (an omitted `enabled` defaults to `all`) — pairing it with an
explicit `enabled` list is an error, and so is excluding every check: a run
must still verify something. A present list must be non-empty (omit the
field to run every check) and name unique known ids. An excluded check is
recorded as `skipped` with an "excluded (`checks.exclude`)" reason, and
`run --dry-run` renders the effective set (`all except [id, …]`).

### `assertions`

Declarative, each reported individually with a `<checkpoint>.`-prefixed
id (`pre_upgrade.packages_present[0]`, `post_upgrade.essential_preserved`).
The block holds two checkpoint sub-blocks plus the two top-level fields
that configure the post-upgrade `release_changed` check:

| Field | Default | Meaning |
|---|---|---|
| `expected_target` | none | Resulting codename to expect; warns on mismatch unless `strict` enforces it (see [verification.md](verification.md#expected_target-warn-vs-strict)). |
| `strict` | `false` | Make an `expected_target` mismatch fail the run. |
| `pre_upgrade` | `{}` | The pre-upgrade checkpoint (see below). |
| `post_upgrade` | `{}` | The post-upgrade checkpoint (see below). |

**`assertions.pre_upgrade`** is evaluated after the baseline phase and
before the upgrade, so a mis-provisioned container fails fast: package
lists are checked against the collected pre-upgrade state
(`states/pre.json` — what the pre-upgrade snapshot captured), services
and commands run live in the instance. Every entry is evaluated first
(evaluate-all-then-abort); if any failed, the run ends with verdict
`fail` **before** the upgrade while the container, the snapshots and
all artifacts are kept. A block with no entries is a no-op.

| Field | Meaning |
|---|---|
| `packages_present` | Packages that must be installed before the upgrade (a held package counts as installed). |
| `packages_absent` | Packages that must not be installed before the upgrade. |
| `services_active` | One live `systemctl is-active` per service. |
| `commands` | One live `sh -c` per entry: `run` (required), `expect_rc` (default `0`), `expect_stdout_contains` (optional). |

Every list inside `pre_upgrade` must be non-empty when present: an
empty list would assert nothing — omit the field instead (the same
rule as `sources.pockets`/`sources.components`). The fields that
configure other checks do not apply at this checkpoint — nothing was
removed yet (`essential_preserved`), and the top-level
`expected_target`/`strict` configure the post-upgrade
`release_changed` check — so all three are rejected inside
`pre_upgrade` with a path-precise error.

**`assertions.post_upgrade`** holds the post-upgrade assertions (their
behavior is unchanged from the previous flat form; see
[verification.md](verification.md#declarative-assertions)):

| Field | Default | Meaning |
|---|---|---|
| `packages_present` | `[]` | Packages that must be installed after the upgrade (a held package counts as installed). |
| `packages_absent` | `[]` | Packages that must not be installed after the upgrade. |
| `essential_preserved` | `true` | No `Essential: yes` and no explicitly-installed package may be removed; `false` skips the check. |
| `services_active` | `[]` | One live `systemctl is-active` per service. |
| `commands` | `[]` | One live `sh -c` per entry: `run` (required), `expect_rc` (default `0`), `expect_stdout_contains` (optional). |

Empty post-upgrade lists stay valid: they assert nothing, exactly like
an omitted field.

### `timeouts`

Duration strings (`90s`, `30m`, `4h`, `1h30m` — bare numbers are rejected):

| Field | Default | Bounds |
|---|---|---|
| `baseline` | `30m` | The baseline phase (apt update + unattended full-upgrade). |
| `upgrade` | `4h` | **Each upgrade attempt**; worst-case wall time is `(1 + retries) × timeouts.upgrade`. |
| `hook` | `10m` | Each hook phase. |
| `probe` | `5m` | The post-upgrade health probe. |

A timed-out phase fails the run. Phases not covered by this block (provision,
preconditions, reboot emulation, snapshots, checks, verdict) have fixed
internal defaults — see the pipeline table in
[commands.md](commands.md#the-pipeline).

### `retries`

Upgrade-phase only, a non-negative integer (default `0`). Each retry
restores the pre-upgrade snapshot *after* archiving the failed attempt's
logs, then re-runs the subject.

## Validation rules (all enforced before any LXD call)

Unknown keys anywhere are rejected with the valid field list (with dedicated
hints for `frontend`, any pool/storage field, the removed `sources`
toggles/`replace`, and the assertion entries that moved into the
`pre_upgrade`/`post_upgrade` sub-blocks); the `kind`/`upgrader` matrix
above; `local` iff
`upgrader: local`; `sources.pockets` / `sources.components`, when present,
must be non-empty, duplicate-free lists of known values; the lists inside
`assertions.pre_upgrade` must likewise be non-empty when present (see
[above](#assertions)); `flavor` must be
a path-safe id (see above); hook phases must be known; `checks.enabled`
must be `all` or a list of known, non-empty
ids; durations must parse; `retries` must be a non-negative integer; the
image reference syntax above; and for `upgrader: local` the
`DistUpgrade.cfg` `Sources:From` check. Errors print one path-precise line
per problem, e.g.
`upgrade.kind: 'devel' is invalid with upgrader 'proposed'`.

## Tool configuration

Tool config and state live in `~/.config/upgrade-verify/` (absolute
`XDG_CONFIG_HOME` overrides the `~/.config` base):

- **`config.toml`** — hand-edited tool settings. Currently one key:

  ```toml
  # ~/.config/upgrade-verify/config.toml
  pool = "workshop"
  ```

- **`state.json`** — tool-written state, currently the snapshot-capability
  probe cache (see [instances.md](instances.md#the-snapshot-capability-probe)).
  Delete the file to force a re-probe.

### Storage pool resolution

The LXD storage pool the tool project uses is resolved per host, in this
order (first non-empty wins):

1. the `--pool` CLI flag;
2. the `UPV_POOL` environment variable;
3. the `pool` key of `~/.config/upgrade-verify/config.toml`;
4. the host default — the root-disk pool of the `default` project's
   `default` profile, queried via LXD.

The run's output names the pool and where it came from. If nothing resolves
a pool (a fresh LXD host with no default-profile root disk), the tool errors
with the three ways to set one.

**Pool guidance**: the host default pool is often `dir`-backed — functional
but slow to snapshot/restore (rsync-based, space-doubling during an
upgrade). If a snapshot-capable copy-on-write pool exists, persist it once
in `config.toml` (above), or pass `--pool <name>` / set `UPV_POOL=<name>`
per invocation. See [instances.md](instances.md#storage-pools) for the full
guidance, including VM sizing.

### LXD socket autodetection

The tool connects to `/var/snap/lxd/common/lxd/unix.socket` (snap install)
when it exists, else `/var/lib/lxd/unix.socket` (deb install). The client
must be trusted (membership of the `lxd` group on the host); an untrusted
client is a clear tool error, not a stack trace.

### Release→codename resolution

`XX.YY` image aliases are resolved to codenames via the system
`distro_info` module when importable, else via a built-in map
(14.04 trusty … 26.04 resolute). The map exists so codename resolution
also works inside a venv without system site-packages, where
`distro_info` is not importable.
