"""Unit tests for the deb822 sources engine (:mod:`upgrade_verify.sources`).

Hermetic: everything runs on the fixture file (a verbatim copy of the
ubuntu:24.04 image's ``/etc/apt/sources.list.d/ubuntu.sources``, comments
included) and small inline deb822 documents — no container, no LXD.
"""

from __future__ import annotations

import pytest

from upgrade_verify import sources
from upgrade_verify.manifest import SourcesBlock, Toggles
from tests.conftest import FIXTURES

#: The stock noble-image deb822 file (two stanzas, comment blocks).
FIXTURE = (FIXTURES / "ubuntu.sources").read_text(encoding="utf-8")

#: One archive stanza without the extra pockets/components.
BARE = (
    "Types: deb\n"
    "URIs: http://archive.ubuntu.com/ubuntu/\n"
    "Suites: noble noble-updates\n"
    "Components: main\n"
    "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
)

#: A security-host stanza (as in the stock file, minus the comments).
SECURITY = (
    "\nTypes: deb\n"
    "URIs: http://security.ubuntu.com/ubuntu/\n"
    "Suites: noble-security\n"
    "Components: main\n"
    "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
)

#: A third-party (PPA) stanza, used to prove the mirror rewrite leaves
#: non-official URIs alone.
PPA_STANZA = (
    "\nTypes: deb\n"
    "URIs: https://ppa.launchpadcontent.net/owner/name/ubuntu\n"
    "Suites: noble\n"
    "Components: main\n"
    "Signed-By: /etc/apt/keyrings/owner-ubuntu-name.asc\n"
)


def parse(text: str) -> list[sources.Stanza]:
    return sources.parse_deb822(text)


def transform(text: str, block: SourcesBlock,
              codename: str = "noble") -> list[sources.Stanza]:
    stanzas = parse(text)
    sources.transform_sources(stanzas, codename, block)
    return stanzas


# ---------------------------------------------------------------------------
# Parsing / rendering
# ---------------------------------------------------------------------------


class TestParse:
    def test_parses_the_stock_image_file(self):
        stanzas = parse(FIXTURE)
        assert len(stanzas) == 2
        assert stanzas[0].fields["Types"] == ["deb"]
        assert stanzas[0].fields["URIs"] == ["http://archive.ubuntu.com/ubuntu/"]
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-backports",
        ]
        assert stanzas[0].fields["Components"] == [
            "main", "universe", "restricted", "multiverse",
        ]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_comments_are_preserved(self):
        stanzas = parse(FIXTURE)
        assert any("UpgradeNotes" in comment for comment in stanzas[0].comments)
        assert any("security updates" in comment
                   for comment in stanzas[1].comments)

    def test_render_is_stable_after_one_round_trip(self):
        once = sources.render_deb822(parse(FIXTURE))
        assert once == sources.render_deb822(parse(once))

    def test_continuation_lines_extend_the_previous_field(self):
        text = ("Types: deb\n"
                "URIs: http://a/ubuntu/\n"
                " http://b/ubuntu/\n"
                "Suites: noble\n")
        assert parse(text)[0].fields["URIs"] == [
            "http://a/ubuntu/", "http://b/ubuntu/",
        ]

    def test_a_line_without_a_colon_is_a_hard_error(self):
        with pytest.raises(sources.SourcesError,
                           match=r"malformed deb822 line 2"):
            parse("Types: deb\nthis is not deb822\n")

    def test_orphan_trailing_comments_are_kept(self):
        stanzas = parse(BARE + "\n# trailing note\n")
        assert stanzas[-1].fields == {}
        assert stanzas[-1].comments == ["# trailing note"]


# ---------------------------------------------------------------------------
# Pockets
# ---------------------------------------------------------------------------


class TestPockets:
    def test_enable_adds_the_suite_to_the_archive_stanza(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=Toggles(enable=["proposed"])))
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-backports", "noble-proposed",
        ]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_enable_targets_official_stanzas_not_the_security_one(self):
        stanzas = transform(BARE + SECURITY, SourcesBlock(
            pockets=Toggles(enable=["proposed"])))
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-proposed",
        ]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_enable_security_falls_back_to_the_first_stanza(self):
        stanzas = transform(BARE, SourcesBlock(
            pockets=Toggles(enable=["security"])))
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-security",
        ]

    def test_enable_existing_pocket_changes_nothing(self):
        stanzas = parse(FIXTURE)
        changed = sources.transform_sources(
            stanzas, "noble", SourcesBlock(pockets=Toggles(enable=["updates"])))
        assert changed is False
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-backports",
        ]

    def test_enable_the_release_pocket_restores_the_bare_suite(self):
        stanzas = transform(BARE, SourcesBlock(
            pockets=Toggles(disable=["release"])))
        assert stanzas[0].fields["Suites"] == ["noble-updates"]

    def test_enable_with_no_stanzas_at_all_is_an_error(self):
        with pytest.raises(sources.SourcesError, match="no stanza"):
            sources.transform_sources(
                parse(""), "noble",
                SourcesBlock(pockets=Toggles(enable=["updates"])))

    def test_disable_removes_the_suite_from_every_stanza(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=Toggles(disable=["updates"])))
        assert stanzas[0].fields["Suites"] == ["noble", "noble-backports"]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_disabling_the_only_suite_drops_the_stanza(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=Toggles(disable=["security"])))
        assert len(stanzas) == 1
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-backports",
        ]

    def test_a_pocket_in_both_enable_and_disable_is_rejected(self):
        with pytest.raises(sources.SourcesError,
                           match="'updates' appears in both"):
            sources.transform_sources(
                parse(FIXTURE), "noble",
                SourcesBlock(pockets=Toggles(enable=["updates"],
                                              disable=["updates"])))


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------


class TestComponents:
    def test_enable_adds_to_every_stanza_with_components(self):
        stanzas = transform(BARE + SECURITY, SourcesBlock(
            components=Toggles(enable=["universe", "multiverse"])))
        assert stanzas[0].fields["Components"] == [
            "main", "universe", "multiverse",
        ]
        assert stanzas[1].fields["Components"] == [
            "main", "universe", "multiverse",
        ]

    def test_disable_removes_from_every_stanza(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            components=Toggles(disable=["universe"])))
        for stanza in stanzas:
            assert stanza.fields["Components"] == ["main", "restricted",
                                                   "multiverse"]

    def test_a_component_in_both_enable_and_disable_is_rejected(self):
        with pytest.raises(sources.SourcesError,
                           match="'universe' appears in both"):
            sources.transform_sources(
                parse(FIXTURE), "noble",
                SourcesBlock(components=Toggles(enable=["universe"],
                                                disable=["universe"])))


# ---------------------------------------------------------------------------
# Mirror / replace
# ---------------------------------------------------------------------------


class TestMirror:
    def test_mirror_rewrites_official_uris_only(self):
        stanzas = transform(FIXTURE + PPA_STANZA, SourcesBlock(
            mirror="http://mirror.example.com/ubuntu"))
        assert stanzas[0].fields["URIs"] == ["http://mirror.example.com/ubuntu/"]
        assert stanzas[1].fields["URIs"] == ["http://mirror.example.com/ubuntu/"]
        assert stanzas[2].fields["URIs"] == [
            "https://ppa.launchpadcontent.net/owner/name/ubuntu",
        ]

    def test_mirror_gets_a_trailing_slash(self):
        stanzas = transform(BARE, SourcesBlock(mirror="http://m.example/u"))
        assert stanzas[0].fields["URIs"] == ["http://m.example/u/"]


class TestReplace:
    def test_replace_keeps_only_the_enabled_sets(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=Toggles(enable=["updates"]),
            components=Toggles(enable=["main", "universe"]),
            replace=True))
        # the security stanza's only suite was not in the allowed set
        assert len(stanzas) == 1
        assert stanzas[0].fields["Suites"] == ["noble", "noble-updates"]
        assert stanzas[0].fields["Components"] == ["main", "universe"]

    def test_replace_with_no_pocket_enables_keeps_the_release_suite(self):
        stanzas = transform(BARE, SourcesBlock(
            components=Toggles(enable=["main"]), replace=True))
        assert stanzas[0].fields["Suites"] == ["noble"]
        assert stanzas[0].fields["Components"] == ["main"]


# ---------------------------------------------------------------------------
# Effective-set read-back and request recording
# ---------------------------------------------------------------------------


class TestEffectiveSets:
    def test_reads_back_pockets_and_components(self):
        assert sources.effective_sets(parse(FIXTURE), "noble") == {
            "pockets": ["backports", "release", "security", "updates"],
            "components": ["main", "multiverse", "restricted", "universe"],
        }

    def test_read_back_reflects_applied_changes(self):
        block = SourcesBlock(pockets=Toggles(disable=["backports"]))
        stanzas = parse(FIXTURE)
        sources.transform_sources(stanzas, "noble", block)
        assert sources.effective_sets(stanzas, "noble") == {
            "pockets": ["release", "security", "updates"],
            "components": ["main", "multiverse", "restricted", "universe"],
        }

    def test_suites_of_other_releases_are_ignored(self):
        text = BARE + ("\nTypes: deb\nURIs: http://archive.ubuntu.com/ubuntu/\n"
                       "Suites: questing questing-updates\nComponents: main\n")
        assert sources.effective_sets(parse(text), "noble") == {
            "pockets": ["release", "updates"],
            "components": ["main"],
        }


class TestRequestRecording:
    def test_requested_changes_mirror_the_block(self):
        block = SourcesBlock(pockets=Toggles(enable=["updates"]),
                             mirror="http://m.example/ubuntu/")
        assert sources.requested_changes(block) == {
            "pockets": {"enable": ["updates"], "disable": []},
            "components": {"enable": [], "disable": []},
            "ppas": [],
            "mirror": "http://m.example/ubuntu/",
            "proxy": None,
            "replace": False,
        }

    def test_has_requests(self):
        assert not sources.has_requests(SourcesBlock())
        assert sources.has_requests(SourcesBlock(replace=True))
        assert sources.has_requests(SourcesBlock(
            pockets=Toggles(enable=["updates"])))
        assert sources.has_requests(SourcesBlock(
            components=Toggles(disable=["universe"])))
        assert sources.has_requests(SourcesBlock(ppas=["ppa:o/n"]))
        assert sources.has_requests(SourcesBlock(mirror="http://m/"))
        assert sources.has_requests(SourcesBlock(proxy="http://p:3128"))


# ---------------------------------------------------------------------------
# PPA / proxy builders
# ---------------------------------------------------------------------------


class TestBuilders:
    def test_ppa_argv_uses_add_apt_repository_without_update(self):
        assert sources.ppa_argv("ppa:owner/name") == [
            "add-apt-repository", "--yes", "--no-update", "ppa:owner/name",
        ]

    def test_proxy_conf_sets_both_schemes(self):
        assert sources.proxy_conf("http://proxy.example.com:3128") == (
            'Acquire::http::Proxy "http://proxy.example.com:3128";\n'
            'Acquire::https::Proxy "http://proxy.example.com:3128";\n'
        )

    def test_proxy_conf_escapes_quotes(self):
        assert '"a\\"b"' in sources.proxy_conf('a"b')
