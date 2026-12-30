# Memory search that matches on meaning (Dec 2026)

## Why

Tom, 2026-12-30: search "has to match on meaning, not keyword", and if that is
a big lift it is a memory-system requirement for Popoto to provide, "even if it
means Popoto might have to use a LLM".

Valor's live recall searches memory with each new chat message and shows at most
three dated results that pass a relevance bar. It was tested against Popoto main
(CrossEncoderReranker over the best 50 BM25 hits) and failed. The test ran in a
harness kept outside this repo.
- **Precision:** over 100 real chat turns, 28 of the 165 results shown were
  relevant (17%). No score cutoff reaches half, and a higher cutoff makes it
  worse, because the highest scores go to look-alike messages.
- **Recall:** in one of the two stories, the message that answered the question
  never entered the 50 keyword hits, because the message that needed it used
  other words.

The capability is for any Popoto user, not only Valor: given a message, return
the few stored records that someone answering it would need. It returns nothing
when no record qualifies.

## What Popoto does today (observed in this tree)

- `BM25Field`: keyword postings. On Postgres, `keyword_search(..., allowed=)`
  restricts the search to a caller's set of record keys. Valor's recall uses
  that, because its candidates are a computed set (project, ledger, marked
  standards).
- `EmbeddingField`: a vector made on save by a provider (`popoto.embeddings`:
  Ollama, sentence-transformers, OpenAI, Voyage). On Postgres it is stored in
  `<f>__vec` with an HNSW index (`backends/postgres/search.py`), and
  `vector_search(where=)` searches it.
- `Query.recall()` (Postgres only): the BM25, vector and decay arms fused by
  weighted RRF in one statement. It takes `scope`, `filters`, `tags` and
  `extra_arms`, but **no `allowed` key set**, and neither does `vector_search`.
  So a caller that holds a computed candidate set, as Valor does, cannot use
  the vector arm today.
- `ContextAssembler(reranker=callable(query, texts) -> scores)` with
  `CrossEncoderReranker`. A reranker **only reorders**. Its scores are not
  calibrated and nothing in Popoto decides that a candidate is not relevant
  enough to show.
- `OllamaProvider` ignores `input_type`. nomic-embed-text is trained with
  `search_query: ` / `search_document: ` prefixes and is documented to need
  them.
- `consolidation.ChatExtractionProvider(complete)` is the existing pattern for
  "any chat model, no SDK dependency": the caller passes `complete(prompt) ->
  text`.

## Options, per query

| Option | Fixes recall (other words) | Fixes precision (show only what is needed) | Cost / query | Latency / query | Memory on the Mac |
|---|---|---|---|---|---|
| A. Embedding first stage (+ cross-encoder) | partly: finds paraphrase, not "the fact behind the question" | no: cosine and the cross-encoder both score likeness; the earlier test showed likeness is the precision failure | $0 local | ~20–50 ms embed + SQL | nomic via Ollama ~0.3 GB weights, ~0.5 GB resident while loaded (separate process, unloads after 5 min idle); cross-encoder in-process ~0.9 GB peak (measured in the earlier test) |
| B. LLM judge over BM25 top-N | no: the right message never reaches the pool | yes: the judge can return "none" | ~$0.0006 (Haiku 5.5, ~5k tokens in, ~200 out at $0.10/$0.50 per M) | ~1–2 s (assumed; measured in build) | none (API) |
| C. LLM query rewrite + BM25 | yes, for vocabulary gaps | no | +~$0.0002 | +~1 s | none |
| **D. Hybrid: BM25 + embedding fused (existing `recall`) → LLM judge picks ≤3** | yes (vector arm) | yes (judge, with "none" allowed) | ~$0.0006 | ~1–2 s | ~0.5 GB (Ollama nomic), only while loaded |

**Pick D.** It is the only option that addresses both failures. Its first stage
is code Popoto already ships, which shrinks the lift: what is new is the
`allowed` restriction, the judge, and the call that ties them together. C is
held in reserve as a fallback, in Measurement, used only if a story's right
message misses D's pool.

**Where the models run.**
- **Embeddings: locally,** with nomic-embed-text through Ollama. It is already
  pulled on this Mac (274 MB). The other Macs need `ollama pull
  nomic-embed-text`, which is Valor's side to roll out.
  - No new vendor sees the text.
  - Footprint ~0.5 GB while loaded, in Ollama's process, not Valor's.
  - An API embedding (OpenAI, Voyage) would cost nothing in memory, but it
    would send client chat to a vendor that does not see it today.
- **Judge: Claude Haiku 5.5 through the Anthropic API.** Every Valor turn
  already goes to that vendor, so it adds no new data processor. A local
  judge (granite 3B, 2.1 GB) costs four times the embedding model's memory, at
  far lower quality, and was rejected.
- **Popoto takes no SDK dependency for either.** The judge takes
  `complete(prompt) -> text`, as consolidation does. The embedding provider is
  the model's configured one.

**The assumption this rests on most** (pre-mortem: it shipped and failed
because…) is that a Haiku-sized judge, seeing the message and about 30
candidates, agrees with a careful reader about what is *needed* at least half
the time. If it does not, raising the grade bar and then a larger judge model
are the fallbacks; Measurement gives the order.

## What will be built

1. **`allowed=` on the Postgres vector arm and on `recall`.**
   - `vector_search(..., allowed=)`, `PostgresBackend.recall(..., allowed=)`
     and `Query.recall(..., allowed=)` take record keys (or `RecordId`s),
     with the same semantics as `keyword_search(allowed=)`.
   - The set restricts every arm: BM25, vector, decay and `extra_arms`.
   - An empty list returns `[]`, and `None` means unrestricted.
   - On the HNSW path the restriction is applied in the arm's predicate, and
     the existing recall guard (an exact re-run when HNSW returns too few rows)
     still covers it.
2. **`popoto.recipes.relevance`** (new module).
   - `LLMRelevanceJudge(complete, prompt=RELEVANCE_PROMPT)`:
     - **One model call per query.** The call sees the message, optional
       recent context, `now`, and the numbered candidates, each with its date
       and, when the model declares one, its speaker.
     - **A grade per candidate:** 0 not related, 1 related but not needed,
       2 helpful, 3 needed to answer. The reply is parsed from a JSON list.
     - **It is reranker-compatible.** `__call__(query, texts) -> list[float]`,
       so `ContextAssembler(reranker=judge)` works on either backend.
     - **On a reply it cannot read,** it raises `RelevanceJudgeError` and never
       returns a guess, the same as `ConsolidationError`.
     - **Candidate text is truncated** to a pinned length in `Defaults`, not a
       kwarg (CLAUDE.md: numeric constants are pinned).
   - `find_relevant(model_class, query, *, judge, allowed=None, scope=None,
     filters=None, context=None, now=None) -> list[(instance, grade)]`:
     - **First stage:** `Query.recall(query, allowed=…, limit=POOL)`, BM25 and
       vector fused by RRF.
     - **Second stage:** the judge, keeping grade ≥ `Defaults.RELEVANCE_MIN_GRADE`.
     - **Result:** at most `Defaults.RELEVANCE_LIMIT` (3), best grade first,
       with first-stage rank breaking ties. It returns `[]` when nothing passes,
       and that is the behaviour that fixes precision.
     - **Defaults** for the pool (30), the grade bar (2) and the limit (3) are
       set from the measurement below and pinned in `Defaults`.
     - **Postgres only,** as `recall` is, and it raises
       `BackendCapabilityError` on Redis. Redis users get the judge through
       `ContextAssembler(reranker=)`.
3. **`OllamaProvider` task prefixes for nomic models,** landed **only if the
   measurement shows a gain.**
   - It is opt-in (`OllamaProvider(..., task_prefixes=True)`), because turning
     it on changes the vectors stored records already hold.
   - The provider's model identity includes the flag, so the `<f>__model`
     column tells stored vectors apart and a backfill re-embeds them.
4. **Docs and release.**
   - `docs/features/hybrid-retrieval.md` gains a "Relevant recall" section:
     what it costs per query, where the models run and their footprint, and a
     worked example with made-up records.
   - CHANGELOG `[Unreleased]` → `1.11.0`, with the version bumped in
     `pyproject.toml` and `setup.cfg`.
   - 1.11.0 also ships what is already on main, including the Django
     login-code change marked **Breaking**. The project has shipped breaking
     changes in minor releases before (1.9.0), and Valor does not use that
     helper.

## Out of scope (no-gos)

- Valor's side: ingesting chat messages into a Popoto model, adding an
  `EmbeddingField` to Valor's `Record`, backfilling its store, rolling Ollama
  out to the other Macs, and rendering results. Tom takes these.
- Redis-backed `find_relevant` (no hybrid `recall` on Redis today).
- Any change to `ContextAssembler`'s default path, `DefaultMemory`'s fields or
  the benchmark harnesses (LoCoMo / LongMemEval).
- Popoto depending on an LLM SDK. Callers wrap their own client.
- Client data or chat content in the repo, tests, docs, commits or PR. The
  measurement harness and its data stay in the task folder, outside the repo,
  and the turn data is deleted after the run.
- Adding governance. The relevance bar is product behaviour, not a check on
  the work.

## Measurement (Valor's harness, same bar)

Harness: a copy of the earlier test's `eval/` (stories + 100 turns), kept in this
task's folder outside the repo, changed to call Popoto's code instead of its own
BM25.
- **Data.** Re-pull both projects' messages and records with `eval/dump.py`
  (the client project's over ssh, as before), into the task folder. Delete the
  pulled data when the numbers are in.
- **Store.** Load the docs into a scratch Popoto model on a throwaway Postgres
  cluster with pgvector, in the task folder: `BM25Field` and `EmbeddingField`
  over message text plus its replied-to context, as before.
- **Search.** Each query's pool, computed as before (older than the query, not
  the chat's last 20, no other DMs), is passed as `allowed=`.
- **Same 100 turns.** Cut the re-pulled data at the first dump's last message,
  then re-run the old pipeline with the same seed. If it reproduces the stored
  baseline (61 turns showing, 165 shown above 0), the sample is identical and
  the earlier relevance labels carry over by turn and record. If it does not,
  re-judge the old pipeline's results too, so both sides are judged in the
  same pass.
- **Judging.** New results are judged blind: no scores, no system label, mixed
  with the other arms' results. A separate pass uses the original rubric
  ("would Valor need this to answer this message"). The product's judge is
  Haiku with Popoto's own prompt; the eval judge is a different, stronger
  model, so the system is not grading itself.
- **Bar.**
  - Story 18 and story 19 (cases 19a and 19b) each have their right message
    among what is shown (top 3, past the bar) for at least one of their query
    messages. All 8 queries are reported.
  - Across the 100 turns, at least half of what is shown is relevant.
  - Also reported, not gated: turns showing anything, relevant results shown
    (against 28 before), per-query latency (p50/p95), cost per query, and the
    embedding process's resident memory.
- **Arms, in order, stopping at the first that passes:**
  1. D with pool 30 and grade bar 2.
  2. Bar 3.
  3. With prefixes on (item 3).
  4. A story miss in the pool: add C, an LLM rewrite of the message into
     1–2 search phrasings fused as an `extra_arms` entry, which `recall`
     already supports.
  5. Judge Claude Sonnet 5.6, about 20× the cost per query, with the cost
     stated.

  Each arm runs inside one turn of 45 minutes or less, since background runs
  die with the turn. Expected spend is under $3.
- **If no arm passes:** the capability still lands, opt-in and additive. The
  report gives the best arm's numbers and says plainly that the bar was not
  met. Wiring it into live recall is Tom's call on the Valor side.

## Tests (in `tests/`, made-up data only)

- **`allowed=` on Postgres** (`tests/postgres/test_postgres_search.py`):
  - **Restriction:** vector_search and recall with `allowed` return only
    listed keys, and the BM25, vector and decay arms are each restricted.
  - **Edge cases:** an empty list gives `[]`, and `None` gives the old
    results unchanged.
  - **HNSW path:** with the exact-scan threshold lowered, the HNSW path
    respects `allowed`, and the guard re-runs exactly when the allowed set
    starves HNSW.
  - **Composition:** `allowed` combines with `scope` and `filters` (AND).
  - **Key forms:** a key the model does not hold is ignored, and `RecordId`
    and string keys are both accepted.
- **The judge** (`tests/test_relevance_judge.py`, using a stub `complete`):
  - **The prompt it sends:** it holds every candidate numbered, with dates,
    speaker when declared, `now` and context.
  - **Reading the reply:**
    - Grades are parsed, including a fenced JSON reply.
    - Missing indices grade 0.
    - Out-of-range and duplicate indices are ignored.
    - Unreadable text raises `RelevanceJudgeError`.
  - **Reranker use:** it works as `ContextAssembler(reranker=judge)` on
    Redis.
  - **Limits:** candidate truncation is applied, and an empty candidate list
    makes no model call.
- **`find_relevant`** (`tests/postgres/test_postgres_relevance.py`, using a
  stub embedding provider and a stub judge):
  - **Returns:**
    - Only grades at or above the bar.
    - At most 3, ordered by grade then first-stage rank.
    - `[]` when every candidate is below the bar, and `[]` without a judge
      call when the pool is empty.
  - **Scoping:** archived or out-of-scope records, and other agents' records
    under `scope`, never reach the judge, and `allowed` is honoured.
  - **The paraphrase case:** a record sharing no token with the query is
    found through the vector arm, which is the story-19 shape with made-up
    text.
  - **Errors:** a raising judge propagates, and calling it on a Redis-bound
    model raises `BackendCapabilityError`.
- **The Ollama prefixes, if item 3 lands:** with the flag off the payload is
  unchanged, with it on the query and document prefixes are applied, and the
  model identity differs between the two.
- **Existing suites:** existing recall, search and assembler tests whose
  assumptions move are updated. The full suite, `ruff`, `black --check` and
  the mypy ratchet all run.

## Delivery

- **The PR:** on `valor/3258cb21`, holding items 1–4 and the version bump, and
  merged by the kernel on green.
- **The release:** `v1.11.0` is tagged on the merge commit, which triggers
  `release.yml` and publishes to PyPI.
  - This task can only push branches. The delivery therefore names the tag
    push as the one step for the #valor-dev session.
  - Until the tag is pushed, Valor can pin the merge commit:
    `popoto[postgres] @ git+https://github.com/tomcounsell/popoto@<sha>`.
- **The report to #valor-dev:**
  - The numbers against the bar, per arm.
  - The cost and latency per query, and the memory footprint.
  - The release or the pin.
  - What Valor has to add on its side.
