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
| B. LLM judge over BM25 top-N | no: the right message never reaches the pool | yes: the judge can return "none" | ~$0.0006 (Haiku 5.5, ~5k tokens in, ~200 out at $0.10/$0.50 per M) | ~1–2 s (assumed) | none (API) |
| C. LLM query rewrite + BM25 | yes, for vocabulary gaps | no | +~$0.0002 | +~1 s | none |
| **D. Hybrid: BM25 + embedding fused (existing `recall`) → LLM judge picks ≤3** | yes (vector arm) | yes (judge, with "none" allowed) | ~$0.0006 | ~1–2 s | ~0.5 GB (Ollama nomic), only while loaded |

Prices are Anthropic's first-party list prices for `claude-haiku-5-5` ($0.10 in,
$0.50 out per million tokens, prompts up to 100K) and `claude-sonnet-5-6` ($2 /
$10), from the claude-api skill's model table (cached 2026-12-10). Token counts
and latencies above are **estimates**. The report quotes cost as measured token
counts (from each response's `usage`) times those prices, and latency as measured
p50/p95.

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
     and `Query.recall(..., allowed=)` take record keys (or `RecordId`s,
     normalised by `.canonical` as `keyword_search` does). An empty list
     returns `[]`, and `None` means unrestricted.
   - **A hard predicate, not a window.** `allowed` is ANDed into `cond`
     (`"_pk" = ANY(%s::text[])`), so it bounds the domain of every arm: BM25,
     vector, decay and `extra_arms`, and the HNSW re-filter. There is **no
     fetch window**. This differs on purpose from `keyword_search(allowed=,
     fetch_cap=)`, which keeps only the allowed records among the best
     `max(limit, fetch_cap)` overall (search.py:1266-1270). Copying that
     window would bring back the reported failure: the right record exists,
     but outside the overall top window.
   - **The narrow-table scope shortcut is switched off when `allowed` is
     given.** `_exact_sql` and `_embedded_count` filter only on the narrow
     table's `scope` when a `scope_key` is set (search.py:992-993, 1054-1055).
     `recall` sets `scope_only` whenever filters and tags are empty and the
     model has no TTL. So with `allowed`:
     - `recall` forces `scope_only = None`;
     - `vector_search` passes `scope_key = None`;
     - both take the `cond` path, so neither the exact arm nor the embedded
       count can ignore `allowed`.
   - **HNSW: `_vector_arm` takes the final condition.** Today
     `_vector_arm` rebuilds `cond` from `where` alone (search.py:1392), and
     recall's HNSW path calls it with `where=where` (search.py:1724-1732).
     So HNSW would rank the top `depth` over the scope, not the allowed set,
     and the `a_vec` CTE (search.py:1741-1748) would apply `allowed` only
     afterwards: the window this plan forbids. The recall guard
     (`len(rows) < min(limit, embedded)`, search.py:1422) would not fire
     either, because `embedded` is the allowed-restricted count while HNSW
     returns a full `depth`. The fix:
     - `_vector_arm` gains `cond: Optional[tuple[str, list]] = None`. When
       given, it is used **instead of** `_cond_text(where)` in the embedded
       count, the HNSW statement's `WHERE` and the exact statement.
     - `recall` passes its final `(cond, cond_params)`: scope, filters,
       tags, the validity gate and `allowed`.
     - `vector_search` builds `cond` from `where` plus `allowed` the same way
       (a shared helper, `_allowed_cond(ts, cond, params, allowed)`) and
       passes it with `scope_key=None`.
     - With the restriction inside the HNSW statement, its row count and
       `embedded` measure the same set, so the guard fires when the allowed
       set starves HNSW (iterative scan returning too few), as designed.
   - **A pre-existing bug fixed along the way.** The same rebuild already
     drops recall's validity gate on the HNSW path: the gate is ANDed into
     `cond` (search.py:1662-1672), but `_vector_arm` recomputes `cond` from
     `where`, so the HNSW ranking ignores validity and the `a_vec` post-filter
     windows it. A record closed by validity can push a valid one out of the
     vector arm's top `depth`. Passing the final `cond` fixes it too. It gets
     its own test and is named in the delivery.
   - **`Query.recall` also exposes `extra_arms`** (`{name: [key, …]}` with a
     weight in `weights`), passed straight to `PostgresBackend.recall`, which
     already takes it. `find_relevant` passes it through too, so measurement
     arm 4 (the query rewrite) can run as written.
   - **Cost of a large set.** Valor's candidate set can run to thousands of
     keys. `recall` binds `cond_params` several times per statement (the
     in-scope filter, the embedded count twice, each extra arm, the HNSW
     re-filter), so the array is sent about six times. The harness measures
     p50/p95 with the real pool sizes. If it matters, the docs say so; binding
     it once in a CTE is the fix, made only if it is measured to matter.
2. **`popoto.recipes.relevance`** (new module).
   - `LLMRelevanceJudge(complete, prompt=RELEVANCE_PROMPT)`:
     - **One model call per query.** The call sees the message, optional
       recent context, `now`, and the numbered candidates, each with its date
       and, when the model declares one, its speaker.
     - **A grade per candidate:** 0 not related, 1 related but not needed,
       2 helpful, 3 needed to answer. The reply is parsed from a JSON list.
     - **It is reranker-compatible.** `__call__(query, texts) -> list[float]`,
       so `ContextAssembler(reranker=judge)` works on either backend. On that
       path the judge gets only the query and the texts: no dates, speaker,
       `now` or context. The prompt then leaves those lines out, which is the
       stated default for a judge called without them, and the candidates are
       numbered texts only. `ContextAssembler._rerank` **only reorders**, so a
       grade of 0 never drops a record there. Redis users get better ordering
       through the reranker path, not the precision fix. The docs and the
       delivery say so.
     - **On a reply it cannot read,** it raises `RelevanceJudgeError` and never
       returns a guess, the same as `ConsolidationError`.
     - **Candidate text is truncated** to a pinned length in `Defaults`, not a
       kwarg (CLAUDE.md: numeric constants are pinned).
   - `find_relevant(model_class, query, *, judge, allowed=None, scope=None,
     filters=None, extra_arms=None, weights=None, text_field=None,
     context=None, now=None) -> list[(instance, grade)]`:
     - **What the judge sees of each candidate:**
       - *Text:* the field `text_field` names. If it is not given, the
         `source` of the model's `BM25Field`, else that of its
         `EmbeddingField`. A model with neither, or with a `text_field` it
         does not have, raises `ValueError`.
       - *Date and speaker:* the fields the model declares as
         `_memory_time_field` and `_memory_speaker_field`, resolved as
         consolidation's `_declared()` resolves them (the attribute names a
         field the model has). This is the convention `ContextAssembler` and
         consolidation already use, and `DefaultMemory` declares both.
       - *Rendering:* through the assembler's `_serialize_record`, as
         consolidation's `render_turns` does: `[n] [2026-11-06 Fri] Alex:
         text`. A model that declares neither renders text only. A field
         that is merely named `speaker` but not declared is not used.
       - The harness's scratch model declares both, with text in a `content`
         field that its `BM25Field` and `EmbeddingField` both source.
     - **First stage:** `Query.recall(query, allowed=…, limit=POOL)`, BM25 and
       vector fused by RRF.
     - **Second stage:** the judge, keeping grade ≥ `Defaults.RELEVANCE_MIN_GRADE`.
     - **Result:** at most `Defaults.RELEVANCE_LIMIT` (3), best grade first,
       with first-stage rank breaking ties. It returns `[]` when nothing passes,
       and that is the behaviour that fixes precision.
     - **Defaults** for the pool (30), the grade bar (2) and the limit (3) are
       set from the measurement below and pinned in `Defaults`.
     - **Postgres only,** as `recall` is, and it raises
       `BackendCapabilityError` on Redis. Redis users can use the judge as a reranker (ordering only, above) through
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
     `pyproject.toml` only. `setup.cfg` has no version field, and
     `__version__` comes from package metadata.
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
  - **Stories, as the harness's `stories.py` defines them:** three cases
    (18, 19a, 19b), eight query messages in all, one right message for story
    18 and one for story 19 (shared by 19a and 19b). The brief's "both right
    messages in the top three" is read as: each story's right message is
    shown (top 3, past the bar) for at least one of that story's query
    messages, since recall runs on every message and one showing is enough
    to prevent the mistake. The stricter count (shown for every query
    message, per case) is reported beside it, all eight queries listed, so
    Tom can read it either way.
  - Across the 100 turns, at least half of what is shown is relevant.
  - Also reported, not gated: turns showing anything, relevant results shown
    (against 28 before), per-query latency (p50/p95, measured, with the first
    stage and the judge timed apart), the allowed-set size per query, cost per
    query (measured tokens × the prices above), and the embedding process's
    resident memory.
- **Arms, in order, stopping at the first that passes:**
  1. D with pool 30 and grade bar 2.
  2. Bar 3.
  3. With prefixes on (item 3).
  4. A story miss in the pool: add C, an LLM rewrite of the message into
     1–2 search phrasings, each searched with `keyword_search(allowed=)` and
     fused as an `extra_arms` entry through `find_relevant(extra_arms=)`
     (item 1 exposes it).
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
    listed keys, and the BM25, vector, decay and `extra_arms` arms are each
    restricted.
  - **No window:** an allowed record that ranks below
    `PG_RECALL_ARM_DEPTH` (for recall) and below `SCOPED_SEARCH_FETCH_CAP`
    (for vector_search) corpus-wide, under many better unlisted records, is
    still returned.
  - **Edge cases:** an empty list gives `[]`, and `None` gives the old
    results unchanged.
  - **Allowed AND scope**, on a model with scope columns (a partitioned
    `DecayingSortedField`), with filters and tags empty so the old code would
    take the narrow-table shortcut:
    - on the exact path, and on the HNSW path with the exact-scan threshold
      lowered;
    - only listed keys within the scope come back, a listed key in another
      scope does not, and the embedded count reflects `allowed`.
  - **No window on the HNSW path:** with the exact-scan threshold lowered
    (so HNSW is taken), for both `recall` and `vector_search`, an allowed
    record ranked below `PG_RECALL_ARM_DEPTH` corpus-wide, under many closer
    unlisted records, is still returned.
  - **HNSW guard:** the guard re-runs exactly when the allowed set starves
    HNSW.
  - **Validity on the HNSW path (the pre-existing bug):** on a model with a
    `ValidityField`, with HNSW forced, `depth` closed records nearer the query
    than a valid one do not push the valid one out of recall's results. It
    fails on the current code.
  - **Composition:** `allowed` combines with `filters` (AND).
  - **Key forms:** a key the model does not hold is ignored, and `RecordId`
    and string keys are both accepted.
  - **`Query.recall(extra_arms=)`:** an extra arm's keys are fused and are
    restricted by `allowed`.
- **The judge** (`tests/test_relevance_judge.py`, using a stub `complete`):
  - **The prompt it sends:** it holds every candidate numbered, with dates,
    speaker when declared, `now` and context.
  - **Reading the reply:**
    - Grades are parsed, including a fenced JSON reply.
    - Missing indices grade 0.
    - Out-of-range and duplicate indices are ignored.
    - Unreadable text raises `RelevanceJudgeError`.
  - **Reranker use:** it works as `ContextAssembler(reranker=judge)` on
    Redis. The prompt then carries no date, speaker, `now` or context lines,
    and a candidate graded 0 is reordered last, not dropped.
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
  - **Judge input:** text comes from `text_field`, else the BM25Field
    source, else the EmbeddingField source. A model with neither raises
    `ValueError`. A model that declares no time or speaker field renders text
    only, and an undeclared field named `speaker` is not used.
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
  merged by the kernel on green. The delivery names the HNSW validity-gate
  fix as a pre-existing bug fixed along the way.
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

## Outcome (2026-12-31)

Built: items 1, 2 and 4. Item 3 (nomic task prefixes) was not measured and
not landed. Its premise was a first-stage gain, and the first-stage miss
below is not one a better vector fixes.

**Harness.** The earlier task's folder had been cleaned up, so the harness
was rebuilt from its scripts as read in planning. Its relevance labels were
lost with it, so the old pipeline was re-judged in the same blind pass as
the new one.
- **Data:** both projects were re-pulled with `dump.py` over ssh, and
  deleted after the run.
- **Same sample:** the seed and December pool reproduce the client
  project's 50 turns exactly (old-pipeline counts equal at every cutoff).
  Valor's 50 come out at +3 results at every cutoff, consistent with one
  turn that differs.
- **Judge calibration:** the eval judge (Claude Sonnet 5.6) scores the old
  pipeline at 27 of 168 relevant (16%), against the earlier run's 28 of 165
  (17%).

**Precision, 100 turns** (product judge Claude Haiku 5.5, pool 30):

| Arm | turns showing | shown | relevant |
|---|---:|---:|---:|
| old: BM25 50 + cross-encoder, score > 0 | 62 | 168 | 27 (16%) |
| D, grade ≥ 2 | 66 | 166 | 80 (48%) |
| D, grade 3 (default, confirmed by its own run) | 44 | 80 | 57 (71%) |

**Stories (D, grade 3).**
- **Story 18:** the right message is shown, graded 3, for its first query
  message. The other two query messages do not have it in the 30-record
  pool.
- **Story 19:** the right message is shown for none of its five query
  messages.
  - For one 19a message, the right message is inside the harness's
    excluded window: the same chat's last 20 messages, which the chat
    already holds.
  - For the other 19a message, it ranks 109th on the vector arm.
  - For 19b, the query messages name nothing they depend on ("set a
    catch-up call…", "ready for a call", "👍"). It is outside the top 400
    on both arms.
- **Rewrite (arm 4).** An LLM rewrite of the message, probed on the
  stories only, brought story 18's right message into a pooled union for
  all three of its query messages. It brought story 19's in for none, so
  it was not built.

**Cost and speed per message** (D, grade 3, measured):
- Judge tokens: about 7,000 in and 600 out, at $0.001 mean.
- Latency: 4.9 s p50 and 8.0 s p95 end to end. Of that, the judge takes
  3.6 s p50 and the first stage 1.2 s, with allowed sets of about 10,000
  keys at the median.
- A large `allowed` set adds about 0.5 s to `recall` (0.78 s against
  0.28 s, about 7,000 keys). It is documented, and binding the set once was
  not done.
- nomic-embed-text is 323 MB in Ollama.
- Eval spend across all runs and both judges: $0.97.
