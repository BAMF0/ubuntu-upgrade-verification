"""Tests for manifest loading, fail-fast validation and plan resolution.

All tests are hermetic: fixture files only, no LXD, no network.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from upgrade_verify import manifest as mf
from tests.conftest import MINIMAL_MANIFEST_YAML, VALID_MANIFEST_YAML, write_manifest


def load_text(dir_path: Path, text: str) -> mf.LoadedManifest:
    write_manifest(dir_path, text)
    return mf.load_manifest(dir_path)


def load_invalid(dir_path: Path, text: str) -> list[mf.ManifestIssue]:
    with pytest.raises(mf.ManifestValidationError) as excinfo:
        load_text(dir_path, text)
    return excinfo.value.errors


def messages(issues: list[mf.ManifestIssue]) -> list[str]:
    return [str(issue) for issue in issues]


# ---------------------------------------------------------------------------
# Loading valid manifests
# ---------------------------------------------------------------------------


class TestLoadValid:
    def test_full_manifest_loads_every_section(self, tmp_path):
        loaded = load_text(tmp_path, VALID_MANIFEST_YAML)
        m = loaded.manifest
        assert m.lxd.project == "uv-tests"
        assert m.image == "ubuntu:24.04"
        assert m.upgrade.kind == "lts"
        assert m.upgrade.upgrader == "published"
        assert m.upgrade.args == ["--allow-third-party"]
        assert m.upgrade.local is None
        assert m.flavor == "ubuntu-desktop"
        assert m.sources.pockets == ["release", "updates", "security"]
        assert m.sources.components == [
            "main", "restricted", "universe", "multiverse",
        ]
        assert m.sources.ppas == ["ppa:owner/name"]
        assert m.sources.mirror == "http://archive.ubuntu.com/ubuntu"
        assert m.sources.proxy is None
        assert m.packages == mf.PackagesBlock(
            install=["ubuntu-desktop"], remove=["cups"], hold=[]
        )
        assert m.hooks.after_provision == ["echo provisioned"]
        assert m.hooks.after_baseline == []
        assert m.hooks.after_upgrade == ["echo upgraded"]
        assert m.checks.enabled == "all"
        assert m.assertions.expected_target == "resolute"
        assert m.assertions.strict is False
        assert m.assertions.pre_upgrade == mf.AssertionSet(
            packages_present=["ubuntu-desktop"],
            packages_absent=["cups"],
        )
        assert m.assertions.post_upgrade.packages_present == \
            ["ubuntu-desktop"]
        assert m.assertions.post_upgrade.essential_preserved is True
        assert m.assertions.post_upgrade.services_active == ["NetworkManager"]
        assert m.assertions.post_upgrade.commands == [
            mf.CommandAssertion(
                run="lsb_release -cs", expect_rc=0,
                expect_stdout_contains="resolute",
            )
        ]
        assert m.timeouts == mf.TimeoutsBlock(
            baseline=1800, upgrade=14400, hook=600, probe=300
        )
        assert m.retries == 1
        assert loaded.warnings == []

    def test_minimal_manifest_uses_defaults(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        m = loaded.manifest
        assert m.lxd.project == "upgrade-verifications"
        assert m.upgrade.args == []
        assert m.flavor is None
        assert m.sources == mf.SourcesBlock()
        assert m.packages == mf.PackagesBlock()
        assert m.hooks == mf.HooksBlock()
        assert m.checks.enabled == "all"
        assert m.assertions == mf.AssertionsBlock()
        assert m.timeouts == mf.TimeoutsBlock()
        assert m.retries == 0

    def test_bare_alias_defaults_to_ubuntu_remote(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML.replace("ubuntu:24.04", "24.04"))
        ref = mf.parse_image_ref(loaded.manifest.image)
        assert ref.remote == "ubuntu"
        assert ref.server == "https://cloud-images.ubuntu.com/releases/"

    def test_empty_manifest_reports_required_fields(self, tmp_path):
        errors = load_invalid(tmp_path, "")
        assert messages(errors) == ["image: required", "upgrade: required"]

    def test_load_returns_paths(self, tmp_path):
        write_manifest(tmp_path)
        loaded = mf.load_manifest(tmp_path)
        assert loaded.path == tmp_path / "upgrade-test.yaml"
        assert loaded.dir == tmp_path

    def test_explicit_path_argument(self, tmp_path):
        other = tmp_path / "elsewhere"
        other.mkdir()
        named = write_manifest(other, MINIMAL_MANIFEST_YAML, name="custom.yaml")
        loaded = mf.load_manifest(tmp_path, named)
        assert loaded.path == named
        assert loaded.manifest.upgrade.upgrader == "published"

    def test_missing_manifest_raises_load_error(self, tmp_path):
        with pytest.raises(mf.ManifestLoadError, match="manifest not found"):
            mf.load_manifest(tmp_path)

    def test_invalid_yaml_raises_load_error(self, tmp_path):
        write_manifest(tmp_path, "image: [unclosed\n")
        with pytest.raises(mf.ManifestLoadError, match="invalid YAML"):
            mf.load_manifest(tmp_path)

    def test_non_mapping_root_raises_load_error(self, tmp_path):
        write_manifest(tmp_path, "- just\n- a list\n")
        with pytest.raises(mf.ManifestLoadError, match="root must be a mapping"):
            mf.load_manifest(tmp_path)


# ---------------------------------------------------------------------------
# Validation matrix — every rule produces a path-precise error
# ---------------------------------------------------------------------------


class TestUnknownKeys:
    def test_unknown_top_level_key(self, tmp_path):
        errors = load_invalid(
            tmp_path, MINIMAL_MANIFEST_YAML + "bogus: 1\n"
        )
        assert messages(errors) == [
            "bogus: unknown field (valid fields: assertions, checks, flavor, "
            "hooks, image, lxd, packages, retries, sources, timeouts, upgrade)"
        ]

    def test_removed_frontend_field_gets_a_hint(self, tmp_path):
        errors = load_invalid(tmp_path, MINIMAL_MANIFEST_YAML + "frontend: text\n")
        assert messages(errors) == [
            "frontend: unknown field — 'frontend' was removed in v1: the "
            "tool always runs DistUpgradeViewNonInteractive; no manifest "
            "field selects the frontend"
        ]

    @pytest.mark.parametrize(
        "section, valid",
        [
            ("lxd", "project, type"),
            ("sources", "components, mirror, pockets, ppas, proxy"),
            ("packages", "hold, install, remove"),
            ("checks", "enabled, exclude"),
            ("timeouts", "baseline, hook, probe, upgrade"),
        ],
    )
    def test_unknown_nested_key(self, tmp_path, section, valid):
        errors = load_invalid(
            tmp_path, MINIMAL_MANIFEST_YAML + f"{section}:\n  bogus: 1\n"
        )
        assert messages(errors) == [
            f"{section}.bogus: unknown field (valid fields: {valid})"
        ]

    def test_unknown_key_inside_upgrade(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n'
            "  upgrader: published\n  bogus: 1\n",
        )
        assert messages(errors) == [
            "upgrade.bogus: unknown field (valid fields: args, kind, local, "
            "upgrader)"
        ]

    def test_pool_is_tool_config_not_manifest_config(self, tmp_path):
        errors = load_invalid(tmp_path, MINIMAL_MANIFEST_YAML + "lxd:\n  pool: zfs\n")
        assert messages(errors) == [
            "lxd.pool: unknown field — the storage pool is tool "
            "configuration, not manifest configuration; set it via --pool, "
            "$UPV_POOL or 'pool' in ~/.config/upgrade-verify/config.toml"
        ]

    def test_multiple_errors_are_all_reported(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: published\n'
            "bogus: 1\nalso_bogus: 2\n",
        )
        assert set(messages(errors)) == {
            "upgrade.kind: required for upgrader 'published'",
            "bogus: unknown field (valid fields: assertions, checks, flavor, "
            "hooks, image, lxd, packages, retries, sources, timeouts, upgrade)",
            "also_bogus: unknown field (valid fields: assertions, checks, "
            "flavor, hooks, image, lxd, packages, retries, sources, "
            "timeouts, upgrade)",
        }


class TestInstanceType:
    """``lxd.type: container | vm`` (default container, opt-in VM)."""

    def test_absent_defaults_to_container(self, tmp_path):
        m = load_text(tmp_path, MINIMAL_MANIFEST_YAML).manifest
        assert m.lxd.type == "container"

    def test_vm_loads(self, tmp_path):
        loaded = load_text(tmp_path,
                           MINIMAL_MANIFEST_YAML + "lxd:\n  type: vm\n")
        assert loaded.manifest.lxd.type == "vm"

    def test_invalid_value_is_a_path_precise_error(self, tmp_path):
        errors = load_invalid(tmp_path,
                              MINIMAL_MANIFEST_YAML + "lxd:\n  type: qemu\n")
        assert messages(errors) == [
            "lxd.type: 'qemu' is invalid (valid: container, vm)"
        ]

    def test_plan_maps_vm_to_the_lxd_term(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML + "lxd:\n  type: vm\n")
        plan = mf.resolve_plan(loaded)
        assert plan.instance_type == "virtual-machine"
        assert plan.manifest.lxd.type == "vm"

    def test_plan_maps_the_default_to_container(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        assert mf.resolve_plan(loaded).instance_type == "container"

    def test_dry_run_prints_the_instance_type(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML + "lxd:\n  type: vm\n")
        text = mf.format_plan(mf.resolve_plan(loaded))
        assert "instance type: virtual-machine" in text
        # the container default is printed too (it is part of the plan)
        default = mf.format_plan(mf.resolve_plan(
            load_text(tmp_path, MINIMAL_MANIFEST_YAML)))
        assert "instance type: container" in default

    def test_provision_phase_title_names_the_virtual_machine(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML + "lxd:\n  type: vm\n")
        phases = mf.resolve_plan(loaded).phases
        assert phases[0] == "provision virtual machine (image: ubuntu:24.04)"

    def test_container_phase_title_is_unchanged(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        assert mf.resolve_plan(loaded).phases[0] == \
            "provision container (image: ubuntu:24.04)"


class TestHookPhases:
    def test_unknown_hook_phase(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n'
            "  upgrader: published\nhooks:\n  after_install: [echo hi]\n",
        )
        assert messages(errors) == [
            "hooks: unknown phase 'after_install' (valid phases: "
            "after_provision, after_baseline, after_upgrade)"
        ]

    def test_valid_phases_accepted(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'
            "hooks:\n  after_provision: [a]\n  after_baseline: [b]\n"
            "  after_upgrade: [c]\n",
        )
        h = loaded.manifest.hooks
        assert h == mf.HooksBlock(["a"], ["b"], ["c"])

    def test_hook_entry_must_be_a_string(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'
            "hooks:\n  after_provision: [42]\n",
        )
        assert messages(errors) == [
            "hooks.after_provision[0]: must be a non-empty string, got int"
        ]


class TestKindUpgraderMatrix:
    @pytest.mark.parametrize("upgrader", ["published", "proposed"])
    def test_kind_required_for_published_and_proposed(self, tmp_path, upgrader):
        errors = load_invalid(
            tmp_path, f'image: "ubuntu:24.04"\nupgrade:\n  upgrader: {upgrader}\n'
        )
        assert messages(errors) == [
            f"upgrade.kind: required for upgrader '{upgrader}'"
        ]

    def test_devel_with_proposed_is_invalid(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: devel\n'
            "  upgrader: proposed\n",
        )
        assert messages(errors) == [
            "upgrade.kind: 'devel' is invalid with upgrader 'proposed'"
        ]

    def test_kind_forbidden_for_local(self, tmp_path, local_subject):
        errors = load_invalid(
            tmp_path,
            f'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        assert messages(errors) == [
            "upgrade.kind: forbidden for upgrader 'local' (the local "
            "upgrader's DistUpgrade.cfg decides the target)"
        ]

    def test_invalid_kind_value(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: bogus\n'
            "  upgrader: published\n",
        )
        assert messages(errors) == [
            "upgrade.kind: 'bogus' is invalid (valid: lts, devel)"
        ]

    def test_missing_upgrader(self, tmp_path):
        errors = load_invalid(tmp_path, 'image: "ubuntu:24.04"\nupgrade: {}\n')
        assert messages(errors) == ["upgrade.upgrader: required"]

    def test_missing_upgrader_with_local_block(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  local:\n    dir: /abs/x\n',
        )
        assert messages(errors) == ["upgrade.upgrader: required"]

    def test_invalid_upgrader_value(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: bogus\n',
        )
        assert messages(errors) == [
            "upgrade.upgrader: 'bogus' is invalid (valid: published, "
            "proposed, local)"
        ]

    def test_devel_with_published_is_valid(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: devel\n  upgrader: published\n',
        )
        assert loaded.manifest.upgrade.kind == "devel"


class TestLocalBlock:
    def test_local_required_when_upgrader_is_local(self, tmp_path):
        errors = load_invalid(
            tmp_path, 'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
        )
        assert messages(errors) == [
            "upgrade.local: required when upgrader is 'local'"
        ]

    @pytest.mark.parametrize("upgrader", ["published", "proposed"])
    def test_local_forbidden_otherwise(self, tmp_path, upgrader):
        errors = load_invalid(
            tmp_path,
            f'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: {upgrader}\n'
            "  local:\n    dir: /abs/checkout\n",
        )
        assert messages(errors) == [
            f"upgrade.local: forbidden unless upgrader is 'local' "
            f"(upgrader is '{upgrader}')"
        ]

    def test_local_dir_required(self, tmp_path):
        errors = load_invalid(
            tmp_path, 'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n  local: {}\n'
        )
        assert messages(errors) == ["upgrade.local.dir: required"]

    def test_local_dir_must_be_absolute(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            "  local:\n    dir: rel/ative\n",
        )
        assert messages(errors) == [
            "upgrade.local.dir: 'rel/ative' must be an absolute path"
        ]

    def test_local_dir_must_be_a_string(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            "  local:\n    dir: 42\n",
        )
        assert messages(errors) == [
            "upgrade.local.dir: must be a non-empty string, got int"
        ]

    def test_local_defaults(self, tmp_path, local_subject):
        loaded = load_text(
            tmp_path,
            f'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        local = loaded.manifest.upgrade.local
        assert local.script == "DistUpgrade/dist-upgrade.py"
        assert local.datadir == "data"

    def test_unknown_key_inside_local(self, tmp_path, local_subject):
        errors = load_invalid(
            tmp_path,
            f'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n    bogus: 1\n",
        )
        assert messages(errors) == [
            "upgrade.local.bogus: unknown field (valid fields: datadir, dir, "
            "script)"
        ]


class TestFlavorValidation:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_every_built_in_flavour_id_loads(self, tmp_path):
        # the path-safety rule must accept the whole built-in table
        for flavor in ("ubuntu-desktop", "ubuntu-server", "kubuntu",
                       "kubuntu-desktop", "xubuntu", "lubuntu",
                       "ubuntu-mate", "ubuntu-budgie", "ubuntu-studio",
                       "ubuntustudio-desktop", "ubuntu-unity",
                       "ubuntukylin", "ubuntucinnamon"):
            loaded = load_text(tmp_path, self.BASE + f"flavor: {flavor}\n")
            assert loaded.manifest.flavor == flavor

    def test_custom_ids_with_safe_shape_load(self, tmp_path):
        loaded = load_text(tmp_path, self.BASE + "flavor: my-seed\n")
        assert loaded.manifest.flavor == "my-seed"
        loaded = load_text(tmp_path, self.BASE + "flavor: seed.v2_x\n")
        assert loaded.manifest.flavor == "seed.v2_x"

    @pytest.mark.parametrize(
        "flavor",
        [
            "a/b", "a b", ".hidden", "-leading", "se;ed", "seed$",
            "../escape",
        ],
    )
    def test_path_unsafe_flavor_is_rejected(self, tmp_path, flavor):
        errors = load_invalid(tmp_path, self.BASE + f'flavor: "{flavor}"\n')
        assert messages(errors) == [
            f"flavor: '{flavor}' cannot be used in a run directory name "
            "(a flavour id starts with a letter or digit and continues "
            "with letters, digits, '.', '_' or '-')"
        ]

    def test_non_string_flavor_is_rejected(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + "flavor: 42\n")
        assert messages(errors) == [
            "flavor: must be a non-empty string, got int"
        ]


class TestSourcesRules:
    BASE = (
        'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'
    )

    def test_effective_set_lists_load(self, tmp_path):
        loaded = load_text(
            tmp_path,
            self.BASE
            + "sources:\n  pockets: [release, updates, security]\n"
              "  components: [main, universe]\n",
        )
        assert loaded.manifest.sources.pockets == [
            "release", "updates", "security",
        ]
        assert loaded.manifest.sources.components == ["main", "universe"]

    def test_absent_sets_are_none(self, tmp_path):
        loaded = load_text(
            tmp_path, self.BASE + "sources:\n  ppas: []\n"
        )
        assert loaded.manifest.sources.pockets is None
        assert loaded.manifest.sources.components is None

    def test_empty_pocket_list_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "sources:\n  pockets: []\n",
        )
        assert messages(errors) == [
            "sources.pockets: must not be empty — a set, when present, is "
            "the complete effective set (omit the field to keep the image's "
            "set)"
        ]

    def test_empty_component_list_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "sources:\n  components: []\n",
        )
        assert messages(errors) == [
            "sources.components: must not be empty — a set, when present, is "
            "the complete effective set (omit the field to keep the image's "
            "set)"
        ]

    def test_duplicate_pocket_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "sources:\n  pockets: [updates, security, updates]\n",
        )
        assert messages(errors) == [
            "sources.pockets[2]: duplicate entry 'updates'"
        ]

    def test_duplicate_component_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "sources:\n  components: [main, main]\n",
        )
        assert messages(errors) == [
            "sources.components[1]: duplicate entry 'main'"
        ]

    def test_unknown_pocket_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "sources:\n  pockets: [updates, bogus]\n",
        )
        assert messages(errors) == [
            "sources.pockets[1]: 'bogus' is invalid (valid: release, "
            "updates, security, backports, proposed)"
        ]

    def test_unknown_component_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "sources:\n  components: [main, free]\n",
        )
        assert messages(errors) == [
            "sources.components[1]: 'free' is invalid (valid: main, "
            "restricted, universe, multiverse)"
        ]

    def test_non_string_entries_are_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "sources:\n  pockets: [updates, 1, '']\n",
        )
        assert messages(errors) == [
            "sources.pockets[1]: must be a non-empty string, got int",
            "sources.pockets[2]: must be a non-empty string, got str",
        ]

    def test_scalar_instead_of_a_list_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "sources:\n  pockets: updates\n",
        )
        assert messages(errors) == [
            "sources.pockets: must be a list of strings, got str"
        ]

    def test_pockets_toggle_mapping_gets_the_migration_hint(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE
            + "sources:\n  pockets:\n    enable: [updates]\n"
              "    disable: [backports]\n",
        )
        assert messages(errors) == [
            "sources.pockets: must be a list of names, not a mapping — the "
            "additive enable/disable toggles were removed: list the complete "
            "effective set; omit the field to keep the image's set"
        ]

    def test_components_toggle_mapping_gets_the_migration_hint(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "sources:\n  components:\n    enable: [universe]\n",
        )
        assert messages(errors) == [
            "sources.components: must be a list of names, not a mapping — "
            "the additive enable/disable toggles were removed: list the "
            "complete effective set; omit the field to keep the image's set"
        ]

    def test_replace_gets_a_migration_hint(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "sources:\n  replace: true\n",
        )
        assert messages(errors) == [
            "sources.replace: unknown field — 'replace' was removed: "
            "'pockets' and 'components' now name the complete effective set "
            "themselves"
        ]

    def test_sources_must_be_a_mapping(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + "sources: nope\n")
        assert messages(errors) == ["sources: must be a mapping, got str"]


class TestDurationsInManifest:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_bad_duration_string(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + "timeouts:\n  upgrade: 4x\n")
        assert messages(errors) == [
            'timeouts.upgrade: \'4x\' is not a duration string '
            '(expected e.g. "30m", "4h" or "1h30m")'
        ]

    def test_bare_integer_rejected(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + "timeouts:\n  upgrade: 240\n")
        assert messages(errors) == [
            "timeouts.upgrade: 240 is not a duration string "
            '(expected e.g. "30m", "4h" or "1h30m")'
        ]

    def test_compound_duration_accepted(self, tmp_path):
        loaded = load_text(tmp_path, self.BASE + "timeouts:\n  upgrade: 1h30m\n")
        assert loaded.manifest.timeouts.upgrade == 5400


class TestRetries:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_negative_retries(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + "retries: -1\n")
        assert messages(errors) == [
            "retries: must be a non-negative integer (got -1)"
        ]

    def test_string_retries(self, tmp_path):
        errors = load_invalid(tmp_path, self.BASE + 'retries: "two"\n')
        assert messages(errors) == [
            "retries: must be a non-negative integer (got str)"
        ]

    def test_zero_retries_valid(self, tmp_path):
        loaded = load_text(tmp_path, self.BASE + "retries: 0\n")
        assert loaded.manifest.retries == 0


class TestImageValidation:
    def test_missing_image(self, tmp_path):
        errors = load_invalid(tmp_path, "upgrade:\n  kind: lts\n  upgrader: published\n")
        assert messages(errors) == ["image: required"]

    @pytest.mark.parametrize(
        "ref",
        [
            "fedora:40", "https://cloud-images.ubuntu.com/releases/",
            "ubuntu:", ":24.04",
        ],
    )
    def test_invalid_image_ref(self, tmp_path, ref):
        errors = load_invalid(tmp_path, f'image: "{ref}"\nupgrade:\n  kind: lts\n  upgrader: published\n')
        assert len(errors) == 1
        assert str(errors[0]).startswith("image: ")


class TestAssertionsShape:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_command_requires_run(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE
            + "assertions:\n  post_upgrade:\n    commands:\n"
              "    - expect_rc: 0\n"
        )
        assert messages(errors) == [
            "assertions.post_upgrade.commands[0].run: required"
        ]

    def test_command_unknown_key(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "assertions:\n  post_upgrade:\n    commands:\n"
                        "    - run: ls\n      bogus: 1\n",
        )
        assert messages(errors) == [
            "assertions.post_upgrade.commands[0].bogus: unknown field "
            "(valid fields: expect_rc, expect_stdout_contains, run)"
        ]

    def test_command_expect_rc_must_be_int(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + 'assertions:\n  post_upgrade:\n    commands:\n'
                        '    - run: ls\n      expect_rc: "0"\n',
        )
        assert messages(errors) == [
            'assertions.post_upgrade.commands[0].expect_rc: must be an '
            'integer, got str'
        ]

    def test_command_defaults(self, tmp_path):
        loaded = load_text(
            tmp_path, self.BASE
            + "assertions:\n  post_upgrade:\n    commands:\n    - run: ls\n"
        )
        assert loaded.manifest.assertions.post_upgrade.commands == [
            mf.CommandAssertion(run="ls")
        ]

    def test_essential_preserved_must_be_bool(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE
            + "assertions:\n  post_upgrade:\n"
              "    essential_preserved: yes please\n"
        )
        assert messages(errors) == [
            "assertions.post_upgrade.essential_preserved: must be a "
            "boolean, got str"
        ]

    def test_expected_target_must_be_string(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "assertions:\n  expected_target: [resolute]\n"
        )
        assert messages(errors) == [
            "assertions.expected_target: must be a non-empty string, got list"
        ]

    def test_strict_defaults_to_false_and_validates_as_bool(self, tmp_path):
        loaded = load_text(
            tmp_path, self.BASE + "assertions:\n  strict: true\n"
        )
        assert loaded.manifest.assertions.strict is True
        errors = load_invalid(
            tmp_path, self.BASE + "assertions:\n  strict: very\n"
        )
        assert messages(errors) == [
            "assertions.strict: must be a boolean, got str"
        ]


class TestPreUpgradeAssertionsShape:
    """``assertions.pre_upgrade`` (spec E): the shared vocabulary, the
    post-upgrade-only/misplaced keys rejected with hints, and the
    empty-list rule (mirrors the sources effective-set fields)."""

    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_loads_every_entry(self, tmp_path):
        loaded = load_text(
            tmp_path, self.BASE
            + "assertions:\n  pre_upgrade:\n"
              "    packages_present: [foo, bar]\n"
              "    packages_absent: [baz]\n"
              "    services_active: [sshd]\n"
              "    commands:\n    - run: \"test -f /etc/foo\"\n"
        )
        pre = loaded.manifest.assertions.pre_upgrade
        assert pre == mf.AssertionSet(
            packages_present=["foo", "bar"],
            packages_absent=["baz"],
            services_active=["sshd"],
            commands=[mf.CommandAssertion(run="test -f /etc/foo")],
        )

    def test_empty_block_and_absent_block_are_defaults(self, tmp_path):
        for extra in ("assertions:\n  pre_upgrade: {}\n",
                      "assertions:\n  pre_upgrade:\n",
                      "assertions:\n  post_upgrade: {}\n"):
            loaded = load_text(tmp_path, self.BASE + extra)
            assert loaded.manifest.assertions.pre_upgrade == mf.AssertionSet()

    @pytest.mark.parametrize(
        "field", ["packages_present", "packages_absent", "services_active",
                  "commands"],
    )
    def test_empty_list_is_rejected(self, tmp_path, field):
        errors = load_invalid(
            tmp_path, self.BASE
            + f"assertions:\n  pre_upgrade:\n    {field}: []\n",
        )
        assert messages(errors) == [
            f"assertions.pre_upgrade.{field}: must not be empty — an empty "
            "list would assert nothing (omit the field when there is "
            "nothing to assert)"
        ]

    def test_unknown_key_is_rejected_path_precisely(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE
            + "assertions:\n  pre_upgrade:\n    bogus: 1\n",
        )
        assert messages(errors) == [
            "assertions.pre_upgrade.bogus: unknown field (valid fields: "
            "commands, packages_absent, packages_present, services_active)"
        ]

    @pytest.mark.parametrize(
        "key, hint",
        [
            ("expected_target",
             "unknown field — 'expected_target' is top-level in assertions "
             "(it configures the post-upgrade release_changed check)"),
            ("strict",
             "unknown field — 'strict' is top-level in assertions (it "
             "configures the post-upgrade release_changed check)"),
            ("essential_preserved",
             "unknown field — 'essential_preserved' belongs to "
             "assertions.post_upgrade (it verifies what the upgrade "
             "removed)"),
        ],
    )
    def test_misplaced_keys_get_their_hints(self, tmp_path, key, hint):
        errors = load_invalid(
            tmp_path, self.BASE
            + f"assertions:\n  pre_upgrade:\n    {key}: resolute\n",
        )
        assert messages(errors) == [f"assertions.pre_upgrade.{key}: {hint}"]

    def test_must_be_a_mapping(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "assertions:\n  pre_upgrade: nope\n",
        )
        assert messages(errors) == [
            "assertions.pre_upgrade: must be a mapping, got str"
        ]

    def test_post_upgrade_must_be_a_mapping(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "assertions:\n  post_upgrade: nope\n",
        )
        assert messages(errors) == [
            "assertions.post_upgrade: must be a mapping, got str"
        ]

    @pytest.mark.parametrize(
        "key, hint",
        [
            ("expected_target",
             "unknown field — 'expected_target' is top-level in assertions "
             "(it configures the post-upgrade release_changed check)"),
            ("strict",
             "unknown field — 'strict' is top-level in assertions (it "
             "configures the post-upgrade release_changed check)"),
        ],
    )
    def test_post_upgrade_top_level_keys_get_their_hints(
        self, tmp_path, key, hint,
    ):
        errors = load_invalid(
            tmp_path, self.BASE
            + f"assertions:\n  post_upgrade:\n    {key}: resolute\n",
        )
        assert messages(errors) == [f"assertions.post_upgrade.{key}: {hint}"]

    def test_post_upgrade_empty_lists_stay_valid(self, tmp_path):
        # the post-upgrade entries keep their historical semantics: an
        # empty list asserts nothing (only pre_upgrade rejects empties)
        loaded = load_text(
            tmp_path, self.BASE
            + "assertions:\n  post_upgrade:\n"
              "    packages_present: []\n"
              "    packages_absent: []\n"
              "    services_active: []\n"
              "    commands: []\n",
        )
        assert loaded.manifest.assertions.post_upgrade == \
            mf.PostUpgradeAssertions()

    @pytest.mark.parametrize(
        "key",
        ["packages_present", "packages_absent", "essential_preserved",
         "services_active", "commands"],
    )
    def test_flat_entry_at_the_assertions_level_gets_the_moved_hint(
        self, tmp_path, key,
    ):
        errors = load_invalid(
            tmp_path, self.BASE + f"assertions:\n  {key}: []\n",
        )
        assert messages(errors) == [
            f"assertions.{key}: unknown field — the declarative assertion "
            "entries moved into the 'pre_upgrade' and 'post_upgrade' "
            "sub-blocks (expected_target and strict stay top-level)"
        ]


class TestChecksEnabled:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_all_is_the_default(self, tmp_path):
        loaded = load_text(tmp_path, self.BASE)
        assert loaded.manifest.checks.enabled == "all"

    def test_explicit_id_list(self, tmp_path):
        loaded = load_text(
            tmp_path,
            self.BASE + "checks:\n  enabled: [release_changed, "
            "assertions_pass]\n",
        )
        assert loaded.manifest.checks.enabled == ["release_changed",
                                                  "assertions_pass"]

    def test_unknown_check_id_is_rejected_with_the_valid_ids(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "checks:\n  enabled: [bogus_check]\n"
        )
        assert messages(errors) == [
            "checks.enabled: unknown check id 'bogus_check' (valid ids: "
            + ", ".join(mf.CHECK_IDS) + ")"
        ]

    def test_empty_list_is_rejected(self, tmp_path):
        # Increment 7 review (false confidence): a zero-check run must
        # not silently report 'pass' — an empty list fails validation.
        errors = load_invalid(
            tmp_path, self.BASE + "checks:\n  enabled: []\n"
        )
        assert len(errors) == 1
        assert errors[0].path == "checks.enabled"
        assert "an empty list enables no checks" in errors[0].message
        assert "'pass' without verifying anything" in errors[0].message


class TestChecksExclude:
    BASE = 'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'

    def test_absent_exclude_is_the_default(self, tmp_path):
        loaded = load_text(tmp_path, self.BASE)
        assert loaded.manifest.checks.enabled == "all"
        assert loaded.manifest.checks.exclude == []

    def test_all_minus_the_excluded_ids(self, tmp_path):
        loaded = load_text(
            tmp_path,
            self.BASE + "checks:\n  enabled: all\n"
                        "  exclude: [reboots_ok, health_probe]\n",
        )
        assert loaded.manifest.checks.enabled == "all"
        assert loaded.manifest.checks.exclude == ["reboots_ok",
                                                  "health_probe"]

    def test_exclude_without_enabled_defaults_to_all(self, tmp_path):
        loaded = load_text(
            tmp_path,
            self.BASE + "checks:\n  exclude: [flavor_seed_preserved]\n",
        )
        assert loaded.manifest.checks.enabled == "all"
        assert loaded.manifest.checks.exclude == ["flavor_seed_preserved"]

    def test_null_exclude_behaves_as_absent(self, tmp_path):
        loaded = load_text(
            tmp_path, self.BASE + "checks:\n  exclude: ~\n",
        )
        assert loaded.manifest.checks.enabled == "all"
        assert loaded.manifest.checks.exclude == []

    def test_exclude_with_an_explicit_enabled_list_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "checks:\n  enabled: [release_changed]\n"
                        "  exclude: [health_probe]\n",
        )
        assert messages(errors) == [
            "checks.exclude: only valid with enabled: all — an explicit "
            "enabled list already names the checks to run (drop "
            "'exclude' or set 'enabled: all')"
        ]

    def test_empty_exclude_list_is_rejected(self, tmp_path):
        # The sources effective-set rule: a present list must name
        # something — an empty one is an omit-the-field case.
        errors = load_invalid(
            tmp_path, self.BASE + "checks:\n  exclude: []\n",
        )
        assert messages(errors) == [
            "checks.exclude: must not be empty — an empty exclude list "
            "excludes nothing (omit the field to run all checks)"
        ]

    def test_unknown_excluded_id_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path, self.BASE + "checks:\n  exclude: [bogus_check]\n",
        )
        assert messages(errors) == [
            "checks.exclude[0]: 'bogus_check' is invalid (valid: "
            + ", ".join(mf.CHECK_IDS) + ")"
        ]

    def test_duplicate_excluded_id_is_rejected(self, tmp_path):
        errors = load_invalid(
            tmp_path,
            self.BASE + "checks:\n"
                        "  exclude: [health_probe, health_probe]\n",
        )
        assert messages(errors) == [
            "checks.exclude[1]: duplicate entry 'health_probe'"
        ]

    def test_excluding_every_check_is_rejected(self, tmp_path):
        # Mirrors the empty-enabled-list guard: subtracting all eight
        # ids would leave the run verifying nothing.
        listed = "".join(f"    - {check_id}\n" for check_id in mf.CHECK_IDS)
        errors = load_invalid(
            tmp_path, self.BASE + "checks:\n  exclude:\n" + listed,
        )
        assert len(errors) == 1
        assert errors[0].path == "checks.exclude"
        assert "excluding every check enables no verification" \
            in errors[0].message
        assert "'pass' without verifying anything" in errors[0].message


# ---------------------------------------------------------------------------
# Pure parsers
# ---------------------------------------------------------------------------


class TestDurationParsing:
    @pytest.mark.parametrize(
        "text, seconds",
        [
            ("30m", 1800),
            ("4h", 14400),
            ("1h30m", 5400),
            ("90s", 90),
            ("10m", 600),
            ("0s", 0),
        ],
    )
    def test_valid(self, text, seconds):
        assert mf.parse_duration(text) == seconds

    @pytest.mark.parametrize("bad", ["", "30", "4x", "m", "h30", "-1m", "1m30h"])
    def test_invalid_strings(self, bad):
        with pytest.raises(ValueError, match="not a duration string"):
            mf.parse_duration(bad)

    @pytest.mark.parametrize("bad", [30, 4.5, True, None])
    def test_non_strings_rejected(self, bad):
        with pytest.raises(ValueError, match="not a duration string"):
            mf.parse_duration(bad)

    @pytest.mark.parametrize(
        "seconds, text",
        [(1800, "30m"), (14400, "4h"), (5400, "1h30m"), (90, "1m30s"),
         (3661, "1h1m1s"), (0, "0s")],
    )
    def test_format_duration(self, seconds, text):
        assert mf.format_duration(seconds) == text


class TestImageRefParsing:
    @pytest.mark.parametrize(
        "ref, remote, alias, server",
        [
            ("ubuntu:24.04", "ubuntu", "24.04",
             "https://cloud-images.ubuntu.com/releases/"),
            ("ubuntu-daily:devel", "ubuntu-daily", "devel",
             "https://cloud-images.ubuntu.com/daily/"),
            ("24.04", "ubuntu", "24.04",
             "https://cloud-images.ubuntu.com/releases/"),
            ("https://cloud-images.ubuntu.com/releases/:24.04",
             "https://cloud-images.ubuntu.com/releases/", "24.04",
             "https://cloud-images.ubuntu.com/releases/"),
        ],
    )
    def test_valid_refs(self, ref, remote, alias, server):
        parsed = mf.parse_image_ref(ref)
        assert parsed == mf.ImageRef(remote=remote, alias=alias, server=server)

    @pytest.mark.parametrize(
        "ref",
        [
            "fedora:40",
            "ubuntu:",
            ":24.04",
            "",
            "https://cloud-images.ubuntu.com/releases/",
            "ubuntu:not a valid alias!",
        ],
    )
    def test_invalid_refs(self, ref):
        with pytest.raises(ValueError):
            mf.parse_image_ref(ref)

    def test_invalid_ref_message_is_path_ready(self):
        with pytest.raises(ValueError) as excinfo:
            mf.parse_image_ref("fedora:40")
        assert str(excinfo.value) == (
            "'fedora:40' is invalid: unknown remote 'fedora' "
            "(valid: ubuntu, ubuntu-daily, or a simplestreams URL)"
        )


class TestCodenames:
    def test_builtin_map_resolves_known_releases(self):
        assert mf.BUILTIN_RELEASE_CODENAMES["24.04"] == "noble"
        assert mf.BUILTIN_RELEASE_CODENAMES["22.04"] == "jammy"

    def test_resolve_codename_prefers_distro_info(self, monkeypatch):
        fake = type(sys)("distro_info")

        class _Release:
            def __init__(self, version, series):
                self.version, self.series = version, series

        class _Info:
            def get_all(self, result="codename"):
                return [_Release("99.04 LTS", "dapperly")]

        fake.UbuntuDistroInfo = _Info
        monkeypatch.setitem(sys.modules, "distro_info", fake)
        assert mf.resolve_codename("99.04") == "dapperly"

    def test_falls_back_to_builtin_map_without_distro_info(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "distro_info", None)
        assert mf.resolve_codename("24.04") == "noble"
        assert mf.resolve_codename("99.04") is None

    def test_base_release_from_alias(self):
        assert mf.base_release_from_alias("24.04") == "24.04"
        assert mf.base_release_from_alias("devel") is None
        assert mf.base_release_from_alias("noble") is None


# ---------------------------------------------------------------------------
# Local subject: DistUpgrade.cfg parsing and the Sources:From check
# ---------------------------------------------------------------------------


class TestDistUpgradeCfg:
    def test_parses_the_reference_cfg(self):
        to, from_list = mf.parse_distupgrade_cfg(
            Path(__file__).parent / "fixtures" / "DistUpgrade.cfg"
        )
        assert to == "resolute"
        assert from_list == ["noble", "oracular", "plucky", "questing"]

    def test_local_manifest_passes_the_from_check(self, local_manifest_dir):
        loaded = mf.load_manifest(local_manifest_dir)
        assert loaded.warnings == []

    def test_local_from_mismatch_fails_fast(self, tmp_path, local_subject):
        errors = load_invalid(
            tmp_path,
            f'image: "ubuntu:16.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        assert messages(errors) == [
            "image: base release '16.04' has codename 'xenial', which is "
            "not in the local upgrader's Sources:From "
            "(noble, oracular, plucky, questing)"
        ]

    def test_unresolvable_codename_only_warns(self, tmp_path, local_subject):
        loaded = load_text(
            tmp_path,
            f'image: "ubuntu:99.10"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        assert loaded.warnings == [
            "cannot resolve a codename for base release '99.10' "
            "(distro_info is unavailable and it is not in the built-in map); "
            "cannot check it against the local upgrader's Sources:From"
        ]

    def test_alias_without_release_only_warns(self, tmp_path, local_subject):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu-daily:devel"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        assert loaded.warnings == [
            "image alias 'devel' does not encode a base release; cannot "
            "check it against the local upgrader's Sources:From"
        ]

    def test_missing_cfg_fails_fast(self, tmp_path):
        empty_checkout = tmp_path / "checkout"
        (empty_checkout / "data").mkdir(parents=True)
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {empty_checkout}\n",
        )
        assert messages(errors) == [
            f"upgrade.local: DistUpgrade.cfg not found at "
            f"{empty_checkout}/data/DistUpgrade.cfg (required to determine the "
            "local upgrader's Sources:To/From)"
        ]

    def test_cfg_without_sources_section_fails_fast(self, tmp_path):
        checkout = tmp_path / "checkout"
        (checkout / "data").mkdir(parents=True)
        (checkout / "data" / "DistUpgrade.cfg").write_text("[Other]\nMax=1\n")
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {checkout}\n",
        )
        assert len(errors) == 1
        assert str(errors[0]).startswith("upgrade.local: invalid DistUpgrade.cfg:")
        assert "missing [Sources] section" in str(errors[0])

    def test_custom_datadir_is_honoured(self, tmp_path, local_subject):
        (local_subject / "custom-data").mkdir()
        (local_subject / "custom-data" / "DistUpgrade.cfg").write_text(
            "[Sources]\nTo=frodo\nFrom=noble\n"
        )
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n    datadir: custom-data\n",
        )
        assert loaded.warnings == []
        # jamming is not in From=[noble], proving the custom file was read:
        errors = load_invalid(
            tmp_path,
            'image: "ubuntu:22.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n    datadir: custom-data\n",
        )
        assert messages(errors) == [
            "image: base release '22.04' has codename 'jammy', which is "
            "not in the local upgrader's Sources:From (noble)"
        ]


# ---------------------------------------------------------------------------
# Plan resolution and formatting
# ---------------------------------------------------------------------------


class TestCommandBuilders:
    def test_published_lts(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        plan = mf.resolve_plan(loaded)
        assert plan.command.argv == [
            "do-release-upgrade", "-f", "DistUpgradeViewNonInteractive"
        ]
        assert plan.command.cwd is None
        assert plan.command.env == {}

    def test_published_devel_appends_d(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: devel\n  upgrader: published\n',
        )
        assert mf.resolve_plan(loaded).command.argv == [
            "do-release-upgrade", "-f", "DistUpgradeViewNonInteractive", "-d"
        ]

    def test_proposed_uses_p(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: proposed\n',
        )
        assert mf.resolve_plan(loaded).command.argv == [
            "do-release-upgrade", "-f", "DistUpgradeViewNonInteractive", "-p"
        ]

    def test_args_appended_verbatim(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'
            '  args: ["--allow-third-party"]\n',
        )
        assert mf.resolve_plan(loaded).command.argv == [
            "do-release-upgrade", "-f", "DistUpgradeViewNonInteractive",
            "--allow-third-party",
        ]

    def test_local_command(self, local_manifest_dir):
        plan = mf.resolve_plan(mf.load_manifest(local_manifest_dir))
        assert plan.command.argv == [
            "python3", "/subject/DistUpgrade/dist-upgrade.py", "--datadir=.",
            "--frontend=DistUpgradeViewNonInteractive", "--disable-gnu-screen",
        ]
        assert plan.command.cwd == "/subject/data"

    def test_local_custom_script_and_datadir(self, tmp_path, local_subject):
        (local_subject / "mydata").mkdir()
        (local_subject / "mydata" / "DistUpgrade.cfg").write_text(
            "[Sources]\nTo=resolute\nFrom=noble\n"
        )
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n"
            "    script: DistUpgrade/other.py\n    datadir: mydata\n",
        )
        plan = mf.resolve_plan(loaded)
        assert plan.command.argv[1] == "/subject/DistUpgrade/other.py"
        assert plan.command.cwd == "/subject/mydata"


class TestPlanResolution:
    def test_derived_values(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        plan = mf.resolve_plan(loaded)
        assert plan.manifest_path == tmp_path / "upgrade-test.yaml"
        assert plan.testing_dir == tmp_path
        assert plan.project == "upgrade-verifications"
        assert plan.image.alias == "24.04"
        assert plan.base_release == "24.04"
        assert plan.base_codename == "noble"
        assert plan.local_from is None and plan.local_to is None

    def test_project_override(self, tmp_path):
        loaded = load_text(tmp_path, VALID_MANIFEST_YAML)
        plan = mf.resolve_plan(loaded, project="other-project")
        assert plan.project == "other-project"
        assert plan.manifest.lxd.project == "other-project"

    def test_project_default_comes_from_manifest(self, tmp_path):
        loaded = load_text(tmp_path, VALID_MANIFEST_YAML)
        assert mf.resolve_plan(loaded).project == "uv-tests"

    def test_extra_args_append_to_upgrade_args(self, tmp_path):
        loaded = load_text(
            tmp_path,
            'image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n  upgrader: published\n'
            '  args: ["--first"]\n',
        )
        plan = mf.resolve_plan(loaded, extra_args=["--second"])
        assert plan.manifest.upgrade.args == ["--first", "--second"]
        assert plan.command.argv[-2:] == ["--first", "--second"]

    def test_extra_args_do_not_mutate_loaded_manifest(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        mf.resolve_plan(loaded, extra_args=["--x"])
        assert loaded.manifest.upgrade.args == []

    def test_pool_passthrough(self, tmp_path):
        loaded = load_text(tmp_path, MINIMAL_MANIFEST_YAML)
        plan = mf.resolve_plan(loaded, pool="workshop", pool_source="config.toml")
        assert (plan.pool, plan.pool_source) == ("workshop", "config.toml")

    def test_local_from_to_derived(self, local_manifest_dir):
        plan = mf.resolve_plan(mf.load_manifest(local_manifest_dir))
        assert plan.local_to == "resolute"
        assert plan.local_from == ["noble", "oracular", "plucky", "questing"]

    def test_phases_are_the_fixed_pipeline(self, tmp_path):
        loaded = load_text(tmp_path, VALID_MANIFEST_YAML)
        phases = mf.resolve_plan(loaded).phases
        assert len(phases) == 16
        assert phases[0] == "provision container (image: ubuntu:24.04)"
        # the flavour seed phase (spec F) sits between provision and
        # the provision hooks — the seeded image it publishes must be
        # captured before any hook touches the instance — and before
        # preconditions, which keeps only the sources and packages steps
        assert phases[1] == "flavour seed (ubuntu-desktop)"
        assert phases[2] == "after_provision hooks (1 command)"
        assert phases[3] == "preconditions (sources, packages)"
        assert "snapshot pre-upgrade" in phases
        assert phases.index("snapshot pre-upgrade") < phases.index(
            "pre-upgrade assertions (2 entries)"
        )
        assert phases.index("pre-upgrade assertions (2 entries)") < \
            phases.index("upgrade (attempts: 2)")
        assert phases.index("upgrade (attempts: 2)") < phases.index(
            "snapshot post-upgrade"
        )
        assert phases.index("health probe") < phases.index("checks + assertions")
        assert phases[-1] == "verdict (result.json + summary)"

    def test_no_flavour_titles_the_phase_as_a_no_op(self, tmp_path):
        text = VALID_MANIFEST_YAML.replace("flavor: ubuntu-desktop\n", "")
        loaded = load_text(tmp_path, text)
        phases = mf.resolve_plan(loaded).phases
        assert phases[1] == "flavour seed (none)"

    def test_the_flavour_phase_has_no_timeout(self, tmp_path):
        """Spec F decision: the flavour phase runs without a budget —
        progress plus manual interruption is the liveness mechanism."""
        loaded = load_text(tmp_path, VALID_MANIFEST_YAML)
        by_id = {phase.id: phase for phase in mf.phase_definitions(
            loaded.manifest)}
        assert by_id["flavour"].timeout is None
        # the manifest's timeouts block does not grow a flavour key
        assert "flavour" not in vars(loaded.manifest.timeouts)


class TestFormatPlan:
    def test_contains_the_full_plan(self, tmp_path):
        write_manifest(tmp_path, VALID_MANIFEST_YAML)
        plan = mf.resolve_plan(mf.load_manifest(tmp_path),
                               pool="workshop", pool_source="config.toml")
        text = mf.format_plan(plan)
        assert "== upgrade-verify dry run — resolved plan ==" in text
        assert "manifest:      " + str(tmp_path / "upgrade-test.yaml") in text
        assert "testing dir:   " + str(tmp_path) in text
        assert "LXD project:   uv-tests" in text
        assert "LXD pool:      workshop (from config.toml)" in text
        assert "image:         ubuntu:24.04 (base release 24.04, codename noble)" in text
        assert "flavor:        ubuntu-desktop" in text
        assert ("upgrade (upgrader: published, kind: lts):" in text)
        assert ("command:         do-release-upgrade -f "
                "DistUpgradeViewNonInteractive --allow-third-party" in text)
        assert "env:             (none)" in text
        assert "retries:         1" in text
        assert "the effective set is resolved at provisioning time" in text
        assert "pockets:     [release, updates, security]" in text
        assert ("components:  "
                "[main, restricted, universe, multiverse]") in text
        assert "packages:      install=[ubuntu-desktop]  remove=[cups]  hold=[]" in text
        assert "hooks:         after_provision=1  after_baseline=0  after_upgrade=1" in text
        assert "checks:        all" in text
        assert "expected_target:      resolute" in text
        # the two checkpoint sub-blocks render nested under assertions
        assert "  pre_upgrade:" in text
        assert "    packages_present:     [ubuntu-desktop]" in text
        assert "    packages_absent:      [cups]" in text
        assert "  post_upgrade:" in text
        assert "    essential_preserved:  true" in text
        assert "    commands:             1" in text
        assert "timeouts:      baseline=30m  upgrade=4h  hook=10m  probe=5m" in text
        assert "planned phases:" in text
        assert "  1. provision container (image: ubuntu:24.04)" in text
        assert "dry run complete — no LXD resources were touched." in text

    def test_excluded_checks_render_as_all_except(self, tmp_path):
        write_manifest(
            tmp_path,
            MINIMAL_MANIFEST_YAML + "checks:\n"
                                    "  exclude: [health_probe, reboots_ok]\n",
        )
        text = mf.format_plan(mf.resolve_plan(mf.load_manifest(tmp_path)))
        assert "checks:        all except [health_probe, reboots_ok]" in text

    def test_host_default_pool_noted_when_unresolved(self, tmp_path):
        write_manifest(tmp_path, MINIMAL_MANIFEST_YAML)
        text = mf.format_plan(mf.resolve_plan(mf.load_manifest(tmp_path)))
        assert ("LXD pool:      (host default — resolved at bootstrap via LXD)"
                in text)
        # the minimal manifest sets no sources sets: both stay omitted
        assert "pockets:     (omitted → image default)" in text
        assert "components:  (omitted → image default)" in text

    def test_local_plan_shows_from_to(self, local_manifest_dir):
        text = mf.format_plan(mf.resolve_plan(mf.load_manifest(local_manifest_dir)))
        assert "upgrade (upgrader: local, kind: (none)):" in text
        assert "DistUpgrade.cfg: From=[noble, oracular, plucky, questing]  To=resolute" in text
        assert "cwd:             /subject/data" in text

    def test_warnings_are_printed(self, tmp_path, local_subject):
        write_manifest(
            tmp_path,
            'image: "ubuntu-daily:devel"\nupgrade:\n  upgrader: local\n'
            f"  local:\n    dir: {local_subject}\n",
        )
        text = mf.format_plan(mf.resolve_plan(mf.load_manifest(tmp_path)))
        assert "warnings:" in text
        assert "image alias 'devel' does not encode a base release" in text
