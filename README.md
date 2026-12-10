# upgrade-verify

`upgrade-verify` is a standalone, YAML-manifest-driven CLI tool that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXC container,
isolated in its own LXD project. It prints a human-readable summary, writes a
JSON result, shows a real-time checklist, and supports restoring/comparing
pre/post states of the upgraded container.

> **Status: increment 3.** The CLI parses all verbs/flags, the tool
> configuration resolves pool/socket/project, and `run --dry-run` loads,
> validates and prints a fully resolved plan. The LXD wrapper
> (`upgrade_verify.lxd`) bootstraps the tool project and probes snapshot
> capability, and `clean` tears the project down (scaffolding scope:
> the project's instances, then the project; `--force` force-deletes
> it). Real runs and the remaining verbs (`status`, `restore`,
> `compare`) are not implemented yet — each exits with code 2 and a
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
command — use `--arg=VALUE` for values starting with `-`).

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
client (`tests/fake_lxd.py`). The `smoke`-marked test bootstraps a
*unique temporary* project (never the default `upgrade-verifications`
project, never the user's other projects), points the tool state at a
temp directory, asserts the capability probe passes on the zfs pool,
runs `clean` end-to-end and verifies the host is exactly as it found it.
It is self-cleaning even on failure.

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
