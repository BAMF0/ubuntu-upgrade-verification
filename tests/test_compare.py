"""Unit tests for the state collectors and pre/post diff
(:mod:`upgrade_verify.compare`) — parsers and diff are pure; collection
runs against the fake pylxd client."""

from __future__ import annotations

import json

import pytest

from upgrade_verify import compare
from tests import fake_lxd


# ---------------------------------------------------------------------------
# Collection script output parsing
# ---------------------------------------------------------------------------


def collected(*, codename="noble", release="24.04", suites=None,
              packages="", essential="", manual="") -> str:
    """A full COLLECT_SCRIPT output fixture."""
    return (
        "uv:os-release\n"
        f'PRETTY_NAME="Ubuntu {release} LTS"\n'
        "NAME=\"Ubuntu\"\n"
        f"VERSION_ID={release}\n"
        f"VERSION_CODENAME={codename}\n"
        "ID=ubuntu\n"
        "# a comment that is not a field\n"
        "uv:packages\n"
        "ii |bash|5.2-1\n"
        "hi |sl|1.0.0\n"
        "rc |old-pkg|2.0\n"
        f"{packages}"
        "uv:essential\n"
        "bash|yes\n"
        "notessential|no\n"
        f"{essential}"
        "uv:manual\n"
        "bash\n"
        "sl\n"
        f"{manual}"
        "uv:sources\n"
        "### /etc/apt/sources.list.d/ubuntu.sources\n"
        f"Suites: {suites or f'{codename} {codename}-updates'}\n"
    )


class TestParseCollectedOutput:
    def test_os_release_fields_and_quoting(self):
        state = compare.parse_collected_output(collected())
        assert state["os_release"]["PRETTY_NAME"] == "Ubuntu 24.04 LTS"
        assert state["os_release"]["VERSION_ID"] == "24.04"
        assert state["os_release"]["VERSION_CODENAME"] == "noble"
        assert "comment" not in " ".join(state["os_release"])

    def test_packages_statuses_and_versions(self):
        state = compare.parse_collected_output(collected())
        assert state["packages"]["bash"] == {"status": "ii",
                                            "version": "5.2-1"}
        # a held package: want flag 'h', state 'i'
        assert state["packages"]["sl"] == {"status": "hi",
                                           "version": "1.0.0"}
        assert state["packages"]["old-pkg"] == {"status": "rc",
                                                "version": "2.0"}

    def test_essential_and_manual(self):
        state = compare.parse_collected_output(collected())
        assert state["essential"] == ["bash"]  # 'no' entries excluded
        assert state["manual"] == ["bash", "sl"]

    def test_sources_text_is_preserved_verbatim(self):
        state = compare.parse_collected_output(collected(
            suites="noble noble-updates noble-security"))
        assert state["sources"].startswith(
            "### /etc/apt/sources.list.d/ubuntu.sources")
        assert "noble-security" in state["sources"]

    def test_sections_can_come_out_of_order_or_partially_empty(self):
        text = ("uv:manual\nbash\n"
                "uv:os-release\nVERSION_CODENAME=noble\n"
                "uv:packages\n")
        state = compare.parse_collected_output(text)
        assert state["manual"] == ["bash"]
        assert state["os_release"] == {"VERSION_CODENAME": "noble"}
        assert state["packages"] == {}
        assert state["sources"] == ""


class TestInstalledPackages:
    def test_installed_excludes_rc_and_not_installed(self):
        state = compare.parse_collected_output(collected())
        installed = compare.installed_packages(state)
        assert installed == {"bash": "5.2-1", "sl": "1.0.0"}

    def test_broken_packages_from_the_status_abbreviation(self):
        state = compare.parse_collected_output(collected(
            packages="iu |half-packed|1\nif |half-config|1\n"))
        assert compare.broken_packages(state) == ["half-config",
                                                 "half-packed"]


class TestReferencedCodenames:
    def test_deb822_suites_field(self):
        text = ("Suites: noble noble-updates noble-backports\n"
                "URIs: http://archive.ubuntu.com/ubuntu\n")
        assert compare.referenced_codenames(text) == {"noble"}

    def test_legacy_deb_lines_with_options(self):
        text = ("deb [arch=amd64] http://archive.ubuntu.com/ubuntu "
                "resolute main\n"
                "deb-src http://security.ubuntu.com/ubuntu "
                "resolute-security universe\n")
        assert compare.referenced_codenames(text) == {"resolute"}

    def test_comments_and_uris_do_not_count(self):
        text = ("# noble mentioned in a comment\n"
                "Types: deb\nURIs: http://archive.ubuntu.com/ubuntu\n")
        assert compare.referenced_codenames(text) == set()


class TestCollectState:
    def test_collects_via_one_exec_and_stamps_the_time(self):
        instance = fake_lxd.FakeInstance("uv-x", exec_results=[
            fake_lxd.FakeExecResult(0, collected()),
        ])
        state = compare.collect_state(instance)
        assert state["os_release"]["VERSION_CODENAME"] == "noble"
        assert state["collected_at"]
        # exactly one exec, the fixed collection script
        assert len(instance.execute_calls) == 1
        assert list(instance.execute_calls[0][0][0:2]) == ["sh", "-c"]
        assert "uv:os-release" in instance.execute_calls[0][0][2]

    def test_exec_failure_raises_a_collection_error(self):
        instance = fake_lxd.FakeInstance("uv-x", exec_results=[
            fake_lxd.FakeExecResult(127, "", "sh: boom"),
        ])
        with pytest.raises(compare.StateCollectionError) as excinfo:
            compare.collect_state(instance)
        assert "exit code 127" in str(excinfo.value)

    def test_empty_output_raises_a_collection_error(self):
        instance = fake_lxd.FakeInstance("uv-x", exec_results=[
            fake_lxd.FakeExecResult(0, "\n"),
        ])
        with pytest.raises(compare.StateCollectionError):
            compare.collect_state(instance)


class TestStateFiles:
    def test_write_and_load_round_trip(self, tmp_path):
        from upgrade_verify import state as state_module

        store = state_module.RunStore(tmp_path / "run")
        data = compare.parse_collected_output(collected())
        path = compare.write_state_file(store, "pre", data)
        assert path == tmp_path / "run" / "states" / "pre.json"
        assert compare.load_state_file(path) == data

    def test_load_missing_file_is_a_clear_error(self, tmp_path):
        with pytest.raises(compare.StateCollectionError) as excinfo:
            compare.load_state_file(tmp_path / "states" / "pre.json")
        assert "not found" in str(excinfo.value)

    def test_load_malformed_file_is_a_clear_error(self, tmp_path):
        path = tmp_path / "pre.json"
        path.write_text("{nope", encoding="utf-8")
        with pytest.raises(compare.StateCollectionError) as excinfo:
            compare.load_state_file(path)
        assert "not valid JSON" in str(excinfo.value)


# ---------------------------------------------------------------------------
# The diff (compare verb core)
# ---------------------------------------------------------------------------


def noble_state() -> dict:
    return compare.parse_collected_output(collected(
        packages="ii |kubuntu-desktop|1.0\n"
                 "ii |vanishing|1.0\n"
                 "ii |upgradable|1.0\n"))


def resolute_state() -> dict:
    return compare.parse_collected_output(collected(
        codename="resolute", release="26.04",
        suites="resolute resolute-updates resolute-security",
        packages="ii |kubuntu-desktop|1.1\n"
                 "ii |upgradable|2.0\n"
                 "ii |brand-new|1.0\n"))


class TestDiffStates:
    def test_os_release_change(self):
        diff = compare.diff_states(noble_state(), resolute_state())
        changed = diff["os_release"]["changed"]
        assert changed["VERSION_ID"] == ["24.04", "26.04"]
        assert changed["VERSION_CODENAME"] == ["noble", "resolute"]
        assert changed["PRETTY_NAME"][0].startswith("Ubuntu 24.04")
        assert "ID" not in changed  # unchanged fields are not listed

    def test_sources_change(self):
        diff = compare.diff_states(noble_state(), resolute_state())
        assert diff["sources"]["changed"] is True
        assert diff["sources"]["pre_codenames"] == ["noble"]
        assert diff["sources"]["post_codenames"] == ["resolute"]

    def test_package_add_remove_upgrade(self):
        diff = compare.diff_states(noble_state(), resolute_state())
        packages = diff["packages"]
        assert packages["added"] == {"brand-new": "1.0"}
        assert packages["removed"] == {"vanishing": "1.0"}
        assert packages["upgraded"] == {
            "upgradable": ["1.0", "2.0"],
            "kubuntu-desktop": ["1.0", "1.1"],
        }
        # kubuntu-desktop kept at a different version: upgraded, not removed
        assert "kubuntu-desktop" not in packages["removed"]
        assert packages["counts"] == {
            "pre": 5, "post": 5, "added": 1, "removed": 1, "upgraded": 2,
        }

    def test_identical_states_diff_to_nothing(self):
        state = noble_state()
        diff = compare.diff_states(state, state)
        assert diff["os_release"]["changed"] == {}
        assert diff["sources"]["changed"] is False
        assert diff["packages"]["added"] == {}
        assert diff["packages"]["removed"] == {}
        assert diff["packages"]["upgraded"] == {}


class TestFormatDiff:
    def test_renders_the_changes(self):
        diff = compare.diff_states(noble_state(), resolute_state())
        text = compare.format_diff(diff, run_id="noble-lts-x")
        assert "== upgrade-verify compare — run noble-lts-x ==" in text
        assert "os-release: changed" in text
        assert "VERSION_CODENAME: 'noble' -> 'resolute'" in text
        assert "apt sources: changed" in text
        assert "1 added, 1 removed, 2 upgraded" in text
        assert "added (1):" in text and "brand-new" in text
        assert "removed (1):" in text and "vanishing" in text
        assert "upgraded (2):" in text
        assert "upgradable 1.0 -> 2.0" in text
        assert "kubuntu-desktop 1.0 -> 1.1" in text

    def test_renders_unchanged_states(self):
        state = noble_state()
        text = compare.format_diff(compare.diff_states(state, state))
        assert "os-release: unchanged" in text
        assert "apt sources: unchanged" in text

    def test_long_lists_are_truncated(self):
        pre = noble_state()
        post = compare.parse_collected_output(collected(
            packages="".join(f"ii |new-{i}|1\n" for i in range(60))))
        text = compare.format_diff(compare.diff_states(pre, post))
        assert "… and 10 more" in text


def test_diff_output_is_json_serializable():
    diff = compare.diff_states(noble_state(), resolute_state())
    json.dumps(diff)
