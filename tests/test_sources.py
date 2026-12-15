"""Unit tests for the deb822 sources engine (:mod:`upgrade_verify.sources`).

Hermetic: everything runs on the fixture file (a verbatim copy of the
ubuntu:24.04 image's ``/etc/apt/sources.list.d/ubuntu.sources``, comments
included) and small inline deb822 documents — no container, no LXD.
"""

from __future__ import annotations

import pytest

from upgrade_verify import sources
from upgrade_verify.manifest import SourcesBlock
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
    def test_set_adds_missing_and_removes_extra_suites(self):
        # the fixture image has release/updates/backports in the
        # archive stanza and security in its own stanza
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=["release", "updates", "security"]))
        assert stanzas[0].fields["Suites"] == ["noble", "noble-updates"]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_set_adds_a_missing_pocket_to_the_canonical_stanza(self):
        # proposed is missing from both stanzas; it lands on the
        # archive stanza (the canonical target for non-security pockets)
        stanzas = transform(BARE + SECURITY, SourcesBlock(
            pockets=["release", "updates", "security", "proposed"]))
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-proposed",
        ]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_set_adding_a_missing_pocket_on_the_bare_file(self):
        stanzas = transform(BARE, SourcesBlock(
            pockets=["release", "updates", "proposed"]))
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-proposed",
        ]

    def test_set_adds_security_via_the_first_stanza_when_no_security_host(self):
        stanzas = transform(BARE, SourcesBlock(pockets=["security"]))
        # add-then-filter: the suite was missing, added to the only
        # stanza, and the unlisted suites were removed from it
        assert stanzas[0].fields["Suites"] == ["noble-security"]

    def test_set_adding_a_missing_pocket_and_emptying_another_stanza(self):
        # proposed is missing (added), the security stanza's suite is
        # unlisted (stanza emptied and dropped)
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=["release", "updates", "proposed"]))
        assert len(stanzas) == 1
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-proposed",
        ]

    def test_set_drops_a_stanza_the_filter_empties(self):
        stanzas = transform(FIXTURE, SourcesBlock(pockets=["updates"]))
        # the security stanza's only suite was not in the set
        assert len(stanzas) == 1
        assert stanzas[0].fields["Suites"] == ["noble-updates"]

    def test_set_equal_to_the_image_leaves_the_file_unchanged(self):
        stanzas = parse(FIXTURE)
        changed = sources.transform_sources(
            stanzas, "noble",
            SourcesBlock(pockets=["release", "updates", "security",
                                  "backports"]))
        assert changed is False
        assert stanzas[0].fields["Suites"] == [
            "noble", "noble-updates", "noble-backports",
        ]
        assert stanzas[1].fields["Suites"] == ["noble-security"]

    def test_set_with_no_stanzas_at_all_is_an_error(self):
        with pytest.raises(sources.SourcesError, match="no stanza"):
            sources.transform_sources(
                parse(""), "noble", SourcesBlock(pockets=["updates"]))

    def test_pocket_set_result_reads_back_exactly(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            pockets=["release", "updates", "security"]))
        assert sources.effective_sets(stanzas, "noble")["pockets"] == [
            "release", "security", "updates",
        ]


# ---------------------------------------------------------------------------
# Components
# ---------------------------------------------------------------------------


class TestComponents:
    def test_set_is_exact_for_every_stanza_with_components(self):
        stanzas = transform(FIXTURE, SourcesBlock(
            components=["main", "universe"]))
        for stanza in stanzas:
            assert stanza.fields["Components"] == ["main", "universe"]

    def test_set_preserves_the_author_order(self):
        stanzas = transform(BARE + SECURITY, SourcesBlock(
            components=["multiverse", "main"]))
        assert stanzas[0].fields["Components"] == ["multiverse", "main"]
        assert stanzas[1].fields["Components"] == ["multiverse", "main"]

    def test_set_leaves_stanzas_without_a_components_field_alone(self):
        no_components = (
            "\nTypes: deb\n"
            "URIs: http://example.com/repo/\n"
            "Suites: noble\n"
        )
        stanzas = transform(BARE + no_components, SourcesBlock(
            components=["main"]))
        assert stanzas[0].fields["Components"] == ["main"]
        assert "Components" not in stanzas[1].fields

    def test_set_equal_to_the_image_leaves_the_file_unchanged(self):
        stanzas = parse(FIXTURE)
        changed = sources.transform_sources(
            stanzas, "noble",
            SourcesBlock(components=["main", "universe", "restricted",
                                     "multiverse"]))
        assert changed is False
        assert stanzas[0].fields["Components"] == [
            "main", "universe", "restricted", "multiverse",
        ]


# ---------------------------------------------------------------------------
# Mirror / combined requests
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


class TestCombinedRequests:
    def test_pockets_components_and_mirror_compose(self):
        stanzas = transform(FIXTURE + PPA_STANZA, SourcesBlock(
            pockets=["release", "updates", "security"],
            components=["main", "restricted"],
            mirror="http://mirror.example.com/ubuntu"))
        # the PPA stanza survives the pocket set: its `noble` suite is
        # the release pocket
        assert len(stanzas) == 3
        assert stanzas[0].fields["Suites"] == ["noble", "noble-updates"]
        assert stanzas[0].fields["Components"] == ["main", "restricted"]
        assert stanzas[0].fields["URIs"] == ["http://mirror.example.com/ubuntu/"]
        assert stanzas[1].fields["Suites"] == ["noble-security"]
        assert stanzas[1].fields["Components"] == ["main", "restricted"]
        assert stanzas[1].fields["URIs"] == ["http://mirror.example.com/ubuntu/"]
        assert stanzas[2].fields["Suites"] == ["noble"]
        assert stanzas[2].fields["Components"] == ["main", "restricted"]
        assert stanzas[2].fields["URIs"] == [
            "https://ppa.launchpadcontent.net/owner/name/ubuntu",
        ]

    def test_ppas_and_proxy_are_not_the_transforms_business(self):
        # ppas/proxy never touch the stanzas; the pipeline executes/
        # pushes them separately
        stanzas = parse(FIXTURE)
        changed = sources.transform_sources(
            stanzas, "noble",
            SourcesBlock(ppas=["ppa:owner/name"], proxy="http://p:3128"))
        assert changed is False
        assert stanzas == parse(FIXTURE)

    def test_no_requests_at_all_change_nothing(self):
        stanzas = parse(FIXTURE)
        assert sources.transform_sources(
            stanzas, "noble", SourcesBlock()) is False
        assert stanzas == parse(FIXTURE)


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
        block = SourcesBlock(pockets=["release", "updates", "security"])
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
        block = SourcesBlock(pockets=["release", "updates"],
                             mirror="http://m.example/ubuntu/")
        assert sources.requested_changes(block) == {
            "pockets": ["release", "updates"],
            "components": None,
            "ppas": [],
            "mirror": "http://m.example/ubuntu/",
            "proxy": None,
        }

    def test_absent_sets_record_as_none(self):
        # None records "field absent → image default", distinct from
        # an (invalid) empty list
        assert sources.requested_changes(SourcesBlock()) == {
            "pockets": None,
            "components": None,
            "ppas": [],
            "mirror": None,
            "proxy": None,
        }

    def test_has_requests(self):
        assert not sources.has_requests(SourcesBlock())
        assert sources.has_requests(SourcesBlock(pockets=["updates"]))
        assert sources.has_requests(SourcesBlock(components=["main"]))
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
