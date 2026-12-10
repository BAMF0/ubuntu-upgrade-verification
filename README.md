# upgrade-verify

`upgrade-verify` is a standalone, YAML-manifest-driven CLI tool that verifies a
single Ubuntu release upgrade end-to-end inside a disposable LXC container,
isolated in its own LXD project. It prints a human-readable summary, writes a
JSON result, shows a real-time checklist, and supports restoring/comparing
pre/post states of the upgraded container.

> **Status: increment 2.** The CLI parses all verbs/flags, the tool
> configuration resolves pool/socket/project, and `run --dry-run` loads,
> validates and prints a fully resolved plan. Real runs and the other
> verbs (`status`, `restore`, `compare`, `clean`) are not implemented yet —
> each exits with code 2 and a "not implemented" message.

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

## Tests

```
.venv/bin/pytest -q
```

Tests are unit-only and never talk to LXD.

## Configuration

- Tool config/state lives in `~/.config/upgrade-verify/` (`config.toml`);
  `XDG_CONFIG_HOME` is honoured.
- LXD storage-pool resolution order:
  `--pool` flag > `UPV_POOL` env var > `pool` key in `config.toml` > host
  default (the root-disk pool of the default project's default profile,
  queried via LXD; used when nothing else is configured).
- LXD socket autodetect: prefer `/var/snap/lxd/common/lxd/unix.socket` (snap)
  when it exists, else `/var/lib/lxd/unix.socket` (deb).
- All LXD operations run in the project `upgrade-verifications` (default).

Example `~/.config/upgrade-verify/config.toml`:

```toml
pool = "workshop"
```

Requirements: Python 3.11+, an LXD host reachable via its unix socket, and
membership of the `lxd` group (no root needed).
