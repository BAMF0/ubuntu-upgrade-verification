"""Command-line interface for upgrade-verify.

Verbs (proposal §6): ``run``, ``status``, ``restore``, ``compare``,
``clean``. Global flags: ``--dir``, ``--manifest``, ``--pool``; ``run``
additionally accepts ``--dry-run``.

Exit codes: ``0`` pass, ``1`` fail, ``2`` tool/usage error.

Increment 1 ships only the skeleton: parsing and exit-code plumbing are
real, every verb is a not-implemented stub that exits ``2``.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence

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

    add_verb("run", "run an upgrade verification", configure_run)
    add_verb("status", "show the status of runs")
    add_verb("restore", "restore a run's container to its pre/post-upgrade snapshot")
    add_verb("compare", "diff a run's pre/post-upgrade states")
    add_verb("clean", "remove run resources and the tool's LXD project")
    return parser


def dispatch(args: argparse.Namespace) -> int:
    """Execute a parsed verb; return the process exit code.

    Increment 1: every verb is a stub. Real behaviour arrives with later
    increments (manifest loading and the plan for ``run``; then
    status/restore/compare/clean).
    """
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
