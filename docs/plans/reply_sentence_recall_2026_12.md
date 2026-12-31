# Experiment: search each sentence of the drafted reply (Dec 2026)

Status: landing. It began as an experiment for discussion (Tom, 2026-12-31:
"try and see what's possible and we can discuss the tradeoffs and
opportunities"). After the report, Tom agreed to land the sentence arm with
the per-sentence searches folded into one query, re-measured on the same 100
turns. Story 19 is no longer this work's target; fact saving is a separate
task. See "Landing" at the end.

## Problem

`find_relevant()` (merged in 0ec16591, plan `meaning_search_2026_12.md`)
passes the half-relevant bar on Valor's 100 real chat turns (67-71%), but not
the story bar. Story 19's right message is never shown. Its later query
messages are short scheduling replies and an emoji that name nothing they
depend on. A follow-up test searched on the reply Valor drafted instead, and
on both. Story 19 still missed, and story 18 got worse. The drafts are long
and cover many topics, so one embedding of the whole draft is diluted.

A first-stage-only probe in that test, with no judge, searched each sentence
of the draft on its own and kept each record's best rank. Story 18's right
message then ranked 2nd, 2nd and 3rd for its three query messages. Story 19's
ranked 11th, 14th and 14th for three of its five, inside the 30 the judge
reads. The other two can't be reached this way: one right message is inside
the chat's own last 20 messages, which the harness leaves out, and the
emoji's draft is too short to reach it.

The unknown is whether the judge then picks it. The probe never ran the
judge, and in the earlier test the judge passed the right message over at
15th.

## What gets built (branch only)

1. **`sentence_arm()` in `popoto.recipes.relevance`** (Postgres only, like
   `find_relevant`).
   - `split_sentences(text) -> list[str]` splits on sentence ends (`.`, `?`,
     `!` followed by whitespace), on line breaks and on list bullets. It
     strips each piece and drops empty ones. A dot inside a token (`v1.11`,
     `e.g.`, a URL) does not split.
   - `sentence_arm(model_class, text, *, allowed=None, scope=None,
     filters=None, depth=None) -> list[str]` runs `Query.recall(sentence,
     allowed=, scope=, filters=, limit=depth)` once per sentence. That is one
     embedding call per sentence, with BM25 and the vector arm fused as
     `recall` already does. It returns record keys ordered by each key's best
     rank across sentences; ties go to the earlier sentence, then to key
     order. `depth` defaults to `Defaults.RELEVANCE_POOL`.
   - At most `Defaults.RELEVANCE_MAX_SENTENCES = 12` sentences are searched:
     the first 12, a pinned magic number, per CLAUDE.md. The eval reports how
     often the cap is hit.
   - The caller passes the result as `find_relevant(...,
     extra_arms={"reply": sentence_arm(...)})`. `find_relevant` and `recall`
     don't change: `extra_arms` already fuses a ranked key list, restricted
     by `allowed`, scope and filters.
2. **The eval harness, rebuilt and kept this time.** The harness has been
   lost with finished task folders three times, and each rebuild broke exact
   sample reproduction. The scripts, with no data, go to
   `~/Desktop/Valor/projects/popoto/recall-eval/` (private, synced to every
   Mac, outside this public repo), with a README on how to pull, run and
   delete. The rebuild follows the setup the earlier reports describe:
   - **Pool:** the project's memory records plus people's chat messages in
     their own words, each with the message it replies to. Every record is
     older than the query message. The query's own chat's last 20 messages
     are left out, and so are other chats' DMs. The pool is passed as
     `allowed=`.
   - **Store:** a scratch model with a `BM25Field` and an `EmbeddingField`
     (nomic-embed-text through Ollama), on a throwaway Postgres 18 + pgvector
     cluster in the task folder. Any Redis use is on DB 15, with
     `REDIS_URL=redis://localhost:6379/15` set before import.
   - **Turns:** 100 drawn at random from December, 50 from each project (the
     client project's read over ssh, read only; Valor's from this Mac), with
     the seed recorded in the scripts.
   - **Stories:** 18 and 19 (cases 18, 19a and 19b: eight query messages,
     one right message per story), found again in the ledgers from Valor's
     stories document. The story definitions name record ids only and stay
     outside the repo.
   - **Draft:** stand-in for the reply Valor drafts. It is the first message
     Valor sent to the same chat within an hour of the incoming one. Turns
     with no such send get no reply arm.

## Measurement

The arms run on the same 100 turns and eight story messages. Every arm's
results are judged blind, mixed together in one pass, by Claude Sonnet 5.6
with the original rubric ("would Valor need this to answer this message").
The product judge is Claude Haiku 5.5 at the shipped defaults: pool 30,
grade 3, at most 3 shown.

| Arm | First stage | Judge sees |
|---|---|---|
| A (baseline) | incoming message, as merged | incoming message |
| B (the idea) | incoming message + `sentence_arm(draft)` via `extra_arms`, weight 1 | incoming message, as now |
| C (surfaced option) | same pool as B | incoming message, with the draft added to `context` |

C exists because the judge, not the first stage, may be the last gap: at
15th, in the earlier test, the right message was in the pool and not picked.
A judge that knows what Valor is about to say can tell what that reply
depends on. C costs no extra search, only a larger judge prompt.

- **Diagnostics, no judge (free):** the first-stage rank of each story's
  right message at depth 400 for A, B, the sentence arm alone, and B with
  the sentence arm at weight 0.5 and 2.
- **Sample check:** a new seeded sample can't be matched to the earlier
  one, whose seed was lost with its folder. So A is the calibration: it
  should come out near the earlier 67-71%, and B and C are compared with A
  on the same sample, not with the old numbers.
- **The bar, read as in the earlier plan:**
  - Each story's right message is shown in the top three, past grade 3, for
    at least one of its query messages. The strict count, per query message
    with all eight listed, is reported beside it.
  - At least half of what is shown is relevant across the 100 turns.
- **Reported per arm:**
  - Turns showing anything, results shown and relevant (count and %).
  - Story results per query message.
  - Latency p50/p95, split into the incoming search, the sentence searches
    and the judge.
  - Embedding calls per turn: 1 + sentences, as a distribution, and how
    often the cap is hit.
  - Judge tokens and cost per message, and eval spend.
  - Anything that got worse against A: precision, story 18, judge errors.
- **Spend:** expected under $2. Three arms × 108 queries at about
  $0.001-0.002 each on Haiku, plus the Sonnet judging. It goes on the team
  OpenRouter key from 1Password, never printed or committed.
- **Turn budget:** each run happens inside one turn of 45 minutes or less,
  since background runs die with the turn. If time runs short, the weight
  sweep goes first, then C on the 100 turns (C stays on the stories).

## Tradeoffs the report must name

- **A draft has to exist first.** In live use recall would run twice: on
  the incoming message before drafting, then on the draft, with a revise
  step if something new is shown. That adds the second recall's latency,
  plus a possible second model pass on the reply.
- **Embedding calls grow with the length of the draft**, one per sentence
  up to the cap. Batching the embeddings (Ollama's `/api/embed` takes a
  list) or running the searches in parallel is named as an option,
  measured only if cheap.
- **The stand-in draft is a reply Valor actually sent**, so it may be better
  or worse than a first draft. 45 of the earlier 100 turns had none.

## Out of scope / no-gos

- No merge, no push to main, no PyPI release or tag. The delivery is a
  `stop.md` note with the branch pushed.
- No change to `find_relevant`'s or `recall`'s defaults or signatures.
- No client data, chat content, names or ids in the repo, tests, docs,
  commits or this plan. Pulled data, the embedding cache, per-item results
  and judgements, and the scratch cluster are deleted after the run. Only
  numbers-only summaries are kept, beside the harness.
- No governance added. The cap is product behaviour, not a check on the
  work.
- No work on the excluded last-20 window or on the emoji message. Both are
  named in the report as limits of this approach.

## Tests (made-up data; Postgres with a stub embedding provider)

In `tests/test_relevance_judge.py` (pure) and
`tests/postgres/test_postgres_relevance.py`:

- `split_sentences`:
  - Splits on `.`, `?`, `!` and line breaks, and on `-` and `•` bullets.
  - Does not split `v1.11.0`, `e.g.` or a URL.
  - Gives `[]` for empty and whitespace-only text.
  - An emoji-only text is one sentence.
  - Trailing text with no end mark is kept.
- `sentence_arm`:
  - A record found only through the second sentence appears.
  - A record ranked 1st on one sentence and 5th on another sits at its best
    rank.
  - Ties go to the earlier sentence.
  - A record outside `allowed` never appears, and `scope` is honoured.
  - Empty text returns `[]` and makes no `recall` call.
  - With 15 sentences, 12 `recall` calls are made (counted with a spy).
- `find_relevant(extra_arms={"reply": sentence_arm(...)})` with a stub
  judge brings into the judged pool a record the incoming query alone
  leaves out (the story-19 shape, with made-up text).
- The affected suites, plus ruff, black and the mypy ratchet.

## Outcome (2026-12-31)

Built `split_sentences` and `sentence_arm` on the branch. The critique's
findings went into the build:
- **Sentence rule:** a sentence ends only before a capital, a digit or a
  non-Latin character, and a bullet counts only at the start of a line.
- **Decay arm:** left out of each sentence search unless `weights=` says
  otherwise.
- **Arm C:** passes the draft in its own labelled block after the message,
  so it doesn't use the conversation slot. It never hit the 2,000-character
  cut.
- **Results:** reported on all 100 turns and on the 61 that had a draft.

Not merged.

**Harness.** Rebuilt again, and kept this time: scripts only, in Valor's
private folder. A fresh seeded December sample gave a median candidate set
of 10,294, close to the earlier ~10,000. Documents are cut at 2,000
characters, against 4,000 before, to halve embedding time.

**100 turns** (product judge Haiku 5.5; blind labels from Sonnet 5.6 on the
incoming message):

| Arm | turns showing | shown | relevant |
|---|---:|---:|---:|
| A, incoming message (as merged) | 55 | 93 | 57 (61%) |
| B, + each draft sentence, fused | 61 | 114 | 68 (60%) |
| C, B's pool, judge reads the draft | 65 | 115 | 69 (60%) |

On the 61 turns with a draft, A is 47/79 (59%), B 58/100 (58%) and C 59/101
(58%).

**Stories:** three runs each of A, B and C, and two of D, a variant that
unions each sentence's own top 3.
- **Story 18:** shown for its first query message on A and B every run,
  and on C in 1 of 3 runs.
- **Story 19:** not shown on any arm in any run.
- **Story 18, first stage:** B lifts the right message from 43rd and 44th to
  21st and 19th for the other two query messages. That is inside the pool,
  but the judge grades other records above it.
- **Story 19, first stage:**
  - Each sentence searched alone ranks the right message 10th, 12th and
    12th, which reproduces the probe.
  - The best-rank merge interleaves sentences. With *n* sentences, a 10th
    place lands near position 10*n* of the arm, and fused it ranks 67th.
  - For two of the three later query messages, the sentence that finds it
    is the 16th of a 42-sentence draft, past the 12-sentence cap.
  - A record quoting the right message word for word was shown
    occasionally, and only by the arms whose judge reads the draft (C, D).
- **Bias:** one of story 18's stand-in drafts already names the answer,
  so B and C are probably optimistic there.

**Cost per message:**
- **Embedding calls:** 1 + sentences, a median of 4 on drafted turns. The
  cap was hit on 4 of 61.
- **Sentence searches:** 3.1 s p50 and 9.9 s p95 locally. Embedding is
  0.08 s of that. The rest is SQL, one `recall` per sentence over about
  10,000 allowed keys.
- **Judge:** about $0.0012 against $0.0011, and 4.0 s against 3.8 s p50.
- **End to end:** 8.3 s p50 and 16.8 s p95 on drafted turns, against 5.2 s
  and 8.8 s.
- **Eval spend:** $1.05 by the key's usage (an upper bound: the key is shared).

## Landing (2026-12-31)

**The fold.** `PostgresBackend.recall_each(spec, texts, ...)` ranks every
sentence in one statement:
- The candidate domain (scope, filters, validity and `allowed`) is a
  `MATERIALIZED` CTE, so the allowed set is sent once, not about six times
  per sentence.
- Per sentence: a BM25 CTE, plus one `LATERAL` exact vector ranking over the
  domain, with all the sentence vectors from **one** embedding call. They are
  fused by RRF per sentence, and each record keeps its best (rank,
  sentence).
- `sentence_arm` calls it, and no longer runs one `recall` per sentence.
- A test asserts the same order as the per-sentence loop. On the real data,
  the story diagnostics at depth 400 came out identical to the loop's.

**Same 100 turns.** The re-pull was cut at the first pull's time
(2026-12-31 05:58 UTC). Document counts (9,536 and 17,910) and the median
candidate set (10,294) match. Both arms were re-run and judged blind in one
pass:

| Arm | turns showing | shown | relevant |
|---|---:|---:|---:|
| A, incoming message | 54 | 85 | 56 (66%) |
| B, + `sentence_arm` on the draft | 62 | 107 | 69 (64%) |

That is +13 relevant results; the experiment run had 68 against 57, +11. The
product judge varies run to run, so A moved too (57/93 then, 56/85 now).

**Latency** (local Postgres and Ollama):

| | sentence search p50 | sentence search p95 | end to end p50 | end to end p95 |
|---|---:|---:|---:|---:|
| Before the fold | 3.1 s | 9.9 s | 8.3 s | 16.8 s |
| After the fold | 1.9 s | 5.7 s | 7.3 s | 12.7 s |
| A, for comparison | | | 4.9 s | 8.0 s |

Embedding is 0.06 s of the sentence search. The rest is the statement,
mostly BM25 per sentence and the domain over about 10,000 keys.

**Embedding calls per drafted turn:** 2, against 1 + the number of
sentences before: one for the message and one for the whole draft.

**Spend:** $0.61 for the re-run and labels, by the key's usage (an upper bound: the key is shared).

**Review fix (same day).** As landed first, `recall_each` ranked each
sentence's arms only `limit` (30) deep, where `recall` ranks each arm
`max(limit, PG_RECALL_ARM_DEPTH)` (50) deep before cutting at `limit`. So
it was not loop-equivalent on a corpus past 30 matches per arm, and the
equivalence test's 5-note corpus could not show it. Now each arm ranks 50
deep and each sentence is cut at 30 after fusion. The test uses 125 notes
and fails on the old code. The 100 turns were not re-run: the fixed arm
ranks as the per-sentence loop did, and that loop was measured in the
experiment (68 relevant against 57). The 30-deep version measured 69
against 56. Latency was not re-measured after the fix: each arm is now 50
deep rather than 30, so expect slightly more than the 1.9 s p50.
