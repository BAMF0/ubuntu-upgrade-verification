"""Shared fixtures for upgrade-verify tests (no LXD, no network)."""

from __future__ import annotations

import shutil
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
  pockets:
    enable: [updates]
  components:
    enable: [universe]
  ppas: ["ppa:owner/name"]
  mirror: "http://archive.ubuntu.com/ubuntu"
  replace: false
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
