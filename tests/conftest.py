"""Shared fixtures for upgrade-verify tests (no LXD, no network)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"

#: A manifest exercising every section of the schema (proposal §7).
VALID_MANIFEST_YAML = """\
lxd:
  project: uv-tests
image: "ubuntu:24.04"
upgrade:
  kind: lts
  upgrader: published
  args: ["--allow-third-party"]
flavor: ubuntu-desktop
sources:
  pockets: [release, updates, security]
  components: [main, restricted, universe, multiverse]
  ppas: ["ppa:owner/name"]
  mirror: "http://archive.ubuntu.com/ubuntu"
packages:
  install: [ubuntu-desktop]
  remove: [cups]
  hold: []
hooks:
  after_provision: ["echo provisioned"]
  after_upgrade: ["echo upgraded"]
checks:
  enabled: all
assertions:
  expected_target: resolute
  strict: false
  pre_upgrade:
    packages_present: [ubuntu-desktop]
    packages_absent: [cups]
  post_upgrade:
    packages_present: [ubuntu-desktop]
    essential_preserved: true
    services_active: [NetworkManager]
    commands:
      - run: "lsb_release -cs"
        expect_rc: 0
        expect_stdout_contains: resolute
timeouts:
  baseline: 30m
  upgrade: 4h
  hook: 10m
  probe: 5m
retries: 1
"""

#: The smallest valid manifest: image + a published upgrader.
MINIMAL_MANIFEST_YAML = """\
image: "ubuntu:24.04"
upgrade:
  kind: lts
  upgrader: published
"""


def write_manifest(
    dir_path: Path, text: str = VALID_MANIFEST_YAML,
    name: str = "upgrade-test.yaml",
) -> Path:
    """Write a manifest document into a testing directory."""
    path = Path(dir_path) / name
    path.write_text(text, encoding="utf-8")
    return path


def collector_output(
    *,
    codename: str = "noble",
    release: str = "24.04",
    package_versions: dict[str, str] | None = None,
    essential: tuple[str, ...] = ("bash",),
    manual: tuple[str, ...] = ("bash", "sl"),
) -> str:
    """A scripted :data:`upgrade_verify.compare.COLLECT_SCRIPT` output
    for the fake container's exec (the pre/post state collectors)."""
    packages = {"bash": "5.2-1", "sl": "1.0.0"}
    packages.update(package_versions or {})
    lines = [
        "uv:os-release",
        f'PRETTY_NAME="Ubuntu {release} LTS"',
        f"VERSION_ID={release}",
        f"VERSION_CODENAME={codename}",
        "ID=ubuntu",
        "uv:packages",
    ]
    for name, version in packages.items():
        lines.append(f"ii |{name}|{version}")
    lines.append("uv:essential")
    lines.extend(f"{name}|yes" for name in essential)
    lines.append("notessential|no")
    lines.append("uv:manual")
    lines.extend(manual)
    lines.append("uv:sources")
    lines.append("### /etc/apt/sources.list.d/ubuntu.sources")
    lines.append(f"Suites: {codename} {codename}-updates {codename}-security")
    return "\n".join(lines) + "\n"


def upgradable_output(*, upgradable: tuple[str, ...] = ()) -> str:
    """A scripted ``apt list --upgradable`` output for the fake
    container's exec (the checks phase's live ``packages_upgraded``
    evidence): the ``Listing...`` header plus one ``name/suite
    version arch [upgradable from: ver]`` line per upgradable
    package."""
    lines = ["Listing..."]
    lines.extend(
        f"{name}/resolute 2.0 amd64 [upgradable from: 1.0]"
        for name in upgradable
    )
    return "\n".join(lines) + "\n"


def holds_output(*, holds: tuple[str, ...] = ()) -> str:
    """A scripted ``apt-mark showhold`` output for the fake
    container's exec: one bare held package name per line."""
    return "".join(f"{name}\n" for name in holds)


@pytest.fixture
def manifest_dir(tmp_path: Path) -> Path:
    """A testing directory containing the valid fixture manifest."""
    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_manifest(testing_dir)
    return testing_dir


@pytest.fixture
def local_subject(tmp_path: Path) -> Path:
    """A fake local upgrader checkout with the fixture DistUpgrade.cfg."""
    checkout = tmp_path / "checkout"
    (checkout / "data").mkdir(parents=True)
    (checkout / "DistUpgrade").mkdir()
    (checkout / "DistUpgrade" / "dist-upgrade.py").write_text(
        "#!/usr/bin/env python3\n", encoding="utf-8"
    )
    shutil.copy(FIXTURES / "DistUpgrade.cfg", checkout / "data" / "DistUpgrade.cfg")
    return checkout


def run_git(cwd: Path, *argv: str) -> None:
    """Run one git command in a fixture directory.

    The identity-capture fixtures need a real repository; git writes
    only inside the fixture's ``tmp_path`` (local config, no global
    state is touched). Signing is disabled for the fixture's commits —
    the host's ``commit.gpgsign`` global may point at a key this
    environment lacks.
    """
    subprocess.run(["git", "-C", str(cwd), "-c", "commit.gpgsign=false",
                    *argv], check=True, capture_output=True, text=True)


@pytest.fixture
def git_subject(local_subject: Path) -> Path:
    """The local-subject checkout as a clean git repository.

    One commit on a fixed branch with an ``origin`` remote pointing at
    a placeholder URL — the identity capture only ever reads the URL;
    nothing fetches it. Tests dirty the tree themselves (tracked
    modification, untracked file) when they need a dirty checkout.
    """
    run_git(local_subject, "init", "-q", "-b", "uv-tests")
    run_git(local_subject, "config", "user.email", "uv-tests@invalid")
    run_git(local_subject, "config", "user.name", "upgrade-verify tests")
    run_git(local_subject, "add", "-A")
    run_git(local_subject, "commit", "-qm", "local subject under test")
    run_git(local_subject, "remote", "add", "origin",
            "https://git.example.invalid/ubuntu-release-upgrader.git")
    return local_subject


@pytest.fixture
def local_manifest_dir(tmp_path: Path, local_subject: Path) -> Path:
    """A testing directory with a valid upgrader=local manifest."""
    testing_dir = tmp_path / "testing"
    testing_dir.mkdir()
    write_manifest(
        testing_dir,
        f'image: "ubuntu:24.04"\n'
        f"upgrade:\n"
        f"  upgrader: local\n"
        f"  local:\n"
        f"    dir: {local_subject}\n",
    )
    return testing_dir
