# Benchmarking

Popoto ships with three benchmark harnesses:

1. **Internal parametric sweep** (`tests/benchmarks/run_sweeps.py`) — tunes
   behavioral constants against synthetic scenarios. Covered in `tests/benchmarks/README.md`.

2. **External benchmark harness** (`tests/benchmarks/run_external.py`) — evaluates
   memory retrieval quality against published, named datasets. Covered on this page.

3. **Deterministic CSR harness** (`tests/benchmarks/csr/`) — a per-PR CI gate
   asserting named retrieval properties with deterministic scoring. Covered on
   this page (see [Deterministic CSR Harness](#deterministic-csr-harness)).

## How to check any number on this page

Every figure published here comes from a JSON artifact committed in this
repository, and the practices below exist so you can audit one rather than
trust it.

- **The artifact is the source.** Result pages under
  [Benchmarks results](benchmarks/results/index.md) are generated at build time
  from `tests/benchmarks/results/`. There are no hand-typed result tables to
  drift from the run that produced them.
- **The judge is pinned and hashed.** Judged runs record the judge model, the
  generator model, the temperature, and the SHA-256 of both the judge and
  generation prompts. A silent prompt or model swap is a test failure, not a
  quiet accuracy shift.
- **The environment is captured.** Every report carries Python version, OS,
  CPU count, dataset variant, sample mode, seed, and limit, so a report is
  reproducible from itself.
- **Negative results are published.** The measurements that went against the
  design ship on this page beside the ones that went for it: LLM extraction
  losing to raw ingestion, graph traversal buying one question at Recall@10 for
  4.2× the latency once the scoring defect was corrected, and that scoring
  defect itself, which inflated every LoCoMo number until it was found and
  fixed.
- **Metric families stay apart.** Retrieval recall and judged answer accuracy
  are never tabulated together or combined into a ranking.

---

## External Benchmark Harness

### Overview

The external harness measures how well Popoto's `ContextAssembler` retrieves
the relevant memory given a natural-language query, and can optionally run an
end-to-end judged-answer stage (retrieve → generate → LLM-judge) for
leaderboard-comparable accuracy numbers (see
[Judged-Answer Accuracy](#judged-answer-accuracy-tier-5)). It supports two datasets:

| Dataset | Questions | Sessions | Notes |
|---------|-----------|----------|-------|
| **LongMemEval-S** | 500 | ~48 per question | Single ground-truth session per question |
| **LoCoMo** | 1986 QA pairs | 10 dialogues | Multi-session dict schema; image turns ingested via BLIP caption so image-evidence stays retrievable |

A third dataset, **dated**, measures a deployment's own memory as it stood
on the day each question was asked: one corpus of dated records shared by
every question, a question's history being its project's records from
before its `asked_on` (undated records stand before every question), with
question types such as long-term, episodic and seasonal. It has no public
copy: the corpus and questions are the deployment's own and stay private,
passed with `--fixture PATH` and written with `--output DIR` outside this
repository. `tests/benchmarks/datasets/fixtures/dated_sample.json` is a
made-up example of the format (`tests/benchmarks/datasets/dated.py`).

### Metrics

| Metric | Definition |
|--------|-----------|
| **Recall@K** | Any-hit hit-rate: 1.0 if **any** relevant session/turn appears in the top-K retrieved results, else 0.0. This is the definition used by the published reference numbers and preserves the invariant MRR ≤ Recall@K. (A fractional variant — proportion of multi-evidence items found — is available as `fractional_recall_at_k` for per-evidence coverage analysis, but is not the headline metric.) |
| **MRR** | Mean Reciprocal Rank — reciprocal of the rank of the first relevant result, averaged over all questions. |
| **p50 latency** | Median wall-clock time for one `assemble()` call (ms). |
| **p95 latency** | 95th-percentile latency (ms). |

Latency measurements cover the `ContextAssembler.assemble()` call only
(not dataset ingestion). Machine metadata (CPU, OS, Python version) is
included in the JSON report for reproducibility.

### Prerequisites

```bash
# Redis or Valkey running on localhost:6379
redis-cli ping   # should return PONG

# Install benchmark optional dependencies
pip install -e ".[benchmark]"

# Verify
pip show huggingface_hub sentence-transformers
```

Disk space: ~300 MB for dataset cache (`~/.cache/popoto_benchmarks/`).

### Running the Benchmark

```bash
# Full LongMemEval-S run (downloads dataset on first run, ~264 MB):
python -m tests.benchmarks.run_external --dataset longmemeval-s

# Full LoCoMo run. The snap-research/locomo dataset is no longer on Hugging Face,
# so this works only with a copy of locomo10.json you already have, saved as
# ~/.cache/popoto_benchmarks/locomo.json or passed with --fixture PATH.
# The bundled sample (tests/benchmarks/datasets/fixtures/locomo_sample.json) runs offline.
python -m tests.benchmarks.run_external --dataset locomo

# Limit to N questions (faster, good for CI smoke tests).
# By default --limit takes a *representative* sample across the whole
# dataset (--sample stride), so small runs reflect every question_type
# rather than the first N records (which are all one easy category):
python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 20

# Strongest small-run guarantee — every category proportionally represented:
python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 12 --sample stratified --seed 0

# Reproduce a legacy contiguous-prefix run (warns):
python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 20 --sample head

# Dry-run (no report saved):
python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 5 --dry-run

# Offline testing using fixture files (no download required):
python -m tests.benchmarks.run_external \
    --dataset longmemeval-s \
    --fixture tests/benchmarks/datasets/fixtures/longmemeval_s_sample.json

python -m tests.benchmarks.run_external \
    --dataset locomo \
    --fixture tests/benchmarks/datasets/fixtures/locomo_sample.json
```

### CLI Flags

| Flag | Default | Description |
|------|---------|-------------|
| `--dataset` | (required) | `longmemeval-s` or `locomo` |
| `--limit N` | all | Evaluate at most N questions (sampled per `--sample`) |
| `--sample MODE` | `stride` | How `--limit` selects: `stride` (even spread, representative), `stratified` (proportional per `question_type`), `shuffle` (seeded random), `head` (legacy contiguous prefix). Ignored without `--limit`. |
| `--seed N` | 0 | Seed for `shuffle`/`stratified` sampling |
| `--retrieval-mode MODE` | `lexical` | `lexical` (BM25 only), `hybrid` (BM25 + vector via RRF), or `vector` (`EmbeddingField` only, pure cosine — diagnostic). See [Retrieval Modes](#retrieval-modes). |
| `--dry-run` | off | Print results without saving report files |
| `--fixture PATH` | download | Load dataset from a local JSON file |
| `--output DIR` | `results/external/` | Override output directory |
| `--error-threshold FLOAT` | 0.10 | Exit 1 if retrieval error rate exceeds this fraction |
| `--judged` | off | Run the end-to-end judged-answer stage (retrieve → generate → LLM-judge). Requires `OPENAI_API_KEY`; skips gracefully without one. `lexical`/`hybrid` only. See [Judged-Answer Accuracy](#judged-answer-accuracy-tier-5). |
| `--judge-error-threshold FLOAT` | 0.25 | With `--judged`, exit 1 if the judge-error (API failure) rate exceeds this fraction. Independent of `--error-threshold`. |
| `--subset FILE` | none | Run only the question ids the file lists for this dataset (`tests/benchmarks/fixtures/hill_climb_subset.json`: 400 scored LoCoMo, 150 LongMemEval-S, stratified, seed 0). Overrides `--limit`/`--sample`. |
| `--judge-workers N` | 1 | With `--judged`, overlap N generate+judge calls. Retrieval stays serial; scores do not change. |
| `--memory-metadata ARM` | `speaker-time` | `speaker-time` stores each turn's speaker and session date and gives the answer model popoto's `"content"` rendering of them; `none` is the earlier bare-text arm. |
| `--no-now` | off | Do not pass LongMemEval-S's question date as `assemble(now=...)`. LoCoMo never has one. |
| `--answer-prompt NAME` | `reference` | `reference` (how to use dates, speakers, several memories) or `minimal` (the #458 prompt, byte for byte). The judge is the same for both. |
| `--max-items N` | 20 | Records selected for the answer model (harness setting). |
| `--neighbours N` | 0 | `ContextAssembler(neighbours=N)`: add N turns either side of each selected turn in its session. |
| `--models PAIR` | `gpt-4o-mini` | Answer + judge model pair for `--judged`: `gpt-4o-mini` (both, provider pinned to OpenAI) `muse-ember-1.1` (both, provider pinned to Meta, reasoning effort `minimal`), or `gpt-oss-120b-judge` (Muse Ember answers, `openai/gpt-oss-120b` judges, pinned to DeepInfra; Hindsight's judge model, used for re-judging). Recorded in the artifact's `judge` block. |
| `--consolidate` | off | After ingest, consolidate each session into fact records with `popoto.recipes.consolidation`, using the pair's answer model. Without `--judged` it is a retrieval-only run; over a warm cache it makes no model call. |
| `--consolidation-cache FILE` | `$POPOTO_BENCH_CACHE_DIR/consolidation/<model>.jsonl` | JSONL cache of consolidation replies, keyed by model and prompt, reused across runs (harness only). The root defaults to `~/.cache/popoto_benchmarks`, outside any checkout, so a paid extraction outlives the run. |
| `--consolidation-workers N` | 8 | Sessions consolidated in parallel per item (speed only). |
| `--rerank [MODEL]` | off | `ContextAssembler(reranker=CrossEncoderReranker(MODEL))`: rerank the pull pool with a local cross-encoder (default `cross-encoder/ms-marco-MiniLM-L-6-v2`). Needs `sentence-transformers`. |
| `--token-budget-from FILE` | none | Cap each question's context at the `context_tokens` the baseline artifact FILE recorded for it (`max_tokens` per item), so an arm that changes which records are chosen cannot win by sending more context. Items with no recorded count run uncapped; the path is recorded as `token_budget_from`. |
| `--official-judge` | off | With `--judged` on `longmemeval-s`, also grade with LongMemEval's official per-type judge (`gpt-4o-2024-08-06`), reported in `judged.official` beside the headline. |
| `--supersession ARM` | `none` | Supersession producer arm (#692). `none` is byte-identical to the committed baseline — no `ValidityField`, no protocol call. `content-identity` declares a `ValidityField` and routes every write through a label-blind `identity_of()` / `save_and_supersede()` pair. Non-`none` arms write `{slug}_{date}[_mode]_sup-{arm}[_nogate][_judged].{json,md}`, so they never overwrite a baseline artifact. See [Validity gating (V0)](#validity-gating-v0-three-arm-longmemeval-s-study). |
| `--no-validity-gating` | off | With `--supersession content-identity`, disable read-time gating (`Defaults.VALIDITY_GATING_ENABLED = False`) so superseded records are still written and closed but never excluded from retrieval. No effect with `--supersession none`. |

**Bench database.** The harness runs on Redis DB 14 by default, overridable with
the `POPOTO_BENCH_DB` environment variable (the benchmark counterpart to
`POPOTO_TEST_DB`). `POPOTO_BENCH_DB=0` is rejected outright, mirroring the
pytest plugin's refusal, so a misconfigured run cannot write to a production
database. The resolved value is recorded in each artifact's `machine.bench_db`.

### Report Artifacts

Reports are saved to `tests/benchmarks/results/external/`:

```
tests/benchmarks/results/external/
    longmemeval_s_20260522.json   # per-question detail
    longmemeval_s_20260522.md     # human-readable summary table
    longmemeval_s_latest.json     # symlink to most recent JSON
    longmemeval_s_latest.md       # symlink to most recent Markdown
    locomo_20260522.json
    locomo_20260522.md
    locomo_latest.json
    locomo_latest.md
```

Non-lexical runs suffix the retrieval mode into both the dated and `_latest`
filenames (e.g. `longmemeval_s_20260703_hybrid.json`,
`longmemeval_s_latest_hybrid.json`; `vector` uses the `_vector` suffix), so a
hybrid or vector run never overwrites the lexical baseline artifacts or their
symlinks. `--judged` runs add an independent `_judged` suffix that composes with
the mode suffix (e.g. `locomo_20260714_judged.*` for lexical+judged,
`locomo_20260714_hybrid_judged.*` for hybrid+judged), so a judged run never
clobbers a retrieval-only artifact.

Committing a `_latest` artifact (any mode) auto-publishes it to the
[Benchmarks results pages](benchmarks/results/index.md) on the docs site on the
next deploy — the `lexical`, `hybrid`, and `vector` pages per dataset are generated
from these artifacts by `docs/scripts/gen_benchmark_pages.py`, with no
hand-edited prose tables. An artifact for a mode nobody wired a page for is
reported as a loud build-time warning rather than silently dropped.

Each JSON report includes:
- `summary` — aggregate Recall@1/5/10, MRR, p50/p95 latency
- `sampling` — `sample_mode` / `seed` / `limit` used for the run (so a report is reproducible from itself)
- `by_question_type` — per-category Recall@1/5/10 + MRR + count breakdown
- `machine` — Python version, OS, CPU count, plus `redis_version` and `bench_db`.
  **`redis_version` is redis-py's version, not the Redis server's** — the server
  version is not captured. Both keys were added alongside the #586 study, so
  artifacts dated before it carry only the first three and are not diffable on
  these fields.
- `notes` — retrieval mode description
- `questions` — per-question detail (item_id, recall scores, status, errors, and `metadata.question_type`)
- `judge` / `judged` — present only on `--judged` runs: the pinned judge identity (model, prompt SHA-256, protocol, temperature) and the judged-accuracy aggregate (see [Judged-Answer Accuracy](#judged-answer-accuracy-tier-5))

### Retrieval Modes

`--retrieval-mode` selects how the harness retrieves candidates. `lexical` and
`hybrid` drive `ContextAssembler.assemble()`; field presence on the per-item model
determines the effective mode (`retrieval_mode="auto"`). `vector` is a harness-local
diagnostic that **bypasses** the assembler and ranks by pure cosine directly:

| Mode | Fields | Method | Cost |
|------|--------|--------|------|
| `lexical` (default) | `BM25Field` | none (BM25 ranking) | no model download; fast |
| `hybrid` | `BM25Field` + `EmbeddingField` | BM25 + vector via **weighted, query-adaptive RRF (k=60)** | one-time ~90 MB `all-MiniLM-L6-v2` download; slower (CPU embedding) |
| `vector` | `EmbeddingField` only | pure cosine (no BM25, no RRF) | same ~90 MB `all-MiniLM-L6-v2` download as hybrid; slower (CPU embedding) |

Hybrid is **Valkey-safe**: vector similarity is computed in-process with numpy
cosine over `EmbeddingField` `.npy` files — no RediSearch, no vector-search modules,
no `FT.*` / `BF.*` commands. The vector signal uses the local
[`SentenceTransformersProvider`](fields.md#embeddingfield) (no API key).

!!! info "Hybrid fusion is weighted and query-adaptive"
    Unweighted RRF (k=60) gave the dense (vector) arm equal say with BM25 on
    every query. That helped on paraphrastic recall (LongMemEval-S) but hurt
    on coreference-heavy, multi-session dialogue (LoCoMo), where the dense arm
    — whose standalone recall there is near-zero (vector-only Recall@1 ~0.05)
    — still cast full rank-votes and displaced correct BM25 hits, so hybrid
    measurably **underperformed** `lexical` on LoCoMo (Recall@1 0.167 vs
    0.299; see the pre-fix numbers below). `ContextAssembler`'s hybrid pull
    path now classifies each query by shape and picks a weight regime
    (`_fusion_weights()` in `recipes/context_assembler.py`) before calling
    `Query.fuse(weights=...)`:

    - **Name/date/token-specific and not first-person** (LoCoMo's shape —
      third-person, name-anchored questions like "When did Caroline …";
      99.6% of LoCoMo carries a proper-noun name, 0% is first-person) →
      `FUSION_REGIME_KEYWORD_LEAN`, which sets the **vector weight to 0**.
      With the dense arm contributing zero to every document's RRF score, the
      fused ranking converges to the lexical (BM25 + graph) result, so hybrid
      cannot fall below lexical on this query shape.
    - **First-person / paraphrastic** (LongMemEval-S's shape — self-recall
      like "What degree did I …"; 95.8% first-person) →
      `FUSION_REGIME_NEUTRAL`, which is plain **unweighted RRF** — the exact
      blend that produced the LongMemEval-S hybrid win, preserved verbatim.

    `Query.fuse()` / `QueryBuilder.fuse()` gained an additive
    `weights: dict[str, float] | None` kwarg; `weights=None` (the default for
    any caller outside `ContextAssembler`) is byte-for-byte identical to the
    original unweighted RRF. The weights are experimental in-code tuning
    constants (not user config), fully in-process and Valkey-safe. Post-fix
    confirmation numbers are in the tables below: full-500 on LongMemEval-S
    and, since [#569](https://github.com/tomcounsell/popoto/issues/569), the
    full 1986 questions on LoCoMo. A full LoCoMo hybrid pass costs ~5.2 hours
    of CPU embedding, which is why the first post-fix LoCoMo confirmation was
    a 250-question stratified sample; the full run replaced it on 2026-09-18.

`vector` is a **harness-local diagnostic**: it bypasses
`ContextAssembler` entirely — auto-mode would resolve an embedding-only model to the
query-blind `composite` path, so the harness ranks by raw cosine over the
`EmbeddingField` directly. It isolates **only** the dense arm; it does **not**
exercise the graph / co-occurrence arm that also lives inside `hybrid`. Use it to
diagnose the vector signal's standalone strength, not as a production retrieval path.

```bash
# Lexical (default) — BM25 only, no model download:
python -m tests.benchmarks.run_external --dataset longmemeval-s

# Hybrid — BM25 + vector (downloads MiniLM on first run):
pip install -e ".[benchmark]"
python -m tests.benchmarks.run_external --dataset longmemeval-s --retrieval-mode hybrid

# Vector — pure cosine over EmbeddingField only (diagnostic; downloads MiniLM):
python -m tests.benchmarks.run_external --dataset longmemeval-s --retrieval-mode vector
```

**LongMemEval-S, the full 500 questions (any-hit Recall), no sampling:**

| Mode | n | Recall@1 | Recall@5 | Recall@10 | MRR |
|------|--:|---------:|---------:|----------:|----:|
| `lexical` (BM25) | 500 | 0.856 | 0.952 | 0.978 | 0.899 |
| `hybrid` (BM25+vector, weighted RRF) | 500 | **0.892** | **0.986** | **0.992** | **0.931** |
| agentmemory reference (BM25+vector) | 500 | — | 0.952 | 0.986 | 0.882 |

Hybrid outperforms the lexical baseline on every metric and exceeds the
agentmemory reference at Recall@5 (0.986 vs 0.952), Recall@10 (0.992 vs 0.986),
and MRR (0.931 vs 0.882). The vector signal helps most where keyword overlap is
weakest: `single-session-preference` Recall@1 rises from 0.40 (lexical) to 0.70,
and every question category reaches Recall@5 ≥ 0.967. Full per-category detail
is in the committed artifact
(`tests/benchmarks/results/external/longmemeval_s_latest_hybrid.json` —
500/500 questions, zero errors, every item resolved to the true hybrid path).

!!! info "Re-confirmed at full scale on 2026-08-07 after the #457 fusion change"
    The previously published hybrid row (0.894 / 0.986 / 0.992 / 0.932,
    `longmemeval_s_20260703_hybrid.json`) predated the
    [#457](https://github.com/tomcounsell/popoto/issues/457) weighted fusion
    change, and the only post-#457 evidence was a 100-question sample. The full
    500 were re-run under the current fusion
    ([#530](https://github.com/tomcounsell/popoto/issues/530)): **Recall@1 moves
    0.894 → 0.892 (one question of 500), Recall@5 and Recall@10 are unchanged,
    MRR moves 0.9317 → 0.9307.** First-person queries route to the neutral
    (unweighted-RRF) regime, so the weighted path is expected to be a near
    no-op here, and it is. Latency rose (p50 41.5 → 57.0 ms) because this run
    shared a machine with a concurrent benchmark; read the recall, not the
    milliseconds, from this particular run.

!!! info "Read the retrieval granularity before comparing these to anything"
    Popoto indexes **one record per conversation turn**, and a retrieved turn
    counts as a hit for its parent session. So these are session-level recall
    figures produced by turn-level ranking: 20 retrieved turns can cover far
    fewer than 20 distinct sessions, which makes the top-K window effectively
    wider in session terms than a system that ranks whole sessions directly.
    The agentmemory reference row is the closest available like-for-like
    comparison (same dataset, same any-hit recall metric family), and it still
    differs on this axis. Systems that rank whole sessions are answering a
    differently shaped question; the numbers are not interchangeable.

    The same source reports MemPalace at **Recall@5 96.6%** on LongMemEval-S,
    which is the number to beat at that rank, not the agentmemory row.

!!! info "Scoring correction — LoCoMo numbers were re-measured on 2026-08-07"
    Every LoCoMo retrieval number published before 2026-08-07 was produced by a
    harness that consulted the answer key when collapsing retrieved turns to
    result IDs ([#514](https://github.com/tomcounsell/popoto/issues/514)). Gold
    turns emitted their unique `turn_id` and held their own rank slot while
    non-gold turns collapsed into one shared `session_id` slot, so 20 retrieved
    turns became **13.2 rank slots on average** and gold was systematically
    lifted. Scoring now ranks one unit per dataset for every record alike —
    turn IDs for LoCoMo, session IDs for LongMemEval-S — decided from dataset
    metadata before retrieval runs.

    **LongMemEval-S is unaffected:** its ground truth is session IDs, which the
    old rule emitted on both branches, so its published numbers stand. A full
    500-question lexical re-run under the corrected harness
    (`longmemeval_s_20260807.json`) reproduces Recall@1 0.8560 / Recall@5
    0.9520 / Recall@10 0.9780 / MRR 0.8987 — identical on every question
    individually, with only latency differing.

    The corrected LoCoMo lexical run is `locomo_20260807.json`; the superseded
    run stays committed as `locomo_20260708.json`. As of the
    [#530](https://github.com/tomcounsell/popoto/issues/530) refresh the
    **hybrid**, **graph**, and **judged** arms have also been re-measured under
    gold-blind scoring. Their coverage is not uniform and every table below
    states it: lexical and hybrid are the **full 1986** (hybrid since the
    [#569](https://github.com/tomcounsell/popoto/issues/569) refresh on
    2026-09-18), graph is the **full 282-question multi-hop slice**, and
    judged is **100 questions from a 2-dialogue subset**.

!!! note "The corrected hybrid run was a 250-question sample until 2026-09-18"
    A full LoCoMo hybrid pass re-embeds ~1.19M records and measured **~5.2
    hours** on the reference machine (10-core Apple silicon, all-MiniLM-L6-v2 on
    CPU). Rather than leave the superseded full run standing as the published
    hybrid number, #530 re-ran it as a **250-question stratified sample, seed
    0** (every category represented) under gold-blind scoring, and this page
    warned that the number carried sampling error a full run does not. #569
    then ran the full corpus: `locomo_20260918_hybrid.json`, 1986 of 1986
    questions, zero errors, and `locomo_latest_hybrid` now points at it. The
    sample stays committed as `locomo_20260807_hybrid.json`.

    The warning was warranted. At full scale, Recall@1 and MRR came in
    **below** the sample's figures (Recall@1 0.2966 against the sample's
    0.3400; MRR 0.3996 against 0.4172), while Recall@5 and Recall@10 moved up
    slightly (0.5292 against 0.5120; 0.6037 against 0.5880). The sample's
    category mix matched the full corpus to within half a point, so the gap
    is within-category sampling variance rather than stratification: the
    largest single move is category 5, Recall@1 0.4643 on the sample's 56
    questions against 0.3341 on the full 446.

#### Coverage of the 2026-08-07 and 2026-09-18 runs

Coverage is still uneven: both LoCoMo retrieval arms are now the full corpus,
but graph is a category slice and judged is a dialogue subset. Read this table
before reading any two rows of this page against each other.

| Arm | Coverage | Full or sampled |
|---|---|---|
| LongMemEval-S `hybrid` | 500 of 500 questions | **Full** |
| LongMemEval-S `lexical` | 500 of 500 questions | **Full** |
| LoCoMo `lexical` | 1986 of 1986 questions | **Full** |
| LoCoMo `hybrid` | 1986 of 1986 questions (2026-09-18) | **Full** |
| LoCoMo `graph` (cat-1 slice) | 282 of 282 cat-1 questions | **Full slice** |
| LoCoMo `lexical`/`hybrid` (cat-1 slice) | 282 of 282 cat-1 questions | **Full slice** |
| LoCoMo judged | 100 of 304 QA from a 2-dialogue subset | **Sampled** |
| LoCoMo `--extraction` arms | not re-run | **Pre-#514 retrieval block** |

**Environment for every 2026-08-07 run on this page.** Python 3.12.13,
macOS-26.5.2-arm64 (10-core Apple silicon), Redis 8.6.2 on localhost, redis-py
8.1.0, sentence-transformers 5.7.0 with all-MiniLM-L6-v2 on CPU, numpy 2.5.1.
Datasets are the cached HuggingFace releases (`locomo10.json`,
`longmemeval_s_cleaned.json`). Each artifact restates its own Python, platform,
sample mode, seed, and limit, so any single report is reproducible from itself
— with one exception: `locomo_20260807_judged.json`'s `fixture` is `null`
because the original run recorded an absolute path into a session scratchpad
that no longer exists and was never committed. That artifact carries a
`fixture_note` instead, reconstructing the fixture identity from corroborating
evidence (matching seed/limit/sample_mode and question-type distribution
against a sibling run) rather than restating it directly, and giving the
command to regenerate the subset. Every other 2026-08-07 run on this page used
the full dataset directly. The 2026-08-06 judged run and the four
`--extraction` arms below also used `--fixture` — the same derived
conv-26,conv-30 subset — but their artifacts record it as a descriptive label
rather than a path, so no path was ever lost in the first place.

**Environment for the 2026-09-18 hybrid run.** Python 3.12.14,
macOS-26.6.2-arm64 (10-core Apple silicon), all-MiniLM-L6-v2 on CPU in-process,
weighted RRF with k=60, stride sampling with no limit (`sampling.limit` is
`null`). Those are the fields `locomo_20260918_hybrid.json` records about
itself; it does not record the Redis, redis-py, or sentence-transformers
versions, so this page does not restate them for that run.

**LoCoMo lexical, full 1986 questions (any-hit Recall):**

| Mode | n | Recall@1 | Recall@5 | Recall@10 | MRR |
|------|--:|---------:|---------:|----------:|----:|
| `lexical` (BM25), corrected scoring | 1986 | 0.2981 | 0.5302 | 0.6017 | 0.4005 |
| `lexical` (BM25), pre-#514 scoring (superseded) | 1986 | 0.2986 | 0.5534 | 0.6400 | 0.4124 |

**LoCoMo hybrid vs lexical, corrected scoring, full 1986 questions:**

| Mode | n | Recall@1 | Recall@5 | Recall@10 | MRR | p50 (ms) |
|------|--:|---------:|---------:|----------:|----:|---------:|
| `lexical` (BM25), 2026-08-07 | 1986 | 0.2981 | 0.5302 | 0.6017 | 0.4005 | 7.01 |
| `hybrid` (weighted RRF), 2026-09-18 | 1986 | 0.2966 | 0.5292 | 0.6037 | 0.3996 | 63.21 |

Both rows are committed full-corpus runs —
`tests/benchmarks/results/external/locomo_latest.json` and
`locomo_latest_hybrid.json`, 1986/1986 questions and zero errors each — scored
the same gold-blind way, so this is a like-for-like pair with no sampling
difference between them. Per category, from each artifact's
`by_question_type`:

| Category | n | `lexical` R@1 | `hybrid` R@1 | `lexical` R@10 | `hybrid` R@10 | `lexical` MRR | `hybrid` MRR |
|---|--:|--:|--:|--:|--:|--:|--:|
| 1 (multi-hop) | 282 | 0.1312 | 0.1312 | 0.4220 | 0.4255 | 0.2175 | 0.2180 |
| 2 | 321 | 0.3489 | 0.3458 | 0.6729 | 0.6729 | 0.4588 | 0.4570 |
| 3 | 96 | 0.1042 | 0.0938 | 0.3333 | 0.3438 | 0.1818 | 0.1728 |
| 4 | 841 | 0.3377 | 0.3365 | 0.6397 | 0.6409 | 0.4408 | 0.4402 |
| 5 (see audit below) | 446 | 0.3341 | 0.3341 | 0.6502 | 0.6525 | 0.4453 | 0.4455 |

The two arms land within 0.0020 of each other on every aggregate metric
(hybrid is −0.0015 at Recall@1, −0.0010 at Recall@5, +0.0020 at Recall@10 and
−0.0009 on MRR — two to four questions out of 1986 on each recall metric) and
within 0.0105 on every per-category metric (one question of 96 in category 3).
The query-shape discriminator routes LoCoMo's name/date-anchored queries to the
keyword-lean regime (vector weight 0), so the fused ranking converges on the
lexical ranking; with the dense arm zeroed, the fused order *is* the lexical
order, and the near-match is the expected signature of that mechanism rather
than a coincidence. The residual differences are small but not zero, and this
page does not attribute them: the two rows come from separate ingests six weeks
apart on different Python (3.12.13 vs 3.12.14) and macOS (26.5.2 vs 26.6.2)
point releases.

The 250-question stratified sample that stood in for this comparison between
#530 and #569 (`locomo_20260807_hybrid.json`: hybrid 0.3400 / 0.5120 / 0.5880
/ 0.4172 against lexical 0.3400 / 0.5120 / 0.5840 / 0.4178 on the same 250
item IDs) reached the same conclusion and is kept as a historical artifact.

That resolves the earlier finding that hybrid **underperformed** lexical on
LoCoMo. Under unweighted RRF and pre-#514 scoring, hybrid scored Recall@1 0.1667
/ Recall@5 0.4235 / Recall@10 0.5403 / MRR 0.2835 across the full 1986
(`locomo_20260708_hybrid.json`, still committed): a weak vector arm was given
equal say on every query. Two things changed between that artifact and the table
above (gold-blind scoring **and** the [#457](https://github.com/tomcounsell/popoto/issues/457)
weighted/query-adaptive fusion), so the movement cannot be attributed to either
one alone. What the full-corpus pair does establish, because both rows are the
same 1986 questions under the same scoring, is that hybrid no longer costs
anything measurable relative to lexical on this dataset — and, equally, that it
buys nothing here, because the vector arm is zero-weighted on this query shape
by design. The ~9× p50 latency is paid for an arm that then contributes nothing
to the ranking.

The paraphrastic side is preserved: LongMemEval-S `hybrid` is unaffected by the
#514 correction (its ground truth is session IDs) and its full-500 confirmation
is in the table at the top of this section.

#### Category 5 ("adversarial") — evidence audit and leaderboard-parity slice

LoCoMo's category 5 is historically the hardest category industry-wide (the
original paper reports humans ≈89 F1 vs LLMs ≈2 F1), and most public
leaderboards exclude it. Popoto scores it *comparably* to the other categories
(n=446, Recall@1=0.3341, Recall@5=0.5897, Recall@10=0.6502, MRR=0.4453), which
warranted an audit of whether that number means anything.

**Audit finding — the cat-5 spans are genuinely meaningful for retrieval in
this snapshot.** Direct inspection of all 446 category-5 items in the cached
LoCoMo dataset (the `snap-research/locomo` HuggingFace release, file
`locomo10.json`, cached locally at `~/.cache/popoto_benchmarks/locomo.json` —
downloaded on first run, not checked into the repo) shows:

- **446/446 carry a populated `evidence` field** (so the harness's empty-
  relevant-set special case never fires — category 5 is scored as ordinary
  retrieval, like every other category).
- **444/446 have an answerable `adversarial_answer` whose evidence span
  directly supports it.** For example, *"What did Caroline realize after her
  charity race?"* → `adversarial_answer="self-care is important"`, evidence turn
  D2:3 = *"I'm starting to realize that self-care is really important."* Only
  **2/446** are refusal-style ("Not mentioned").

So in **this** snapshot, category 5 is **not** a refusal category; it is a set
of grounded, answerable retrieval questions. Scoring it as any-hit retrieval is
measuring retrieval — the same thing measured for every category — not
"measuring the wrong thing."

**Why the apparent paradox (paper's ≈2 F1 vs our 0.33 Recall@1) dissolves:** it
is a **metric-family difference**, not a scoring artifact. The paper's ≈2 F1 is
*end-to-end judged-answer* accuracy (retrieve → generate → judge); Popoto's
0.3341 is *retrieval any-hit recall* (did the evidence turn get retrieved).
These families are not convertible (see the metric-family note above).
Adversarial is hard to *answer/judge*, not hard to *retrieve* — so a normal
retrieval-recall number on it is expected and honest.

!!! warning "cat-5 is not a refusal-capability signal"
    This snapshot's category 5 is answerable and evidence-grounded. Its recall
    number is **not** evidence that Popoto refuses unanswerable queries, and it
    is **not** comparable to systems that report a refusal-adversarial metric or
    that drop the category. Refusal capability (confidence-gated retrieval) is
    tracked separately in
    [issue #463](https://github.com/tomcounsell/popoto/issues/463) and must be
    evaluated on a dataset that actually contains unanswerable questions — a
    "precision of no-answer decisions" metric has no signal on a snapshot where
    only 2/446 items are unanswerable.

**Leaderboard-parity slice (4-category, n=1540).** For apples-to-apples
comparison with the common no-adversarial boards (1,540-QA, 4-category), the
harness reports a parity slice that re-aggregates the run with category 5
excluded — `1986 − 446 = 1540`, exactly the leaderboard variant count. The
slice is computed from the committed `by_question_type` breakdown (no re-run
needed) by `leaderboard_parity_slice()` and emitted into each LoCoMo report as
a `leaderboard_parity` block:

| Slice | n | Recall@1 | Recall@5 | Recall@10 | MRR |
|------|--:|---------:|---------:|----------:|----:|
| `lexical`, full 5-category (corrected) | 1986 | 0.2981 | 0.5302 | 0.6017 | 0.4005 |
| `lexical`, 4-category parity (corrected) | 1540 | 0.2877 | 0.5130 | 0.5877 | 0.3875 |
| `hybrid`, full 5-category (corrected) | 1986 | 0.2966 | 0.5292 | 0.6037 | 0.3996 |
| `hybrid`, 4-category parity (corrected) | 1540 | 0.2857 | 0.5117 | 0.5896 | 0.3863 |
| `lexical`, full 5-category (pre-#514, superseded) | 1986 | 0.2986 | 0.5534 | 0.6400 | 0.4124 |
| `lexical`, 4-category parity (pre-#514, superseded) | 1540 | 0.2883 | 0.5390 | 0.6260 | 0.3991 |
| `hybrid`, full 5-category (pre-#514, superseded) | 1986 | 0.1667 | 0.4235 | 0.5403 | 0.2835 |
| `hybrid`, 4-category parity (pre-#514, superseded) | 1540 | 0.1552 | 0.4065 | 0.5181 | 0.2686 |

Both corrected arms are the exact 1540-question leaderboard variant — hybrid
since the 2026-09-18 full run. Between #530 and #569 the corrected `hybrid`
rows were a 250-question stratified sample whose parity slice was 194
questions (0.3041 / 0.4846 / 0.5619 / 0.3836), shown for the category-5
comparison and not as a leaderboard-parity claim; `locomo_20260807_hybrid.json`
still carries them.

Category 5 sits near the mean, so excluding it barely moves the numbers —
further evidence it is neither anomalously easy nor a scoring artifact. (The
slice re-aggregates 4-decimal per-category means, so it can differ from a raw
re-aggregation in the 4th place; reproducibility from the committed artifact is
the priority.)

**How this page reports category 5.** It stays in the full 5-category
aggregate, because the evidence audit shows its spans are meaningful retrieval
targets. The 4-category parity slice is published alongside it for leaderboard
comparability, and the caveat above travels with both. A refusal metric is not
applicable to this dataset; refusal capability is measured separately.

#### Confidence-gated retrieval: refusal precision

`ContextAssembler` carries an opt-in confidence gate
(`confidence_gate_threshold` / `confidence_gate_mode`; see
[ContextAssembler](features/context-assembler.md#confidence-gate) for the API).
`tests/benchmarks/test_confidence_gate_refusal.py` measures how well the gate
identifies genuinely-unanswerable questions on the same category-5 slice
audited above.

**CAVEAT — this is a seeded simulation, not an organic measurement.** Read the
caveat before the number:

- As established in the cat-5 audit directly above, **only 2 of the 446
  category-5 items are genuinely unanswerable**. Refusal precision =
  TP/(TP+FP) therefore has **at most 2 true positives** — a single false
  positive swings the reported precision by tens of points. This is not a
  statistically meaningful sample size.
- `ConfidenceField` gating is **cold-start-degenerate** on LoCoMo: the harness
  performs single-shot retrieval with no correction loop, so every candidate's
  confidence sits at the same `initial_confidence` with no observation history
  to diverge it. Left unseeded, `gate_score` would be constant across all 446
  items and the gate would refuse either everything or nothing. To make the
  gate exercisable at all, the benchmark manually seeds a deterministic,
  content-hash-derived confidence spread (roughly `[0.05, 0.95]`) onto every
  ingested record before querying, simulating "a realistic post-interaction
  confidence spread" — this is a **simulation of a spread**, not a measurement
  of one.

**Result (lexical retrieval, `EXPERIMENTAL_CONFIDENCE_GATE_THRESHOLD = 0.5`,
`confidence_gate_mode="refuse"`, full 446-item cat-5 slice):**

| Items refused | True positives (TP) | False positives (FP) | Refusal precision TP/(TP+FP) |
|---:|---:|---:|---:|
| 221 | 2 | 219 | 0.009 (≈0.9%) |

!!! warning "Not leaderboard-comparable, not a real-world refusal-accuracy claim"
    This number demonstrates that the gate mechanism works end-to-end — it
    faithfully refuses when the (seeded) rank-0 confidence is low — not that
    Popoto's confidence gate achieves ~1% precision in production. With only 2
    true positives available on this dataset, and a confidence spread that was
    manually seeded rather than organically observed, the figure carries no
    statistical weight and must **never** be cross-compared against any
    recall or judged-accuracy number from the sections above (metric-family
    doctrine) or against another system's refusal-capability claim. See the
    [category 5 audit](#category-5-adversarial-evidence-audit-and-leaderboard-parity-slice)
    above for why LoCoMo cat-5 is a poor substrate for a refusal metric in the
    first place — the same limitation applies here.

Reproduce: `pytest tests/benchmarks/test_confidence_gate_refusal.py -v` (the
deterministic `TestRefusalGateMechanics` class runs unconditionally in CI; the
446-item `TestRefusalPrecisionLoCoMoCat5` class is cache-gated on
`~/.cache/popoto_benchmarks/locomo.json` and prints the same caveat inline
with the report).

#### Validity gating (V0): three-arm LongMemEval-S study

Wave A of the validity axis (`ValidityField`, `SupersessionProtocol`,
three-layer assembler gating) shipped in PR #582 **unbenchmarked**, because at
the time it would have measured nothing: no unit produced supersessions, so
every gate was a subtractive no-op and before/after were identical by
construction. [#692](https://github.com/tomcounsell/popoto/issues/692) added a
label-blind content-identity supersession *producer* to the external harness,
which makes the gate measurable. This is that measurement
([#586](https://github.com/tomcounsell/popoto/issues/586)).

**Environment** (all three arms): Python 3.12.14, redis-py **8.1.0**, Redis DB
12, macOS-26.6.2-arm64 10-core Apple silicon, full LongMemEval-S 500/500
questions, **lexical** retrieval, session ranking unit. Arms A and B ran
2026-09-08; arm C ran 2026-09-16 on the same machine and corpus. Artifacts and
the three exact commands:
`tests/benchmarks/results/external/validity_586/`.

!!! warning "These are lexical numbers and are not the headline"
    Every figure in this section is **lexical** (BM25 only). The Recall@1 0.892
    quoted in the README and on the docs home page is **hybrid** BM25+vector —
    a different retrieval mode, not a different result for the same thing. Do
    not read a number from this section against one from there. And per the
    metric-family doctrine, none of these recall figures may be compared
    against any judged-accuracy number, including those in the section below.

Two arms cannot attribute a delta, because the producer and the gate are two
changes shipped together. Hence three:

| Arm | Model declares `ValidityField` | Producer runs | Gate |
|---|---|---|---|
| **A** — baseline | no | no | n/a |
| **B** — producer, gate off | yes | yes | `False` |
| **C** — producer, gate on | yes | yes | `True` |

| Metric | A | B | C | A→B | **B→C** |
|---|---|---|---|---|---|
| Recall@1 | 0.8560 | 0.8560 | 0.8480 | +0.0000 | **−0.0080** |
| Recall@5 | 0.9520 | 0.9520 | 0.9480 | +0.0000 | **−0.0040** |
| Recall@10 | 0.9780 | 0.9780 | 0.9780 | +0.0000 | **+0.0000** |
| MRR | 0.8987 | 0.8987 | 0.8935 | +0.0000 | **−0.0052** |

**A→B is exactly zero on every metric and on all 500 questions individually**,
which is what licenses reading B→C as the gate alone: declaring the field, the
extra per-save Lua command, and the producer's write ordering cost nothing
measurable.

**The gate is live.** Arm C excluded 3699 keys and — the condition an earlier
attempt failed — **177 excluded hits**, against arm B's **0 hits**. (Arm B
computes excluded *keys* too, 3697 of them; it simply subtracts nothing with
them, which is what "gate off" means.) The three gating layers really do
subtract on a real corpus at 246,738 records; the machinery is not structurally
nil. That is this study's primary positive finding.

**The retrieval effect is small, and one-directional at the top of the
ranking.** Across all 500 questions, **4 lost their rank-1 hit and 0 gained
one**; Recall@5 is likewise 0 gained / 2 lost. A paired bootstrap (20,000
resamples, seed 0) puts Recall@1 at −0.0080, 95% CI [−0.0160, −0.0020] and MRR
at −0.0052, CI [−0.0111, −0.0005]; Recall@5's CI includes zero.

The two intervals exclude zero for different reasons, and the difference is
worth stating rather than collapsing. Recall@1's does because the direction is
perfectly one-sided over four questions out of 500. **MRR's does not**: nine
questions moved on MRR, 3 up and 6 down, and the interval excludes zero because
the losses are large (the four biggest are −0.90, −0.75, −0.50, −0.50) relative
to the gains (+0.167, +0.050, +0.009), not because nothing moved upward. Recall@10 is the
clearest case: its published +0.0000 is not "nothing happened" but two
offsetting flips, one question gaining a hit and one losing it.

Per category, with flip counts beside the deltas (the two categories #586 named
are the first two rows):

| Category | n | Δ Recall@1 | Δ MRR | R@1 lost / gained |
|---|---|---|---|---|
| **knowledge-update** | 78 | **+0.0000** | **+0.0000** | 0 / 0 |
| **temporal-reasoning** | 133 | −0.0150 | −0.0071 | 2 / 0 |
| multi-session | 133 | −0.0075 | −0.0076 | 1 / 0 |
| single-session-user | 70 | −0.0143 | −0.0107 | 1 / 0 |
| single-session-assistant | 56 | +0.0000 | +0.0000 | 0 / 0 |
| single-session-preference | 30 | +0.0000 | +0.0033 | 0 / 0 |

**The finding, stated plainly: on this corpus with this producer, V0's gating
machinery demonstrably works but buys no retrieval accuracy — and
knowledge-update, the category subtractive validity gating exists to serve,
moved by exactly zero with not one question changing rank.** The cost it does
impose falls on temporal-reasoning and multi-session. Published regardless of
sign, per the issue's fourth criterion.

That is a finding about *subtractive* gating under a content-identity
heuristic. It is tempting to explain it a priori — a gate that removes records
can only lose recall, since recall counts what was retrieved — but that
argument is wrong, and this study's own artifacts disprove it: removing a
record promotes lower-ranked records across a fixed cutoff *k*, so gating **can**
add a hit, and here it did once (item `06878be2` gains Recall@10). What the
measurement supports is narrower and empirical: on this corpus the promotions
were rare and smaller than the losses, so the net was a small cost. The case
for validity gating is answer correctness (not retrieving a *stale* fact),
which is a judged-accuracy question this study does not and cannot answer.

**What it does not establish:** not "V0 validity gating changes LongMemEval-S
by X" — V0 ships no producer, so every number is a property of the pair (this
harness heuristic, V0's gate), and the heuristic is a harness artifact nothing
in `src/` uses. Not a generalization to a semantic or LLM-derived producer,
which would close a different and probably larger set. Not comparable to the
published 2026-06-30 baseline as a "before" — arm A is the before; the older
artifact ran in a different environment with an unrecorded redis-py version.

!!! note "One producer failure in 246,738 units (measured impact: nil)"
    Arms B and C each report `producer_failures: 1`. `SUPERSEDE_LUA` refuses to
    close an interval at a timestamp earlier than the incumbent's own
    `valid_from` — a correct guard. LongMemEval-S haystack sessions are not
    monotonic in session date, so two sessions sharing a content identity can
    arrive with the later-ingested one carrying the earlier date, and the
    producer passes dates through in ingest order without a monotonicity check.

    Impact, computed from the committed per-question blocks: exactly one item
    (`18bc8abd`) holds 435 records instead of 436, it scores 1.0 on every
    metric in all three arms, and **zero** of the 500 items differ on any
    metric between A and B. Arm C reproduced the failure identically — same
    item, same count — so the drop cancels in C−B.

    The arms are not bit-identical in stored interval state, though, and the
    difference is disclosed rather than smoothed over: arm B records 3698
    supersessions to arm C's 3699, localized to item `603deb26` (7 vs 8, with
    6 vs 8 excluded keys) while `n_saved_records` is 472 in both. The record
    set matches; the interval bookkeeping does not. `603deb26` is not among the
    nine items whose metrics moved, so the measured impact is nil — but the
    producer is evidently not perfectly deterministic across the two runs, and
    the study's design does lean on B and C behaving identically.

### Judged-Answer Accuracy (Tier 5)

The metrics above are **retrieval-level** — did the right memory get retrieved.
Every published vendor leaderboard (Hindsight, Mem0, Zep, Memori, Backboard)
instead reports **end-to-end judged accuracy**: retrieve → generate an answer →
have an LLM grade that answer against the gold answer. The `--judged` flag adds
that stage so Popoto is comparable to those boards.

> **Two different metric families.** Retrieval recall and judged accuracy are
> reported side by side but **must never be cross-compared or combined into a
> single ranking** (per the #453 framing requirements). A judged run's artifact
> keeps them in separate blocks (`summary` vs `judged`).

**Pinned judge (reproducibility).** The judge is the **Mem0 / GAM evaluation
protocol** (`ACCURACY_PROMPT`, arXiv:2504.19413) reproduced verbatim, with
`gpt-4o-mini` as both judge and answer-generator, at `temperature=0`. Judged
accuracy drifts several points across judge models, so the judge identity —
model id, prompt SHA-256, protocol reference, temperature — is recorded in the
`judge` block of every judged artifact. Both the model and the prompt are pinned
in `tests/benchmarks/judge.py` and guarded by tests, so a silent swap is a test
failure.

**API key + cost.** Generation and judging call the OpenAI API, so `--judged`
needs `OPENAI_API_KEY` and the `[openai]` extra (`pip install -e ".[openai]"`).
With `OPENROUTER_API_KEY` set the same pinned models are called through
OpenRouter instead, with the provider pinned to OpenAI (fallbacks off, so a
re-routed call can never change the deployment behind a score) and each call's
reported cost summed into the artifact's `judge_usage` block; a call that
reports no cost is counted in `cost_missing_calls`, never as zero.
Without them the stage **skips gracefully** (prints a cost estimate and exits 0,
the same posture as hybrid's model download). Each item costs ~2 `gpt-4o-mini`
calls (~$0.0004/item under the harness's documented token assumptions); a full
LoCoMo judged run (1986 QA) is ~$0.8, a `--limit 200` slice ~$0.08. The harness
prints this estimate (sized by `--limit`, or the dataset's full size when
unlimited) before running.

```bash
# LoCoMo needs a local copy of the dataset (no longer on Hugging Face);
# see Running the Benchmark above.
# Judged run over a representative 200-question LoCoMo slice (lexical retrieval):
export OPENAI_API_KEY=sk-...
python -m tests.benchmarks.run_external --dataset locomo --judged --limit 200

# Hybrid retrieval + judged accuracy (writes locomo_<date>_hybrid_judged.*):
python -m tests.benchmarks.run_external --dataset locomo --judged \
    --retrieval-mode hybrid --limit 200
```

The `judged` block reports `judged_accuracy` (fraction CORRECT over scored
items), a per-`question_type` breakdown, and separate counts for judge errors
and skipped items. **LoCoMo adversarial (category-5) items are excluded from the
headline `judged_accuracy`** and reported separately under `adversarial`: the
Mem0/GAM prompt is a factual-match judge, not a refusal judge, so it cannot score
refusal answers meaningfully (a dedicated refusal metric is tracked in #463; the
cat-5 scoring audit that recommended it was #454).
Per-item fault isolation means a transient API error records a `judge_error`
status and the run continues rather than aborting a paid run.

Vector mode (`--retrieval-mode vector`) is **not** supported with `--judged` (the
diagnostic vector path returns no memory text to answer from) and is rejected up
front.

#### Judged accuracy on the full datasets (December 2026)

| Step | LoCoMo (1,540 scored) | LongMemEval-S (500) | Gain from |
|---|---:|---:|---|
| 0. Bare turn text, minimal answer prompt | 45.5 | 55.2 | — |
| 1. + speaker and date on each memory | 56.6 | 62.4 | popoto rendering + harness ingest |
| 2. + reference answer prompt | 67.9 | 72.2 | harness (prompt) |
| 5. + `neighbours=1` | **78.6** | **75.0** | popoto |
| LongMemEval's official judge, step-5 answers | — | 73.8 | (judge, not a step) |

Artifacts: `tests/benchmarks/results/external/hill_climb_2026_12/`, one file
per step (`<dataset>_full_<step>_*.json`); the official-judge row is read from
`judged.official` in the LongMemEval step-5 file. They are slimmed with
`python -m tests.benchmarks.hill_climb slim`, which drops only the
per-question memory texts and assembled context (tens of MB per run); every
label, generated answer, retrieval metric, judge identity and measured cost
is kept, and `python -m tests.benchmarks.hill_climb compare A B` reproduces
each interval below from them.

All rows: `gpt-4o-mini` answers and judges (Mem0 judge prompt; the
official-judge row is graded by `gpt-4o-2024-08-06` with LongMemEval's own
templates), lexical
retrieval, 20 selected turns, temperature 0, through OpenRouter with the
provider pinned to OpenAI. Paired 95% intervals on each step's difference:

| Step | LoCoMo | LongMemEval-S |
|---|---|---|
| 1 speaker + date | +11.2 [9.2, 13.2] | +7.2 [4.3, 10.1] |
| 2 reference prompt | +11.3 [9.6, 13.0] | +9.8 [6.4, 13.2] |
| 5 neighbours | +10.7 [8.7, 12.7] | +2.8 [0.0, 5.6] |

Two identical runs disagree on 2.0% (LoCoMo) and 1.3% (LongMemEval) of labels
(development subset). Measured model spend for the whole climb, development
runs included: $6.87 summed from OpenRouter's per-call cost (0 calls without a
reported cost), against a $6.95 move on the key over the same period.

What each gain is:

- **Speaker and date** (`DefaultMemory.speaker` / `occurred_at`, rendered by
  the `"content"` format). The harness now stores data the datasets always
  had and the earlier arm dropped, and on LongMemEval passes the question's
  date as `assemble(now=...)`; on the development subset that date alone was
  worth +4.7 of LongMemEval's gain. So this is popoto's rendering plus harness
  ingest, not popoto alone. Temporal questions move most (LoCoMo 20 → 50,
  LongMemEval 29 → 48).
- **Reference answer prompt**: harness only; the same prompt is in
  [ContextAssembler](features/context-assembler.md#answering-from-the-assembled-context).
- **Neighbours**: at the same context size, plain top-50 retrieval scored 70.0
  on the LoCoMo development subset against 79.2 for top-20 plus neighbours,
  so most of the gain is the adjacent turns, not the larger budget.

Tried and not kept (development subset,
`tests/benchmarks/fixtures/hill_climb_subset.json`): a per-session cap on
selected turns (LongMemEval -4.0), oldest-first rendering (LoCoMo -2.0), and
preferring memories dated inside a time the question names (LongMemEval flat,
temporal -7.5). Cross-session consolidation was not attempted in round 1; it is
round 2 below.

```bash
export OPENROUTER_API_KEY=...   # or OPENAI_API_KEY
POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15 \
  python -m tests.benchmarks.run_external --dataset locomo --judged \
  --judge-workers 8 --neighbours 1
# step 0: --memory-metadata none --answer-prompt minimal
# step 1: --answer-prompt minimal;  step 2: no extra flags
```

#### Round 2: consolidation, on a cheaper model pair (December 2026)

Round 2 switched answer model and judge to Meta's `muse-ember-1.1` (OpenRouter,
provider pinned to Meta, reasoning effort `minimal`; `--models muse-ember-1.1`),
about a quarter of gpt-4o-mini's cost per call, and fixed it for every step.
Everything else is round 1's final setup (lexical, 20 turns, `neighbours=1`,
reference prompt, Mem0 judge prompt).

| Step (full datasets) | LoCoMo (1,540) | LongMemEval-S (500) | Gain from |
|---|---:|---:|---|
| Round 1 final, gpt-4o-mini answers + judge | 78.6 | 75.0 | — |
| Same answers, re-judged by muse-ember-1.1 | 74.3 | 73.8 | (judge, not a step) |
| Round 1 final, muse-ember-1.1 answers + judge | 79.7 | 83.8 | (model, not a step) |
| 1. + consolidation (`consolidate_thread`; a matched fact brings in its turns) | **81.8** | **84.8** | popoto |

Read the two rounds together through the middle rows: as a judge,
muse-ember-1.1 agrees with gpt-4o-mini on 93.6% (LoCoMo) and 94.8%
(LongMemEval-S) of labels and is stricter (it marks 4.4 and 1.2 points fewer
CORRECT on the same answers, mostly partial lists); as an answer model it is
better, by 5.4 on LoCoMo and 10.0 on LongMemEval-S under the same judge. A
round-2 number is therefore not comparable to a round-1 number directly; the
step rows are.

Consolidation, paired 95% intervals against the round-2 baseline: LoCoMo +2.0
[+0.4, +3.6], LongMemEval-S +1.0 [-1.2, +3.2] (multi-session +4.5). Two
identical development-subset runs disagree on 4.3% (LoCoMo) and 2.0%
(LongMemEval-S) of labels and differ by 0.7 and 2.0 points. The facts are
written once per session by the same model (`ChatExtractionProvider` over the
answer model); the harness caches its replies on disk so every run reads one
extraction. Showing the fact text in the context instead of its turns lost
2.5 on the LoCoMo subset, so the assembler substitutes the turns.

Tried and not kept in round 2 (development subset): the days between each
memory and the question date rendered beside it (LongMemEval +0.7, temporal
flat); 40 selected turns instead of 20 on top of consolidation (LoCoMo +1.8,
LongMemEval 0.0, twice the context; harness setting, not adopted).

Spend for round 2: $15.37 summed from per-call cost (0 calls without a
reported cost), about $12.2 of it the one-time consolidation of
LongMemEval-S's 23,443 distinct sessions (development subset, then the rest). Artifacts:
`tests/benchmarks/results/external/hill_climb_2026_12_round2/`, including the
re-judged round-1 labels (`rejudge_*`, from
`python -m tests.benchmarks.hill_climb rejudge`).

```bash
POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15 \
  python -m tests.benchmarks.run_external --dataset longmemeval-s --judged \
  --judge-workers 8 --neighbours 1 --models muse-ember-1.1 \
  --consolidate --consolidation-cache consolidation_cache.jsonl
# baseline: drop --consolidate and --consolidation-cache
```

#### Round 3: against Hindsight's strongest categories (December 2026)

Same model pair as round 2 (`--models muse-ember-1.1`), consolidation on.
Hindsight's figures are self-reported, from "Hindsight is 20/20"
(arXiv:2512.12818v1, 14 Dec 2025, Tables 3-4), judged there by gpt-oss-120b.
Its LoCoMo column names map onto locomo10's category numbers as 1 =
"single-hop", 2 = temporal, 3 = "multi-hop", 4 = "open domain" (the only
mapping that reproduces its overall figures from our category sizes). The
popoto columns are shown under both our judge (Muse Ember, Mem0 prompt) and
Hindsight's judge model (gpt-oss-120b re-judging the same answers, Mem0 prompt,
which is also the LoCoMo prompt in Hindsight's benchmark repo).

| LoCoMo category (n) | popoto before | popoto after | before, gpt-oss judge | after, gpt-oss judge | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---:|---:|---|
| 1 cross-session lists (282) | 65.6 | **75.5** | 46.5 | **56.7** | 74.1 / 76.8 / 86.2 |
| 2 temporal (321) | 82.9 | 86.0 | 79.4 | 82.6 | 76.3 / 79.4 / 83.8 |
| 3 inference about a person (96) | 50.0 | 56.2 | 44.8 | 52.1 | 64.6 / 62.5 / 70.8 |
| 4 single fact (841) | 89.7 | 89.3 | 88.1 | 87.3 | 91.0 / 93.7 / 95.1 |
| overall (1,540) | 81.4 | **84.0** | 76.0 | 78.5 | 83.2 / 85.7 / 89.6 |

"Before" is a fresh baseline on regenerated facts (81.4; round 2's 81.8 used
an earlier extraction, paired difference -0.4 [-1.6, +0.8]). The step:
`ContextAssembler(reranker=CrossEncoderReranker())`, a local cross-encoder
reordering a wider candidate pool, each question's context capped at the
baseline's token count (`--token-budget-from`), so the gain is which memories
fill the context, not more of them. Paired against the baseline: +2.7 [+1.0,
+4.3] overall, cross-session lists +9.9 [+4.6, +15.3]; the share of list
questions with every gold turn in the context rose from 23% to 34%. Source of
the gain: popoto.

**LongMemEval-S, full 500 questions, reranker on vs off** (run 2026-12-29,
after the round; same model pair, same regenerated facts in both arms, rerank
arm's context capped at the baseline's per-question token count):

| LongMemEval-S category (n) | round 2 | popoto before | popoto after | paired diff [95%] | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---:|---|---|
| multi-session (133) | 69.9 | 67.7 | **75.9** | +8.3 [+2.4, +14.2] | 79.7 / 81.2 / 87.2 |
| temporal-reasoning (133) | 82.7 | 83.5 | 88.7 | +5.3 [+0.0, +10.5] | 79.7 / 85.7 / 91.0 |
| knowledge-update (78) | 93.6 | 93.6 | 97.4 | +3.8 [-0.4, +8.1] | 84.6 / 92.3 / 94.9 |
| single-session-preference (30) | 83.3 | 80.0 | 90.0 | +10.0 [-4.2, +24.2] | 66.7 / 86.7 / 80.0 |
| single-session-user (70) | 95.7 | 98.6 | 98.6 | 0.0 | 95.7 / 100.0 / 97.1 |
| single-session-assistant (56) | 100.0 | 100.0 | 98.2 | -1.8 [-5.2, +1.7] | 94.6 / 98.2 / 96.4 |
| overall (500) | 84.8 | 84.6 | **89.2** | **+4.6 [+2.2, +7.0]** | 83.6 / 89.0 / 91.4 |

The overall gain clears both its paired interval and the 2.0-point noise floor,
and multi-session, where Hindsight leads most, rises 8.3 points (interval clear
of zero); no category falls beyond its interval. Mean context fell from 8,966
to 7,519 tokens per question, so, as on LoCoMo, the gain is which memories fill
the context. On the 150-question development subset the reranker had shown no
change (88.7 -> 88.7): that subset was too small to see it. "Before" is a fresh
baseline on regenerated facts (paired against round 2's 84.8: -0.2 [-1.7,
+1.3]). Source of the gain: popoto. Spend: $8.95 measured on the account
(about $8.3 writing facts for the 16,506 sessions not yet cached, the first
698 in an interrupted attempt, then $0.6 for two arms of answers and judging), all on Muse Ember. Hindsight's figures are self-reported
and judged by gpt-oss-120b; ours are not re-judged that way for this run.
Artifacts: `tests/benchmarks/results/external/hill_climb_2026_12_round3/lme_full/`
(the three per-category runs of each arm merged into one file per arm).

Tried and not kept: hybrid BM25 + vector retrieval (no coverage gain on the
LoCoMo subset), and one running note per person or topic built from the facts
across sessions, after Hindsight's "observations" (LoCoMo subset +0.3, lists
0.0; LongMemEval subset -0.7, multi-session +5.0 [-1.8, +11.7]). The notes are
not in popoto: their one promising result was inside the noise and has not been
run on the full LongMemEval set. (Round 4, below, ran them on the full set,
where multi-session rose 73.7 / 74.4 to 82.0, and they are now in popoto as
`observe_entities`.) Spend: $7.98 in total ($4.47 then $3.51 on a
second OpenRouter account), all measured per call. Artifacts: `tests/benchmarks/results/external/hill_climb_2026_12_round3/`.

```bash
POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15 \
  python -m tests.benchmarks.run_external --dataset locomo --judged \
  --judge-workers 8 --neighbours 1 --models muse-ember-1.1 --consolidate \
  --rerank --token-budget-from BASELINE.json
python -m tests.benchmarks.hill_climb rejudge RUN.json OUT.json --models gpt-oss-120b-judge
# LongMemEval's official per-type prompts instead of Mem0's:
python -m tests.benchmarks.hill_climb rejudge RUN.json OUT.json --models gpt-oss-120b-judge --protocol lme-official
```

#### Round 4: multi-session and inference about a person (December 2026)

Same model pair (`--models muse-ember-1.1`), consolidation and reranker on,
`--neighbours 1`, every arm's context capped at the baseline's per-question
token count. "Before" is today's setup run twice (identical runs, to measure
noise: LongMemEval-S moved 0.8 overall and 0.7 on multi-session between them;
LoCoMo's 96 person-inference questions moved up to 5.2 across runs).

**Step 1, observations** (`observe_entities`, one running note per person or
topic from the facts of every conversation). Source of the gain: popoto.

| LongMemEval-S category (n) | before (two runs) | after | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---|
| multi-session (133) | 73.7 / 74.4 | **82.0** | 79.7 / 81.2 / 87.2 |
| temporal-reasoning (133) | 87.2 / 89.5 | 88.7 | 79.7 / 85.7 / 91.0 |
| knowledge-update (78) | 96.2 / 96.2 | 96.2 | 84.6 / 92.3 / 94.9 |
| single-session-preference (30) | 90.0 / 90.0 | 90.0 | 66.7 / 86.7 / 80.0 |
| single-session-user (70) | 98.6 / 98.6 | 100.0 | 95.7 / 100.0 / 97.1 |
| single-session-assistant (56) | 100.0 / 100.0 | 100.0 | 94.6 / 98.2 / 96.4 |
| overall (500) | 88.2 / 89.0 | **91.0** | 83.6 / 89.0 / 91.4 |

Paired: overall +2.8 [+1.1, +4.5] and +2.0 [+0.4, +3.6] against the two
baseline runs, multi-session +8.3 [+3.2, +13.4] and +7.5 [+2.6, +12.5]; no
category falls beyond its interval. Mean context 7,301 tokens against about
7,500. On LoCoMo the notes change nothing measurable (84.9 -> 84.9; lists
+1.7, person inference -4.2 [-9.9, +1.5], inside its swing). Compare outputs:
`tests/benchmarks/results/external/hill_climb_2026_12_round4/compare_lme.txt`,
`compare_locomo.txt`.

| LoCoMo category (n) | round 3 | before | step 1 | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---:|---|
| 1 cross-session lists (282) | 75.5 | 77.7 | 79.4 | 74.1 / 76.8 / 86.2 |
| 2 temporal (321) | 86.0 | 86.3 | 85.7 | 76.3 / 79.4 / 83.8 |
| 3 inference about a person (96) | 56.2 | 60.4 | 56.2 | 64.6 / 62.5 / 70.8 |
| 4 single fact (841) | 89.3 | 89.5 | 89.7 | 91.0 / 93.7 / 95.1 |
| overall (1,540) | 84.0 | 84.9 | 84.9 | 83.2 / 85.7 / 89.6 |

**Step 4, an answer prompt that allows inference** (`--answer-prompt
inference`: general knowledge may interpret the memories; "what is likely"
questions get a marked guess instead of a refusal). Source of the gain: the
harness prompt, which [the context assembler docs](features/context-assembler.md)
now recommend; it is not a change to popoto's memory, so both popoto columns
are shown.

| LoCoMo category (n) | popoto, memory changes only | popoto + inference prompt | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---|
| 1 cross-session lists (282) | 79.4 | 79.8 | 74.1 / 76.8 / 86.2 |
| 2 temporal (321) | 85.7 | 86.3 | 76.3 / 79.4 / 83.8 |
| 3 inference about a person (96) | 56.2 | **65.6** | 64.6 / 62.5 / 70.8 |
| 4 single fact (841) | 89.7 | 90.7 | 91.0 / 93.7 / 95.1 |
| overall (1,540) | 84.9 | **86.2** | 83.2 / 85.7 / 89.6 |

Paired: person inference +9.4 [+3.5, +15.2] (9 fixed, none broken), overall
+1.4 [+0.5, +2.3]. LongMemEval-S with the same prompt: 91.0 -> 91.2 (+0.2
[-0.8, +1.2]); multi-session 82.0 -> 81.2, preference 90.0 -> 96.7, no category
outside its interval.

| LongMemEval-S category (n) | popoto, memory changes only | popoto + inference prompt | Hindsight OSS-20B / OSS-120B / Gemini-3 |
|---|---:|---:|---|
| multi-session (133) | 82.0 | 81.2 | 79.7 / 81.2 / 87.2 |
| temporal-reasoning (133) | 88.7 | 88.7 | 79.7 / 85.7 / 91.0 |
| knowledge-update (78) | 96.2 | 96.2 | 84.6 / 92.3 / 94.9 |
| single-session-preference (30) | 90.0 | 96.7 | 66.7 / 86.7 / 80.0 |
| single-session-user (70) | 100.0 | 100.0 | 95.7 / 100.0 / 97.1 |
| single-session-assistant (56) | 100.0 | 100.0 | 94.6 / 98.2 / 96.4 |
| overall (500) | 91.0 | 91.2 | 83.6 / 89.0 / 91.4 |

Tried and not kept (numbers in `.../hill_climb_2026_12_round4/not_landed/`):
the reranker scoring `"Speaker: text"` (LoCoMo 85.7: more gold evidence in the
context on lists and person inference, but neither category's score moved:
+0.0 and +2.1 [-3.7, +7.8]); and the context laid out one conversation at a
time, groups by best match or oldest first (LongMemEval-S multi-session 79.7
and 81.2 against 82.0).

Hindsight's figures are self-reported ("Hindsight is 20/20", arXiv:2512.12818v1)
and judged by gpt-oss-120b; ours by Muse Ember on the Mem0 prompt. Each
target-category gain was selected and measured on the same questions (the
full run re-asks the iteration questions at temperature 0), so read the
intervals, not the third decimal.

#### Earlier result: judged accuracy 0.36 on a two-dialogue subset

**LoCoMo, lexical retrieval, judged answer accuracy: 0.3636.** Scored items
n=77 (100 questions sampled, 23 adversarial items excluded because the Mem0/GAM
prompt is a factual-match judge and cannot score a refusal), 28 correct, zero
judge errors. 95% confidence interval **≈ 0.25–0.47**. At n=77 a single flipped
item moves the point estimate by 1.3 points, so read the interval, not the third
decimal. Artifact: `tests/benchmarks/results/external/locomo_latest_judged.json`.

**Scope of the run.** The 100 questions are a stratified sample (seed 0) from a
derived two-dialogue LoCoMo subset (conversations 26 and 30, 788 turns, 304 QA
pairs), chosen so the four extraction arms below could be run against an
identical corpus at a bounded API cost. This is not the full 1986-pair LoCoMo,
and the interval above covers only sampling error within this subset, not
dialogue-selection variance across the other eight conversations.

Retrieval on that same run finds the right evidence far more often than the
generator answers from it. That gap is the honest headline of this number: the
retrieval layer is the part that measures well, and closing the generation gap
is open work rather than a solved problem.

**Chronology.** [Epic #456](https://github.com/tomcounsell/popoto/issues/456)
set this project's benchmark doctrine (native benchmarks, retrieval parity,
never cross-compare recall with judged accuracy) **before** this judged number
existed. The doctrine was not written to accommodate the result.

**Scoring provenance: re-run, and the prediction held.** The
[#514](https://github.com/tomcounsell/popoto/issues/514) gold-blind scoring
correction changed how retrieved turns collapse to *result IDs for recall
scoring*. The judged stage consumes retrieved memory **text** in rank order, so
judged accuracy should have been untouched by that defect. The whole judged run
was repeated on 2026-08-07 under gold-blind scoring
([#530](https://github.com/tomcounsell/popoto/issues/530)) against the identical
corpus, sample, judge, and generator, and it lands on **exactly 0.3636 again:
the same 28 correct out of the same 77 scored, zero judge errors.** The
co-reported retrieval block did move, as expected: Recall@10 0.5900 → 0.5600 and
MRR 0.3851 → 0.3784, with Recall@1 (0.2900) and Recall@5 (0.4700) unchanged.
The refreshed artifact is `locomo_20260807_judged.json`; the superseded one
stays committed as `locomo_20260806_judged.json`.

The four extraction-arm artifacts below (`locomo_latest_ext-*_judged.json`;
the results table's first row, raw-ingestion, is the baseline rather than an
extraction arm) were **not** re-run and still carry pre-correction scoring in
their retrieval blocks. Their judged-accuracy column, which is the finding, is
the quantity the re-run above just demonstrated is invariant to the correction,
and every arm ran on the identical corpus and sample, so the ordering between
them is unaffected.

!!! warning "This is not tabulated against vendor leaderboard accuracies"
    Public LoCoMo judged-accuracy claims are not comparable to this number, and
    the reasons are specific rather than defensive:

    - **The judge model is usually unnamed.** Judged accuracy drifts several
      points across judge models. Popoto pins `gpt-4o-mini`, temperature 0, and
      records the prompt SHA-256 in every artifact.
    - **Judge prompts vary in generosity** by roughly ten points on the same
      answers. Popoto reproduces the published Mem0/GAM `ACCURACY_PROMPT`
      verbatim.
    - **N is usually unstated**, so nobody can size the interval.
    - **The adversarial category is usually excluded silently.** Popoto excludes
      it too, and says so, with the count.
    - **At least one widely-republished figure does not reproduce.** Mem0's
      66.88% carries an open non-reproduction issue reporting roughly 0.20 from
      the official script, and several other published figures trace back to one
      citation chain rather than independent runs.

    A generator-model difference is **not** among the reasons. Mem0's paper used
    `gpt-4o-mini` as generator, the same model this harness uses, so that
    particular objection would be wrong.

#### Extraction, measured

`--extraction` runs the same judged harness with a fact-extraction step in
front of ingestion instead of storing turns as they arrive. Every extraction arm
lost to raw ingestion on the same 77 scored items:

| Ingestion path | Judged accuracy | Correct / 77 | Turns dropped | Records per turn |
|---|---:|---:|---:|---:|
| Raw turn ingestion (default) | **0.3636** | 28 | 0% | 1.00 |
| Heuristic sentence splitter | 0.2078 | 16 | 0.3% | 3.00 |
| `--extraction claude`, Sonnet | 0.1948 | 15 | 27.3% | 2.32 |
| `--extraction claude`, Opus | 0.1429 | 11 | 36.9% | 1.71 |
| `--extraction claude`, Haiku | 0.0519 | 4 | 63.4% | 0.98 |

Two distinct mechanisms, both measured rather than guessed. Across the three
Claude arms, accuracy falls monotonically with the **turn drop rate**: the
prompt's instruction to skip filler discards the turns holding the ground-truth
evidence, so the answer is gone before retrieval runs. The heuristic arm drops
almost nothing yet still loses 16 points, by the opposite failure: it shatters
each turn into roughly three sentence fragments, and a fragment retrieved
without its surrounding turn is not enough for the generator to answer from.

Rewriting a turn before storing it costs more than it saves on this dataset, in
both directions. Extraction therefore ships as a documented opt-in that stays
off by default. Artifacts: `locomo_latest_ext-*_judged.json`. Full write-up:
[LLM Memory Extraction](features/llm-memory-extraction.md).

Every arm ran on the identical corpus, sample, judge, and generator, so the
ordering between them is the finding and it does not depend on the scoring
correction described above.

### Graph Traversal

`graph_traversal_relationship_fields` extends the co-occurrence graph arm to
walk named `Relationship` edges 1–2 hops. Two measurements exist, and they say
different things.

**Capability, on authored fixtures** (`graph_eval_484/association_recall_*.json`,
100 trials each): the graph arm retrieves a target reachable only through a
`Relationship` edge at 1 hop and at 2 hops, where lexical retrieval and the
co-occurrence arm alone retrieve it in zero trials. Mean target rank 2.0 at one
hop, 3.0 at two. This measures that the traversal works, on a corpus authored
so that nothing else could work. It is a mechanism proof, not a quality score.

**Cost, on real data** (`graph_eval_484/locomo_latest*.json`, the **full**
282-question multi-hop LoCoMo slice, category 1, not sampled), re-measured
2026-08-07 under gold-blind scoring:

| Mode | n | Recall@1 | Recall@5 | Recall@10 | MRR | p50 (ms) |
|------|--:|---------:|---------:|----------:|----:|---------:|
| `lexical` | 282 | 0.1312 | 0.2979 | 0.4220 | 0.2177 | 8.62 |
| `hybrid` | 282 | 0.1312 | 0.2979 | 0.4220 | 0.2182 | 60.55 |
| graph traversal | 282 | 0.0745 | 0.2766 | 0.4326 | 0.1747 | 36.02 |

All three rows are the full 282-question category-1 slice, not a sample. The
`hybrid` row lands on the lexical row to four decimals on every recall metric,
which is the same query-shape convergence described under
[Retrieval modes](#retrieval-modes) showing up again on a different slice.

**The correction changed this conclusion.** Under the pre-#514 scoring these
same two arms read `lexical` 0.1312 / 0.3440 / 0.4965 / 0.2286 and graph 0.0816
/ 0.4858 / 0.5957 / 0.2236, which looked like a clear coverage win for graph at
ranks 5 and 10. Gold-blind scoring removes that. Graph now costs Recall@1
(0.1312 → 0.0745), costs Recall@5 (0.2979 → 0.2766), costs MRR (0.2177 →
0.1747), and buys **one extra question at Recall@10** (0.4220 → 0.4326, a
0.0106 difference, 3 of 282 items) for **4.2× the latency**. On this slice the
trade is not worth taking, and the earlier "better coverage at rank 5–10"
framing was an artifact of the defective scoring rather than a measured
property of the traversal.

The mechanism proof on authored fixtures above still stands: traversal reaches
targets nothing else reaches. What the real-data slice says is that
conversational-adjacency edges are not the graph that pays for it. Leave the
arm off unless you have real association edges, not adjacency ones.

### Architecture

```
CLI --dataset longmemeval-s
  → DatasetAdapter (download/cache from HuggingFace)
  → iterate BenchmarkItems (question, history, relevant_ids)
  → for each item:
      ExternalScenario.setup()
        — ingest each turn as a memory record via Popoto Model.save()
        — track session_id → Redis key mapping
      ExternalScenario.run()
        — call ContextAssembler.assemble(query_cues={"topic": query})
        — reverse-map Redis keys → session_ids
        — return ScenarioResult(retrieved_ids, relevant_ids)
      ExternalScenario.teardown()
        — scan and delete all Redis keys for this item
  → compute Recall@1/5/10, MRR, p50/p95 latency
  → write results/external/{dataset}_{YYYYMMDD}.{json,md}
```

**Model class:** `ExtMem<hash>` — a fresh Popoto Model per benchmark item,
built with `type(class_name, bases, namespace_dict)` so the metaclass captures
the per-item name (and therefore `_meta.db_class_key`, from which every field
derives its Redis keys) at class creation. Fields:
- `agent_id`: KeyField (partitions per item)
- `content`: StringField (turn text)
- `importance`: FloatField (fixed at 0.5 for baseline)
- `relevance`: DecayingSortedField (decay_rate=0.5)
- `certainty`: ConfidenceField (initial 0.5)

**Score weights:** `{"relevance": 1.0}` — single-field baseline.

### Redis Compatibility

No Redis modules are used. All operations use standard Redis commands
compatible with both Redis and Valkey:
- `ZADD`, `ZREVRANGEBYSCORE` (sorted sets for indexed fields)
- `SET`, `GET` (model instance storage via msgpack)
- `SCAN`, `DEL` (cleanup)

```bash
# Verify no module commands used:
grep -rn "BF\.\|CMS\.\|TOPK\.\|FT\." tests/benchmarks/  # should return nothing
```

### Extending the Harness

To add a new dataset:
1. Create `tests/benchmarks/datasets/{name}.py` with an `iter_items()` generator
   yielding `BenchmarkItem` namedtuples (same shape as existing adapters).
2. Add a fixture file in `tests/benchmarks/datasets/fixtures/{name}_sample.json`.
3. Add tests to `tests/benchmarks/test_external.py`.
4. Register the dataset slug in `run_external.py`'s `DATASET_CHOICES`.

The `ExternalScenario` base class handles ingestion and teardown automatically.

---

## Deterministic CSR Harness

### Overview

The CSR (Constraint Satisfaction Rate) harness is the standing,
deterministic regression gate the external harness cannot be: the same corpus
and query produce a **bit-identical score every run** — no LLM judge, no
embedding model, no Redis-module command, identical on Redis and Valkey. It
adapts CogBench's *scoring methodology* (not its task suite): each test case
is `(planted corpus, standard query, adversarial query, assertions)`, scored
by deterministic assertions over the ranked list that
`ContextAssembler.assemble()` returns.

It exists to catch #409-class regressions — "retrieval is query-independent;
gibberish and a real query return the bit-identical result set" — which
shipped to users and was caught only by a hand-rolled adversarial audit.

### Metrics and What They Mean

| Metric | Meaning |
|--------|---------|
| **CSR** (per case) | Passed assertions / total assertions (fractional) |
| **RSR (standard)** | Mean case CSR for the standard queries |
| **RSR (adversarial)** | Mean case CSR for the authored adversarial paraphrases |
| **Adversarial Gap** | `RSR(standard) − RSR(adversarial)` |

Two signals, with **opposite** signatures:

- A **large Adversarial Gap** on the lexical path means **keyword
  dependence** — retrieval only works when the query shares surface tokens
  with the stored memory. Expected of pure BM25 and flagged in the report
  (`ADVERSARIAL_GAP_ALERT`), it is **not** the #409 signature.
- **Query-blindness** (the #409 signature) is the opposite: a query-blind
  path produces the **identical ranked list** for the standard and
  adversarial query (Gap = 0 exactly) *and* a **low standard CSR** (the
  ranking ignores the query, so it cannot satisfy query-relevance
  assertions). The detector is `rankings_identical AND csr_std <
  QUERY_BLIND_CSR_ALERT`, never the size of the gap.

The seed suite carries a case pair proving the detector discriminates:
`query_blind_409` (lexical — different rankings, high standard CSR) and
`composite_control_409` (query-blind by construction — identical rankings,
low standard CSR, flag fires).

### Why Lexical-Only

Retrieval runs through `BM25Field` (pure Lua over core Redis commands) so
`retrieval_mode="auto"` resolves to `"lexical"` — genuinely query-sensitive
*and* deterministic. Hybrid/embedding CSR is out of scope by design: float
embeddings and model versioning break "same input → identical score". The
adversarial queries are **authored fixture data** (committed paraphrases, no
runtime rewrite step, no synonym RNG), so the adversarial input is
byte-identical every run.

### Running It

```bash
# CI gate (pytest, DB-15 isolation, gates on determinism + suite health +
# the discriminative check — never on RSR/Gap magnitudes):
pytest tests/benchmarks/test_csr.py -q

# Manual run — writes tests/benchmarks/results/csr/csr_{date}.{json,md}
# and csr_latest.{json,md}:
python -m tests.benchmarks.csr.run_csr

# Summary only, no report written:
python -m tests.benchmarks.csr.run_csr --dry-run
```

The JSON report records `executed_path` per run (a zero-BM25-hit query
silently falls back to the query-blind composite path inside the assembler;
the harness pre-flights every query so a fallback can never masquerade as a
lexical number) and `rankings_identical` per case.

To add a test case, see "Adding a CsrTestCase" in `tests/benchmarks/README.md`.

## Subconscious Injection Quality (SIQ) Harness

### Overview

SIQ is Popoto's **native** benchmark. It measures the
one thing composite (query-blind) retrieval does that no public benchmark
scores: *without an explicit query cueing it, did the right memory get injected
into context at the right turn?* Every other harness on this page (the external
LongMemEval-S/LoCoMo runs, the Tier-5 judged-answer harness, even CSR) is
**query-driven** — an explicit question or `query_cues` dict is supplied and the
harness scores whether the right evidence came back. SIQ is the complement.

Each case is a multi-turn agent **trace**: a later turn needs a memory that was
established several turns earlier, but the turn's own message never lexically
restates it (coreference, implication, or need-to-know). This is exactly the
regime where query-blind importance/decay ranking should beat query-driven
retrieval — and where a pure retriever scores ~0 by construction. The traces are
**committed deterministic fixtures** (CSR discipline: no runtime generation RNG,
no wall-clock in ranking, bit-identical scores every run), and retrieval runs
through `ContextAssembler` in `composite` mode (a plain `importance` SortedField,
no BM25/embedding field on the model, so the pull path is genuinely query-blind).

An authoring **cue-blindness lint** makes the ground truth un-gameable: using the
*real* BM25 tokenizer (`src.popoto.fields._tokenizer.tokenize` — the same
preprocessing BM25 indexes with), `lint_trace` rejects any trace whose
`should_recall` turn shares even one indexed token with the target memory. The
constraint only ever gets *harder* to satisfy, never easier.

### Metrics and What They Mean

| Metric | Meaning |
|--------|---------|
| **Injection Precision @ budget** | Of the memories injected under the `max_items`/`max_tokens` budget at an evaluation turn, the fraction that are ground-truth useful |
| **Injection Recall @ budget** | Of that turn's `should_recall` targets, the fraction actually injected |
| **Anticipation lead time** | Per memory: the number of consecutive turns immediately before it becomes explicitly relevant during which it was already injected (rewards proactive recall; a query retriever scores 0 here by construction) |
| **Budget efficiency** | `useful_tokens / injected_tokens` — quality tied to the token budget the recipe already enforces |

Precision, recall, and budget efficiency are evaluated **only at turns that
carry a `should_recall` annotation** — the moments of defined information need.
Narrative turns contribute nothing to them; proactive injection at those turns
is credited by *anticipation lead time* instead. Edge cases resolve to
`None` (undefined), never a `ZeroDivisionError`: precision is `None` when
nothing was injected, recall is `None` at a non-evaluation turn, and a memory
never injected when it mattered is a **miss** (excluded from the mean, counted
separately) rather than a bogus lead value.

### Why It's Competitor-Fair

`SiqAdapter` (a `Protocol`, mirroring the Tier-5 `JudgeProtocol`) is the
extension point: any memory system replayed turn-by-turn can be scored on
identical footing. Two adapters ship:

- **`NativeAdapter`** — Popoto's query-blind composite mode (the system under
  test); the composite-mode invariant is asserted before scoring.
- **`QueryOnlyStubAdapter`** — a dependency-free, deterministic *query-driven*
  baseline (the Mem0/Zep/Hindsight stand-in). It injects only memories whose
  content lexically overlaps the current message, so by the cue-blindness lint
  it injects **nothing** at the recall turn — scoring ~0 recall and all-miss
  anticipation *by construction*. That near-zero baseline is the harness's own
  validity proof (asserted in `test_siq.py`), not a rigged result.

Real Mem0/Zep/Hindsight adapters (heavyweight optional deps + live API keys) are
a tracked follow-up; no competitor numbers are fabricated here. An optional
LLM-judged "usefulness" cross-check reuses the Tier-5 pinned judge
(`gpt-4o-mini`, temperature 0) and is never in the default/CI path.

!!! note "No Popoto SIQ score is published"
    The harness runs against four committed fixtures and both adapters, and the
    scores are asserted in `test_siq.py` as a validity check on the harness
    itself. They are not published as a result, because the only comparator
    that currently exists is `QueryOnlyStubAdapter`, a stand-in that scores
    near zero *by construction*, since the cue-blindness lint guarantees the
    recall turn shares no indexed token with the target. Reporting a Popoto
    number beside it would be reporting the lint, not a capability. A published
    SIQ number waits on a real competitor adapter
    ([#486](https://github.com/tomcounsell/popoto/issues/486),
    [#487](https://github.com/tomcounsell/popoto/issues/487)). Run it yourself
    with the commands below if you want the current values.

Everything is Valkey-safe — core Redis commands only, no modules — and the
whole default suite needs no network, no model download, and no API key.

### DB Hygiene

The CI-facing surface is `tests/benchmarks/test_siq.py`, which runs under the
pytest **db15** isolation plugin like every other `test_*.py` — it plants
per-trace, uniquely-prefixed model classes and tears them down, never touching
db0. The optional `run_siq.py` CLI is a manual (non-pytest) report generator, so
it reuses `run_external`'s bench-DB machinery: a dedicated bench DB (default
**14**, `POPOTO_BENCH_DB` override, **db0 rejected**), pointed at only at
`main()` time. Point the CLI away from any in-flight external run (which also
uses db14), e.g. `POPOTO_BENCH_DB=13`.

### Running It

```bash
# CI gate (pytest, DB-15 isolation, deterministic — no network, no API key):
pytest tests/benchmarks/test_siq.py -q

# Manual run — writes tests/benchmarks/results/siq/siq_{date}_{adapter}.{json,md}
# and siq_latest_{adapter}.{json,md}. Use a free bench DB (db0 rejected):
POPOTO_BENCH_DB=13 python -m tests.benchmarks.siq.run_siq --adapter native
POPOTO_BENCH_DB=13 python -m tests.benchmarks.siq.run_siq --adapter query_stub

# Summary only, no report written:
POPOTO_BENCH_DB=13 python -m tests.benchmarks.siq.run_siq --dry-run
```

To add a trace, drop a committed JSON fixture in `tests/benchmarks/siq/fixtures/`
(schema in `tests/benchmarks/siq/corpus.py`); `lint_trace` enforces the
cue-blindness and anticipation-window authoring rules at load time.

## RLT (Retrieval Latency & Throughput) Harness

### Overview

RLT is the axis no other harness on this page measures: **speed
under load**, not retrieval/injection quality. Popoto's substrate premise is
RAM-speed Redis/Valkey memory with no separate vector-service round-trip — RLT
is the harness that puts a number on that claim, jointly with recall so the
result can't be read as "fast but wrong" or "accurate but slow" in isolation.

Five metrics, one submodule each under `tests/benchmarks/rlt/`:

1. **Latency** — p50/p95/p99 per retrieval + end-to-end assemble latency
   (`latency.py`). `ContextAssembler.assemble()` already *is* the full
   retrieve→rank→inject pipeline, so "per retrieval" and "end-to-end assemble"
   are the same measured call in this harness — both labels refer to timing
   `assemble()` itself; there is no separate lower-level retrieval-only API
   surface to isolate without changing `src/popoto/`.
2. **Throughput** — queries/sec at a fixed corpus size, single-threaded or
   under a bounded `ThreadPoolExecutor` (`throughput.py`).
3. **Scaling curve** — latency vs. corpus size, 10³ → 2×10⁴ (`scaling.py`, the
   maintainer's scale target; larger points are informational-only and outside
   this harness's default/CI path — not over-engineered past 20k).
4. **Live mixed workload** — concurrent turn-ingest writes + assembly reads,
   measuring read-latency degradation under write load and vice versa
   (`mixed_workload.py`). Caveat: a thread-based load generator measures
   client-side thread-scheduling overhead alongside genuine server-side
   latency; a multi-process load generator would be needed to fully isolate
   server-only behavior, which is out of scope for this harness.
5. **Recall-vs-p99 Pareto frontier** — jointly with the retrieval harness:
   "at equal p99, who recalls more; at equal recall, who's faster"
   (`pareto.py`). The recall axis is the mean of `recall_at_k()`
   (`tests/benchmarks/metrics/retrieval.py`) over the full query set per
   config, not a per-query binary value.

The corpus is a synthetic, deterministic, lexical-only (BM25) surface
(`corpus.py`) — a fixed topic vocabulary with authored (not derived) ground
truth per query, following the CSR/SIQ discipline. No EmbeddingField, so no
model download is needed to run the fast unit-test corpora.

### Percentile Convention

`rlt/latency.py`'s `percentile()` deliberately reuses the **same nearest-rank
formula** the external harness's `compute_aggregate()` already uses for its
own p50/p95 (`sorted(values)[int(len(values) * p/100)]`) rather than
introducing a second, numerically different percentile definition into this
document — RLT's and the external harness's latency numbers are directly
comparable, not apples-to-oranges.

### Headline Numbers (native Popoto, Redis)

First real run of the harness, captured on an isolated DB once the machine was
quiet (full artifact: `tests/benchmarks/results/rlt/rlt_latest_redis.json`).
Backend **redis 8.x**, Python 3.12, Apple-silicon (10 cores). These are native
Popoto (`ContextAssembler`) numbers only — competitor comparators are still to
come (see Follow-Up). Absolute latency is machine-dependent; read the *shape*
(a p50 retrieval curve that grows gently with corpus size, 3.0 ms at 1,000
records to 6.0 ms at 20,000, and the read-degradation-under-write-load ratio),
not the exact millisecond.

The comparable published anchor is MEMTIER (arXiv:2605.03675), which reports
hybrid-RRF retrieval at **96.7 ms/query** on comparable hardware. Scope the
Popoto figures before reading them against it: the curve above is the
**in-process lexical** path. Adding arms costs time. LongMemEval-S hybrid
(BM25 + CPU embedding + RRF) runs p50 41.5 ms over 500 questions on an
otherwise idle machine (57.0 ms on the 2026-08-07 re-run, which shared the
machine with a concurrent benchmark), and graph traversal runs p50 36.0 ms on
its 282-question LoCoMo slice. None of these are
compared against hosted-service latencies, which bundle a network round trip
and a different substrate.

All figures below are the exact values from the committed artifact
(`rlt_20260721_redis.json`); they vary run-to-run (warmup, OS scheduling), so
treat them as one representative snapshot, not a pinned regression target.

**Scaling curve** — latency vs. corpus size (200 samples/point):

| corpus size | p50 (ms) | p95 (ms) | p99 (ms) |
|---|---|---|---|
| 1,000 | 3.02 | 4.01 | 5.79 |
| 5,000 | 3.30 | 7.05 | 9.58 |
| 10,000 | 5.90 | 7.94 | 9.56 |
| 20,000 | 6.02 | 9.27 | 15.26 |

**Throughput** (corpus 20,000): 149.3 queries/sec single-threaded, 293.9
queries/sec at concurrency 4.

**Live mixed workload** (corpus 5,000, 4 threads): read p99 goes 6.55 → 21.98 ms
(3.35× degradation) under concurrent write load; write p99 goes 0.78 → 11.72 ms
(14.93× degradation) under concurrent read load. The *degradation ratio* (not the
absolute latency) is the live-agent-relevant number, and note the caveat above
about thread-scheduling overhead being included — in this run writes (a very
light baseline) were hit far harder in relative terms than reads.

> **Reproduce:** `python -m tests.benchmarks.rlt.run_rlt --db <isolated> --backend redis --mixed-workload`.

### Still Deferred

- **Valkey run.** The issue calls for results on **both** Redis and Valkey (the
  first benchmark where the two could measurably differ). No Valkey server was
  available in the session that produced the Redis numbers above, so the Valkey
  run is deferred — the harness is backend-agnostic (`--backend valkey` against
  a Valkey-pointed `REDIS_URL`), so it is purely an ops step, not a code change.
- **Real Mem0/Zep/vector-DB comparators.** The `RltAdapter` Protocol
  (`comparators.py`) ships with a `NativeAdapter` (Popoto) and a dependency-free
  `NullAdapter` proving the contract. **No real Mem0/Zep/vector-DB numbers are
  fabricated here** — real adapters (heavyweight optional deps + live services)
  and the recall-vs-p99 competitor Pareto are a tracked follow-up.

### Comparator Adapters

`RltAdapter` (a `Protocol`, mirroring the Tier-5 `JudgeProtocol` and SIQ's
`SiqAdapter`) is the extension point: `ingest(content) -> None` and
`query(text) -> (result_ids, latency_ms)`. Two adapters ship:

- **`NativeAdapter`** — wraps `ContextAssembler` (the system under test).
- **`NullAdapter`** — a dependency-free stub returning empty results at a
  fixed synthetic latency, proving the Protocol contract end to end without
  any real competitor.

Real Mem0/Zep/vector-DB (pgvector/Qdrant) adapters are heavyweight optional
dependencies plus live external services — implementing and running them is
explicitly a follow-up, not part of this PR.

### DB Hygiene

The CI-facing surface is `tests/benchmarks/test_rlt.py`, which runs under the
pytest **db15** isolation plugin like every other `test_*.py` in this suite —
tiny synthetic corpora (tens of records), never the real 10³–2×10⁴ scaling
range, never db0 or db14.

The manual `run_rlt.py` CLI (for the real, deferred measurement runs) requires
`--db` **explicitly** — unlike `run_external.py`'s `POPOTO_BENCH_DB` default-14
pattern, this harness has no default. `--db 0`, `--db 14`, and `--db 15` are
all rejected: 0 is production-shaped, 14 is reserved for the concurrently
running external-benchmark chain, and 15 is the project's pytest-isolation DB
(flushed by every test session — a manual run there would race with or
pollute tests).

### Running It

```bash
# CI gate (pytest, DB-15 isolation, tiny synthetic corpora):
pytest tests/benchmarks/test_rlt.py -q

# Manual real-corpus run (deferred — do NOT run against db0, db14, or db15;
# do NOT run concurrently with any other heavy benchmark chain sharing this
# machine, since RLT measures wall-clock latency):
python -m tests.benchmarks.rlt.run_rlt --db 13 --backend redis
python -m tests.benchmarks.rlt.run_rlt --db 13 --backend redis --dry-run
```

### Follow-Up

Tracked in [issue #487](https://github.com/tomcounsell/popoto/issues/487):
(1) run the real headline latency/throughput/scaling/mixed-workload
measurements on both Redis and Valkey once the machine is confirmed quiet,
against an explicitly isolated DB; (2) implement real Mem0/Zep/vector-DB
`RltAdapter`s and run a real competitor comparison producing the
recall-vs-p99 Pareto frontier this harness computes the machinery for.
