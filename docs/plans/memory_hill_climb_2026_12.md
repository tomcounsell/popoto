# Plan: hill-climb popoto's judged memory scores (LoCoMo, LongMemEval-S), 2026-12

Task 669a3126be2e. Tom (popoto chat, 2026-12-18): "You have the green light to hill climb
the benchmarks. Use the cheapest models on openrouter or Claude subscription or local
tools/models to keep testing costs minimal." Builds on the gap report
(`docs/plans/sota_memory_gap_2026_12.md`, commit 494052f0; PDF of 2026-12-18).

## Starting point (checked)

- `tests/benchmarks/run_external.py --judged` runs retrieve → generate → judge for `locomo`
  and `longmemeval-s`. `tests/benchmarks/judge.py` pins `gpt-4o-mini` as judge and
  generator at temperature 0 with Mem0's `ACCURACY_PROMPT` (SHA pinned in
  `test_judged.py`) and talks to OpenAI directly through `openai.OpenAI()`.
- The generator sees bare `content` strings (`external_base.py:854` collects
  `retrieved_contents`), never the speaker or the session date, and the LongMemEval
  `question_date` never reaches it. The 60.5% / 63.2% "speaker + date" figures came from
  an uncommitted wrapper; main still measures the 45.2% / 55.0% arm.
- `DefaultMemory` (`src/popoto/recipes/default_memory.py`) has no speaker and no event
  time; its only timestamp is the decay clock. `format_content` and the other formatters in
  `context_assembler.py` render only what the record holds. Fields absent from a stored
  hash load as their declared default (`models/encoding.py:784`), so adding optional
  fields does not break records already written.
- Failure profile (gap report): retrieval finds the right LongMemEval session in the top
  10 for 98% of questions; losses are multi-session aggregation (45% correct), temporal
  arithmetic (48%), preference (30%); LoCoMo open-domain/multi-hop also miss evidence
  (top-10 evidence 38–49%) at a 20-turn budget.
- `openai` is not installed in `.venv`; `pip install -e .[openai]` (developer parity).
  `OPENROUTER_API_KEY` works; its `/api/v1/key` endpoint reports cumulative spend.

## Models and spend (fixed for the whole climb)

- **Answer model and judge: `gpt-4o-mini`, unchanged, called through OpenRouter**
  (`openai/gpt-4o-mini`, $0.15 / $0.60 per M tokens). It keeps every step comparable with
  the gap report and with the 2025 Mem0/Zep tables that used the same model. Cheaper
  options (gpt-4.1-nano, gemini-2.5-flash-lite, $0.10/$0.40) would save about $0.2 a full
  run and lose that comparability; not worth it. The Claude subscription and local models
  are not used for the scored runs: thousands of calls per run, rate limits, and a
  different model would break comparability. A local model may be used for free
  development smoke runs only, never for a reported number.
- **Spend is measured, not estimated:** each call's OpenRouter `usage.cost` is summed into
  the artifact, and the key's `usage` is read before and after each run. Expected total
  under $10; hard cap **$20** for the whole task. Reaching $15 stops new full runs and
  the remaining steps are reported as not confirmed.
- All runs: `POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15` set in the command
  before Python starts; `redis-cli -n 0 dbsize` recorded before and after each batch.

## Method

- **Fixed dev subset, chosen once, before any change:** LoCoMo 400 scored questions and
  LongMemEval-S 150 questions, stratified by category, seed 0 (`--sample stratified
  --seed 0`), the question ids written to `tests/benchmarks/fixtures/hill_climb_subset.json`
  and reused by every step. Each step is iterated on the subset; a step that gains on the
  subset is confirmed on both full datasets before it lands.
- **Lands when** the full-dataset judged score rises on at least one benchmark by more than
  its noise (paired comparison on the same questions; report the 95% interval) and falls on
  neither beyond noise. A step that does not help is reported and dropped, not landed.
- **Each landed step is its own PR** (own branch, stacked on the previous one, pushed with
  `push_branch`), with tests, the docs it touches, and the subset + full scores and spend in
  its description. Each step's report labels where the gain comes from: **popoto** (the
  library a user installs) or **harness** (prompt, judge, what the benchmark passes in).
- **No tuning to the questions.** No question text, gold answers, category labels or
  question ids reach anything but the scorer; prompts and code are written from the failure
  *classes* and read against generic agent-memory use. The subset is a development set; the
  full-dataset confirmation is the number reported.

## Steps

### 0. Harness: endpoint, usage, subset, re-measured baseline (harness, no score change)

- `judge.py`: `build_openai_client()` uses OpenRouter when `OPENROUTER_API_KEY` is set
  (base URL `https://openrouter.ai/api/v1`, model id mapped `gpt-4o-mini` →
  `openai/gpt-4o-mini`), else OpenAI as today. The pinned model strings and the judge
  prompt SHA do not change; the artifact's judge identity gains the endpoint. The adapter
  returns token usage and cost, and the run artifact totals them (replacing the assumed
  `estimate_cost` figures in the artifact with measured ones; the estimator stays for
  `--dry-run`).
- Subset fixture and a `--subset hill_climb` flag that restricts a run to it.
- Re-measure the baseline on the subset and the full datasets: main as-is (bare), lexical.
  Expect about 45% LoCoMo / 55% LME; a gap beyond noise from the gap report is explained
  before going on.

### 1. Speaker and event time on memories (popoto)

- `DefaultMemory` gains two optional fields: `speaker` (string, default empty) and
  `occurred_at` (event time, datetime/epoch, default unset), distinct from the decay
  clock. Existing records load with the defaults.
- `ContextAssembler`'s `content` format renders a record that carries them as
  `[2023-05-08] Alex: text` (date only when set, speaker only when set); records
  without them render exactly as today (byte-identical; existing tests hold). The other
  formats already serialize every field.
- `assemble()` accepts an optional `now`/current date and states it at the top of the
  context when given, so relative dates in memories ("last Saturday") can be resolved.
- Harness: the external model classes gain the same two fields, ingest sets them from the
  dataset (LoCoMo `session_N_date_time` and speaker; LongMemEval session dates and role),
  and the generator receives the assembler's formatted context instead of bare
  `content` strings, plus LongMemEval's `question_date`. Passing the question date is a
  harness gain and is reported separately in the step note (measure with and without on
  the subset).
- Expected: about +15 LoCoMo, +8 LME (measured by the wrapper in the gap report).

### 2. Reference answer prompt (harness, plus docs for users)

- Replace `ANSWER_GENERATION_PROMPT` with a reference prompt for answering from memories:
  memories carry dates and speakers; resolve relative dates against the memory's date;
  combine all relevant memories (count, list, compare across them); state the latest value
  when memories conflict; answer from the closest evidence and say "not in memory" only
  when nothing relevant is present. Its SHA is recorded as today. The judge prompt is not
  touched.
- The same prompt goes into the agent-memory docs as the recommended way to feed
  assembled memories to a model, so users get the gain too.
- Label: **harness** gain. Expected: about +10 LoCoMo (400-question probe, 59.8 → 69.8).

### 3. Official LongMemEval judge, reported alongside (harness, no accuracy change)

- Add LongMemEval's official per-question-type judge prompts (from the LongMemEval repo,
  verbatim, SHA pinned) as a second, reported-alongside score for `longmemeval-s`. Judge
  model `gpt-4o` as the official protocol uses (~$0.5 per full run, judgments only), so
  popoto reads against the 2026 tables. The headline climb stays on the Mem0 judge.

### 4. Time-aware retrieval (popoto)

- When the query names a time ("last week", "in May", "before the move", "how many days
  between"), `ContextAssembler` boosts or filters records by `occurred_at` relative to
  the given `now`, and orders the assembled context chronologically when `occurred_at`
  is present (so date arithmetic reads in order). Date phrase parsing uses a small
  deterministic parser (stdlib, or `dateparser` if already a dependency; no new dependency
  without saying so in the PR). No LLM in retrieval.
- Expected: LME temporal +10–15 (≈ +4 overall), LoCoMo temporal +5–10.

### 5. Recall for aggregation questions (popoto)

- The failures here are multi-session questions that need every mention, not the top few.
  Two generic retrieval changes, each measured on the subset on its own:
  a) **session diversity** in selection: cap records per session/thread in the top-k so
     one session cannot crowd out others (MMR-style, over a `thread` / session key the
     record carries, opt-in field on `DefaultMemory` alongside step 1's);
  b) **neighbour expansion**: include the adjacent turn(s) of a retrieved turn within the
     token budget, so an answer split over a question/answer pair is not cut in half;
  plus a measured look at the default budget (20 items, ≈780 tokens against a 26k full
  context) and whether a token-budgeted larger k helps; the default changes only if it
  helps both benchmarks within noise on cost.
- Expected: LME multi-session +5–10, LoCoMo multi-hop/open-domain +4–7.

### 6. Cross-session consolidation (popoto), shaped spike with a cost cap

- The largest gap (multi-session aggregation, preference), and the core of Hindsight's
  and Zep's design. Appetite: what is left of the task after steps 0–5, and at most $8 of
  the cap. Shape: a write-time (or `memory_lifecycle` batch) step that keeps per-entity /
  per-topic fact records beside raw turns (latest value, running list, user preference
  statements), attributed to their source turns and dates, using the existing
  `popoto.extraction` path with `gpt-4o-mini`. Ingest is the cost: LongMemEval-S is
  ≈ 57M haystack tokens (≈ $9 at gpt-4o-mini), so the spike measures LoCoMo full plus the
  LME subset only; a full LME confirmation is a question to Tom with the measured cost,
  not a run this task makes on its own.
- Lands only if it gains beyond noise; otherwise the spike's findings go in the final
  report as the shaped next bet.

## Out of scope

- LLM extraction replacing raw turns (gap item 7); changing the judge prompt or the judge
  model of the headline score; a different answer model for the climb; a PyPI release;
  `docs/benchmarks.md`'s published-numbers table beyond adding the new judged rows;
  running competitors' systems; the subconscious benchmark.

## Stakes

Library changes to `DefaultMemory`'s schema and `ContextAssembler`'s default output reach
every popoto user; a wrong number would steer Tom's next bets. Fields are additive and
default-preserving, so stored data is not migrated.

## Tests that show it works

- Step 0: OpenRouter path selected when the key is set, OpenAI otherwise; model id and
  judge prompt SHA unchanged (existing pins still pass); usage/cost summed into the
  artifact from a fake client; subset flag restricts to exactly the fixture ids and is
  stable across runs; DB binding stays on 15.
- Step 1: a record saved *before* the new fields existed loads with empty speaker / unset
  `occurred_at`; `content` format byte-identical for records without them; renders date
  only, speaker only, both; timezone handling of `occurred_at` (aware UTC, as the
  datetime field rules say); `now` header present only when passed; another agent's
  records never appear; eviction and decay unaffected by the new fields. Harness ingest
  sets both fields for LoCoMo and LME (fixture dialogues), and the generator receives the
  formatted context.
- Step 2: prompt SHA recorded; judge SHA unchanged.
- Step 3: official prompts verbatim (SHA pinned), selected per question type including
  abstention items; Mem0-judge headline unaffected.
- Step 4: date phrases parsed relative to `now` (relative, absolute month/year,
  "N days ago", unparseable → no filter); records without `occurred_at` are never
  dropped by a time filter; chronological ordering only when every record has a time.
- Step 5: per-session cap holds and back-fills when sessions run out; neighbour expansion
  respects the token budget and agent isolation; defaults unchanged unless the step
  changes them on evidence.
- Step 6: consolidated records carry source attribution and dates; raw turns untouched;
  re-running consolidation is idempotent.
- Every step: full suite (`pytest`, DB 15) with pre-existing failures separated; ruff,
  black, mypy ratchet.

## Reporting

After each landed step, a short note for the chat: subset and full scores on both
benchmarks (with intervals), the source of the gain (popoto / harness), the step's spend
and the running total. The final delivery carries the table of all steps and the total
spend from OpenRouter's key usage; a PDF only if it runs long.

## Loops

Critique rounds: 1 (the climb's method decides which numbers Tom sees). Review rounds: 1
per PR (library schema and default output change).
