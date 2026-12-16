# Plan: Dependabot's root uv jobs stop failing on setuptools

## Problem (observed)

Every Dependabot run for the root `uv` project since 2026-12-07 errors on
setuptools, both the scheduled version-update job and the security-update job:

- run 49227324759 (2026-12-14, group refresh `uv-minor-patch`):
  `Updating setuptools from 84.1.0 to 84.2.1` → `Error processing setuptools
  (RuntimeError) No files have changed!` at
  `dependabot/uv/file_updater.rb:26`; the job is then marked failed.
- run 48205717943 (2026-12-09, security job): the same error while moving
  setuptools 81.0.0 → 84.2.1. Runs 48175157100 and 48006364859 (2026-12-08)
  fail on the same line.

Other packages in those jobs still update; setuptools never does, and every
run shows red, so a real failure on another package would be hidden.

## Cause (read in dependabot-core source, main as of 2026-12-16)

- `uv/file_parser/pyproject_files_parser.rb` gives a pyproject requirement the
  groups `[dep.requirement_type]`; setuptools appears in popoto's
  `pyproject.toml` only under `[build-system] requires = ["setuptools>=83", …]`
  (#678), so its only requirement carries the group `build-system`.
- `uv/file_parser.rb` adds the `uv.lock` packages with `requirements: []`;
  setuptools is in the lock as a transitive of torch (`benchmark` extra).
- `uv/file_updater/lock_file_updater.rb#fetch_updated_dependency_files`:
  `build_system_only_dependency?` is true when every requirement group is
  `build-system`, and then the lockfile is **skipped**. The only other file it
  could change is `pyproject.toml`, which `versioning-strategy: lockfile-only`
  never rewrites. Zero files → `No files have changed!`.

So the failure is the combination: setuptools declared only in
`[build-system]`, also locked, under lockfile-only. Without lockfile-only
Dependabot would raise the build floor; without the build-system entry it
would update the lock. Locally, `uv lock --upgrade-package
setuptools==84.2.1` resolves cleanly (84.1.0 → 84.2.1), so uv itself is fine.

## Fix

Declare setuptools a second time, in a PEP 735 dependency group, with the same
floor as the build-system entry:

```toml
[dependency-groups]
# Mirrors [build-system] requires so Dependabot's uv updater sees setuptools
# as more than a build-system-only dependency and updates it in uv.lock …
build = ["setuptools>=83"]
```

Dependabot then sees requirement groups `["build-system", "build"]`,
`build_system_only_dependency?` is false, and it runs `uv lock
--upgrade-package setuptools==<new>`, which changes the lock. Lockfile-only
still leaves both floors untouched.

Why this shape:

- `[dependency-groups]` never reaches wheel or sdist metadata (PEP 735), so
  `pip install popoto` and the published extras are unchanged; the floor
  doctrine for `[project.dependencies]` is not touched.
- Group named `build`, not `dev`: `uv sync`'s default group is `dev`, so the
  developer install and `lock-check.yml`'s `uv sync --locked --all-extras
  --no-extra benchmark` install exactly what they do today.
- Same floor `>=83` as `[build-system]` so the two declarations say one thing.
- Not `ignore: setuptools` in `dependabot.yml`: ignore conditions are sent to
  security jobs too (`"ignore-conditions"` is in the 2026-12-09 security job
  definition), and setuptools has had four advisories in this lock this year.
  Not dropping the `>=83` build floor: #678/#694 set it on purpose.
- `wheel` is also build-system-only but is not in `uv.lock`, so Dependabot
  finds nothing to update and does not error (14 Dec log: "Checking if wheel
  needs updating", then the job finishes). Left alone.

Trial in a scratch worktree (uv 0.12.2): the lock gains only
`[package.dev-dependencies] build = [setuptools]` and
`[package.metadata.requires-dev]`, still 188 packages, setuptools stays
84.1.0; `uv lock --upgrade-package setuptools==84.2.1` then updates it; `uv
build --sdist` succeeds.

## Changes

1. `pyproject.toml`: add the `[dependency-groups] build` table above, with a
   comment naming the Dependabot behaviour and this plan.
2. `uv.lock`: regenerate with the uv that wrote the current lock (it is at
   `revision = 5`; uv 0.12.2 rewrites it to 3, which is churn); the diff must
   be only the two group sections. Then `uvx uv@0.12.2 lock --check` must pass,
   as CI runs it.
3. `.github/dependabot.yml`: a comment beside `versioning-strategy:
   lockfile-only` naming the interaction and the `build` group. Editing this
   file also makes GitHub start a fresh Dependabot run after the merge, which
   confirms the fix before Monday.
4. `CLAUDE.md`, Dependency Updates: one short paragraph, after the
   `[build-system]` paragraphs, saying why the `build` group exists and that
   deleting it brings back the failure.
5. Test `tests/test_build_requires_locked.py` (documented invariant, no
   Redis): every `[build-system] requires` package that is also a package in
   `uv.lock` is declared in some `[dependency-groups]` group, with the same
   specifier. Cases: setuptools passes on the new tree; a fixture
   pyproject/lock pair with the group removed fails; one with a differing
   floor (`>=84` vs `>=83`) fails; `wheel` (build-system only, not locked)
   is exempt; group entries with extras or markers are matched by
   normalised name.

## Out of scope

- The `/examples` msgpack security job failures (2026-12-07/08): a different
  error (no `setuptools` line; examples is not lockfile-only). Named in the
  delivery, not fixed here.
- Main's red CI from pytest-asyncio (task ad94dc59d881) and the pile of open
  Dependabot PRs.
- Reporting the bug upstream to dependabot-core.

## Verification

- `uv lock --check` (local uv and `uvx uv@0.12.2`), `uv sync --locked
  --all-extras --no-extra benchmark` in a fresh venv, `python
  scripts/check_lock_imports.py`.
- `uv build` (sdist + wheel), `python scripts/check_sdist_contents.py
  dist/*.tar.gz`, and the wheel's `METADATA` has no new `Requires-Dist`.
- The new test, `tests/test_sdist_contents.py`, `black --check src/ tests/`.
- Not verifiable locally (no Docker, no Dependabot CLI): the Dependabot run
  itself. It is confirmed by the run GitHub starts after the merge (step 3)
  or the Monday 2026-12-21 run; next week's dependency review reads it.

## Stakes

A CI-config and dev-lock change with no effect on published metadata; fully
reversible by deleting one table.
