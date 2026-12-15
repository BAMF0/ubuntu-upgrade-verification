# Releasing

## Version source

The version lives in one place: `__version__` in
`src/upgrade_verify/__init__.py`. `pyproject.toml` reads it at build time via
`[tool.setuptools.dynamic]` (`version = {attr = "upgrade_verify.__version__"}`);
there is no second copy to keep in sync. `tests/test_docs.py` fails if a static
`[project].version` is reintroduced.

## Choosing the next version

The bump follows the Conventional Commits the repository already writes:

- a `fix:` commit bumps the **patch**;
- a `feat:` commit bumps the **minor**;
- a breaking change (`!` in the type or a `BREAKING CHANGE:` footer) bumps the
  **major**;
- other types (`docs:`, `chore:`, `test:`, …) alone do not force a release —
  wait for the next `fix` or `feat`.

## Release steps

1. Set the new version in `src/upgrade_verify/__init__.py`.
2. In `CHANGELOG.md`, retitle the existing `## Unreleased` heading to
   `## X.Y.Z — YYYY-MM-DD` first, then add a fresh empty `## Unreleased`
   section above it.
3. Commit as `chore(release): X.Y.Z`.
4. Tag the commit with a signed tag: `git tag -s vX.Y.Z -m "X.Y.Z"`.
5. Push with `git push --follow-tags` (pushes the branch and the tag).
6. Build the sdist and wheel: `uv build` (writes both into `dist/`).
7. Publish the release on GitHub: create a GitHub Release for the `vX.Y.Z`
   tag with the changelog entry for `X.Y.Z` as the release notes and the
   `dist/` sdist and wheel attached as its artifacts (with the GitHub CLI:
   `gh release create vX.Y.Z dist/*`, pasting the changelog entry into the
   notes editor).

Commits are GPG-signed (`commit.gpgsign` is enabled), and the release tag is
signed with the same key, so the signing key must be unlocked before step 3 —
both `git commit` (step 3) and `git tag -s` (step 4) fail with a signing
error otherwise.

## Retro-tagging a released commit

A version that shipped without a tag can be tagged afterwards:

```
git tag -s vX.Y.Z <commit> -m "X.Y.Z" && git push origin vX.Y.Z
```

The changelog entry for that version names its release date; `git log` around
that date finds the commit that shipped.
