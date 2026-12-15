# Troubleshooting

## Prerequisites checklist

Check these prerequisites. Most run failures are environmental:

1. **LXD is installed and reachable**: `lxc version` works as your user.
   The tool autodetects the socket (`/var/snap/lxd/common/lxd/unix.socket`
   for a snap install, else `/var/lib/lxd/unix.socket`).
2. **Your user is in the `lxd` group** (`id -nG | grep -w lxd`). Root
   access is not required. Without membership in the `lxd` group the
   client is not trusted, and every verb exits 2.
3. **LXD is initialized**: a fresh host may have no storage pool or
   `lxdbr0` bridge yet — run `lxd init` once.
4. **The resolved pool can snapshot/restore** — see below.
5. **VM mode only**: `/dev/kvm` exists and the pool supports snapshots of
   VM volumes.
6. **The manifest validates**: `upgrade-verify run --dry-run` exits 0 and
   prints the resolved plan (this never touches LXD, so it is always safe
   to re-run).

## Common failures

### The storage pool cannot snapshot/restore

```
upgrade-verify: storage pool 'default' (driver 'dir') cannot
snapshot/restore: …
Fix: point the tool at a snapshot-capable pool, e.g.
  upgrade-verify run --pool workshop
or persist it:  echo 'pool = "workshop"' >> ~/.config/upgrade-verify/config.toml
Available pools: default(dir), workshop(zfs)
```

The bootstrap probe proved the resolved pool cannot snapshot/restore. Pick
a pool from the listed ones (copy-on-write pools — zfs/btrfs — are fastest),
pass `--pool <name>`, or persist it in `config.toml`. The probe result is
cached per (LXD version, pool) in `~/.config/upgrade-verify/state.json`;
delete that file to force a re-probe after the pool changed.

### Verdict `no_upgrade` ("no new release found")

`do-release-upgrade -c` reported that no newer release is available from
the image's archive state — environmental, not a failure (exit code 0).
Typical causes: the base image is already the newest release; the target
release has not been announced yet in the meta-release feed your channel
(`lts` vs `devel`) reads; or `-proposed`/`-d` channel specifics. Check the
run's `logs/attempt-1/preflight.log` for the upgrader's own message.

### Verdict `stopped` (a stop was requested)

`upgrade-verify stop` (from another terminal) or Ctrl-C in `run` ended
the run at its next checkpoint — on purpose, so it is not a subject
failure, but the exit code is still 1: CI must not read a stopped run
as a pass. The container, both snapshots and all artifacts are kept, and
the run is inspectable like any finished one (`status`, `compare`;
`result.json`'s `errors` names the stop reason). Follow up with
`upgrade-verify restore pre` or `upgrade-verify clean [RUN]`. Note the
detached in-guest upgrade subject may keep running — the stop ends the
*verification run*, not the process inside the container.

If `stop` prints *"the run process (pid N) is gone — state stale"*,
the run died without finalizing (crash, `kill -9`, host reboot): the
recorded state is stale and the run will never finish — remove the
leftovers with `upgrade-verify clean [RUN]`. The same applies to a run
interrupted by a *second* Ctrl-C during its finalization (the run
directory then has no `finished_at`/`result.json`).

### No download-progress lines (or only a few)

The progress lines during provision, baseline and upgrade are
best-effort narration, not a health signal — silence there is almost
never a problem:

- **Provision shows no `retrieving image: N%` lines** — the percents
  are best-effort. The tool drains the create operation's percent
  readings from LXD's events stream (and still polls the operation
  itself as a fallback), and an already-cached image (a previous run,
  or `features.images=false` sharing the host's image cache) creates
  the instance with nothing to report. An LXD that publishes no
  readings at all, or an events stream that dies mid-download,
  degrades to the same silence. Either way the run is not stuck: the
  next line is the normal "… created — starting" one. A very fast
  fetch can also slip between the ~2 s polls.
- **Baseline looks quiet for a while** — only the noteworthy apt lines
  (`Need to get`, `Get:`, `Fetched`, `Unpacking`, `Setting up`) are
  streamed, plus at most one heartbeat line per ~30 s; long
  `Progress: [ n%]` stretches therefore appear as occasional single
  lines. During a run each streamed line replaces the previous one on
  a single, in-place-updated line (terminal only); `status` shows only
  the latest one under the phase. The complete output of both commands
  is in `logs/baseline.log` regardless.
- **The upgrade's package installation looks quiet** — the upgrader
  forks a pty for apt once it reaches the install, and `main.log`
  goes silent for its whole duration (tens of minutes on a full
  upgrade). The tool tails `/var/log/dist-upgrade/apt-term.log`
  alongside `main.log` and surfaces the package installation live:
  `Unpacking`, `Setting up`, `Preparing to unpack`, `Processing
  triggers`, `Selecting previously …` and `dpkg:`/`dpkg-deb:` lines
  appear as progress sub-steps, at most one per ~2 s poll (only the
  most recent line — the complete record stays the archived
  `logs/attempt-N/apt-term.log`). Downloads are not covered by that
  log (`Get:` lines are absent), and it is not guaranteed to be
  written live — which is why the phase also shows a heartbeat.
- **The upgrade shows `still working — no new log output for …`** —
  that is the heartbeat: whenever neither `main.log` nor
  `apt-term.log` produced a sub-step for ~30 s, one such line is
  emitted (with the elapsed time). It proves the tool is polling, not
  that the upgrade is progressing — a dead container is still caught
  by the container-liveness checks, and the heartbeat never extends
  an attempt deadline. A missing or empty `apt-term.log` still gets
  heartbeats, so the checklist always moves during the install.
- Progress lines never change what a run does: they are `substep`
  events in `events.jsonl`, flagged `"progress": true`, rendered as
  one self-updating line while the run streams and collapsed to the
  last one by `status`; the captured logs, the state and the verdict
  are unaffected by their presence or absence.

### LXD connection and privilege errors

- *"no LXD unix socket found"* — LXD is not installed (or the socket lives
  elsewhere); install/start LXD.
- *"did not trust this client (auth: 'untrusted')"* — add your user to the
  `lxd` group and re-login (`sudo adduser "$USER" lxd`).
- *"cannot derive the host default storage pool"* — the default project's
  default profile has no root disk with a `pool` key (fresh host): run
  `lxd init`, or set the pool explicitly via `--pool`/`config.toml`.
- Project errors ("Only empty projects can be removed") during `clean` —
  use `upgrade-verify clean --all` (removes every instance first), or
  `clean --force` for a raw force-delete.

### PPAs and third-party sources

The upgrader **removes PPAs** unless `--allow-third-party` is passed — the
upstream `do-release-upgrade` default the tool reproduces. Add it to
`upgrade.args` (or `run --arg --allow-third-party`) when the verification
should keep them. The tool's own `sources.ppas` entries are applied to the
*base* system before the upgrade; whether they survive it is the upgrader's
decision. Third-party `.list`/`.sources` files outside the deb822
`ubuntu.sources` file are collected in the pre/post states and show up in
`compare`, but the tool's `sources` block only edits the deb822 file.

### Restoring on a copy-on-write pool

`restore pre` fails with *"cannot be restored due to subsequent
snapshot(s)"* on zfs-style pools: the pool refuses to roll back past the
newer `post-upgrade` snapshot. Re-run with
`upgrade-verify restore pre --remove-newer-snapshots` (deletes the run's
newer snapshots first; the recorded states stay on disk). On `dir` pools
`pre`/`post` flip freely — see
[instances.md](instances.md#storage-pools).

### Manifest validation errors

Every issue prints one path-precise line, e.g.
`upgrade.kind: 'devel' is invalid with upgrader 'proposed'`. The full field
reference, the `kind`/`upgrader` matrix and the validation rules are in
[configuration.md](configuration.md). Common ones: `frontend` and
pool/storage fields in the manifest (these were removed or moved to tool
config; the error text says where they went); `checks.enabled: []` and an
all-excluding `checks.exclude` (a zero-check run must not silently report
`pass`); the removed `sources`
toggle vocabulary (`pockets: {enable: …}`, `components: {enable: …}`,
`replace`) — the error text names the effective-set form to use instead;
a local checkout whose
`<datadir>/DistUpgrade.cfg` does not list the image's base codename in
`Sources:From`.

## Limitations of a `pass` verdict

Read this before trusting a green result:

- **A container is not a real machine.** There is no kernel, initramfs,
  GRUB or actual boot: the "reboot" is a container stop/start emulation
  (which does clear `/run`, satisfying the upgrader's reboot-required
  guard, but exercises none of the boot path). A kernel or boot-time
  regression invisible to userspace checks will not be caught. VM mode
  ([`lxd.type: vm`](instances.md)) adds the real boot path (kernel,
  initramfs, systemd, cloud-init), though its "reboot" is still a
  stop/start, not a guest-initiated one.
- **Interactive UX is not covered.** v1 runs only
  `DistUpgradeViewNonInteractive`: every confirmation is auto-answered
  yes, conffile prompts are auto-answered "no", and no TTY interaction
  happens (the text/GTK/KDE frontends are unsupported). Conffile-prompt
  behaviour and any interactive flow are therefore unverified.
- **Flavour testing is approximate.** A plain Ubuntu container given a
  desktop seed metapackage is not a desktop install; the
  `flavor_seed_preserved` check proves the seed survived, nothing more.
- **snapd is unreliable in containers**; the health probe accepts a
  `degraded` systemd state, so a failed non-essential unit does not fail
  the run — including snapd units.
- **PPAs are removed** by the upgrader unless `--allow-third-party` is
  passed (via `upgrade.args`) — the upstream default the tool reproduces.
- **Results are point-in-time.** They describe exactly that image (by
  alias and server), that day's archive state and that upgrader build;
  re-running later may differ. The recorded `environment` block (image
  string/server/alias, LXD version, architecture) is the provenance to
  cite. A daily image moves under the same alias.
- **The local subject skips the fetch/packaging wrapper.**
  `upgrader: local` tests `dist-upgrade.py` from a checkout directly — the
  `do-release-upgrade` download/gpgv-verification path is not exercised by
  it (use `upgrader: published` for that).
- **Snapshot pool requirements.** Snapshots and restores need a pool that
  actually supports them; the bootstrap probe verifies this empirically and
  the tool refuses to run otherwise. `dir`-backed pools work but
  snapshot/restore slowly (rsync-based, space-doubling); a copy-on-write
  pool (zfs/btrfs) is much faster — but zfs cannot roll an instance *back
  past a newer snapshot*, which limits the pre/post flipping on it (see
  [instances.md](instances.md#storage-pools)).
