"""Command-line interface for upgrade-verify.

Verbs (proposal §6): ``run``, ``status``, ``restore``, ``compare``,
``clean``. Global flags: ``--dir``, ``--manifest``, ``--pool``; ``run``
additionally accepts ``--dry-run``, ``--project`` and ``--arg``.

Exit codes: ``0`` pass, ``1`` fail, ``2`` tool/usage error.

Increment 2 implements ``run --dry-run``: the manifest is loaded,
validated fail-fast (path-precise errors) and resolved into a plan that
is printed without any LXD call. Everything else remains a
not-implemented stub that exits ``2``.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

from . import config, manifest

#: Exit code: verification passed.
EXIT_PASS = 0
#: Exit code: verification failed.
EXIT_FAIL = 1
#: Exit code: tool or usage error.
EXIT_ERROR = 2


def _add_global_flags(
    parser: argparse.ArgumentParser, *, suppress: bool = False
) -> None:
    """Add the global ``--dir``/``--manifest``/``--pool`` flags to ``parser``.

    Used both on the main parser (real defaults) and on every subparser
    (``suppress=True``): subparser defaults are suppressed so a flag placed
    *before* the verb is not clobbered, while a value given *after* the verb
    still wins.
    """
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "--dir",
        default=default,
        metavar="DIR",
        help="testing directory holding upgrade-test.yaml and runs/ "
        "(default: current directory)",
    )
    parser.add_argument(
        "--manifest",
        default=default,
        metavar="PATH",
        help="path to the manifest (default: DIR/upgrade-test.yaml)",
    )
    parser.add_argument(
        "--pool",
        default=default,
        metavar="POOL",
        help="LXD storage pool for the tool project "
        "(default: $UPV_POOL, then config.toml, then host default)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser covering all verbs."""
    parser = argparse.ArgumentParser(
        prog="upgrade-verify",
        description=(
            "Verify a single Ubuntu release upgrade end-to-end inside a "
            "disposable LXC container, isolated in its own LXD project."
        ),
        epilog="Exit codes: 0 pass, 1 fail, 2 tool/usage error.",
    )
    _add_global_flags(parser)

    verbs = parser.add_subparsers(
        title="verbs", dest="verb", metavar="VERB", required=True
    )

    def add_verb(
        name: str,
        help_text: str,
        configure: Callable[[argparse.ArgumentParser], None] | None = None,
    ) -> None:
        subparser = verbs.add_parser(name, help=help_text)
        _add_global_flags(subparser, suppress=True)
        if configure is not None:
            configure(subparser)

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

    add_verb("run", "run an upgrade verification", configure_run)
    add_verb("status", "show the status of runs")
    add_verb("restore", "restore a run's container to its pre/post-upgrade snapshot")
    add_verb("compare", "diff a run's pre/post-upgrade states")
    add_verb("clean", "remove run resources and the tool's LXD project")
    return parser


def _resolve_pool(cli_pool: str | None) -> tuple[str | None, str | None]:
    """Resolve the pool via the config precedence chain, with provenance.

    The value comes from :func:`config.resolve_pool`; the returned source
    label only describes which link of the chain provided it. ``None``
    means the host default, which can only be determined via LXD at
    bootstrap time and is therefore never resolved here.
    """
    pool = config.resolve_pool(cli_pool)
    if pool is None:
        return None, None
    if cli_pool:
        return pool, "--pool flag"
    if os.environ.get(config.POOL_ENV_VAR):
        return pool, f"${config.POOL_ENV_VAR} environment variable"
    return pool, "config.toml"


def _run_dry_run(args: argparse.Namespace) -> int:
    """Load, validate and print the plan; never touch LXD (exit 0)."""
    testing_dir = Path(args.dir) if args.dir else Path.cwd()
    try:
        loaded = manifest.load_manifest(testing_dir, args.manifest)
    except manifest.ManifestLoadError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR
    except manifest.ManifestValidationError as exc:
        print("upgrade-verify: invalid manifest:", file=sys.stderr)
        for issue in exc.errors:
            print(f"  {issue}", file=sys.stderr)
        return EXIT_ERROR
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


def dispatch(args: argparse.Namespace) -> int:
    """Execute a parsed verb; return the process exit code.

    Increment 2: ``run --dry-run`` is implemented; every other verb (and
    ``run`` without ``--dry-run``) is a stub exiting ``2``. Real run
    behaviour arrives with the later increments.
    """
    if args.verb == "run":
        if args.dry_run:
            return _run_dry_run(args)
        print(
            "upgrade-verify: 'run' without --dry-run is not implemented yet",
            file=sys.stderr,
        )
        return EXIT_ERROR
    print(f"upgrade-verify: '{args.verb}' is not implemented yet", file=sys.stderr)
    return EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point; parse arguments and run the verb, returning the exit code."""
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # --help exits 0; usage errors exit 2.
        return exc.code if isinstance(exc.code, int) else EXIT_PASS
    return dispatch(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
