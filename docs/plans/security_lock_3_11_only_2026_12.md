# Plan: close the remaining critical Pillow alerts by locking for Python 3.11+ only

Follow-up to `docs/plans/security_lock_catchup_2026_12.md` (merged as b89b8f9).

## Where things stand (observed 2026-12-09)

104 Dependabot alerts are open, all in the root `uv.lock`:

- **5 critical, all Pillow** (#91, #100, #117, #123, #135), plus 24 high and 14 medium
  Pillow alerts. Every one is fixed in Pillow 13.0.0, which needs Python 3.11. The lock
  already holds 13.0.0 for 3.11+; the alerts stay open only because the
  `python_full_version < '3.11'` fork still pins Pillow 12.3.0.
- **filelock**: 1 high (#136), 16 medium and 27 low. Fixed at 4.3.0; the lock has 4.3.3
  for 3.11+ and 4.1.0 on the 3.10 fork (4.3.x needs 3.11).
- **Out of this scope** (medium/low, no shared bump): multidict #80 (fix 6.9.1),
  opentelemetry-api #131/#151 (1.45.2), setuptools #51/#133 (84.1.0), Pygments #13
  (2.20.0).

None of the five critical CVEs is in CISA's Known Exploited Vulnerabilities catalog
(checked against the KEV feed on 2026-12-09).

The decision in force: **popoto keeps Python 3.10 support.** That decision is about
what `pip install popoto` accepts (`requires-python = ">=3.10"`), and this plan does
not touch it.

## What will be built

Restrict the **developer lock** to Python 3.11+, leaving the published metadata alone:

```toml
[tool.uv]
environments = ["python_full_version >= '3.11' and sys_platform != 'emscripten'"]
```

then `uv lock`. `[tool.uv]` is read by uv only; it never reaches the wheel or sdist
metadata, so consumers on 3.10 install popoto exactly as before. What changes is that
`uv sync` from the repo's lock no longer supports a 3.10 interpreter. A contributor on
3.10 still has `pip install -e .[dev]` from floors, which is what `tests.yml` and
`lint.yml` already do. CI runs only 3.12.

`sys_platform != 'emscripten'` is needed: with a bare `>= '3.11'` marker uv refuses the
resolve because psycopg-binary has no emscripten wheels (observed in a dry run). No one
develops popoto under emscripten.

A dry run drops the whole 3.10 fork: Pillow becomes 13.0.0 only, filelock 4.3.3 only,
and the 3.10-only copies of numpy, pandas, scipy, scikit-learn, networkx, rpds-py, black,
tomli, exceptiongroup and backports-asyncio-runner go away.

**Churn to cut.** The same dry run also split torch into 2.13.0 and 2.15.0 (with
triton, cuda-toolkit and the nvidia-* wheels). That is not needed for any alert. The
builder finds which marker gets 2.15.0 and holds it at 2.13.0 if uv allows it without a
new pin in `pyproject.toml` (e.g. by re-locking from the current lock so preferences
hold). If it cannot be held without adding a constraint, keep the split only when the
3.12 macOS/Linux resolution stays on torch 2.13.0, and name the split in the delivery.

**Docs.** One short paragraph in `CLAUDE.md` under "Dependency Updates": the root lock
covers Python 3.11+ (and not emscripten) because Pillow's and filelock's fixed releases
need 3.11; published support stays `>=3.10`; 3.10 contributors install from floors; and
dropping the `environments` line returns 3.10 to the lock (with the vulnerable Pillow).

## Out of scope

- `requires-python`, any `[project]` floor, `src/`, CI workflows, `.github/dependabot.yml`.
- `examples/uv.lock` (no open alerts).
- The medium/low alerts in multidict, opentelemetry-api, setuptools and Pygments. They go
  to the weekly review list with their fixed versions.
- Dropping 3.10 from the published package. It stays a separate question for Tom.

## Stakes

Developer-lock only and reversible with one revert; a mistake costs contributors a
broken `uv sync`, never a consumer install.

## Tests that show it works

1. `uv lock --check` passes at the root and in `examples/`.
2. `uv sync --locked --python 3.12 --all-extras --no-extra benchmark` then
   `scripts/check_lock_imports.py` pass (the `lock-check.yml` steps).
3. The lock contains no `pillow` below 13.0.0 and no `filelock` below 4.3.0, and no
   `python_full_version < '3.11'` marker remains.
4. A diff of the locked versions shows that, apart from removing the 3.10 fork, every
   package the 3.12 macOS/Linux environment installs keeps its version (compare
   `uv export --python 3.12` before and after). This is what shows the change does
   nothing beyond the fix.
5. `uv sync` under a 3.10 interpreter fails with uv's unsupported-environment message
   (the boundary we chose); `pip install -e .` under 3.10 still installs and
   `import popoto` works (published support unchanged).
6. `python -m build --sdist --wheel`: wheel `Requires-Python` is still `>=3.10`.
7. Full suite on 3.12 against DB 15, compared with base b89b8f9 for any failure.
8. `black --check src/ tests/` and `scripts/mypy_ratchet.py --strict-env` with the
   locked environment, to show the black and numpy/pandas consolidation changes nothing.

After merge, the session confirms on GitHub that the Pillow and filelock alerts closed;
expected: 97 close (5 critical, 25 high, 30 medium, 27 low), leaving the 7 alerts
listed as out of scope (4 medium, 3 low; no critical or high).
