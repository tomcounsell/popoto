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
- **Shape.** New recipe module `src/popoto/recipes/consolidation.py`:
  `consolidate_thread(model_class, agent_id, thread, provider)` reads the thread's
  turns in order (the existing thread / order / speaker / time declarations),
  formats them with the existing content formatter, asks an
  `AbstractExtractionProvider` for facts, and saves them as records of the same
  model with `memory_kind="fact"` and `derived_from` (source keys). Raw turns are
  never changed. Idempotent: a thread whose content hash matches its last
  consolidation is skipped; a changed thread replaces its old facts.
  `DefaultMemory` gains `memory_kind` (default `"turn"`) and `derived_from`
  (default empty), additive like round 1's fields; old records load unchanged.
- **Provider.** Reuse the extraction interface: a generic
  `ChatExtractionProvider(complete=callable)` that takes any `prompt -> text`
  function (so OpenRouter, OpenAI, Claude or a local model all work, no new
  dependency), with one fixed consolidation prompt in popoto. The harness passes
  the step-0 answer model.
- **Retrieval, measured three ways on the subset:** (a) facts retrieved and shown
  with the turns, rendered `[date] (fact) …`; (b) facts used only as extra
  retrieval keys that pull in their source turns (the LongMemEval paper's
  fact-augmented keys); (c) both. The best arm goes to full-data confirmation.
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
lands **step 0 + step 1** as its PR when step 1 helps (step 0 alone is harness
plumbing with no score change; if step 1 fails, this PR is step 0 and the
measured, removed consolidation as documentation). Each later step that helps is
built on its own branch stacked on this one, pushed with `push_branch`
(`valor/205f6290-step2`, …), and named in the delivery so the chat session can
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
- Step 1: a thread consolidates into facts carrying `memory_kind="fact"`,
  `derived_from` (real source keys), speaker, date and the same thread and agent;
  raw turns byte-identical after; re-running on an unchanged thread makes no LLM
  call and writes nothing; a changed thread replaces its facts; another agent's
  or another thread's turns never enter the prompt or the sources; a provider
  returning malformed JSON, an empty list or an exception writes no facts and
  leaves the turns intact; records saved before the new fields load as
  `"turn"` with empty sources; facts render with the `(fact)` marker and turns
  render byte-identical to today; arm (b) pulls source turns and never the fact
  text; eviction and decay treat facts like any other record; no LLM call
  happens anywhere unless `consolidate_thread` is called.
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
