# Pin workflow actions to commit SHAs (Dec 2026)

## Problem

Every `uses:` in `.github/workflows/*.yml` is a moving ref: `actions/checkout@v7`,
`actions/setup-python@v7`, `astral-sh/setup-uv@v7`, and in `release.yml`'s publish
job, which holds PyPI publish rights, `pypa/gh-action-pypi-publish@release/v1`, a
branch. Whoever controls those refs controls what runs in our CI, and in the release
job what gets published to PyPI. `.github/dependabot.yml` already notes that
Dependabot does not track a branch ref, so the publish action is the one action
nothing version-checks.

## Fix

Replace each ref with the full commit SHA its ref resolves to **today**, plus a
version comment Dependabot reads and rewrites:

| Action | Current ref | SHA (resolved 2026-12-16) | Comment |
|---|---|---|---|
| actions/checkout | `v7` | `3d3c42e5aac5ba805825da76410c181273ba90b1` | `# v7.0.1` |
| actions/setup-python | `v7` | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` | `# v7.1.0` |
| astral-sh/setup-uv | `v7` | `37802adc94f370d6bfd71619e3f0bf239e1f3b78` | `# v7.6.0` |
| pypa/gh-action-pypi-publish | `release/v1` | `7245906fb61fa33a13554f9d5fb856fe61758086` | `# v1.14.3` |

Each SHA is the commit the current moving ref points at, so CI runs exactly the code
it runs now; the change moves no versions. The builder re-resolves all four before
committing (`gh api repos/<owner>/<repo>/commits/<ref> --jq .sha` for both the moving
ref and the version tag must agree) and uses the fresh values if a ref has moved.

Files: `deploy-docs.yml`, `examples.yml`, `guard-main-push.yml`, `hermes-contract.yml`,
`lint.yml`, `lock-check.yml`, `release.yml`, `tests.yml` (27 `uses:` lines). Form:
`uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1`, keeping
any existing `with:`/`name:` lines untouched.

Also update the stale comment on the `github-actions` entry in `.github/dependabot.yml`
(it still names checkout@v4/setup-python@v5/setup-uv@v5 and says the publish action
"stays uncovered until it is repinned") to say actions are pinned by SHA with a
version comment, which Dependabot bumps, and that new `uses:` lines should follow
the same form. Add one sentence to CLAUDE.md's Dependency Updates paragraph saying
the same.

## Out of scope

- Moving any action to a newer major. setup-uv's latest is v10; that bump arrives as
  Dependabot's own ungrouped major PR once the pin is in, and is judged there.
- A test or lint that fails on an unpinned `uses:`. That would be a new gate, and no
  incident has come from an unpinned line being added; it needs Tom's grant.
- Repository settings (e.g. "require actions pinned to SHA"), the PyPI trusted
  publisher config, and the release itself.

## Stakes

A wrong SHA breaks CI loudly (or the next release's publish step), while leaving the
refs moving lets a compromised upstream branch run in the job that publishes popoto.

## Verification

1. `grep -rn 'uses:' .github/workflows` — every line is `@<40 hex> # vX.Y.Z`; none
   left on a tag or branch.
2. For each SHA: `gh api repos/<repo>/commits/<sha>` resolves, and equals the SHA of
   both the old moving ref and the commented tag (shows no behaviour change).
3. Every workflow still parses: `python -c "import yaml,sys; [yaml.safe_load(open(f)) for f in sys.argv[1:]]" .github/workflows/*.yml`,
   and `.github/dependabot.yml` too.
4. Existing tests that read workflow files still pass:
   `pytest tests/test_ci_workflow_redis_url.py tests/test_sdist_contents.py` (and any
   other test that greps `.github/workflows`, found with `grep -rl workflows tests/*.py`).
5. Not verifiable here: the release publish step runs only on a release; item 2's
   SHA equality is the evidence it runs the same code as before. CI on the merged
   commit is checked after landing.

## Landing

Non-docs change, so not a direct push to main (CLAUDE.md); it lands by the task
branch merge, as the December lock fixes did. No CHANGELOG entry (CI-only, not
user-facing).
