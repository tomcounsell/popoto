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
- **Provider pinned.** Every OpenRouter request sets `provider: {order: ["OpenAI"],
  allow_fallbacks: false}`, so `openai/gpt-4o-mini` is always served by OpenAI, never
  Azure or another upstream; the served provider is recorded per call in the artifact, and
  a call served by anyone else is a judge error, not a score.
- **Spend is measured, not estimated:** every request sets OpenRouter usage accounting
  (`extra_body={"usage": {"include": True}}`), and each call's returned `usage.cost` is
  summed into the artifact. A call whose response carries no cost is counted as *missing*
  (`cost_missing_calls`), never as $0, and the artifact's total says how many calls it
  lacks. The key's `/api/v1/key` `usage` is read before and after each run and the delta
  recorded beside the summed cost; the two are reconciled in each step note, with the
  caveat that anything else using the same key in the window inflates the delta (the
  summed per-call cost is the figure reported; a gap over 10% is explained). Expected total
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
- **Noise floor, measured.** gpt-4o-mini at temperature 0 is not fully deterministic, so
  sampling over questions is not the only noise. Step 0 runs the baseline **twice** on the
  dev subset with identical code and records the re-run disagreement rate (share of
  questions whose CORRECT/WRONG label flips) and the score difference, per benchmark and
  per category. That re-run swing is the noise floor.
- **Subset decision (whether to spend a full run).** A step goes to full-data confirmation
  when its subset gain exceeds the re-run noise floor overall, **or** on the categories it
  targets (step 1: LoCoMo temporal and single-hop, LME temporal and knowledge update;
  step 4: temporal on both; step 5: LME multi-session, LoCoMo multi-hop and open-domain),
  measured against that category's own re-run swing. LME's 150-question subset gives
  roughly ±8pp overall, larger than steps 4–5's expected +4, so the per-category reading
  is the main signal there. A step that is flat on the subset but positive on its targeted
  categories, or plausibly positive from the failure analysis, is still confirmed on full
  data while the budget allows; it is dropped on the subset only when its targeted
  categories also fall or stay inside noise.
- **Lands when** the full-dataset judged score rises on at least one benchmark by more than
  both its paired 95% interval (McNemar-style, same questions) and the measured re-run
  noise floor, and falls on neither beyond them. A step that does not help is reported and
  dropped, not landed.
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
- Re-measure the baseline: main as-is (bare), lexical, twice on the subset (the noise
  floor above), once on each full dataset.
  Expect about 45% LoCoMo / 55% LME; a gap beyond noise from the gap report is explained
  before going on.

### 1. Speaker and event time on memories (popoto)

- `DefaultMemory` gains two optional fields: `speaker` (string, default empty) and
  `occurred_at` (event time, aware-UTC datetime, default unset), distinct from the decay
  clock. Existing records load with the defaults.
- **Rendering is keyed explicitly, never by field name alone.** The benchmark never stores
  `DefaultMemory` (it builds its own per-item classes in `external_base.py`), and a user's
  model may already have a field called `speaker` or a string `occurred_at`. So the
  `content` formatter renders a speaker or a date only when told which fields hold them:
  `ContextAssembler(speaker_field=..., time_field=...)` kwargs, defaulting to the model
  class's declared `_memory_speaker_field` / `_memory_time_field` attributes, which
  `DefaultMemory` sets to `"speaker"` / `"occurred_at"` and no other model has. A record
  rendered with them reads `[2023-05-08] Alex: text` (date only when set, speaker only
  when set). A model that declares neither renders exactly as today, byte-identical, even
  if it has fields of those names. The other formats already serialize every field and do
  not change.
- `assemble()` accepts an optional `now` (aware datetime) and states the current date at
  the top of the context only when given, so relative dates in memories can be resolved.
- Harness (not popoto): the external model classes gain `speaker` and `occurred_at` plus
  the two declaration attributes; ingest sets them from the dataset; the generator
  receives the assembler's `content`-formatted context instead of bare `record.content`
  strings (`external_base.py:854` changes to collect the formatted slices).
  - **LoCoMo dates:** `datasets/locomo.py` drops `session_N_date_time` today. A parser for
    its strings (`"1:56 pm on 8 May, 2023"`) is added there, harness code, producing aware
    UTC (the dataset gives no zone; UTC is the stated choice), attached to each turn as
    `session_date`. Unparseable dates leave the field unset and are counted.
  - **LongMemEval dates:** already parsed (`_parse_session_date`); the role (user /
    assistant) becomes the speaker.
  - **`now`:** LongMemEval passes `question_date`. LoCoMo has no question date and passes
    **no** `now` (no header): its questions ask when things happened, which the memory
    dates answer, and inventing a "today" from the last session would be harness tuning.
    Passing LME's question date is a harness gain, measured with and without on the
    subset and reported separately in the step note.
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

- Relative phrases need a `now`: with LoCoMo passing none (step 1), only absolute phrases
  ("in May 2023") can filter there; relative ones are ignored, never resolved against an
  invented date. Any LME gain that depends on `question_date` as `now` is labelled harness
  in the step note, as in step 1.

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
     token budget, so an answer split over a question/answer pair is not cut in half.
     "Adjacent" is defined only by explicit fields: `ContextAssembler(thread_field=...,
     order_field=...)`. Neighbours are records with the same agent partition and the same
     thread value whose order value is the next lower / higher. `DefaultMemory` gains an
     optional `thread` string and uses `occurred_at` as its order field (a per-message
     timestamp in normal use). The harness model, whose `turn_id` is an `AutoKeyField`
     and whose turns share one session date, carries its own `session_id` and integer
     `turn_index` fields and names them. With no thread/order field declared, or a record
     missing either value, no expansion happens;
  plus a measured look at the default budget (20 items, ≈780 tokens against a 26k full
  context) and whether a token-budgeted larger k helps; the default changes only if it
  helps both benchmarks within noise on cost.
- Expected: LME multi-session +5–10, LoCoMo multi-hop/open-domain +4–7.

### 6. Cross-session consolidation (popoto), shaped spike with a cost cap

- **Reordered from the gap report's list** (it was item 4, ahead of time-aware retrieval
  and recall). Tom said to work down that list; this plan moves it last because it is the
  one step whose ingest costs real money (≈ $9 for one full LME pass against a ≈ $1
  climb per other step) and whose design benefits from steps 1 and 4 being in place
  (consolidated facts need speakers and dates). Every step note and the final delivery
  name this reordering and the reason.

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

- Step 0: OpenRouter path selected when the key is set, OpenAI otherwise; requests carry
  the provider pin (`order=["OpenAI"]`, `allow_fallbacks=false`) and usage accounting;
  served provider recorded per call, and a non-OpenAI provider becomes a judge error;
  model id and judge prompt SHA unchanged (existing pins still pass); usage/cost summed
  into the artifact from a fake client, and a response without cost is counted in
  `cost_missing_calls`, never added as 0; re-run disagreement computed correctly from two
  fake artifacts; subset flag restricts to exactly the fixture ids and is
  stable across runs; DB binding stays on 15.
- Step 1: a record saved *before* the new fields existed loads with empty speaker / unset
  `occurred_at`; `content` format byte-identical for records without them; **a
  non-`DefaultMemory` model that already has its own `speaker` field and a string
  `occurred_at` renders byte-identical to today** unless the assembler is told those
  fields; explicit kwargs override the class declaration; LoCoMo date parser on the
  fixture dialogue's strings (`"1:56 pm on 8 May, 2023"` → aware UTC), and an
  unparseable string leaves the date unset and is counted; LoCoMo runs pass no `now`; renders date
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
  respects the token budget; an adjacent-order record belonging to another agent, or to
  another thread of the same agent, is never pulled in; a record missing its thread or
  order value, or a model declaring neither field, gets no expansion; defaults unchanged unless the step
  changes them on evidence.
- Step 6: consolidated records carry source attribution and dates; raw turns untouched;
  re-running consolidation is idempotent.
- Every step: full suite (`pytest`, DB 15) with pre-existing failures separated; ruff,
  black, mypy ratchet.

## Reporting

After each landed step, a short note for the chat: subset and full scores on both
benchmarks (with the paired interval and the re-run noise floor), the source of the gain
(popoto / harness), the step's measured spend and the running total, and, while it
applies, that consolidation was moved last and why. The final delivery carries the table of all steps and the total
spend from OpenRouter's key usage; a PDF only if it runs long.

## Loops

Critique rounds: 1 (the climb's method decides which numbers Tom sees). Review rounds: 1
per PR (library schema and default output change).

## Outcome (2026-12-18)

Full datasets, gpt-4o-mini answer + judge, Mem0 judge prompt, lexical, 20 turns.
Artifacts (slimmed: memory texts dropped, every label and answer kept) in
`tests/benchmarks/results/external/hill_climb_2026_12/`.

| Step | LoCoMo | LME-S | Landed |
|---|---:|---:|---|
| 0 baseline | 45.5 | 55.2 | harness only |
| 1 speaker + event time (popoto rendering + harness ingest) | see benchmarks.md | see benchmarks.md | yes |
| 2 reference answer prompt (harness) | 67.9 | 72.2 | yes |
| 3 official LME judge (alongside) | — | 73.8 on the final answers | yes |
| 4 time-aware retrieval (query time window; oldest-first rendering) | flat / -2.0 subset | flat, temporal -7.5 subset | no, removed |
| 5 neighbours=1 | 78.6 | 75.0 | yes (opt-in) |
| 5 per-session cap | — | -4.0 subset | no, removed |

**Step 6, cross-session consolidation: cut, not attempted.** Reason: time. The
budget was not the constraint ($6.02 of the $20 cap). The fully measured steps
took the task's time; consolidation is an extraction pipeline plus ingest-time
LLM calls over 57M LongMemEval haystack tokens, and could not be shaped,
built and measured in what was left. Evidence for the next bet, from the
LongMemEval subset with neighbours: of 15 wrong multi-session answers, 8 had
every needed session in the context (the answer model failed to count or
combine) and 7 had only some (recall across sessions). Shaped next bet:
a per-agent fact layer written beside raw turns (latest value per
entity/attribute, running lists for "how many" questions), each fact keeping
its source turn, speaker and date, built with `popoto.extraction` on
gpt-4o-mini; spike on LoCoMo full plus the LME subset first (≈ $1–2), a full
LME confirmation (≈ $9 ingest) only on a subset gain. Appetite: medium.
