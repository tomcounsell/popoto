"""Tests for external benchmark harness components.

All tests are fixture-based and require no network access.
Tests cover:
- recall_at_k metric function (edge cases)
- LongMemEval-S adapter schema validation
- LoCoMo adapter schema validation
"""

import json
import logging

import pytest
from pathlib import Path

from tests.benchmarks.datasets import BenchmarkItem
from tests.benchmarks.datasets.longmemeval_s import iter_items as iter_longmemeval
from tests.benchmarks.datasets.locomo import iter_items as iter_locomo
from tests.benchmarks.datasets.sampling import sample_items
from tests.benchmarks.metrics.retrieval import (
    fractional_recall_at_k,
    mean_reciprocal_rank,
    recall_at_k,
)

FIXTURES_DIR = Path(__file__).parent / "datasets" / "fixtures"
LME_FIXTURE = FIXTURES_DIR / "longmemeval_s_sample.json"
LOCOMO_FIXTURE = FIXTURES_DIR / "locomo_sample.json"


# ---------------------------------------------------------------------------
# recall_at_k tests
# ---------------------------------------------------------------------------


class TestRecallAtK:
    """Unit tests for recall_at_k metric."""

    def test_hit_in_top1(self):
        """Item is first result — Recall@1 = 1.0."""
        assert recall_at_k(["a", "b", "c"], {"a"}, k=1) == 1.0

    def test_miss_in_top1(self):
        """Relevant item not in top-1 — Recall@1 = 0.0."""
        assert recall_at_k(["b", "c", "a"], {"a"}, k=1) == 0.0

    def test_hit_in_top5(self):
        """Relevant item within top-5 — Recall@5 = 1.0."""
        retrieved = ["x", "y", "z", "w", "a", "b"]
        assert recall_at_k(retrieved, {"a"}, k=5) == 1.0

    def test_miss_all_k(self):
        """Relevant item not in any top-k — 0.0."""
        assert recall_at_k(["a", "b", "c"], {"z"}, k=10) == 0.0

    def test_empty_retrieved(self):
        """Empty retrieved list — 0.0."""
        assert recall_at_k([], {"a"}, k=5) == 0.0

    def test_empty_relevant(self):
        """Empty relevant set — 0.0."""
        assert recall_at_k(["a", "b"], set(), k=5) == 0.0

    def test_k_zero(self):
        """k=0 — 0.0."""
        assert recall_at_k(["a", "b"], {"a"}, k=0) == 0.0

    def test_k_negative(self):
        """Negative k — 0.0."""
        assert recall_at_k(["a", "b"], {"a"}, k=-1) == 0.0

    def test_multiple_relevant_all_found(self):
        """Multiple relevant items, all in top-k — any-hit 1.0."""
        assert recall_at_k(["a", "b", "c"], {"a", "b"}, k=5) == 1.0

    def test_multiple_relevant_partial_is_any_hit(self):
        """Multiple relevant items, only one in top-k — any-hit is 1.0.

        Regression guard for issue #433: under the corrected any-hit
        definition, finding ANY relevant item scores 1.0 (not the fractional
        0.5). Fractional behavior now lives in fractional_recall_at_k.
        """
        assert recall_at_k(["a", "x", "y"], {"a", "b"}, k=3) == 1.0

    def test_single_item_boundary(self):
        """Exactly k items in retrieved, relevant is the last one."""
        assert recall_at_k(["x", "y", "z", "a"], {"a"}, k=4) == 1.0
        assert recall_at_k(["x", "y", "z", "a"], {"a"}, k=3) == 0.0

    def test_returns_only_zero_or_one(self):
        """Any-hit recall is binary: never a fraction (issue #433)."""
        assert recall_at_k(["a", "b", "c"], {"a"}, k=10) == 1.0
        assert recall_at_k(["x", "y", "z"], {"a"}, k=10) == 0.0
        assert recall_at_k(["a", "x"], {"a", "b", "c"}, k=5) == 1.0

    def test_multi_evidence_rank1_hit_is_one(self):
        """Multi-evidence ground truth, rank-1 hit — recall@1 == 1.0.

        The core of issue #433: a top-1 hit on a question with multiple
        evidence sessions must score 1.0, not 1/|relevant|.
        """
        assert recall_at_k(["a", "x", "y"], {"a", "b", "c"}, k=1) == 1.0

    def test_mrr_le_recall_invariant(self):
        """MRR <= any-hit recall over the full list must always hold (#433).

        MRR is bounded above by any-hit recall: a first-relevant item at rank
        r contributes 1/r <= 1 to MRR but a full 1.0 to any-hit recall once k
        reaches r. The universal per-query bound is therefore against recall
        evaluated over the entire ranked list. (For a fixed small k whose
        window ends before the first hit, R@k can legitimately be 0 while
        MRR > 0 — that is not a violation.) This invariant is the guard whose
        aggregate failure (MRR 0.899 > R@5 0.888) exposed the original bug.
        """
        cases = [
            (["a", "b", "c"], {"a"}),
            (["x", "a", "y"], {"a", "b"}),
            (["x", "y", "z", "a"], {"a", "c"}),
            (["x", "y", "z"], {"a"}),  # miss: both 0.0
            (["a", "b"], {"a", "b"}),
        ]
        for retrieved, relevant in cases:
            mrr = mean_reciprocal_rank(retrieved, relevant)
            any_hit = recall_at_k(retrieved, relevant, len(retrieved))
            assert mrr <= any_hit + 1e-9, (
                f"MRR {mrr} > any-hit recall {any_hit} " f"for {retrieved} / {relevant}"
            )
            # When the first hit is within the window, R@k == 1.0 >= MRR.
            for k in (1, 5, 10):
                if recall_at_k(retrieved, relevant, k) == 1.0:
                    assert mrr <= 1.0


class TestFractionalRecallAtK:
    """Unit tests for the retained fractional_recall_at_k helper (issue #433)."""

    def test_partial_is_fraction(self):
        """One of two relevant items in top-k — fractional 0.5."""
        assert fractional_recall_at_k(
            ["a", "x", "y"], {"a", "b"}, k=3
        ) == pytest.approx(0.5)

    def test_all_found_is_one(self):
        """All relevant items found — 1.0."""
        assert fractional_recall_at_k(["a", "b", "c"], {"a", "b"}, k=5) == 1.0

    def test_rank1_hit_multi_evidence_is_fraction(self):
        """Rank-1 hit on 3-evidence question — fractional 1/3 (contrast any-hit)."""
        assert fractional_recall_at_k(
            ["a", "x", "y"], {"a", "b", "c"}, k=1
        ) == pytest.approx(1 / 3)

    def test_edge_cases_zero(self):
        """Empty / non-positive-k edge cases — 0.0."""
        assert fractional_recall_at_k([], {"a"}, k=5) == 0.0
        assert fractional_recall_at_k(["a"], set(), k=5) == 0.0
        assert fractional_recall_at_k(["a"], {"a"}, k=0) == 0.0


# ---------------------------------------------------------------------------
# LongMemEval-S adapter tests
# ---------------------------------------------------------------------------


class TestLongMemEvalAdapter:
    """Schema validation tests for the LongMemEval-S adapter."""

    def test_yields_benchmark_items(self):
        """iter_items should yield BenchmarkItem namedtuples."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        assert len(items) > 0
        for item in items:
            assert isinstance(item, BenchmarkItem)

    def test_item_id_present(self):
        """Each item should have a non-empty item_id."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            assert item.item_id, f"item_id should be non-empty, got {item.item_id!r}"

    def test_query_is_string(self):
        """Query field should be a non-empty string."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            assert isinstance(item.query, str)
            assert item.query.strip(), f"query should be non-empty for {item.item_id}"

    def test_history_is_list_of_dicts(self):
        """History should be a list of dicts with role, content, turn_id."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            assert isinstance(item.history, list)
            assert len(item.history) > 0
            for turn in item.history:
                assert isinstance(turn, dict)
                assert "role" in turn, f"turn missing 'role': {turn}"
                assert "content" in turn, f"turn missing 'content': {turn}"
                assert "turn_id" in turn, f"turn missing 'turn_id': {turn}"

    def test_relevant_ids_is_set(self):
        """relevant_ids should be a set of strings."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            assert isinstance(item.relevant_ids, set)
            for rid in item.relevant_ids:
                assert isinstance(rid, str), f"relevant_id should be str: {rid!r}"

    def test_metadata_has_dataset_key(self):
        """Metadata should include 'dataset' key."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            assert "dataset" in item.metadata
            assert item.metadata["dataset"] == "longmemeval-s"

    def test_limit_respected(self):
        """The limit argument should cap the number of items yielded."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE, limit=2))
        assert len(items) <= 2

    def test_all_fixture_items_loaded(self):
        """All 4 fixture items should be loaded without errors.

        Fixture gained a 4th ``knowledge-update`` record in #692 to exercise
        the supersession producer (non-monotonic + tied haystack_dates).
        """
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        assert len(items) == 4


# ---------------------------------------------------------------------------
# LoCoMo adapter tests
# ---------------------------------------------------------------------------


class TestLoCoMoAdapter:
    """Schema validation tests for the LoCoMo adapter."""

    def test_yields_benchmark_items(self):
        """iter_items should yield BenchmarkItem namedtuples."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        assert len(items) > 0
        for item in items:
            assert isinstance(item, BenchmarkItem)

    def test_item_id_present(self):
        """Each item should have a non-empty item_id."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            assert item.item_id, f"item_id should be non-empty"

    def test_query_is_string(self):
        """Query field should be a non-empty string."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            assert isinstance(item.query, str)
            assert item.query.strip()

    def test_history_is_list_of_dicts(self):
        """History should be a list of dicts with role, content, turn_id."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            assert isinstance(item.history, list)
            assert len(item.history) > 0
            for turn in item.history:
                assert isinstance(turn, dict)
                assert "role" in turn
                assert "content" in turn
                assert "turn_id" in turn

    def test_relevant_ids_is_set(self):
        """relevant_ids should be a set of strings."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            assert isinstance(item.relevant_ids, set)
            for rid in item.relevant_ids:
                assert isinstance(rid, str)

    def test_metadata_has_dataset_key(self):
        """Metadata should include 'dataset' key."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            assert "dataset" in item.metadata
            assert item.metadata["dataset"] == "locomo"

    def test_limit_respected(self):
        """The limit argument should cap the number of items yielded."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE, limit=3))
        assert len(items) <= 3

    def test_multiple_qa_per_dialogue(self):
        """Each sample in the fixture yields one item per QA pair."""
        # Fixture: conv-26 has 4 QA (3 normal + 1 adversarial), conv-31 has 3 QA
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        assert len(items) == 7

    def test_history_shared_across_qa(self):
        """All QA items from the same sample share the same history."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        # Items 0-3 are from conv-26 (4 QA), items 4-6 from conv-31 (3 QA).
        conv26 = [it for it in items if it.metadata["sample_id"] == "conv-26"]
        conv31 = [it for it in items if it.metadata["sample_id"] == "conv-31"]
        assert len(conv26) == 4
        assert len(conv31) == 3
        # Histories are shared (identical) within a sample.
        assert all(it.history == conv26[0].history for it in conv26)
        assert all(it.history == conv31[0].history for it in conv31)
        # Distinct samples have distinct histories.
        assert conv26[0].history != conv31[0].history

    def test_blip_caption_turns_ingested(self):
        """Image turns are ingested via blip_caption, not skipped.

        A turn is only dropped when it has neither ``text`` nor
        ``blip_caption``; every ingested turn has non-empty content.
        """
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            for turn in item.history:
                assert turn[
                    "content"
                ].strip(), f"Turn content should not be empty: {turn}"
        # The image turn (D1:3 in conv-26) is present via its caption.
        conv26 = next(it for it in items if it.metadata["sample_id"] == "conv-26")
        image_turns = [t for t in conv26.history if t["turn_id"] == "D1:3"]
        assert len(image_turns) == 1
        assert "snow-capped mountain peak" in image_turns[0]["content"]

    def test_dia_id_intersection(self):
        """Non-adversarial evidence dia_ids must be reachable in history.

        This is the core proof of the fix: relevant_ids (built from
        ``qa[].evidence`` dia_ids) intersect the history turn_ids (also
        dia_ids), so the scorer can actually score a hit.
        """
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        non_adversarial = [it for it in items if not it.metadata["adversarial"]]
        assert non_adversarial, "fixture must contain non-adversarial items"
        for item in non_adversarial:
            history_ids = {row["turn_id"] for row in item.history}
            assert item.relevant_ids, f"{item.item_id} should have evidence"
            assert item.relevant_ids <= history_ids, (
                f"{item.item_id} evidence {item.relevant_ids} not reachable "
                f"in history {history_ids}"
            )

    def test_adversarial_item_empty_evidence(self):
        """Adversarial QA yields an item with empty evidence and adv answer."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        adversarial = [it for it in items if it.metadata["adversarial"]]
        assert len(adversarial) == 1
        adv = adversarial[0]
        assert adv.relevant_ids == set()
        assert adv.metadata["answer"] == "Not mentioned in the conversation."

    def test_malformed_sample_skipped_with_warning(self, tmp_path, caplog):
        """A sample missing a required field is skipped (with a warning);
        valid samples are NOT skipped."""
        malformed = [
            {
                "sample_id": "bad",
                # missing 'conversation'
                "qa": [{"question": "?", "answer": "x", "evidence": ["D1:1"]}],
            },
            {
                "sample_id": "good",
                "conversation": {
                    "speaker_a": "A",
                    "speaker_b": "B",
                    "session_1_date_time": "now",
                    "session_1": [{"speaker": "A", "dia_id": "D1:1", "text": "hello"}],
                },
                "qa": [{"question": "?", "answer": "hello", "evidence": ["D1:1"]}],
            },
        ]
        fixture = tmp_path / "malformed_locomo.json"
        fixture.write_text(json.dumps(malformed))

        with caplog.at_level(logging.WARNING):
            items = list(iter_locomo(fixture_path=fixture))

        # Only the valid sample's QA is yielded; the malformed one is skipped.
        assert len(items) == 1
        assert items[0].metadata["sample_id"] == "good"
        assert any("Skipping malformed" in rec.message for rec in caplog.records)

    def test_mrr_le_recall_over_fixture_items(self):
        """MRR <= any-hit Recall@k for retrievals that hit fixture evidence.

        Constructs a retrieved list (the item's own history turn_ids) that
        hits the evidence and asserts the shared-metric invariant holds.
        """
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        non_adversarial = [it for it in items if not it.metadata["adversarial"]]
        assert non_adversarial
        for item in non_adversarial:
            retrieved = [row["turn_id"] for row in item.history]
            mrr = mean_reciprocal_rank(retrieved, item.relevant_ids)
            any_hit = recall_at_k(retrieved, item.relevant_ids, len(retrieved))
            assert mrr <= any_hit + 1e-9
            # Evidence is reachable, so a full-list retrieval always hits.
            assert any_hit == 1.0


# ---------------------------------------------------------------------------
# Representative sampling tests (issue #435)
# ---------------------------------------------------------------------------


def _mk_items(n, qtypes=None):
    """Build n synthetic BenchmarkItems with optional per-item question_type."""
    items = []
    for i in range(n):
        qt = qtypes[i] if qtypes is not None else f"qt{i % 3}"
        items.append(
            BenchmarkItem(
                item_id=str(i),
                history=[],
                query=f"q{i}",
                relevant_ids=set(),
                metadata={"question_type": qt, "dataset": "synthetic"},
            )
        )
    return items


def _ids(items):
    return [it.item_id for it in items]


class TestSampling:
    """Unit tests for the shared representative sampler (issue #435)."""

    def test_head_is_prefix(self):
        """head mode returns the contiguous leading slice."""
        items = _mk_items(10)
        assert _ids(sample_items(items, 3, mode="head")) == ["0", "1", "2"]

    def test_stride_spans_full_range(self):
        """stride selects evenly spread indices across the whole list."""
        items = _mk_items(10)
        selected = sample_items(items, 3, mode="stride")
        # indices: round(0)=0, round(10/3)=3, round(20/3)=7
        assert _ids(selected) == ["0", "3", "7"]
        # First item of the corpus is included; last index is in the tail half.
        assert selected[0].item_id == "0"
        assert int(selected[-1].item_id) >= 10 // 2

    def test_stride_is_deterministic(self):
        """stride needs no RNG — repeated calls are identical."""
        items = _mk_items(50)
        a = _ids(sample_items(items, 7, mode="stride"))
        b = _ids(sample_items(items, 7, mode="stride"))
        assert a == b

    def test_stride_no_duplicate_indices(self):
        """stride never picks the same item twice for limit < N."""
        items = _mk_items(100)
        selected = sample_items(items, 37, mode="stride")
        ids = _ids(selected)
        assert len(ids) == 37
        assert len(set(ids)) == 37

    def test_shuffle_seed_deterministic(self):
        """Same seed → identical selection; result is a sorted subset."""
        items = _mk_items(40)
        a = _ids(sample_items(items, 8, mode="shuffle", seed=123))
        b = _ids(sample_items(items, 8, mode="shuffle", seed=123))
        assert a == b
        assert len(a) == 8
        # Returned in original corpus order.
        assert [int(x) for x in a] == sorted(int(x) for x in a)

    def test_shuffle_different_seed_differs(self):
        """Different seeds generally yield a different selection."""
        items = _mk_items(40)
        a = _ids(sample_items(items, 8, mode="shuffle", seed=1))
        b = _ids(sample_items(items, 8, mode="shuffle", seed=2))
        assert a != b

    def test_shuffle_does_not_touch_global_rng(self):
        """Sampling must use a local RNG, never perturb the global one."""
        import random

        random.seed(999)
        baseline = [random.random() for _ in range(3)]
        random.seed(999)
        sample_items(_mk_items(40), 8, mode="shuffle", seed=7)
        after = [random.random() for _ in range(3)]
        assert baseline == after

    def test_stratified_covers_every_category_proportionally(self):
        """stratified represents every question_type, summing to limit."""
        # 3 categories, 3 items each (qt0/qt1/qt2 round-robin over 9 items).
        items = _mk_items(9)
        selected = sample_items(items, 6, mode="stratified", seed=0)
        assert len(selected) == 6
        from collections import Counter

        counts = Counter(it.metadata["question_type"] for it in selected)
        assert set(counts) == {"qt0", "qt1", "qt2"}
        # Even split: limit 6 over 3 equal groups → 2 each.
        assert all(c == 2 for c in counts.values())

    def test_stratified_sums_to_exactly_limit_uneven_groups(self):
        """Largest-remainder apportionment still sums to limit for skewed groups."""
        # 7 of 'a', 2 of 'b', 1 of 'c' → 10 items.
        qtypes = ["a"] * 7 + ["b"] * 2 + ["c"]
        items = _mk_items(10, qtypes=qtypes)
        selected = sample_items(items, 5, mode="stratified", seed=0)
        assert len(selected) == 5

    def test_stratified_is_seed_deterministic(self):
        """Same seed → identical stratified selection."""
        items = _mk_items(30)
        a = _ids(sample_items(items, 9, mode="stratified", seed=3))
        b = _ids(sample_items(items, 9, mode="stratified", seed=3))
        assert a == b

    def test_stratified_all_empty_qtype_falls_back_gracefully(self):
        """All-empty question_type collapses to one bucket without crashing."""
        items = _mk_items(10, qtypes=[""] * 10)
        selected = sample_items(items, 4, mode="stratified", seed=0)
        assert len(selected) == 4

    @pytest.mark.parametrize("mode", ["head", "stride", "shuffle", "stratified"])
    def test_limit_none_returns_all(self, mode):
        """limit=None returns the full corpus unchanged for every mode."""
        items = _mk_items(12)
        assert _ids(sample_items(items, None, mode=mode)) == _ids(items)

    @pytest.mark.parametrize("mode", ["head", "stride", "shuffle", "stratified"])
    def test_limit_ge_n_returns_all(self, mode):
        """limit >= N returns the full corpus for every mode."""
        items = _mk_items(5)
        assert len(sample_items(items, 5, mode=mode)) == 5
        assert len(sample_items(items, 99, mode=mode)) == 5

    @pytest.mark.parametrize("mode", ["head", "stride", "shuffle", "stratified"])
    def test_limit_non_positive_returns_empty(self, mode):
        """limit <= 0 returns an empty list for every mode."""
        items = _mk_items(5)
        assert sample_items(items, 0, mode=mode) == []
        assert sample_items(items, -3, mode=mode) == []

    @pytest.mark.parametrize("mode", ["head", "stride", "shuffle", "stratified"])
    def test_empty_items_returns_empty(self, mode):
        """An empty corpus returns an empty list for every mode."""
        assert sample_items([], 3, mode=mode) == []

    def test_unknown_mode_raises(self):
        """An unknown sample mode fails loud with ValueError."""
        with pytest.raises(ValueError):
            sample_items(_mk_items(5), 2, mode="bogus")


class TestQuestionTypeThreading:
    """Problem B (issue #435): question_type survives into ScenarioResult."""

    def test_question_type_in_scenario_metadata(self):
        """Running an item through ExternalScenario keeps question_type."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        item = BenchmarkItem(
            item_id="q1",
            history=[
                {
                    "role": "user",
                    "content": "I adopted a golden retriever named Max.",
                    "turn_id": "s1::0",
                    "session_id": "s1",
                },
                {
                    "role": "assistant",
                    "content": "Max is a great name for a dog.",
                    "turn_id": "s1::1",
                    "session_id": "s1",
                },
            ],
            query="What is my dog Max?",
            relevant_ids={"s1"},
            metadata={
                "dataset": "longmemeval-s",
                "question_type": "single-session-user",
            },
        )
        result = ExternalScenario(item=item).execute()
        assert result.status == "ok"
        assert result.metadata.get("question_type") == "single-session-user"


# ---------------------------------------------------------------------------
# Retrieval-mode contract (issue #437)
# ---------------------------------------------------------------------------


_MINILM_REPO = "sentence-transformers/all-MiniLM-L6-v2"


def _minilm_cached() -> bool:
    """True only if all-MiniLM-L6-v2 is already in the HF cache.

    Guards the hybrid smoke test so the suite never triggers a ~90MB download
    (or requires network) when the model is absent.
    """
    try:
        from huggingface_hub import try_to_load_from_cache
    except Exception:
        return False
    try:
        path = try_to_load_from_cache(repo_id=_MINILM_REPO, filename="config.json")
    except Exception:
        return False
    return isinstance(path, str)


def _dog_item():
    """A tiny BenchmarkItem whose query lexically matches a single session."""
    return BenchmarkItem(
        item_id="q1",
        history=[
            {
                "role": "user",
                "content": "I adopted a golden retriever named Max.",
                "turn_id": "s1::0",
                "session_id": "s1",
            },
            {
                "role": "assistant",
                "content": "Max is a great name for a dog.",
                "turn_id": "s1::1",
                "session_id": "s1",
            },
        ],
        query="What is my dog Max?",
        relevant_ids={"s1"},
        metadata={"dataset": "longmemeval-s", "question_type": "single-session-user"},
    )


class TestRetrievalModeContract:
    """assemble() is the primary path; effective mode is reported (issue #437)."""

    def test_lexical_is_assemble_primary(self):
        """Default lexical run drives assemble() and reports effective mode."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        result = ExternalScenario(item=_dog_item()).execute()
        assert result.status == "ok"
        # retrieval_method records the assembler's effective mode, not the old
        # BM25-direct "bm25"/"composite_fallback" values.
        assert result.metadata.get("retrieval_method") == "lexical"
        # Records are returned and mapped back to ground-truth session IDs.
        assert "s1" in result.retrieved_ids

    @pytest.mark.skipif(
        not _minilm_cached(),
        reason="all-MiniLM-L6-v2 not cached; skipping hybrid smoke test",
    )
    def test_hybrid_effective_mode_and_records(self):
        """Hybrid run resolves the assembler to 'hybrid' and returns records."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        scenario = ExternalScenario(item=_dog_item(), retrieval_mode="hybrid")
        try:
            result = scenario.execute()
        except Exception as e:  # model load/runtime hiccup → skip, don't fail
            pytest.skip(f"hybrid model unavailable at runtime: {e}")
        assert result.status == "ok"
        assert result.metadata.get("retrieval_method") == "hybrid"
        assert "s1" in result.retrieved_ids


# ---------------------------------------------------------------------------
# Shared provider singleton (issue #442)
# ---------------------------------------------------------------------------


class TestSharedProvider:
    """_get_shared_provider() returns one cached instance (issue #442)."""

    def test_returns_same_object_across_calls(self):
        """Repeated calls return the identical provider object.

        Guards against an accidental per-call construction regression: the
        full hybrid run relies on MiniLM loading once, not 500×. The accessor
        returns the provider WITHOUT triggering a model load (the model loads
        lazily on the first embed()), so this identity check is cheap.
        """
        from tests.benchmarks.scenarios.external_base import _get_shared_provider

        first = _get_shared_provider()
        second = _get_shared_provider()
        assert first is second


class TestListenerConnectionRelease:
    """teardown() stops the item's invalidation listener (issue #442).

    Each EmbeddingField invalidation listener is a PubSubWorkerThread holding a
    checked-out pool connection, keyed by model class name. The harness builds
    a fresh class per item, so a 500-item hybrid run that never stops them
    exhausts the 128-connection BlockingConnectionPool at ~item 120 and blocks
    forever — the failure mode that wedged the first full-run attempts.
    """

    def test_teardown_stops_invalidation_listeners(self):
        from src.popoto.fields import embedding_field
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        # Register a real listener directly (pubsub subscribe only — no model
        # load), as load_embeddings() would during a hybrid run() call.
        embedding_field._start_invalidation_listener("ExtMemLeakCheck")
        assert "ExtMemLeakCheck" in embedding_field._listener_threads

        scenario = ExternalScenario(item=_dog_item())
        scenario.setup()
        scenario.teardown()

        assert embedding_field._listener_threads == {}


# ---------------------------------------------------------------------------
# save_reports mode-suffixed artifacts (issue #442)
# ---------------------------------------------------------------------------


def _minimal_aggregate(retrieval_mode: str) -> dict:
    """A real compute_aggregate()-shaped dict (empty results) for save_reports."""
    from tests.benchmarks.run_external import compute_aggregate

    return compute_aggregate([], "longmemeval-s", retrieval_mode=retrieval_mode)


class TestBenchDbSelection:
    """Bench-DB isolation for the external harness (issue #465).

    The harness runs against the live default connection (db0 by design — it
    is a benchmark, not a pytest test). Interrupted runs leaked residue into
    db0. ``_resolve_bench_db`` chooses a dedicated non-default DB (default 14),
    mirroring the pytest plugin's db15 posture and its db0 rejection.

    These tests exercise ONLY the pure resolution logic — they never call
    ``_point_connection_at_db`` / ``_select_bench_db``, which would swap the
    live connection off the pytest db15 and break isolation for later tests.
    """

    def test_default_is_14(self, monkeypatch):
        """No POPOTO_BENCH_DB → default bench DB 14."""
        from tests.benchmarks.run_external import _resolve_bench_db

        monkeypatch.delenv("POPOTO_BENCH_DB", raising=False)
        assert _resolve_bench_db() == 14

    def test_env_override(self, monkeypatch):
        """POPOTO_BENCH_DB overrides the default."""
        from tests.benchmarks.run_external import _resolve_bench_db

        monkeypatch.setenv("POPOTO_BENCH_DB", "13")
        assert _resolve_bench_db() == 13

    def test_blank_env_falls_back_to_default(self, monkeypatch):
        """A blank/whitespace POPOTO_BENCH_DB falls back to the default."""
        from tests.benchmarks.run_external import _resolve_bench_db

        monkeypatch.setenv("POPOTO_BENCH_DB", "   ")
        assert _resolve_bench_db() == 14

    def test_rejects_db0(self, monkeypatch):
        """POPOTO_BENCH_DB=0 is rejected — db0 is typically production."""
        from tests.benchmarks.run_external import _resolve_bench_db

        monkeypatch.setenv("POPOTO_BENCH_DB", "0")
        with pytest.raises(ValueError, match="DB 0"):
            _resolve_bench_db()

    def test_rejects_non_integer(self, monkeypatch):
        """A non-integer POPOTO_BENCH_DB fails loud."""
        from tests.benchmarks.run_external import _resolve_bench_db

        monkeypatch.setenv("POPOTO_BENCH_DB", "notanint")
        with pytest.raises(ValueError, match="integer"):
            _resolve_bench_db()


class TestStaleKeySweep:
    """Startup sweep of leaked benchmark residue (issue #465).

    Interrupted/killed runs leave ExternalBenchmarkMemory / ExtMem* /
    $BM25:ExtMem* keys behind permanently. The sweep SCAN+DELs them at run
    start. It operates on whatever connection it is handed — here the pytest
    db15 connection — so it never touches production and never fights the
    plugin's isolation.
    """

    def test_sweeps_all_stale_patterns_and_reports_count(self):
        """SCAN+DEL removes every leaked pattern; unrelated keys survive."""
        from src.popoto.redis_db import POPOTO_REDIS_DB
        from tests.benchmarks.run_external import _sweep_stale_benchmark_keys

        stale = {
            # Pre-#701 residue shape: pre-fix classes shared the base
            # ExternalBenchmarkMemory namespace regardless of the per-item
            # rename, so this shape can still exist in an interrupted run
            # that predates the fix.
            "ExternalBenchmarkMemory:abc": "1",
            "$BM25:ExternalBenchmarkMemory:doc": "1",
            "$ValidityF:ExternalBenchmarkMemory:validity:valid_from": "1",
            "ExtMem12345678:xyz": "1",
            "ExtMem12345678:_relevance": "1",
            "$BM25:ExtMem12345678:doc": "1",
            # Post-#701 residue shapes: each per-item class now owns its
            # namespace, so leaked keys carry the item's own ExtMem<hash>
            # name across every affected field-key family.
            "$ValidityF:ExtMem12345678:validity:valid_from": "1",
            "$Class:ExtMem12345678": "1",
            "$KeyF:ExtMem12345678:agent_id:x": "1",
            # #586: a run killed mid-item leaves ValidityField open-interval
            # keys that per-item teardown never reached, and item 1 of the
            # next run would read them as live records.
            "$ValidityF:ExtMem12345678:validity:open:k": "1",
        }
        keeper = "SomeOtherModel:keepme"
        for k, v in stale.items():
            POPOTO_REDIS_DB.set(k, v)
        POPOTO_REDIS_DB.set(keeper, "1")

        swept = _sweep_stale_benchmark_keys(POPOTO_REDIS_DB)

        assert swept >= len(stale)
        for k in stale:
            assert POPOTO_REDIS_DB.exists(k) == 0
        # Unrelated keys are untouched.
        assert POPOTO_REDIS_DB.exists(keeper) == 1
        POPOTO_REDIS_DB.delete(keeper)

    def test_sweeps_pre_701_shared_name_field_keys(self):
        """Regression (#701 review): the README states that the retained
        pre-#701 patterns keep sweeping residue from older runs. That was true
        only of the *model* keys until ``*:ExternalBenchmarkMemory*`` was
        added: a pre-fix run wrote its field keys under the shared base-class
        name, and ``*:ExtMem*`` cannot match those ("ExternalBenchmarkMemory"
        does not contain the substring "ExtMem"). This pins the claim with a
        test instead of prose."""
        from src.popoto.redis_db import POPOTO_REDIS_DB
        from tests.benchmarks.run_external import _sweep_stale_benchmark_keys

        pre_701 = {
            "$BM25:ExternalBenchmarkMemory:doc": "1",
            "$ValidityF:ExternalBenchmarkMemory:validity:valid_from": "1",
            "ExternalBenchmarkMemory:abc": "1",
        }
        keeper = "SomeOtherModel:keepme"
        for k, v in pre_701.items():
            POPOTO_REDIS_DB.set(k, v)
        POPOTO_REDIS_DB.set(keeper, "1")

        swept = _sweep_stale_benchmark_keys(POPOTO_REDIS_DB)

        assert swept >= len(pre_701)
        for k in pre_701:
            assert POPOTO_REDIS_DB.exists(k) == 0
        assert POPOTO_REDIS_DB.exists(keeper) == 1
        POPOTO_REDIS_DB.delete(keeper)

    def test_custom_patterns_sweep_only_matching_keys(self):
        """The generalized sweep (issue #490) accepts caller-supplied patterns.

        CSR reuses ``_sweep_stale_benchmark_keys`` with its own key shapes
        (``CsrMem*`` / ``$BM25:CsrMem*``). Passing those patterns must sweep the
        CSR residue while leaving the external harness's ExtMem* keys — and any
        unrelated key — untouched.
        """
        from src.popoto.redis_db import POPOTO_REDIS_DB
        from tests.benchmarks.run_external import _sweep_stale_benchmark_keys

        csr_keys = {
            "CsrMemdeadbeef:abc": "1",
            "CsrMemdeadbeef:_importance": "1",
            "$BM25:CsrMemdeadbeef:content_index": "1",
        }
        ext_key = "ExtMem12345678:xyz"  # external residue — must survive
        keeper = "SomeOtherModel:keepme"
        for k, v in csr_keys.items():
            POPOTO_REDIS_DB.set(k, v)
        POPOTO_REDIS_DB.set(ext_key, "1")
        POPOTO_REDIS_DB.set(keeper, "1")

        csr_patterns = ("CsrMem*", "$BM25:CsrMem*")
        swept = _sweep_stale_benchmark_keys(POPOTO_REDIS_DB, csr_patterns)

        assert swept >= len(csr_keys)
        for k in csr_keys:
            assert POPOTO_REDIS_DB.exists(k) == 0
        # The external-harness residue and unrelated keys are untouched — the
        # custom patterns only matched CsrMem*.
        assert POPOTO_REDIS_DB.exists(ext_key) == 1
        assert POPOTO_REDIS_DB.exists(keeper) == 1
        POPOTO_REDIS_DB.delete(ext_key, keeper)

    def test_sweep_on_clean_db_returns_zero(self):
        """A DB with no residue sweeps zero keys."""
        from src.popoto.redis_db import POPOTO_REDIS_DB
        from tests.benchmarks.run_external import _sweep_stale_benchmark_keys

        # The per-test flush fixture guarantees a clean db15 here.
        assert _sweep_stale_benchmark_keys(POPOTO_REDIS_DB) == 0


class TestSaveReportsArtifactNaming:
    """save_reports suffixes non-lexical modes; lexical stays unsuffixed (#442)."""

    @pytest.fixture
    def results_dir(self, tmp_path, monkeypatch):
        """Point run_external.RESULTS_DIR at a scratch dir for the test."""
        import tests.benchmarks.run_external as run_external

        monkeypatch.setattr(run_external, "RESULTS_DIR", tmp_path)
        return tmp_path

    def test_lexical_names_are_unsuffixed(self, results_dir):
        """Lexical mode pins the exact current (unsuffixed) baseline names."""
        import tests.benchmarks.run_external as run_external

        json_path, md_path = run_external.save_reports(
            _minimal_aggregate("lexical"),
            "longmemeval_s",
            retrieval_mode="lexical",
        )
        from datetime import datetime, timezone

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        assert json_path.name == f"longmemeval_s_{date_str}.json"
        assert md_path.name == f"longmemeval_s_{date_str}.md"
        assert (results_dir / "longmemeval_s_latest.json").exists()
        assert (results_dir / "longmemeval_s_latest.md").exists()
        # No hybrid-suffixed artifacts created for a lexical run.
        assert not list(results_dir.glob("*_hybrid.*"))

    def test_default_mode_is_lexical(self, results_dir):
        """Omitting retrieval_mode preserves the lexical (unsuffixed) names."""
        import tests.benchmarks.run_external as run_external

        json_path, md_path = run_external.save_reports(
            _minimal_aggregate("lexical"), "longmemeval_s"
        )
        from datetime import datetime, timezone

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        assert json_path.name == f"longmemeval_s_{date_str}.json"
        assert md_path.name == f"longmemeval_s_{date_str}.md"

    def test_hybrid_names_are_suffixed(self, results_dir):
        """Hybrid mode suffixes _hybrid into dated AND _latest artifacts."""
        import tests.benchmarks.run_external as run_external

        json_path, md_path = run_external.save_reports(
            _minimal_aggregate("hybrid"),
            "longmemeval_s",
            retrieval_mode="hybrid",
        )
        from datetime import datetime, timezone

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        assert json_path.name == f"longmemeval_s_{date_str}_hybrid.json"
        assert md_path.name == f"longmemeval_s_{date_str}_hybrid.md"
        assert (results_dir / "longmemeval_s_latest_hybrid.json").exists()
        assert (results_dir / "longmemeval_s_latest_hybrid.md").exists()

    def test_hybrid_save_does_not_clobber_lexical_baseline(self, results_dir):
        """A hybrid save leaves a pre-existing lexical artifact byte-identical."""
        import tests.benchmarks.run_external as run_external
        from datetime import datetime, timezone

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        # Plant a fake committed lexical baseline.
        baseline = results_dir / f"longmemeval_s_{date_str}.json"
        original_bytes = b'{"committed": "lexical baseline"}'
        baseline.write_bytes(original_bytes)

        run_external.save_reports(
            _minimal_aggregate("hybrid"),
            "longmemeval_s",
            retrieval_mode="hybrid",
        )

        # Lexical baseline is untouched.
        assert baseline.read_bytes() == original_bytes
        # Only _hybrid artifacts were created alongside it.
        assert (results_dir / f"longmemeval_s_{date_str}_hybrid.json").exists()
        assert (results_dir / f"longmemeval_s_{date_str}_hybrid.md").exists()
        # No unsuffixed lexical _latest pointers were created by the hybrid run.
        assert not (results_dir / "longmemeval_s_latest.json").exists()
        assert not (results_dir / "longmemeval_s_latest.md").exists()


# ---------------------------------------------------------------------------
# Vector-only retrieval mode (issue #455)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    not _minilm_cached(),
    reason="all-MiniLM-L6-v2 not cached; skipping vector diagnostic tests",
)
class TestVectorRetrievalMode:
    """Harness-local vector-only diagnostic (issue #455).

    Vector mode declares an EmbeddingField and NO BM25Field, **bypasses**
    ContextAssembler entirely, and ranks by pure cosine via
    ``QueryBuilder._get_vector_scores()``. Its artifacts are ``_vector``-suffixed
    so a vector run never clobbers the committed lexical baseline. All three
    tests share the hybrid tests' MiniLM-cache skip guard so the suite never
    triggers a model download when the ``[benchmark]`` extra is absent.
    """

    @pytest.fixture
    def results_dir(self, tmp_path, monkeypatch):
        """Point run_external.RESULTS_DIR at a scratch dir for the test."""
        import tests.benchmarks.run_external as run_external

        monkeypatch.setattr(run_external, "RESULTS_DIR", tmp_path)
        return tmp_path

    def test_vector_effective_mode_and_records(self):
        """Vector run: EmbeddingField-only model, assembler bypassed, cosine rank."""
        from src.popoto.fields.bm25_field import BM25Field
        from src.popoto.fields.embedding_field import EmbeddingField
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        scenario = ExternalScenario(item=_dog_item(), retrieval_mode="vector")
        try:
            result = scenario.execute()
        except Exception as e:  # model load/runtime hiccup → skip, don't fail
            pytest.skip(f"vector model unavailable at runtime: {e}")

        assert result.status == "ok"
        # The per-item model declares an EmbeddingField and NO BM25Field.
        fields = list(scenario._model_class._meta.fields.values())
        assert any(isinstance(f, EmbeddingField) for f in fields)
        assert not any(isinstance(f, BM25Field) for f in fields)
        # The assembler is bypassed entirely for vector mode.
        assert scenario._assembler is None
        # Effective retrieval method is pure cosine vector (not lexical/hybrid).
        assert result.metadata.get("retrieval_method") == "vector"
        # Records are retrieved and mapped back to the ground-truth session ID.
        assert "s1" in result.retrieved_ids

    def test_vector_names_are_suffixed(self, results_dir):
        """Vector mode suffixes _vector into dated AND _latest artifacts."""
        import tests.benchmarks.run_external as run_external
        from datetime import datetime, timezone

        json_path, md_path = run_external.save_reports(
            _minimal_aggregate("vector"),
            "longmemeval_s",
            retrieval_mode="vector",
        )

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        assert json_path.name == f"longmemeval_s_{date_str}_vector.json"
        assert md_path.name == f"longmemeval_s_{date_str}_vector.md"
        assert (results_dir / "longmemeval_s_latest_vector.json").exists()
        assert (results_dir / "longmemeval_s_latest_vector.md").exists()

    def test_vector_save_does_not_clobber_lexical_baseline(self, results_dir):
        """A vector save leaves pre-existing lexical artifacts byte-identical."""
        import tests.benchmarks.run_external as run_external
        from datetime import datetime, timezone

        date_str = datetime.now(timezone.utc).strftime("%Y%m%d")
        # Plant a fake committed lexical baseline (both json + md).
        baseline_json = results_dir / f"longmemeval_s_{date_str}.json"
        baseline_md = results_dir / f"longmemeval_s_{date_str}.md"
        original_json = b'{"committed": "lexical baseline"}'
        original_md = b"# committed lexical baseline\n"
        baseline_json.write_bytes(original_json)
        baseline_md.write_bytes(original_md)

        run_external.save_reports(
            _minimal_aggregate("vector"),
            "longmemeval_s",
            retrieval_mode="vector",
        )

        # Lexical baseline artifacts are untouched, byte-for-byte.
        assert baseline_json.read_bytes() == original_json
        assert baseline_md.read_bytes() == original_md
        # Distinct _vector artifacts were created alongside them.
        assert (results_dir / f"longmemeval_s_{date_str}_vector.json").exists()
        assert (results_dir / f"longmemeval_s_{date_str}_vector.md").exists()
        # No unsuffixed lexical _latest pointers were created by the vector run.
        assert not (results_dir / "longmemeval_s_latest.json").exists()
        assert not (results_dir / "longmemeval_s_latest.md").exists()


# ---------------------------------------------------------------------------
# session_date parsing (#692)
# ---------------------------------------------------------------------------


class TestSessionDateParsing:
    """``haystack_dates`` parses into a per-turn ``session_date`` (#692)."""

    def test_session_date_key_present_on_every_lme_turn(self):
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            for turn in item.history:
                assert "session_date" in turn

    def test_session_date_is_epoch_float_or_none(self):
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        for item in items:
            for turn in item.history:
                value = turn["session_date"]
                assert value is None or isinstance(value, float)

    def test_locomo_turns_carry_their_session_date(self):
        """LoCoMo's ``session_N_date_time`` strings were dropped before the
        hill climb's step 1 (plan memory_hill_climb_2026_12); every turn now
        carries its session's date as an epoch float (UTC), the same shape
        as LongMemEval-S."""
        items = list(iter_locomo(fixture_path=LOCOMO_FIXTURE))
        for item in items:
            for turn in item.history:
                assert isinstance(turn.get("session_date"), float)

    def test_out_of_range_year_returns_none_not_overflowerror(self):
        """Regression (#692 review, finding 2): ``time.strptime`` accepts a
        year ``time.mktime`` then rejects, raising ``OverflowError`` rather
        than ``ValueError``. The docstring promises this function never
        raises, so both must be treated as "unparseable" -> ``None``."""
        from tests.benchmarks.datasets.longmemeval_s import _parse_session_date

        assert _parse_session_date("1000/01/01 (Mon) 00:00") is None

    def test_out_of_range_year_is_none_on_platforms_mktime_accepts(self):
        """Regression (#692 review round 2): the year check must not delegate
        to ``time.mktime``'s tolerance, which is platform-dependent. Year 1000
        raises OverflowError on macOS but returns -30610224000.0 on glibc, so
        the case above passed locally and failed in CI. These two years are
        accepted by ``mktime`` on Linux (and 9999 on macOS too) and must still
        be rejected by the explicit window, on every platform."""
        from tests.benchmarks.datasets.longmemeval_s import (
            MAX_SESSION_YEAR,
            MIN_SESSION_YEAR,
            _parse_session_date,
        )

        assert _parse_session_date("1800/06/15 (Sun) 12:00") is None
        assert _parse_session_date("9999/12/31 (Fri) 23:59") is None
        # Non-vacuous: the window's own edges parse, so the two rejections
        # above are the year check firing and not a broken format string.
        assert isinstance(
            _parse_session_date(f"{MIN_SESSION_YEAR}/06/15 (Sun) 12:00"), float
        )
        assert isinstance(
            _parse_session_date(f"{MAX_SESSION_YEAR}/06/15 (Sun) 12:00"), float
        )

    def test_parse_session_date_handles_valid_and_invalid_inputs(self):
        from tests.benchmarks.datasets.longmemeval_s import _parse_session_date

        assert _parse_session_date(None) is None
        assert _parse_session_date("") is None
        assert _parse_session_date("not a date") is None
        assert isinstance(_parse_session_date("2023/05/20 (Sat) 02:21"), float)


# ---------------------------------------------------------------------------
# Supersession producer arm, end-to-end (#692)
# ---------------------------------------------------------------------------


class TestSupersessionArm:
    """End-to-end tests for the label-blind supersession producer through
    ``ExternalScenario``. Unit tests of the producer itself live in
    ``test_supersession_axis.py``.
    """

    @staticmethod
    def _update_item():
        """The fixture's 4th (``knowledge-update``) item: non-monotonic +
        tied ``haystack_dates`` relative to haystack order (Task 6)."""
        items = list(iter_longmemeval(fixture_path=LME_FIXTURE))
        return next(
            i for i in items if i.metadata.get("question_type") == "knowledge-update"
        )

    def test_arm_none_is_byte_identical(self):
        """Success Criterion 5 / Verification row 1: no ValidityField, no
        validity keys created, for the default arm."""
        from src.popoto.redis_db import get_REDIS_DB
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        scenario = ExternalScenario(item=self._update_item(), retrieval_mode="lexical")
        result = scenario.execute()
        assert result.status == "ok"
        assert "validity" not in scenario._model_class._meta.fields

        cursor = 0
        found: list = []
        while True:
            cursor, keys = get_REDIS_DB().scan(cursor, match="$ValidityF:*", count=200)
            found.extend(keys)
            if cursor == 0:
                break
        assert found == []

    def test_content_identity_produces_non_empty_exclusion_set(self):
        """AC2 / Verification row 5: n_excluded_keys >= 1, n_excluded_hits >=
        1, superseded record absent, successor present."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        scenario = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )
        result = scenario.execute()
        assert result.status == "ok"
        assert result.metadata["n_excluded_keys"] >= 1
        assert result.metadata["n_excluded_hits"] >= 1
        assert result.metadata["n_supersessions"] >= 1
        retrieved = result.metadata["retrieved_contents"]
        # The superseded claims (Beta Inc., and the tied-and-lost Acme claim
        # from upd_late) are gone; only the current claim (upd_tied) survives.
        assert not any("Beta Inc" in c for c in retrieved)
        assert any("Acme Corp. still" in c for c in retrieved)

    def test_no_validity_gating_restores_superseded_record(self):
        """Success Criterion 6 / Verification row 6: arm B is executable."""
        from src.popoto.fields.constants import Defaults
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        prev = Defaults.VALIDITY_GATING_ENABLED
        Defaults.VALIDITY_GATING_ENABLED = False
        try:
            scenario = ExternalScenario(
                item=self._update_item(),
                retrieval_mode="lexical",
                supersession_arm="content-identity",
            )
            result = scenario.execute()
        finally:
            Defaults.VALIDITY_GATING_ENABLED = prev
        assert result.status == "ok"
        retrieved = result.metadata["retrieved_contents"]
        assert any("Beta Inc" in c for c in retrieved)

    def test_no_leaked_validity_keys_after_teardown(self):
        """Verification row 8 / Success Criterion 7 -- direct regression test
        for the spike-2 side finding's key-leak hazard.

        Widened for coverage (#701, critique C2): the plan's original
        `$ValidityF:*` scan is not vacuous post-fix (it is a field-type-wide
        wildcard that keeps matching under any class name), but it misses
        `$Class:*`, `$ConfidencF:*`, `$KeyF:*`, `$DecayingSortF:*` and the
        record hashes that spike-2 showed are equally affected. Assert the
        pre-teardown keyspace is non-empty first (Risk 2's vacuity guard),
        then assert zero keys survive under either the un-renamed base class
        name or this item's own ExtMem<hash> name -- derived independently
        here, not imported from teardown()'s own pattern constant (C1).
        """
        from src.popoto.redis_db import get_REDIS_DB
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        scenario = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )
        scenario.setup()
        class_name = scenario._model_class.__name__
        try:
            scenario.run()

            def _scan_all(match):
                cursor = 0
                found: list = []
                while True:
                    cursor, keys = get_REDIS_DB().scan(cursor, match=match, count=200)
                    found.extend(keys)
                    if cursor == 0:
                        break
                return found

            pre_teardown = _scan_all(f"*{class_name}*")
            assert pre_teardown, (
                "expected a non-empty keyspace before teardown -- an empty "
                "pre-teardown scan would make the post-teardown assertion "
                "vacuous (Risk 2)"
            )
        finally:
            scenario.teardown()

        assert _scan_all("*ExternalBenchmarkMemory*") == []
        assert _scan_all(f"*{class_name}*") == []

    def test_teardown_on_arm_none_is_real_noop(self):
        """Verification row 8b / Success Criterion 5: the explicit validity
        branch in teardown() is evaluated conditionally, not unconditionally.

        Rebuilt, not merely re-pointed (#701, critique C3/C7). After #701
        each per-item class owns a distinct namespace, so a foreign sentinel
        seeded under a *different* class's validity keys is unreachable by
        any teardown behavior and would pass unconditionally -- the #661
        vacuity trap. A key-count assertion on the arm-none class's own
        keyspace does not repair this either: `ValidityField.get_all_keys()`
        derives its five key names purely from `_meta.db_class_key`, never
        consulting `_meta.fields`, so on a class that declares no `validity`
        field an *unconditional* delete removes nothing and a before/after
        count is identical whether the guard is present or not.

        The only mutation-falsifiable proof is that the guard's condition
        (`"validity" in self._model_class._meta.fields`) is actually what
        gates the call to `ValidityField.get_all_keys`. Two independent legs:

        (a) Guard-evaluation leg -- the falsifiability proof. Spy on
            `ValidityField.get_all_keys` and assert the arm-none scenario's
            own `_model_class` never appears as the call's first positional
            argument (matched by identity, not by name), while a
            validity-declaring scenario's class does. Deleting the
            `"validity" in ...` guard (making the delete unconditional) turns
            this red immediately.
        (b) Key-deletion leg -- independent. A validity-declaring scenario's
            seeded sentinel is actually removed by teardown(). This catches
            deletion of the branch; it is not the falsifiability proof.
        """
        from unittest.mock import patch

        from src.popoto.fields.validity_field import ValidityField
        from src.popoto.redis_db import get_REDIS_DB
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        none_scenario = ExternalScenario(
            item=self._update_item(), retrieval_mode="lexical"
        )
        validity_scenario = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )

        with patch.object(
            ValidityField, "get_all_keys", wraps=ValidityField.get_all_keys
        ) as spy:
            none_result = none_scenario.execute()  # arm "none" -- must not raise
            assert none_result.status == "ok"
            none_model_class = none_scenario._model_class
            assert "validity" not in none_model_class._meta.fields

            validity_result = validity_scenario.execute()
            assert validity_result.status == "ok"
            validity_model_class = validity_scenario._model_class
            assert "validity" in validity_model_class._meta.fields

        # (a) Guard-evaluation leg: the arm-none class's own instance is
        # never passed to get_all_keys (identity, not name -- a same-named
        # class from another factory must not satisfy this).
        none_calls = [
            c for c in spy.call_args_list if c.args and c.args[0] is none_model_class
        ]
        assert none_calls == []

        validity_calls = [
            c
            for c in spy.call_args_list
            if c.args and c.args[0] is validity_model_class
        ]
        assert validity_calls, (
            "expected teardown() to call ValidityField.get_all_keys for a "
            "scenario whose class declares a validity field"
        )

        # (b) Key-deletion leg (independent): seed a sentinel under a fresh
        # validity-declaring class's own keyspace and confirm teardown()
        # actually removes it.
        seed_scenario = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )
        seed_scenario.setup()
        seed_keys = ValidityField.get_all_keys(seed_scenario._model_class, "validity")
        sentinel_key = next(iter(seed_keys.values()))
        get_REDIS_DB().zadd(sentinel_key, {"sentinel-member": 1})
        seed_scenario.run()
        seed_scenario.teardown()
        assert get_REDIS_DB().zscore(sentinel_key, "sentinel-member") is None

    def test_ordered_history_unchanged_on_none_sorted_on_content_identity(self):
        """Verification row 8c, asserted directly on the helper."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        item = self._update_item()
        none_scenario = ExternalScenario(item=item, retrieval_mode="lexical")
        assert none_scenario._ordered_history() is item.history

        ci_scenario = ExternalScenario(
            item=item,
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )
        ordered = ci_scenario._ordered_history()
        dates = [
            t.get("session_date") for t in ordered if t.get("session_date") is not None
        ]
        assert dates == sorted(dates)

    def test_excluded_hits_diff_is_arm_c_only(self, monkeypatch):
        """Verification row 8d: one assemble() call per item on arms A/B, two
        on arm C; the gating flag is restored after run()."""
        from src.popoto.fields.constants import Defaults
        from src.popoto.recipes.context_assembler import ContextAssembler
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        orig_assemble = ContextAssembler.assemble
        call_count = {"n": 0}

        def counting_assemble(self, *args, **kwargs):
            call_count["n"] += 1
            return orig_assemble(self, *args, **kwargs)

        monkeypatch.setattr(ContextAssembler, "assemble", counting_assemble)

        # Arm A (none): one call.
        call_count["n"] = 0
        result = ExternalScenario(
            item=self._update_item(), retrieval_mode="lexical"
        ).execute()
        assert result.status == "ok"
        assert call_count["n"] == 1

        # Arm B (content-identity, gate off): one call -- nothing to diff.
        prev = Defaults.VALIDITY_GATING_ENABLED
        Defaults.VALIDITY_GATING_ENABLED = False
        try:
            call_count["n"] = 0
            result = ExternalScenario(
                item=self._update_item(),
                retrieval_mode="lexical",
                supersession_arm="content-identity",
            ).execute()
        finally:
            Defaults.VALIDITY_GATING_ENABLED = prev
        assert result.status == "ok"
        assert call_count["n"] == 1
        assert Defaults.VALIDITY_GATING_ENABLED == prev

        # Arm C (content-identity, gate on): two calls -- gated + ungated diff.
        call_count["n"] = 0
        result = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        ).execute()
        assert result.status == "ok"
        assert call_count["n"] == 2
        assert Defaults.VALIDITY_GATING_ENABLED == prev

    def test_gating_flag_restored_even_if_gated_diff_call_raises(self, monkeypatch):
        """Risk 5's bounded exception: the flag flip around the
        measurement-only ungated call is save/restore-in-a-finally, so a
        raise from that second call still leaves the flag as main() set it.

        Updated for #692 review finding 3: the measurement-only ungated
        ``assemble()`` call exists purely to compute ``n_excluded_hits`` and
        its records never reach ``ScenarioResult``. A raise from it must NOT
        fail the item -- doing so previously errored arm C only (arms A/B
        never make this call), biasing arm C's ``n_ok`` against A/B in
        exactly the comparison this instrumentation exists to support. The
        old assertion (``status == "error"``) encoded that bug; this test now
        asserts the corrected contract: the item still succeeds, with the
        failure counted in ``measurement_failures`` and ``n_excluded_hits``
        reported as 0 for this item."""
        from src.popoto.fields.constants import Defaults
        from src.popoto.recipes.context_assembler import ContextAssembler
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        orig_assemble = ContextAssembler.assemble
        call_count = {"n": 0}

        def flaky_assemble(self, *args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 2:
                raise RuntimeError("boom")
            return orig_assemble(self, *args, **kwargs)

        monkeypatch.setattr(ContextAssembler, "assemble", flaky_assemble)
        prev = Defaults.VALIDITY_GATING_ENABLED
        scenario = ExternalScenario(
            item=self._update_item(),
            retrieval_mode="lexical",
            supersession_arm="content-identity",
        )
        result = scenario.execute()
        assert result.status == "ok"
        assert result.metadata["measurement_failures"] == 1
        assert result.metadata["n_excluded_hits"] == 0
        assert Defaults.VALIDITY_GATING_ENABLED == prev

    def test_vector_mode_rejects_content_identity_arm(self):
        """#692 review, finding 4: retrieval_mode='vector' bypasses
        ContextAssembler (self._assembler = None) and ranks by raw cosine,
        so validity gating -- which lives only in
        ContextAssembler._resolve_excluded_keys -- never runs on that path.
        Combined with supersession_arm='content-identity' the observability
        block would still report supersession_arm='content-identity' with
        n_excluded_keys=0, indistinguishable from "gating ran and excluded
        nothing" -- functionally arm B wearing arm C's label. Reject the
        combination outright at construction time rather than emit a report
        that needs a footnote to be read correctly."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        with pytest.raises(ValueError, match="vector"):
            ExternalScenario(
                item=self._update_item(),
                retrieval_mode="vector",
                supersession_arm="content-identity",
            )

    def test_vector_mode_allows_arm_none(self):
        """The rejection is scoped to a non-'none' supersession arm --
        vector mode with no supersession producer is a pre-existing,
        unaffected combination and must keep working."""
        from tests.benchmarks.scenarios.external_base import ExternalScenario

        ExternalScenario(
            item=self._update_item(),
            retrieval_mode="vector",
            supersession_arm="none",
        )


class TestEnvironmentStamp:
    """The report's ``machine`` block records redis-py and the bench DB (#586).

    CLAUDE.md requires the environment to be stated alongside any count, and a
    retrieval metric on this axis is redis-py-version-dependent. Before #586
    the block held only {python_version, platform, cpu_count}, so
    ``tests/benchmarks/README.md``'s promise that every number on this axis
    carries its redis-py version was simply false.
    """

    def test_resolves_real_redis_version(self):
        from tests.benchmarks.run_external import _redis_py_version

        import redis

        assert _redis_py_version() == str(redis.__version__)

    def test_unresolvable_version_degrades_to_unknown(self):
        """A stamp must never cost a completed run its artifact."""
        import builtins

        from tests.benchmarks import run_external

        real_import = builtins.__import__

        def boom(name, *args, **kwargs):
            if name == "redis":
                raise ImportError("simulated")
            return real_import(name, *args, **kwargs)

        builtins.__import__ = boom
        try:
            assert run_external._redis_py_version() == "unknown"
        finally:
            builtins.__import__ = real_import

    def test_aggregate_machine_block_has_both_keys(self):
        """The keys reach the serialized report, not just the helper."""
        import inspect

        from tests.benchmarks import run_external

        src = inspect.getsource(run_external)
        assert '"redis_version": _redis_py_version()' in src
        assert '"bench_db": _resolve_bench_db()' in src


class TestTeardownIsNonRaising:
    """``teardown()`` runs in ``Scenario.execute()``'s ``finally`` (#586).

    ``execute()`` wraps only ``setup()``/``run()``, so anything raising in
    ``teardown()`` escapes uncaught and kills the driver loop mid-arm instead
    of producing the single-item ``status="error"`` containment the harness
    relies on.

    Both assertions below are on source *shape*. That is deliberate, and
    matches the plan's own Verification table: in lexical mode --- the mode all
    three #586 arms run under --- ``stop_invalidation_listeners()`` is a
    documented no-op and the validity-cleanup block never fails, so no
    executable behavior distinguishes guarded from unguarded here. A
    behavioral test would pass equally against the unguarded code, which is
    the repo's vacuity trap.
    """

    def _source(self):
        import inspect

        from tests.benchmarks.scenarios import external_base

        return inspect.getsource(external_base)

    def test_stop_invalidation_listeners_is_guarded(self):
        import ast

        tree = ast.parse(self._source())
        guarded = [
            c
            for n in ast.walk(tree)
            if isinstance(n, ast.Try)
            for c in ast.walk(n)
            if isinstance(c, ast.Call)
            and getattr(c.func, "id", "") == "stop_invalidation_listeners"
        ]
        assert guarded, "stop_invalidation_listeners() must be inside a try"

    def test_validity_cleanup_failure_is_logged_not_swallowed(self):
        src = self._source()
        assert "validity key cleanup failed" in src

    def test_prefix_is_bound_before_the_guarded_block(self):
        """An unbound ``prefix`` would make the handler itself raise.

        ``get_all_keys()`` and its ``delete()`` both run before ``prefix`` is
        assigned, so binding it only inside the ``try`` turns the warning call
        into a ``NameError`` --- teardown would raise, which is exactly what
        the guard exists to prevent.
        """
        src = self._source()
        assert 'prefix = "<unresolved>"' in src
