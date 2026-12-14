"""The subject side of the upgrade phase (proposal §2/§5).

Everything the upgrade phase needs to *run* an upgrader inside the
container, kept free of LXD and pipeline knowledge so it is trivially
unit-testable:

* :func:`preflight_argv` — the subject-specific no-op check
  (``do-release-upgrade -c``, mirroring the subject's own ``-d``/``-p``
  channel; ``None`` for the local subject, whose no-op case is excluded
  at manifest load via the ``Sources:From`` validation);
* :func:`detached_runner_script` / :func:`launch_argv` — the hardened
  detached runner (proposal §5): one ``execute()`` that returns
  immediately (``nohup sh -c '…' &``), writing a ``/run`` started
  marker, redirecting the subject's stdout to a *root-fs* path (survives
  container stops) and the exit code to ``/run/uv-upgrade.rc`` (tmpfs —
  only meaningful while the container lives);
* :func:`tar_local_subject` — the local subject's delivery payload: a
  gzipped tar of the checkout's ``DistUpgrade/``, ``data/`` and
  ``do-release-upgrade`` members (proposal §2.5; the pipeline pushes
  and extracts it to ``/subject``).

Container-side paths are constants here so the pipeline, the tests and
the docs agree on them.
"""

from __future__ import annotations

import io
import re
import shlex
import tarfile
from pathlib import Path

from . import manifest as manifest_module
from .manifest import Manifest, UpgraderCommand


class SubjectError(Exception):
    """The subject's payload could not be built (clear, user-facing)."""


#: Environment variable names must be valid POSIX identifiers: ``export``
#: splits its argument at the FIRST ``=``, so a key containing ``=`` can
#: never be quoted into a name — anything else fails the build instead
#: of being mis-assigned inside the runner's ``sh`` (increment 6 review
#: follow-up; the env is tool-controlled and empty for all v1 subjects).
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


#: Where the local subject is extracted inside the container.
SUBJECT_DIR = "/subject"
#: The pushed tarball's container-side path.
SUBJECT_TARBALL_PATH = f"{SUBJECT_DIR}/uv-subject.tar.gz"

#: Detached-runner markers on ``/run`` (tmpfs — cleared by container
#: stop/start, which is exactly what the poll loop detects).
RUN_STARTED_MARKER = "/run/uv-upgrade.started"
RUN_RC_PATH = "/run/uv-upgrade.rc"

#: The upgrader's log directory (root fs — survives container stops, so
#: the attempt logs stay pullable post-mortem via the LXD files API).
DIST_UPGRADE_LOG_DIR = "/var/log/dist-upgrade"
#: The subject's stdout, redirected by the detached runner (archived
#: verbatim per attempt; not parsed — proposal §2.4).
STDOUT_LOG_PATH = f"{DIST_UPGRADE_LOG_DIR}/uv-stdout.log"
#: The upgrader's main log (sub-step tailing + check #6 input).
MAIN_LOG_PATH = f"{DIST_UPGRADE_LOG_DIR}/main.log"
#: The pty log of the forked apt run — dpkg's unpack/configure
#: progress during ``cache.commit()`` (tail-queried by the upgrade
#: phase's poll loop; downloads do not appear here).
APT_TERM_LOG_PATH = f"{DIST_UPGRADE_LOG_DIR}/apt-term.log"

#: Companion logs archived per attempt alongside main.log; any
#: ``dpkg-progress.*.log`` present is pulled too (globbed by the
#: pipeline via exec).
ARCHIVED_LOG_NAMES = ("main.log", "apt.log", "apt-term.log", "uv-stdout.log")

#: Members of the local checkout that are tarred for delivery
#: (proposal §2.5; whatever exists among them is included).
TARBALL_MEMBERS = ("DistUpgrade", "data", "do-release-upgrade")


def preflight_argv(manifest: Manifest) -> list[str] | None:
    """The no-op preflight command, or ``None`` for the local subject.

    ``do-release-upgrade -c`` exits ``RELEASE_AVAILABLE``(0) /
    ``NO_RELEASE_AVAILABLE``(1) (verified: do-release-upgrade lines
    23–24, 170–173) — checking release *availability*, not readiness.
    The subject's own channel flags are mirrored (``-d`` for a devel run,
    ``-p`` for proposed) so the check consults the same meta-release
    the actual upgrade would.
    """
    upgrade = manifest.upgrade
    if upgrade.upgrader == "local":
        return None
    argv = ["do-release-upgrade", "-c"]
    if upgrade.upgrader == "proposed":
        argv.append("-p")
    elif upgrade.kind == "devel":
        argv.append("-d")
    return argv


def detached_runner_script(command: UpgraderCommand) -> str:
    """The inner ``sh`` script the detached runner executes (§5).

    Writes the ``$$``-PID started marker, ensures the log directory
    exists (so the stdout redirect cannot fail on a fresh container),
    runs the subject with stdout+stderr redirected to the root-fs
    ``uv-stdout.log``, and records the subject's exit code in
    ``/run/uv-upgrade.rc`` — in ``rc``'s case even when the ``cd``
    fails, so the poll loop never hangs on a missing code.
    """
    parts = [f"echo $$ > {RUN_STARTED_MARKER}"]
    if command.env:
        for key in command.env:
            if not _ENV_KEY_RE.match(key):
                raise SubjectError(
                    f"invalid environment variable name {key!r} for the "
                    "detached runner (expected a POSIX identifier like "
                    "RELEASE_UPGRADER_ALLOW_THIRD_PARTY)"
                )
        # Both the key and the value are quoted (increment 6 review
        # follow-up: an unquoted key with shell metacharacters could
        # re-interpret inside the runner's `sh`; the validated+quoted
        # key can at worst produce a syntax error, never an injection).
        parts.append(" ".join(
            f"export {shlex.quote(key)}={shlex.quote(value)}"
            for key, value in sorted(command.env.items())
        ))
    parts.append(f"mkdir -p {DIST_UPGRADE_LOG_DIR}")
    body = " ".join(shlex.quote(word) for word in command.argv)
    subject = f"{body} > {shlex.quote(STDOUT_LOG_PATH)} 2>&1"
    if command.cwd:
        subject = f"cd {shlex.quote(command.cwd)} && {subject}"
    parts.append(subject)
    parts.append(f"echo $? > {RUN_RC_PATH}")
    return "; ".join(parts)


def launch_argv(command: UpgraderCommand) -> list[str]:
    """The one ``execute()`` call that starts the runner and returns
    immediately (no websocket is held open; the nohup'd child survives)."""
    return [
        "sh", "-c",
        f"nohup sh -c {shlex.quote(detached_runner_script(command))} "
        f">/dev/null 2>&1 &",
    ]


def tar_local_subject(checkout_dir: str | Path) -> bytes:
    """Gzip-tar the local checkout's delivery members (§2.5).

    Only the members the upgrader needs ship into the container
    (``DistUpgrade/``, ``data/``, ``do-release-upgrade`` — whatever
    exists), keeping the tarball small and snapshot-safe. Raises
    :class:`SubjectError` for a missing checkout or one with none of
    the members.
    """
    checkout = Path(checkout_dir)
    if not checkout.is_dir():
        raise SubjectError(
            f"local subject checkout '{checkout_dir}' does not exist"
        )
    members = [name for name in TARBALL_MEMBERS
               if (checkout / name).exists()]
    if not members:
        raise SubjectError(
            f"local subject checkout '{checkout_dir}' contains none of "
            f"{', '.join(TARBALL_MEMBERS)}"
        )
    buffer = io.BytesIO()
    try:
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for name in members:
                tar.add(checkout / name, arcname=name)
    except (OSError, tarfile.TarError) as exc:
        raise SubjectError(
            f"cannot pack the local subject checkout '{checkout_dir}': {exc}"
        ) from exc
    return buffer.getvalue()


def subject_command(manifest: Manifest) -> UpgraderCommand:
    """The resolved subject command (thin re-export for callers that
    already hold a manifest; the authoritative builder lives in
    :mod:`upgrade_verify.manifest` and also feeds ``--dry-run``)."""
    return manifest_module.build_upgrader_command(manifest)
