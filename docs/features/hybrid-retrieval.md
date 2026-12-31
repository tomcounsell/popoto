# Hybrid Retrieval: BM25 + RRF Fusion

Hybrid retrieval combines multiple search signals -- keyword relevance (BM25), semantic similarity (embeddings), and optionally graph associations (CoOccurrence) -- into a single ranked result set using Reciprocal Rank Fusion (RRF). This gives you the precision of exact keyword matching alongside the recall of semantic search.

## Why hybrid?

Each retrieval signal has blind spots:

| Signal | Good at | Bad at |
|--------|---------|--------|
| **BM25 keyword** | Exact terms, error codes, proper nouns, technical identifiers | Synonyms, paraphrases, conceptual similarity |
| **Semantic (embedding)** | Meaning, synonyms, conceptual overlap | Exact strings, rare terms, new jargon |
| **Graph (CoOccurrence)** | Associative leaps, records accessed together | Cold-start, isolated records |

RRF fusion merges these ranked lists without needing comparable score scales. It uses rank position, not raw scores, so BM25 scores and cosine similarities combine naturally.

## Components

### BM25Field

`BM25Field` maintains a full inverted index and corpus statistics. On Redis it keeps them in sorted sets and computes BM25 scores at query time via a server-side Lua script; no Redis modules are required, so it works on both Redis and Valkey. On Postgres it keeps postings and document-length tables and computes the same formula in SQL (see [On Postgres](#on-postgres)).

```python
import popoto
from popoto.fields.bm25_field import BM25Field
from popoto.fields.content_field import ContentField

class Memory(popoto.Model):
    key = popoto.AutoKeyField()
    raw_content = ContentField()
    content_bm25 = BM25Field(source="raw_content")
```

BM25Field is a "side-effect field" -- it does not store a value on the model instance. When a model is saved, the `on_save()` hook reads text from the `source` field, tokenizes it, and atomically updates the inverted index (via a Lua script on Redis, in the record's own save statement on Postgres).

**Parameters:**

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `source` | `str` | Yes | Name of the field to read content from for indexing. |

**Class Constants (override via subclass):**

| Constant | Default | Description |
|----------|---------|-------------|
| `BM25_K1` | `1.2` | Term frequency saturation. Higher values let repeated terms contribute more. |
| `BM25_B` | `0.75` | Document length normalization. 0 = no normalization, 1 = full normalization. |

**Redis Key Patterns:**

On Redis, all BM25 data lives in native Redis structures (sorted sets and strings):

| Key | Type | Contents |
|-----|------|----------|
| `$BM25:{Class}:{field}:inv:{term}` | ZSET | Inverted index -- `{doc_key: tf}` per term |
| `$BM25:{Class}:{field}:tf:{doc_key}` | ZSET | Forward index -- `{term: tf}` per doc |
| `$BM25:{Class}:{field}:df` | ZSET | Document frequency -- `{term: df}` |
| `$BM25:{Class}:{field}:dl` | ZSET | Document lengths -- `{doc_key: token_count}` |
| `$BM25:{Class}:{field}:n` | STRING | Total document count |
| `$BM25:{Class}:{field}:avgdl` | STRING | Average document length |

### Tokenization

BM25Field shares its tokenizer with ExistenceFilter via `fields/_tokenizer.py`. The pipeline: lowercase, split on non-word characters, filter tokens shorter than 3 characters, remove common English stop words. BM25Field calls `tokenize(text, unique=False)` to preserve raw term counts for accurate term frequency; ExistenceFilter calls `tokenize(text, unique=True)` for deduplicated fingerprints.

### keyword_search()

The `keyword_search()` method on `QueryBuilder` provides the primary query interface for BM25. It tokenizes the query, executes the BM25 scoring Lua script, hydrates model instances, and attaches a `_bm25_score` attribute to each result.

```python
# Ranked keyword search
results = Memory.query.keyword_search("redis deployment timeout", limit=20)

for memory in results:
    print(f"{memory.key}: {memory._bm25_score:.3f}")
```

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `query_text` | `str` | (required) | The search query string. |
| `field` | `str` | `None` | Name of the BM25Field to search. Auto-detected when the model has exactly one BM25Field. |
| `limit` | `int` | `10` | Maximum results to return. |

You can also call `BM25Field.search()` directly for raw `(redis_key, bm25_score)` tuples without hydration -- useful when feeding results into `fuse()`:

```python
from popoto.fields.bm25_field import BM25Field

scored = BM25Field.search(Memory, "content_bm25", "redis deployment", limit=50)
# Returns [(redis_key, bm25_score), ...]
```

**Scoping a search with `allowed_keys`.** The BM25 index is corpus-wide: `search()`
scores every record of the model, not just one agent's. Pass `allowed_keys` to confine
it to a set of record keys (`redis_key`, the same on both backends):

```python
scoped = BM25Field.search(
    Memory, "content_bm25", "redis deployment", limit=10,
    allowed_keys={m.db_key.redis_key for m in Memory.query.filter(agent_id="beta")},
)
```

The two empty-ish values mean different things, deliberately:

| `allowed_keys` | Meaning |
|---|---|
| `None` (default) | No scoping — search the whole corpus. Unchanged behavior. |
| a non-empty `set` | Only these keys are in scope. |
| `set()` | **Nothing** is in scope; returns `[]`. It is *not* read as "no filter". |

The empty-set convention matches `exclude_keys` in the recipes API. It exists so a
caller that computes a scope and gets nothing back fails closed rather than silently
searching everything.

`limit` counts *in-scope* hits. Applying the scope after a bounded fetch would let
other records crowd the candidate window and starve the caller — returning zero hits
while their own matching records sit in the index. `search()` therefore widens its
fetch window until `limit` in-scope hits are found, capped so a nearly-empty scope
cannot walk an unbounded corpus on every query. At the cap the result is honestly
short rather than silently empty.

Ordering is deterministic: results are sorted by BM25 score descending, and equal scores
are tie-broken by `redis_key` ascending (byte-wise) inside the scoring -- before
`limit` truncation -- so identical searches always return identical orderings on Redis,
Valkey and Postgres. `keyword_search()` and RRF fusion via `fuse()` inherit this determinism, since
RRF consumes rank positions.

### fuse() -- Reciprocal Rank Fusion

The `fuse()` method on `QueryBuilder` combines heterogeneous ranked lists using the RRF formula:

```
score(d) = sum(1 / (k + rank_i(d)))
```

Each ranked list is a sequence of `(redis_key, score)` tuples. The raw scores are used only for ordering within each list -- RRF uses rank positions, not score magnitudes, so different score scales combine naturally.

```python
from popoto.fields.bm25_field import BM25Field

# Get ranked lists from different signals
keyword_results = BM25Field.search(Memory, "content_bm25", "redis timeout", limit=50)
semantic_results = Memory.query.semantic_search("connection issues", limit=50)

# Fuse with RRF
results = Memory.query.fuse(
    keyword=keyword_results,
    semantic=[(m.db_key.redis_key, m._similarity_score) for m in semantic_results],
    k=60,
    limit=10,
)

for memory in results:
    print(f"{memory.key}: RRF={memory._rrf_score:.4f}")
```

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `k` | `int` | `60` | RRF smoothing constant. Higher values reduce the influence of top-ranked items. Standard value from Cormack et al. |
| `limit` | `int` | `10` | Maximum results to return. |
| `post_filter` | `Callable` | `None` | Optional `(redis_key, rrf_score) -> bool` callback. Return True to keep the result. |
| `**ranked_lists` | keyword args | (required) | Named ranked lists. Each value is a list of `(redis_key, score)` tuples sorted by score descending. |

#### fuse() applies the query's own filters

The ranked lists are supplied by the caller and carry no scope of their own —
`BM25Field.search()` and graph propagation both return every matching key in the
database. So `fuse()` applies the filters on the builder it was called from:

```python
# Scoped as it reads: only beta's records are fused.
results = Memory.query.filter(agent_id="beta").fuse(
    keyword=keyword_results,
    graph=graph_results,
    limit=10,
)
```

Filtering happens **before** the top-K slice, so `limit` backfills with the next-best
in-scope candidates instead of returning short.

Details worth knowing:

- **Filters on unindexed plain `Field`s are honored**, at the cost of hydrating the
  surviving candidates to evaluate them. Indexed fields are resolved through their
  index, which is cheaper — prefer a `KeyField` or `SortedField` for anything you
  routinely scope by.
- **Q-object filters raise `QueryException`.** A Q object cannot be resolved to a key
  set here, and fusing an unscoped set under a query that *reads* as filtered is
  precisely the leak this scoping prevents, so `fuse()` refuses rather than silently
  widening. Use keyword filters, or a `post_filter` callback.
- **No filters on the builder is unchanged** — byte-for-byte the previous behavior.

Scope is not deletion: out-of-scope records stay in the store and in the BM25 index,
and remain retrievable by their own owner.

### Maintenance

`BM25Field.recompute_stats()` recalculates `avgdl` and `n` from scratch to correct floating-point drift that may accumulate over many incremental updates on Redis (on Postgres the statistics are counted live and it is a no-op):

```python
BM25Field.recompute_stats(Memory, "content_bm25")
```

## Hybrid Retrieval Recipe

Here is a complete example wiring BM25, semantic search, and CoOccurrence graph signals into a single fused retrieval call:

```python
import popoto
from popoto.fields.bm25_field import BM25Field
from popoto.fields.content_field import ContentField
from popoto.fields.embedding_field import EmbeddingField
from popoto.fields.co_occurrence_field import CoOccurrenceField
from popoto.fields.existence_filter import ExistenceFilter

class Memory(popoto.Model):
    key = popoto.AutoKeyField()
    raw_content = ContentField()

    # Search signals
    content_bm25 = BM25Field(source="raw_content")
    embedding = EmbeddingField(source="raw_content")
    bloom = ExistenceFilter(error_rate=0.01, capacity=100_000)
    associations = CoOccurrenceField()


def hybrid_search(query: str, limit: int = 10) -> list:
    """Multi-signal retrieval with RRF fusion."""

    # 1. Fast pre-check: skip if definitely no matches
    if Memory.bloom.definitely_missing(Memory, query):
        return []

    # 2. Gather ranked lists from each signal
    keyword_results = BM25Field.search(
        Memory, "content_bm25", query, limit=50
    )
    semantic_results = Memory.query.semantic_search(query, limit=50)

    # 3. Optional: graph propagation from top keyword hits
    graph_results = []
    if keyword_results:
        seed_key = keyword_results[0][0]
        associations = Memory._meta.fields["associations"]
        propagated = associations.propagate(Memory, [seed_key], depth=2)
        graph_results = list(propagated.items())

    # 4. Fuse with RRF
    results = Memory.query.fuse(
        keyword=keyword_results,
        semantic=[
            (m.db_key.redis_key, m._similarity_score)
            for m in semantic_results
        ],
        graph=graph_results,
        k=60,
        limit=limit,
    )

    return results
```

### How it works

1. **ExistenceFilter pre-check** -- O(1) Bloom filter test. If the query terms are definitely absent from the corpus, skip retrieval entirely.
2. **BM25 keyword search** -- The server computes BM25 scores (a Lua script on Redis, SQL on Postgres) across the inverted index. Returns exact-match precision for technical terms, error codes, and identifiers.
3. **Semantic search** -- Embedding similarity captures conceptual relevance that keyword matching misses.
4. **Graph propagation** -- CoOccurrence associations surface related records that share no lexical or semantic overlap with the query but were historically accessed together.
5. **RRF fusion** -- Reciprocal Rank Fusion merges all ranked lists using rank positions, not raw scores. Documents appearing in multiple lists get boosted. The `k=60` constant smooths rank influence so a #1 result in one list does not overwhelm a consistent #5 across three lists.

### Tuning

| Parameter | Effect | Guidance |
|-----------|--------|----------|
| `BM25_K1` | Term frequency saturation | Increase (1.5-2.0) for long documents where term repetition is meaningful. Decrease (0.5-1.0) for short texts. |
| `BM25_B` | Length normalization | 0.75 works well for mixed-length corpora. Set lower (0.3) if short documents should not be penalized. |
| `k` (RRF) | Rank smoothing | Default 60 is the standard. Lower values (10-20) amplify top-ranked results. Higher values (100+) flatten rank influence. |
| `limit` per signal | Recall pool size | Over-fetch per signal (50-100) then let RRF select the top-K. Larger pools improve fusion quality at the cost of more server work. |

## On Postgres

On a Postgres-bound model each signal keeps its state in the database beside
the records, written by the record's save statement: BM25 postings and
document lengths, the embedding as a pgvector `vector(d)` column (pgvector
must be installed), and the ExistenceFilter as an exact token table. The
BM25 formula, constants, tokenizer and tie order are Redis's, and
`keyword_search`, `semantic_search`, `fuse()` and `composite_score` work as
documented here; `fuse()` scopes the fused set by the builder's filters in
one `SELECT`. See [Search](postgres-backend.md#search-m2b), with
[BM25](postgres-backend.md#bm25), [Embeddings](postgres-backend.md#embeddings)
and [Membership](postgres-backend.md#membership).

`Query.recall()` is available on Postgres only: it runs the BM25 and vector
arms (and a decay arm, on a model with one `DecayingSortedField`) and the
weighted RRF in one statement, with per-scope BM25 statistics by default. It
replaces the hand-written recipe above on a Postgres model. On a Redis model
it raises `BackendCapabilityError`. See
[Fusion and recall()](postgres-backend.md#fusion-and-recall).

Differences, from
[Documented divergences](postgres-backend.md#records-and-other-behaviour):
the ExistenceFilter pre-check is exact (no false positives, deleted records
forgotten), `recompute_stats` is a no-op, embeddings are not `.npy` files
(`garbage_collect` returns `0`), equal vector similarities tie by key, and
`BM25Field.search(allowed_keys=)` keeps the best
`max(limit, SCOPED_SEARCH_FETCH_CAP)` records overall, the window Redis's
widening loop reaches.

## Relevant recall: search on meaning, show only what is needed

`popoto.recipes.relevance` (Postgres only) answers a narrower question than
ranking does: which few stored records does a reply to *this message* need?
Often the answer is none. A ranker always returns its top N, and the records
that look most like a message are often look-alikes: another post of the same
template, the same words about another subject. So relevant recall has two
stages:

1. **Find.** `Query.recall()` fuses BM25 and the vector arm over the caller's
   candidates (`allowed=`, `scope=`, `filters=`). The vector arm finds a
   record that shares no word with the message.
2. **Judge.** `LLMRelevanceJudge` reads the message, the conversation before
   it, today's date, and every candidate with its date and speaker, all in
   one model call. It grades each candidate 0 to 3, from unrelated to needed.
   Only grade 3 is shown (`Defaults.RELEVANCE_MIN_GRADE`), at most three
   records (`RELEVANCE_LIMIT`), from a pool of 30 (`RELEVANCE_POOL`).

```python
import time
from popoto.recipes.relevance import LLMRelevanceJudge, find_relevant

def complete(prompt: str) -> str:      # any chat model; popoto takes no SDK
    reply = client.messages.create(
        model="claude-haiku-5-5", max_tokens=2000,
        messages=[{"role": "user", "content": prompt}])
    return "".join(b.text for b in reply.content if b.type == "text")

class Memory(popoto.Model):
    memory_id = popoto.KeyField()
    content = popoto.StringField()
    words = popoto.BM25Field(source="content")
    embedding = popoto.EmbeddingField(source="content")   # configured provider
    speaker = popoto.StringField(null=True)
    occurred_at = popoto.DatetimeField(null=True)
    _memory_speaker_field = "speaker"       # shown to the judge
    _memory_time_field = "occurred_at"

    class Meta:
        backend = "postgres"

hits = find_relevant(
    Memory, "where do I find the staging login?",
    judge=LLMRelevanceJudge(complete),
    allowed=candidate_keys,                 # optional: the caller's own set
    context="Sam: deploy is blocked on staging access",
    now=time.time(),
)
for memory, grade in hits:                  # [] when nothing is needed
    ...
```

The judge reads the field `text_field=` names. By default that is the source
of the model's `BM25Field`, else of its `EmbeddingField`. Dates and speakers
come from the fields the model declares as `_memory_time_field` and
`_memory_speaker_field`, as `ContextAssembler` reads them. A reply with no
readable grades raises `RelevanceJudgeError`; the judge never guesses. The
judge is also a reranker, `ContextAssembler(reranker=judge)`, on either
backend. On that path it only **reorders**: the assembler drops nothing for a
low grade, and the judge sees the texts alone, with no dates, speakers or
conversation. Use `find_relevant` for the precision.

**Measured, December 2026.** The test was Valor's live recall: 100 real chat
turns from two projects, the memory each turn could see (about 10,000 records
and messages at the median), and blind relevance judgements by a different,
stronger model.

| | turns showing anything | results shown | relevant |
|---|---:|---:|---:|
| BM25 top 50 + cross-encoder, score above 0 | 62 | 168 | 27 (16%) |
| `find_relevant`, grade 2 and up | 66 | 166 | 80 (48%) |
| `find_relevant`, grade 3 (the default) | 44 | 80 | 57 (71%) |

- **What it costs:** with Claude Haiku 5.5 as the judge, about 7,000 tokens in
  and 600 out per message. That is about $0.001 at $0.10 and $0.50 per
  million tokens.
- **Latency:** 4.9 s p50 and 8.0 s p95. The judge call takes 3.6 s of that,
  and the first stage 1.2 s.
- **Where the models run:** nomic-embed-text runs locally through Ollama, at
  about 0.3 GB resident in Ollama's own process. The judge is an API call.

**What it does not fix.** A message that names nothing it depends on. A
short scheduling reply or an emoji carries no words or meaning that lead to
the fact the reply turns on. In the test, one such case stayed out of the first stage's
top 400 on both arms, even with an LLM rewrite of the message, and searching
the drafted reply (below) did not bring it in either.

### Searching the drafted reply, one sentence at a time

When a reply is drafted before it is sent, the draft says what the reply
turns on better than a short incoming message does. One embedding of a long
draft that covers several things matches none of them well, so
`sentence_arm(model, draft, allowed=..., scope=...)` searches each of its
first 12 sentences (`Defaults.RELEVANCE_MAX_SENTENCES`) on its own. It ranks
each one as `recall()` ranks a query, BM25 and vector fused, and keeps each
record at its best rank across sentences. The result is a ranked key list for
`find_relevant`'s `extra_arms`:

```python
from popoto.recipes.relevance import sentence_arm

arm = sentence_arm(Memory, draft, allowed=candidate_keys)
hits = find_relevant(Memory, message, judge=judge, allowed=candidate_keys,
                     extra_arms={"reply": arm}, context=..., now=...)
```

`split_sentences` does the splitting. A sentence ends at `.`, `?` or `!`
before a capital, digit or non-Latin character, so "e.g. this" and
"v1.11.0" stay whole. A bullet counts only at the start of a line. All the
sentences are embedded in one call and ranked in one statement. The vector
arm in that statement is exact over the candidates, so on a large model pass
`allowed` or `scope`. There is no decay arm, because it would rank the same
records first for every sentence.

**Measured** on the same test, with a new seeded sample of 100 turns. The
draft was the reply actually sent within the hour, which 61 of the 100 turns
had:

| | turns showing anything | results shown | relevant |
|---|---:|---:|---:|
| `find_relevant` on the message | 54 | 85 | 56 (66%) |
| + `sentence_arm` on the draft | 62 | 107 | 69 (64%) |

- **What it buys:** 11 to 13 more relevant results at about the same
  precision. Measured twice: the table's run ranked each sentence's arms 30
  deep, and an earlier run with one `recall()` per sentence (which ranks
  exactly as `sentence_arm` now does, each arm 50 deep) gave 68 relevant
  against 57.
- **What it costs:** one more embedding call, a median of 3 sentences.
  - The search takes 1.9 s p50 and 5.7 s p95 locally.
  - End to end, a message takes 7.3 s p50 and 12.7 s p95, against 4.9 s
    and 8.0 s without the draft.
  - The judge spend is unchanged, at about $0.0012.
- **The catch:** it needs a draft, so a reply that uses it runs recall
  twice, once before drafting and once on the draft.
- **Likely optimistic:** a reply already sent can quote what was recalled
  when it was written, which a first draft can't.

## See also

- [BM25Field in Models and Fields](../fields.md#bm25field) -- field configuration reference
- [ExistenceFilter](existence-filter.md) -- Bloom filter pre-check
- [Composite Score Query](composite-score-query.md) -- weighted score fusion (complementary to RRF)
- [ContextAssembler](context-assembler.md) -- token-budgeted retrieval-to-injection pipeline
- [Postgres backend: Fusion and recall()](postgres-backend.md#fusion-and-recall) -- `recall(allowed=, extra_arms=)`
- [Agent Memory Quickstart](../guides/agent-memory-quickstart.md) -- progressive adoption guide
