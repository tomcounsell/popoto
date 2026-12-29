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

**One retrieval gap found in code.** `DefaultMemory.content_bm25` indexes
`content` only, and the reranker scores `content` only. A speaker's name is
never searchable: "what might Alex's job be" cannot match Alex's own messages
("I just got promoted at the clinic") through the name. Any user who stores
conversations with `speaker` set has this gap.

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
  is a fresh model draw on the same questions, not held-out data; to keep the
  winner's curse small each step declares at most three arms here, before any
  is run.
- **Noise, re-measured on today's setup.** Step 0 runs the round-3 final
  configuration twice on the full datasets (identical runs). The noise floor
  used for landing is the larger of that measured overall swing and the brief's
  0.7 (LoCoMo) / 2.0 (LME); per-category flip rates come from the same pair.
- **Lands when** the full-dataset run, paired against the current baseline
  on the same cache, gains on a target category named below (paired 95%
  interval clear of zero and above that category's measured identical-run
  swing) or on overall beyond both its interval and the noise floor; and no
  other category and neither overall falls with its interval clear of zero.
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
count it) is exactly what a pre-built dated running list addresses. The round-3
code was not kept anywhere reachable (the branch was never pushed), so it is
rebuilt from the round-3 plan's step-2 spec, which stands:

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
  key, not text (round 3's text order existed only for the harness cache).
- Harness: `--observe`, replies cached on disk by content hash beside the
  consolidation cache.
- **Arms:** (a) observation text; (b) observation text plus its source facts'
  turns that fit the budget. Both under the baseline token budget.

### 2. Speaker-searchable memories (popoto)

**Targets, named now:** LoCoMo cat 3 and cat 1. (LME speakers are "user" /
"assistant", so LME should not move; checked, not counted.)

- `BM25Field(source=...)` accepts a tuple of field names; the indexed document
  is their values joined with a space, unset values skipped. A single string
  behaves byte-identically to today.
- `DefaultMemory.content_bm25 = BM25Field(source=("speaker", "content"))`.
  Records saved before the change keep their old index entry until re-saved;
  retrieval over a mixed index still works (the docs say so, and say re-saving
  reindexes). A user who never sets `speaker` gets exactly today's index.
- The reranker sees `"Speaker: text"` when the model declares a speaker field
  and the record has one (the same prefix the content format renders, without
  the date).
- **Free first:** a retrieval-only coverage run on LoCoMo cat 1 + 3 (cached
  facts, no LLM calls) for (a) BM25 only, (b) reranker text only, (c) both. A
  judged arm runs only for an arm whose context evidence coverage on cat 3 or
  cat 1 rises; if none does, the step is reported from the coverage numbers and
  removed without spend.

### 3. Context grouped by conversation (popoto)

**Target, named now:** LME multi-session. Counting across sessions is easier
when each conversation is one visible block rather than turns interleaved in
rank order.

- `ContextAssembler(group_by_thread=False)`: when true, the final records
  (after rerank, fact substitution and neighbours; same records, same budget)
  are emitted grouped by `thread`, turns in thread order within a group, groups
  separated by a blank line. Records without a thread form a last group in rank
  order. False: byte-identical to today.
- **Arms:** (a) groups in the rank order of their best record; (b) groups in
  date order. Round 1's oldest-first rendering (-7.5 temporal on the subset)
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
- Runs last so the popoto-only score is reported before it. Labelled harness in
  every table. If it lands, `docs/features/context-assembler.md`'s recommended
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

New opt-in recipe and assembler options and a changed default index on
`DefaultMemory` reach every popoto user, and these numbers decide whether Tom
starts real-use testing against Hindsight, so a wrong or unfair number costs
more than a slow one.

## Tests that show it works

- Step 1: observations carry kind `"observation"`, real fact keys in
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
- Step 2: a single-string `source` indexes byte-identically to today (stored
  index keys compared); a tuple indexes both fields, skips an unset one, and a
  query on the speaker's name finds that speaker's record whose content lacks
  the name; re-saving a record indexed under the old source reindexes it;
  another agent's records never match; `DefaultMemory` with `speaker` unset
  indexes exactly as before; the reranker receives `"Speaker: text"` only when
  a speaker field is declared and set, plain text otherwise; a model with its
  own field named `speaker` but no declaration is unaffected.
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
tried with its numbers, and total spend.

## Loops

Critique: 1 (the method decides which numbers Tom sees, and step 1 retries a
dropped idea). Review: 1 (new public options and a changed default index on
`DefaultMemory`).
