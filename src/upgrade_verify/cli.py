"""Command-line interface for upgrade-verify.

Verbs (proposal §6): ``run``, ``status``, ``restore``, ``compare``,
``clean``. Global flags: ``--dir``, ``--manifest``, ``--pool``; ``run``
additionally accepts ``--dry-run``, ``--project`` and ``--arg``, and
``clean`` accepts ``--force``.

Exit codes: ``0`` pass, ``1`` fail, ``2`` tool/usage error.

Increment 2 implemented ``run --dry-run`` (validated plan, no LXD).
Increment 3 additionally implements the scaffolding ``clean``: it
resolves the tool project (from the testing directory's manifest, else
the default project name), lists and deletes its instances, then the
(now empty) project — idempotently, and ``--force`` maps to a raw
``?force=1`` project deletion. Run-scoped clean (runs/ directories,
``--all``), ``restore`` and ``compare`` arrive with later increments;
each remains a not-implemented stub that exits ``2``.
"""

from __future__ import annotations

import argparse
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

    def configure_clean(clean_parser: argparse.ArgumentParser) -> None:
        clean_parser.add_argument(
            "--force",
            action="store_true",
            help="force-delete the LXD project even if it still "
                 "contains resources (instances and snapshots go with "
                 "it; maps to 'lxc project delete -f')",
        )

    add_verb("run", "run an upgrade verification", configure_run)
    add_verb("status", "show the status of runs")
    add_verb("restore", "restore a run's container to its pre/post-upgrade snapshot")
    add_verb("compare", "diff a run's pre/post-upgrade states")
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


def _cmd_clean(args: argparse.Namespace) -> int:
    """Scaffolding teardown (increment 3): instances, then the project."""
    from . import lxd  # lazy: dry runs and non-clean verbs stay pylxd-free

    testing_dir = Path(args.dir) if args.dir else Path.cwd()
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
        pool, pool_source = _resolve_pool(args.pool, host_default=host_pool)
        origin = (
            f" (from {manifest_path})" if manifest_path
            else " (default project name — no manifest found)"
        )
        print(f"cleaning LXD project '{project}'{origin}")
        if pool:
            print(f"LXD pool: {pool} (from {pool_source})")
        elif host_error:
            print(f"LXD pool: unresolved (host default unavailable: {host_error})")
        if not lxd.project_exists(client, project):
            print("project is absent — nothing to clean.")
            return EXIT_PASS
        instances = lxd.project_instances(client)
        print(f"instances to remove ({len(instances)}):")
        for instance in instances:
            print(f"  - {instance.name} ({lxd.instance_status(instance)})")
        if not instances:
            print("  (none)")
        if args.force:
            print(f"force-deleting project '{project}' "
                  "(all contents are removed with it)…")
            lxd.delete_project(client, project, force=True)
        else:
            if instances:
                print("deleting instances…")
                for instance in instances:
                    lxd.delete_instance(instance)
            print(f"deleting project '{project}'…")
            lxd.delete_project(client, project)
        print(f"project '{project}' deleted.")
        return EXIT_PASS
    except lxd.LxdError as exc:
        print(f"upgrade-verify: {exc}", file=sys.stderr)
        return EXIT_ERROR


def dispatch(args: argparse.Namespace) -> int:
    """Execute a parsed verb; return the process exit code.

    Increment 3: ``run --dry-run`` and the scaffolding ``clean`` are
    implemented; every other verb (and ``run`` without ``--dry-run``)
    is a stub exiting ``2``. Real run behaviour arrives with the later
    increments.
    """
    if args.verb == "run":
        if args.dry_run:
            return _run_dry_run(args)
        print(
            "upgrade-verify: 'run' without --dry-run is not implemented yet",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if args.verb == "clean":
        return _cmd_clean(args)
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
