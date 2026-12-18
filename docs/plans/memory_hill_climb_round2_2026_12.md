# Plan: memory hill climb, round 2 (cross-session consolidation), 2026-12

Task 205f6290b6ae. Standing green light (popoto chat, 2026-12-18 03:49 UTC: "hill
climb the benchmarks ... cheapest models"; 10:58 UTC: "for open source work like
this, you can use muse-contributor models because they are very cheap!").
Round 1: `docs/plans/memory_hill_climb_2026_12.md` (task 669a3126be2e, PR #869).

## Starting point (checked)

- Main `51af7768` holds round 1's final state: speaker + event time on memories,
  reference answer prompt, `neighbours=1`, Mem0 judge, lexical, 20 turns. Full
  scores on gpt-4o-mini answer + judge: **LoCoMo 78.6, LongMemEval-S 75.0** (73.8 on
  the official LME judge). Slimmed artifacts with every label and generated answer:
  `tests/benchmarks/results/external/hill_climb_2026_12/`. One full LoCoMo run cost
  $0.87.
- `tests/benchmarks/judge.py` pins `JUDGE_MODEL = GENERATION_MODEL = "gpt-4o-mini"`
  (tests assert the strings), maps ids to `openai/…` and pins the OpenRouter
  provider to `"OpenAI"` with fallbacks off; usage and cost are measured per call.
- Round 1's evidence for consolidation (LME subset, with neighbours): of 15 wrong
  multi-session answers, 8 had every needed session in context (the model failed to
  count or combine), 7 had only some (recall across sessions). Remaining failures
  cluster on multi-session, date arithmetic and preference questions.
- popoto already has the pieces a fact layer needs: `DefaultMemory` declares
  speaker / `occurred_at` / `thread` and the assembler reads them
  (`context_assembler.py:1586-1615`); `popoto.extraction` defines
  `AbstractExtractionProvider` / `ExtractedFact`; the only LLM provider is Claude.
- The repository is public: commits, plans and docs name no one beyond Tom, Valor
  and Yudame.

## Models: which "muse-contributor" models, and the capability test

**Reading.** OpenRouter (checked 2026-12-18) has no model named "muse-contributor".
It has Meta's **Muse** family and a **contributor** tier (a discounted rate for
letting the vendor use interaction data). The cheap ones:

| id | $/M in | $/M out | note |
|---|---:|---:|---|
| `meta/muse-ember-1.1` | 0.07 | 0.35 | Muse, served by Meta or Google Vertex |
| `upstage/solar-pro-4-contributor` | 0.09 | 0.36 | the one contributor-tier model |
| `openai/gpt-4o-mini` (round 1) | 0.15 | 0.60 | |

The Muse Spark/Wonder models are 18-60x the price and are not candidates. Both
candidates are reasoning-capable; reasoning tokens bill as output, so effort is
set once (lowest that passes the test below) and recorded. Sharing interaction
data is fine here: the inputs are public benchmark data and an open-source repo.

**Capability test (step 0, under $1):**

1. *Judge.* Re-judge round 1's final answers (both full datasets, answers and
   gold joined by `item_id`) with each candidate. Accepted if it agrees with the
   gpt-4o-mini labels on ≥ 90% of questions, and 20 of its disagreements read by
   hand show no systematic leniency or parse failure.
2. *Answer.* Round 1's final config on the dev subset with each candidate as the
   answer model, judged by the accepted judge. Accepted if within 5 points of
   gpt-4o-mini's subset score on both benchmarks, or better.
3. The cheapest model that passes each role takes it (the same model for both if
   it passes both). A role no candidate passes stays on gpt-4o-mini, and the
   delivery says so. The pair is then fixed for the round.

## Method (carried from round 1)

- Same frozen dev subset (`tests/benchmarks/fixtures/hill_climb_subset.json`:
  400 LoCoMo, 150 LME). Every run `POPOTO_BENCH_DB=15
  REDIS_URL=redis://localhost:6379/15` set before Python starts; `redis-cli -n 0
  dbsize` recorded before and after each batch.
- **Re-baseline first:** round 1's final state on the new pair, twice on the
  subset (re-run noise floor: flip rate and score swing, per category), once on
  each full dataset. Reported beside gpt-4o-mini's 78.6 / 75.0 with the paired
  label agreement, so the two rounds read together.
- **Lands when** a step's full-dataset score rises beyond both its paired 95%
  interval and the noise floor on one benchmark, and falls beyond them on neither.
  A step that fails is reported with its numbers and removed.
- Each gain is labelled **popoto** (what a user installs) or **harness** (prompt,
  judge, what the benchmark passes in). No question text, gold, category or id
  reaches anything but the scorer; prompts are written from failure classes.
- **Spend:** measured per call (OpenRouter `usage.cost`), reconciled with the
  key's usage delta. Expected under $12; at $15 no new full runs start; hard cap
  $20.

## Steps (unknown first)

### 0. Model pair and re-baseline (harness)

- `judge.py`: the pinned single model becomes a pinned, named **model pair**
  selected by `--models` (`gpt-4o-mini` default, plus the pair step 0 picks),
  each entry carrying answer id, judge id, OpenRouter provider pin and reasoning
  setting. The artifact's judge identity records the pair. The Mem0 judge prompt
  and the answer prompt are unchanged (SHAs pinned as today).
- Provider pin becomes per model (Muse Ember pinned to one upstream, fallbacks off;
  a call served elsewhere is a judge error as today). A missing provider field is
  recorded as unreported, not an error (round 1 review nit).
- `hill_climb.py rejudge ARTIFACT --models X`: re-judge stored answers, report
  agreement against the stored labels (the judge capability test).

### 1. Cross-session consolidation (popoto) — the main bet

- **What a user gets:** an opt-in way to turn a finished conversation (a thread)
  into short, self-contained, dated fact records stored beside the raw turns: who,
  what, when (relative dates resolved against the session date), and the kind
  (fact, preference, event, plan). Facts keep their source turn keys, speaker and
  date, so an agent can count, list and compare across sessions from the facts and
  still read the original turns.
- **How the recipe finds its fields (any model, not only `DefaultMemory`).** Round
  1's pattern: class-level declarations. Two new ones, `_memory_kind_field` and
  `_memory_sources_field`, beside the existing speaker / time / thread / order
  declarations. `DefaultMemory` declares `"memory_kind"` (StringField, default
  `"turn"`) and `"derived_from"` (ListField of keys, default empty), additive like
  round 1's fields; old records load as `"turn"` with no sources. The benchmark's
  model classes (`external_base.py:_memory_meta_fields`) declare the same two
  fields the same way, so what is measured is the code path a user gets.
  `consolidate_thread` on a model that declares neither raises `ValueError`
  naming the missing declarations; nothing is guessed from field names.
- **Shape.** New recipe module `src/popoto/recipes/consolidation.py`:
  `consolidate_thread(model_class, agent_id, thread, provider)` reads the thread's
  turns (records whose kind is `"turn"`) in thread order, renders them as a
  numbered list (`[3] [2023-05-08] Alex: text`, the existing content formatter
  plus an index), passes that text to the provider, and saves each returned fact
  as a record of the same model with kind `"fact"`, `derived_from` = the keys of
  its source turns, the speaker of its sources (when single), and `occurred_at` =
  the fact's own date if given, else its latest source turn's date. Raw turns are
  never changed.
- **Facts are outside thread order.** A fact is saved with **no thread value and
  no order value**, so neighbour expansion (`_thread_records` queries by thread)
  never loads one as a neighbour and never uses one as an anchor, and turn
  rendering with `neighbours=1` is unchanged by facts being present (tested
  byte-identical). Which thread a fact came from is kept in the state record
  below, not on the fact.
- **Consolidation state lives in a sidecar model the recipe owns:**
  `ConsolidationState` (key: model class name + agent + thread) holding the
  content hash of the turns last consolidated and the keys of the facts written.
  Unchanged hash: no LLM call, no write. Changed hash: the old facts listed there
  are deleted and the new ones written. A fact deleted by eviction meanwhile is
  skipped on replace.
- **Provider interface, extended additively.** `AbstractExtractionProvider.extract(
  text)` stays as is. `ExtractedFact` gains optional `kind` (fact / preference /
  event / plan), `occurred_at` and `source_indices` (the turn numbers in the
  prompt), all defaulting to unset, so existing providers and callers are
  untouched. New `ChatExtractionProvider(complete=callable)` takes any
  `prompt -> text` function (OpenRouter, OpenAI, Claude or a local model; no new
  dependency), wraps the thread text in one fixed consolidation prompt, and parses
  a JSON list `{"text", "kind", "date", "sources": [3, 4]}`. The recipe maps
  indices back to turn keys; out-of-range indices are dropped, and a fact left
  with no valid source is dropped (every fact is attributed). Malformed JSON or a
  provider exception writes nothing and leaves the previous facts and state as
  they were. The harness passes the step-0 answer model.
- **Retrieval is popoto, in `ContextAssembler`.** One new option,
  `derived="show" | "sources"` (default `"show"`), read through the kind / sources
  declarations: `"show"` ranks facts with turns and renders them `[date] (fact)
  text`; `"sources"` lets a fact be matched but puts its source turns in the
  context instead of its text (the LongMemEval paper's fact-augmented keys).
  Subset arms: (a) `show`, (b) `sources`, (c) `show` plus facts only (turns not
  ranked) as a check of whether facts alone carry the answer. The winning arm's
  mode stays; a mode that loses is removed with its tests before landing, so no
  dead option ships. Models without the declarations behave exactly as today.
- **Eviction: facts count toward the per-agent cap.** `DefaultMemory` keeps 1000
  records per agent (`DEFAULT_MEMORY_MAX_RECORDS_PER_AGENT`) and evicts the least
  relevant; consolidation adds records, so for an agent near the cap it can evict
  raw turns. That is the stated choice (a fact is a memory like any other, and
  exempting it would let consolidation grow an agent past its cap). The recipe
  docs say so and say to raise the cap for agents that consolidate; the cap and
  the eviction report are untouched. The benchmark sets no cap below its
  haystack size, as today.
- **Cost control.** Consolidation runs once per unique session content (LME-S
  haystacks repeat filler sessions across questions), cached on disk by content
  hash in the harness, so every arm and re-run reuses one extraction. Estimate at
  Muse Ember prices: LoCoMo full under $0.10; LME subset about $1.5; LME full about
  $5. The LME full ingest runs only after a subset gain.
- Targets: LME multi-session, preference and knowledge-update; LoCoMo multi-hop.

### 2. Relative dates in rendered memories (popoto), small

- When `assemble(now=...)` is given, each dated memory also renders its distance
  from `now` (`[2023-05-08, 3 weeks before now]`), so date arithmetic reads off
  the context instead of being computed by the model. No `now`, no change
  (LoCoMo passes none, so this can only move LME; the gain from passing the
  question date is harness, as in round 1).
- Measured on the subset; confirmed on full only if temporal questions gain
  beyond their own noise.

### 3. Context budget probe (popoto default vs harness), only if budget remains

- The 20-turn budget (about 780 tokens) predates neighbours; round 1 found 7 of
  15 multi-session misses lacked a session. One subset run at 40 turns. A gain
  is labelled popoto only if the default changes, and only if it helps both
  benchmarks.

## Landing: one PR per step

The kernel merges this task's branch as one PR, so one task is one PR. This task
lands **step 0 + step 1** as its PR when step 1 helps. That bundling is the one
departure from "each improvement its own PR", and the delivery names it with the
reason: step 0 is harness plumbing with no score of its own, and a PR of it alone
would land nothing measurable. If step 1 fails, this PR is step 0 plus the
measured result written into the plan, with the consolidation code removed.
Each later step that helps is built on its own branch stacked on this one and
pushed with `push_branch` (`valor/205f6290-step2`, …). After this PR is
squash-merged, each stacked branch is rebased onto the new main (dropping the
already-merged commits) and its tests re-run before it is offered, so its PR
holds only its own step. The delivery names each branch so the chat session can
land each as its own PR. No step is folded into another's PR.

## Out of scope

LLM extraction replacing raw turns; changing the judge prompt; per-question
tuning; a PyPI release; consolidation running automatically inside `save()` (it
stays an explicit call); time-aware retrieval and per-session caps (measured and
removed in round 1).

## Stakes

Additive fields on `DefaultMemory` and a new opt-in recipe reach every popoto user,
and a wrong number would steer Tom's next bets.

## Tests that show it works

- Step 0: `--models` selects the pair; default stays gpt-4o-mini, byte-identical
  identity block for old runs; per-model provider pin and reasoning setting sent
  in the request (fake client); unreported provider recorded, not raised; wrong
  provider still a judge error; prompt SHAs unchanged; `rejudge` agreement and
  disagreement list computed correctly from two fake artifacts.
- Step 1: a thread consolidates into facts carrying kind `"fact"`, `derived_from`
  (real source keys), speaker, date and the same agent, with no thread and no
  order value; raw turns byte-identical after; **with facts present,
  `neighbours=1` output for turns is byte-identical to the same store without
  facts**, and no fact is ever a neighbour or an anchor; re-running on an
  unchanged thread makes no LLM call and writes nothing; a changed thread
  replaces exactly the facts its state record lists (a fact already evicted is
  skipped); another agent's or another thread's turns never enter the prompt or
  the sources; out-of-range source indices are dropped and a fact with none left
  is not written; malformed JSON, an empty list or a provider exception writes no
  facts and leaves turns, old facts and state intact; a model without the kind /
  sources declarations raises `ValueError`; records saved before the new fields
  load as `"turn"` with no sources; existing `ExtractedFact` constructors and
  providers work unchanged; `derived="show"` renders facts with the `(fact)`
  marker and turns byte-identical to today; `derived="sources"` puts source turns
  and never fact text in the context, without duplicating a turn already
  selected, inside `max_tokens`; a model without the declarations assembles
  byte-identical to today under either mode; **consolidating for an agent at the
  cap evicts by the existing rule and the eviction report counts it**, as the
  docs state; the harness model declares the same fields `DefaultMemory` does;
  no LLM call happens anywhere unless `consolidate_thread` is called.
- Step 2: no `now` renders exactly as today; with `now`, past, same-day, future
  and undated memories; timezone-aware arithmetic across a DST boundary.
- Every step: full suite on DB 15 with pre-existing failures separated (the 10
  numpy-missing failures in `test_model_class_namespacing.py` reproduced on base);
  ruff, black, mypy ratchet.

## Reporting

After each landed step, a short note for the chat: subset and full scores on both
benchmarks with the paired interval and noise floor, the source of the gain, the
step's spend and the running total. The delivery carries the round-1 vs round-2
model comparison, the table of all steps (landed and removed), and total spend.

## Loops

Critique: 1 (the model reading, the capability bar and the method decide which
numbers Tom sees). Review: 1 (schema additions to `DefaultMemory` and a new
public recipe).

## Outcome (2026-12-19)

Full datasets, `muse-ember-1.1` answer + judge (OpenRouter, pinned to Meta,
reasoning `minimal`), Mem0 judge prompt, lexical, 20 turns, `neighbours=1`.
Artifacts in `tests/benchmarks/results/external/hill_climb_2026_12_round2/`.

**Models.** No OpenRouter model is named "muse-contributor". The one
contributor-tier model, `upstage/solar-pro-4-contributor`, is refused for this
key ("0 endpoints ... matching your guardrail restrictions and data policy":
the account does not allow providers that train on prompts), so the pair is
Meta's cheapest Muse model, `muse-ember-1.1`. Reasoning cannot be switched off
on it; `minimal` is pinned. Capability test: as judge it agrees with
gpt-4o-mini on 93.6% (LoCoMo) / 94.8% (LME) of round 1's final labels, stricter
by 4.4 / 1.2 points, disagreements read by hand are mostly partial lists marked
WRONG, no parse failures; as answer model it scores 79.5 / 84.0 on the subset
against gpt-4o-mini's answers' 75.2 / 72.7 under the same judge. Both roles
pass; the pair is fixed for the round.

| Step | LoCoMo | LME-S | Landed |
|---|---:|---:|---|
| round 1 final on gpt-4o-mini (reference) | 78.6 | 75.0 | — |
| 0 round 1 final on muse-ember-1.1 (re-baseline) | 79.7 | 83.8 | harness (step 0) |
| 1 consolidation, a matched fact brings in its source turns | **81.8** (+2.0 [0.4, 3.6]) | **84.8** (+1.0 [-1.2, 3.2]) | yes |
| 1 arm: fact text shown in place of turns | subset -2.5 | subset +2.0 | no, removed |
| 2 days-before-now beside each dated memory | — | subset +0.7, temporal flat | no, removed |
| 3 40 turns instead of 20 (harness) | subset +1.8 | subset 0.0 | no |

Noise floor (two identical subset runs): LoCoMo 4.3% flips, 0.7 points;
LME 2.0% flips, 2.0 points.

**Departures from this plan, as built:**

- Facts carry **no thread value**; they keep `occurred_at` (their date). For
  `DefaultMemory` the order field is `occurred_at`, so "no order value" was
  never satisfiable; with no thread a fact is neither a neighbour nor an
  anchor, which is what the tests assert (critique 2).
- Turn order: by the order field, ties by record key; turns with no order
  value are included after the ordered ones (critique 2), tested.
- The assembler option `derived` was measured and then removed: "show" lost,
  so substituting source turns is the only behaviour, with no option and no
  `(fact)` marker. Arm (c), facts only, was not run.
- `ChatExtractionProvider` reads JSON Lines and comma-separated objects as well
  as a list: on the first LME smoke run 51 of 85 replies were not a bare list.
- Cost: the LME estimate was low. LME-S has 23,443 distinct sessions (not
  ~6,600 + a few thousand), and consolidation cost about $12.2 of the $15.37
  total. The full LME confirmation started at $5.8 spent, under the $15 line;
  the run ended the round at $15.4 on the key, so no further full runs.
- No stacked step branches: steps 2 and 3 did not help, so the only PR is
  step 0 + step 1.
