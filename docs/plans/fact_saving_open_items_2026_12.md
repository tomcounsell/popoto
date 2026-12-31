# Plan: save what is open and what settled it, at consolidation time (Dec 2026)

Task e384150b8b6d. Tom, popoto chat, 2026-12-31 07:00 UTC: "Sounds right to
improve fact saving as much as we try to improve retrieval", on the proposal to
stop chasing story 19 through search and catch it in the facts store. The
repository is public: this plan names no one beyond Tom, Valor and Yudame, and
the eval data never enters the repo.

## Why the fact story 19 needed was never saved

Story 19, from the recall eval (`meaning_search_2026_12.md`,
`reply_sentence_recall_2026_12.md`). In a thread, Tom asks whether Valor lacked
access to a work tracker; Valor answers that its key for the tracker is empty, so
every call fails. Tom's reply, the right message, says only "it's in the <vault>,
item id <id>, fyi this is Tom's account key because Valor doesn't have one yet".
Later messages ask "set a catch-up call when you've collected a list of all the
things that are waiting on me", "ready for a call when you are" and a 👍. The
right message never names the tracker, the key, or that a wait ended, so no
search on those later messages reaches it (outside the top 400 on both arms).

Two causes, both observed 2026-12-31:

1. **Nothing consolidates Valor's chats.** Valor's memory stores raw rows
   (instructions, answers, transcripts) and facts only when a turn records one by
   hand (`valor-record fact add`). It never calls popoto's `consolidate_thread`,
   so no fact was written from that thread at all. That part is Valor's to adopt,
   not this repo's; the report says so.
2. **popoto's consolidation, run on that thread, saves the wrong fact.** The
   thread (5 messages, Valor's two replies included) through today's
   `CONSOLIDATION_PROMPT` on `meta/muse-ember-1.1` gave 11 facts. The hand-over
   became a location fact ("Tom's <tracker> account key is in the <vault>, item
   id …") next to a stale one ("Valor does not have a <tracker> account key yet as
   of 2026-11-06"). Nothing said Valor had been waiting on Tom for it and the wait
   was over. A reader asking what still waits on Tom finds, if anything, a fact
   saying it is still missing. The prompt asks for what people "did, own, like,
   dislike, plan, decided, changed or stopped"; it never asks for what is open
   between people, or for the message that closes it.

   A probe of a revised prompt (one added rule, below) on the same thread and
   model wrote: "On 2026-11-06 Tom gave Valor the location of Tom's <tracker>
   account key …, that Valor had been waiting for to create <tracker> projects;
   the missing <tracker> key no longer waits on Tom". It also wrote an open item
   the old prompt missed ("posting the link still waits on Valor"). The stale
   "does not have one yet" fact stayed. One thread, one run: evidence the change
   can work, not a measurement.

Story 18's right message is a stated decision ("we stay in <CRM>; the command
center means the admin tools"), which today's prompt already covers
("decided"). It is measured as a check that the change does not cost it.

## What gets built

### Step 0: the measurement (harness only, private, no PR)

The recall eval lives in `~/Desktop/Valor/projects/popoto/recall-eval/`
(scripts, no data). Added there, not in the repo:

- `consolidate.py`. A popoto model on Redis DB 15
  (`REDIS_URL=redis://localhost:6379/15` before import) declaring `agent_id`
  (the project), thread, order, speaker, time, kind and sources, like
  `DefaultMemory`.
  - Turns: each project's received messages and Valor's sends, as `dump.py`
    already pulls them. `dump.py` also pulls a send's thread id when its payload
    carries one, so Valor's replies land in their thread. A Slack thread is its
    root message id. A message outside any thread joins its chat's run of
    messages, cut at a gap of 2 hours.
  - When facts exist: a thread is consolidated each time it goes quiet for
    15 minutes, over everything in it so far (as `consolidate_thread` does on a
    changed thread). The facts of that pass become visible to queries from that
    quiet point. A query sees each thread's latest pass before it.
  - Each fact is stored as a `Doc` (`f<n>`, its speaker and date), embedded like
    the messages, with its source message ids beside it.
  - Pool rule for facts: visible from its pass's quiet point, and left out when
    every source is in the query chat's excluded last 20 messages. Otherwise a
    fact would bring back what the chat already shows.
- Counts and a cost estimate (threads, passes, tokens) are printed before any
  model call. The team key auto-tops-up, so there is no cap. The spend is
  reported from the key's usage.
- Arms, each judged as merged (`find_relevant`, Haiku 5.5 judge, grade 3) on the
  8 story query messages and the same seeded 100 turns (seed 20261231):
  - **A**: messages and records only. The merged baseline, 61% on this sample.
  - **F0**: plus facts from today's prompt.
  - **F1**: plus facts from step 1's prompt.
  - **O1**: plus observations, only if step 2 is built.
- **Story hit:** in a query's top 3, the right message, or a fact whose sources
  include the right message and whose text carries what that message settled.
  The second half is read and listed in the report, fact text included.
- **Relevance:** the blind Sonnet 5.6 labels as before. Facts are labelled like
  any other result, without their kind shown.
- **Bar:** each story's right message, or its fact, is shown in the top 3 for at
  least one of its query messages, with all 8 listed. At least half of what is
  shown across the 100 turns is relevant, and not below A by more than the
  run-to-run spread (two runs of A and of the winning arm).

### Step 1: consolidation records open items and what closes them (PR 1)

`src/popoto/recipes/consolidation.py`, `CONSOLIDATION_PROMPT`. Two rules are
added before "One statement per fact". The wording below is the probe's, and
step 0's F1 iterates on it with made-up examples only:

- Keep track of what is open between people: anything someone asked for,
  offered, promised, or cannot go on without (a missing file, access, an
  answer, a decision), even when it is only implied, and who it waits on. When a
  later message gives, answers, does or drops it, write one statement that
  closes it: who gave or settled what, for whom, on what date, and that it no
  longer waits. A short reply ("it's in the shared folder", "yes, go ahead",
  "done") is often what settles it: name what it settled from the message it
  answers.
- Write what is true at the end of the conversation: a state a later message
  changed is recorded as changed, never as still current.

Nothing else changes: no new field, kind or label, no call made anywhere new.
The prompt's hash is already part of `ChatExtractionProvider.version`, so an
application's next `consolidate_thread` replaces that thread's facts once
(`test_changed_prompt_version_reconsolidates`). The CHANGELOG says so: one
re-consolidation pass per thread, the cost of a first run.

Docs: `docs/features/consolidation.md` describes what a fact records, and gains
the open-item rule with a made-up example.

### Step 2, only if step 1 leaves story 19 short: observations keep each person's open items (PR 2)

`OBSERVATION_PROMPT` gains one rule: for each person, a note of what waits on
them and what they settled, each item dated, open items first. It is built only
if F1 misses the story bar or its fact ranks below the top 3, and lands under
the same rules as step 1.

## Landing rules (each step separately)

1. Recall eval: the step's arm meets the bar above, and story 18 does not move
   from shown to not shown.
2. Benchmarks on the round-4 pair (`meta/muse-ember-1.1` answers and judge,
   reranker, observations, the inference answer prompt). Full LoCoMo and full
   LongMemEval-S with the new prompt's facts (and observations rebuilt from
   them), against round 4's final scores: LoCoMo 86.2 (noise 0.7) and
   LongMemEval-S 91.2 (noise 2.0).
   - Neither overall drops by more than its noise.
   - No category's paired 95% interval sits wholly below zero.
   - These benchmarks have little open-item talk, so flat is the expected
     result. A gain is reported, not required.
3. Iteration: wording changes are tried on the recall eval and a fixed
   LoCoMo/LME subset. The full runs come last, once per landed step.

The consolidation cache key must include the prompt. The builder checks that
`consolidation_axis.py` keys its cache on the provider's version, and fixes the
harness if it does not, so old facts are never reused. Re-consolidating all
23,443 LME-S sessions cost about $12 in round 2. The run is warmed in parallel
across turns from the on-disk cache: one run per turn, each about 45 minutes or
less, and no pytest during a run, because the plugin flushes DB 15.

Each landed step: its own PR, the result files under
`tests/benchmarks/results/external/fact_saving_2026_12/` (benchmark artifacts
only, no recall-eval data), and the plan updated with the numbers. It merges on
green CI. A step that fails its rule is reverted, and its numbers are kept in
this plan.

## Out of scope

- Valor calling `consolidate_thread` on its chats. That is Valor's side; the
  report names it as the step that makes this reach Valor.
- Any change to search, `find_relevant`, the judge, or per-sentence reply search
  (a separate follow-up).
- Consolidation running by itself on `save()`.
- New fact fields or kinds, such as a structured open/closed status.
- Prompt text naming the story's tools or wording.
- A PyPI release.

## Tests

- Existing `tests/test_consolidation.py` and `tests/test_observations.py` pass
  unchanged. The prompt keeps its placeholder, JSON shape and parse path
  (`test_chat_provider_fills_prompt_and_parses`, `test_parse_fact_list_shapes`),
  and a changed prompt re-consolidates (`test_changed_prompt_version_reconsolidates`).
- New: a fact that closes an open item comes back from a provider citing both
  the reply and the message it answers (sources `[2, 3]`). It is stored with
  both source keys, and its speaker is left empty because the sources have two
  speakers. This is the shape step 1 produces, and nothing tests it today.
- New: the default `ChatExtractionProvider().version` differs from the version
  of the old prompt text, as the CHANGELOG states.
- Step 2, if built: the same two tests for `OBSERVATION_PROMPT`.
- Behaviour beyond those is shown by the measurements (recall eval and
  benchmarks), not by tests asserting prompt wording.

## Risks

- **The fact is saved but still not found.** The query says "things waiting on
  me", and the fact says "no longer waits on Tom". Embeddings should join them,
  but the judge may still grade it below 3. F1 measures this. Step 2's per-person
  note is the fallback.
- **More facts per thread make retrieval noisier.** The relevance bar against A
  watches for this.
- **A small model over-reports "open" items** from ordinary talk. This is read
  in the F1 fact sample and shows up in the 100-turn precision.
- **The stale "does not have one yet" fact stays.** Rule 2 aims at it. If it
  persists, the closing fact still answers the question, and the report says it
  persisted.
