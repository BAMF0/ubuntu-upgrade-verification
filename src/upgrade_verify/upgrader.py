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
  and extracts it to ``/subject``), enumerated by :func:`iter_payload`;
* :func:`iter_payload` / :func:`payload_digest` — the payload's
  member enumeration (shared by the tarball builder and the digest) and
  its deterministic content digest (spec C: sha256 over the sorted
  ``(arcname, sha256(content))`` pairs of the delivered members, tar
  metadata excluded; symlinks hash their readlink target);
* :func:`git_identity` / :func:`git_diff` — best-effort, read-only git
  queries about the checkout (``None`` when it is not a git checkout or
  the ``git`` binary is missing — the caller records the digest only).

Container-side paths are constants here so the pipeline, the tests and
the docs agree on them.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shlex
import subprocess
import tarfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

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
#: do-release-upgrade's channel policy file. An LTS base ships
#: ``Prompt=lts``, which makes ``do-release-upgrade -d`` refuse the
#: devel release — the preconditions phase rewrites the effective
#: ``Prompt`` to ``normal`` for a devel run.
RELEASE_UPGRADES_PATH = "/etc/update-manager/release-upgrades"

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
#: The upgrader's main log (sub-step tailing + check #7 input).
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


def iter_payload(checkout_dir: str | Path) -> Iterator[tuple[str, Path]]:
    """Enumerate the delivery payload's members (spec C).

    Yields ``(arcname, path)`` for every regular file and symlink under
    the checkout's :data:`TARBALL_MEMBERS` (whichever exist), recursing
    into directories with each level's entries sorted by name so the
    enumeration is deterministic. Symlinks are members even when they
    point at a directory (the tarball stores them as symlinks, never
    dereferenced); directories and empty subtrees are not members —
    extracting a file member recreates its parent directories. Raises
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
    for name in members:
        yield from _iter_member(checkout, name)


def _iter_member(checkout: Path, name: str) -> Iterator[tuple[str, Path]]:
    """One member's ``(arcname, path)`` pairs — files and symlinks."""
    path = checkout / name
    if path.is_symlink() or path.is_file():
        yield name, path
        return
    if not path.is_dir():
        return  # sockets/FIFOs/devices carry no payload content
    for child in sorted(path.iterdir(), key=lambda item: item.name):
        yield from _iter_member(checkout, f"{name}/{child.name}")


def payload_digest(checkout_dir: str | Path) -> str:
    """A deterministic sha256 over the delivered payload's content.

    The digest hashes the sorted ``(arcname, sha256(content))`` pairs
    of exactly the members :func:`iter_payload` enumerates — the same
    members :func:`tar_local_subject` packs: regular files hash their
    bytes, symlinks their readlink target, and nothing else
    contributes (tar metadata — uid/gid/mtime/mode — never enters it).
    Two checkouts with identical content digest identically however
    their metadata differs; a changed member changes the digest.
    """
    pairs = sorted((arcname, _member_sha256(path))
                   for arcname, path in iter_payload(checkout_dir))
    digest = hashlib.sha256()
    for arcname, member_sha in pairs:
        digest.update(arcname.encode("utf-8"))
        digest.update(b"\0")
        digest.update(member_sha.encode("ascii"))
        digest.update(b"\n")
    return digest.hexdigest()


def _member_sha256(path: Path) -> str:
    """One member's content hash: file bytes, or the link target."""
    member = hashlib.sha256()
    if path.is_symlink():
        member.update(os.readlink(path).encode("utf-8"))
    else:
        member.update(path.read_bytes())
    return member.hexdigest()


def tar_local_subject(checkout_dir: str | Path) -> bytes:
    """Gzip-tar the local checkout's delivery members (§2.5).

    Only the members the upgrader needs ship into the container
    (``DistUpgrade/``, ``data/``, ``do-release-upgrade`` — whatever
    exists), keeping the tarball small and snapshot-safe. The members
    come from the same enumeration as the payload digest
    (:func:`iter_payload`), each written as an explicit
    :class:`tarfile.TarInfo` that carries only the payload-relevant
    facts — the type, the size and the permission bits (the executable
    bit must survive extraction) — and never uid/gid/mtime. Raises
    :class:`SubjectError` for a missing checkout or one with none of
    the members.
    """
    buffer = io.BytesIO()
    try:
        with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
            for arcname, path in iter_payload(checkout_dir):
                info = _tar_info(arcname, path)
                if path.is_symlink():
                    tar.addfile(info)
                else:
                    with path.open("rb") as stream:
                        tar.addfile(info, stream)
    except (OSError, tarfile.TarError) as exc:
        raise SubjectError(
            f"cannot pack the local subject checkout '{checkout_dir}': {exc}"
        ) from exc
    return buffer.getvalue()


def _tar_info(arcname: str, path: Path) -> tarfile.TarInfo:
    """A metadata-free TarInfo for one payload member.

    The executable bit is the one mode fact that must survive
    extraction (``do-release-upgrade`` stays runnable); uid/gid/mtime
    stay at the :class:`tarfile.TarInfo` defaults, so the tarball —
    like the digest — describes content, not the checkout's ownership
    or timestamps.
    """
    info = tarfile.TarInfo(arcname)
    if path.is_symlink():
        info.type = tarfile.SYMTYPE
        info.linkname = os.readlink(path)
        return info
    stat = path.stat()
    info.size = stat.st_size
    info.mode = stat.st_mode & 0o7777
    return info


def git_identity(
    checkout_dir: str | Path,
    *,
    run: Callable[..., Any] = subprocess.run,
) -> dict[str, Any] | None:
    """The checkout's git identity, best-effort (spec C).

    ``{repo, commit, branch, dirty}`` from read-only queries (``remote
    get-url origin``, ``rev-parse HEAD``, ``rev-parse --abbrev-ref
    HEAD``, ``status --porcelain`` — dirty when it reports anything).
    ``repo`` is ``None`` when the checkout has no ``origin`` remote.
    Returns ``None`` — the caller then records the payload digest only
    — when the directory is not a git checkout (no resolvable HEAD) or
    the ``git`` binary is unavailable; no query failure raises.
    """
    checkout = Path(checkout_dir)

    def query(*argv: str) -> str | None:
        try:
            result = run(["git", "-C", str(checkout), *argv],
                         capture_output=True, text=True, check=False)
        except OSError:
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip()

    commit = query("rev-parse", "HEAD")
    if commit is None:
        return None
    return {
        "repo": query("remote", "get-url", "origin"),
        "commit": commit,
        "branch": query("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(query("status", "--porcelain")),
    }


def git_diff(
    checkout_dir: str | Path,
    *,
    run: Callable[..., Any] = subprocess.run,
) -> str | None:
    """The checkout's ``git diff``, or ``None`` on any failure.

    The diff records the tracked modifications; untracked files are in
    the payload digest but not in the diff (spec C accepts the
    asymmetry — the digest is authoritative, the diff a convenience).
    """
    try:
        result = run(["git", "-C", str(Path(checkout_dir)), "diff"],
                     capture_output=True, text=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def subject_command(manifest: Manifest) -> UpgraderCommand:
    """The resolved subject command (thin re-export for callers that
    already hold a manifest; the authoritative builder lives in
    :mod:`upgrade_verify.manifest` and also feeds ``--dry-run``)."""
    return manifest_module.build_upgrader_command(manifest)
