# upgrade-verify

`upgrade-verify` verifies a single Ubuntu release upgrade end-to-end inside a
disposable [LXD](https://linuxcontainers.org/lxd/) container — or, with one
manifest line, a full virtual machine — isolated in its own tool-managed LXD
project.

You describe the verification in a small YAML manifest: the image to start
from, the upgrader to run (the published `do-release-upgrade`, one from
`-proposed`, or a local `ubuntu-release-upgrader` checkout), the apt sources,
packages and flavour to precondition, and what the resulting system must look
like. The tool provisions a throwaway instance, walks a fixed 16-phase
pipeline around the upgrade, streams a live checklist, and finishes with a
verdict, a JSON result, and pre/post snapshots you can restore and diff.

## Key features

- **Declarative manifests** — one `upgrade-test.yaml` per testing directory,
  validated fail-fast with path-precise errors; nothing is provisioned until
  the document is fully valid, and `run --dry-run` prints the resolved plan
  without touching LXD.
- **Three upgrade subjects** — `published`, `proposed` and `local` (a checkout
  tarred and pushed into the instance as `/subject`).
- **A fixed, observable pipeline** — the flavour seed (installed unattended,
  cached as a local image per `(base image, flavour)` pair), preconditions,
  baseline, reboot emulation, snapshots, the upgrade itself, a health probe
  and the checks, with per-phase timeouts and upgrade retries from the
  pre-upgrade snapshot. Every transition is persisted, so any process can
  follow a run live.
- **Real verification** — nine fixed checks (release changed, sources
  rewritten, dpkg clean, packages upgraded, reboots, health, upgrade
  log, assertions, flavour seed) plus declarative package/service/
  command assertions, each reported individually
  ([docs/verification.md](docs/verification.md)).
- **Live checklist** — `run` streams phases, the upgrader's sub-steps and
  download progress (the image fetch percent where LXD reports it, the
  baseline's noteworthy apt lines); `status --watch` follows a run from
  a second terminal.
- **Snapshots, restore, compare** — flip the instance between its
  pre/post-upgrade states, or diff the recorded package/sources/os-release
  states without touching LXD at all.
- **Contained cleanup** — every LXD resource lives in one project;
  `clean` removes it run-scoped, whole-project or force-deleted.
- **Container or VM** — `lxd.type: vm` provisions a real Ubuntu boot
  (kernel, initramfs, systemd, cloud-init) when a container is not enough
  ([docs/instances.md](docs/instances.md)).

## Requirements

- Linux host with **LXD** (snap or deb) reachable via its unix socket, and
  membership of the `lxd` group (no root needed). A fresh LXD host may have
  no storage pool or `lxdbr0` bridge yet — run `lxd init` once.
- A **snapshot-capable LXD storage pool**. The tool probes the pool
  empirically at bootstrap and refuses to run on one that cannot
  snapshot/restore. The host default is often `dir`-backed (works, but slow
  and space-doubling); prefer a copy-on-write pool (zfs/btrfs) — see
  [docs/instances.md](docs/instances.md#storage-pools).
- **VM mode only**: `/dev/kvm`, and a pool that supports snapshots of VM
  volumes.
- Python 3.11+. Optional: `distro_info` (deb: `python3-distro-info`) — the
  tool falls back to a built-in release→codename map when it is missing.

## Installation

From a checkout (or an sdist/wheel) with [uv](https://docs.astral.sh/uv/)
(isolated, recommended):

```
uv tool install .
```

or, without uv, with pip:

```
pip install .          # or: python3 -m pip install --user .
```

For development:

```
uv sync
```

`uv sync` creates/updates `.venv` with the project installed editable plus
the `dev` dependency group; run everything through `uv run` — see
[Development](#development).

## Quickstart

LXD must be up first — run `lxd init` once on a fresh host (see
[Requirements](#requirements)). A verification is a testing directory
holding one manifest:

```
mkdir noble-lts && cd noble-lts
cat > upgrade-test.yaml <<'EOF'
image: "ubuntu:24.04"
upgrade:
  kind: lts            # LTS-to-LTS channel of the published upgrader
  upgrader: published
EOF
upgrade-verify run
```

`run` provisions a container from the image, brings it fully up to date,
snapshots it, runs `do-release-upgrade` (non-interactive), snapshots the
result, and checks it — streaming a checklist like:

```
[✓]  1/16  provision container (image: ubuntu:24.04)  done 9.8s
[✓]  4/16  preconditions (sources, packages)  done 4.2s
[✓] 10/16  upgrade (attempts: 1)  done 3m12s
[✓] 15/16  checks + assertions  done 4.1s

== upgrade-verify summary — run noble-lts-2026-12-11T09-42-11 ==
verdict: pass
```

The run directory (under `runs/`) holds everything: state, events, the
collected pre/post states, the upgrader's archived logs and `result.json`.
If your host default pool is not snapshot-capable, point the tool at one
that is: `upgrade-verify run --pool <name>` (or persist it — see
[docs/configuration.md](docs/configuration.md#tool-configuration)).

## Commands

| Command | Purpose |
|---|---|
| `upgrade-verify init` | Scaffold a new `upgrade-test.yaml` (interactive prompts; `--yes` takes the defaults; `--annotated` writes the fully commented template). |
| `upgrade-verify run` | Run a verification: provision, upgrade, check. |
| `upgrade-verify run --dry-run` | Validate the manifest and print the resolved plan; no LXD touched. |
| `upgrade-verify run --project P --arg V` | Override `lxd.project`; append an extra upgrader argument (repeatable). |
| `upgrade-verify status [RUN]` | Render a run's checklist (phases, timings, errors, verdict); `--json` prints the run's `state.json` as machine-readable JSON. |
| `upgrade-verify status --watch` | Re-render every second until the run finishes. |
| `upgrade-verify stop [RUN] [--wait]` | Request that an in-flight run stops at its next checkpoint (verdict `stopped`; `--wait` blocks until it finishes). |
| `upgrade-verify restore {pre,post} [RUN]` | Switch a finished run's instance to its pre/post-upgrade snapshot; `--run RUN` is the flag form of `RUN`. |
| `upgrade-verify restore pre --remove-newer-snapshots` | …deleting newer snapshots first (required on zfs-style pools). |
| `upgrade-verify compare [--json] [RUN]` | Diff a run's collected pre/post states. |
| `upgrade-verify report [--output FILE] [RUN]` | Render a finished run as a self-contained Markdown report (verdict, setup, checks, assertions, reproduce command) — stdout or a file. |
| `upgrade-verify clean [RUN]` | Remove a run's instance (and the project once empty). |
| `upgrade-verify clean --all` / `--force` / `--dry-run` | Whole-project teardown / raw force-delete / list only — the cached seeded images always stay. |
| `upgrade-verify clean --cache` | Also remove the tool's cached seeded images (combine with `RUN`/`--all`/`--force`). |

All verbs accept the global flags `--dir DIR` (testing directory, default:
current directory), `--manifest PATH` (default: `DIR/upgrade-test.yaml`) and
`--pool POOL`, before or after the verb (a value after the verb wins), plus
`--quiet` (silence progress narration; each command's result output and
errors stay), `--verbose` (extra diagnostics on stderr, e.g. the resolved
plan and the resolved run/testing directory — stdout is never touched, so
machine output stays clean) and `upgrade-verify --version`; `--quiet` and
`--verbose` cannot be combined. The optional `RUN` argument names a run
directory (exact name or unambiguous prefix; default: the newest run in the
testing directory).

Exit codes: `0` pass and `no_upgrade`; `1` fail, `stopped` (or the
defensive `aborted`); `2` tool or usage error.

## Verdicts

- **`pass`** — every enabled check and every declarative assertion passed
  (`warn` and `skipped` entries are acceptable); exit code 0.
- **`fail`** — a check or assertion failed, a pre-upgrade assertion
  failed (the run ends before the upgrade), or a phase failed (error,
  timeout, instance death); the summary names the failing entries; exit 1.
- **`no_upgrade`** — the subject reported there is nothing to upgrade;
  environmental, not a failure; exit 0.
- **`stopped`** — a stop was requested out of band (`stop` from another
  terminal, or Ctrl-C): a normal finished run keeping the container,
  snapshots and artifacts, but never a pass; the checklist and
  `result.json` say why it stopped; exit 1.
- **`aborted`** — a defensive verdict for a run stopped at a phase with no
  behaviour registered; should not occur with the pipeline complete.

See [docs/verification.md](docs/verification.md) for the checks and
assertions behind the verdict, and the limitations of a `pass` verdict.

## Documentation

| Page | Contents |
|---|---|
| [docs/configuration.md](docs/configuration.md) | Full manifest reference, validation rules and tool configuration (storage pool resolution, `config.toml`). |
| [docs/commands.md](docs/commands.md) | Every verb and flag, exit codes, the pipeline, and the run directory layout. |
| [docs/verification.md](docs/verification.md) | The nine checks, declarative assertions and the five verdicts. |
| [docs/instances.md](docs/instances.md) | Container vs VM (`lxd.type`), sizing, the LXD project bootstrap and the snapshot-capability probe. |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Prerequisites, common failures and the honest limitations. |

## Limitations (summary)

A `pass` verdict means the upgrade worked inside a disposable container (or
VM) on that image, that day, with that upgrader build — read
[docs/troubleshooting.md](docs/troubleshooting.md#limitations-of-a-pass-verdict)
before trusting a green result. In short:

- A container is not a real machine: no kernel, initramfs, GRUB or actual
  boot; the "reboot" is a stop/start emulation. VM mode adds the real boot
  path (kernel, initramfs, systemd, cloud-init) but its reboot is still a
  stop/start, not a guest-initiated one.
- Interactive UX is not covered: v1 runs only
  `DistUpgradeViewNonInteractive` (confirmations auto-answered, conffile
  prompts auto-answered "no").
- Flavour testing is approximate; snapd is unreliable in containers; PPAs
  are removed by the upgrader unless `--allow-third-party` is passed via
  `upgrade.args`; results are point-in-time; the `local` subject skips the
  `do-release-upgrade` fetch/packaging wrapper.

## Development

```
uv sync                          # create/update .venv (project + dev group)
uv run pytest -q                 # unit tests (no LXD; smoke deselected)
uv run pytest -m smoke -q        # real-LXD container smokes (opt-in)
uv run pytest -m smoke_vm -q     # the real-LXD VM smoke (opt-in)
uv run upgrade-verify --help     # the CLI, straight from the checkout
```

The unit suite is hermetic (a fake pylxd client, fixture logs, fabricated run
directories). The opt-in smokes use unique temporary projects, install a stub
upgrader instead of a real release upgrade, and leave the host exactly as
they found it.

## Contributing

Bug reports and patches are welcome. Changes should pass the existing test
suite (`uv run pytest -q`), and every manifest example in the documentation
is validated by `tests/test_docs.py`, so a documentation edit that breaks
the schema fails the suite. Releases follow [RELEASING.md](RELEASING.md).

## License

GPL-3.0-or-later — see [LICENSE](LICENSE). The tool drives
`ubuntu-release-upgrader` subjects and is maintained independently.
