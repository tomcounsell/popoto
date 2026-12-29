# Round 3 follow-up: the reranker on full LongMemEval-S (2026-12-29)

Task 56f3fa01d066. Round 3 (#872, `f55bb0b4`) landed
`ContextAssembler(reranker=...)` / `popoto.recipes.reranker.CrossEncoderReranker`
on a LoCoMo full confirmation (81.4 -> 84.0). LongMemEval-S was only run on the
150-question subset (88.7 -> 88.7, multi-session +2.5), because the full check
did not fit the budget. This run is that check. No popoto code changes.

## Fixed for the run

- Model pair: `meta/muse-ember-1.1` as answer model and judge (`--models
  muse-ember-1.1`), as rounds 2 and 3. Noise floor: 2.0 points overall on LME
  (round 2's identical-run pair; per-category noise from the same pair).
- Harness flags as round 3's LME subset arms: `--dataset longmemeval-s --judged
  --judge-workers 8 --neighbours 1 --consolidate`, plus `--rerank
  --token-budget-from <baseline artifact>` on the rerank arm, so the reranker
  only changes which memories fill the same context size.
- Consolidation cache: the existing
  `~/.cache/popoto_benchmarks/consolidation/meta__muse-ember-1.1.jsonl` (7,948
  entries: LoCoMo plus the LME subset). Uncached sessions are consolidated once,
  into the same file; the rerank arm then runs entirely from cache.
- DB 15 only: `POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15` set
  before anything imports popoto. DB 0 key count checked before and after.
- Key: the Yudame team key from 1Password (`op item get
  qdraiiv6mogidg4bgsuj4xtgay --vault m-valor`), exported into the run's
  process environment only; never echoed, written to a file, or logged.

## Budget and cost estimate

Live balance is read from OpenRouter's credits endpoint before the first call
and before each category (2026-12-29 figure: credit 20.14, used 12.56, about
$7.58 left; Tom has added nothing). Spendable = live remaining - $0.50 margin.

Per-unit costs from committed artifacts:
- Answer + judge: round 3 LME subset rerank arm, `judge_usage.cost_usd`
  $0.084 for 150 questions = ~$0.0006 per question per arm; two arms over 500
  questions ~ $0.60.
- Consolidation: round 2 paid ~$12.2 for 23,443 LME sessions = ~$0.00052 per
  session. With ~15,500 sessions uncached, the remainder is ~$8.1.

Full run estimate ~$8.7 > ~$7.08 spendable, so the full set does not fit
unless the live balance is higher than the brief says. Therefore the run goes
**category by category, in order of Hindsight's lead**, each category's
baseline and rerank arm together:

1. multi-session (133; popoto 69.9 vs Hindsight 79.7 / 81.2 / 87.2)
2. temporal-reasoning (133; 82.7 vs 79.7 / 85.7 / 91.0)
3. knowledge-update (78; 93.6 vs 84.6 / 92.3 / 94.9)
4. single-session-preference (30; 83.3 vs 66.7 / 86.7 / 80.0)
5. single-session-user (70), 6. single-session-assistant (56) (popoto level or
   ahead).

Before each category: count its uncached sessions (dry count of cache misses
using the harness's own prompt builder and `CachedComplete` key, in a scratch
script under the workspace, not committed), estimate = misses x measured
per-session cost (round 2's figure until the first category gives a live one)
+ 2 x n x $0.0006. Start the category only if the estimate fits spendable
balance; otherwise stop and report what ran. If the live balance shows the full
set fits, run the six as one 500-question run per arm instead. Spend is
measured per call (`usage.cost`) and reconciled with the key's usage delta;
the consolidation pass's cost is reported separately from answer + judge.

Mid-run exhaustion (402s) makes that category's artifact unusable: it is not
scored or reported as a result, only as spend.

## Scoring and what lands

- Each category: baseline vs rerank on the same cache, paired difference with
  95% interval (`python -m tests.benchmarks.hill_climb compare`), context
  tokens per arm checked equal-or-lower.
- Overall: only if all six categories ran; otherwise a combined score over the
  categories run, labelled as such, never called the full-dataset score.
  Round 2's 84.8 is a different cache and is shown beside, not paired.
- Side-by-side table per category against Hindsight's self-reported figures
  (from the round-3 plan, their judge differs; marked self-reported).
- **Gain clears the noise** = paired interval clear of zero and gain > 2.0 on
  overall (full run only) or on multi-session (the target category named in
  round 3's plan before its subset run), with no category falling beyond its
  interval. Labelled popoto (a user turns the reranker on).
- Either way the branch carries result files and docs, no code. If it clears:
  docs say the reranker helps on LME and by how much. If not: docs say it did
  not help on LME (or which categories were not run and why). The kernel
  merges on green CI.

## Deliverables

- `tests/benchmarks/results/external/hill_climb_2026_12_round3/lme_full/`:
  per-category (or full) baseline and rerank artifacts, slimmed with
  `hill_climb slim` if over ~5 MB, plus the compare output.
- `docs/benchmarks.md`: replace the "LongMemEval-S was not re-run" paragraph in
  the round-3 section with the result table and spend.
- `docs/plans/memory_hill_climb_round3_2026_12.md`: a dated follow-up line
  under Outcome pointing at this plan.
- This plan's Outcome section: numbers, spend, departures.
- `.valor/done.md` and the chat text: score with and without the reranker,
  per category against Hindsight, spend, what was not run.

## Out of scope

Any popoto code change; the observations branch; the gpt-oss-120b or
LongMemEval official re-judge (optional only if <$0.05 is left over after the
last category, which it costs per arm); a re-run of the noise pair; spending
past the live balance; asking Tom for more money (it goes in the report as a
plain statement of what the rest would cost).

## Tests / checks

- No code, so no new unit tests. The docs tests still run:
  `pytest tests/test_docs_redis_url.py` and the benchmark docs/artifact tests
  (`pytest tests/benchmarks -q`) on DB 15, plus `black --check src/ tests/`.
- Run checks: each artifact has `n_errors == 0`, judge `cost_complete: true`,
  zero 402s, 133/133 (etc.) questions scored, rerank arm `token_budget_from`
  set and mean context tokens <= baseline's; DB 0 key count unchanged; `git
  grep` for the key prefix `sk-or-` over the diff returns nothing.
- Edge cases: a category whose estimate does not fit is not started (not
  partially run); a category with consolidation cache hits only (the subset's
  questions) costs answer + judge only; the docs numbers are read from the
  committed artifacts, not retyped from logs.
