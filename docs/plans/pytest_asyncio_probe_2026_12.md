# Plan: keep test_5e's warning filter off pytest-asyncio's deprecation (Dec 2026)

## Problem

`tests/test_pytest_plugin.py::TestIsolationWarning::test_5e_warning_error_filter_does_not_break_the_redis_op`
has failed on every `tests.yml` run on main since 2026-11-09, in both the
Redis and Valkey jobs (last seen: run 48325436537, `1 failed, 5117 passed`).
It also fails on every open Dependabot PR, so none of them can go green.

Cause (observed, reproduced locally): CI installs from floors
(`pytest-asyncio>=0.21.0`) and now resolves pytest-asyncio 1.5.0. Since
1.4.1 its own `pytest_configure` emits a `PytestDeprecationWarning` when
`asyncio_default_fixture_loop_scope` is unset. That class subclasses
`UserWarning`, so the probe subprocess's `-W error::UserWarning` raises it
inside `pytest_configure` and pytest dies with INTERNALERROR before the
probe's popoto code runs. The test's subject (popoto's isolation advisory
must not break a Redis op under an error filter) is never reached.

The probe runs in `tmp_path` with no ini file (it asserts
`popoto_test_db == ""`), so setting the option in the repo's
`pyproject.toml` would not reach it. `-o asyncio_default_fixture_loop_scope=...`
would, but where pytest-asyncio is absent it turns into an unknown-option
`PytestConfigWarning`, also a `UserWarning`, and fails the same way.

## Change

One edit, in the probe's argv in `test_5e` only: add `"-p", "no:asyncio"`
before `"-W", "error::UserWarning"`, with a short comment saying why (the
probe is synchronous; pytest-asyncio >= 1.4.1 warns from its own configure
hook; the filter stays aimed at popoto's advisory). `-p no:<name>` is a no-op
when the plugin is not installed, so it works with every pytest-asyncio
version and without it.

No change to `src/`, `pyproject.toml`, `uv.lock`, CI workflows or CHANGELOG
(test-only fix). No new check, gate or guard: this repairs an existing test.

## Out of scope

- Setting `asyncio_default_fixture_loop_scope` for the main suite (the same
  deprecation prints at the top of every CI run, harmlessly). Choosing a
  scope can change how session-scoped async fixtures run; it is its own
  decision, not this fix.
- Merging or rebasing the Dependabot PRs; they go green on their own once
  main carries this.

## Tests

Verified during planning, by applying the edit and reverting it:

- `tests/test_pytest_plugin.py` in full (43 tests) under pytest 9.2.0 +
  pytest-asyncio 1.5.0 (CI's resolved versions): fails before (reproduced
  the INTERNALERROR), passes after.
- Same file under the repo `.venv` (pytest 9.1.1, pytest-asyncio 1.4.0):
  43 passed.
- `test_5e` with pytest-asyncio uninstalled: passes (the `-p no:` flag is
  safe when the plugin is absent).
- `black --check tests/test_pytest_plugin.py`: clean.

The builder reruns these three, plus the full suite on an isolated DB
(`POPOTO_TEST_DB=15`), separating the known pre-existing failures.

## Landing

Test-only, non-docs change: lands from the task branch (CLAUDE.md forbids
pushing non-docs changes straight to main), as the earlier lock fixes did.

Stakes: a one-line test-argument change, fully reversible, touching no
library code.
