"""Command-line interface for upgrade-verify.

Verbs (proposal §6): ``run``, ``status``, ``restore``, ``compare``,
``report``, ``clean``, ``stop``, ``init``. Global flags: ``--dir``,
``--manifest``, ``--pool`` plus the ``--quiet``/``--verbose``
verbosity pair — every one accepted before or after the verb, and
rendered in help under a ``global options`` group. The main parser
alone also takes ``--version``. ``run`` additionally accepts
``--dry-run``, ``--project`` and ``--arg``, ``status`` accepts
``--watch`` and ``--json`` plus an optional ``RUN`` argument,
``restore`` takes a required ``{pre,post}`` snapshot selector plus an
optional ``RUN`` argument (or its equivalent flag form ``--run
RUN``), ``compare`` accepts ``--json`` plus an optional ``RUN``
argument, ``report`` accepts ``--output`` plus an optional ``RUN``
argument, ``stop`` accepts ``--wait`` plus an optional ``RUN``
argument, and ``clean`` accepts ``--all``, ``--force``, ``--cache``,
``--dry-run`` plus an optional ``RUN`` argument. ``init`` — the
pylxd-free
scaffolding verb — takes
``--image``, ``--type``, ``--upgrader``, ``--kind``, ``--flavor``,
``--local-dir``, ``--annotated``, ``--yes`` and ``--force``.

Exit codes: ``0`` pass, ``1`` fail (or ``stopped``), ``2``
tool/usage error.

Verbosity — additive only; neither flag ever changes a command's
RESULT or its exit code, and the two cannot be combined (rejected
with exit 2 in :func:`dispatch`, after parsing):

* ``--quiet`` silences streamed/periodic progress narration on
  stdout while keeping each command's result output and every error
  (errors are on stderr regardless). Per verb: ``run`` skips the
  live checklist (the pipeline gets ``on_event=None``), the
  ``starting run`` banner and the pre-summary lines, but still
  writes ``state.json``/``result.json`` and still prints the final
  human-readable summary — and the ``no_upgrade`` result lines.
  ``clean`` suppresses the destructive run's narration ("cleaning
  …", "removing …", "deleting …"): on success it prints nothing and
  the exit code carries the outcome, while a ``--dry-run``'s
  listing — the requested result — is never suppressed. ``status``,
  ``compare``, ``restore`` and ``report`` are no-ops under
  ``--quiet`` (their printed output IS the result).
* ``--verbose`` ADDS diagnostics on stderr only — stdout, including
  machine output such as ``status --json``, is never touched. The
  real ``run`` writes its resolved plan
  (:func:`manifest.format_plan`) to stderr before executing, and
  every verb that resolves a directory writes one line: ``run
  directory: <abs path>`` for ``status``/``restore``/``compare``/
  ``report`` and run-scoped ``clean``; ``run`` and the whole-project ``clean
  --all``/``--force`` resolve no run, so they print ``testing
  directory: <abs path>`` instead.

Increment 2 implemented ``run --dry-run`` (validated plan, no LXD).
Increment 3 implemented the scaffolding ``clean`` (project instances,
then the project; ``--force`` force-deletes it). Increment 4 implemented
the real ``run`` — bootstrap, provision, pipeline execution with
run-state (``state.json``/``events.jsonl``) and the live checklist —
and ``status``/``status --watch`` rendering a run's checklist from its
state/events. Increment 5 filled the pipeline through the baseline reboot
emulation: hooks (all three phases), preconditions (deb822 sources,
packages), baseline (apt update + unattended full-upgrade) and
reboot emulation. Increment 6 added the pre/post-upgrade snapshots and
the upgrade phase (detached runner + poll loop, per-attempt log
archiving, retries from the pre-upgrade snapshot, ``no_upgrade`` clean
stop). Increment 7 completes the pipeline: the health probe, the
checks+assertions and the verdict phase — a finished ``run`` writes
``result.json`` into the run dir, prints the human-readable summary and
exits 0/1 (``no_upgrade`` still exits 0), and ``compare`` diffs a run's
collected ``states/pre.json`` vs ``states/post.json`` (``--json`` for
the machine-readable form). Increment 8 completes the CLI surface:
``restore {pre,post}`` switches a finished run's container to its
recorded pre/post-upgrade snapshot (refusing while the run is in
flight, clear errors when the container or snapshot is gone), and
``clean`` gains its final shape — run-scoped by default (the newest
run's container plus, when the project becomes empty, the project),
``--all`` for the whole tool project, ``--force`` for a raw project
force-delete and ``--dry-run`` to list without removing. A CLI
review pass then rounded the surface off additively: ``--version``,
the ``--quiet``/``--verbose`` pair, the ``global options`` help
group, the main-help ``Examples:`` block, ``status --json`` and
``restore --run``. The "stop" increment added ``stop [RUN] [--wait]``
— an out-of-band stop request (a marker file the pipeline observes at
its checkpoints; pylxd-free, usable concurrently like
``status --watch``) — plus Ctrl-C handling in ``run``: both end the
run cleanly with verdict ``stopped`` (exit 1), keeping the container,
snapshots and artifacts; the initial run state records the running
``pid`` so ``stop`` can detect a stale (dead-pid) run. The report
package added ``report [RUN] [--output FILE]`` — a finished run
rendered as a self-contained Markdown document (the verdict in words,
tested/run/subject lines, the manifest's setup with the *effective*
apt sources, the eight checks with their fixed glosses, every
assertion, failures as bullets, and the recorded CLI invocation +
archived manifest for reproduction): exit 0 whenever rendered
(regardless of the verdict), exit 2 when the run/state/result cannot
be read or the run is still in flight (the message points at
``status --watch``); ``report`` never touches LXD or a run artifact.
Spec F then moved the flavour seed install into its own ``flavour``
pipeline phase that streams its apt progress unattended (no timeout;
Ctrl-C/``stop`` interrupts it) and caches the seeded instance as a
local LXD image keyed by (base image fingerprint, flavour, type) —
``run`` provisions from that image on a cache hit — with
``clean --cache`` as the explicit opt-in for removing the cached
images (plain ``clean`` always keeps them; they live in the shared
image store, not in the tool project).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from . import __version__ as TOOL_VERSION
from . import config, manifest

#: Exit code: verification passed.
EXIT_PASS = 0
#: Exit code: verification failed.
EXIT_FAIL = 1
#: Exit code: tool or usage error.
EXIT_ERROR = 2

#: The tool's command name — the program element a recorded invocation
#: is normalised to, so the record reads the same however the tool was
#: actually invoked (console script, interpreter path, ``python -m``).
TOOL_COMMAND = "upgrade-verify"


def _verbose_line(args: argparse.Namespace, line: str) -> None:
    """Write one ``--verbose`` diagnostic — to stderr, never stdout.

    Verbose diagnostics are strictly additive and never share a stream
    with a command's (possibly machine-readable) result output.
    """
    if args.verbose:
        print(line, file=sys.stderr)


def _narrate(args: argparse.Namespace, line: str) -> None:
    """Print a progress-narration line unless ``--quiet`` silenced it.

    Narration only — a command's result output never goes through here
    (``--quiet`` never changes a RESULT). The destructive ``clean``
    goes silent; a ``clean --dry-run``'s whole output is the requested
    listing, so a dry run keeps its narration untouched.
    """
    if args.dry_run or not args.quiet:
        print(line)


def _add_global_flags(
    parser: argparse.ArgumentParser,
    *,
    suppress: bool = False,
    group: argparse._ArgumentGroup | None = None,
) -> None:
    """Add the global flags to ``parser`` (or to ``group``).

    Covers ``--dir``/``--manifest``/``--pool`` and the
    ``--quiet``/``--verbose`` verbosity pair. Used both on the main
    parser (real defaults) and on every subparser (``suppress=True``):
    subparser defaults are suppressed so a flag placed *before* the
    verb is not clobbered, while a value given *after* the verb still
    wins. ``group`` — an argument group created by the caller — only
    changes where help renders the flags; parsing is identical.
    """
    target: argparse.ArgumentParser | argparse._ArgumentGroup = \
        group or parser
    default = argparse.SUPPRESS if suppress else None
    target.add_argument(
        "--dir",
        default=default,
        metavar="DIR",
        help="testing directory holding upgrade-test.yaml and runs/ "
        "(default: current directory)",
    )
    target.add_argument(
        "--manifest",
        default=default,
        metavar="PATH",
        help="path to the manifest (default: DIR/upgrade-test.yaml)",
    )
    target.add_argument(
        "--pool",
        default=default,
        metavar="POOL",
        help="LXD storage pool for the tool project "
        "(default: $UPV_POOL, then config.toml, then host default)",
    )
    flag_default = argparse.SUPPRESS if suppress else False
    target.add_argument(
        "--quiet",
        action="store_true",
        default=flag_default,
        help="suppress progress narration; the command's result "
        "output and errors stay",
    )
    target.add_argument(
        "--verbose",
        action="store_true",
        default=flag_default,
        help="add diagnostics on stderr (the resolved plan, "
        "run/testing directory)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser covering all verbs."""
    parser = argparse.ArgumentParser(
        prog="upgrade-verify",
        description=(
            "Verify a single Ubuntu release upgrade end-to-end inside a "
            "disposable LXD container or virtual machine, isolated in "
            "its own LXD project."
        ),
        epilog=(
            "Examples:\n"
            "  upgrade-verify run --dry-run     validate the manifest "
            "and print the resolved plan\n"
            "  upgrade-verify run               run a verification "
            "end-to-end\n"
            "  upgrade-verify status --watch    follow a run's live "
            "checklist until its verdict\n"
            "\n"
            "Exit codes: 0 pass, 1 fail, 2 tool/usage error."
        ),
        # RawDescription keeps the epilog's Examples: block on its own
        # lines; per-argument help still wraps normally.
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Main parser only (the subparsers deliberately do not repeat it).
    parser.add_argument(
        "--version",
        action="version",
        version=f"upgrade-verify {TOOL_VERSION}",
        help=f"show the upgrade-verify version ({TOOL_VERSION}) and exit",
    )
    _add_global_flags(
        parser, group=parser.add_argument_group("global options")
    )

    verbs = parser.add_subparsers(
        title="verbs", dest="verb", metavar="VERB", required=True
    )

    def add_verb(
        name: str,
        help_text: str,
        configure: Callable[[argparse.ArgumentParser], None] | None = None,
        description: str | None = None,
    ) -> None:
        subparser = verbs.add_parser(
            name, help=help_text, description=description
        )
        _add_global_flags(
            subparser,
            suppress=True,
            group=subparser.add_argument_group("global options"),
        )
        if configure is not None:
            configure(subparser)

    def configure_init(init_parser: argparse.ArgumentParser) -> None:
        init_parser.add_argument(
            "--image",
            default=None,
            metavar="IMAGE",
            help="image reference to start from (e.g. ubuntu:24.04)",
        )
        init_parser.add_argument(
            "--type",
            choices=list(manifest.VALID_INSTANCE_TYPES),
            default=None,
            metavar="TYPE",
            help="LXD instance type (default: container)",
        )
        init_parser.add_argument(
            "--upgrader",
            choices=list(manifest.VALID_UPGRADERS),
            default=None,
            metavar="UPGRADER",
            help="upgrade subject to run (default: published)",
        )
        init_parser.add_argument(
            "--kind",
            choices=list(manifest.VALID_KINDS),
            default=None,
            metavar="KIND",
            help="upgrade kind, lts or devel (default: lts)",
        )
        init_parser.add_argument(
            "--flavor",
            default=None,
            metavar="FLAVOR",
            help="flavour profile id (default: none)",
        )
        init_parser.add_argument(
            "--local-dir",
            default=None,
            metavar="DIR",
            help="absolute path to the local upgrader checkout "
                 "(only with --upgrader local)",
        )
        init_parser.add_argument(
            "--annotated",
            action="store_true",
            help="write the full commented template instead of the lean "
                 "scaffold (every top-level section present)",
        )
        init_parser.add_argument(
            "--yes",
            action="store_true",
            help="answer every field with its default; never prompt",
        )
        init_parser.add_argument(
            "--force",
            action="store_true",
            help="overwrite the target file if it already exists",
        )

    def configure_run(run_parser: argparse.ArgumentParser) -> None:
        run_parser.add_argument(
            "--dry-run",
            action="store_true",
            help="resolve and print the plan without touching LXD",
        )
        run_parser.add_argument(
            "--project",
            default=None,
            metavar="P",
            help="LXD project, overriding lxd.project in the manifest "
                 f"(default: {config.DEFAULT_PROJECT})",
        )
        run_parser.add_argument(
            "--arg",
            action="append",
            default=[],
            metavar="ARG",
            help="extra argument appended verbatim to the upgrader "
                 "command (repeatable; use --arg=VALUE for values "
                 "starting with '-')",
        )

    def configure_status(status_parser: argparse.ArgumentParser) -> None:
        status_parser.add_argument(
            "--watch",
            action="store_true",
            help="keep re-rendering the checklist until the run finishes",
        )
        status_parser.add_argument(
            "--json",
            action="store_true",
            help="print the run's state.json as JSON instead of the "
            "checklist; with --watch, emit it once after the run "
            "finishes",
        )
        status_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="run id or directory name (default: the newest run in "
                 "the testing directory)",
        )

    def configure_restore(restore_parser: argparse.ArgumentParser) -> None:
        restore_parser.add_argument(
            "which",
            choices=["pre", "post"],
            metavar="{pre,post}",
            help="which snapshot to switch the run's container to",
        )
        restore_parser.add_argument(
            "--remove-newer-snapshots",
            action="store_true",
            help="delete the run's snapshots newer than the restore "
                 "target first — required by copy-on-write pools "
                 "(e.g. zfs), which cannot roll back past a newer "
                 "snapshot",
        )
        restore_parser.add_argument(
            # dest: the positional already owns "run" — a shared dest
            # would make the two argv positions fight over one slot.
            "--run",
            dest="run_flag",
            default=None,
            metavar="RUN",
            help="run id or directory name — alternative to the "
                 "positional RUN (default: the newest run in the "
                 "testing directory)",
        )
        restore_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="run id or directory name (default: the newest run in "
                 "the testing directory)",
        )

    def configure_clean(clean_parser: argparse.ArgumentParser) -> None:
        clean_parser.add_argument(
            "--all",
            action="store_true",
            help="remove every run's container and the whole tool "
                 "project (all its instances and snapshots)",
        )
        clean_parser.add_argument(
            "--force",
            action="store_true",
            help="force-delete the LXD project even if it still "
                 "contains resources (instances and snapshots go with "
                 "it; maps to 'lxc project delete -f')",
        )
        clean_parser.add_argument(
            "--cache",
            action="store_true",
            help="also remove the tool's cached seeded images (the "
                 "local images the flavour phase publishes; plain "
                 "clean always keeps them). Combines with a RUN, "
                 "--all and --force",
        )
        clean_parser.add_argument(
            "--dry-run",
            action="store_true",
            help="list what would be removed without changing anything",
        )
        clean_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="clean only this run's container and snapshots "
                 "(default: the newest run in the testing directory)",
        )

    def configure_compare(compare_parser: argparse.ArgumentParser) -> None:
        compare_parser.add_argument(
            "--json",
            action="store_true",
            help="print the pre/post diff as JSON instead of text",
        )
        compare_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="run id or directory name (default: the newest run in "
                 "the testing directory)",
        )

    def configure_stop(stop_parser: argparse.ArgumentParser) -> None:
        stop_parser.add_argument(
            "--wait",
            action="store_true",
            help="block until the run finishes and report its verdict",
        )
        stop_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="run id or directory name (default: the newest run in "
                 "the testing directory)",
        )

    def configure_report(report_parser: argparse.ArgumentParser) -> None:
        report_parser.add_argument(
            "--output",
            default="-",
            metavar="FILE",
            help="write the report to FILE instead of stdout "
                 "('-' is stdout)",
        )
        report_parser.add_argument(
            "run",
            nargs="?",
            default=None,
            metavar="RUN",
            help="run id or directory name (default: the newest run in "
                 "the testing directory)",
        )

    add_verb(
        "init",
        "scaffold a new upgrade-test.yaml (interactive; --yes takes "
        "the defaults)",
        configure_init,
        description=(
            "scaffold an upgrade-test.yaml for a new verification: "
            "answer a handful of prompts (or pass the values as flags, "
            "or take the defaults with --yes). The document is "
            "validated with the real manifest validator before it is "
            "written. No LXD access: init never contacts or provisions "
            "anything."
        ),
    )
    add_verb("run", "run an upgrade verification", configure_run)
    add_verb(
        "status", "show a run's checklist (phases, timings, verdict)",
        configure_status,
    )
    add_verb(
        "restore",
        "restore a run's container to its pre/post-upgrade snapshot",
        configure_restore,
    )
    add_verb(
        "compare",
        "diff a run's pre/post-upgrade states (packages, os-release, sources)",
        configure_compare,
    )
    add_verb(
        "report",
        "render a finished run as a self-contained Markdown report",
        configure_report,
        description=(
            "render a finished run as a self-contained Markdown document "
            "for a JIRA/Mattermost comment or an attached file: the "
            "verdict in words, what was tested, what the manifest "
            "prepared (with the effective apt sources), the eight checks "
            "with their plain-language glosses, every assertion, the "
            "failures, and the recorded command + archived manifest for "
            "reproduction. Read-only: no LXD, no run artifact touched, "
            "deterministic output."
        ),
    )
    add_verb(
        "stop",
        "request that an in-flight run stops (verdict 'stopped', exit 1)",
        configure_stop,
        description=(
            "request that an in-flight run stops; the run stops at its "
            "next checkpoint with verdict 'stopped' (exit 1), keeping "
            "the container, snapshots and artifacts. Follow up with "
            "'upgrade-verify restore pre' to inspect the pre-upgrade "
            "system or 'upgrade-verify clean [RUN]' to remove the "
            "container — the detached in-guest upgrade subject may "
            "keep running."
        ),
    )
    add_verb(
        "clean",
        "remove the tool's LXD project (instances, snapshots, project)",
        configure_clean,
    )
    return parser


#: Human-readable label per pool source (true provenance, increment-2
#: review note: the label must reflect where the value actually came from).
_POOL_SOURCE_LABELS = {
    config.POOL_SOURCE_CLI: "--pool flag",
    config.POOL_SOURCE_ENV: f"${config.POOL_ENV_VAR} environment variable",
    config.POOL_SOURCE_CONFIG: "config.toml",
    config.POOL_SOURCE_HOST: "host default (root-disk pool of the "
                             "'default' project)",
}


def _resolve_pool(
    cli_pool: str | None, *, host_default: str | None = None
) -> tuple[str | None, str | None]:
    """Resolve the pool via the config precedence chain, with provenance.

    The value comes from :func:`config.resolve_pool_with_source`;
    ``host_default`` is the LXD-derived host default pool (increment 3)
    and is only consulted when no earlier source provides a pool. A
    ``None`` pool (nothing configured, host default not queried — e.g.
    during a dry run) carries no label; the caller prints its own
    placeholder.
    """
    pool, source = config.resolve_pool_with_source(cli_pool, host_default=host_default)
    if pool is None:
        return None, None
    return pool, _POOL_SOURCE_LABELS.get(source)


def _load_manifest(
    args: argparse.Namespace,
) -> manifest.LoadedManifest | None:
    """Load and validate the manifest, printing tool errors; ``None`` on error."""
    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        return manifest.load_manifest(testing_dir, args.manifest)
    except manifest.ManifestLoadError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return None
    except manifest.ManifestValidationError as exc:
        print("upgrade-verify: invalid manifest:", file=sys.stderr)
        for issue in exc.errors:
            print(f"  {issue}", file=sys.stderr)
        return None


def _run_dry_run(args: argparse.Namespace) -> int:
    """Load, validate and print the plan; never touch LXD (exit 0)."""
    loaded = _load_manifest(args)
    if loaded is None:
        return EXIT_ERROR
    _verbose_line(args, f"testing directory: {loaded.dir.resolve()}")
    pool, pool_source = _resolve_pool(args.pool)
    plan = manifest.resolve_plan(
        loaded,
        project=args.project,
        pool=pool,
        pool_source=pool_source,
        extra_args=args.arg,
    )
    sys.stdout.write(manifest.format_plan(plan))
    return EXIT_PASS


# ---------------------------------------------------------------------------
# init: scaffold a new upgrade-test.yaml (no LXD access at any point)
# ---------------------------------------------------------------------------


def _cmd_init(args: argparse.Namespace) -> int:
    """Scaffold an ``upgrade-test.yaml``; never touches LXD.

    All flow — prompting, validation through the real validator,
    lean vs annotated emission — lives in :mod:`upgrade_verify.scaffold`;
    this maps its outcomes to the CLI's exit codes: usage problems and
    invalid flag values are tool errors (exit 2, nothing written).
    """
    from . import scaffold  # lazy: mirrors the per-verb imports below

    try:
        path = scaffold.run(args)
    except scaffold.InitError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except manifest.ManifestValidationError as exc:
        print("upgrade-verify: invalid manifest:", file=sys.stderr)
        for issue in exc.errors:
            print(f"  {issue}", file=sys.stderr)
        return EXIT_ERROR
    print(f"wrote {path}")
    print("next: validate the plan with 'upgrade-verify run --dry-run' "
          "(no LXD access)")
    return EXIT_PASS


# ---------------------------------------------------------------------------
# run (real): bootstrap + provision + pipeline with run-state
# ---------------------------------------------------------------------------


def _cmd_run(args: argparse.Namespace, invocation: list[str]) -> int:
    """Execute the pipeline for real (proposal §5).

    Bootstrap (connect, resolve the pool, ensure the project, verify
    snapshot capability) happens before the run directory is created —
    failures there are tool errors (exit 2, nothing recorded). The run
    directory, ``state.json`` and ``events.jsonl`` then track the
    pipeline live. The manifest's own bytes — read once, hashed into
    ``state.manifest.sha256`` — are archived as ``manifest.yaml``
    before the first state write, so even an early-aborted run keeps
    the copy (spec A req 13); the initial state also records the
    run's CLI invocation (spec A req 12), so the report's Reproduce
    section is exact. With increment 7 every phase is implemented: a
    run that reaches the verdict phase gets its checks+assertions
    recorded and exits 0 (``pass``) or 1 (``fail``); ``result.json``
    and the human-readable summary are written from the completed run
    state — uniformly, so an early phase failure, the upgrade phase's
    ``no_upgrade`` clean stop or the "stop" increment's ``stopped``
    verdict still produce both (the no-op keeps exiting 0:
    environmental, not a failure). Ctrl-C during the pipeline (inc.
    "stop") finalizes the run as verdict ``stopped`` — the interrupted
    phase is failed with a clear error, ``result.json`` is still
    written exactly once, and the exit code is 1. A second Ctrl-C
    during that finalization exits immediately.
    """
    # The manifest is loaded and validated BEFORE any LXD/pipeline
    # import (increment 5 review follow-up): a missing or invalid
    # manifest must fail fast without importing pylxd at all.
    loaded = _load_manifest(args)
    if loaded is None:
        return EXIT_ERROR
    _verbose_line(args, f"testing directory: {loaded.dir.resolve()}")
    from . import checklist, lxd, pipeline, report  # lazy: dry runs stay pylxd-free
    from . import state as run_state

    try:
        # Read once, used twice: hashed into the run state and written
        # to the run dir's manifest archive — so the recorded
        # manifest.sha256 describes the archived copy verbatim.
        manifest_bytes = loaded.path.read_bytes()
    except OSError as exc:
        print(f"upgrade-verify: cannot read manifest {loaded.path}: {exc}",
              file=sys.stderr)
        return EXIT_ERROR
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    plan = manifest.resolve_plan(
        loaded, project=args.project, extra_args=args.arg
    )
    if args.verbose:
        # The same resolved-plan block the dry run prints — a
        # diagnostic on stderr, so stdout stays exactly as it was.
        # trailer=False: this is a REAL run, so the block must not
        # end with the dry run's "no LXD resources were touched"
        # claim (it would be false here).
        sys.stderr.write(manifest.format_plan(plan, trailer=False))
    resolved_manifest = plan.manifest
    project = plan.project

    # -- bootstrap (tool errors exit 2 before any run state exists) ------
    try:
        client = lxd.connect(project=project)
        host_client = lxd.connect()
        host_pool = lxd.host_default_pool(host_client)
        bridge = lxd.host_bridge(host_client)
    except lxd.LxdError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    pool, pool_source = _resolve_pool(args.pool, host_default=host_pool)
    if pool is None:
        print(
            "upgrade-verify: cannot resolve a storage pool — pass --pool, "
            f"set ${config.POOL_ENV_VAR} or 'pool' in {config.config_file()}",
            file=sys.stderr,
        )
        return EXIT_ERROR
    try:
        lxd.ensure_project(client, project, pool, bridge)
        lxd.check_pool_capability(
            client, pool, vm=resolved_manifest.lxd.type == "vm")
    except lxd.LxdError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # -- run directory + initial state ------------------------------------
    base = plan.base_codename or plan.image.alias
    kind = resolved_manifest.upgrade.kind or resolved_manifest.upgrade.upgrader
    try:
        run_id, run_dir = run_state.new_run_dir(
            loaded.dir, base, kind, flavor=resolved_manifest.flavor
        )
        store = run_state.RunStore(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # Manifest archive (spec A req 13): written before the first state
    # write, so even an early-aborted run keeps the copy. CLI overrides
    # (--project/--arg/--pool) live in the resolved plan, not in the
    # file — the archive is the manifest as loaded.
    archive_path = run_state.manifest_archive_path(run_dir)
    try:
        archive_path.write_bytes(manifest_bytes)
    except OSError as exc:
        print(f"upgrade-verify: cannot write the manifest archive "
              f"{archive_path}: {exc}", file=sys.stderr)
        return EXIT_ERROR

    specs = pipeline.phase_specs(resolved_manifest)
    # --quiet: no live checklist — the pipeline then gets on_event=None
    # (its default) and streams nothing.
    live = None if args.quiet else checklist.LiveChecklist(specs)
    run_state_dict = {
        "schema_version": run_state.STATE_SCHEMA_VERSION,
        "run_id": run_id,
        # The running process's id (inc. "stop"): written in this very
        # first state write so any readable state.json carries it —
        # `stop` checks it to detect a stale (dead-pid) run.
        "pid": os.getpid(),
        # The run's own CLI invocation (spec A req 12): the exact argv
        # — every flag and value, global flags before or after the verb
        # included — with the program name normalised to
        # `upgrade-verify`, so the report's Reproduce section renders
        # the exact command.
        "invocation": invocation,
        "manifest": {"path": str(loaded.path), "sha256": manifest_sha},
        "image": resolved_manifest.image,
        "image_server": plan.image.server,
        "image_alias": plan.image.alias,
        "project": project,
        "pool": pool,
        "instance": None,
        "base_release": plan.base_release,
        "base_codename": plan.base_codename,
        "upgrade_kind": kind,
        "upgrader": resolved_manifest.upgrade.upgrader,
        "lxd_version": lxd.server_version(client),
        "started_at": run_state.now_iso(),
        "finished_at": None,
        "current_phase": None,
        "verdict": None,
    }
    context = pipeline.PhaseContext(
        client=client,
        project=project,
        pool=pool,
        manifest=resolved_manifest,
        image=plan.image,
        run_id=run_id,
        store=store,
        state=run_state_dict,
    )
    executor = pipeline.Pipeline(context, specs, on_event=live)
    try:
        store.write_state(run_state_dict)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if not args.quiet:
        print(f"starting run {run_id}")
        print(f"  run dir:  {run_dir}")
        origin = f" (from {pool_source})" if pool_source else ""
        print(f"  LXD:      project '{project}', pool '{pool}'{origin}")
        if resolved_manifest.lxd.type == "vm":
            print(f"  instance: virtual machine "
                  f"(root disk {lxd.VM_ROOT_SIZE}, memory {lxd.VM_MEMORY})")
        print(f"  image:    {resolved_manifest.image} "
              f"(server {plan.image.server}, alias '{plan.image.alias}')")
        print(flush=True)

    # -- execute -----------------------------------------------------------
    try:
        verdict = executor.execute()
    except run_state.StateError as exc:
        print(f"upgrade-verify: run state became unwritable: {exc}",
              file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        # Ctrl-C (inc. "stop"): set the cancel event so the abandoned
        # phase worker is silenced (the context's guards make its
        # state/event writes no-ops), then finalize the run as
        # `stopped` BEFORE the normal result write below — so
        # result.json is written exactly once, from the coherent
        # finished state. A second Ctrl-C during this finalization is
        # not caught: it exits immediately.
        context.cancel_event.set()
        executor.finalize_stopped(pipeline.INTERRUPTED_MESSAGE)
        verdict = pipeline.VERDICT_STOPPED
    finally:
        # An open in-place progress line (TTY) must not bleed under
        # the summary or error lines below. The run's final `run`
        # event already terminates it; this covers the early-return
        # path just above (and any crash between events).
        if live is not None:
            live.finish()

    # -- result.json + human-readable summary ------------------------------
    # The verdict phase recorded the checks' verdict in the run state;
    # both artifacts are materialized here from the COMPLETED state
    # (finished_at set) — uniformly for pass, fail, no_upgrade and the
    # defensive aborted path, so every finished run has a result.json.
    if not args.quiet:
        print()
        print(f"run directory: {run_dir}", flush=True)
    result: dict | None = None
    try:
        result = report.build_result(run_state_dict, run_dir)
        report.write_result(store, result)
    except run_state.StateError as exc:
        print(f"upgrade-verify: cannot write result.json: {exc}",
              file=sys.stderr)
    if verdict == pipeline.VERDICT_ABORTED:
        stop_phase = run_state_dict.get("current_phase")
        stopped = next(
            (entry for entry in run_state_dict.get("phases", [])
             if entry.get("id") == stop_phase),
            None,
        )
        detail = f": {stopped['error']}" if stopped and stopped.get("error") else ""
        print(
            f"upgrade-verify: run aborted at phase '{stop_phase}'{detail}",
            file=sys.stderr,
        )
        print(
            "This stop is expected at the current stage of implementation: "
            "phases are being filled in by later increments; state and "
            "events are coherent and 'upgrade-verify status' renders them.",
            file=sys.stderr,
        )
        return EXIT_FAIL
    if verdict == pipeline.VERDICT_STOPPED:
        # The run ended at the user's request (the `stop` marker from
        # another terminal, or Ctrl-C here): a normal finished run —
        # container, snapshots and artifacts kept — but never read as
        # a pass, hence exit 1 (inc. "stop").
        reason = run_state_dict.get("verdict_reason") \
            or pipeline.INTERRUPTED_MESSAGE
        print(f"run stopped — {reason}", flush=True)
        print(f"verdict: {verdict}", flush=True)
        print(f"result: {run_dir / 'result.json'}", flush=True)
        return EXIT_FAIL
    if verdict == pipeline.VERDICT_NO_UPGRADE:
        # User decision (proposal §6): the subject reported there is
        # nothing to upgrade — environmental, not a failure; exit 0.
        reason = run_state_dict.get("verdict_reason") \
            or "the subject reported no new release"
        print(f"no upgrade available — {reason}", flush=True)
        print(f"verdict: {verdict}", flush=True)
        print(f"result: {run_dir / 'result.json'}", flush=True)
        return EXIT_PASS
    if result is not None:
        print(report.format_summary(result, run_dir), end="", flush=True)
    else:
        print(f"verdict: {verdict}", flush=True)
    return EXIT_PASS if verdict == pipeline.VERDICT_PASS else EXIT_FAIL


# ---------------------------------------------------------------------------
# status / status --watch
# ---------------------------------------------------------------------------

#: Refresh interval of ``status --watch`` (seconds).
WATCH_INTERVAL = 1.0


def _render_run(
    run_dir: Path,
    *,
    clear: bool = False,
) -> int:
    """Render one run's checklist once; exit code 2 on unreadable state.

    A finished run with a ``result.json`` also gets the human-readable
    summary appended (the same block ``run`` prints at the end)."""
    from . import checklist, report
    from . import state as run_state

    try:
        run_state_data = run_state.read_state(run_dir)
        events = run_state.read_events(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if clear and sys.stdout.isatty():
        sys.stdout.write("\x1b[2J\x1b[H")  # clear screen, cursor home
    sys.stdout.write(checklist.render(run_state_data, events))
    if run_state_data.get("finished_at"):
        try:
            result = report.read_result(run_dir)
        except run_state.StateError:
            result = None  # a run that died before writing result.json
        if result is not None:
            sys.stdout.write("\n")
            sys.stdout.write(report.format_summary(result, run_dir))
    sys.stdout.flush()
    return EXIT_PASS


def _cmd_status(args: argparse.Namespace) -> int:
    """Render a run's checklist; ``--watch`` refreshes until it finishes.

    ``--json`` prints the run's ``state.json`` as pretty JSON instead —
    machine output, so nothing else lands on stdout; with ``--watch``
    the JSON is emitted exactly once, after the run finishes.
    """
    from . import state as run_state

    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        run_dir = run_state.resolve_run(testing_dir, args.run)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")
    if args.json:
        if args.watch:
            return _watch_run_json(run_dir)
        return _render_run_json(run_dir)
    if not args.watch:
        return _render_run(run_dir)
    return _watch_run(run_dir)


def _render_run_json(run_dir: Path) -> int:
    """Print a run's state.json as pretty JSON; exit 2 when unreadable.

    The machine-readable counterpart of :func:`_render_run`: the
    recorded state is the whole stdout (serialized exactly the way
    ``state.json`` itself is written), and an unreadable state takes
    the usual exit-2 tool-error path.
    """
    from . import state as run_state

    try:
        state = run_state.read_state(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    sys.stdout.write(json.dumps(state, indent=2, sort_keys=True) + "\n")
    return EXIT_PASS


def _poll_run(
    run_dir: Path,
    *,
    interval: float,
    tick: Callable[[], int | None],
    on_interrupt: Callable[[], None] | None = None,
) -> int:
    """The shared ``--watch`` loop: poll ``run_dir`` until it finishes.

    Tolerates the run directory existing a moment before its first
    state.json write (about 30 missing ticks) instead of failing;
    Ctrl-C runs ``on_interrupt`` (the text watcher refreshes the
    prompt line) and exits 0. ``tick`` runs whenever the state file is
    readable: ``None`` keeps watching, an exit code ends the loop and
    is returned. The ``--json`` watcher passes no ``on_interrupt`` so
    its stdout stays machine-clean.
    """
    from . import state as run_state

    missing_state = 0
    while True:
        if not run_state.state_path(run_dir).is_file():
            missing_state += 1
            if missing_state > 30:
                print(
                    f"upgrade-verify: run state never appeared in {run_dir}",
                    file=sys.stderr,
                )
                return EXIT_ERROR
        else:
            missing_state = 0
            code = tick()
            if code is not None:
                return code
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            if on_interrupt is not None:
                on_interrupt()
            return EXIT_PASS


def _watch_run(
    run_dir: Path, *, interval: float = WATCH_INTERVAL
) -> int:
    """Live-refresh the checklist until the run finishes (Ctrl-C exits)."""
    from . import state as run_state

    def tick() -> int | None:
        code = _render_run(run_dir, clear=True)
        if code != EXIT_PASS:
            return code
        try:
            finished = run_state.read_state(run_dir).get("finished_at")
        except run_state.StateError:
            finished = None
        return EXIT_PASS if finished else None

    return _poll_run(
        run_dir, interval=interval, tick=tick, on_interrupt=lambda: print()
    )


def _watch_run_json(
    run_dir: Path, *, interval: float = WATCH_INTERVAL
) -> int:
    """``status --json --watch``: one JSON dump, once the run finishes.

    The same poll loop as the text watcher (a state file that appears
    shortly is tolerated; Ctrl-C exits 0 without printing anything),
    but nothing is rendered while the run is live — the single JSON
    dump appears only after the run's ``finished_at`` is set.
    """
    from . import state as run_state

    def tick() -> int | None:
        try:
            state = run_state.read_state(run_dir)
        except run_state.StateError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if state.get("finished_at"):
            sys.stdout.write(
                json.dumps(state, indent=2, sort_keys=True) + "\n"
            )
            return EXIT_PASS
        return None

    return _poll_run(run_dir, interval=interval, tick=tick)


# ---------------------------------------------------------------------------
# stop: request that an in-flight run stops (marker file; pylxd-free)
# ---------------------------------------------------------------------------


#: How many times ``stop`` re-reads a just-created run's state.json
#: before reporting "not initialised" (B1: :func:`new_run_dir` creates
#: the directory before the first ``write_state``). Attempts ×
#: interval is a brief wait; the sleep goes through ``cli.time`` so
#: tests can script it.
STOP_STATE_ATTEMPTS = 10
#: Sleep between those retries (seconds).
STOP_STATE_INTERVAL = 0.2


def _cmd_stop(args: argparse.Namespace) -> int:
    """Request that an in-flight run stops (inc. "stop"): create the
    run's ``stop-requested`` marker; the pipeline observes it at its
    checkpoints and the run ends cleanly with verdict ``stopped``
    (exit 1), keeping the container, both snapshots and all artifacts.

    Pylxd-free by design — the verb only touches the run directory,
    so it is safe to use concurrently with a live ``run`` (exactly
    like ``status --watch``). ``RUN`` resolves like every other verb
    (default: the newest run). Edge cases: an already-finished run is
    reported as such (exit 0, no marker); a not-yet-initialised run
    (directory created, state.json not yet written) is retried briefly
    and then reported clearly (exit 2); a run whose recorded process
    is gone is stale (exit 2, pointing at ``clean``); a repeated stop
    reports the existing request (exit 0). ``--wait`` then polls until
    the run finishes and reports its verdict (exit 0 — the request
    succeeded; the run's own exit code belongs to ``run``).
    """
    from . import state as run_state

    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        run_dir = run_state.resolve_run(testing_dir, args.run)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")

    # B1: the run directory exists for a moment before its first
    # state.json write (new_run_dir creates it; _cmd_run writes the
    # state right after) — retry briefly instead of crashing. A stop
    # request is only meaningful once the run records itself.
    state: dict[str, Any] | None = None
    for _ in range(STOP_STATE_ATTEMPTS):
        try:
            state = run_state.read_state(run_dir)
            break
        except run_state.StateError:
            time.sleep(STOP_STATE_INTERVAL)
    if state is None:
        print(
            f"upgrade-verify: run {run_dir.name} has not initialised "
            "its state yet — try again",
            file=sys.stderr,
        )
        return EXIT_ERROR

    run_id = state.get("run_id") or run_dir.name

    if state.get("finished_at"):
        print(f"run {run_id} is already finished — nothing to stop")
        return EXIT_PASS

    # Stale-run detection (the pid is recorded in the very first state
    # write, so any readable state.json carries it). A dead pid means
    # the run is stale and will never observe the marker. Permission
    # errors mean the process exists under another user → alive; any
    # other liveness error proves nothing — treat the run as alive
    # (the marker is idempotent and harmless either way).
    pid = state.get("pid")
    if pid is not None:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            print(
                f"upgrade-verify: the run process (pid {pid}) is gone — "
                "state stale; use 'upgrade-verify clean [RUN]'",
                file=sys.stderr,
            )
            return EXIT_ERROR
        except PermissionError:
            pass  # exists, but belongs to another user → alive
        except (TypeError, ValueError, OSError):
            pass  # not a usable pid: liveness cannot be disproved

    already = run_state.stop_requested(run_dir)
    if not already:
        try:
            run_state.request_stop(run_dir)
        except run_state.StateError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR

    # The request's result output (stdout): what was requested, and
    # the follow-ups the stopped run composes with.
    if already:
        print(f"a stop was already requested for run {run_id} — the "
              "run stops at its next checkpoint")
    else:
        print(f"stop requested for run {run_id} — the run stops at "
              "its next checkpoint with verdict 'stopped' (exit 1)")
    print("the container, both snapshots and all artifacts are kept; "
          "the detached in-guest upgrade subject may keep running")
    print("follow up with 'upgrade-verify status --watch', then "
          "'upgrade-verify restore pre' to inspect the pre-upgrade "
          "system or 'upgrade-verify clean [RUN]' to remove the "
          "container")

    if args.wait:
        if not args.quiet:
            print(f"waiting for run {run_id} to finish…")
        return _wait_run_finished(run_dir, run_id)
    return EXIT_PASS


def _wait_run_finished(
    run_dir: Path, run_id: str, *, interval: float = WATCH_INTERVAL
) -> int:
    """``stop --wait``: poll the run (the shared ``--watch`` shape)
    until it finishes, then report its verdict. Exit 0 — the stop
    request itself succeeded; the run's own exit code is the ``run``
    invocation's. Ctrl-C stops waiting and exits 0 (the marker stays:
    the run still honors it)."""
    from . import state as run_state

    def tick() -> int | None:
        try:
            state = run_state.read_state(run_dir)
        except run_state.StateError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR
        if not state.get("finished_at"):
            return None
        print(f"run {run_id} finished — verdict: {state.get('verdict')}")
        print(f"result: {run_dir / 'result.json'}")
        return EXIT_PASS

    return _poll_run(
        run_dir, interval=interval, tick=tick,
        on_interrupt=lambda: print(),
    )


def _clean_project_name(
    testing_dir: Path, manifest_arg: str | None
) -> tuple[str, Path | None]:
    """The project ``clean`` targets: the manifest's ``lxd.project``.

    A missing *default-location* manifest is not an error (clean must
    work on a directory that never hosted a run) — the default project
    name is used. An explicitly passed ``--manifest`` must exist and be
    valid (the normal :mod:`manifest` errors propagate).
    """
    if manifest_arg is None and not (testing_dir / manifest.MANIFEST_NAME).is_file():
        return config.DEFAULT_PROJECT, None
    loaded = manifest.load_manifest(testing_dir, manifest_arg)
    return loaded.manifest.lxd.project, loaded.path


def _describe_instance(instance: Any) -> str:
    """One line describing what removing ``instance`` removes: the
    container with its status and its snapshots (instance deletion in
    LXD removes the snapshots with it)."""
    from . import lxd  # lazy: keep the CLI importable without pylxd

    text = f"container '{instance.name}' ({lxd.instance_status(instance)})"
    snapshots = lxd.list_snapshot_names(instance)
    if snapshots:
        text += f" with snapshots: {', '.join(snapshots)}"
    return text


# ---------------------------------------------------------------------------
# restore: switch a run's container to its pre/post-upgrade snapshot
# ---------------------------------------------------------------------------


#: The LXD error a copy-on-write pool (zfs) raises when asked to roll
#: back past a newer snapshot (wording stable since LXD 4.0; verified
#: against this host's 6.10.3).
_SUBSEQUENT_SNAPSHOTS_MARKER = "cannot be restored due to subsequent snapshot"


def _newer_snapshot_names(
    state: dict[str, Any], which: str, available: list[str]
) -> list[str]:
    """The run's recorded snapshot names newer than the ``which`` side.

    By pipeline construction the pre-upgrade snapshot is older than
    the post-upgrade one, so restoring ``pre`` has ``post`` as its
    "newer" set and restoring ``post`` has none. Only names still
    present on the container are returned.
    """
    if which != "pre":
        return []
    snapshots = state.get("snapshots") or {}
    name = ((snapshots.get("post") or {}).get("name")) or ""
    return [name] if name in available else []


def _cmd_restore(args: argparse.Namespace) -> int:
    """Restore a run's container to its pre- or post-upgrade snapshot
    (increment 8).

    The snapshot names are the ones the run's snapshot phases recorded
    in its ``state.json`` (``snapshots.pre``/``snapshots.post``), so the
    run directory is the only input — no manifest is read. The run is
    named by the optional positional ``RUN`` argument or by its flag
    form ``--run RUN`` — both at once is a usage error, neither means
    the newest run. Refuses while the run is still in flight, and
    reports clear errors when the run never took the snapshot, or when
    the container/snapshot no longer exists (e.g. after ``clean``). The
    run's artifacts and state are never modified — restore only touches
    LXD.

    Copy-on-write pools (zfs) cannot roll back past a newer snapshot:
    without ``--remove-newer-snapshots`` such a restore is refused with
    an actionable error; with it, the run's newer snapshots are deleted
    first (the only alternative would be the host-shared pool config
    ``zfs.remove_snapshots``, which the tool never touches).
    """
    from . import lxd  # lazy: non-LXD verbs stay pylxd-free
    from . import state as run_state

    # --run is the flag form of the optional positional RUN; giving
    # both is ambiguous, so it is rejected rather than silently
    # picking a winner.
    if args.run is not None and args.run_flag is not None:
        print(
            "upgrade-verify: give the run either positionally or with "
            "--run, not both",
            file=sys.stderr,
        )
        return EXIT_ERROR
    run_ref = args.run if args.run is not None else args.run_flag
    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        run_dir = run_state.resolve_run(testing_dir, run_ref)
        state = run_state.read_state(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")
    run_id = state.get("run_id") or run_dir.name

    if not state.get("finished_at"):
        print(
            f"upgrade-verify: run {run_id} is still in flight — wait for "
            "it to finish before restoring a snapshot",
            file=sys.stderr,
        )
        return EXIT_ERROR
    record = (state.get("snapshots") or {}).get(args.which) or {}
    snapshot_name = record.get("name")
    if not snapshot_name:
        print(
            f"upgrade-verify: run {run_id} records no {args.which}-upgrade "
            "snapshot — its snapshot phase never completed",
            file=sys.stderr,
        )
        return EXIT_ERROR
    instance_name = state.get("instance")
    if not instance_name:
        print(
            f"upgrade-verify: run {run_id} provisioned no container — "
            "nothing to restore",
            file=sys.stderr,
        )
        return EXIT_ERROR
    project = state.get("project")
    if not project:
        print(
            f"upgrade-verify: run {run_id} records no LXD project — "
            "cannot locate its container",
            file=sys.stderr,
        )
        return EXIT_ERROR

    try:
        client = lxd.connect(project=project)
        instance = lxd.get_instance(client, instance_name)
        available = lxd.list_snapshot_names(instance)
        if snapshot_name not in available:
            raise lxd.LxdError(
                f"snapshot '{snapshot_name}' does not exist on container "
                f"'{instance_name}' (available: "
                f"{', '.join(available) or 'none'}) — it may have been "
                "removed"
            )
        if args.remove_newer_snapshots:
            newer = _newer_snapshot_names(state, args.which, available)
            if newer:
                print(f"removing newer snapshot(s) {', '.join(newer)} — a "
                      "copy-on-write pool cannot roll back past them")
                for name in newer:
                    lxd.delete_snapshot(instance, name)
        lxd.restore_snapshot(instance, snapshot_name)
    except lxd.LxdError as exc:
        if _SUBSEQUENT_SNAPSHOTS_MARKER in str(exc):
            newer = _newer_snapshot_names(state, args.which, available)
            # The refusal proves a snapshot newer than the target
            # exists, but the run's records name only its own — a
            # snapshot created by hand also blocks the rollback. List
            # everything else on the container so no blocker goes
            # unnamed; the flag deletes only what the run recorded.
            others = [name for name in available
                      if name != snapshot_name and name not in newer]
            listed = ", ".join([*newer, *others])
            suffix = (f" (snapshot(s) on the container: {listed})"
                      if listed else "")
            manual = ("; only snapshots the run recorded are deleted "
                      "automatically — remove any other listed "
                      "snapshot manually" if others else "")
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            print(
                "the storage pool cannot roll back to "
                f"'{snapshot_name}' while newer snapshot(s) "
                f"exist{suffix}. Re-run with --remove-newer-snapshots "
                f"to delete them first{manual} (the run's recorded "
                "states stay on disk), or restore the newest snapshot "
                "instead.",
                file=sys.stderr,
            )
        else:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    print(f"restored container '{instance_name}' to snapshot "
          f"'{snapshot_name}' ({args.which}-upgrade, run {run_id})")
    if lxd.instance_status(instance) == "Running":
        print("note: the container was Running — LXD restarted it with "
              "the restore, wiping /run (tmpfs)")
    return EXIT_PASS


# ---------------------------------------------------------------------------
# clean: run-scoped teardown (default), whole-project teardown (--all),
# raw force deletion (--force), seeded-cache removal (--cache),
# listing only (--dry-run)
# ---------------------------------------------------------------------------


def _clean_seeded_images(args: argparse.Namespace, client: Any) -> int:
    """Remove the tool's cached seeded images (``clean --cache``).

    Spec F: plain ``clean`` (run-scoped, ``--all``, ``--force``) always
    KEEPS the seeded-image cache — the images live in the LXD image
    store the tool project shares (``features.images=false``), not in
    the project itself, and the whole point of the cache is to survive
    per-run and per-project teardown. ``--cache`` is the explicit
    opt-in: every image whose alias carries the tool's
    ``uv-seed-`` prefix is deleted (aliases go with the image). An
    empty cache is reported and exits 0; ``--dry-run`` only lists.
    """
    from . import lxd

    images = lxd.seed_cache_images(client)
    label = ("cached seeded images that would be removed"
             if args.dry_run else "cached seeded images to remove")
    _narrate(args, f"{label} ({len(images)}):")
    for image in images:
        aliases = ", ".join(sorted(
            str(alias.get("name", "")) for alias in image.aliases))
        _narrate(args, f"  - image {image.fingerprint[:16]} "
                       f"({aliases or 'no alias'})")
    if not images:
        _narrate(args, "  (none)")
        return EXIT_PASS
    if args.dry_run:
        return EXIT_PASS
    _narrate(args, "deleting cached seeded images…")
    for image in images:
        try:
            lxd.delete_image(image)
        except lxd.LxdError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR
    _narrate(args, f"{len(images)} cached seeded image(s) removed")
    return EXIT_PASS


def _clean_run_scope(
    args: argparse.Namespace, testing_dir: Path
) -> int:
    """Remove one run's container (and, with it, its snapshots).

    The target run defaults to the newest one in the testing directory
    (the same resolution as ``status``/``restore``/``compare``); its
    container name and LXD project come from the run's own state — the
    manifest is not consulted. Idempotent: a container or project that
    is already gone is reported, not an error. Afterwards the project
    is deleted when it has become empty (spec: "clean removes resources
    and deletes the project once empty"); otherwise it is kept and the
    remaining instances are named.
    """
    from . import lxd
    from . import state as run_state

    if not run_state.list_runs(testing_dir):
        if not args.cache:
            print(
                f"upgrade-verify: no runs found under "
                f"{run_state.runs_dir(testing_dir)} — nothing to clean at "
                "run scope; use 'upgrade-verify clean --all' to remove the "
                "whole tool project",
                file=sys.stderr,
            )
            return EXIT_ERROR
        # --cache (spec F) is orthogonal to the run scope: with no run
        # directories there is nothing to clean at run scope, but the
        # explicit request still runs — and succeeds. The seeded
        # images live in the image store the tool project shares
        # (features.images=false), so the project-less client sees
        # them without a run's recorded project.
        _narrate(args, f"no runs found under "
                       f"{run_state.runs_dir(testing_dir)} — only the "
                       "seeded-image cache is cleaned")
        try:
            client = lxd.connect()
        except lxd.LxdError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR
        return _clean_seeded_images(args, client)
    try:
        run_dir = run_state.resolve_run(testing_dir, args.run)
        state = run_state.read_state(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")
    run_id = state.get("run_id") or run_dir.name
    project = state.get("project")
    if not project:
        print(
            f"upgrade-verify: run {run_id} records no LXD project — "
            "cannot clean its container",
            file=sys.stderr,
        )
        return EXIT_ERROR
    instance_name = state.get("instance")

    _narrate(args, f"cleaning run {run_id} (LXD project '{project}')")
    try:
        client = lxd.connect(project=project)
    except lxd.LxdError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    if not lxd.project_exists(client, project):
        _narrate(args, "project is absent — nothing to clean.")
        if args.cache:
            # the seeded images outlive the project (they live in the
            # shared image store), so --cache still has work to do
            return _clean_seeded_images(args, client)
        return EXIT_PASS

    target = None
    if instance_name:
        target = next(
            (entry for entry in lxd.project_instances(client)
             if entry.name == instance_name),
            None,
        )
    if instance_name is None:
        _narrate(args, "the run provisioned no container — nothing to remove")
    elif target is None:
        _narrate(args, f"container '{instance_name}' is already gone")
    elif args.dry_run:
        print("dry run — would remove:")
        print(f"  - {_describe_instance(target)}")
    else:
        _narrate(args, f"removing {_describe_instance(target)}")
        try:
            lxd.delete_instance(target)
        except lxd.LxdError as exc:
            print(f"upgrade-verify: {exc}", file=sys.stderr)
            return EXIT_ERROR
        _narrate(args, f"container '{instance_name}' removed")

    # project teardown: delete the project once it is empty
    if args.dry_run:
        remaining = [
            entry for entry in lxd.project_instances(client)
            if not instance_name or entry.name != instance_name
        ]
    else:
        remaining = lxd.project_instances(client)
    cache_exit = EXIT_PASS
    if args.cache:
        # listed here (and removed below) even before the project
        # teardown — the cache images survive it either way.
        cache_exit = _clean_seeded_images(args, client)
    if not remaining:
        if args.dry_run:
            print(f"project '{project}' would be deleted "
                  "(empty afterwards)")
            print("dry run — nothing is removed.")
        else:
            _narrate(args, f"deleting the now-empty project '{project}'…")
            try:
                lxd.delete_project(client, project)
            except lxd.LxdError as exc:
                print(f"upgrade-verify: {exc}", file=sys.stderr)
                return EXIT_ERROR
            _narrate(args, f"project '{project}' deleted.")
    else:
        names = ", ".join(entry.name for entry in remaining)
        _narrate(args, f"project '{project}' still contains "
                       f"{len(remaining)} instance(s): {names} — kept")
    return cache_exit


def _clean_project_scope(
    args: argparse.Namespace, testing_dir: Path
) -> int:
    """Whole-project teardown (increment 3's scaffolding ``clean``,
    completed): delete every instance in the tool project — snapshots
    go with their instances — then the now-empty project. ``--force``
    skips the per-instance deletion and issues a raw ``?force=1``
    project deletion (like ``lxc project delete -f``); ``--dry-run``
    lists what would be removed and changes nothing. Idempotent: an
    absent project is reported, not an error."""
    from . import lxd  # lazy: dry runs and non-clean verbs stay pylxd-free

    _verbose_line(args, f"testing directory: {testing_dir.resolve()}")
    try:
        project, manifest_path = _clean_project_name(testing_dir, args.manifest)
    except manifest.ManifestLoadError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except manifest.ManifestValidationError as exc:
        print("upgrade-verify: invalid manifest:", file=sys.stderr)
        for issue in exc.errors:
            print(f"  {issue}", file=sys.stderr)
        return EXIT_ERROR
    try:
        client = lxd.connect(project=project)
        host_client = lxd.connect()
        try:
            host_pool = lxd.host_default_pool(host_client)
            host_error: str | None = None
        except lxd.LxdError as exc:
            host_pool, host_error = None, str(exc)
        origin = (
            f" (from {manifest_path})" if manifest_path
            else " (default project name — no manifest found)"
        )
        _narrate(args, f"cleaning LXD project '{project}'{origin}")
        if not lxd.project_exists(client, project):
            _narrate(args, "project is absent — nothing to clean.")
            if args.cache:
                # the seeded images outlive the project (they live in
                # the shared image store), so --cache still has work
                return _clean_seeded_images(args, client)
            return EXIT_PASS
        # The pool line is informational; it belongs with the resources
        # that exist (increment 3 review follow-up).
        pool, pool_source = _resolve_pool(args.pool, host_default=host_pool)
        if pool:
            _narrate(args, f"LXD pool: {pool} (from {pool_source})")
        elif host_error:
            _narrate(args, f"LXD pool: unresolved (host default "
                           f"unavailable: {host_error})")
        instances = lxd.project_instances(client)
        label = ("would remove" if args.dry_run
                 else "instances to remove")
        _narrate(args, f"{label} ({len(instances)}):")
        for instance in instances:
            _narrate(args, f"  - {_describe_instance(instance)}")
        if not instances:
            _narrate(args, "  (none)")
        if args.dry_run:
            if args.cache:
                _clean_seeded_images(args, client)
            print("dry run — nothing is removed.")
            if args.force:
                print(f"project '{project}' would be force-deleted "
                      "(all contents removed with it)")
            else:
                print(f"project '{project}' would be deleted afterwards")
            return EXIT_PASS
        if args.force:
            _narrate(args, f"force-deleting project '{project}' "
                           "(all contents are removed with it)…")
            lxd.delete_project(client, project, force=True)
        else:
            if instances:
                _narrate(args, "deleting instances…")
                for instance in instances:
                    lxd.delete_instance(instance)
            _narrate(args, f"deleting project '{project}'…")
            lxd.delete_project(client, project)
        _narrate(args, f"project '{project}' deleted.")
        if args.cache:
            return _clean_seeded_images(args, client)
        return EXIT_PASS
    except lxd.LxdError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR


def _cmd_clean(args: argparse.Namespace) -> int:
    """``clean`` dispatch (increment 8): run-scoped by default
    (the newest run), ``--all``/``--force`` for the whole project.

    ``--force`` is a *project-level* escape hatch (there is no force
    variant of a single-instance delete), and ``--all`` removes every
    run — neither can be combined with a ``RUN`` argument, which is
    rejected rather than silently ignored. ``--cache`` (spec F) is
    orthogonal: it additionally removes the tool's cached seeded
    images in every scope, and plain ``clean`` (run-scoped,
    ``--all``, ``--force``) always keeps them.
    """
    if args.run and (args.all or args.force):
        flag = "--all" if args.all else "--force"
        print(
            f"upgrade-verify: {flag} removes every run in the tool "
            "project — it cannot be combined with a RUN argument",
            file=sys.stderr,
        )
        return EXIT_ERROR
    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    if not args.all and not args.force:
        return _clean_run_scope(args, testing_dir)
    return _clean_project_scope(args, testing_dir)


# ---------------------------------------------------------------------------
# compare: pre/post state diff
# ---------------------------------------------------------------------------


def _cmd_compare(args: argparse.Namespace) -> int:
    """Diff a run's ``states/pre.json`` vs ``states/post.json``.

    Exit code 0 on a successful diff — a diff is a result, not a
    failure; exit 2 only when the run or its states cannot be resolved.
    """
    from . import compare
    from . import state as run_state

    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        run_dir = run_state.resolve_run(testing_dir, args.run)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")
    try:
        pre = compare.load_state_file(compare.state_file_path(run_dir, "pre"))
        post = compare.load_state_file(compare.state_file_path(run_dir, "post"))
    except compare.StateCollectionError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    diff = compare.diff_states(pre, post)
    if args.json:
        sys.stdout.write(json.dumps(diff, indent=2, sort_keys=True) + "\n")
    else:
        sys.stdout.write(compare.format_diff(diff, run_id=run_dir.name))
    return EXIT_PASS


# ---------------------------------------------------------------------------
# report: render a finished run as a self-contained Markdown document
# ---------------------------------------------------------------------------


def _cmd_report(args: argparse.Namespace) -> int:
    """Render a finished run as Markdown (spec A): the report verb.

    ``RUN`` resolves exactly as ``status``'s positional reference
    (full id, unambiguous prefix, newest by default). Exit 0 whenever
    a report was rendered — regardless of the run's verdict; exit 2
    when the run, its state or its ``result.json`` cannot be read, or
    when the run is still in flight (the message points at
    ``status --watch``). ``--output FILE`` writes the report to ``FILE``
    and prints nothing to stdout; ``--output -`` (the default) writes
    to stdout. ``--quiet`` is a no-op — the rendered document IS the
    result. Read-only over the run directory; never contacts LXD.
    """
    from . import report
    from . import state as run_state

    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        run_dir = run_state.resolve_run(testing_dir, args.run)
        run_state_data = run_state.read_state(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    _verbose_line(args, f"run directory: {run_dir.resolve()}")
    run_id = run_state_data.get("run_id") or run_dir.name

    if not run_state_data.get("finished_at"):
        print(
            f"upgrade-verify: run {run_id} is still in progress — "
            "'report' renders finished runs; follow it with "
            "'upgrade-verify status --watch'",
            file=sys.stderr,
        )
        return EXIT_ERROR

    try:
        result = report.read_result(run_dir)
    except run_state.StateError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR

    text = report.format_report(result, run_state_data, run_dir)
    if args.output == "-":
        sys.stdout.write(text)
        return EXIT_PASS
    output_path = Path(args.output)
    try:
        output_path.write_text(text, encoding="utf-8")
    except OSError as exc:
        print(f"upgrade-verify: cannot write {output_path}: {exc}",
              file=sys.stderr)
        return EXIT_ERROR
    return EXIT_PASS


def _recorded_invocation(argv: Sequence[str] | None) -> list[str]:
    """The tool's own invocation as a stable argv record (spec A req
    12: recorded in ``state.json`` at run start, rendered by the
    report's Reproduce section).

    Every flag and value is preserved verbatim — global flags before
    or after the verb included; only the program name is normalised to
    :data:`TOOL_COMMAND`, so the record reads the same however the
    tool was invoked (console script, interpreter path,
    ``python -m``). ``argv is None`` means the real process
    invocation, whose own program name (``sys.argv[0]``) is dropped
    the same way.
    """
    parts = sys.argv[1:] if argv is None else list(argv)
    return [TOOL_COMMAND, *(str(part) for part in parts)]


def dispatch(args: argparse.Namespace,
             invocation: list[str] | None = None) -> int:
    """Execute a parsed verb; return the process exit code.

    Increment 8: every verb is implemented — ``run`` (full pipeline,
    result.json + summary), ``status``/``status --watch``,
    ``restore {pre,post}``, ``compare`` and the complete ``clean``
    (run-scoped default, ``--all``, ``--force``, ``--dry-run``); the
    "stop" increment added ``stop [RUN] [--wait]`` (an out-of-band
    stop request, and Ctrl-C in ``run``, both ending with verdict
    ``stopped``). The "init" increment added the scaffolding
    ``init`` (an interactive or flag-driven upgrade-test.yaml
    generator; pylxd-free). The report package added
    ``report [RUN] [--output FILE]`` (a finished run rendered as
    self-contained Markdown; read-only, pylxd-free).
    ``--quiet`` and ``--verbose`` are mutually exclusive — checked
    here, after parsing and before any verb runs. ``invocation`` is
    the recorded argv :func:`main` received (computed from the real
    process's when absent) — only ``run`` records it.
    """
    if args.quiet and args.verbose:
        print(
            "upgrade-verify: --quiet and --verbose cannot be combined",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if invocation is None:
        invocation = _recorded_invocation(None)
    if args.verb == "run":
        if args.dry_run:
            return _run_dry_run(args)
        return _cmd_run(args, invocation)
    if args.verb == "init":
        return _cmd_init(args)
    if args.verb == "status":
        return _cmd_status(args)
    if args.verb == "restore":
        return _cmd_restore(args)
    if args.verb == "compare":
        return _cmd_compare(args)
    if args.verb == "report":
        return _cmd_report(args)
    if args.verb == "stop":
        return _cmd_stop(args)
    if args.verb == "clean":
        return _cmd_clean(args)
    raise AssertionError(  # pragma: no cover — argparse rejects others
        f"unhandled verb {args.verb!r}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; parse arguments and run the verb, returning the exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # --help exits 0; usage errors exit 2.
        return exc.code if isinstance(exc.code, int) else EXIT_PASS
    return dispatch(args, invocation=_recorded_invocation(argv))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
