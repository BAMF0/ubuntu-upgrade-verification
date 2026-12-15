# Instances: containers, VMs and LXD

By default the tool verifies inside an LXC **container**. Setting
`lxd.type: vm` in the manifest provisions a LXD **virtual machine** instead
— a real Ubuntu boot (kernel, initramfs, systemd, cloud-init) that exercises
the boot path a container cannot:

```yaml
lxd:
  project: upgrade-verifications
  type: vm
image: "ubuntu:24.04"
upgrade:
  kind: lts
  upgrader: published
```

Everything else in the manifest works identically (hooks, sources, checks,
retries); the differences are in provisioning, restores and log collection.

## Container vs VM

| | Container (`lxd.type: container`, the default) | VM (`lxd.type: vm`) |
|---|---|---|
| Boot path | none — shares the host kernel | real boot: kernel, initramfs, systemd, cloud-init |
| Provisioning | create + start; exec works immediately | create with pinned sizing; wait for the LXD agent (~10–15 s), then for first-boot cloud-init (~60 s; growpart grows the root disk) |
| Reboot emulation | stop/start (clears `/run`, satisfying the upgrader's reboot-required guard) | same stop/start — a real guest-initiated `systemctl reboot` is a possible follow-up, not v1 |
| Snapshot restore | passed through; a running container stays Running (LXD restarts it, wiping `/run`) | the tool always **stops** the VM, restores, then starts it again and waits for the agent |
| Post-mortem logs | pullable from a *stopped* container (host-side rootfs read) | only while *running and agent-alive*; a dead VM gets one bounded restart attempt, else a clear warning |
| Sizing | image defaults | **20 GiB root disk, 4 GiB memory** (fixed, not manifest-configurable in v1) |
| Extra host needs | — | `/dev/kvm`; a pool that supports snapshots of VM volumes |

## VM specifics

- **Fixed sizing, not manifest-configurable in v1**: the VM is created with
  a 20 GiB root disk (pinned on the root device) and 4 GiB of memory. Stock
  VM images ship a ~2.5 GiB root disk and under 1 GiB of RAM — far too
  small for a release upgrade. First boot's cloud-init (growpart) grows the
  root partition to the pinned size; provisioning waits for it to finish.
- **The LXD agent gate**: exec and the files API do not work until the
  agent answers (~10–15 s after every VM start). The tool absorbs this wait
  after every start, so callers never branch on the instance type.
- **Restores stop the VM.** Restoring a snapshot on a *running* VM
  "succeeds" but leaves the guest Running-but-agent-dead, so the tool
  always stops the VM first, restores, then starts it again and waits for
  the agent — a running VM comes back booted and agent-alive, a stopped VM
  is only restored. This applies to upgrade retries and the `restore` verb
  alike. A stateless snapshot of a running VM captures the host-side disk,
  so the tool flushes the guest (`sync`) before snapshotting.
- **Logs of a dead VM are best-effort.** The LXD files API only works on a
  *running, agent-alive* VM — unlike a stopped container, whose rootfs the
  host can still read. When an attempt's logs must be archived from a
  stopped or hung VM, the tool attempts one bounded restart and then pulls
  them; a VM that cannot be revived yields a clear warning instead (the
  attempt's `rc` record is still archived — it is written host-side).
- **Pool sizing**: a VM is sparse but large — the 20 GiB root disk, a
  ~600 MiB cached qcow2 image (downloaded once per pool, then reused), and
  real upgrade payloads of several GiB. Give the pool headroom for at least
  run + snapshots; VMs kept for inspection accumulate on the pool until
  `clean` removes them.

## The LXD project bootstrap

All LXD operations run in a dedicated, tool-managed project (`lxd.project`,
default `upgrade-verifications`). On first use the tool creates it with
`features.images=false` (shared global image cache),
`features.networks=false` (host `lxdbr0`) and `features.profiles=true`,
then configures the project's otherwise-empty `default` profile: `root`
disk on the resolved storage pool and `eth0` on the host bridge used by
the default project's default profile. The project's description records that
`upgrade-verify clean` removes it. No other project is ever touched.

## The seeded-image cache

A run with a `flavor` set publishes its flavour phase's result as a
**local LXD image** — the seeded instance, with the seed metapackage
installed and nothing else: the flavour phase runs immediately after
`provision`, so the image is captured before any hook or later phase
touched the instance. Later runs with the same `(base image, flavour)`
pair provision straight from that image and skip the seed install,
and because the cached image predates the hooks too, they apply
exactly once in both the cache-miss and the cache-hit run (a
`ubuntu-desktop` seed is a
30+ minute apt install; the cache turns the repeat into a
copy-on-write clone). Details:

- **The cache key** is `(base image fingerprint, flavour, instance
  type)`, encoded in the image's alias:
  `uv-seed-<container|vm>-<flavor>-<fingerprint>`. The base image's
  **fingerprint** — what LXD actually resolved the manifest image alias
  to, recorded per run in `state.json` — is the invalidation key: a
  base-image update (a newer daily image, a point release) resolves
  to a new fingerprint, so the alias misses and the seed installs
  again. Container and VM images are cached separately.
- **The lookup happens in `provision`**: LXD resolves a remote image
  alias only as part of a create, so the instance is created from the
  base image first, its fingerprint read, and — on a cache hit — the
  never-started instance is immediately replaced by one created from
  the cached image (same name, same type and devices). The flavour
  phase then only records the flavour state; `state.json`'s
  `flavour_cache` records the hit or miss.
- **Publishing** stops the instance first (LXD refuses to publish a
  running instance, and a consistent image needs a quiescent rootfs)
  and restarts it afterwards — VMs included, with the usual agent
  wait. A publish failure is non-fatal: the run proceeds, the cache
  is simply not populated for that pair.
- **Where the images live.** The tool project shares the global image
  store (`features.images=false`, the same reason remote images cache
  across projects), so the seeded images — published through the
  tool project's client — land in that shared store and **survive a
  tool-project teardown**. They are the tool's by alias prefix
  (`uv-seed-…`): plain `clean` — run-scoped, `--all`, `--force` —
  always keeps them, and `clean --cache` is the explicit opt-in that
  deletes them. Deleting an image deletes its aliases with it.

## The snapshot-capability probe

Whether a pool can snapshot/restore is decided **empirically** (no driver
denylist): at bootstrap the tool creates a tiny scratch instance on the
pool (an *empty* instance — no image download), snapshots it, restores it
and deletes it. The result is cached per (LXD version, pool) in
`~/.config/upgrade-verify/state.json` and re-checked from the cache before
every run; VM runs probe with an empty *virtual machine* and cache under a
separate `|vm` key. When the probe fails, the run stops with an actionable
error before anything is provisioned:

```
upgrade-verify: storage pool 'default' (driver 'dir') cannot
snapshot/restore: LXDAPIException: snapshots not supported
Fix: point the tool at a snapshot-capable pool, e.g.
  upgrade-verify run --pool workshop
or persist it:  echo 'pool = "workshop"' >> ~/.config/upgrade-verify/config.toml
Available pools: default(dir), workshop(zfs)
```

Delete `~/.config/upgrade-verify/state.json` to force a re-probe (e.g.
after the pool changed).

## Storage pools

Snapshots and restores need a pool that actually supports them; the probe
above verifies this empirically and the tool refuses to run otherwise.

- **`dir`-backed pools** (often the host default) work but snapshot/restore
  slowly (rsync-based) and double the space during an upgrade.
- **Copy-on-write pools** (zfs/btrfs) are much faster and the recommended
  choice — with one caveat: **zfs cannot roll an instance back past a newer
  snapshot.** LXD itself refuses (the only server-side override is the
  host-shared pool config `zfs.remove_snapshots`, which this tool never
  touches). The pipeline's own restore paths are unaffected (a retry
  restores `pre-upgrade` before `post-upgrade` exists), but a manual
  `restore pre` on zfs needs the tool-level escape hatch:

  ```
  upgrade-verify restore pre --remove-newer-snapshots
  ```

  which deletes the run's newer snapshots first (the run's recorded states
  stay on disk). On `dir` pools `pre`/`post` can be flipped freely.

To point the tool at a pool persistently, set `pool = "name"` in
`~/.config/upgrade-verify/config.toml`, or per invocation with `--pool` /
`$UPV_POOL` — the full resolution order is in
[configuration.md](configuration.md#storage-pool-resolution).
