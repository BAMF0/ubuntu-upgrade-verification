"""Guardrail: the README and docs/ document the complete tool accurately.

The README is the production front door; the reference content lives in
``docs/``. These tests pin the *structure* — every docs page exists and is
linked from the README, every verb/flag/manifest field/check/verdict is
documented somewhere — without matching exact lines, so minor edits stay
allowed. Every manifest example in the docs is also run through the real
validator, so an impossible example (e.g. ``upgrader: published`` combined
with an ``upgrade.local`` block) fails the suite instead of misleading
users.
"""

from __future__ import annotations

import copy
import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from upgrade_verify import manifest

REPO = Path(__file__).resolve().parent.parent
README = REPO / "README.md"
DOCS = REPO / "docs"

#: The documentation pages the README must link to.
DOC_PAGES = (
    "configuration.md",
    "commands.md",
    "verification.md",
    "instances.md",
    "troubleshooting.md",
)

#: Every verb the CLI implements, and every flag it accepts.
VERBS = ("init", "run", "status", "restore", "compare", "report", "stop",
         "clean")
FLAGS = (
    "--dir", "--manifest", "--pool",          # global
    "--version", "--quiet", "--verbose",     # global
    "--image", "--type", "--upgrader", "--kind", "--flavor",  # init
    "--local-dir", "--annotated", "--yes",    # init
    "--dry-run", "--project", "--arg",        # run
    "--watch",                                # status
    "--json",                                 # status / compare
    "--remove-newer-snapshots", "--run",      # restore
    "--output",                               # report
    "--wait",                                 # stop
    "--all", "--force",                       # clean; --force shared with init
    "--cache",                                # clean (seeded-image cache)
)

#: The manifest's top-level fields (schema drift here is a doc bug).
MANIFEST_FIELDS = (
    "lxd:", "image:", "upgrade:", "flavor:", "sources:", "packages:",
    "hooks:", "checks:", "assertions:", "timeouts:", "retries:",
)

#: The fixed verification check ids and the run verdicts.
CHECK_IDS = (
    "release_changed", "sources_rewritten", "packages_clean",
    "packages_upgraded", "reboots_ok", "health_probe",
    "upgrade_log_clean", "assertions_pass", "flavor_seed_preserved",
)
VERDICTS = ("`pass`", "`fail`", "`no_upgrade`", "`aborted`", "`stopped`")


def read(path: Path) -> str:
    assert path.is_file(), f"{path} must exist"
    return path.read_text(encoding="utf-8")


def docs_page(name: str) -> str:
    """The text of one docs page, with a non-triviality check."""
    text = read(DOCS / name)
    assert len(text.splitlines()) > 30, f"docs/{name} is too small to be a reference page"
    return text


# -- structure: the README is the front door, docs/ the reference --------


def test_docs_pages_exist():
    for name in DOC_PAGES:
        docs_page(name)  # asserts existence and non-triviality


def test_readme_links_to_the_docs_pages():
    text = read(README)
    for name in DOC_PAGES:
        assert f"(docs/{name})" in text, (
            f"the README must link to docs/{name}"
        )


def test_readme_is_a_lean_front_door():
    text = read(README)
    lines = text.splitlines()
    assert 100 <= len(lines) <= 300, (
        f"the README should stay a lean front door (~150-250 lines), "
        f"got {len(lines)}"
    )
    # the quickstart, the command summary and the verdicts must be in it
    assert "Quickstart" in text
    assert "upgrade-test.yaml" in text
    for verb in VERBS:
        assert f"upgrade-verify {verb}" in text, (
            f"the README's command summary must cover {verb!r}"
        )
    for verdict in VERDICTS:
        assert verdict in text


# -- the reference pages cover the complete tool -------------------------


def test_commands_reference_covers_every_verb_and_flag():
    text = docs_page("commands.md")
    for verb in VERBS:
        assert f"## `{verb}`" in text, (
            f"docs/commands.md must have a section for the {verb!r} verb"
        )
    for flag in FLAGS:
        assert flag in text, f"docs/commands.md must document {flag}"
    # restore's pre/post selector, the exit codes and the artifacts
    assert "restore pre" in text or "{pre,post}" in text
    assert "Exit codes" in text
    for artifact in ("state.json", "events.jsonl", "result.json",
                     "states/pre.json", "attempt-N", "runs/"):
        assert artifact in text, (
            f"docs/commands.md must document the {artifact} artifact"
        )


def test_configuration_reference_lists_the_manifest_fields():
    text = docs_page("configuration.md")
    for field in MANIFEST_FIELDS:
        assert field in text, (
            f"docs/configuration.md must document the {field} field"
        )
    # the upgrade matrix and the notable validation rules
    for upgrader in ("published", "proposed", "local"):
        assert upgrader in text
    for kind in ("lts", "devel"):
        assert kind in text
    assert "empty list is rejected" in text
    assert "Sources:From" in text
    assert "frontend" in text  # the removed field is explained, not silent
    # the tool configuration: pool resolution and the default project
    assert "UPV_POOL" in text
    assert "config.toml" in text
    assert manifest.DEFAULT_PROJECT in text


def test_verification_reference_lists_checks_and_verdicts():
    text = docs_page("verification.md")
    for check_id in CHECK_IDS:
        assert check_id in text, (
            f"docs/verification.md must document the {check_id} check"
        )
    for verdict in VERDICTS:
        assert verdict in text
    # the warn-vs-strict semantics and the non-failing statuses
    assert "expected_target" in text
    assert "strict" in text
    assert "warn" in text
    assert "skipped" in text


def test_instances_reference_covers_vm_mode_and_lxd():
    text = docs_page("instances.md")
    assert "lxd.type" in text
    assert "20 GiB" in text          # fixed VM root disk
    assert "4 GiB" in text           # fixed VM memory
    assert "--remove-newer-snapshots" in text
    assert manifest.DEFAULT_PROJECT in text  # the tool-managed project
    assert "probe" in text           # the snapshot-capability probe
    assert "container" in text
    # the seeded-image cache (spec F)
    assert "seeded-image cache" in text
    assert "uv-seed-" in text        # the cache alias prefix
    assert "fingerprint" in text     # the invalidation key
    assert "--cache" in text         # the removal opt-in


def test_troubleshooting_covers_common_failures():
    text = docs_page("troubleshooting.md")
    assert "Prerequisites" in text
    for topic in ("no_upgrade", "--allow-third-party", "Sources:From",
                  "--remove-newer-snapshots", "lxd init"):
        assert topic in text, (
            f"docs/troubleshooting.md must cover {topic!r}"
        )
    # the honest limitations
    assert "not a real machine" in text
    assert "Interactive UX" in text
    assert "point-in-time" in text
    assert manifest.FRONTEND_CLASS in text


# -- every manifest example must validate as written ---------------------


def markdown_texts() -> list[tuple[str, str]]:
    """[(name, text)] for the README and every docs page."""
    return [("README.md", read(README))] + [
        (f"docs/{name}", docs_page(name)) for name in DOC_PAGES
    ]


def manifest_examples() -> list[tuple[str, dict]]:
    """Every manifest example in the docs, as (origin, parsed doc).

    A ```yaml block counts as a manifest example when it is a mapping
    whose keys are all known top-level manifest keys and it carries the
    two required core fields (``image`` and ``upgrade``) — so incidental
    yaml snippets stay exempt while real examples cannot escape the
    validator. Unparseable yaml fails loudly: a broken example is a doc
    bug too.
    """
    examples: list[tuple[str, dict]] = []
    for origin, text in markdown_texts():
        for block in re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL):
            try:
                doc = yaml.safe_load(block)
            except yaml.YAMLError as exc:
                raise AssertionError(
                    f"{origin} yaml block does not parse:\n{block}\n{exc}"
                ) from exc
            if (isinstance(doc, dict)
                    and {"image", "upgrade"} <= set(doc)
                    and set(doc) <= set(manifest._TOP_LEVEL_KEYS)):
                examples.append((origin, doc))
    return examples


def _local_checkout_fixture(doc: dict, checkout: Path) -> None:
    """Create a minimal valid local-upgrader checkout for ``doc``.

    A doc's ``local.dir`` is a placeholder that does not exist on this
    host; point it at a fixture whose ``<datadir>/DistUpgrade.cfg`` lists
    the base codename of the example's own image alias, so the
    validator's Sources:From check runs for real.
    """
    local = (doc.get("upgrade") or {}).get("local")
    if not isinstance(local, dict):
        return
    codename = "noble"
    image = doc.get("image")
    if isinstance(image, str):
        try:
            alias = manifest.parse_image_ref(image).alias
        except ValueError:
            alias = None
        if alias:
            release = manifest.base_release_from_alias(alias)
            resolved = manifest.resolve_codename(release) if release else None
            if resolved:
                codename = resolved
    datadir = local.get("datadir") or manifest.DEFAULT_LOCAL_DATADIR
    cfg = checkout / datadir / manifest.DISTUPGRADE_CFG_NAME
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(f"[Sources]\nFrom: {codename}\nTo: resolute\n",
                   encoding="utf-8")
    local["dir"] = str(checkout)


def test_manifest_examples_exist_for_both_subject_kinds():
    upgraders = {
        (doc.get("upgrade") or {}).get("upgrader")
        for _, doc in manifest_examples()
    }
    assert {"published", "local"} <= upgraders, (
        "the docs must keep separate published and local examples"
    )
    vm_examples = [
        doc for _, doc in manifest_examples()
        if (doc.get("lxd") or {}).get("type") == "vm"
    ]
    assert vm_examples, "the docs must include a `lxd.type: vm` example"


def test_manifest_examples_validate(tmp_path):
    examples = manifest_examples()
    assert examples, "the docs must contain at least one manifest example"
    for index, (origin, example) in enumerate(examples, start=1):
        doc = copy.deepcopy(example)
        _local_checkout_fixture(doc, tmp_path / f"checkout-{index}")
        manifest_path = tmp_path / f"upgrade-test-{index}.yaml"
        manifest_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        try:
            manifest.load_manifest(tmp_path, manifest_path)
        except (manifest.ManifestLoadError,
                manifest.ManifestValidationError) as exc:
            raise AssertionError(
                f"manifest example #{index} ({origin}) does not validate:\n"
                f"{example}\n→ {exc}"
            ) from exc


# -- the lockfile must not drift ------------------------------------------


def test_uv_lock_exists_and_is_current():
    """``uv.lock`` must be committed and stay in sync with ``pyproject.toml``.

    The lockfile is what ``uv sync``/``uv run`` actually install; a drift
    between it and the declared dependencies would make the documented
    development flow non-reproducible.
    """
    lock = REPO / "uv.lock"
    assert lock.is_file(), "uv.lock must exist so dependency drift is caught"
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not on PATH; lockfile currency not checked")
    completed = subprocess.run(
        [uv, "lock", "--check"], cwd=REPO, capture_output=True, text=True
    )
    assert completed.returncode == 0, (
        "uv.lock is out of date with pyproject.toml "
        f"(run 'uv lock'):\n{completed.stdout}{completed.stderr}"
    )


# -- the version must stay single-sourced ---------------------------------


def test_pyproject_singlesources_the_version():
    """``pyproject.toml`` must not declare its own copy of the version.

    The single source is ``upgrade_verify.__version__``; the build reads
    it through ``tool.setuptools.dynamic``. A static ``[project].version``
    here would be a second copy that can silently drift.
    """
    from upgrade_verify import __version__

    assert isinstance(__version__, str) and __version__, (
        "src/upgrade_verify/__init__.py must define a non-empty __version__"
    )
    with (REPO / "pyproject.toml").open("rb") as f:
        pyproject = tomllib.load(f)
    project = pyproject["project"]
    assert "version" not in project, (
        "pyproject.toml must not carry a static [project].version; "
        "the version lives in src/upgrade_verify/__init__.py"
    )
    assert "version" in project.get("dynamic", []), (
        "[project] must declare 'version' as dynamic"
    )
    dynamic = pyproject["tool"]["setuptools"]["dynamic"]["version"]
    assert dynamic == {"attr": "upgrade_verify.__version__"}, (
        "tool.setuptools.dynamic.version must point at upgrade_verify.__version__"
    )
