"""Tests for the init scaffolding (scaffold.py + the init verb).

Hermetic: no LXD, no network — the interactive paths are driven by
monkeypatching ``sys.stdin.isatty`` and ``builtins.input``.
"""

from __future__ import annotations

import sys
from argparse import Namespace
from pathlib import Path

import pytest

from upgrade_verify import cli, manifest, scaffold
from tests.conftest import write_manifest

# -- helpers ----------------------------------------------------------------


@pytest.fixture
def init_dir(tmp_path: Path) -> Path:
    """An empty testing directory to scaffold into."""
    testing = tmp_path / "testing"
    testing.mkdir()
    return testing


def script_inputs(monkeypatch, answers: list[str], *, tty: bool) -> None:
    """Make the CLI see a (non-)TTY stdin whose answers come in order.

    ``builtins.input`` pops scripted answers; an exhausted script is a
    test failure (a prompt the test did not plan for).
    """
    remaining = list(answers)

    def fake_input(prompt: str = "") -> str:
        assert remaining, f"unexpected extra prompt: {prompt!r}"
        return remaining.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: tty)


def load(init_dir: Path, name: str = "upgrade-test.yaml"):
    """Load the scaffolded manifest with the real loader/validator."""
    return manifest.load_manifest(init_dir, init_dir / name)


# -- the --yes path --------------------------------------------------------


class TestYesDefaults:
    def test_yes_writes_the_default_manifest(self, init_dir, capsys):
        assert cli.main(["init", "--yes", "--dir", str(init_dir)]) == 0
        loaded = load(init_dir)
        assert loaded.manifest.image == "ubuntu:26.04"  # newest LTS alias
        assert loaded.manifest.upgrade.upgrader == "published"
        assert loaded.manifest.upgrade.kind == "lts"
        assert loaded.manifest.lxd.type == "container"
        assert loaded.manifest.flavor is None
        # lean: the defaults of the skipped fields never appear
        text = (init_dir / "upgrade-test.yaml").read_text()
        assert "lxd" not in text and "flavor" not in text
        out = capsys.readouterr().out
        assert "upgrade-test.yaml" in out
        assert "run --dry-run" in out

    def test_yes_local_without_local_dir_errors(self, init_dir, capsys):
        code = cli.main(["init", "--yes", "--upgrader", "local",
                         "--dir", str(init_dir)])
        assert code == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade.local.dir" in err
        assert not (init_dir / "upgrade-test.yaml").exists()

    def test_yes_never_prompts(self, init_dir, monkeypatch):
        def boom(prompt: str = "") -> str:
            raise AssertionError("--yes must never prompt")

        monkeypatch.setattr("builtins.input", boom)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        assert cli.main(["init", "--yes", "--dir", str(init_dir)]) == 0


# -- flag-driven path ------------------------------------------------------


class TestFlagDriven:
    def test_all_flags_no_prompts(self, init_dir, monkeypatch):
        # Non-TTY: the fields not covered by flags (type) fall back to
        # their defaults; nothing may prompt.
        monkeypatch.setattr(sys.stdin, "isatty", lambda: False)

        def boom(prompt: str = "") -> str:
            raise AssertionError("no field may prompt in this mode")

        monkeypatch.setattr("builtins.input", boom)
        code = cli.main([
            "init", "--dir", str(init_dir),
            "--image", "ubuntu:24.04", "--upgrader", "published",
            "--kind", "lts", "--flavor", "ubuntu-desktop",
        ])
        assert code == 0
        loaded = load(init_dir)
        assert loaded.manifest.image == "ubuntu:24.04"
        assert loaded.manifest.flavor == "ubuntu-desktop"
        text = (init_dir / "upgrade-test.yaml").read_text()
        assert "flavor: ubuntu-desktop" in text
        assert "lxd" not in text  # container is the default → omitted

    def test_vm_type_is_written(self, init_dir):
        code = cli.main(["init", "--dir", str(init_dir),
                         "--image", "ubuntu:24.04", "--type", "vm"])
        assert code == 0
        assert load(init_dir).manifest.lxd.type == "vm"
        text = (init_dir / "upgrade-test.yaml").read_text()
        assert "lxd:\n  type: vm" in text

    def test_invalid_flag_value_exits_2_writes_nothing(self, init_dir, capsys):
        code = cli.main(["init", "--dir", str(init_dir),
                         "--image", "not a ref!"])
        assert code == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "invalid manifest" in err
        assert "image" in err and "not a valid image alias" in err
        assert not (init_dir / "upgrade-test.yaml").exists()

    def test_kind_flag_conflicts_with_local_upgrader(self, init_dir, capsys):
        code = cli.main(["init", "--dir", str(init_dir), "--yes",
                         "--upgrader", "local", "--local-dir", "/tmp",
                         "--kind", "lts"])
        assert code == cli.EXIT_ERROR
        assert "--kind cannot be combined" in capsys.readouterr().err

    def test_local_dir_flag_conflicts_with_published(self, init_dir, capsys):
        code = cli.main(["init", "--dir", str(init_dir), "--yes",
                         "--local-dir", "/tmp"])
        assert code == cli.EXIT_ERROR
        assert "--local-dir is only valid with --upgrader local" \
            in capsys.readouterr().err

    def test_proposed_with_devel_kind_is_rejected(self, init_dir, capsys):
        # the kind/upgrader matrix violation: devel is invalid with
        # proposed. The flag pair passes per-field validation, so this
        # must be the validator's cross-field check that catches it.
        code = cli.main(["init", "--dir", str(init_dir),
                         "--image", "ubuntu:24.04",
                         "--upgrader", "proposed", "--kind", "devel"])
        assert code == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "'devel' is invalid with upgrader 'proposed'" in err
        assert not (init_dir / "upgrade-test.yaml").exists()


# -- non-interactive fallbacks ---------------------------------------------


class TestNonTTY:
    def test_missing_image_is_one_error_line_and_writes_nothing(
        self, init_dir, monkeypatch, capsys
    ):
        script_inputs(monkeypatch, [], tty=False)
        code = cli.main(["init", "--dir", str(init_dir)])
        assert code == cli.EXIT_ERROR
        err = capsys.readouterr().err.strip()
        assert len(err.splitlines()) == 1
        assert "image" in err and "not a terminal" in err
        assert not (init_dir / "upgrade-test.yaml").exists()

    def test_defaulted_fields_fall_back_without_a_tty(self, init_dir):
        # only the image comes from the flag; type/upgrader/kind/flavor
        # silently take their defaults.
        code = cli.main(["init", "--dir", str(init_dir),
                         "--image", "ubuntu:24.04"])
        assert code == 0
        loaded = load(init_dir)
        assert loaded.manifest.lxd.type == "container"
        assert loaded.manifest.upgrade.upgrader == "published"
        assert loaded.manifest.upgrade.kind == "lts"
        assert loaded.manifest.flavor is None

    def test_local_upgrader_non_tty_needs_local_dir(self, init_dir, capsys):
        code = cli.main(["init", "--dir", str(init_dir), "--image",
                         "ubuntu:24.04", "--upgrader", "local"])
        assert code == cli.EXIT_ERROR
        err = capsys.readouterr().err
        assert "upgrade.local.dir" in err
        assert not (init_dir / "upgrade-test.yaml").exists()


# -- interactive paths -----------------------------------------------------


class TestInteractive:
    def test_prompts_in_order_and_empty_answer_takes_default(
        self, init_dir, monkeypatch
    ):
        asked: list[str] = []

        def fake_input(prompt: str = "") -> str:
            asked.append(prompt)
            return ""  # every field: empty answer → default

        monkeypatch.setattr("builtins.input", fake_input)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        assert cli.main(["init", "--dir", str(init_dir)]) == 0
        # the prompt label is the text before the default marker
        labels = [p.split(" [")[0].rstrip(": ") for p in asked]
        assert labels == [
            "image", "lxd.type", "upgrade.upgrader", "upgrade.kind",
            "flavor",
        ]
        loaded = load(init_dir)
        assert loaded.manifest.image == "ubuntu:26.04"
        assert loaded.manifest.flavor is None

    def test_bad_custom_image_reprompts(self, init_dir, monkeypatch, capsys):
        # a bad custom image is the realistic re-prompt case: the
        # validator's error maps back to the image field. The scripted
        # answers cover every later prompt too — the last one answers
        # the image re-prompt.
        script_inputs(
            monkeypatch,
            ["bad image!!", "container", "published", "lts", "none",
             "ubuntu:24.04"],
            tty=True,
        )
        code = cli.main(["init", "--dir", str(init_dir)])
        assert code == 0
        assert "not a valid image alias" in capsys.readouterr().err
        assert load(init_dir).manifest.image == "ubuntu:24.04"

    def test_relative_local_dir_reprompts(self, init_dir, monkeypatch,
                                          capsys, local_subject):
        script_inputs(
            monkeypatch,
            ["ubuntu:24.04", "", "local", "", "relative/path",
             str(local_subject)],
            tty=True,
        )
        code = cli.main(["init", "--dir", str(init_dir)])
        assert code == 0
        assert "must be an absolute path" in capsys.readouterr().err
        loaded = load(init_dir)
        assert loaded.manifest.upgrade.local.dir == str(local_subject)
        assert loaded.manifest.upgrade.kind is None  # local: no kind

    def test_sources_from_mismatch_is_fatal(self, init_dir, monkeypatch,
                                            capsys, local_subject):
        # the local checkout's Sources:From cannot be fixed by
        # re-prompting: report and exit 2.
        script_inputs(
            monkeypatch,
            ["", "", "local", "", str(local_subject)],
            tty=True,
        )
        code = cli.main(["init", "--dir", str(init_dir)])
        assert code == cli.EXIT_ERROR
        assert "Sources:From" in capsys.readouterr().err
        assert not (init_dir / "upgrade-test.yaml").exists()

    def test_upgrader_reprompt_to_local_reconstitutes_fields(
        self, init_dir, monkeypatch, local_subject
    ):
        # the regression: an invalid custom upgrader re-prompted with
        # 'local' must prompt for local.dir (not crash on a missing
        # field) and drop kind. The image must match the fixture
        # checkout's Sources:From, so it is answered explicitly.
        script_inputs(
            monkeypatch,
            ["ubuntu:24.04", "", "bogus", "", "", "local",
             str(local_subject)],
            tty=True,
        )
        code = cli.main(["init", "--dir", str(init_dir)])
        assert code == 0
        loaded = load(init_dir)
        assert loaded.manifest.upgrade.upgrader == "local"
        assert loaded.manifest.upgrade.local.dir == str(local_subject)
        assert loaded.manifest.upgrade.kind is None


# -- output: lean vs annotated ---------------------------------------------


class TestEmission:
    def test_lean_top_level_order_is_canonical(self, init_dir):
        assert cli.main([
            "init", "--dir", str(init_dir), "--image", "ubuntu:24.04",
            "--type", "vm", "--upgrader", "published", "--kind", "lts",
            "--flavor", "ubuntu-desktop",
        ]) == 0
        text = (init_dir / "upgrade-test.yaml").read_text()
        assert text == (
            "lxd:\n  type: vm\n"
            "\n"
            "image: ubuntu:24.04\n"
            "\n"
            "upgrade:\n  kind: lts\n  upgrader: published\n"
            "\n"
            "flavor: ubuntu-desktop\n"
        )
        load(init_dir)  # the real validator accepts it

    def test_annotated_contains_every_top_level_section(self, init_dir):
        assert cli.main(["init", "--dir", str(init_dir), "--yes",
                         "--annotated"]) == 0
        text = (init_dir / "upgrade-test.yaml").read_text()
        for section in ("lxd:", "image:", "upgrade:", "flavor:",
                        "sources:", "packages:", "hooks:", "checks:",
                        "assertions:", "timeouts:", "retries"):
            assert section in text, f"annotated output misses {section}"
        # the assertions template shows both checkpoint sub-blocks
        assert "  pre_upgrade:" in text
        assert "  post_upgrade:" in text
        # chosen values uncommented, defaults commented
        assert "\nimage: \"ubuntu:26.04\"" in text
        assert "  kind: lts" in text
        assert "# flavor:" in text
        load(init_dir)  # and it still validates

    def test_annotated_local_variant(self, init_dir, local_subject):
        code = cli.main(["init", "--dir", str(init_dir), "--yes",
                         "--upgrader", "local",
                         "--local-dir", str(local_subject),
                         "--image", "ubuntu:24.04", "--annotated"])
        assert code == 0
        text = (init_dir / "upgrade-test.yaml").read_text()
        assert "  upgrader: local" in text
        assert "kind" not in text  # no kind at all for local
        load(init_dir)


# -- existing target / --force ---------------------------------------------


class TestTargetPath:
    def test_manifest_flag_writes_the_given_path(self, init_dir):
        target = init_dir / "custom.yaml"
        code = cli.main(["init", "--manifest", str(target), "--yes"])
        assert code == 0
        assert target.is_file()
        assert manifest.load_manifest(init_dir, target).manifest.image \
            == "ubuntu:26.04"
        # the default location is NOT created
        assert not (init_dir / "upgrade-test.yaml").exists()


class TestOverwrite:
    def test_existing_file_refused(self, init_dir, capsys):
        write_manifest(init_dir, "image: ubuntu:24.04\nupgrade:\n"
                                 "  kind: lts\n  upgrader: published\n")
        before = (init_dir / "upgrade-test.yaml").read_text()
        code = cli.main(["init", "--dir", str(init_dir), "--yes"])
        assert code == cli.EXIT_ERROR
        assert "already exists" in capsys.readouterr().err
        assert (init_dir / "upgrade-test.yaml").read_text() == before

    def test_force_overwrites(self, init_dir):
        write_manifest(init_dir, "image: ubuntu:22.04\nupgrade:\n"
                                 "  kind: lts\n  upgrader: published\n")
        code = cli.main(["init", "--dir", str(init_dir), "--yes", "--force"])
        assert code == 0
        assert load(init_dir).manifest.image == "ubuntu:26.04"


# -- pylxd-free ------------------------------------------------------------


def test_init_never_imports_pylxd(init_dir, monkeypatch):
    monkeypatch.setitem(sys.modules, "pylxd", None)
    assert cli.main(["init", "--dir", str(init_dir), "--yes"]) == 0
    assert sys.modules.get("pylxd") is None


# -- conditional-field refresh after a re-prompted upgrader -----------------


class TestRefreshConditionalFields:
    def test_upgrader_leaving_local_resolves_kind_drops_local_dir(self):
        # local_dir answered interactively (not via a flag): after the
        # upgrader re-prompt it is silently dropped and kind resolved.
        flags = Namespace(image="ubuntu:24.04", type=None,
                          upgrader="local", kind=None, flavor=None,
                          local_dir=None)
        answers = scaffold.resolve_fields(
            flags, yes=False, interactive=True,
            ask=lambda field, note: "/tmp/x")
        assert answers["local_dir"].origin == "prompt"
        answers["upgrader"] = scaffold._Answer("published", "prompt")
        scaffold._refresh_conditional_fields(answers, flags, yes=False,
                                             interactive=False)
        assert "local_dir" not in answers  # dropped
        assert answers["kind"].value == "lts"  # resolved
        # build_document must work on the refreshed field set
        doc = scaffold.build_document(
            {key: answer.value for key, answer in answers.items()})
        assert doc["upgrade"] == {"kind": "lts", "upgrader": "published"}

    def test_upgrader_leaving_local_with_lingering_flag_errors(self):
        # a lingering --local-dir flag conflicts with the new upgrader:
        # a clear InitError, never a KeyError crash.
        flags = Namespace(image="ubuntu:24.04", type=None,
                          upgrader="local", kind=None, flavor=None,
                          local_dir="/tmp/x")
        answers = scaffold.resolve_fields(flags, yes=False,
                                          interactive=False)
        answers["upgrader"] = scaffold._Answer("published", "prompt")
        with pytest.raises(scaffold.InitError):
            scaffold._refresh_conditional_fields(answers, flags,
                                                 yes=False,
                                                 interactive=False)

    def test_refresh_rejects_conflicting_flags(self):
        flags = Namespace(image=None, type=None, upgrader=None,
                          kind="lts", flavor=None, local_dir=None)
        answers = {"upgrader": scaffold._Answer("local", "prompt")}
        with pytest.raises(scaffold.InitError):
            scaffold._refresh_conditional_fields(answers, flags,
                                                 yes=False,
                                                 interactive=False)


# -- unit tests of the resolution engine -----------------------------------


class TestResolveFields:
    def test_flag_beats_yes_beats_prompt_beats_fallback(self, monkeypatch):
        flags = Namespace(image="ubuntu:22.04", type=None, upgrader=None,
                          kind=None, flavor=None, local_dir=None)
        answers = scaffold.resolve_fields(flags, yes=True, interactive=True,
                                          ask=lambda field, note: "PROMPTED")
        assert answers["image"].value == "ubuntu:22.04"
        assert answers["image"].origin == "flag"
        assert answers["type"].value == "container"
        assert answers["type"].origin == "yes"  # --yes, never prompted
        assert answers["upgrader"].origin == "yes"

    def test_proposed_restricted_kind_options(self, monkeypatch):
        flags = Namespace(image=None, type=None, upgrader="proposed",
                          kind=None, flavor=None, local_dir=None)
        seen: list[tuple[str, tuple]] = []

        def ask(field, note):
            seen.append((field.key, field.options))
            return field.options[0]

        answers = scaffold.resolve_fields(flags, yes=False, interactive=True,
                                          ask=ask)
        assert answers["kind"].value == "lts"
        assert ("kind", ("lts",)) in seen  # devel not offered for proposed

    def test_non_tty_no_default_raises_missing_answer(self):
        flags = Namespace(image=None, type=None, upgrader=None, kind=None,
                          flavor=None, local_dir=None)
        with pytest.raises(scaffold.MissingAnswer):
            scaffold.resolve_fields(flags, yes=False, interactive=False)

    def test_local_dir_not_resolved_for_published(self):
        flags = Namespace(image=None, type=None, upgrader=None, kind=None,
                          flavor=None, local_dir=None)
        answers = scaffold.resolve_fields(flags, yes=True, interactive=False)
        assert "local_dir" not in answers
