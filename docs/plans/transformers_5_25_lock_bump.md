# Bump transformers to 5.25.0 in uv.lock (GHSA-p9cj-vqc4-6qf6)

## Why
Dependabot alert GHSA-p9cj-vqc4-6qf6 (high): transformers `serve` model-pin
bypass allows arbitrary model loading and conditional code execution.
Affected `< 5.25.0`; first fixed 5.25.0. The root `uv.lock` pins 5.19.0
(reached via the `embeddings`/`benchmark` extras' sentence-transformers).
popoto never runs `transformers serve`, so real exposure is nil; the fix
clears the open alert and keeps the developer lock on a fixed version.

Dependabot cannot open this bump itself: it resolves under Python 3.10 and
5.25.0 requires 3.11. The lock already covers 3.11+ only
(`[tool.uv] environments`), so uv resolves it cleanly.

## What will be built
One commit, `uv.lock` only:

    uv lock --upgrade-package transformers==5.25.0

Measured on this branch (uv, 2026-12-23): transformers 5.19.0 -> 5.25.0,
adds `kernels` 0.19.3 and `tomlkit` 0.15.3 as new transitives, 190 packages
resolved, nothing else moves. Lowest fixing version, per project practice.

## Out of scope
- No `pyproject.toml` floor change (popoto is published; floors propagate).
- No src, CI, docs or CHANGELOG change (lock-only changes get no entry).
- No sentence-transformers or huggingface-hub move.
- Teaching Dependabot to resolve 3.11-only fixes: separate concern.

## Tests that show it works
1. `uv lock --check` and `uvx uv@0.12.2 lock --check` pass.
2. `git diff --stat` shows only `uv.lock`; the only version changes are the
   three above (grep `^[+-]version` in the diff).
3. `uv sync --locked --all-extras --no-extra benchmark` installs (the
   lock-check job's installability step) and
   `python scripts/check_lock_imports.py` passes.
4. Beyond the obvious: transformers is only reached through the benchmark/
   embeddings path, which the lock-check sync excludes. So also sync with
   `--extra embeddings --extra benchmark` on Python 3.11+, confirm
   `transformers.__version__ == "5.25.0"`, import `sentence_transformers`,
   and run `tests/embeddings/` (pass, not skip, for the cached-model tests
   where the model is available; name the Python version used).
5. `kernels` and `tomlkit` ship as wheels (no install-time scripts); check
   the lock entries list wheels.

## Landing
Branch `valor/80139910`, pull request, merge on green CI (project practice:
fixes by PR, lock-only, no critique).
