"""Run external benchmark datasets against Popoto memory retrieval.

Supports LongMemEval-S (500 questions) and LoCoMo (10 dialogues, 1986 QA pairs).
Reports Recall@1/5/10, MRR, and p50/p95 latency per dataset.
Commits results to tests/benchmarks/results/external/.

Usage:
    # Full dataset run (requires dataset download):
    python -m tests.benchmarks.run_external --dataset longmemeval-s
    python -m tests.benchmarks.run_external --dataset locomo

    # Smoke test (fast). --limit is representative by default: the subset is
    # selected with --sample stride so it spans the whole (category-grouped)
    # dataset rather than only the easiest contiguous prefix. Use
    # --sample stratified to guarantee every question_type is represented, or
    # --sample head (with --seed ignored) to reproduce legacy prefix runs.
    python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 20
    python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 12 --sample stratified --seed 0
    python -m tests.benchmarks.run_external --dataset locomo --limit 10

    # A deployment's own dated memory, from a private fixture (dated.py):
    python -m tests.benchmarks.run_external --dataset dated --fixture PATH --output DIR

    # Dry-run (ingests but prints results without saving report):
    python -m tests.benchmarks.run_external --dataset longmemeval-s --limit 5 --dry-run

    # Use fixture file for offline testing:
    python -m tests.benchmarks.run_external --dataset longmemeval-s --fixture tests/benchmarks/datasets/fixtures/longmemeval_s_sample.json

Results are saved to:
    tests/benchmarks/results/external/{dataset}_{YYYYMMDD}.{json,md}
    tests/benchmarks/results/external/{dataset}_latest.{json,md}  (symlink/copy)
"""

import argparse
import json
import logging
import os
import platform
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import redis

# Ensure project root is on path
sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from tests.benchmarks.datasets import BenchmarkItem, ground_truth_unit
from tests.benchmarks.datasets.longmemeval_s import iter_items as iter_longmemeval
from tests.benchmarks.datasets.locomo import iter_items as iter_locomo
from tests.benchmarks.datasets.dated import iter_items as iter_dated
from tests.benchmarks.metrics.retrieval import (
    leaderboard_parity_slice,
    mean_reciprocal_rank,
    recall_at_k,
)
from tests.benchmarks.scenarios.external_base import ExternalScenario
from tests.benchmarks import judge as judge_mod
from tests.benchmarks import lme_official_judge
from tests.benchmarks import extraction_axis
from tests.benchmarks import supersession_axis
from src.popoto.fields.constants import Defaults

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("ExternalBenchmark")

RESULTS_DIR = Path(__file__).parent / "results" / "external"
# Repo root, for rendering --fixture provenance as a repo-relative path (#530)
# instead of the raw absolute path a caller happened to pass, which is often
# a session-scoped scratchpad file that won't exist by the time the artifact
# is read.
REPO_ROOT = Path(__file__).resolve().parent.parent.parent

DATASET_CHOICES = ("longmemeval-s", "locomo", "dated")

# Full-dataset question counts, used only to size the judged-run cost estimate
# when ``--limit`` is not given (otherwise the estimate would read ~$0 on exactly
# the full run where cost matters most). These are the canonical dataset sizes;
# the actual judged count can be lower (skipped/empty items), so the estimate is
# an upper bound, which is the safe direction for a cost warning.
DATASET_FULL_SIZE = {"longmemeval-s": 500, "locomo": 1986}

# ---------------------------------------------------------------------------
# Benchmark DB isolation (issue #465)
# ---------------------------------------------------------------------------
#
# The external harness runs against the live default Popoto connection — db0 by
# design, because it is a benchmark rather than a pytest test, so the db15
# test-isolation plugin does not apply. Interrupted / killed / wedged runs
# leaked ExternalBenchmarkMemory / ExtMem* / $BM25:ExtMem* keys into db0
# permanently, polluting any store sharing db0 (a dogfood machine accumulated
# 1,825 stale keys). Two belt-and-braces mitigations, both scoped to this
# entrypoint (they activate only inside main(), never at import time, so pytest
# collection and the db15 plugin are unaffected):
#
#   1. Point the connection at a dedicated bench DB (default 14), mirroring the
#      plugin's db15 posture and its db0 rejection.
#   2. Sweep any pre-existing residue at run start via SCAN+DEL.

# Dedicated non-default DB for the external benchmark harness. 14 mirrors the
# plugin's db15 isolation posture (tests → 15, benchmarks → 14). Operational,
# overridable via POPOTO_BENCH_DB (like POPOTO_TEST_DB); db0 is rejected.
BENCH_DB_DEFAULT = 14

# Key patterns left behind by prior/interrupted runs. ExtMem* covers the
# per-item model keys and their sorted-index keys (ExtMem<hash>:_relevance,
# etc.); $BM25:ExtMem* covers the BM25 index keys; ExternalBenchmarkMemory:*
# covers any keys written under the pre-#701 un-renamed base class name (kept
# so residue from pre-fix runs is still swept). *:ExtMem* covers every
# special-use field key family that carries the class name *after* a colon
# rather than as a leading prefix — $Class:ExtMem<hash>, $ValidityF:ExtMem
# <hash>:validity:*, $ConfidencF:ExtMem<hash>:certainty:data,
# $KeyF:ExtMem<hash>:agent_id:*, $DecayingSortF:ExtMem<hash>:relevance:* (#701
# spike-2) — none of which the plain "ExtMem*" prefix pattern reaches. All are
# literal outside the trailing glob (``$`` is not a Redis SCAN metacharacter).
#
# *:ExternalBenchmarkMemory* is the pre-#701 counterpart of *:ExtMem* (#701
# review): a pre-fix run wrote its field keys under the shared base-class name,
# producing $BM25:ExternalBenchmarkMemory:*, $ValidityF:ExternalBenchmarkMemory:*
# and friends. "ExternalBenchmarkMemory:*" only reaches that era's *model* keys,
# and "*:ExtMem*" cannot match these at all ("ExternalBenchmarkMemory" does not
# contain the substring "ExtMem"), so without this pattern the sweep silently
# left the older field-key families behind.
_STALE_KEY_PATTERNS = (
    "ExternalBenchmarkMemory:*",
    "*:ExternalBenchmarkMemory*",
    "ExtMem*",
    "$BM25:ExtMem*",
    "*:ExtMem*",
    # $ValidityF:* covers the supersession axis's ValidityField ZSETs (#586).
    # ExternalScenario.teardown() deletes these per item, which protects items
    # 2..N, but never item 1 of a *later* process: a run killed mid-item (or
    # SIGKILLed before its teardown) leaves open-interval keys behind, and the
    # first item of the next run would see them as live records. Same literal
    # form as $BM25:ExtMem* above — ``$`` is not a Redis SCAN metacharacter.
    #
    # "*:ExtMem*" above already reaches the $ValidityF:ExtMem<hash>* keys a
    # post-#701 run writes; this pattern is still not redundant, because it also
    # reaches the pre-#701 $ValidityF:ExternalBenchmarkMemory:* family and any
    # future validity key whose model name neither pattern anticipates.
    "$ValidityF:*",
)


def _redis_py_version() -> str:
    """Return the installed redis-py version, or ``"unknown"``.

    Never raises: this feeds a report's ``machine`` block, and a completed
    benchmark run must not lose its artifact because a version string could
    not be resolved.
    """
    try:
        import redis

        return str(redis.__version__)
    except Exception:  # noqa: BLE001 - a stamp must never break a run
        return "unknown"


def _resolve_bench_db() -> int:
    """Resolve the benchmark Redis DB number.

    Priority: ``POPOTO_BENCH_DB`` env var > default (:data:`BENCH_DB_DEFAULT`,
    14). Mirrors the pytest plugin's db0 rejection so a misconfigured
    ``POPOTO_BENCH_DB=0`` cannot repollute production.

    Returns:
        The resolved bench DB number (non-zero int).

    Raises:
        ValueError: If the env value is non-integer or 0.
    """
    raw = os.environ.get("POPOTO_BENCH_DB", "").strip()
    if not raw:
        return BENCH_DB_DEFAULT
    try:
        bench_db = int(raw)
    except (ValueError, TypeError):
        raise ValueError(f"POPOTO_BENCH_DB must be an integer, got {raw!r}")
    if bench_db == 0:
        raise ValueError(
            "POPOTO_BENCH_DB=0 is not allowed — DB 0 is typically production. "
            "Use a non-zero DB (default: 14)."
        )
    return bench_db


def _point_connection_at_db(target_db: int) -> None:
    """Swap the Popoto connection pool in-place onto ``target_db``.

    Mirrors ``popoto.pytest_plugin._swap_db``: it mutates the existing
    ``POPOTO_REDIS_DB`` object rather than rebinding the global, so every module
    that imported ``POPOTO_REDIS_DB`` at load time (e.g. the scenario module)
    keeps using the correct connection. Host/port/auth are preserved from the
    current pool so a ``REDIS_URL`` with credentials keeps working.

    Called ONLY from the harness entrypoint (main()); never at import time, so
    it cannot interfere with the pytest db15 plugin.
    """
    from src.popoto import redis_db

    db_obj = redis_db.POPOTO_REDIS_DB
    current_kwargs = dict(db_obj.connection_pool.connection_kwargs)
    current_kwargs["db"] = target_db
    current_kwargs.setdefault("socket_timeout", 5)
    current_kwargs.setdefault("socket_connect_timeout", 5)
    connection_class = db_obj.connection_pool.connection_class
    new_pool = redis.ConnectionPool(connection_class=connection_class, **current_kwargs)
    old_pool = db_obj.connection_pool
    db_obj.connection_pool = new_pool
    old_pool.disconnect()


def _sweep_stale_benchmark_keys(redis_conn, patterns=_STALE_KEY_PATTERNS) -> int:
    """SCAN + DEL any benchmark residue left by prior/interrupted runs.

    Uses cursor-based SCAN (non-blocking, Valkey-safe — no Redis modules) to
    enumerate keys matching ``patterns`` and DELs them. Operates on whatever
    connection it is handed, so it targets exactly the DB the harness is
    pointed at. Reused by other harnesses (e.g. CSR) with their own patterns.

    Args:
        redis_conn: A ``redis.Redis`` client (the live Popoto connection).
        patterns: Iterable of glob patterns to sweep (default:
            :data:`_STALE_KEY_PATTERNS`, the external harness's own key shapes).

    Returns:
        The number of stale keys deleted.
    """
    deleted = 0
    for pattern in patterns:
        cursor = 0
        while True:
            cursor, keys = redis_conn.scan(cursor, match=pattern, count=500)
            if keys:
                deleted += redis_conn.delete(*keys)
            if cursor == 0:
                break
    return deleted


def _select_bench_db() -> int:
    """Point the Popoto connection at the isolated bench DB and sweep residue.

    Resolves the bench DB (env > default 14, db0 rejected), swaps the live
    connection onto it, then sweeps any stale keys left by prior runs. Both
    steps are scoped to the harness entrypoint. Returns the bench DB number.
    """
    from src.popoto.redis_db import POPOTO_REDIS_DB

    bench_db = _resolve_bench_db()
    _point_connection_at_db(bench_db)
    logger.info(
        "Benchmark isolation: Popoto connection pointed at DB %d "
        "(override via POPOTO_BENCH_DB; db0 rejected).",
        bench_db,
    )
    swept = _sweep_stale_benchmark_keys(POPOTO_REDIS_DB)
    logger.info(
        "Swept %d stale benchmark key(s) from DB %d at startup.",
        swept,
        bench_db,
    )
    return bench_db


def _teardown_bench_db(bench_db: int) -> None:
    """Sweep this harness's residue from the bench DB after a run.

    The startup sweep (:func:`_select_bench_db`) protects the *next* run, but a
    completed run that never sweeps at exit leaves its own keys behind (issue
    #490 observed ~1251 stray keys accumulating in DB 14). This sweeps only the
    external harness's own key shapes (:data:`_STALE_KEY_PATTERNS`), never a
    blanket ``flushdb`` — DB 14 is shared with concurrently-running benchmarks,
    so a flush would nuke a neighbour's in-flight keyspace. Best-effort: swallows
    connection errors so a teardown hiccup never masks the run's real exit code.
    """
    try:
        from src.popoto.redis_db import POPOTO_REDIS_DB

        swept = _sweep_stale_benchmark_keys(POPOTO_REDIS_DB)
        logger.info(
            "Swept %d benchmark key(s) from DB %d at teardown.",
            swept,
            bench_db,
        )
    except Exception as exc:  # noqa: BLE001 - teardown must never crash the run
        logger.warning("Benchmark teardown sweep failed (non-fatal): %s", exc)


# ---------------------------------------------------------------------------
# Per-question result
# ---------------------------------------------------------------------------


class QuestionResult:
    """Metrics for a single benchmark question."""

    def __init__(
        self,
        item_id: str,
        recall_at_1: float,
        recall_at_5: float,
        recall_at_10: float,
        mrr: float,
        retrieval_ms: float,
        status: str,
        error: str = "",
        metadata: dict = None,
    ):
        self.item_id = item_id
        self.recall_at_1 = recall_at_1
        self.recall_at_5 = recall_at_5
        self.recall_at_10 = recall_at_10
        self.mrr = mrr
        self.retrieval_ms = retrieval_ms
        self.status = status
        self.error = error
        self.metadata = metadata or {}

    def to_dict(self) -> dict:
        return {
            "item_id": self.item_id,
            "recall_at_1": self.recall_at_1,
            "recall_at_5": self.recall_at_5,
            "recall_at_10": self.recall_at_10,
            "mrr": self.mrr,
            "retrieval_ms": self.retrieval_ms,
            "status": self.status,
            "error": self.error,
            "metadata": self.metadata,
        }


# ---------------------------------------------------------------------------
# Run one item
# ---------------------------------------------------------------------------


def load_token_budget(artifact: dict) -> dict:
    """``{item_id: context_tokens}`` from a judged artifact's questions.

    Items with no recorded ``context_tokens`` (artifacts written before it
    was recorded, or failed retrievals) are left out, so they run uncapped.
    """
    out = {}
    for q in artifact.get("questions", []):
        meta = q.get("metadata") or {}
        if isinstance(meta, dict) and isinstance(meta.get("context_tokens"), int):
            out[q["item_id"]] = meta["context_tokens"]
    return out


def run_item(
    item: BenchmarkItem,
    retrieval_mode: str = "lexical",
    extraction_provider=None,
    extraction_stats=None,
    supersession_arm: str = "none",
    memory_metadata: str = "speaker-time",
    use_now: bool = True,
    assembler_options: dict | None = None,
    consolidation_provider=None,
    consolidation_stats=None,
    consolidation_workers: int = 8,
    observation_provider=None,
    observation_stats=None,
) -> QuestionResult:
    """Run a single benchmark item through ExternalScenario.

    Args:
        item: BenchmarkItem from a dataset adapter.
        retrieval_mode: ``"lexical"`` (BM25 only), ``"hybrid"`` (BM25 +
            vector via RRF), or ``"vector"`` (EmbeddingField-only, pure
            cosine — harness-local diagnostic). Threaded into the scenario.
        supersession_arm: ``"none"`` (default, byte-identical to the
            committed baseline) or ``"content-identity"`` (#692's label-blind
            supersession producer; see ``supersession_axis``).

    Returns:
        QuestionResult with recall metrics and latency.
    """
    scenario = ExternalScenario(
        item=item,
        retrieval_mode=retrieval_mode,
        extraction_provider=extraction_provider,
        extraction_stats=extraction_stats,
        supersession_arm=supersession_arm,
        memory_metadata=memory_metadata,
        use_now=use_now,
        assembler_options=assembler_options,
        consolidation_provider=consolidation_provider,
        consolidation_stats=consolidation_stats,
        consolidation_workers=consolidation_workers,
        observation_provider=observation_provider,
        observation_stats=observation_stats,
    )
    scenario_result = scenario.execute()

    if scenario_result.status != "ok":
        return QuestionResult(
            item_id=item.item_id,
            recall_at_1=0.0,
            recall_at_5=0.0,
            recall_at_10=0.0,
            mrr=0.0,
            retrieval_ms=0.0,
            status=scenario_result.status,
            error=scenario_result.error_message,
            metadata=scenario_result.metadata,
        )

    r1 = recall_at_k(scenario_result.retrieved_ids, scenario_result.relevant_ids, 1)
    r5 = recall_at_k(scenario_result.retrieved_ids, scenario_result.relevant_ids, 5)
    r10 = recall_at_k(scenario_result.retrieved_ids, scenario_result.relevant_ids, 10)
    mrr = mean_reciprocal_rank(
        scenario_result.retrieved_ids, scenario_result.relevant_ids
    )
    retrieval_ms = scenario_result.metadata.get("retrieval_ms", 0.0)
    # Diagnostic for answers that need every piece of evidence (multi-session
    # counting, multi-hop): the share of ground-truth units anywhere in the
    # full retrieved budget, not just the top 10. Recorded per question only.
    relevant = set(scenario_result.relevant_ids)
    if relevant:
        scenario_result.metadata["evidence_coverage"] = round(
            len(relevant & set(scenario_result.retrieved_ids)) / len(relevant), 4
        )

    return QuestionResult(
        item_id=item.item_id,
        recall_at_1=r1,
        recall_at_5=r5,
        recall_at_10=r10,
        mrr=mrr,
        retrieval_ms=retrieval_ms,
        status="ok",
        metadata=scenario_result.metadata,
    )


# ---------------------------------------------------------------------------
# Aggregate results
# ---------------------------------------------------------------------------


def _by_question_type(ok: list[QuestionResult]) -> dict:
    """Per-``question_type`` metric breakdown over the successful results.

    Groups ``ok`` results by their ``question_type`` metadata (empty/``None``
    routes to ``"(unlabeled)"``) and reports n + R@1/R@5/R@10/MRR per category.
    Categories are returned in sorted key order for a stable report.
    """
    groups: dict = {}
    for r in ok:
        qt = r.metadata.get("question_type") or "(unlabeled)"
        groups.setdefault(qt, []).append(r)

    breakdown: dict = {}
    for qt in sorted(groups, key=str):
        rs = groups[qt]
        breakdown[qt] = {
            "n": len(rs),
            "recall_at_1": round(statistics.mean(r.recall_at_1 for r in rs), 4),
            "recall_at_5": round(statistics.mean(r.recall_at_5 for r in rs), 4),
            "recall_at_10": round(statistics.mean(r.recall_at_10 for r in rs), 4),
            "mrr": round(statistics.mean(r.mrr for r in rs), 4),
        }
    return breakdown


def compute_aggregate(
    results: list[QuestionResult],
    dataset: str,
    sample_mode: str = "head",
    seed: int = 0,
    limit=None,
    retrieval_mode: str = "lexical",
    extraction: dict = None,
    fixture: str = None,
    corpus_sampled_from: int = None,
    supersession_arm: str = "none",
) -> dict:
    """Compute aggregate metrics over all question results.

    Args:
        results: List of QuestionResult objects.
        dataset: Dataset name for labeling.
        sample_mode: Sampling mode used for this run (recorded for
            reproducibility).
        seed: RNG seed used for this run (recorded for reproducibility).
        limit: ``--limit`` value used for this run (``None`` = full dataset).
        retrieval_mode: ``"lexical"``, ``"hybrid"``, or ``"vector"`` — the
            retrieval mode the run was executed in (recorded and surfaced in
            the report).
        fixture: ``--fixture`` path used for this run, if any.
        corpus_sampled_from: Size of the item pool ``--limit`` sampled from —
            i.e. the fixture's full item count when ``--fixture`` scoped the
            corpus before sampling, so a bounded run over a small fixture
            subset is distinguishable from one over the full dataset.

    Returns:
        Dict with aggregate metrics, per-``question_type`` breakdown, the
        sampling parameters, and per-question detail.
    """
    ok = [r for r in results if r.status == "ok"]
    errors = [r for r in results if r.status == "error"]
    skipped = [r for r in results if r.status not in ("ok", "error")]

    n_total = len(results)
    n_ok = len(ok)
    n_errors = len(errors)
    n_skipped = len(skipped)

    if ok:
        avg_r1 = statistics.mean(r.recall_at_1 for r in ok)
        avg_r5 = statistics.mean(r.recall_at_5 for r in ok)
        avg_r10 = statistics.mean(r.recall_at_10 for r in ok)
        avg_mrr = statistics.mean(r.mrr for r in ok)
        latencies = sorted(r.retrieval_ms for r in ok if r.retrieval_ms > 0)
        n_lat = len(latencies)
        p50 = latencies[int(n_lat * 0.50)] if n_lat else 0.0
        p95 = (
            latencies[int(n_lat * 0.95)]
            if n_lat >= 2
            else (latencies[-1] if latencies else 0.0)
        )
    else:
        avg_r1 = avg_r5 = avg_r10 = avg_mrr = 0.0
        p50 = p95 = 0.0

    if retrieval_mode == "hybrid":
        mode_notes = [
            "Retrieval mode: hybrid — ContextAssembler.assemble() is the "
            "primary path; effective mode resolves to 'hybrid'.",
            "Hybrid fuses BM25 (lexical) + vector (all-MiniLM-L6-v2, 384-dim, "
            "in-process numpy cosine) via Reciprocal Rank Fusion (k=60).",
        ]
    elif retrieval_mode == "graph":
        mode_notes = [
            "Retrieval mode: graph — ContextAssembler.assemble() with the "
            "#462/#483 graph-traversal arm enabled "
            "(graph_traversal_relationship_fields=['prev_turn']).",
            "Same BM25 lexical arm as the 'lexical' baseline, plus a graph arm "
            "fused via RRF: CoOccurrenceField.propagate() + "
            "graph_traversal.expand_relationships() over a self-referential "
            "Relationship, seeded from the BM25 top-5, confidence/decay-"
            "modulated hop admission.",
            "EDGE CAVEAT: LoCoMo/LongMemEval ship no annotated entity graph, "
            "so the harness builds CONVERSATIONAL-ADJACENCY edges at ingest "
            "(turn i <-> turn i-1 within a session). This measures the "
            "traversal mechanism over adjacency edges, NOT a semantic "
            "association graph.",
        ]
    elif retrieval_mode == "vector":
        mode_notes = [
            "Retrieval mode: vector — pure cosine over the EmbeddingField "
            "(all-MiniLM-L6-v2, 384-dim, in-process numpy cosine); "
            "ContextAssembler is BYPASSED (auto-mode would resolve an "
            "embedding-only model to 'composite', which is query-blind, so "
            "the harness ranks by raw cosine directly). No BM25, no RRF, no "
            "graph.",
        ]
    else:
        mode_notes = [
            "Retrieval mode: lexical — ContextAssembler.assemble() is the "
            "primary path; effective mode resolves to 'lexical'.",
            "Lexical uses BM25 (query-sensitive) only; no vector/embedding "
            "signal is fused in this mode.",
        ]

    by_qt = _by_question_type(ok)

    # Leaderboard-parity slice (issue #454): re-aggregate with LoCoMo's cat-5
    # ("adversarial") excluded, so the run lines up against the common
    # no-adversarial 1540-QA boards. Emitted only when cat-5 is actually
    # present (LoCoMo), so LongMemEval reports are unchanged. Derived from the
    # per-category breakdown, so it is reproducible from the committed artifact
    # without re-running. See docs/benchmarks.md for the audit and the caveat:
    # this snapshot's cat-5 is answerable/evidence-grounded, not refusal-style.
    parity = leaderboard_parity_slice(by_qt, exclude_categories=("5",))
    include_parity = bool(parity["excluded"])

    # Ranking unit (#514): the single granularity every retrieved record was
    # collapsed to. Recorded so a number can never be read without knowing what
    # was ranked, and so a future granularity change is visible in the diff.
    unit = ground_truth_unit(dataset)
    ranking_unit = {
        "unit": unit,
        "dedup": "gold-blind, first occurrence wins",
        "description": (
            f"Every retrieved record is collapsed to its {unit} ID before "
            f"scoring — gold and non-gold alike. The unit is fixed by the "
            f"dataset's ground-truth granularity and resolved before "
            f"retrieval, so the answer key affects only the final metric "
            f"(issue #514)."
        ),
    }

    # Provenance (#530): render --fixture repo-relative when it lives inside
    # the repo, so the recorded path still resolves for someone checking out
    # the commit later. A fixture outside the repo (e.g. a session scratchpad)
    # cannot be made reproducible by reformatting its path — record it as an
    # absolute path so the record is honest about not being self-contained,
    # rather than fabricating a repo-relative path that doesn't exist.
    fixture_str = None
    if fixture:
        fixture_path = Path(fixture)
        try:
            fixture_str = str(fixture_path.resolve().relative_to(REPO_ROOT))
        except ValueError:
            fixture_str = str(fixture_path)

    # Supersession producer (#692): sum the per-item SupersessionStats dicts
    # (each item builds its own scenario, hence its own stats instance — this
    # is the run-level aggregate). Only meaningful for a non-"none" arm; "none"
    # writes no supersession keys into per-item metadata at all, so the block
    # is present but zeroed rather than absent (mirrors extraction's always-
    # present "raw" default above — a number is never read without a label).
    supersession_keys = (
        "units_seen",
        "units_with_identity",
        "identity_groups",
        "plain_writes",
        "identity_writes",
        "n_supersessions",
        "producer_failures",
    )
    sup_totals = {k: 0 for k in supersession_keys}
    sup_excluded_keys_total = 0
    sup_excluded_hits_total = 0
    sup_measurement_failures_total = 0
    for r in results:
        md = r.metadata or {}
        for k in supersession_keys:
            sup_totals[k] += md.get(k, 0) or 0
        sup_excluded_keys_total += md.get("n_excluded_keys", 0) or 0
        sup_excluded_hits_total += md.get("n_excluded_hits", 0) or 0
        sup_measurement_failures_total += md.get("measurement_failures", 0) or 0
    supersession_block = {
        "arm": supersession_arm,
        "n_excluded_keys_total": sup_excluded_keys_total,
        "n_excluded_hits_total": sup_excluded_hits_total,
        "measurement_failures": sup_measurement_failures_total,
        **sup_totals,
    }

    now = datetime.now(timezone.utc)
    aggregate = {
        "dataset": dataset,
        "retrieval_mode": retrieval_mode,
        "ranking_unit": ranking_unit,
        "supersession": supersession_block,
        # Ingest arm (#489): which extraction path produced the records this
        # run retrieved over. Always present so a number can never be read
        # without knowing whether it came from raw turns or extracted facts.
        "extraction": extraction
        or {"arm": "raw", "description": "One record per turn, verbatim."},
        "run_date": now.strftime("%Y-%m-%d"),
        "run_timestamp": now.isoformat(),
        "sampling": {
            "sample_mode": sample_mode,
            "seed": seed,
            "limit": limit,
            # Provenance: --fixture scopes the corpus BEFORE sampling, so a
            # limit of 100 against a 2-dialogue subset is not the same run as
            # a limit of 100 against the full corpus. Recorded so a bounded
            # run can never be mistaken for a full-corpus baseline.
            "fixture": fixture_str,
            "corpus_full_size": DATASET_FULL_SIZE.get(dataset),
            **(
                {"corpus_sampled_from": corpus_sampled_from}
                if corpus_sampled_from is not None
                else {}
            ),
        },
        # redis_version and bench_db are recorded because a retrieval metric on
        # this axis is redis-py-version-dependent and DB-dependent: CLAUDE.md
        # requires the environment to be stated alongside any count, and the
        # benchmark README already promised every number carried its redis-py
        # version — a promise this block did not keep until #586. Never raises:
        # an unresolvable version degrades to "unknown" rather than losing a
        # completed run's report at serialization time.
        "machine": {
            "python_version": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "redis_version": _redis_py_version(),
            "bench_db": _resolve_bench_db(),
        },
        "by_question_type": by_qt,
        "summary": {
            "n_total": n_total,
            "n_ok": n_ok,
            "n_errors": n_errors,
            "n_skipped": n_skipped,
            "recall_at_1": round(avg_r1, 4),
            "recall_at_5": round(avg_r5, 4),
            "recall_at_10": round(avg_r10, 4),
            "mrr": round(avg_mrr, 4),
            "p50_ms": round(p50, 2),
            "p95_ms": round(p95, 2),
        },
        "notes": mode_notes
        + [
            f"Ranking unit: {unit} — {ranking_unit['description']}",
            "LoCoMo: image-only turns skipped (text-only evaluation).",
        ],
        "questions": [r.to_dict() for r in results],
    }
    if include_parity:
        aggregate["leaderboard_parity"] = parity
    return aggregate


# ---------------------------------------------------------------------------
# Judged-answer stage (Tier 5, issue #458)
# ---------------------------------------------------------------------------


def apply_subset(items: list, subset_path: Path, dataset: str) -> list:
    """Keep only the items whose ids the subset file lists for ``dataset``.

    The file is ``{dataset: [item_id, ...]}``. Items come back in corpus order.
    An id the corpus no longer has is an error, never silently dropped: a
    shrunken subset would make two runs look comparable when they are not.

    Raises:
        KeyError: The file lists no ids for ``dataset``.
        ValueError: An id in the file is not in ``items``.
    """
    with open(subset_path) as f:
        wanted = json.load(f)[dataset]
    wanted_set = set(wanted)
    kept = [it for it in items if it.item_id in wanted_set]
    missing = wanted_set - {it.item_id for it in kept}
    if missing:
        raise ValueError(
            f"{len(missing)} subset ids not in the {dataset} corpus, "
            f"e.g. {sorted(missing)[:3]}"
        )
    return kept


def _is_adversarial(item: BenchmarkItem) -> bool:
    """True if ``item`` is a LoCoMo adversarial (cat-5) / unanswerable question.

    Adversarial items test *refusal*, which the verbatim Mem0/GAM factual-match
    judge cannot score meaningfully, so they are excluded from the headline
    judged accuracy and reported separately (a dedicated refusal metric is #463;
    the cat-5 scoring audit that recommended it was #454).
    """
    md = item.metadata or {}
    if md.get("adversarial"):
        return True
    return md.get("question_type") in (5, "5")


def judge_one(
    item: BenchmarkItem,
    q_result: "QuestionResult",
    client,
    retry_sleep=time.sleep,
    prompt_template=None,
    official_judge=False,
) -> dict:
    """Generate an answer for ``item`` from its retrieved memories, then judge it.

    Gated by the caller on ``q_result.status == "ok"``. Each LLM call retries with
    backoff; a final failure is captured as ``judge_status == "judge_error"`` so a
    single transient error never crashes the run.

    Returns:
        A per-item judged-result dict.
    """
    context_texts = q_result.metadata.get("retrieved_contents", []) or []
    context = q_result.metadata.get("retrieved_context")
    gold = (item.metadata or {}).get("answer", "") or ""
    question = item.query
    adversarial = _is_adversarial(item)
    base = {
        "item_id": item.item_id,
        "question_type": q_result.metadata.get("question_type", ""),
        "adversarial": adversarial,
    }
    try:
        generated = judge_mod.call_with_retry(
            lambda: judge_mod.generate_answer(
                client,
                question,
                context_texts,
                context=context,
                prompt_template=prompt_template,
            ),
            sleep=retry_sleep,
        )
        label, raw = judge_mod.call_with_retry(
            lambda: judge_mod.judge_answer(client, question, gold, generated),
            sleep=retry_sleep,
        )
        base.update(
            {
                "context": context,
                "generated_answer": generated,
                "judge_label": label,
                "judge_status": "ok",
            }
        )
        if official_judge:
            # A failure here leaves the Mem0-judge result standing and marks
            # only the official label missing.
            try:
                ok, _raw = judge_mod.call_with_retry(
                    lambda: lme_official_judge.judge_official(
                        client,
                        item.item_id,
                        str(base["question_type"]),
                        question,
                        str(gold),
                        generated,
                    ),
                    sleep=retry_sleep,
                )
                base["official_label"] = "CORRECT" if ok else "WRONG"
            except Exception as exc:  # noqa: BLE001
                base["official_label"] = ""
                base["official_error"] = str(exc)
    except Exception as exc:  # noqa: BLE001 - captured per-item, not fatal
        base.update(
            {
                "generated_answer": "",
                "judge_label": "",
                "judge_status": "judge_error",
                "judge_error": str(exc),
            }
        )
    return base


def compute_official_block(judged_results: list) -> dict:
    """LongMemEval official-judge accuracy, overall and per question type.

    Over the items the Mem0 judge scored (ok, non-adversarial) that also got an
    official label; items whose official call failed are counted, not scored.
    """
    ok = [
        r for r in judged_results if r["judge_status"] == "ok" and not r["adversarial"]
    ]
    labelled = [r for r in ok if r.get("official_label")]
    by_type: dict = {}
    for r in labelled:
        by_type.setdefault(str(r.get("question_type") or "(unlabeled)"), []).append(r)

    def acc(rs):
        n = len(rs)
        c = sum(1 for r in rs if r["official_label"] == "CORRECT")
        return {"n": n, "n_correct": c, "accuracy": round(c / n, 4) if n else 0.0}

    out = acc(labelled)
    out["n_official_errors"] = len(ok) - len(labelled)
    out["by_question_type"] = {qt: acc(rs) for qt, rs in sorted(by_type.items())}
    return out


def _judged_by_question_type(scored: list) -> dict:
    """Per-``question_type`` judged-accuracy breakdown over scored (non-adversarial,
    non-error) judged results."""
    groups: dict = {}
    for r in scored:
        qt = r.get("question_type") or "(unlabeled)"
        groups.setdefault(str(qt), []).append(r)
    out: dict = {}
    for qt in sorted(groups, key=str):
        rs = groups[qt]
        n_correct = sum(1 for r in rs if r["judge_label"] == "CORRECT")
        out[qt] = {
            "n": len(rs),
            "n_correct": n_correct,
            "judged_accuracy": round(n_correct / len(rs), 4) if rs else 0.0,
        }
    return out


def compute_judged_block(judged_results: list, n_total: int) -> dict:
    """Aggregate per-item judged results into the artifact's ``judged`` block.

    The headline ``judged_accuracy`` is computed over **scored** items only —
    excluding judge errors, skipped (non-ok retrieval) items, AND adversarial
    (cat-5) items, whose refusal semantics the factual-match judge cannot score.
    Adversarial items are reported separately under ``adversarial``.

    Args:
        judged_results: Per-item dicts from :func:`judge_one` (ok items only).
        n_total: Total items in the run (for the skipped count).

    Returns:
        The ``judged`` aggregate block.
    """
    errors = [r for r in judged_results if r["judge_status"] == "judge_error"]
    ok = [r for r in judged_results if r["judge_status"] == "ok"]
    adversarial = [r for r in ok if r["adversarial"]]
    scored = [r for r in ok if not r["adversarial"]]

    n_correct = sum(1 for r in scored if r["judge_label"] == "CORRECT")
    n_scored = len(scored)
    adv_correct = sum(1 for r in adversarial if r["judge_label"] == "CORRECT")

    return {
        "n_total": n_total,
        "n_judged": len(judged_results),
        "n_judged_skipped": n_total - len(judged_results),
        "n_judge_errors": len(errors),
        "n_adversarial_excluded": len(adversarial),
        "n_scored": n_scored,
        "n_correct": n_correct,
        # Headline: excludes errors, skips, and adversarial items.
        "judged_accuracy": round(n_correct / n_scored, 4) if n_scored else 0.0,
        "by_question_type": _judged_by_question_type(scored),
        "adversarial": {
            "n": len(adversarial),
            "n_correct": adv_correct,
            "note": (
                "Adversarial (cat-5) items test refusal; the factual-match "
                "Mem0/GAM judge cannot score them meaningfully. Reported for "
                "transparency only, EXCLUDED from judged_accuracy. Refusal "
                "metric tracked in #463."
            ),
        },
    }


# ---------------------------------------------------------------------------
# Report generation
# ---------------------------------------------------------------------------


def build_markdown_report(aggregate: dict) -> str:
    """Build a Markdown summary report from aggregate results.

    Args:
        aggregate: Output of compute_aggregate().

    Returns:
        Markdown string.
    """
    ds = aggregate["dataset"]
    s = aggregate["summary"]
    run_date = aggregate["run_date"]
    machine = aggregate["machine"]
    retrieval_mode = aggregate.get("retrieval_mode", "lexical")
    sampling = aggregate.get("sampling", {})
    sample_mode = sampling.get("sample_mode", "head")
    seed = sampling.get("seed", 0)
    limit = sampling.get("limit")
    limit_str = "all" if limit is None else str(limit)
    # Ranking unit (#514). Older artifacts predate the field; label them so a
    # regenerated page never implies a unit the run did not use.
    ranking_unit = aggregate.get("ranking_unit") or {}
    unit_label = ranking_unit.get("unit", "unrecorded (pre-#514 artifact)")
    unit_dedup = ranking_unit.get("dedup", "")

    lines = [
        f"# Popoto External Benchmark: {ds}",
        "",
        f"**Run date:** {run_date}  ",
        f"**Retrieval mode:** {retrieval_mode}  ",
        f"**Ranking unit:** {unit_label}"
        + (f" ({unit_dedup})" if unit_dedup else "")
        + "  ",
        f"**Python:** {machine['python_version']}  ",
        f"**Platform:** {machine['platform']}  ",
        f"**redis-py:** {machine.get('redis_version', 'unknown')}  ",
        f"**Bench DB:** {machine.get('bench_db', 'unknown')}  ",
        f"**Sample mode:** {sample_mode}  ",
        f"**Seed:** {seed}  ",
        f"**Limit:** {limit_str}  ",
        "",
        "## Summary",
        "",
        "| Metric | Value |",
        "|--------|-------|",
        f"| Questions evaluated | {s['n_ok']} / {s['n_total']} |",
        f"| Errors | {s['n_errors']} |",
        f"| Skipped | {s['n_skipped']} |",
        f"| Recall@1 | {s['recall_at_1']:.4f} |",
        f"| Recall@5 | {s['recall_at_5']:.4f} |",
        f"| Recall@10 | {s['recall_at_10']:.4f} |",
        f"| MRR | {s['mrr']:.4f} |",
        f"| Latency p50 (ms) | {s['p50_ms']} |",
        f"| Latency p95 (ms) | {s['p95_ms']} |",
        "",
    ]

    by_qt = aggregate.get("by_question_type", {})
    if by_qt:
        lines.append("## By question_type")
        lines.append("")
        lines.append("| question_type | n | Recall@1 | Recall@5 | Recall@10 | MRR |")
        lines.append("|---|---|---|---|---|---|")
        for qt, m in by_qt.items():
            lines.append(
                f"| {qt} | {m['n']} | {m['recall_at_1']:.4f} | "
                f"{m['recall_at_5']:.4f} | {m['recall_at_10']:.4f} | "
                f"{m['mrr']:.4f} |"
            )
        lines.append("")

    parity = aggregate.get("leaderboard_parity")
    if parity and parity.get("excluded"):
        excluded = ", ".join(parity["excluded"])
        lines.append("## Leaderboard-parity slice")
        lines.append("")
        lines.append(
            f"Categories excluded: {excluded} "
            f"(LoCoMo cat-5 'adversarial' — see docs/benchmarks.md for the "
            f"evidence audit and caveat). Re-aggregated from the per-category "
            f"breakdown; comparable to the no-adversarial leaderboard variant."
        )
        lines.append("")
        lines.append("| Slice | n | Recall@1 | Recall@5 | Recall@10 | MRR |")
        lines.append("|---|---|---|---|---|---|")
        lines.append(
            f"| Full ({retrieval_mode}) | {s['n_ok']} | {s['recall_at_1']:.4f} | "
            f"{s['recall_at_5']:.4f} | {s['recall_at_10']:.4f} | {s['mrr']:.4f} |"
        )
        lines.append(
            f"| Parity ({retrieval_mode}) | {parity['n']} | "
            f"{parity['recall_at_1']:.4f} | {parity['recall_at_5']:.4f} | "
            f"{parity['recall_at_10']:.4f} | {parity['mrr']:.4f} |"
        )
        lines.append("")

    judged = aggregate.get("judged")
    if judged:
        judge_id = aggregate.get("judge", {})
        lines.append("## Judged Answer Accuracy (end-to-end)")
        lines.append("")
        lines.append(
            "> These are a **different metric family** from the retrieval recall "
            "above (retrieve→generate→LLM-judge). Retrieval recall and judged "
            "accuracy are reported side by side but MUST NOT be cross-compared or "
            "combined into a single ranking (#453)."
        )
        lines.append("")
        lines.append(
            f"**Judge:** `{judge_id.get('judge_model')}` · "
            f"**Generator:** `{judge_id.get('generation_model')}` · "
            f"**Protocol:** {judge_id.get('protocol')} "
            f"({judge_id.get('protocol_ref')}) · "
            f"**temperature:** {judge_id.get('temperature')}  "
        )
        lines.append(
            f"**Judge prompt SHA-256:** `{judge_id.get('judge_prompt_sha256', '')[:16]}…`  "
        )
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("|--------|-------|")
        lines.append(f"| Judged accuracy | {judged['judged_accuracy']:.4f} |")
        lines.append(f"| Scored (CORRECT+WRONG) | {judged['n_scored']} |")
        lines.append(f"| Correct | {judged['n_correct']} |")
        lines.append(f"| Judge errors | {judged['n_judge_errors']} |")
        lines.append(f"| Skipped (retrieval not ok) | {judged['n_judged_skipped']} |")
        lines.append(f"| Adversarial excluded | {judged['n_adversarial_excluded']} |")
        lines.append("")
        jbqt = judged.get("by_question_type", {})
        if jbqt:
            lines.append("### Judged accuracy by question_type")
            lines.append("")
            lines.append("| question_type | n | Correct | Judged accuracy |")
            lines.append("|---|---|---|---|")
            for qt, m in jbqt.items():
                lines.append(
                    f"| {qt} | {m['n']} | {m['n_correct']} | "
                    f"{m['judged_accuracy']:.4f} |"
                )
            lines.append("")
        adv = judged.get("adversarial", {})
        lines.append(
            f"_Adversarial (cat-5): {adv.get('n', 0)} items, excluded from the "
            f"headline number. {adv.get('note', '')}_"
        )
        lines.append("")

    lines += [
        "## Notes",
        "",
    ]
    for note in aggregate.get("notes", []):
        lines.append(f"- {note}")
    lines.append("")
    lines.append("## Reference Numbers")
    lines.append("")
    lines.append("agentmemory BM25+Vector (all-MiniLM-L6-v2) on LongMemEval-S:")
    lines.append("- Recall@5: 95.2%, Recall@10: 98.6%, MRR: 88.2%")
    lines.append("")
    lines.append("Popoto BM25-only baseline on LongMemEval-S (any-hit, #438):")
    lines.append("- Recall@5: 95.2%, Recall@10: 97.8%")
    lines.append("")
    if retrieval_mode == "hybrid":
        lines.append(
            "This run used **hybrid** retrieval (BM25 + all-MiniLM-L6-v2 vector "
            "fused via RRF, k=60). Compare Recall@5/Recall@10 above against the "
            "BM25-only baseline and the agentmemory hybrid reference."
        )
    elif retrieval_mode == "vector":
        lines.append(
            "This run used **vector** retrieval (all-MiniLM-L6-v2, pure cosine, "
            "no BM25/RRF) — a harness-local diagnostic that bypasses "
            "ContextAssembler and isolates ONLY the dense arm. Vector-only "
            "LoCoMo R@1 substantially below lexical confirms a weak vector arm / "
            "RRF-dilution effect; competitive with hybrid reopens the "
            "fusion-mechanism hypothesis."
        )
    else:
        lines.append(
            "This run used **lexical** retrieval (BM25 only). Re-run with "
            "`--retrieval-mode hybrid` to fuse the all-MiniLM-L6-v2 vector "
            "signal (RRF, k=60) and compare against the agentmemory reference."
        )
    lines.append("")
    return "\n".join(lines)


def save_reports(
    aggregate: dict,
    dataset_slug: str,
    retrieval_mode: str = "lexical",
    dry_run: bool = False,
    judged: bool = False,
    extraction_label: str = "",
    supersession_label: str = "",
) -> tuple[Path, Path]:
    """Save JSON and Markdown report files.

    Args:
        aggregate: Output of compute_aggregate().
        dataset_slug: Safe filename slug (e.g., "longmemeval_s").
        retrieval_mode: Retrieval mode for this run (default ``"lexical"``).
            For ``"lexical"`` the artifacts keep the exact unsuffixed names
            (``{slug}_{date}.{json,md}`` and ``{slug}_latest.{json,md}``) — the
            committed lexical baseline naming. For any non-lexical mode (e.g.
            ``"hybrid"``) a ``_{mode}`` suffix is woven into both the dated
            filenames and the ``_latest`` pointers (``{slug}_{date}_hybrid.*``
            and ``{slug}_latest_hybrid.*``), so a non-lexical run never
            overwrites the lexical baseline or its ``_latest`` symlinks.
        dry_run: If True, skip saving and return None paths.

    Returns:
        Tuple of (json_path, md_path).
    """
    if dry_run:
        logger.info("[dry-run] Skipping report save.")
        return None, None

    RESULTS_DIR.mkdir(parents=True, exist_ok=True)

    # Two independent suffix dimensions are composed so no combination clobbers
    # another (issue #458): retrieval mode (lexical keeps the unsuffixed baseline
    # name; hybrid/vector add ``_{mode}``) AND the judged stage (adds ``_judged``).
    # e.g. hybrid+judged -> ``{slug}_{date}_hybrid_judged.*``.
    # A third dimension (#489) composes the same way: the ``raw`` ingest arm
    # keeps the unsuffixed committed-baseline name, every extraction arm adds
    # ``_ext-{label}``, so an extraction run can never clobber the baseline.
    # A fourth dimension (#692) mirrors it again: the ``none`` supersession
    # arm keeps the unsuffixed name, ``content-identity`` adds ``_sup-{arm}``
    # (plus ``_nogate`` when --no-validity-gating disabled read-time exclusion),
    # so a supersession run can never clobber the committed baseline either.
    mode_suffix = "" if retrieval_mode == "lexical" else f"_{retrieval_mode}"
    judged_suffix = "_judged" if judged else ""
    ext_suffix = f"_{extraction_label}" if extraction_label else ""
    sup_suffix = f"_{supersession_label}" if supersession_label else ""
    suffix = f"{mode_suffix}{ext_suffix}{sup_suffix}{judged_suffix}"

    date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
    json_name = f"{dataset_slug}_{date_str}{suffix}.json"
    md_name = f"{dataset_slug}_{date_str}{suffix}.md"

    json_path = RESULTS_DIR / json_name
    md_path = RESULTS_DIR / md_name

    with open(json_path, "w") as f:
        json.dump(aggregate, f, indent=2, default=str)
    logger.info("Saved JSON report: %s", json_path)

    md_content = build_markdown_report(aggregate)
    with open(md_path, "w") as f:
        f.write(md_content)
    logger.info("Saved Markdown report: %s", md_path)

    # Update latest symlinks/copies
    for src_name, latest_name in [
        (json_name, f"{dataset_slug}_latest{suffix}.json"),
        (md_name, f"{dataset_slug}_latest{suffix}.md"),
    ]:
        latest_path = RESULTS_DIR / latest_name
        try:
            if latest_path.is_symlink() or latest_path.exists():
                latest_path.unlink()
            latest_path.symlink_to(src_name)
        except OSError:
            import shutil

            shutil.copy2(RESULTS_DIR / src_name, latest_path)

    return json_path, md_path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    parser = argparse.ArgumentParser(
        description="Run external benchmark datasets against Popoto memory retrieval."
    )
    parser.add_argument(
        "--dataset",
        choices=DATASET_CHOICES,
        required=True,
        help="Dataset to benchmark",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max number of questions to evaluate (default: all)",
    )
    parser.add_argument(
        "--sample",
        choices=("head", "stride", "shuffle", "stratified"),
        default="stride",
        help=(
            "How to select the --limit subset (default: stride). "
            "'stride'/'stratified'/'shuffle' span the whole dataset so a "
            "limited run is representative; 'head' is the legacy contiguous "
            "prefix (benchmarks only the easiest category — opt-in)."
        ),
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=0,
        help="Seed for shuffle/stratified sampling (default: 0)",
    )
    parser.add_argument(
        "--retrieval-mode",
        choices=("lexical", "hybrid", "graph", "vector"),
        default="lexical",
        help=(
            "Retrieval mode (default: lexical). 'lexical' uses BM25 only and "
            "needs no model download; 'hybrid' adds an all-MiniLM-L6-v2 vector "
            "signal fused with BM25 via RRF (k=60) and requires the "
            "[benchmark] extra plus a one-time ~90MB model download; 'vector' "
            "uses the EmbeddingField only (same ~90MB all-MiniLM-L6-v2 download "
            "as hybrid) and ranks by pure cosine with no BM25/RRF — a "
            "harness-local diagnostic that bypasses ContextAssembler. "
            "'graph' is lexical plus the #462/#483 graph-traversal arm "
            "(CoOccurrenceField + self-referential Relationship over "
            "conversational-adjacency edges built at ingest)."
        ),
    )
    parser.add_argument(
        "--question-type",
        default=None,
        help=(
            "Restrict the run to questions whose metadata question_type "
            "matches this value (comma-separated for several). LoCoMo "
            "categories: 1=multi-hop, 2=temporal, 3=open-domain, "
            "4=single-hop, 5=adversarial. Filtering is applied to the full "
            "parsed item list BEFORE --limit sampling, so --limit N yields N "
            "questions of the requested type."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run without saving report artifacts",
    )
    parser.add_argument(
        "--fixture",
        type=Path,
        default=None,
        help="Load dataset from local fixture file (offline testing)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Override output directory (default: tests/benchmarks/results/external/)",
    )
    parser.add_argument(
        "--error-threshold",
        type=float,
        default=0.10,
        help="Exit with code 1 if error rate exceeds this fraction (default: 0.10)",
    )
    parser.add_argument(
        "--judged",
        action="store_true",
        help=(
            "Run the end-to-end judged-answer stage (Tier 5, #458): "
            "retrieve -> generate -> LLM-judge with a PINNED gpt-4o-mini judge "
            "(Mem0/GAM protocol). Requires OPENAI_API_KEY + the [openai] extra; "
            "skips gracefully without them. Supported for lexical/hybrid only. "
            "Writes {slug}_{date}[_mode]_judged.{json,md}."
        ),
    )
    parser.add_argument(
        "--memory-metadata",
        choices=("speaker-time", "none"),
        default="speaker-time",
        help=(
            "What each stored turn carries beyond its text (plan "
            "memory_hill_climb_2026_12, step 1). 'speaker-time' (default) "
            "stores the speaker and session date on the record and gives the "
            "answer model popoto's content rendering of them; 'none' is the "
            "earlier bare-text arm."
        ),
    )
    parser.add_argument(
        "--answer-prompt",
        choices=tuple(judge_mod.ANSWER_PROMPTS),
        default="reference",
        help=(
            "Answer prompt for --judged (plan memory_hill_climb_2026_12, step "
            "2). 'reference' (default) tells the model how to use memory dates "
            "and speakers and to combine memories; 'minimal' is the original "
            "#458 prompt; 'inference' is 'reference' allowing general knowledge "
            "to interpret memories and a marked guess for 'what is likely' "
            "questions (round 4 step 4). The judge prompt is the same for all."
        ),
    )
    parser.add_argument(
        "--consolidate",
        action="store_true",
        help=(
            "After ingest, consolidate each session into fact records with "
            "popoto.recipes.consolidation, using the --models answer model "
            "(plan memory_hill_climb_round2_2026_12). Replies are cached, so a "
            "retrieval-only run (no --judged) over a warm cache makes no call."
        ),
    )
    parser.add_argument(
        "--consolidation-cache",
        type=Path,
        default=None,
        help=(
            "JSONL cache of consolidation replies (harness; reused across runs). "
            "Default: $POPOTO_BENCH_CACHE_DIR/consolidation/<model>.jsonl, the "
            "root defaulting to ~/.cache/popoto_benchmarks."
        ),
    )
    parser.add_argument(
        "--observe",
        action="store_true",
        help=(
            "After consolidation, write one running note per person or topic "
            "with popoto.recipes.consolidation.observe_entities (round 3 step "
            "2). Needs --consolidate."
        ),
    )
    parser.add_argument(
        "--consolidation-workers",
        type=int,
        default=8,
        help="Threads consolidated in parallel per item (harness speed only).",
    )
    parser.add_argument(
        "--models",
        choices=tuple(judge_mod.MODEL_PAIRS),
        default=judge_mod.DEFAULT_MODEL_PAIR,
        help=(
            "Answer + judge model pair for --judged (plan "
            "memory_hill_climb_round2_2026_12). Default gpt-4o-mini for both; "
            "fix one pair for a whole climb so steps stay comparable."
        ),
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=None,
        help=(
            "Records handed to the answer model (default: the harness's "
            "MAX_ITEMS, 20). A harness setting: a larger budget is a gain from "
            "the benchmark setup, not from popoto."
        ),
    )
    parser.add_argument(
        "--neighbours",
        type=int,
        default=0,
        help=(
            "ContextAssembler neighbours: add up to N turns either side of "
            "each selected turn in its session (plan memory_hill_climb_2026_12, "
            "step 5). Default 0."
        ),
    )
    parser.add_argument(
        "--rerank",
        nargs="?",
        const="cross-encoder/ms-marco-MiniLM-L-6-v2",
        default=None,
        help=(
            "Rerank the assembler's pull pool with a local cross-encoder "
            "(popoto.recipes.reranker.CrossEncoderReranker; default model "
            "cross-encoder/ms-marco-MiniLM-L-6-v2). Needs sentence-transformers."
        ),
    )
    parser.add_argument(
        "--token-budget-from",
        type=Path,
        default=None,
        help=(
            "Cap each question's context at the context_tokens a baseline "
            "artifact recorded for it (max_tokens per item), so an arm that "
            "changes which records are chosen cannot win by sending more "
            "context. Harness fairness control; records the source path."
        ),
    )
    parser.add_argument(
        "--official-judge",
        action="store_true",
        help=(
            "With --judged on longmemeval-s, also grade every answer with "
            "LongMemEval's official per-type judge (gpt-4o-2024-08-06), "
            "reported alongside the Mem0-prompt headline (plan "
            "memory_hill_climb_2026_12, step 3)."
        ),
    )
    parser.add_argument(
        "--no-now",
        action="store_true",
        help=(
            "Do not pass the dataset's question date (LongMemEval-S) to "
            "assemble(now=...). Measures how much of a gain is the harness "
            "supplying 'today'. LoCoMo never has one."
        ),
    )
    parser.add_argument(
        "--subset",
        type=Path,
        default=None,
        help=(
            "Restrict the run to the question ids listed for this dataset in a "
            "subset file (JSON: {dataset: [item_id, ...]}), e.g. "
            "tests/benchmarks/fixtures/hill_climb_subset.json. Applied to the "
            "full parsed item list; overrides --limit/--sample/--question-type. "
            "A frozen subset keeps every step of a comparison on the same "
            "questions even if the sampler changes."
        ),
    )
    parser.add_argument(
        "--judge-workers",
        type=int,
        default=1,
        help=(
            "With --judged, number of concurrent generate+judge calls "
            "(default 1). Retrieval stays serial; only the LLM stage overlaps. "
            "Does not change any score."
        ),
    )
    parser.add_argument(
        "--judge-error-threshold",
        type=float,
        default=0.25,
        help=(
            "With --judged, exit code 1 if the judge-error rate (transient API "
            "failures) exceeds this fraction (default: 0.25). Independent of "
            "--error-threshold, which governs retrieval errors."
        ),
    )
    parser.add_argument(
        "--extraction",
        choices=extraction_axis.ARM_CHOICES,
        default="raw",
        help=(
            "Ingest arm (#489). 'raw' (default) writes one record per turn "
            "verbatim — the arm every committed artifact was produced under. "
            "'heuristic' routes turns through HeuristicExtractionProvider. "
            "'claude' routes them through the shipped LLM extraction prompt/"
            "schema (needs ANTHROPIC_API_KEY; costs money — results are cached "
            "on disk by content hash so re-runs are free). Non-raw arms write "
            "{slug}_{date}[_mode]_ext-{label}[_judged].{json,md}."
        ),
    )
    parser.add_argument(
        "--extraction-model",
        default=extraction_axis.DEFAULT_EXTRACTION_MODEL,
        help=(
            "Model for --extraction claude (default: %(default)s, mirroring the "
            "pinned popoto.extraction.claude.EXTRACTION_MODEL). Varied here for "
            "the #489 tier comparison only; this does not change any default."
        ),
    )
    parser.add_argument(
        "--no-extraction-cache",
        action="store_true",
        help="Disable the on-disk extraction cache (forces fresh API calls).",
    )
    parser.add_argument(
        "--supersession",
        choices=supersession_axis.ARM_CHOICES,
        default="none",
        help=(
            "Supersession producer arm (#692). 'none' (default) is "
            "byte-identical to the committed baseline: no ValidityField, no "
            "protocol call. 'content-identity' declares a ValidityField and "
            "routes every write through a label-blind identity_of()/"
            "save_and_supersede() pair, gated at read time by "
            "Defaults.VALIDITY_GATING_ENABLED (on by default — see "
            "--no-validity-gating). Non-'none' arms write "
            "{slug}_{date}[_mode]_sup-{arm}[_nogate][_judged].{json,md}."
        ),
    )
    parser.add_argument(
        "--no-validity-gating",
        action="store_true",
        help=(
            "With --supersession content-identity, disable read-time validity "
            "gating (Defaults.VALIDITY_GATING_ENABLED = False) so superseded "
            "records are still written and closed but never excluded from "
            "retrieval — arm B of the plan's three-arm design (arm A is "
            "--supersession none; arm C is --supersession content-identity "
            "with gating on, the default). No effect with --supersession none."
        ),
    )
    args = parser.parse_args()

    if args.official_judge and (not args.judged or args.dataset != "longmemeval-s"):
        logger.error("--official-judge needs --judged and --dataset longmemeval-s")
        return 1

    # Judged mode is a factual-match judge over retrieved *content*; the vector
    # diagnostic path holds no hydrated content, so reject it up front (#458).
    if args.judged and args.retrieval_mode == "vector":
        logger.error(
            "--judged is not supported with --retrieval-mode vector (the vector "
            "path returns no memory text to answer from). Use lexical or hybrid."
        )
        return 1

    global RESULTS_DIR
    if args.output:
        RESULTS_DIR = args.output

    # Benchmark DB isolation (issue #465): point the live Popoto connection at a
    # dedicated bench DB (default 14, db0 rejected) and sweep any residue left
    # by prior/interrupted runs BEFORE any ingestion. Scoped to this entrypoint
    # so it never affects import-time behavior or the pytest db15 plugin.
    bench_db = _select_bench_db()
    # --no-validity-gating flips the process-global Defaults.VALIDITY_GATING_ENABLED
    # ONCE, here, before any scenario is constructed — never per-item (#692). It is
    # restored in `finally` regardless of how the run exits, so a benchmark process
    # never leaves the flag in a non-default state for anything importing this
    # module (e.g. a REPL session or a future orchestrator).
    prev_gating = Defaults.VALIDITY_GATING_ENABLED
    if args.no_validity_gating:
        Defaults.VALIDITY_GATING_ENABLED = False
    try:
        return _run_benchmark(args, bench_db)
    finally:
        # Sweep this run's own residue so a completed run leaves the bench DB
        # clean (issue #490). Runs on every exit path — success, error, or
        # non-zero return — because ingestion has already written keys by then.
        _teardown_bench_db(bench_db)
        Defaults.VALIDITY_GATING_ENABLED = prev_gating


def _run_benchmark(args, bench_db):
    """Execute the benchmark run itself (post DB-isolation setup).

    Extracted from :func:`main` so the caller can guarantee a teardown sweep of
    the bench DB in a ``finally`` regardless of which return path exits (issue
    #490). Returns the process exit code.
    """
    # When --limit is combined with the legacy contiguous-prefix mode, warn:
    # 'head' benchmarks only the easiest on-disk category and is not
    # representative of the whole dataset.
    if args.sample == "head" and args.limit is not None:
        logger.warning(
            "--sample head with --limit benchmarks only the contiguous "
            "prefix (often a single easy category) and is NOT representative; "
            "use --sample stride (default) or stratified for a real estimate."
        )

    # --question-type restricts to a category slice (e.g. LoCoMo cat-1
    # multi-hop, #484). The filter must run over the FULL parsed item list
    # before sampling, otherwise --limit would sample the whole dataset first
    # and leave only the handful of matching questions that survived.
    wanted_types = None
    if args.question_type:
        wanted_types = {t.strip() for t in str(args.question_type).split(",")}

    load_limit = None if (wanted_types or args.subset) else args.limit

    # Select dataset adapter
    if args.dataset == "longmemeval-s":
        dataset_slug = "longmemeval_s"
        items = iter_longmemeval(
            fixture_path=args.fixture,
            limit=load_limit,
            sample=args.sample,
            seed=args.seed,
        )
    elif args.dataset == "locomo":
        dataset_slug = "locomo"
        items = iter_locomo(
            fixture_path=args.fixture,
            limit=load_limit,
            sample=args.sample,
            seed=args.seed,
        )
    elif args.dataset == "dated":
        dataset_slug = "dated"
        items = iter_dated(
            fixture_path=args.fixture,
            limit=load_limit,
            sample=args.sample,
            seed=args.seed,
        )
    else:
        logger.error("Unknown dataset: %s", args.dataset)
        return 1

    # Provenance (#530): the size of the pool --limit sampled from. Only
    # meaningful when --fixture scoped the corpus (otherwise it's just
    # DATASET_FULL_SIZE again), so it's only computed in that case — a second,
    # unlimited parse of the same fixture via the dataset's own adapter,
    # rather than reimplementing per-dataset item counting here.
    corpus_sampled_from = None
    if args.fixture is not None:
        loader = {
            "longmemeval-s": iter_longmemeval,
            "locomo": iter_locomo,
            "dated": iter_dated,
        }[args.dataset]
        corpus_sampled_from = len(
            loader(
                fixture_path=args.fixture,
                limit=None,
                sample=args.sample,
                seed=args.seed,
            )
        )

    if args.subset is not None:
        try:
            items = apply_subset(items, args.subset, args.dataset)
        except (OSError, ValueError, KeyError) as e:
            logger.error("Subset unusable: %s", e)
            return 1
        logger.info("subset %s: %d items", args.subset, len(items))
    elif wanted_types:
        from tests.benchmarks.datasets.sampling import sample_items

        n_before = len(items)
        items = [
            it
            for it in items
            if str(it.metadata.get("question_type", "")) in wanted_types
        ]
        items = sample_items(items, args.limit, mode=args.sample, seed=args.seed)
        logger.info(
            "question_type filter %s: %d of %d items retained (limit=%s)",
            sorted(wanted_types),
            len(items),
            n_before,
            args.limit or "all",
        )
        if not items:
            logger.error("No items matched --question-type %s", args.question_type)
            return 1

    # Resolve the ingest arm (#489) before any item runs, so a missing API key
    # fails fast instead of halfway through a paid run.
    try:
        (
            extraction_provider,
            extraction_stats,
            extraction_identity,
        ) = extraction_axis.resolve_arm(
            args.extraction,
            model=args.extraction_model,
            use_cache=not args.no_extraction_cache,
        )
    except (ValueError, RuntimeError) as e:
        logger.error("Extraction arm unavailable: %s", e)
        return 1

    logger.info(
        "Starting benchmark: dataset=%s limit=%s sample=%s seed=%s "
        "retrieval_mode=%s dry_run=%s bench_db=%d",
        args.dataset,
        args.limit or "all",
        args.sample,
        args.seed,
        args.retrieval_mode,
        args.dry_run,
        bench_db,
    )

    # Judged stage: build the (pinned) judge client up front, or skip gracefully
    # if no API key / openai — a missing key is NOT a failure (#458 requirement 5,
    # mirroring hybrid's model-download posture).
    judge_client = None
    key_usage_before = None
    if args.judged:
        # Size the estimate by --limit, or the dataset's full size when unlimited
        # (so a full run shows the real ~$0.8, not ~$0).
        n_for_estimate = args.limit or DATASET_FULL_SIZE.get(args.dataset, 0)
        est = judge_mod.estimate_cost(n_for_estimate)
        if not judge_mod.is_judge_available():
            print("\n" + "=" * 60)
            print("JUDGED STAGE SKIPPED — no OPENAI_API_KEY / openai not installed")
            print("=" * 60)
            print(
                "  The judged harness needs an API key (retrieve->generate->"
                "LLM-judge)."
            )
            print(
                f"  Estimated cost if run: ~${est['usd_total_estimate']} "
                f"(~${est['usd_per_item']}/item, 2 gpt-4o-mini calls/item)."
            )
            print("  Set OPENAI_API_KEY and `pip install -e '.[openai]'` to run.")
            print("=" * 60)
            return 0
        logger.info(
            "Judged stage ON: pinned judge=%s generator=%s. Est. cost ~$%s "
            "(~$%s/item, priced at gpt-4o-mini).",
            judge_mod.MODEL_PAIRS[args.models].judge_model,
            judge_mod.MODEL_PAIRS[args.models].answer_model,
            est["usd_total_estimate"],
            est["usd_per_item"],
        )
        judge_client = judge_mod.build_openai_client(args.models)
        key_usage_before = judge_mod.openrouter_key_usage()

    answer_template = judge_mod.ANSWER_PROMPTS[args.answer_prompt]
    assembler_options = {}
    if args.max_items:
        assembler_options["max_items"] = args.max_items
    if args.neighbours:
        assembler_options["neighbours"] = args.neighbours
    if args.rerank:
        from src.popoto.recipes.reranker import CrossEncoderReranker

        assembler_options["reranker"] = CrossEncoderReranker(args.rerank)
    consolidation_provider = consolidation_stats = consolidation_cache = None
    observation_provider = observation_stats = None
    token_budget = (
        load_token_budget(json.loads(args.token_budget_from.read_text()))
        if args.token_budget_from
        else {}
    )
    if args.consolidate:
        from tests.benchmarks import consolidation_axis

        # Without --judged, a retrieval-only run still consolidates with the
        # --models answer model (a cached reply costs nothing).
        consolidation_client = judge_client or judge_mod.build_openai_client(
            args.models
        )
        consolidation_stats = consolidation_axis.ConsolidationStats()
        cache_path = args.consolidation_cache or consolidation_axis.default_cache_path(
            consolidation_client.answer_model
        )
        consolidation_provider, consolidation_cache = consolidation_axis.build_provider(
            consolidation_client, cache_path
        )
        if args.observe:
            observation_provider = consolidation_axis.observation_provider(
                consolidation_cache
            )
            observation_stats = consolidation_axis.ObservationStats()
    elif args.observe:
        raise SystemExit("--observe needs --consolidate (it reads the facts)")
    judge_pool = None
    judge_futures = []
    if judge_client is not None and args.judge_workers > 1:
        from concurrent.futures import ThreadPoolExecutor

        judge_pool = ThreadPoolExecutor(max_workers=args.judge_workers)

    total_start = time.monotonic()
    results = []
    judged_results = []
    n_processed = 0

    for item in items:
        n_processed += 1
        if n_processed % 10 == 0 or n_processed == 1:
            elapsed = time.monotonic() - total_start
            logger.info(
                "Progress: %d questions processed (%.1fs elapsed)",
                n_processed,
                elapsed,
            )

        q_result = run_item(
            item,
            retrieval_mode=args.retrieval_mode,
            extraction_provider=extraction_provider,
            extraction_stats=extraction_stats,
            supersession_arm=args.supersession,
            memory_metadata=args.memory_metadata,
            use_now=not args.no_now,
            assembler_options=(
                dict(assembler_options, max_tokens=token_budget[item.item_id])
                if item.item_id in token_budget
                else assembler_options
            ),
            consolidation_provider=consolidation_provider,
            consolidation_stats=consolidation_stats,
            consolidation_workers=args.consolidation_workers,
            observation_provider=observation_provider,
            observation_stats=observation_stats,
        )
        results.append(q_result)

        # Judged stage — only for ok retrievals (non-ok / skipped-empty items
        # have no retrieved content to answer from; they are counted as
        # judged-skipped by compute_judged_block via n_total - n_judged).
        if judge_client is not None and q_result.status == "ok":
            if judge_pool is not None:
                judge_futures.append(
                    judge_pool.submit(
                        judge_one,
                        item,
                        q_result,
                        judge_client,
                        prompt_template=answer_template,
                        official_judge=args.official_judge,
                    )
                )
            else:
                judged_results.append(
                    judge_one(
                        item,
                        q_result,
                        judge_client,
                        prompt_template=answer_template,
                        official_judge=args.official_judge,
                    )
                )

        if q_result.status == "ok":
            logger.debug(
                "  [%s] R@1=%.2f R@5=%.2f R@10=%.2f MRR=%.2f lat=%.1fms",
                item.item_id,
                q_result.recall_at_1,
                q_result.recall_at_5,
                q_result.recall_at_10,
                q_result.mrr,
                q_result.retrieval_ms,
            )
        else:
            logger.warning(
                "  [%s] status=%s error=%s",
                item.item_id,
                q_result.status,
                q_result.error,
            )

    if judge_pool is not None:
        # judge_one never raises (errors are captured per item), so result()
        # only waits.
        judged_results.extend(f.result() for f in judge_futures)
        judge_pool.shutdown()

    total_elapsed = time.monotonic() - total_start
    logger.info("Benchmark complete: %d questions in %.1fs", n_processed, total_elapsed)

    # Persist the extraction cache so re-runs and sibling tiers pay nothing.
    if extraction_provider is not None and hasattr(extraction_provider, "flush"):
        extraction_provider.flush()

    extraction_block = dict(extraction_identity)
    extraction_block["stats"] = extraction_stats.to_dict(
        model=extraction_identity.get("model")
    )

    # Aggregate metrics
    aggregate = compute_aggregate(
        results,
        args.dataset,
        sample_mode=args.sample,
        seed=args.seed,
        limit=args.limit,
        retrieval_mode=args.retrieval_mode,
        extraction=extraction_block,
        fixture=args.fixture,
        corpus_sampled_from=corpus_sampled_from,
        supersession_arm=args.supersession,
    )
    s = aggregate["summary"]

    # Attach judged block + judge identity, and merge per-item judged fields into
    # the retrieval question detail so recall and judged accuracy sit side by side
    # in the artifact (never fused into one ranking — #453).
    aggregate["memory_metadata"] = args.memory_metadata
    if args.token_budget_from:
        aggregate["token_budget_from"] = str(args.token_budget_from)
    aggregate["assembler_options"] = {
        k: (v.model_name if k == "reranker" else v)
        for k, v in assembler_options.items()
    }
    if consolidation_stats is not None:
        aggregate["consolidation"] = dict(
            consolidation_stats.to_dict(),
            cache_hits=consolidation_cache.hits,
            cache_misses=consolidation_cache.misses,
        )
    if observation_stats is not None:
        aggregate["observations"] = observation_stats.to_dict()
    aggregate["now_passed"] = not args.no_now and args.memory_metadata != "none"
    judged_block = None
    if args.judged:
        judged_block = compute_judged_block(judged_results, s["n_total"])
        aggregate["judge"] = judge_mod.judge_identity(args.answer_prompt, args.models)
        aggregate["judged"] = judged_block
        if args.official_judge:
            aggregate["official_judge"] = lme_official_judge.identity()
            judged_block["official"] = compute_official_block(judged_results)
        ledger = getattr(judge_client, "ledger", None)
        if ledger is not None:
            usage = ledger.to_dict()
            key_usage_after = judge_mod.openrouter_key_usage()
            usage["key_usage_before_usd"] = key_usage_before
            usage["key_usage_after_usd"] = key_usage_after
            usage["key_usage_delta_usd"] = (
                round(key_usage_after - key_usage_before, 6)
                if key_usage_before is not None and key_usage_after is not None
                else None
            )
            aggregate["judge_usage"] = usage
        if args.subset is not None:
            aggregate["subset"] = str(args.subset)
        by_item = {r["item_id"]: r for r in judged_results}
        for q in aggregate["questions"]:
            jr = by_item.get(q["item_id"])
            if jr:
                q["judged"] = {
                    "judge_label": jr.get("judge_label", ""),
                    "judge_status": jr.get("judge_status", ""),
                    "adversarial": jr.get("adversarial", False),
                    "generated_answer": jr.get("generated_answer", ""),
                    "context": jr.get("context"),
                    "official_label": jr.get("official_label"),
                }

    # Print summary table
    print("\n" + "=" * 60)
    print(f"BENCHMARK RESULTS: {args.dataset.upper()}")
    print("=" * 60)
    print(f"  Retrieval mode      : {args.retrieval_mode}")
    _es = extraction_block["stats"]
    print(
        f"  Ingest arm          : {extraction_identity['arm']}"
        + (
            f" ({extraction_identity['model']})"
            if extraction_identity.get("model")
            else ""
        )
    )
    print(
        f"    facts/turn        : {_es['facts_per_turn']} "
        f"(turns={_es['turns_seen']} records={_es['facts_written']} "
        f"dropped={_es['turns_dropped_no_facts']})"
    )
    if extraction_identity["arm"] == "claude":
        print(
            f"    API calls / cached: {_es['api_calls']} / {_es['cache_hits']}"
            f"  failures={_es['extraction_failures']}"
        )
        print(f"    Est. cost (USD)   : ${_es.get('estimated_cost_usd', 0.0):.4f}")
    _sup = aggregate["supersession"]
    print(
        f"  Supersession arm    : {_sup['arm']}"
        + (" (--no-validity-gating)" if args.no_validity_gating else "")
    )
    if _sup["arm"] != "none":
        print(
            f"    identity writes   : {_sup['identity_writes']} "
            f"(groups={_sup['identity_groups']} "
            f"units_with_identity={_sup['units_with_identity']}/"
            f"{_sup['units_seen']})"
        )
        print(f"    supersessions     : {_sup['n_supersessions']}")
        print(
            f"    excluded keys/hits: {_sup['n_excluded_keys_total']} / "
            f"{_sup['n_excluded_hits_total']}"
        )
        # producer_failures is printed unconditionally, even at zero
        # (Verification row 10) -- "nothing to report" vs "producer errored
        # on everything" must never look the same in the output.
        print(f"    producer failures : {_sup['producer_failures']}")
        # measurement_failures mirrors producer_failures (#692 review,
        # finding 3): a failure in the measurement-only ungated assemble()
        # call no longer errors the item, so this is the only signal that
        # n_excluded_hits_total is an undercount for this run.
        print(f"    measurement fails : {_sup['measurement_failures']}")
    print(f"  Questions evaluated : {s['n_ok']} / {s['n_total']}")
    print(f"  Errors              : {s['n_errors']}")
    print(f"  Recall@1            : {s['recall_at_1']:.4f}")
    print(f"  Recall@5            : {s['recall_at_5']:.4f}")
    print(f"  Recall@10           : {s['recall_at_10']:.4f}")
    print(f"  MRR                 : {s['mrr']:.4f}")
    print(f"  Latency p50 (ms)    : {s['p50_ms']}")
    print(f"  Latency p95 (ms)    : {s['p95_ms']}")
    if judged_block is not None:
        print("  " + "-" * 56)
        print("  JUDGED ANSWER ACCURACY (separate metric family — do not")
        print("  cross-compare with retrieval recall above, #453):")
        print(f"    Judged accuracy   : {judged_block['judged_accuracy']:.4f}")
        print(
            f"    Scored / Correct  : {judged_block['n_scored']} / "
            f"{judged_block['n_correct']}"
        )
        print(f"    Judge errors      : {judged_block['n_judge_errors']}")
        print(f"    Adversarial excl. : {judged_block['n_adversarial_excluded']}")
        if "official" in judged_block:
            o = judged_block["official"]
            print(
                f"    Official LME judge: {o['accuracy']:.4f} "
                f"({o['n_correct']}/{o['n']}, errors {o['n_official_errors']})"
            )
        if "judge_usage" in aggregate:
            u = aggregate["judge_usage"]
            print(
                f"    Measured cost     : ${u['cost_usd']:.4f} over {u['calls']} "
                f"calls (missing cost on {u['cost_missing_calls']}); key delta "
                f"{u['key_usage_delta_usd']}"
            )
            print(f"    Providers         : {u['providers']}")
    print("=" * 60)

    # Save reports
    if not args.dry_run:
        supersession_label = ""
        if args.supersession != "none":
            supersession_label = f"sup-{args.supersession}"
            if args.no_validity_gating:
                supersession_label += "_nogate"
        json_path, md_path = save_reports(
            aggregate,
            dataset_slug,
            retrieval_mode=args.retrieval_mode,
            dry_run=False,
            judged=args.judged,
            extraction_label=extraction_axis.arm_label(
                args.extraction, args.extraction_model
            ),
            supersession_label=supersession_label,
        )
        print(f"\nReports saved:")
        print(f"  JSON: {json_path}")
        print(f"  Markdown: {md_path}")

    # Check error threshold
    if s["n_total"] > 0:
        error_rate = s["n_errors"] / s["n_total"]
        if error_rate > args.error_threshold:
            logger.error(
                "Error rate %.1f%% exceeds threshold %.1f%% — exiting with code 1",
                error_rate * 100,
                args.error_threshold * 100,
            )
            return 1

    # Judge-error threshold is independent of the retrieval error gate: a paid
    # judged run tripping on transient API flakiness shouldn't masquerade as a
    # retrieval failure (or vice versa).
    if judged_block is not None and judged_block["n_judged"] > 0:
        judge_error_rate = judged_block["n_judge_errors"] / judged_block["n_judged"]
        if judge_error_rate > args.judge_error_threshold:
            logger.error(
                "Judge-error rate %.1f%% exceeds threshold %.1f%% — exiting 1",
                judge_error_rate * 100,
                args.judge_error_threshold * 100,
            )
            return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
