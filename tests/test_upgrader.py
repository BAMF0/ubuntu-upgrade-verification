"""Unit tests for the subject-side helpers (upgrader.py): preflight
argv, detached runner, local-subject tarball."""

from __future__ import annotations

import shlex
import tarfile
import io

import pytest

from upgrade_verify import manifest as mf
from upgrade_verify import upgrader
from tests.conftest import MINIMAL_MANIFEST_YAML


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
        assert "DistUpgrade" in names
        assert "data" in names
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

    def test_missing_checkout_raises_a_clear_error(self, tmp_path):
        with pytest.raises(upgrader.SubjectError) as excinfo:
            upgrader.tar_local_subject(tmp_path / "nope")
        assert "does not exist" in str(excinfo.value)

    def test_checkout_without_any_member_raises(self, tmp_path):
        (tmp_path / "empty").mkdir()
        with pytest.raises(upgrader.SubjectError) as excinfo:
            upgrader.tar_local_subject(tmp_path / "empty")
        assert "contains none of" in str(excinfo.value)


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
