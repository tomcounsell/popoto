# Plan: memory hill climb, round 3 (against Hindsight's strengths), 2026-12

Task ccff9a68e9cc. Tom, popoto chat, 2026-12-20 07:48 UTC, on the round-2 result:
"Next hill climb should be against the strengths of Hindsight, a competing popular
memory tool". Standing green light (2026-12-18): cheapest models on OpenRouter, the
Claude subscription or local; Muse models for open-source work. Reading in force
(set when the task was started): Hindsight's strengths are the question categories
where its published scores beat popoto's, not its feature list.

The SOTA gap report's plan is at commit `494052f0` (not on main) and its
findings went to the chat as a PDF on 2026-12-18; this plan does not rely on it.
Earlier rounds: `docs/plans/memory_hill_climb_2026_12.md` (PR #869),
`docs/plans/memory_hill_climb_round2_2026_12.md` (PR #870, its Outcome section).
The repository is public: nothing here names anyone beyond Tom, Valor and Yudame.

## Hindsight's published scores (all self-reported)

Sources, read 2026-12-20:

- [H1] "Hindsight is 20/20", arXiv:2512.12818v1, 14 Dec 2025, Tables 3 and 4
  (https://arxiv.org/abs/2512.12818). Same numbers in the ACL 2026 demo paper
  (https://aclanthology.org/2026.acl-demo.27.pdf), July 2026.
- [H2] Agent Memory Benchmark leaderboard, https://benchmarks.hindsight.ai/benchmarks,
  undated (footer 2026): Gemini 3.1 Pro answers, Gemini 2.5 Flash-Lite judge.
  Overall only: LongMemEval-S 94.6, LoCoMo 92.0, plus PersonaMem 32K 86.6,
  LifeBench 71.5, BEAM (100K 73.4 / 1M 73.9 / 10M 64.1; blog 2026-04-02),
  PrecisionMemBench 85.7 and retrieval/coding benchmarks with no popoto analogue.
  No per-category split, so it is reported, not compared.

In [H1], Hindsight runs three configurations: OSS-20B (the whole stack and the
answers on gpt-oss-20b), OSS-120B (gpt-oss-120b) and Gemini-3 (gpt-oss-120b
memory, Gemini 3 Pro answers). Judge: gpt-oss-120b, temperature 0; judge prompt
not stated in the paper. No ablations per mechanism are published.

Mechanisms [H1] credits: four memory networks (world facts, experiences,
opinions, **observations = entity summaries synthesised from facts**); retrieval
"TEMPR": four parallel channels (semantic, BM25, graph spreading activation,
temporal filter) fused by reciprocal rank fusion (k=60), then a **cross-encoder
rerank** (ms-marco-MiniLM-L-6-v2); entity resolution and links at write time;
a reflect stage. The ACL paper credits the structured memory, not the reranker,
for most of the lift, qualitatively.

## Side by side (before): popoto round-2 final vs Hindsight [H1]

popoto: round-2 final, `meta/muse-ember-1.1` answers and judge, Mem0 judge prompt
(`tests/benchmarks/results/external/hill_climb_2026_12_round2/*_1_consolidation.json`).
The judges differ (ours: Muse Ember on the Mem0 prompt; theirs: gpt-oss-120b) and
so do the answer models; Muse Ember is a small model, so OSS-20B is the closest
in class and OSS-120B the realistic target. Step 0b adds popoto re-judged by
gpt-oss-120b to narrow the judge difference.

**LongMemEval-S** (500 questions):

| Category | n | popoto | H OSS-20B | H OSS-120B | H Gemini-3 |
|---|---:|---:|---:|---:|---:|
| single-session-user | 70 | 95.7 | 95.7 | 100.0 | 97.1 |
| single-session-assistant | 56 | **100.0** | 94.6 | 98.2 | 96.4 |
| single-session-preference | 30 | 83.3 | 66.7 | 86.7 | 80.0 |
| knowledge-update | 78 | 93.6 | 84.6 | 92.3 | 94.9 |
| temporal-reasoning | 133 | 82.7 | 79.7 | 85.7 | 91.0 |
| multi-session | 133 | 69.9 | **79.7** | **81.2** | **87.2** |
| overall | 500 | 84.8 | 83.6 | 89.0 | 91.4 |

**LoCoMo** (1,540 questions, category 5 excluded on our side; [H1] does not say).
[H1] labels the categories by name only. Its names map onto locomo10's numbers as
1 = "single-hop", 2 = temporal, 3 = "multi-hop", 4 = "open domain": with our
category sizes (282 / 321 / 96 / 841) that mapping reproduces all three of its
overall figures exactly (83.18, 85.67, 89.61), and no other does. Our harness
help text uses the original LoCoMo names (1 = multi-hop, 3 = open-domain,
4 = single-hop); the table gives both.

| locomo10 cat (orig. name / [H1] name) | n | popoto | H OSS-20B | H OSS-120B | H Gemini-3 |
|---|---:|---:|---:|---:|---:|
| 1 multi-hop / "single-hop" | 282 | 69.1 | **74.1** | **76.8** | **86.2** |
| 2 temporal / temporal | 321 | **81.9** | 76.3 | 79.4 | 83.8 |
| 3 open-domain / "multi-hop" | 96 | 54.2 | **64.6** | **62.5** | **70.8** |
| 4 single-hop / "open domain" | 841 | 89.1 | **91.0** | **93.7** | **95.1** |
| overall | 1540 | 81.8 | 83.2 | 85.7 | 89.6 |

**Where Hindsight leads** (beyond category sampling noise against at least
OSS-20B): LongMemEval multi-session (+10 to +17), LoCoMo cat 1 (cross-session
list questions, +5 to +17), cat 3 (inference about a person, +8 to +17, n=96 so
noisy), cat 4 (+2 to +6, n=841). LongMemEval temporal is level with OSS-20B and
within noise of OSS-120B; preference and knowledge-update are level; popoto
leads on single-session-assistant and LoCoMo temporal.

**Diagnosis from the round-2 artifacts** (no model spend). Wrong answers by
`metadata.evidence_coverage`, the share of all gold units anywhere in the
retrieved budget (`run_external.py:409-416`), before fact-to-source substitution
and neighbour expansion:

| | wrong | all gold retrieved | some | none |
|---|---:|---:|---:|---:|
| LoCoMo cat 1 | 87 | 5 | 44 | 38 |
| LoCoMo cat 3 | 44 | 8 | 14 | 22 |
| LoCoMo cat 4 | 92 | 45 | 7 | 40 |
| LME multi-session | 40 | 16 | 21 | 3 |
| LME temporal | 23 | 6 | 11 | 6 |

So every Hindsight-led category is mostly a **retrieval coverage** loss: the
budget is missing at least one needed unit in 82 of 87 LoCoMo cat-1 misses, 36
of 44 cat-3, 47 of 92 cat-4 and 24 of 40 LME multi-session misses. That is the
case for retrieval first (step 1; Hindsight credits RRF fusion plus a
cross-encoder rerank). The aggregation case for observations (step 2) is
smaller: the 16 LME multi-session misses with every session retrieved, plus
LoCoMo cat 1/3 questions whose evidence is spread across sessions, where one
summary record can carry several scattered facts into a fixed budget. Step 0d
confirms these counts on the context actually sent (after substitution and
neighbours); the step order rests on the table above.

## Models, method, budget

- Model pair fixed from round 2: `meta/muse-ember-1.1` answers and judge,
  OpenRouter pinned to Meta, reasoning `minimal`, Mem0 judge prompt, answer
  prompt unchanged (SHAs pinned). Same frozen dev subset
  (`tests/benchmarks/fixtures/hill_climb_subset.json`: 400 LoCoMo, 150 LME).
- Every run with `POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15` set
  before Python starts; `redis-cli -n 0 dbsize` recorded before and after.
- Noise floor carried from round 2 (two identical subset runs): LoCoMo 0.7
  points (4.3% flips), LME 2.0 points (2.0% flips). Per-category noise is
  reported from the same pair of runs.
- **Lands when** the full-dataset score rises beyond both its paired 95%
  interval and the noise floor on overall of one benchmark, or on one of the
  step's **target categories named in this plan before its subset run** (its
  own paired interval clear of zero); and falls beyond them on neither
  overall. Other categories are reported and never count for landing.
  Otherwise reported with its numbers and removed.
- Each gain labelled **popoto** (what a user installs and turns on) or
  **harness** (prompt, judge, a setting only the benchmark passes). No question
  text, gold, category or id reaches anything but the scorer.
- **The consolidation cache is gone.** Round 2's reply cache lived in its task
  workspace, which no longer exists; LoCoMo regenerates for under $0.50, but
  LongMemEval-S's 23,443 sessions cost about $12 to consolidate again. It is
  regenerated once, into `~/.cache/popoto_benchmarks/consolidation/`, outside
  any workspace, so later rounds do not pay again. Regenerated facts differ from
  round 2's (sampling), so the climb's "before" is a fresh baseline on the
  regenerated cache, reported beside round 2's 81.8 / 84.8. The LME full
  regeneration happens only when a step first needs a full LME confirmation,
  and then the LME full baseline is rerun on that regenerated cache first.
  Every full confirmation is paired against a baseline on the same cache
  (same facts); a full comparison across two caches is never reported as a
  step gain.
- **Spend:** measured per call (OpenRouter `usage.cost`), reconciled with the
  key's usage delta. Estimate: consolidation regeneration ~$12.5, baselines
  ~$1.5, subset arms ~$3–4, observation passes ~$3, full confirmations ~$4,
  re-judges <$0.5: about $25. No new full run starts past $25; hard cap $30.
  This is more than round 2 because of the lost cache; the delivery says so.

## Steps (unknown first)

### 0. Measurement and diagnosis (harness; no popoto change)

a. The before table above, committed in this plan (done at plan time) and in
   `docs/benchmarks.md` beside the existing leaderboard section, with sources,
   dates and the self-reported label.
b. **Hindsight's judge model.** Add a `gpt-oss-120b` judge entry to the model
   pair registry in `tests/benchmarks/judge.py` (judge role only; provider pinned,
   one that does not train on prompts; if none is allowed for the key, say so and
   skip). Use Hindsight's own judge prompt if their open-source benchmark code
   publishes it (looked up through the valor:web agent, cited), else the Mem0
   prompt, stated. `hill_climb.py rejudge` the round-2 final artifacts with it.
   This is a reading for the comparison only; the climb's judge stays Muse Ember.
c. Durable consolidation cache: the existing `--consolidation-cache` argument
   gets a default file under a root settable by `POPOTO_BENCH_CACHE_DIR`
   (default `~/.cache/popoto_benchmarks/`), keyed by model and prompt SHA as
   today; no second cache mechanism; regenerate LoCoMo and the LME subset; fresh baseline on the subset
   and LoCoMo full.
d. **Coverage of the context actually sent.** Extend the existing
   `evidence_coverage` field (no parallel metric): computed also on the final
   context after fact-to-source substitution and neighbour expansion, as
   `context_evidence_coverage`, alongside the existing retrieved-budget value;
   plus the keys of the records in the final context (keys only, no text) in
   the slimmed artifact. No model spend. It confirms the diagnosis table and
   is the per-step evidence that a gain comes from coverage.

### 1. Retrieval: fusion and rerank, as Hindsight's TEMPR (popoto)

**Target categories, named before the subset run:** LoCoMo cat 1 and cat 4,
LME multi-session. (Cat 3, n=96, is reported, not counted.)

- **Fixed budget.** Round 2's 40-turn window gained nothing, so more context is
  not the lever. Every arm keeps round 2's context exactly: 20 turns,
  `neighbours=1`, the same `max_tokens`; rerank and hybrid may only change
  *which* records enter that budget. The artifact records the mean context
  tokens per arm, and an arm whose mean exceeds round 2's by more than 2% is
  fixed before it is scored.

- **What a user gets:** an opt-in rerank stage in `ContextAssembler`: a
  `reranker` argument taking any `(query, texts) -> scores` callable, plus a
  built-in `CrossEncoderReranker` (sentence-transformers
  `cross-encoder/ms-marco-MiniLM-L-6-v2`, local, no API cost). sentence-transformers
  is only in the `benchmark` extra today; no published extra changes, so the
  import is guarded and the error names the package to install. The assembler
  pulls a wider candidate pool (a pinned constant, beside `RRF_K` and
  `HYBRID_CANDIDATE_MULTIPLIER`, not a kwarg), scores it with the reranker, and
  fills the token budget from the reranked order. Consolidation's fact-to-source
  substitution and neighbour expansion apply after rerank, unchanged. No
  reranker: byte-identical to today.
- **Subset arms** (no ingest-time LLM cost; each arm ~$0.3): (a) `hybrid`
  (BM25 + MiniLM vectors via RRF; popoto has it and it was never measured on
  judged accuracy), (b) lexical + rerank, (c) hybrid + rerank, (d) `graph`
  (popoto's co-occurrence channel, Hindsight's graph analogue) only if (a)–(c)
  leave LoCoMo retrieval misses above half of cat-1 misses.
- **Before the LME full regeneration (~$12):** the subset gain on LME
  multi-session must exceed that category's own noise from the round-2 pair of
  identical runs; otherwise LME is not confirmed on full and only LoCoMo
  targets can land the step.
- **Labelling:** a rerank gain is popoto (a new capability a user turns on). A
  gain from `hybrid` alone is a configuration popoto already offers, so it is
  labelled harness-setting and lands as a docs recommendation plus the harness
  default for the climb, not as a popoto change. Arms that lose are removed
  with their tests; no dead option ships.

### 2. Observations: entity summaries across sessions (popoto)

**Target categories, named before the subset run:** LME multi-session and
LoCoMo cat 1. Justified by the 16 LME multi-session misses with every session
retrieved and by cat-1 list questions spread across sessions (one summary
record carries several scattered facts within the same budget); cat 3 is
reported, not counted. Same fixed budget as step 1.

- **What a user gets:** `observe_entities(model_class, agent_id, provider)` in
  `src/popoto/recipes/consolidation.py`. It reads the agent's facts (kind
  `"fact"`, from `consolidate_thread`) across all threads in date order, asks
  the provider for one observation per entity (a person, place, project or
  standing preference) as a dated running list ("Alex's trips: Lisbon
  2023-03-02; Kyoto 2023-06-10"), and saves each as a record of the same model
  with kind `"observation"`, `derived_from` = its source facts' keys, no thread,
  `occurred_at` = its latest source fact's date. Facts and turns are never
  changed. Same declarations as round 2 (`_memory_kind_field`,
  `_memory_sources_field`); a model without them raises `ValueError`.
- **Long agents:** facts go to the provider in chunks of a pinned size;
  observations from different chunks with the same normalised entity name are
  merged by one further provider call for that entity only.
- **State and cost:** an `ObservationState` sidecar (model + agent) holds the
  hash of the fact keys last observed and the observation keys written;
  unchanged hash, no LLM call and no write; changed hash, old observations
  replaced (an already-evicted one skipped). Malformed replies or a provider
  exception write nothing and leave the old observations and state intact; an
  observation citing no valid fact is dropped. Harness caches replies on disk
  by content hash like consolidation. Estimate: LoCoMo <$0.2, LME subset ~$1,
  LME full ~$2–3.
- **Retrieval:** an observation is ranked with turns and facts. A matched
  observation renders as its own text (it is the aggregate; that is its point),
  marked `(summary)`. Subset arms: (a) observation text; (b) observation text
  plus its source turns that fit the budget. A matched fact still substitutes
  its source turns exactly as in round 2. The losing arm is removed.
- Eviction: observations count toward the per-agent cap, as facts do; the
  recipe docs say so.

### Out of scope

- **Temporal retrieval and date handling:** Hindsight does not clearly lead
  there (LME temporal level with OSS-20B, within noise of OSS-120B; popoto leads
  LoCoMo temporal), and round 1 (time-aware retrieval, -7.5 temporal subset) and
  round 2 (relative dates, flat) both failed. Not retried.
- Preference and knowledge-update (level); Hindsight's opinion network and
  CARA reflect (no led category depends on them in the evidence above); an
  answer-time reflect stage (harness, not popoto).
- Re-consolidating with a different model or prompt; changing the climb's judge
  or answer prompt; per-question tuning; a PyPI release; observations or
  rerank running automatically inside `save()`.
- An answer-model-matched reading on gpt-oss-20b (cheap, but not asked for).

## Landing: one PR per improvement

The kernel merges this task's branch as one PR. Step 0's harness plumbing has
no score of its own and lands with the first step that helps (named in the
delivery as the one bundling, as in round 2). A second landed step is built on
its own branch stacked on the first, pushed with `push_branch`
(`valor/ccff9a68-step2`), rebased onto main after the first merges, tests
re-run, so its PR holds only its own step. If neither step helps, the PR is
step 0 plus the measured results written into this plan's Outcome section.

## Stakes

New opt-in assembler and recipe options reach every popoto user, and the
Hindsight comparison will steer what Tom bets on next, so a wrong or unfair
number costs more than a slow one.

## Tests that show it works

- Step 0: `gpt-oss-120b` selectable as judge only, its provider pin and prompt
  SHA in the identity block, default pair unchanged byte for byte; rejudge
  agreement computed from two fake artifacts; context keys and
  `context_evidence_coverage` computed correctly for LoCoMo (turn evidence ids,
  including a fact whose source turn is the evidence) and LME (session ids,
  multi-session needing several); slimmed artifacts carry keys and never text;
  the durable cache root is set by an argument or environment variable and every
  test points it at a `tmp_path` home, never the real `~/.cache`; the default
  root resolves under the home directory (checked as a path, nothing written);
  the cache is created, reused across runs and keyed by model and prompt SHA (a
  changed prompt misses); `context_evidence_coverage` is computed on the final
  context (a fact whose source turn is the evidence counts; a neighbour that is
  evidence counts) and the retrieved-budget value is unchanged.
- Step 1: the artifact records mean context tokens per run (checked against round 2's for every arm before scoring); no reranker assembles byte-identical to today (lexical and hybrid);
  with a fake reranker the context follows its order, inside `max_tokens`,
  never duplicating a record; fact-to-source substitution and `neighbours=1`
  behave as before after rerank; another agent's records never enter the pool;
  a reranker that raises propagates (no silent fallback); the built-in
  `CrossEncoderReranker` raises a clear `ImportError` naming the package when
  sentence-transformers is absent, and scores a tiny pair correctly when
  present (skipped without the extra, as embedding tests are).
- Step 2: observations carry kind `"observation"`, real fact keys in
  `derived_from`, no thread, the latest source date and the same agent; facts
  and turns byte-identical after; another agent's facts never enter the prompt;
  unchanged facts make no LLM call and write nothing; changed facts replace
  exactly the listed observations (an evicted one skipped); chunk merge joins
  the same entity across chunks and keeps different entities apart; malformed
  JSON, empty list and provider exception write nothing and leave state
  intact; an observation with no valid source is dropped; a model without the
  declarations raises `ValueError`; with no observations present, assembly is
  byte-identical to round 2; a matched observation renders with `(summary)` and
  a matched fact still substitutes its turns; at the per-agent cap, eviction
  follows the existing rule and its report counts it; no LLM call happens
  unless `observe_entities` is called.
- Every step: full suite on DB 15 with pre-existing failures separated by
  running base in the same worktree; ruff, black, mypy ratchet;
  `redis-cli -n 0 dbsize` unchanged.

## Reporting

After each landed step: subset and full scores on both benchmarks with paired
interval and noise floor, per Hindsight-led category, the source of the gain,
the step's spend and the running total. The delivery carries the side-by-side
table before and after (Muse Ember judge, and the gpt-oss-120b re-judge), every
step tried with its numbers, and total spend with the regeneration cost named.

## Revision 1 (critique)

Diagnosis rebuilt from `evidence_coverage` instead of `recall_at_10`: LME
multi-session misses are mostly coverage (24 of 40), so it joins step 1's
targets and step 2 rests on the 16 full-coverage misses plus LoCoMo cat 1. Step
0d extends `evidence_coverage` instead of adding a metric. Fixed context budget
in every arm. Target categories named per step before its subset run; only
those count for landing. LME full baseline rerun on the regenerated cache
before any LME full confirmation. Cache tests use a temporary root.

## Loops

Critique: 1 (the category mapping, the fairness of the comparison and the
method decide which numbers Tom sees). Review: 1 (new public options in
`ContextAssembler` and the consolidation recipe).

## Progress (2026-12-20, build paused: OpenRouter credit exhausted)

Built and committed: step 0 (gpt-oss-120b re-judge entry, LongMemEval
official-protocol re-judge, per-type agreement, durable consolidation cache
default under `$POPOTO_BENCH_CACHE_DIR`, `context_tokens` per question,
`--token-budget-from`), step 1 (`ContextAssembler(reranker=...)`,
`popoto.recipes.reranker.CrossEncoderReranker`, harness `--rerank`), step 2
(`observe_entities`, harness `--observe`). Tests for each.

Step 0d needed no code: `AssemblyResult.records` already holds the final
context (selected records after fact-to-source substitution, then
neighbours), so `evidence_coverage` was already measured on the context sent.
The diagnosis table above is therefore already the post-substitution figure.

**Hindsight's judge on round 2's final answers** (gpt-oss-120b, DeepInfra;
Mem0 prompt for LoCoMo, which matches the LoCoMo prompt in Hindsight's
benchmark repo; LongMemEval's official per-type prompts for LongMemEval,
which match theirs; $0.04):

| | Muse Ember judge | gpt-oss-120b judge |
|---|---:|---:|
| LoCoMo overall | 81.8 | 75.8 |
| cat 1 | 69.1 | 47.5 |
| cat 2 | 81.9 | 78.5 |
| cat 3 | 54.2 | 51.0 |
| cat 4 | 89.1 | 87.0 |
| LME overall | 84.8 | 82.4 |
| multi-session | 69.9 | 66.9 |
| preference | 83.3 | 60.0 |
| temporal | 82.7 | 82.0 |
| knowledge-update | 93.6 | 93.6 |

The cat-1 drop is partial lists ("pottery, camping, painting, swimming"
answered with two of four) that the Muse judge passes and gpt-oss-120b fails.

**Fresh LoCoMo full baseline on the regenerated cache:** 81.4 (round 2: 81.8;
paired diff -0.4 [-1.6, +0.8]), $0.56.

**Retrieval-only coverage, LoCoMo dev subset (399 scored; free, cached
facts):** mean share of gold evidence in the context sent / share of
questions with all of it / mean context tokens.

| arm | cat 1 | cat 3 | cat 4 | all | tokens |
|---|---|---|---|---|---:|
| baseline (lexical) | .497 / .247 | .507 / .417 | .945 / .945 | .817 / .759 | 2098 |
| hybrid | .492 / .247 | .507 / .417 | .945 / .945 | .811 / .754 | 2104 |
| rerank | .598 / .301 | .528 / .458 | .913 / .909 | .820 / .754 | 2295 |
| hybrid + rerank | .598 / .301 | .528 / .458 | .913 / .909 | .820 / .754 | 2305 |

Hybrid adds nothing (dropped). Rerank lifts cat-1 coverage by a tenth and
loses 3 points on cat 4, with 9% more context, so its judged arm must run
with `--token-budget-from` the baseline.

**Stopped:** the OpenRouter account ran out of credit at 17:00 (total
credits $74.86, usage $74.99); 406 LongMemEval consolidation calls and 9
judge calls returned 402, so the LongMemEval subset baseline from that run
is not usable. Round-3 spend to that point: $4.47 (key usage 70.52 -> 74.99).

## Outcome (2026-12-22)

Resumed on the team OpenRouter account (budget about $11, Tom 2026-12-21).

| Arm (dev subset unless noted) | LoCoMo | LME-S | Landed |
|---|---:|---:|---|
| baseline, regenerated facts | 80.8 | 88.7 | — |
| rerank, context capped at baseline tokens | 81.8 (cat 1 +11.0 [+1.2, +20.7], cat 4 -1.8) | 88.7 (multi-session +2.5) | — |
| observations, capped | 81.0 (cat 1 0.0) | 88.0 (multi-session +5.0 [-1.8, +11.7]) | no, removed |
| **LoCoMo full: rerank vs regenerated baseline** | **81.4 -> 84.0** (+2.7 [+1.0, +4.3]; cat 1 +9.9 [+4.6, +15.3]) | not run | **yes** |

Rerank also reduced mean context tokens (2,100 -> 2,037), so the gain is from
which records fill the budget. Under the gpt-oss-120b judge: 76.0 -> 78.5.

Not run: LongMemEval-S full. The team account had about $8.6 left after the
LoCoMo confirmation; the remaining consolidation of LongMemEval-S's ~16,400
uncached sessions plus a baseline and a rerank run is about $10, so it did not
fit with margin. Observations were removed from this branch (plan: no dead
option ships); the build with them is kept on branch
`valor/ccff9a68-observations` for a later LongMemEval run.

Follow-up (2026-12-29): the full LongMemEval-S check ran; the reranker lifts it
84.6 -> 89.2 (+4.6 [+2.2, +7.0]; multi-session +8.3). See
`docs/plans/memory_hill_climb_round3_lme_full_2026_12.md`.

Departure: the subset noise pair was not re-run (budget); the round-2 noise
floor (0.7 LoCoMo / 2.0 LME) is used. Same-date facts are ordered by text in
the observation recipe (so the harness cache could hit); removed with it.
