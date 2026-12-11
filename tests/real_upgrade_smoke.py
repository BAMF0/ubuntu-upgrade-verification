#!/usr/bin/env python3
"""OPT-IN real-upgrade smoke for upgrade-verify (proposal §8).

NOT collected by pytest (no ``test_`` prefix, no ``smoke`` marker):
this performs a REAL Ubuntu release upgrade inside a disposable LXC
container — it downloads hundreds of packages and can run for an hour
or more. The default smoke suite (``pytest -m smoke``) uses the stub
upgrader instead; run this only when you explicitly want the real
thing.

Usage:

    .venv/bin/python tests/real_upgrade_smoke.py [--dir DIR]
                                                 [--pool POOL]
                                                 [--image IMAGE]
                                                 [--vm]
                                                 [--timeout SECONDS]
                                                 [--keep]

What it does:

* creates a unique temporary LXD project and a testing directory with a
  manifest for a REAL ``do-release-upgrade`` run (published upgrader;
  ``kind`` defaults to ``lts``, i.e. whatever the meta-release offers
  from the image — 24.04 → 26.04 at the time of writing);
* runs ``upgrade-verify run`` as a subprocess and streams its output;
* prints the resulting verdict, the per-attempt upgrade record and the
  run directory's location;
* unless ``--keep`` is given, force-deletes the temporary project
  afterwards (the run directory under ``--dir`` is kept for
  inspection).

The host is left as found: the project is removed even on failure,
and nothing outside the temporary project and the given testing
directory is touched.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from upgrade_verify import lxd  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="OPT-IN real-upgrade smoke (real do-release-upgrade "
                    "inside a disposable LXD container)")
    parser.add_argument("--dir", default=None,
                        help="testing directory for the run (default: a "
                             "fresh temp directory)")
    parser.add_argument("--pool", default="workshop",
                        help="LXD storage pool (default: workshop)")
    parser.add_argument("--image", default="ubuntu:24.04",
                        help="source image (default: ubuntu:24.04)")
    parser.add_argument("--kind", default="lts", choices=["lts", "devel"],
                        help="upgrade kind (default: lts)")
    parser.add_argument("--vm", action="store_true",
                        help="run inside a LXD virtual machine instead of a "
                             "container (lxd.type: vm; needs /dev/kvm and a "
                             "VM-capable pool)")
    parser.add_argument("--retries", type=int, default=0,
                        help="upgrade retries (default: 0)")
    parser.add_argument("--timeout", type=int, default=4 * 3600,
                        help="wall-clock budget for the whole run, seconds "
                             "(default: 4h)")
    parser.add_argument("--keep", action="store_true",
                        help="keep the temporary LXD project afterwards")
    args = parser.parse_args()

    project = f"uv-real-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    testing_dir = Path(args.dir) if args.dir else \
        Path(f"/tmp/opencode/uv-real-{uuid.uuid4().hex[:8]}")
    testing_dir.mkdir(parents=True, exist_ok=True)
    (testing_dir / "upgrade-test.yaml").write_text(
        f"lxd:\n"
        f"  project: {project}\n"
        + ("  type: vm\n" if args.vm else "")
        + f'image: "{args.image}"\n'
        "upgrade:\n"
        f"  kind: {args.kind}\n"
        "  upgrader: published\n"
        f"retries: {args.retries}\n",
        encoding="utf-8",
    )
    print(f"real-upgrade smoke: project {project}, image {args.image}, "
          f"kind {args.kind}, "
          f"{'virtual machine' if args.vm else 'container'}")
    print(f"testing directory: {testing_dir}")
    print("this runs a REAL release upgrade and can take an hour or more")
    print()

    tool_client = lxd.connect(project=project)
    host_client = lxd.connect()
    before = sorted(p.name for p in host_client.projects.all())
    argv = [sys.executable, "-m", "upgrade_verify.cli", "run",
            "--dir", str(testing_dir), "--pool", args.pool]
    started = time.monotonic()
    try:
        completed = subprocess.run(argv, timeout=args.timeout)
        rc = completed.returncode
    except subprocess.TimeoutExpired:
        print("the run exceeded the wall-clock budget "
              f"({args.timeout}s) — it was killed", file=sys.stderr)
        rc = 2

    runs_root = testing_dir / "runs"
    run_dirs = sorted(p for p in runs_root.iterdir()) \
        if runs_root.is_dir() else []
    if run_dirs:
        run_dir = run_dirs[-1]
        state = json.loads((run_dir / "state.json").read_text())
        print()
        print(f"run directory: {run_dir}")
        print(f"verdict:       {state.get('verdict')}")
        upgrade = state.get("upgrade") or {}
        print(f"attempts:      {upgrade.get('attempts_used')} "
              f"(retried: {upgrade.get('retried')})")
        for attempt in upgrade.get("attempts", []):
            print(f"  attempt {attempt['n']}: {attempt['outcome']}"
                  + (f", exit code {attempt['exit_code']}"
                     if attempt["exit_code"] is not None else "")
                  + (f" — {attempt['error']}" if attempt.get("error")
                     else ""))
        print(f"wall time:     {time.monotonic() - started:.0f}s")
        print("inspect logs under: "
              f"{run_dir / 'logs'} (attempt-N/, hooks/, …)")
    else:
        print("no run directory was created", file=sys.stderr)

    if not args.keep:
        print()
        print(f"cleaning up project '{project}'…")
        if lxd.project_exists(tool_client, project):
            lxd.delete_project(tool_client, project, force=True)
    else:
        print(f"keeping project '{project}' (--keep); remove it with:")
        print(f"  lxc project delete {project} --force")

    after = sorted(p.name for p in host_client.projects.all())
    if not args.keep:
        assert after == before, "host must be left exactly as found"
        print("host left as found")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
