"""Guardrail: the README documents the complete tool (increment 8).

The user guide must cover every verb (with its flags), the manifest
reference and the documented limitations — a doc drift here is a bug.
Every manifest example must also be valid: each ```yaml block that
looks like a manifest is run through the real validator, so an
impossible example (e.g. `upgrader: published` combined with an
`upgrade.local` block) fails the suite instead of misleading users.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import yaml

from upgrade_verify import manifest

README = Path(__file__).resolve().parent.parent / "README.md"


def readme_text() -> str:
    assert README.is_file(), f"{README} must exist"
    text = README.read_text(encoding="utf-8")
    assert len(text.splitlines()) > 100  # a guide, not a stub
    return text


def test_readme_documents_every_verb():
    text = readme_text()
    for verb in ("run", "status", "restore", "compare", "clean"):
        assert f"### {verb.capitalize()}" in text, (
            f"the README must have a section for the {verb!r} verb"
        )


def test_readme_documents_the_flags():
    text = readme_text()
    for flag in ("--dry-run", "--watch", "--json", "--all", "--force",
                 "--remove-newer-snapshots"):
        assert flag in text
    # restore's pre/post selector with examples
    assert "restore pre" in text
    assert "restore post" in text


def test_readme_documents_the_manifest_reference_and_validation():
    text = readme_text()
    assert "## Manifest reference" in text
    for field in ("lxd:", "image:", "upgrade:", "flavor:", "sources:",
                  "packages:", "hooks:", "checks:", "assertions:",
                  "timeouts:", "retries:"):
        assert field in text
    # the notable validation rules
    assert "empty list is rejected" in text
    assert "frontend" in text
    assert "Sources:From" in text


def test_readme_documents_the_checks_and_verdicts():
    text = readme_text()
    for check_id in ("release_changed", "sources_rewritten",
                     "packages_clean", "reboots_ok", "health_probe",
                     "upgrade_log_clean", "assertions_pass",
                     "flavor_seed_preserved"):
        assert check_id in text
    for verdict in ("`pass`", "`fail`", "`no_upgrade`"):
        assert verdict in text


def test_readme_documents_the_limitations():
    text = readme_text()
    assert "## Limitations" in text
    assert "not a real machine" in text
    assert "Interactive UX is not covered" in text
    assert "point-in-time" in text


# -- every manifest example must validate as written ---------------------


def readme_manifest_examples() -> list[dict]:
    """The README's manifest examples, parsed from its ```yaml blocks.

    A block counts as a manifest example when it is a mapping whose
    keys are all known top-level manifest keys and it carries the two
    required core fields (``image`` and ``upgrade``) — so incidental
    yaml snippets stay exempt while real examples cannot escape the
    validator. Unparseable yaml fails loudly: a broken example is a
    doc bug too.
    """
    examples: list[dict] = []
    for block in re.findall(r"```yaml\n(.*?)```", readme_text(),
                            flags=re.DOTALL):
        try:
            doc = yaml.safe_load(block)
        except yaml.YAMLError as exc:
            raise AssertionError(
                f"README yaml block does not parse:\n{block}\n{exc}"
            ) from exc
        if (isinstance(doc, dict)
                and {"image", "upgrade"} <= set(doc)
                and set(doc) <= set(manifest._TOP_LEVEL_KEYS)):
            examples.append(doc)
    return examples


def _local_checkout_fixture(doc: dict, checkout: Path) -> None:
    """Create a minimal valid local-upgrader checkout for ``doc``.

    The README's ``local.dir`` is a placeholder that does not exist on
    this host; point it at a fixture whose ``<datadir>/DistUpgrade.cfg``
    lists the base codename of the example's own image alias, so the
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


def test_readme_manifest_examples_validate(tmp_path):
    examples = readme_manifest_examples()
    upgraders = sorted({
        (ex.get("upgrade") or {}).get("upgrader")
        for ex in examples
    })
    assert {"published", "local"} <= set(upgraders), (
        "the README must keep separate published and local examples"
    )
    for index, example in enumerate(examples, start=1):
        doc = copy.deepcopy(example)
        _local_checkout_fixture(doc, tmp_path / f"checkout-{index}")
        manifest_path = tmp_path / f"upgrade-test-{index}.yaml"
        manifest_path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        try:
            manifest.load_manifest(tmp_path, manifest_path)
        except (manifest.ManifestLoadError,
                manifest.ManifestValidationError) as exc:
            raise AssertionError(
                f"README manifest example #{index} does not validate:\n"
                f"{example}\n→ {exc}"
            ) from exc
