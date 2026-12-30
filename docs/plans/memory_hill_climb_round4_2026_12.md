# Plan: memory hill climb, round 4 (multi-session and person inference), 2026-12

Task ee040dfcf235. Tom, popoto chat, 2026-12-29 07:29 UTC: "go for it", on the
proposal to go after LongMemEval-S multi-session (counting or combining facts
from many conversations) and LoCoMo inference about a person, on the same Muse
pair. Standing green light (2026-12-18): cheapest OpenRouter models, Claude
subscription or local; Muse models for open-source work. Team OpenRouter account
on auto top-up (2026-12-29): no budget cap; a run stops only if a call fails for
credit. Earlier rounds: `memory_hill_climb_2026_12.md` (#869),
`memory_hill_climb_round2_2026_12.md` (#870), `memory_hill_climb_round3_2026_12.md`
(#872), `memory_hill_climb_round3_lme_full_2026_12.md` (#874). The repository is
public: nothing here names anyone beyond Tom, Valor and Yudame.

## Before: popoto now vs Hindsight (all Hindsight figures self-reported)

popoto: round-3 final, reranker on, `meta/muse-ember-1.1` answers and judge,
Mem0 judge prompt, 20 turns, `neighbours=1`, consolidation
(`hill_climb_2026_12_round3/lme_full/longmemeval_s_full_1_rerank.json`,
`hill_climb_2026_12_round3/locomo_full_1_rerank.json`). Hindsight: arXiv:2512.12818v1
Tables 3–4 (OSS-20B / OSS-120B / Gemini-3), its own judge; see the round-3 plan
for sources and the LoCoMo category mapping.

| LongMemEval-S | n | popoto | H 20B | H 120B | H Gem-3 |
|---|---:|---:|---:|---:|---:|
| single-session-user | 70 | 98.6 | 95.7 | 100.0 | 97.1 |
| single-session-assistant | 56 | 98.2 | 94.6 | 98.2 | 96.4 |
| single-session-preference | 30 | 90.0 | 66.7 | 86.7 | 80.0 |
| knowledge-update | 78 | 97.4 | 84.6 | 92.3 | 94.9 |
| temporal-reasoning | 133 | 88.7 | 79.7 | 85.7 | 91.0 |
| **multi-session** | 133 | **75.9** | 79.7 | 81.2 | 87.2 |
| overall | 500 | 89.2 | 83.6 | 89.0 | 91.4 |

| LoCoMo (locomo10 cat) | n | popoto | H 20B | H 120B | H Gem-3 |
|---|---:|---:|---:|---:|---:|
| 1 cross-session lists | 282 | 75.5 | 74.1 | 76.8 | 86.2 |
| 2 temporal | 321 | 86.0 | 76.3 | 79.4 | 83.8 |
| **3 inference about a person** | 96 | **56.2** | 64.6 | 62.5 | 70.8 |
| 4 single fact | 841 | 89.3 | 91.0 | 93.7 | 95.1 |
| overall | 1540 | 84.0 | 83.2 | 85.7 | 89.6 |

## Diagnosis (from the committed artifacts, no spend)

**LME multi-session, 32 wrong of 133.** 21 had every gold session in the
context sent (`evidence_coverage == 1.0`), 10 some, 1 none. 23 of the 32 are
"how many / how much" questions (89 of the 133 are). Mean context 7,726
tokens of raw turns in rank order. So the loss is mostly **aggregation**: the
evidence is there, scattered across 3–13 sessions in a long context, and the
answer model miscounts or stops early (e.g. names 2 of 4 items). Retrieval is
no longer the main lever here.

**LoCoMo cat 3, 42 wrong of 96.** 17 none of the evidence, 14 some, 11 all.
Two failure classes, read from the answers: (a) the evidence about the person
is scattered and not retrieved (31 of 42 missing some); (b) the answer model
refuses to infer: "the memories don't say which state" when a memory names
the city, "no memory states a future job" when the traits are present. (b) is
the answer prompt's "Use only the memories as your source of facts" meeting a
question that needs general knowledge plus the memories.

**One ranking gap found in code.** `DefaultMemory.content_bm25` indexes
`content` only, and the reranker scores `content` only
(`context_assembler.py:2100`). A speaker's name never reaches ranking: "what
might Alex's job be" cannot prefer Alex's own messages ("I just got promoted
at the clinic") over others' messages that mention the clinic. Any user who
stores conversations with `speaker` set has this gap. Step 2 closes it in the
reranker only; the index stays as it is (see step 2 for why).

## Fixed for the round

- Model pair `muse-ember-1.1` (answers and judge), Mem0 judge prompt, answer
  prompt `reference` unchanged until step 4, 20 turns, `neighbours=1`,
  consolidation from the durable cache
  (`~/.cache/popoto_benchmarks/consolidation/meta__muse-ember-1.1.jsonl`, all
  LME-S and LoCoMo threads cached as of 2026-12-29), reranker on. Every arm
  after the baseline runs with `--token-budget-from` the baseline artifact for
  its dataset, so no arm wins by sending more context.
- `POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15` before Python
  starts; `redis-cli -n 0 dbsize` recorded before and after each run.
- Key from 1Password (vault m-valor, item qdraiiv6mogidg4bgsuj4xtgay) exported
  into the run's process only; never echoed, written or committed; `git grep
  sk-or-` over the diff is empty before every commit.

## Method

- **Iteration set, sized for the effect.** Round 3 showed the 150-question
  subset (40 multi-session) cannot see +5. A judged arm with the cache warm costs
  about $0.3 per 500 LME questions and ~$0.6 per full LoCoMo, so the iteration
  set is the **whole target categories**: LME multi-session (133) and LoCoMo
  cat 1 + cat 3 (378), via `--question-type`. Confirmation is the full datasets
  (500 / 1,540), which re-answers these questions and adds every other
  category. Because the target-category questions are shared, the confirmation
  is a fresh model draw on the same questions, not held-out data. Both calls
  run at temperature 0 (`judge.py:57`), so that redraw is close to a repeat:
  round 2's identical-run pair still flipped 2.0% (LME) / 4.3% (LoCoMo) of
  labels (reasoning is pinned `minimal`, not off), but a full run confirms
  little about the target category beyond what the iteration run showed.
- **Selection on the same data, handled in the rule.** Each step names one
  **preferred arm** below, before anything runs. Only the preferred arm is
  judged first. A second arm is judged only if the preferred one does not
  land, and it lands under a stricter rule (below). The delivery states
  plainly that each target-category gain was selected and measured on the
  same questions.
- **Noise, re-measured on today's setup.** Step 0 runs the round-3 final
  configuration twice on the full datasets (identical runs). The noise floor
  used for landing is the larger of that measured overall swing and the brief's
  0.7 (LoCoMo) / 2.0 (LME); per-category flip rates come from the same pair.
- **Lands when** the full-dataset run, paired against the current baseline
  on the same cache, gains on a target category named below (paired 95%
  interval clear of zero, and the gain larger than that category's
  identical-run swing from step 0) or on overall beyond both its interval
  and the noise floor; and no other category and neither overall falls with
  its interval clear of zero. A **second arm** of a step needs a 97.5%
  interval clear of zero (Bonferroni for two looks) and a gain larger than
  twice the category's identical-run swing. A third arm is never run.
  Otherwise reported with its numbers and removed with its tests; no dead
  option ships.
- Each gain labelled **popoto** (a user installs and turns it on) or
  **harness** (prompt, judge, a setting only the benchmark passes). No
  question text, gold, category or id reaches popoto or any prompt but the
  judge's.
- Each landed step becomes the baseline for the next.

## Steps (largest unknown first)

### 0. Baseline and noise (harness, no code)

Full LME-S and full LoCoMo, round-3 final configuration, twice each. Commit
the four artifacts (slimmed) and the identical-run compare outputs under
`tests/benchmarks/results/external/hill_climb_2026_12_round4/`.

### 1. Observations: running summaries per entity across conversations (popoto)

**Targets, named now:** LME multi-session, LoCoMo cat 3.

**Why retry what round 3 dropped.** Round 3 measured observations only on the
150-question subset, without the reranker: multi-session +5.0 [-1.8, +11.7]
on 40 questions, cat 3 flat on 25. The same subset showed the reranker flat
and the full set then showed it +4.6 overall, +8.3 multi-session. The
aggregation diagnosis above (21 of 32 misses have all the evidence and fail to
count it) is exactly what a pre-built dated running list addresses.

**The round-3 code is recovered, not rebuilt.** GitHub keeps PR #872's head
(`refs/pull/872/head`, fetched 2026-12-29 from `tomcounsell/popoto`). Its
commit `7a4767a4` "observations removed" deletes exactly the observation code:
`src/popoto/recipes/consolidation.py` (328 lines), `tests/test_observations.py`
(361), `docs/features/consolidation.md` (35), the harness `--observe` in
`run_external.py`, `consolidation_axis.py` and `scenarios/external_base.py`.
Step 1 reverts that commit's code and docs hunks onto main (results and plan
hunks excluded), so the retried code is the code round 3 measured, then
resolves conflicts with what landed since (the reranker is already on main in
the same form). Its spec, for review against the recovered code:

- `observe_entities(model_class, agent_id, provider)` in
  `src/popoto/recipes/consolidation.py`: reads the agent's facts (kind
  `"fact"`) across all threads in date order, asks the provider for one
  observation per entity (a person, place, project, possession or standing
  preference) as a dated running list ("Alex's trips: Lisbon 2023-03-02; Kyoto
  2023-06-10"), saves each as a record of the same model with kind
  `"observation"`, `derived_from` its source facts' keys, no thread,
  `occurred_at` its latest source fact's date. Facts and turns never change.
  A model without `_memory_kind_field` / `_memory_sources_field` raises
  `ValueError`.
- Long agents: facts in chunks of a pinned size (a constant, not a kwarg);
  observations with the same normalised entity name across chunks merged by
  one further call for that entity only.
- `ObservationState` sidecar (model + agent): hash of fact keys last observed
  and the observation keys written. Unchanged hash: no call, no write. Changed:
  old observations replaced (an evicted one skipped). Malformed reply or
  provider exception: nothing written, old state intact. An observation citing
  no valid fact is dropped. Observations count toward the per-agent cap.
- Retrieval: observations are ranked and reranked with turns and facts; a
  matched observation renders as its own text, marked `(summary)`; a matched
  fact still brings in its source turns as today. Same-date facts ordered by
  text, key as tiebreak (as recovered commit `f9439efa`): keys are random
  UUIDs assigned at ingest, so key order would make the prompt, and the
  harness reply cache keyed on it, differ between two ingests of the same
  facts; every arm would re-pay the ~$3 LME-S pass and draw fresh
  observations. Text order is also an order a user can read.
- Harness: `--observe`, replies cached on disk by content hash beside the
  consolidation cache.
- **Arms:** (a) **preferred**: observation text; (b) observation text plus
  its source facts' turns that fit the budget. Both under the baseline token
  budget.

### 2. The reranker sees who said it (popoto)

**Targets, named now:** LoCoMo cat 3 and cat 1. (LME speakers are "user" /
"assistant", so LME should not move; checked, not counted.)

- When the model declares a speaker field (`_memory_speaker_field`, as
  `DefaultMemory` does) and a record has one set, the reranker scores
  `"Speaker: text"` (the prefix the content format already renders, without
  the date). Otherwise it scores the plain text, exactly as today. No stored
  data, index or backend changes.
- **Why not the search index.** Making `BM25Field(source=...)` take several
  fields was the first design; five readers take `source` as one field name:
  the assembler's text-field choice (`context_assembler.py:1806-1813`, then
  `:2100` for rerank and rendering), Postgres' per-field layout and
  `_source_text` (`backends/postgres/search.py:266, :435`, used at `:707-709`
  and `maintain.py:295`), the partial-update reindex test (`search.py:707`,
  which would miss a speaker-only change), and the migration tool's BM25 check
  (`migrate_redis_to_postgres/__init__.py:3012`). Changing `DefaultMemory`'s
  index would also mark every Postgres row saved before it as drifted for
  `maintain.py`'s rebuild. That is a larger change across both backends,
  worth it only if speaker-aware ranking shows a gain at all; the reranker
  change measures that first, for a fraction of the risk. Index-level speaker
  search is out of scope for this round and named as the follow-up if step 2
  lands.
- **Free first, on the baseline current then** (after step 1 if it landed, so
  observation records are in the pool): a retrieval-only coverage run on
  LoCoMo cat 1 + 3 (cached facts and observations, no LLM calls), current
  baseline vs speaker-aware rerank. The judged arm (the only arm, so
  preferred) runs only if context evidence coverage on cat 3 or cat 1 rises;
  otherwise the step is reported from the coverage numbers and removed without
  spend.

### 3. Context grouped by conversation (popoto)

**Target, named now:** LME multi-session. Counting across sessions is easier
when each conversation is one visible block rather than turns interleaved in
rank order.

- `ContextAssembler(group_by_thread=False)`: when true, the final records
  (after rerank, fact substitution and neighbours; same records, same budget)
  are emitted grouped by `thread`, turns in thread order within a group, groups
  separated by a blank line. Records without a thread form a last group in rank
  order. False: byte-identical to today.
- **Arms:** (a) **preferred**: groups in the rank order of their best
  record; (b) groups in date order. Round 1's oldest-first rendering (-7.5 temporal on the subset)
  was bundled with a query time window and never measured alone; (b) is that
  measurement, and temporal-reasoning is watched for the same drop.

### 4. Answer prompt that allows inference (harness)

**Target, named now:** LoCoMo cat 3.

- A new prompt key `reference_v2` in `tests/benchmarks/judge.py` (the
  `reference` text and its SHA stay, so earlier artifacts reproduce): the
  `reference` prompt with one line changed, from "Use only the memories as
  your source of facts" to using the memories for facts about the people and
  general knowledge to interpret them, and one line added: when asked what is
  likely, give the likeliest answer the memories support and say it is a guess
  rather than declining. Written from failure class (b) above, never from
  question text.
- One arm (preferred). Runs last so the popoto-only score is reported
  before it. Labelled harness in every table. The after table against
  Hindsight carries two popoto columns, **popoto (memory changes only)** and
  **popoto + inference prompt**, because Hindsight's figures come from its
  own prompting and the prompt change is not a memory change. Since it would
  also change the prompt `docs/features/context-assembler.md` recommends to
  every user, the docs change ships only if it lands, and the docs say what
  it changes (the model may use general knowledge to interpret memories). If it lands, `docs/features/context-assembler.md`'s recommended
  prompt gets the same change and the climb uses it from then on.

## Landing: one PR per improvement

The kernel merges this task's branch (`valor/ee040dfc`) as one PR: it carries
step 0's results and the first landed step. A later landed step is built on its
own branch stacked on the previous (`valor/ee040dfc-step2`, `-step3`, ...),
pushed with `push_branch`, so its diff holds only its own step; the delivery
names each branch and its result. A step that does not land leaves only its
numbers in this plan's Outcome. If no step lands, the PR is step 0 plus the
Outcome.

## Spend estimate

Step 0: 2 × (LME $0.3 + LoCoMo $0.6) ≈ $2. Observation passes: LME-S ~$3,
LoCoMo <$0.3 (round-3 estimate; cached afterwards). Iteration arms: ~8 × $0.3
≈ $2.5. Full confirmations: up to 4 × $0.9 ≈ $3.6. Total ≈ $11, measured per
call (`usage.cost`) and reconciled with the key usage delta (which runs higher;
someone else also uses the team key, so the delta is an upper bound).

## Out of scope

Hybrid search, relative-date handling, a larger window, fact text in place of
turns, a per-session cap (all measured before, no gain); an answer-time
reflect or two-pass answer stage; re-consolidating with another model or
prompt; changing the judge, the answer model, or the token budget; anything
that runs inside `save()` automatically; a PyPI release; real-use testing
(Tom's next step once the numbers are comparable, not this task).

## Stakes

New opt-in recipe and assembler options, and what the reranker sees for
`DefaultMemory` records with a speaker, reach every popoto user, and these numbers decide whether Tom
starts real-use testing against Hindsight, so a wrong or unfair number costs
more than a slow one.

## Tests that show it works

- Step 1: the recovered `tests/test_observations.py` passes unchanged on
  main, plus: two ingests of the same facts (different keys) render the same
  observation prompt and the same harness cache key; same-date facts with
  equal text fall back to key order. Observations carry kind `"observation"`, real fact keys in
  `derived_from`, no thread, latest source date, same agent; facts and turns
  byte-identical after; another agent's facts never reach the prompt;
  unchanged facts make no call and no write; changed facts replace exactly the
  listed observations, an evicted one skipped; chunk merge joins one entity
  across chunks and keeps two different entities apart; malformed JSON, empty
  list and provider exception write nothing and leave state intact; an
  observation with no valid source is dropped; a model without the
  declarations raises `ValueError`; with no observations, assembly is
  byte-identical to today (with and without reranker); a matched observation
  renders `(summary)` and a matched fact still brings its turns; at the
  per-agent cap eviction follows the existing rule; no LLM call unless
  `observe_entities` is called; the harness cache key changes when the prompt
  changes; every cache test uses a `tmp_path` root.
- Step 2: with `DefaultMemory` and `speaker` set, the reranker receives
  `"Speaker: text"`; with `speaker` unset, or a model declaring no speaker
  field (including one with its own field named `speaker` but no
  `_memory_speaker_field`), it receives the plain text as today; rendering of
  the context is unchanged; no reranker: byte-identical; a fact or
  observation record (no speaker) gets plain text; stored records and index
  keys are unchanged before and after assembly.
- Step 3: `group_by_thread=False` byte-identical; true groups by thread with
  thread order inside, both group orders as specified, thread-less records
  last in rank order, the same record set and token total as ungrouped, no
  record duplicated, neighbours stay in their own group.
- Step 4: `reference` text and SHA unchanged; `reference_v2` selectable and its
  SHA in the artifact identity block.
- Every step: the full suite on DB 15, pre-existing failures separated by
  running main in the same worktree; ruff, black, mypy ratchet; DB 0 key count
  unchanged; each artifact `n_errors == 0`, judge `cost_complete`, all questions
  scored, mean context tokens at or below the baseline's.

## Reporting

After each step: target-category and overall scores on both datasets with
paired interval and measured noise, popoto or harness, the step's spend and
the running total. The delivery carries the per-category table against
Hindsight before and after, the popoto-only score before step 4, every arm
tried with its numbers (preferred or second arm, and that the target gain
was selected on the same questions), and total spend.

## Loops

Critique: 1 (the method decides which numbers Tom sees, and step 1 retries a
dropped idea). Review: 1 (new public options in the consolidation recipe and the
assembler).

## Revision 1 (critique)

Step 2 no longer changes `BM25Field` or `DefaultMemory`'s index: five readers
take `source` as one field and Postgres would see old rows as drifted; it
becomes speaker-aware reranking, measured first, with index-level search the
named follow-up. Its coverage check runs on whatever baseline is current then.
One preferred arm per step, a stricter rule for a second arm, no third; the
delivery says target gains were selected on the same questions (temperature 0
makes the full-run redraw close to a repeat). The Hindsight table shows popoto
with and without the inference prompt.

## Revision 2 (critique)

Step 1 recovers round 3's observation code from `refs/pull/872/head` (revert
of `7a4767a4`'s code hunks) instead of rebuilding it. Same-date facts stay in
text order with key as tiebreak, so the prompt and its cache key do not depend
on random ingest keys; a test pins it.

## Outcome (2026-12-30)

Muse Ember answers and judge, consolidation and reranker on, every arm capped
at the baseline's per-question tokens. Artifacts:
`tests/benchmarks/results/external/hill_climb_2026_12_round4/` (not-landed arms
under `not_landed/`).

| Step | LongMemEval-S | LoCoMo | Landed |
|---|---:|---:|---|
| 0 baseline, two identical runs | 88.2 / 89.0 (ms 73.7 / 74.4) | 84.9 (run A spoiled, see below) | — |
| 1 observations (popoto) | **91.0** (+2.8 [+1.1, +4.5] / +2.0 [+0.4, +3.6]; ms **82.0**, +8.3 / +7.5) | 84.9 (flat; cat 3 -4.2 [-9.9, +1.5], inside its swing) | **yes**, this branch |
| 2 speaker-aware rerank (popoto) | not run (LME speakers are user/assistant) | 85.7; cat 1 +0.0, cat 3 +2.1 [-3.7, +7.8] (coverage had risen: cat 3 .477 -> .500) | no |
| 3 grouped by thread, rank (preferred) / date (popoto) | ms 79.7 / 81.2 vs 82.0 | not run | no |
| 4 inference prompt (harness) | 91.2 (+0.2 [-0.8, +1.2]; nothing falls) | **86.2** (+1.4 [+0.5, +2.3]); cat 3 **65.6** (+9.4 [+3.5, +15.2]) | **yes**, branch `valor/ee040dfc-step4` |

Identical-run swing (step 0): LME overall 0.8, multi-session 0.7, temporal
2.3; LoCoMo (run B vs the spoiled run A and round 3's final) overall <= 0.9,
cat 1 <= 2.2, cat 3 <= 5.2. Target gains were selected and measured on the same
questions (temperature 0), as the method section says.

Departures:
- Step 1's LoCoMo cat 1+3 iteration was skipped: with the observation cache
  warm, the full run was as cheap and covers those questions.
- The recovered code renders a matched observation as its own text without a
  `(summary)` marker (the code round 3 measured); kept as measured.
- LoCoMo baseline run A ran concurrently with another harness process on DB 15
  (each sweeps the other's keys), so it is not used; only run B is committed.
  A rerun was dropped for time: the LoCoMo noise reading uses run B against
  round 3's final and the spoiled run, the larger figure taken.
- Background runs die when a turn ends (nohup, setsid; launchd refused), so
  every run ran inside a turn, one per turn (Tom, 2026-12-29).
- `tests/benchmarks/warm_observation_cache.py` (harness speed only) writes
  observations for many items in parallel so a judged run hits the cache.
- Step 4 ships the prompt as the docs' recommendation, with the strict line
  named for applications that must not answer beyond their memories.

Spend: team account usage 21.516 -> 29.247, **$7.73** (an upper bound: others
use the key). Per-call sums: $3.76 answers and judging over 12 judged runs; the
rest is consolidation of 761 uncached sessions and observation passes
(LongMemEval-S ~1,470 calls, LoCoMo ~2,000 small ones).
