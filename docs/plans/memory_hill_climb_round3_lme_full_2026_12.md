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

The budget is the account balance, so every estimate uses the **key usage
delta**, which runs above the per-call `usage.cost` sum in every committed
artifact (LME subset base 0.311 vs 0.355, LME subset rerank 0.084 vs 0.377,
LoCoMo full rerank 0.508 vs 1.250, round-2 LME full 8.86 vs 9.63).

Per-unit costs (key-delta basis):
- Answer + judge: $0.0025 per question per arm (LME subset rerank arm,
  $0.377 / 150, the highest LME figure). Two arms x 500 = ~$2.5.
- Consolidation: round 2's key delta gives ~$0.00055 per LME session. Uncached
  sessions: ~16,400 (round 3's outcome; round 2's run had 23,854 LME threads,
  ~7,100 cached from the subset) = ~$9.0.

**Full run estimate: ~$11.5 against $7.58 left. It does not fit.** About $5
of work can run; that buys roughly one to two categories, starting with
multi-session.

Gate, before each category:
- Read the live balance from OpenRouter's credits endpoint (`limit_remaining`
  on the key and account credits minus usage; the lower wins), after waiting
  for usage to settle: two reads 5 minutes apart that agree, after the
  previous category's last call.
- Dry count that category's uncached sessions (cache misses computed with the
  harness's own consolidation prompt builder and `CachedComplete` key, in a
  scratch script under the workspace, not committed).
- Estimate = misses x per-session cost + 2 x n x $0.0025, the per-session
  cost replaced by the live key-delta figure once the first category gives
  one.
- Margin = max($1.00, 15% of the estimate). Start the category only if
  estimate + margin <= live remaining. The harness has no mid-category stop,
  so a category is never started on a guess that it might fit; round 3 once
  ran an account $0.13 negative.
- If the live balance shows the full set fits with that margin, run all six
  as one 500-question run per arm instead.

Order, by Hindsight's lead:
1. multi-session (133; popoto 69.9 vs Hindsight 79.7 / 81.2 / 87.2)
2. temporal-reasoning (133; 82.7 vs 79.7 / 85.7 / 91.0)
3. knowledge-update (78; 93.6 vs 84.6 / 92.3 / 94.9)
4. single-session-preference (30; 83.3 vs 66.7 / 86.7 / 80.0)
5. single-session-user (70), 6. single-session-assistant (56).

Mid-run exhaustion (any 402) makes that category's artifacts unusable: not
scored or reported as a result, only as spend.

## Mechanism

Per category, values as in the dataset metadata (`multi-session`,
`temporal-reasoning`, `knowledge-update`, `single-session-preference`,
`single-session-user`, `single-session-assistant`):

```bash
POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15 \
  python -m tests.benchmarks.run_external --dataset longmemeval-s --judged \
  --judge-workers 8 --neighbours 1 --models muse-ember-1.1 --consolidate \
  --question-type multi-session --output <dir>/base_multi-session
# then the rerank arm, budget from that category's own baseline:
  ... --question-type multi-session --rerank \
  --token-budget-from <dir>/base_multi-session/<artifact>.json \
  --output <dir>/rerank_multi-session
python -m tests.benchmarks.hill_climb compare BASE.json RERANK.json
```

The baseline consolidates the category's uncached sessions into the shared
cache; the rerank arm then hits the cache for every session.

Combining: if more than one category runs, a scratch script merges the
`questions` rows of each arm's category artifacts into one artifact per arm
(`compare` reads only `questions`, keyed by `item_id`), and `hill_climb compare`
runs once on the merged pair, giving per-category and combined paired
results. That merged pair is the full-dataset score with and without the
reranker only when all six categories ran; otherwise it is a combined score
over the named categories. Round 2's 84.8 is a different cache: shown beside,
never paired.

## Scoring and what lands

- Each category: paired difference with its 95% interval; rerank context
  tokens equal or below the baseline's.
- **A category's gain counts** when its paired 95% interval excludes zero.
  The 2.0-point noise floor was measured on overall (150-question subset) and
  applies to overall only; it is not applied to a category.
- **The reranker helps on LME** when multi-session (the target named in round
  3's plan before its subset run) gains with its interval clear of zero, or,
  if all six ran, overall gains beyond both its interval and 2.0; and no
  category or overall falls with its interval clear of zero.
- Side-by-side table per category against Hindsight's self-reported figures
  (their judge differs; marked self-reported).
- Either way the branch carries result files and docs, no code. If it helps,
  the docs say so and by how much (labelled popoto: a user turns the reranker
  on); if not, they say it did not help on LME. Categories not run are named
  with what they would cost. The kernel merges on green CI.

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
- Run checks: the balance gate figures (estimate, margin, live remaining) are
  recorded in the Outcome for each category started or skipped; each artifact has `n_errors == 0`, judge `cost_complete: true`,
  zero 402s, 133/133 (etc.) questions scored, rerank arm `token_budget_from`
  set and mean context tokens <= baseline's; DB 0 key count unchanged; `git
  grep` for the key prefix `sk-or-` over the diff returns nothing.
- Edge cases: a category whose estimate does not fit is not started (not
  partially run); a category with consolidation cache hits only (the subset's
  questions) costs answer + judge only; the docs numbers are read from the
  committed artifacts, not retyped from logs.

## Outcome (2026-12-29)

**The reranker helps on full LongMemEval-S: 84.6 -> 89.2, +4.6 [+2.2, +7.0]**
(500/500 scored, both arms on the same regenerated facts; rerank arm capped at
the baseline's per-question tokens; mean context 8,966 -> 7,519). Multi-session
67.7 -> 75.9, +8.3 [+2.4, +14.2]. Per category and against Hindsight:
`docs/benchmarks.md`, round 3. Compare output:
`tests/benchmarks/results/external/hill_climb_2026_12_round3/lme_full/compare_baseline_vs_rerank.txt`.
Fresh baseline vs round 2's 84.8: -0.2 [-1.7, +1.3].

Gate record (account remaining = total_credits - total_usage):

| Category | uncached sessions (dry count) | estimate + margin | remaining at start | started |
|---|---:|---:|---:|---|
| multi-session | 4,362 | $3.07 + $1.00 | $7.58 (then $7.20 on restart) | yes |
| temporal-reasoning | 4,379 | $2.36 + $1.00 | $5.19 (two reads 5 min apart) | yes |
| remaining four, one run per arm | 7,765 (15 shared with temporal) | ~$4.1 + $1.00 | $27.82 | yes |

Departures:
- The first multi-session baseline was killed at question 20 when the build
  turn ended (a background process does not outlive the turn); its 698 paid
  consolidations stayed in the cache. Every later arm ran inside the turn.
- The account's credit rose from $20.14 to $45.14 between the temporal
  baseline and its rerank arm (not added by this task), so the last four
  categories fitted and ran as one 234-question run per arm instead of four.
- Usage rose $0.011 in a 5-minute window with no run of ours going: someone
  else used the team key, so `key_usage_delta_usd` per artifact includes some
  outside use. Per-session cost from the measured figures: ~$0.0005.
- Drift check against the round-3 subset baseline: 40/40, 40/40 and 69/70
  shared questions kept their labels.
- Three of 23,854 threads failed consolidation (unparseable cached reply), the
  same in both arms.

Spend: account usage 12.562 -> 21.516, **$8.95**: about $8.3 consolidation,
$0.6 answers and judging over both arms. Per-call sums: $0.37 (interrupted) +
$8.28 (baseline arms) + $0.29 (rerank arms).
