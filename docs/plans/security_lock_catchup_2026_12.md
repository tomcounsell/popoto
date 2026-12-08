# Plan: security catch-up on the developer locks (2026-12)

## Goal

Close the open Dependabot alerts on `uv.lock` and `examples/uv.lock` that a fix
exists for, critical and high first, without changing what `pip install popoto`
resolves and without breaking the suite. Medium/low alerts close only where the
same package bump already covers them.

Stakes: lock-file-only change to the developer install path; published floors,
`requires-python` and `src/` are untouched, and one commit reverts it.

## Decision in force

Python 3.10 support stays (`requires-python = ">=3.10"` unchanged). Pillow 13.0.0
and filelock 4.2.1+ require Python 3.11, so the lock forks: 3.11+ gets the
fixed versions, the 3.10 split keeps Pillow 12.3.0 and filelock 4.1.0. Those
alerts stay open and dropping 3.10 is a separate item.

## What will be built

One commit on the task branch:

1. Root `uv.lock`, measured in a dry run on uv 0.13.13:

   ```
   uv lock --upgrade-package 'certifi>=2026.10.18' --upgrade-package 'pyjwt>=2.15.0' \
     --upgrade-package 'anyio>=4.14.2' --upgrade-package 'aiohttp>=3.14.4' \
     --upgrade-package 'msgpack>=1.2.3' --upgrade-package 'black>=26.10.1' \
     --upgrade-package 'urllib3>=2.8.0' --upgrade-package 'fsspec>=2026.6.0' \
     --upgrade-package pillow --upgrade-package filelock
   ```

   Dry-run result: certifi 2026.11.20, PyJWT 2.15.1, anyio 4.16.0, aiohttp
   3.14.5 (yarl 1.25.1 follows), msgpack 1.2.4, black 26.10.1/26.12.0 (split),
   urllib3 2.8.0, fsspec 2026.9.0; Pillow 13.0.0 and filelock 4.3.3 on 3.11+,
   12.3.0 and 4.1.0 on 3.10. The constrained form `pillow>=13.0.0` /
   `filelock>=4.3.0` is unsatisfiable while 3.10 is supported, so those two are
   upgraded unconstrained to get the fork.
2. `examples/uv.lock`: `uv lock --upgrade-package 'msgpack>=1.2.3'` in `examples/`.
3. Commit message names the packages and the 3.10 split; no other files change
   except this plan.

## Out of scope

- `pyproject.toml` (no floor raised, no `requires-python` change, no `[tool.uv]`
  table), `src/`, Dependabot config, CI workflows.
- Medium/low alerts on packages not otherwise bumped: opentelemetry-api
  (2 medium), multidict (1 medium), setuptools (1 medium, 1 low), Pygments (1 low).
- Dropping Python 3.10.

## Tests that show it works

Environment: Python 3.12, `uv sync --locked --all-extras --no-extra benchmark`
plus a `.[dev,embeddings,benchmark,mcp]` sync for the suite, Redis DB 15.

- `uv lock --check` passes at root and in `examples/`.
- `uv sync --locked --python 3.12 --all-extras --no-extra benchmark` and
  `python scripts/check_lock_imports.py` pass (what `lock-check.yml` runs).
- Installed versions match the list above (`uv pip show`), and the 3.10 split is
  confirmed in the lock (`resolution-markers` on pillow/filelock).
- Majors in the 3.11+ fork get a direct check, since an import smoke is green on
  both sides of a major: `PIL.Image.new(...).save(BytesIO, "PNG")` and
  `voyageai` import; `filelock.FileLock` acquire/release, and a
  `huggingface_hub.try_to_load_from_cache` / `sentence_transformers` encode run
  (`tests/embeddings` must show 0 skipped for the real-model tests).
- MCP path (only direct anyio user): `tests/test_integrations_mcp.py`.
- Full suite on DB 15 (`pytest`); any failure is compared against `main` in the
  same checkout before being called pre-existing.
- `examples/`: kitchen smoke test on DB 13 if the environment allows; otherwise
  `uv lock --check` and named as unrun.
- After merge: re-list open alerts and report which closed.

A major bump that breaks the suite is backed out of this commit and becomes its
own task.

## Leftovers for the weekly review

- Pillow: 5 critical, ~20 high, medium (3.10 split; closes when 3.10 is dropped).
- filelock: 1 high plus mediums/lows needing 4.2.1+/4.3.0 (same cause).
- PyJWT GHSA-gvp8-978c-rx2q: no upstream fix; out of the affected range after the
  bump, so expected to close.
- Medium/low listed under Out of scope.

## Loops

Critique 0, review 0: lock-only, reversible by one revert, and the suite plus
the lock check are the evidence.
