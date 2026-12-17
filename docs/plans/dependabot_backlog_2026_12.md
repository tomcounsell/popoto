# Plan: clear the Dependabot PR backlog with one lock-only change

Finding: `dependencies:tomcounsell/popoto:config:dependabot-pr-backlog`.

## Where things stand (observed 2026-12-16, GitHub main `3ccf0299`)

- **The cause has already been fixed.** `Tests` on main failed from 2026-11-09 until
  `a349c156` (test_5e, pytest-asyncio's loop-scope warning). It was green again at
  12:44 today. While it was red, no weekly group PR could pass. Dependabot closed and
  reopened the group every Monday (#843, #845, #857, #859, #862, #863, #864), and
  nothing landed.
  `3ccf0299` also fixed the failing root uv job (setuptools in a build dependency
  group).
- **#864 no longer exists.** Dependabot closed it at 13:02 today and opened **#865**
  in its place: the same group, rebuilt on `3ccf0299`. It touches only `uv.lock`, and
  its `lock-check` passes. #865 moves:
  voyageai 0.6.1, openai 3.66.0, mcp/mcp-types 2.3.0, psycopg-pool 3.3.4,
  pgvector 0.5.1, huggingface-hub 2.6.0 (+ hf-xet 1.8.2), pytest 9.2.0,
  pytest-asyncio 1.5.0, mypy 2.4.1 (+ librt, ast-serialize, mypy-extensions),
  ruff 0.17.6, setuptools 84.2.1. None is a major bump.
- **The single-package PRs are almost all superseded already.** Locked on main:

  | PR | Asks for | Main's lock |
  |---|---|---|
  | #844 black | 26.10.1 | 26.12.0 |
  | #847 fsspec | 2026.6.0 | 2026.9.0 |
  | #848 pyjwt | 2.15.0 | 2.15.1 |
  | #850 certifi | 2026.10.18 | 2026.11.20 |
  | #852 multidict | 6.9.1 | 6.9.1 |
  | #853 urllib3 | 2.8.0 | 2.8.0 |
  | #854 aiohttp | 3.14.4 | 3.14.5 |
  | #856 msgpack | 1.2.4 | 1.2.4 |
  | #860 opentelemetry-api | 1.45.2 | 1.45.2 |
  | #846 msgpack (examples) | 1.2.3 | 1.2.4 |
  | **#855 pygments** | **2.21.0** | **2.20.0** |

  Only #855 asks for something main doesn't already have.

## What will be built

One commit on the task branch (based on GitHub main `3ccf0299`) that changes
`uv.lock` and nothing else, plus the test-id fix in step 3:

1. From main's lock, pin-upgrade exactly #865's packages to #865's versions
   (`uv lock --upgrade-package voyageai==0.6.1 ...`; #865's head `456237af` fetched
   from GitHub to compare against) **except mypy and what it brings (librt,
   ast-serialize, mypy-extensions)**, plus `pygments==2.21.0`.
   mypy stays at 2.3.1 because that is the version `lint.yml` pins and
   `scripts/mypy_baseline.json` records. `mypy_ratchet.py` refuses to compare on a
   mismatch, so a lock on 2.4.1 would quietly lose a contributor their local type
   gate. Moving mypy means bumping that pin and the baseline together, which makes
   it a separate change and not lock-only.
2. Check that every package entry other than the four mypy ones and Pygments is
   identical to #865's lock.
3. A second commit, in `tests/test_auditable_extraction.py` only: explicit
   parametrize ids for `CANDIDATE_CORPUS`. pytest 9.2 replaces a long string's
   auto-generated id with `text0`, so five node ids changed name between 9.1 and
   9.2; the explicit ids reproduce the 9.1 names under both versions. It is needed
   for the bump, so the change is lock-only apart from this test.

The project lands lock-only fixes by merging the task branch. Once it is on main, #865
and #855 are superseded like the rest.

Not touched: `pyproject.toml`, floors, `src/`, CI, `.github/dependabot.yml`,
`examples/uv.lock`, CHANGELOG (lock-only changes get none).

## Out of scope

- **Closing the eleven superseded PRs** (#844, #846–#848, #850, #852–#856, #860)
  and #865 once this lands. This task has no effect that can close a PR or comment
  `@dependabot close`. The delivery will list them for whoever holds the repo.
  Dependabot left #852 and #860 open after their versions reached main on
  2026-12-09, so it should not be expected to close them itself.
- Any major bump. Any config change: the config is not the cause.

## Stakes

Low and reversible: only the developer lock changes, nothing published moves, and a
revert is one commit.

## Tests

1. `uv lock --check` under the local uv and under CI's `uvx uv@0.12.2`. The diff
   against `3ccf0299` is `uv.lock` plus step 3's test file, and the lock moves only
   the packages above plus Pygments.
2. lock-check.yml's own steps: `uv sync --locked --all-extras --no-extra benchmark`,
   then `python scripts/check_lock_imports.py`.
3. Beyond the import check, on the bumped packages most likely to break:
   - `openai` (17 minors, with a typed-API break note in 3.64): build
     `openai.OpenAI(api_key="x")` and confirm `client.embeddings.create` exists.
   - `huggingface-hub` 2.6 with the benchmark extra synced: `import
     sentence_transformers` succeeds.
   - `mcp` 2.3: `from mcp.server.mcpserver import MCPServer`, and the MCP server tests
     pass.
   - `voyageai` 0.6: `voyageai.Client` exists.
4. Dev tooling a contributor gets from the lock:
   - `black --check src/ tests/` (unchanged black).
   - `ruff check src/` under ruff 0.17.6. This is informational only: lint.yml pins
     ruff==0.16.2. It is no reason to drop ruff from the group.
   - `scripts/mypy_ratchet.py` against the lock's mypy 2.3.1.
5. Full `pytest` on Python 3.12, installed from the lock with the extras CI uses, on
   an isolated DB (`POPOTO_TEST_DB` set to a free DB). Compare any failure against a
   run on base `3ccf0299` in the same environment, since about 12 failures are
   pre-existing on this machine. Pay attention to `tests/test_pytest_plugin.py`
   (pytest 9.2 / pytest-asyncio 1.5).

If a package in the group breaks the suite and the fix isn't lock-only, take that
package out (leave it at main's version), note it, and land the rest.
