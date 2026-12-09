# Plan: close the last four medium alerts in the developer lock

Follow-up to `docs/plans/security_lock_catchup_2026_12.md` and
`docs/plans/security_lock_3_11_only_2026_12.md`, which parked these as out of scope.

## Where things stand (observed 2026-12-09)

After the two lock changes on main, the weekly dependency review counts 6 open
alerts, all in the root `uv.lock`, none on CISA's KEV list, none reachable from a
plain `pip install popoto`:

| Package | Locked | Fixed in | Alerts | Pulled in by |
|---|---|---|---|---|
| multidict | 6.7.1 | 6.9.1 | GHSA (medium) | aiohttp/yarl via `voyage` extra |
| opentelemetry-api | 1.44.0 | 1.45.2 | 2 medium | mcp via `mcp` extra |
| setuptools | 81.0.0 | 84.1.0 | 1 medium, 1 low | torch via `benchmark` extra |
| Pygments | 2.19.2 | 2.20.0 | 1 low | dev tooling |

The keys: GHSA-54p9-h82j-f925, GHSA-xcq7-p3pf-p88h, GHSA-mf5v-w3w3-f6cg,
GHSA-h35f-9h28-mq5c (the four mediums); the two lows close with the same change.
`examples/uv.lock` already holds Pygments 2.21.0 and none of the other three.

## What will be built

One lock-only change, pinned to the lowest fixing versions:

```
uv lock --upgrade-package multidict==6.9.1 \
        --upgrade-package opentelemetry-api==1.45.2 \
        --upgrade-package setuptools==84.1.0 \
        --upgrade-package pygments==2.20.0
```

A dry run on 2026-12-09 resolved 188 packages and moved exactly these four, nothing
else. Pinning matters: an unpinned multidict upgrade takes it to 7.x, a major.

Not touched: `pyproject.toml` (floors, `[build-system]`'s `setuptools>=83`,
`requires-python`, `[tool.uv] environments`), `src/`, CI, `examples/uv.lock`.

## Out of scope

- multidict 7.x or any other major bump.
- Raising any runtime floor (popoto is published; floors propagate downstream).
- Any CI, check or workflow change.

## Tests

1. `uv lock --check` passes; `git diff --stat` shows only `uv.lock`, and the diff
   moves only the four packages above.
2. `uv sync --locked --all-extras --no-extra benchmark` then
   `python scripts/check_lock_imports.py` (the lock-check.yml steps).
3. Beyond import: aiohttp + yarl build a `URL` and `CIMultiDict` round-trips
   (multidict is a C-extension minor bump); `from mcp.server.fastmcp import FastMCP`
   and `opentelemetry.trace.get_tracer("x")` work; the MCP server tests pass.
4. setuptools 81 -> 84 crosses the `pkg_resources` removal window. Nothing in
   `src/ tests/ scripts/ examples/` imports `pkg_resources` (grep, 2026-12-09); with
   the benchmark extra synced, `import torch` and `import sentence_transformers`
   still succeed, and `python -m build --sdist` still builds.
5. Full `pytest` on Python 3.12 (`.[dev,embeddings,benchmark,mcp]`), compared with
   base 078359b5 for any failure, since four failures are known pre-existing there.
6. `black --check src/ tests/` under the locked black (Pygments rides with tooling).

If any step fails on one package, drop that package from the change and report it
rather than widen the bump.

## Landing

Lock-only, so it lands by the kernel merging the task branch, as the two earlier
lock changes did; CLAUDE.md forbids direct pushes to main except docs. After the
merge, confirm on GitHub that the six alerts closed.

## Rounds

Critique 0, review 0: lock-only, one revert undoes it, and the standing call for
lock-only changes is no extra rounds.
