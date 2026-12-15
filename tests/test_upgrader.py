"""Unit tests for the subject-side helpers (upgrader.py): preflight
argv, detached runner, local-subject tarball, payload digest and the
git identity queries (spec C)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import tarfile
import io

import pytest

from upgrade_verify import manifest as mf
from upgrade_verify import upgrader
from tests.conftest import MINIMAL_MANIFEST_YAML, run_git


def load(tmp_path, text) -> mf.Manifest:
    (tmp_path / "upgrade-test.yaml").write_text(text, encoding="utf-8")
    return mf.load_manifest(tmp_path).manifest


PUBLISHED_LTS = MINIMAL_MANIFEST_YAML
PUBLISHED_DEVEL = ('image: "ubuntu:24.04"\nupgrade:\n  kind: devel\n'
                   '  upgrader: published\n')
PROPOSED = ('image: "ubuntu:24.04"\nupgrade:\n  kind: lts\n'
            '  upgrader: proposed\n')
LOCAL = ('image: "ubuntu:24.04"\nupgrade:\n  upgrader: local\n'
         '  local:\n    dir: {dir}\n')


class TestPreflightArgv:
    """The no-op preflight (do-release-upgrade -c semantics, §2.1)."""

    def test_published_lts_checks_with_c(self, tmp_path):
        m = load(tmp_path, PUBLISHED_LTS)
        assert upgrader.preflight_argv(m) == ["do-release-upgrade", "-c"]

    def test_published_devel_mirrors_the_d_channel(self, tmp_path):
        m = load(tmp_path, PUBLISHED_DEVEL)
        assert upgrader.preflight_argv(m) == ["do-release-upgrade", "-c", "-d"]

    def test_proposed_mirrors_the_p_channel(self, tmp_path):
        m = load(tmp_path, PROPOSED)
        assert upgrader.preflight_argv(m) == ["do-release-upgrade", "-c", "-p"]

    def test_local_subject_has_no_runtime_preflight(self, tmp_path,
                                                    local_subject):
        m = load(tmp_path, LOCAL.format(dir=local_subject))
        assert upgrader.preflight_argv(m) is None


class TestDetachedRunner:
    def _command(self, m):
        return mf.build_upgrader_command(m)

    def test_script_writes_the_started_marker_then_runs_the_subject(self,
                                                                   tmp_path):
        m = load(tmp_path, PUBLISHED_LTS)
        script = upgrader.detached_runner_script(self._command(m))
        assert script.startswith(
            f"echo $$ > {upgrader.RUN_STARTED_MARKER};")
        assert "do-release-upgrade -f DistUpgradeViewNonInteractive" in script
        assert f"> {upgrader.STDOUT_LOG_PATH} 2>&1" in script
        assert script.endswith(f"echo $? > {upgrader.RUN_RC_PATH}")

    def test_script_creates_the_log_directory_first(self, tmp_path):
        m = load(tmp_path, PUBLISHED_LTS)
        script = upgrader.detached_runner_script(self._command(m))
        # the redirect target's directory must exist before the subject
        # runs, or a fresh container fails the whole launch
        assert f"mkdir -p {upgrader.DIST_UPGRADE_LOG_DIR}" in script
        assert script.index(
            f"mkdir -p {upgrader.DIST_UPGRADE_LOG_DIR}") < script.index(
            f"> {upgrader.STDOUT_LOG_PATH}")

    def test_local_script_cds_into_the_datadir(self, tmp_path, local_subject):
        m = load(tmp_path, LOCAL.format(dir=local_subject))
        script = upgrader.detached_runner_script(self._command(m))
        assert f"cd {shlex.quote('/subject/data')} &&" in script
        assert "python3 /subject/DistUpgrade/dist-upgrade.py --datadir=." \
            in script

    def test_subject_args_with_shell_metacharacters_are_quoted(self, tmp_path):
        text = (PUBLISHED_LTS
                + '  args: ["--flag; rm -rf /", "value with spaces"]\n')
        m = load(tmp_path, text)
        script = upgrader.detached_runner_script(self._command(m))
        # each subject word is shlex-quoted, so the runner's `sh` can
        # never re-interpret an argument's shell metacharacters
        assert shlex.quote("--flag; rm -rf /") in script
        assert shlex.quote("value with spaces") in script

    def test_env_is_exported_before_the_subject_runs(self, tmp_path):
        command = mf.UpgraderCommand(
            argv=["some-subject"],
            env={"RELEASE_UPGRADER_ALLOW_THIRD_PARTY": "True"},
        )
        script = upgrader.detached_runner_script(command)
        assert "export RELEASE_UPGRADER_ALLOW_THIRD_PARTY=True" in script
        assert script.index("export RELEASE_UPGRADER_ALLOW_THIRD_PARTY") \
            < script.index("some-subject")

    def test_env_keys_are_validated_and_values_quoted(self, tmp_path):
        """Increment 6 review follow-up: the env KEY must be a POSIX
        identifier (an `export` name can never be quoted safely —
        quoting alone cannot express a key containing `=`), and the
        VALUE is shlex-quoted against re-interpretation."""
        command = mf.UpgraderCommand(
            argv=["some-subject"],
            env={"RELEASE_UPGRADER_ALLOW_THIRD_PARTY":
                 "True; touch /tmp/pwned"},
        )
        script = upgrader.detached_runner_script(command)
        # the valid key exports verbatim; the hostile value is quoted
        assert "export RELEASE_UPGRADER_ALLOW_THIRD_PARTY=" \
            "'True; touch /tmp/pwned'" in script
        # proof by shell parsing: the export word survives shlex
        # round-tripping with the metacharacters inert — a literal
        # KEY=VALUE word (shlex keeps the following `;` glued, but the
        # metacharacters stay inside the one word), never commands
        export_word = next(word for word in shlex.split(script)
                           if word.startswith("RELEASE_UPGRADER_"))
        assert export_word.startswith(
            "RELEASE_UPGRADER_ALLOW_THIRD_PARTY=True; touch /tmp/pwned")
        assert "touch" not in [w for w in shlex.split(script)
                               if not w.startswith("RELEASE_")]

    @pytest.mark.parametrize("key", ["A; touch /tmp/pwned", "B=f",
                                      "1BAD", "", "with space"])
    def test_env_keys_that_are_not_posix_identifiers_are_rejected(
            self, tmp_path, key):
        command = mf.UpgraderCommand(
            argv=["some-subject"],
            env={key: "x"},
        )
        with pytest.raises(upgrader.SubjectError) as excinfo:
            upgrader.detached_runner_script(command)
        assert "invalid environment variable name" in str(excinfo.value)
        assert "POSIX identifier" in str(excinfo.value)

    def test_launch_argv_nohups_the_script_and_returns_immediately(
            self, tmp_path):
        m = load(tmp_path, PUBLISHED_LTS)
        script = upgrader.detached_runner_script(self._command(m))
        argv = upgrader.launch_argv(self._command(m))
        assert argv[:2] == ["sh", "-c"]
        assert argv[2] == (f"nohup sh -c {shlex.quote(script)} "
                           f">/dev/null 2>&1 &")

    def test_launch_argv_is_shell_valid(self, tmp_path):
        # the inner script quotes survive the outer sh -c round trip
        m = load(tmp_path, PUBLISHED_LTS)
        argv = upgrader.launch_argv(self._command(m))
        outer = argv[2]
        inner = shlex.split(outer)  # parses like sh would
        assert inner[0] == "nohup" and inner[1] == "sh" and inner[2] == "-c"
        # the subject argv appears verbatim inside the runner script
        script_words = shlex.split(inner[3])
        assert "do-release-upgrade" in script_words
        assert "-f" in script_words and \
            "DistUpgradeViewNonInteractive" in script_words


class TestLocalSubjectTarball:
    def test_tarball_contains_the_delivery_members(self, local_subject):
        (local_subject / "do-release-upgrade").write_text("#!/usr/bin/env "
                                                          "python3\n")
        (local_subject / "unrelated.txt").write_text("not shipped\n")
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            names = tar.getnames()
        assert "DistUpgrade/dist-upgrade.py" in names
        assert "data/DistUpgrade.cfg" in names
        assert "do-release-upgrade" in names
        assert not any("unrelated" in name for name in names)

    def test_tarball_content_round_trips(self, local_subject):
        (local_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
            "print('upgrader')\n")
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            member = tar.extractfile(
                "DistUpgrade/dist-upgrade.py").read()
        assert member == b"print('upgrader')\n"

    def test_tarball_members_are_exactly_the_enumeration(self,
                                                         local_subject):
        """One enumeration shared by the tarball and the digest (spec C):
        the tar packs every enumerated member and nothing else — the
        digest therefore covers exactly what ships."""
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n")
        (local_subject / "DistUpgrade" / "link.py").symlink_to(
            "dist-upgrade.py")
        (local_subject / "DistUpgrade" / "nested").mkdir()
        (local_subject / "DistUpgrade" / "nested" / "deep.py").write_text(
            "# deep\n")
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            assert tar.getnames() == [
                arcname for arcname, _ in upgrader.iter_payload(
                    local_subject)]

    def test_tarball_metadata_is_excluded(self, local_subject):
        """No uid/gid/mtime in the members (spec C: the payload's
        identity is its content; two builds of the same checkout carry
        identical member metadata)."""
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n")
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            members = tar.getmembers()
        assert members
        for member in members:
            assert member.mtime == 0
            assert member.uid == 0 and member.gid == 0
            assert member.uname == "" and member.gname == ""

    def test_executable_bit_survives_the_rebuilt_tar(self, local_subject,
                                                     tmp_path):
        """``do-release-upgrade`` must stay executable after the real
        extraction (the pipeline runs ``tar -xzf`` in the container);
        the extraction also proves the member set needs no directory
        entries — tar creates the parents."""
        entry = local_subject / "do-release-upgrade"
        entry.write_text("#!/usr/bin/env python3\n", encoding="utf-8")
        os.chmod(entry, 0o755)
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            assert tar.getmember("do-release-upgrade").mode == 0o755
        tarball_path = tmp_path / "subject.tar.gz"
        tarball_path.write_bytes(tarball)
        extracted = tmp_path / "extracted"
        extracted.mkdir()
        subprocess.run(["tar", "-xzf", str(tarball_path), "-C",
                        str(extracted)], check=True)
        assert (extracted / "do-release-upgrade").stat().st_mode \
            & 0o111  # still executable
        assert (extracted / "DistUpgrade" / "dist-upgrade.py").is_file()
        assert (extracted / "data" / "DistUpgrade.cfg").is_file()

    def test_symlink_members_stay_symlinks(self, local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n")
        (local_subject / "DistUpgrade" / "link.py").symlink_to(
            "dist-upgrade.py")
        tarball = upgrader.tar_local_subject(local_subject)
        with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as tar:
            member = tar.getmember("DistUpgrade/link.py")
        assert member.issym()
        assert member.linkname == "dist-upgrade.py"

    def test_missing_checkout_raises_a_clear_error(self, tmp_path):
        with pytest.raises(upgrader.SubjectError) as excinfo:
            upgrader.tar_local_subject(tmp_path / "nope")
        assert "does not exist" in str(excinfo.value)

    def test_checkout_without_any_member_raises(self, tmp_path):
        (tmp_path / "empty").mkdir()
        with pytest.raises(upgrader.SubjectError) as excinfo:
            upgrader.tar_local_subject(tmp_path / "empty")
        assert "contains none of" in str(excinfo.value)


class TestPayloadEnumeration:
    def test_members_are_files_and_symlinks_in_a_sorted_walk(
            self, local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n")
        (local_subject / "unrelated.txt").write_text("not shipped\n")
        (local_subject / "DistUpgrade" / "nested").mkdir()
        (local_subject / "DistUpgrade" / "nested" / "deep.py").write_text(
            "x\n")
        (local_subject / "DistUpgrade" / "link.py").symlink_to(
            "dist-upgrade.py")
        members = list(upgrader.iter_payload(local_subject))
        # deterministic: top-level members in TARBALL_MEMBERS order,
        # each directory's children sorted by name, depth-first
        assert [arcname for arcname, _ in members] == [
            "DistUpgrade/dist-upgrade.py",
            "DistUpgrade/link.py",
            "DistUpgrade/nested/deep.py",
            "data/DistUpgrade.cfg",
            "do-release-upgrade",
        ]
        # every arcname pairs with its checkout path
        assert all(
            path == local_subject.joinpath(*arcname.split("/"))
            for arcname, path in members)

    def test_symlink_to_a_directory_is_stored_not_descended(self,
                                                            local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n")
        (local_subject / "DistUpgrade" / "elsewhere").mkdir()
        (local_subject / "DistUpgrade" / "elsewhere" / "x.py").write_text(
            "x\n")
        (local_subject / "data" / "link").symlink_to(
            "../DistUpgrade/elsewhere")
        arcnames = [arcname for arcname, _
                    in upgrader.iter_payload(local_subject)]
        assert "data/link" in arcnames               # the link itself
        assert "DistUpgrade/elsewhere/x.py" in arcnames  # via its path
        assert not any(name.startswith("data/link/")
                       for name in arcnames)          # never descended

    def test_missing_checkout_raises(self, tmp_path):
        with pytest.raises(upgrader.SubjectError) as excinfo:
            list(upgrader.iter_payload(tmp_path / "nope"))
        assert "does not exist" in str(excinfo.value)

    def test_checkout_without_any_member_raises(self, tmp_path):
        (tmp_path / "empty").mkdir()
        with pytest.raises(upgrader.SubjectError) as excinfo:
            list(upgrader.iter_payload(tmp_path / "empty"))
        assert "contains none of" in str(excinfo.value)


class TestPayloadDigest:
    def test_digest_ignores_metadata_but_not_content(self, local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n", encoding="utf-8")
        first = upgrader.payload_digest(local_subject)
        assert re.fullmatch(r"[0-9a-f]{64}", first)
        # same content, different mtimes and permissions -> same digest
        for path in (local_subject / "DistUpgrade" / "dist-upgrade.py",
                     local_subject / "data" / "DistUpgrade.cfg",
                     local_subject / "do-release-upgrade"):
            os.utime(path, (1, 1))
            os.chmod(path, 0o755)
        assert upgrader.payload_digest(local_subject) == first
        # a content change -> a different digest
        (local_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
            "#!/usr/bin/env python3\n# changed\n", encoding="utf-8")
        assert upgrader.payload_digest(local_subject) != first

    def test_digest_covers_exactly_the_packed_members(self, local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n", encoding="utf-8")
        first = upgrader.payload_digest(local_subject)
        # a file outside TARBALL_MEMBERS is not packed and not digested
        (local_subject / "unrelated.txt").write_text("no\n",
                                                     encoding="utf-8")
        assert upgrader.payload_digest(local_subject) == first
        # a packed member's change is
        (local_subject / "data" / "extra.cfg").write_text("yes\n",
                                                          encoding="utf-8")
        assert upgrader.payload_digest(local_subject) != first

    def test_symlinks_hash_their_target_string(self, local_subject):
        (local_subject / "do-release-upgrade").write_text(
            "#!/usr/bin/env python3\n", encoding="utf-8")
        (local_subject / "DistUpgrade" / "link.py").symlink_to(
            "dist-upgrade.py")
        first = upgrader.payload_digest(local_subject)
        # same content, retargeted link -> different digest
        (local_subject / "DistUpgrade" / "link.py").unlink()
        (local_subject / "DistUpgrade" / "link.py").symlink_to("other.py")
        assert upgrader.payload_digest(local_subject) != first


class TestGitIdentity:
    def test_clean_checkout_records_the_full_identity(self, git_subject):
        identity = upgrader.git_identity(git_subject)
        assert identity is not None
        assert identity["repo"] == \
            "https://git.example.invalid/ubuntu-release-upgrader.git"
        assert re.fullmatch(r"[0-9a-f]{40}", identity["commit"])
        assert identity["branch"] == "uv-tests"
        assert identity["dirty"] is False

    def test_dirty_checkout_records_the_dirty_flag(self, git_subject):
        (git_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
            "#!/usr/bin/env python3\n# modified\n", encoding="utf-8")
        assert upgrader.git_identity(git_subject)["dirty"] is True

    def test_untracked_files_count_as_dirty(self, git_subject):
        (git_subject / "DistUpgrade" / "untracked.py").write_text(
            "new\n", encoding="utf-8")
        assert upgrader.git_identity(git_subject)["dirty"] is True

    def test_checkout_without_an_origin_records_null_repo(
            self, git_subject):
        run_git(git_subject, "remote", "remove", "origin")
        identity = upgrader.git_identity(git_subject)
        assert identity["repo"] is None
        assert identity["commit"] and identity["branch"]

    def test_non_git_checkout_records_nothing(self, local_subject):
        assert upgrader.git_identity(local_subject) is None

    def test_missing_directory_records_nothing(self, tmp_path):
        assert upgrader.git_identity(tmp_path / "nope") is None

    def test_missing_git_binary_records_nothing(self, git_subject):
        def no_git(*args, **kwargs):
            raise FileNotFoundError("git: not found")

        assert upgrader.git_identity(git_subject, run=no_git) is None


class TestGitDiff:
    def test_clean_checkout_diffs_empty(self, git_subject):
        assert upgrader.git_diff(git_subject) == ""

    def test_dirty_checkout_diff_carries_the_modification(self, git_subject):
        (git_subject / "DistUpgrade" / "dist-upgrade.py").write_text(
            "#!/usr/bin/env python3\n# modified\n", encoding="utf-8")
        diff = upgrader.git_diff(git_subject)
        assert "+# modified" in diff
        assert "dist-upgrade.py" in diff

    def test_untracked_files_are_not_in_the_diff(self, git_subject):
        # spec C: the accepted asymmetry — untracked files are in the
        # digest but not in `git diff`; the digest is authoritative
        (git_subject / "DistUpgrade" / "untracked.py").write_text(
            "new\n", encoding="utf-8")
        assert upgrader.git_diff(git_subject) == ""

    def test_non_git_checkout_returns_none(self, local_subject):
        assert upgrader.git_diff(local_subject) is None

    def test_missing_git_binary_returns_none(self, git_subject):
        def no_git(*args, **kwargs):
            raise FileNotFoundError("git: not found")

        assert upgrader.git_diff(git_subject, run=no_git) is None


class TestCheckoutIsUntouched:
    """Spec C: identity capture is read-only over the checkout — every
    git query, the digest and the tarball build leave the worktree
    (contents, modes, timestamps) exactly as they found it."""

    def test_identity_capture_does_not_touch_the_worktree(self, git_subject):
        def snapshot(checkout: Path) -> dict:
            return {
                str(path.relative_to(checkout)): (
                    path.read_bytes(),
                    path.stat().st_mode & 0o7777,
                    path.stat().st_mtime,
                )
                for path in sorted(checkout.rglob("*"))
                if path.is_file() and ".git" not in path.parts
            }

        before = snapshot(git_subject)
        upgrader.git_identity(git_subject)
        upgrader.git_diff(git_subject)
        upgrader.payload_digest(git_subject)
        upgrader.tar_local_subject(git_subject)
        assert snapshot(git_subject) == before


def test_paths_are_where_the_poll_loop_expects_them():
    # the runner's markers live on /run (tmpfs) while the redirected
    # stdout lives on the root fs — the asymmetry the poll loop's
    # post-mortem archive depends on (proposal §5)
    assert upgrader.RUN_RC_PATH.startswith("/run/")
    assert upgrader.RUN_STARTED_MARKER.startswith("/run/")
    assert upgrader.STDOUT_LOG_PATH.startswith("/var/log/dist-upgrade/")
    assert upgrader.MAIN_LOG_PATH == \
        "/var/log/dist-upgrade/main.log"
    assert "uv-stdout.log" in upgrader.ARCHIVED_LOG_NAMES
