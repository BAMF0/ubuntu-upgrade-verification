"""Scaffolding for new verifications (the ``init`` verb).

Builds a valid ``upgrade-test.yaml`` from a small set of choices —
image, instance type, upgrade subject, flavour and (for
``upgrader: local``) the checkout directory. The document is assembled
as a plain dict and run through the REAL validator
(:func:`upgrade_verify.manifest.validate_document`) before anything is
written, so the scaffold never duplicates the schema: an invalid
custom entry is rejected with the validator's own path-precise error.

Like ``run --dry-run``, this module never touches LXD and never
imports pylxd — directly or through :mod:`upgrade_verify.pipeline`,
from which it takes the flavour table.

Value resolution per field, in the prompt-set order ``image``,
``lxd.type``, ``upgrade.upgrader``, ``upgrade.kind``, ``flavor``,
``upgrade.local.dir``: a flag value wins, then ``--yes`` (the field's
default), then an interactive prompt, then the non-TTY fallback —
which for the no-default fields (``image``, ``upgrade.local.dir``) is
a clear error instead of a value.
"""

from __future__ import annotations

import sys
from argparse import Namespace
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable

import yaml

from . import manifest
from .pipeline import FLAVOR_SEEDS

# -- choice lists ----------------------------------------------------------

#: Image aliases offered by the ``image`` prompt, derived from
#: :data:`upgrade_verify.manifest.BUILTIN_RELEASE_CODENAMES` (the same
#: map the codename fallback uses) so the scaffold does not re-list
#: releases: everything from 22.04 — the oldest release still relevant
#: as an upgrade base — onwards, plus ``devel`` (the ``ubuntu`` remote's
#: rolling development alias).
_RECENT_RELEASES = [
    release
    for release in sorted(manifest.BUILTIN_RELEASE_CODENAMES)
    if float(release) >= 22.04
]
IMAGE_CHOICES: tuple[str, ...] = (
    *(f"ubuntu:{release}" for release in _RECENT_RELEASES),
    "devel",
)


def _is_lts(release: str) -> bool:
    """April releases of even-numbered years are LTS."""
    year, month = release.split(".")
    return month == "04" and int(year) % 2 == 0


#: The default image of ``--yes`` (and of an empty prompt answer): the
#: newest LTS alias of the choice list above.
DEFAULT_IMAGE = "ubuntu:" + max(
    (release for release in _RECENT_RELEASES if _is_lts(release)),
    key=lambda release: tuple(int(part) for part in release.split(".")),
)

#: The ``flavor`` prompt's option list: ``none`` (the default — no
#: ``flavor`` field) plus every known flavour id
#: (:data:`FLAVOR_SEEDS`); a custom entry is any other package name —
#: the flavour-table override path.
FLAVOR_CHOICES: tuple[str, ...] = ("none", *FLAVOR_SEEDS)

#: Column where annotated-template line comments start.
_COMMENT_COLUMN = 38


# -- errors ----------------------------------------------------------------


class InitError(Exception):
    """A clear, one-line usage error (missing answer, existing file)."""


class MissingAnswer(InitError):
    """A no-default field was left unanswered in a non-interactive run."""


# -- field table -----------------------------------------------------------


@dataclass(frozen=True)
class _Field:
    """One promptable field: identity, option set, defaults.

    ``options`` is ``None`` for free-form fields (no bounded set).
    ``default`` is the value of an empty prompt answer and of
    ``--yes``; ``fallback`` is the non-TTY, no-flag, no-``--yes`` value
    (``None`` means a missing answer is a hard error).
    """

    key: str
    #: Manifest path of the field — doubles as the prompt label.
    path: str
    question: str
    options: tuple[str, ...] | None
    default: str | None
    fallback: str | None
    #: The long flag supplying the field (for error messages).
    flag: str
    #: What a custom entry is for this field (shown with the options).
    custom_hint: str = "a custom entry"


_FIELDS: tuple[_Field, ...] = (
    _Field("image", "image", "image to start from",
           IMAGE_CHOICES, DEFAULT_IMAGE, None, "--image",
           'a custom "[remote:]alias" reference'),
    _Field("type", "lxd.type", "LXD instance type",
           manifest.VALID_INSTANCE_TYPES, "container", "container", "--type",
           "a custom value"),
    _Field("upgrader", "upgrade.upgrader", "upgrade subject to run",
           manifest.VALID_UPGRADERS, "published", "published", "--upgrader",
           "a custom value"),
    _Field("kind", "upgrade.kind", "upgrade kind",
           manifest.VALID_KINDS, "lts", "lts", "--kind",
           "a custom value"),
    _Field("flavor", "flavor", "flavour profile",
           FLAVOR_CHOICES, "none", "none", "--flavor",
           "a custom package name"),
    _Field("local_dir", "upgrade.local.dir",
           "absolute path to the ubuntu-release-upgrader checkout",
           None, None, None, "--local-dir", ""),
)

_BY_KEY = {field.key: field for field in _FIELDS}

#: Validator issue paths that map to a scaffolded field; errors at any
#: other path are never re-promptable.
_PATH_TO_KEY = {field.path: field.key for field in _FIELDS}

#: Issues no re-prompt can fix: they describe the on-disk local
#: checkout (a missing or unparseable DistUpgrade.cfg, or a base
#: release its ``Sources:From`` does not cover), not a bad answer.
_FATAL_MARKERS = ("Sources:From", "DistUpgrade.cfg")


class _Answer:
    """One resolved field value plus where it came from.

    The origin decides re-prompting: only a value that came from a
    prompt may be re-prompted after a validation error. A flag value
    is reported as-is (exit 2), and built-in defaults cannot be
    invalid.
    """

    __slots__ = ("value", "origin")

    def __init__(self, value: str, origin: str) -> None:
        self.value = value
        self.origin = origin


def _options_for(field: _Field, upgrader: str) -> tuple[str, ...] | None:
    """The field's option set for the resolved upgrader.

    ``kind`` is offered for ``published``/``proposed`` but restricted
    to ``lts`` under ``proposed`` (``devel`` is invalid there and is
    not offered); it does not exist for ``local``.
    """
    if field.key == "kind" and upgrader == "proposed":
        return ("lts",)
    return field.options


# -- prompting -------------------------------------------------------------


def _prompt(field: _Field, note: str | None = None) -> str:
    """Ask one field: options and default shown, custom entries taken.

    An empty answer means the default (when one exists); a listed
    option value is used verbatim; anything else is a custom entry,
    left to the real validator to accept or reject. ``note`` carries a
    validation error when a value is being re-prompted.
    """
    print(f"{field.path}: {field.question}", flush=True)
    if field.options is not None:
        listed = ", ".join(field.options)
        print(f"  options: {listed}")
        print(f"  ({field.custom_hint} is also accepted; "
              f"default: {field.default})")
    if note is not None:
        print(f"  invalid: {note}", file=sys.stderr)
    suffix = f" [{field.default}]" if field.default is not None else ""
    while True:
        try:
            answer = input(f"{field.path}{suffix}: ").strip()
        except EOFError:
            raise InitError(
                f"{field.path}: input ended before a value was given"
            ) from None
        if not answer and field.default is None:
            print("  a value is required (there is no default)")
            continue
        return answer or (field.default or "")


# -- resolution ------------------------------------------------------------


def _resolve_field(
    field: _Field,
    flag_value: str | None,
    *,
    yes: bool,
    interactive: bool,
    ask: Callable[[_Field, str | None], str],
) -> _Answer:
    """Apply the per-field resolution rule: flag, ``--yes``, prompt,
    fallback — in that order. The no-default fields raise
    :class:`MissingAnswer` instead of taking a fallback."""
    if flag_value is not None:
        return _Answer(flag_value, "flag")
    if yes:
        if field.default is None:
            raise MissingAnswer(
                f"{field.path}: required when upgrader is 'local' and "
                f"has no default — pass {field.flag} (with --yes there "
                "is no prompt)"
            )
        return _Answer(field.default, "yes")
    if interactive:
        return _Answer(ask(field, None), "prompt")
    if field.fallback is not None:
        return _Answer(field.fallback, "default")
    raise MissingAnswer(
        f"{field.path}: no {field.flag} value and no default, and "
        "stdin is not a terminal — cannot proceed non-interactively"
    )


def resolve_fields(
    flags: Namespace,
    *,
    yes: bool,
    interactive: bool,
    ask: Callable[[_Field, str | None], str] = _prompt,
) -> dict[str, _Answer]:
    """Resolve every field, honouring the upgrader's conditionality.

    ``kind`` exists only for ``published``/``proposed`` and
    ``local.dir`` only for ``upgrader: local``; the other one's flag
    being set is a usage error, caught as soon as the upgrader's
    resolved value is known (so the validator's cross-field errors
    stay about real manifests).
    """
    answers: dict[str, _Answer] = {}
    for field in _FIELDS:
        upgrader = answers["upgrader"].value if "upgrader" in answers else ""
        if field.key == "kind" and upgrader == "local":
            continue  # forbidden for local — never asked
        if field.key == "local_dir" and upgrader != "local":
            continue  # local.dir only exists for upgrader: local
        options = _options_for(field, upgrader)
        if options is not field.options:
            field = replace(field, options=options)
        answers[field.key] = _resolve_field(
            field, getattr(flags, field.key, None),
            yes=yes, interactive=interactive, ask=ask,
        )
        if field.key == "upgrader":
            _check_flag_conflicts(flags, answers["upgrader"].value)
    return answers


def _check_flag_conflicts(flags: Namespace, upgrader: str) -> None:
    """Reject the flags of the fields the upgrader turns off."""
    if upgrader == "local" and getattr(flags, "kind", None) is not None:
        raise InitError(
            "upgrade.kind: --kind cannot be combined with upgrader "
            "'local' (kind is forbidden for local)"
        )
    if upgrader != "local" and getattr(flags, "local_dir", None) is not None:
        raise InitError(
            "upgrade.local: --local-dir is only valid with "
            f"--upgrader local (upgrader is '{upgrader}')"
        )


def _refresh_conditional_fields(
    answers: dict[str, _Answer],
    flags: Namespace,
    *,
    yes: bool,
    interactive: bool,
) -> None:
    """Reconstitute the fields whose existence depends on the upgrader.

    A re-prompt can change the resolved upgrader (an invalid custom
    entry answered with a different — possibly still invalid, or
    differently-conditional — value), so the conditional fields must
    follow the NEW upgrader instead of the one the answers were
    originally resolved under: ``kind`` exists for
    ``published``/``proposed`` and ``local.dir`` for ``local``. The
    newly-required field is resolved like any other (its missing
    no-default answer is the usual clear error, never a crash); the
    newly-forbidden one is dropped. Flag conflicts are re-checked
    against the new upgrader.
    """
    upgrader = answers["upgrader"].value
    if upgrader == "local":
        answers.pop("kind", None)
        if "local_dir" not in answers:
            answers["local_dir"] = _resolve_field(
                _BY_KEY["local_dir"], getattr(flags, "local_dir", None),
                yes=yes, interactive=interactive, ask=_prompt,
            )
    else:
        answers.pop("local_dir", None)
        if "kind" not in answers:
            field = _BY_KEY["kind"]
            options = _options_for(field, upgrader)
            if options is not field.options:
                field = replace(field, options=options)
            answers["kind"] = _resolve_field(
                field, getattr(flags, "kind", None),
                yes=yes, interactive=interactive, ask=_prompt,
            )
    _check_flag_conflicts(flags, upgrader)


# -- document assembly and emission ---------------------------------------


def build_document(choices: dict[str, str]) -> dict[str, Any]:
    """Assemble the candidate manifest document in canonical order.

    Lean by construction: only what was explicitly chosen — ``image``
    and ``upgrade`` always, ``lxd`` only for a non-default instance
    type, ``flavor`` only when one was picked, no ``kind`` for
    ``upgrader: local`` (it is forbidden there).
    """
    doc: dict[str, Any] = {}
    if choices["type"] != "container":
        doc["lxd"] = {"type": choices["type"]}
    doc["image"] = choices["image"]
    upgrade: dict[str, Any] = {}
    if choices["upgrader"] != "local":
        upgrade["kind"] = choices["kind"]
    upgrade["upgrader"] = choices["upgrader"]
    if choices["upgrader"] == "local":
        upgrade["local"] = {"dir": choices["local_dir"]}
    doc["upgrade"] = upgrade
    if choices["flavor"] != "none":
        doc["flavor"] = choices["flavor"]
    return doc


def lean_yaml(doc: dict[str, Any]) -> str:
    """Dump the lean document, one blank line between top-level keys."""
    text = yaml.safe_dump(doc, sort_keys=False, default_flow_style=False)
    lines: list[str] = []
    for line in text.splitlines():
        if line and not line[0].isspace() and lines:
            lines.append("")
        lines.append(line)
    return "\n".join(lines) + "\n"


def _entry(content: str, comment: str) -> str:
    """One annotated-template line: content, comment at the column."""
    pad = max(1, _COMMENT_COLUMN - len(content))
    return f"{content}{' ' * pad}# {comment}"


def annotated_yaml(doc: dict[str, Any]) -> str:
    """Render the full commented template around the chosen values.

    Modelled on the annotated example in ``docs/configuration.md``:
    every top-level section is present, the scaffolded values are
    uncommented, every other optional field is commented with its
    default. Commented entries are inert YAML, so the document still
    passes the real validator.
    """
    lxd_type = (doc.get("lxd") or {}).get("type", "container")
    flavor = doc.get("flavor")
    upgrade = doc["upgrade"]
    L: list[str] = [
        "# upgrade-test.yaml — scaffolded by 'upgrade-verify init --annotated'.",
        "# Optional fields are commented with their defaults; edit freely.",
        "# See docs/configuration.md for the full reference.",
        "",
        "lxd:",
        _entry(f"  project: {manifest.DEFAULT_PROJECT}",
               f'optional; default "{manifest.DEFAULT_PROJECT}"'),
        _entry(f"  type: {lxd_type}", "container (default) | vm"),
        _entry(f'image: "{doc["image"]}"', "required"),
        "upgrade:",
    ]
    if upgrade["upgrader"] == "local":
        L += [
            "  upgrader: local",
            "  local:",
            _entry(f"    dir: {upgrade['local']['dir']}",
                   "required, absolute path to the checkout"),
            _entry("    # script: DistUpgrade/dist-upgrade.py",
                   "optional; this default"),
            _entry("    # datadir: data", "optional; this default"),
            _entry("  # args: []", "extra argv, appended verbatim"),
        ]
    else:
        L += [
            _entry(f"  kind: {upgrade['kind']}",
                   "lts | devel (devel is invalid with proposed)"),
            _entry(f"  upgrader: {upgrade['upgrader']}",
                   "published | proposed | local"),
            _entry("  # args: []", "extra argv, appended verbatim"),
        ]
    if flavor is not None:
        L.append(_entry(f"flavor: {flavor}", "optional flavour profile id"))
    else:
        L.append(_entry("# flavor: ubuntu-desktop",
                        "optional flavour profile id"))
    L += [
        "sources:",
        "  # pockets/components name the complete effective set;",
        "  # omit a field to keep the image's set",
        "  # pockets: [release, updates, security]",
        "  # components: [main, restricted, universe, multiverse]",
        _entry('  # ppas: []', 'e.g. "ppa:owner/name"'),
        _entry("  # mirror: ~", "archive mirror override"),
        _entry("  # proxy: ~", "apt proxy"),
        "packages:",
        _entry("  # install: []", "additive beyond the flavour seed"),
        "  # remove: []",
        "  # hold: []",
        "hooks:",
        "  # after_provision: []",
        "  # after_baseline: []",
        "  # after_upgrade: []",
        "checks:",
        _entry("  enabled: all",
               '"all" or a list of check ids (never empty)'),
        "assertions:",
        _entry("  # expected_target: resolute",
               "warn on mismatch (fail with strict: true)"),
        "  # strict: false",
        "  pre_upgrade:",
        "  # evaluated after the baseline, before the upgrade —",
        "  # a failing entry ends the run (verdict 'fail') fast",
        "    # packages_present: []",
        "    # packages_absent: []",
        "    # services_active: []",
        "    # commands: []",
        "  post_upgrade:",
        "    # packages_present: []",
        "    # packages_absent: []",
        _entry("    # essential_preserved: true",
               "default; false skips the check"),
        "    # services_active: []",
        "    # commands: []",
        "timeouts:",
        _entry("  # baseline: 30m", "duration strings: 90s, 30m, 4h, 1h30m"),
        _entry("  # upgrade: 4h", "PER ATTEMPT (worst case: (1+retries)×)"),
        "  # hook: 10m",
        "  # probe: 5m",
        _entry("# retries: 0", "upgrade-phase retries (snapshot restores)"),
    ]
    return "\n".join(L) + "\n"


# -- the verb's flow -------------------------------------------------------


def run(flags: Namespace) -> Path:
    """Scaffold the manifest and write it; returns the written path.

    Raises :class:`InitError` for usage problems (existing file without
    ``--force``, a missing no-default answer) and lets
    :class:`manifest.ManifestValidationError` propagate for flag
    values the real validator rejects — the caller maps both to a
    one-line error and exit 2. Never touches LXD.
    """
    testing_dir = Path(flags.dir) if flags.dir else Path.cwd()
    path = (Path(flags.manifest) if flags.manifest
            else testing_dir / manifest.MANIFEST_NAME)
    if path.exists() and not flags.force:
        raise InitError(
            f"{path} already exists — pass --force to overwrite it"
        )
    interactive = sys.stdin.isatty()
    answers = resolve_fields(flags, yes=flags.yes, interactive=interactive)

    # Validate with the REAL validator; interactively, an error that
    # maps to a prompted field re-prompts that field (a bad custom
    # image, a non-absolute local dir). Everything else — a bad flag
    # value, the local Sources:From mismatch — propagates. A
    # re-prompted upgrader re-runs the conditional resolution, so the
    # document is always built from a complete field set.
    while True:
        doc = build_document({key: answer.value
                               for key, answer in answers.items()})
        try:
            manifest.validate_document(doc)
        except manifest.ManifestValidationError as exc:
            before = answers["upgrader"].value
            answers = _reprompt_or_raise(exc, answers,
                                         interactive=interactive)
            if answers["upgrader"].value != before:
                _refresh_conditional_fields(answers, flags,
                                            yes=flags.yes,
                                            interactive=interactive)
            continue
        break

    text = annotated_yaml(doc) if flags.annotated else lean_yaml(doc)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _reprompt_or_raise(
    exc: manifest.ManifestValidationError,
    answers: dict[str, _Answer],
    *,
    interactive: bool,
) -> dict[str, _Answer]:
    """Re-prompt the fields the errors map to, or raise for the caller.

    An issue is re-promptable only when its path maps to a field whose
    value came from a prompt (flag-supplied values are reported
    as-is) and its message does not describe the on-disk local
    checkout. Any non-repromptable issue makes the whole error fatal.
    """
    reprompt: list[tuple[_Field, str]] = []
    for issue in exc.errors:
        key = _PATH_TO_KEY.get(issue.path)
        if (
            key is None
            or answers[key].origin != "prompt"
            or any(marker in issue.message for marker in _FATAL_MARKERS)
        ):
            raise exc
        reprompt.append((_BY_KEY[key], str(issue)))
    if not interactive:
        raise exc
    for field, issue in reprompt:
        # the option set can depend on the upgrader (kind under
        # proposed must not offer devel) — the same adjustment the
        # initial resolution applies, reapplied per re-prompt.
        options = _options_for(field, answers["upgrader"].value)
        if options is not field.options:
            field = replace(field, options=options)
        answers[field.key] = _Answer(_prompt(field, note=issue), "prompt")
    return answers
