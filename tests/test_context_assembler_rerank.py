"""ContextAssembler's ``reranker`` option (plan memory_hill_climb_round3_2026_12,
step 1): a second-stage ranker reorders the pull pool; the budget does not grow."""

import datetime as dt
import uuid

import pytest

from popoto.recipes import DefaultMemory
from popoto.recipes import context_assembler as ca
from popoto.recipes.consolidation import ConsolidationState
from popoto.recipes.context_assembler import ContextAssembler

UTC = dt.timezone.utc
T0 = dt.datetime(2023, 5, 8, 13, 0, tzinfo=UTC)


@pytest.fixture
def agent():
    agent_id = f"rr-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()
    for s in ConsolidationState.query.filter(agent_id=agent_id):
        s.delete()


def _save(agent_id, texts, thread="s1"):
    out = []
    for i, text in enumerate(texts):
        m = DefaultMemory(
            agent_id=agent_id,
            content=text,
            speaker="Alex",
            thread=thread,
            occurred_at=T0 + dt.timedelta(minutes=i),
        )
        m.save()
        out.append(m)
    return out


def _key(r):
    return r.db_key.redis_key


def _asm(**kw):
    return ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content", **kw
    )


class Prefer:
    """Scores a text 1.0 when it contains ``word``, else 0.0; records calls."""

    def __init__(self, word):
        self.word = word
        self.calls = []

    def __call__(self, query, texts):
        self.calls.append((query, list(texts)))
        return [1.0 if self.word in t else 0.0 for t in texts]


LAKE = [
    "zebra zebra zebra at the zoo",
    "zebra stripes again",
    "the zebra and a quiet lake sunset",
    "unrelated chatter about lunch",
]


def test_no_reranker_is_byte_identical(agent):
    _save(agent, LAKE)
    q = {"topic": "zebra lake"}
    plain = _asm(max_items=2).assemble(q, agent_id=agent)
    explicit = _asm(max_items=2, reranker=None).assemble(q, agent_id=agent)
    assert explicit.formatted == plain.formatted
    assert [_key(r) for r in explicit.records] == [_key(r) for r in plain.records]


def test_context_follows_reranker_order_within_max_items(agent):
    recs = _save(agent, LAKE)
    rr = Prefer("lake")
    res = _asm(max_items=1, reranker=rr).assemble({"topic": "zebra"}, agent_id=agent)
    assert [_key(r) for r in res.records] == [_key(recs[2])]
    query, texts = rr.calls[0]
    assert query == "zebra"
    assert len(texts) == len(set(texts)) >= 3  # the pool, not just max_items
    assert "unrelated chatter about lunch" not in texts  # BM25 never matched it


def test_ties_keep_first_stage_order(agent):
    _save(agent, LAKE)
    q = {"topic": "zebra"}
    plain = _asm(max_items=3).assemble(q, agent_id=agent)
    flat = _asm(max_items=3, reranker=lambda q, t: [0.0] * len(t)).assemble(
        q, agent_id=agent
    )
    assert [_key(r) for r in flat.records] == [_key(r) for r in plain.records]


def test_pool_widens_but_selection_does_not(agent, monkeypatch):
    from popoto.models.query import Query, QueryBuilder

    seen = {}
    for cls in (Query, QueryBuilder):
        real = cls.fuse

        def spy(self, *a, _real=real, **kw):
            seen["limit"] = kw.get("limit")
            return _real(self, *a, **kw)

        monkeypatch.setattr(cls, "fuse", spy)
    _save(agent, [f"zebra note {i}" for i in range(30)])
    res = _asm(max_items=4, reranker=lambda q, t: list(range(len(t)))).assemble(
        {"topic": "zebra"}, agent_id=agent
    )
    assert seen["limit"] == 4 * ca.RERANK_CANDIDATE_MULTIPLIER
    assert len(res.records) == 4
    _asm(max_items=4).assemble({"topic": "zebra"}, agent_id=agent)
    assert seen["limit"] == 8


def test_max_tokens_still_caps_after_rerank(agent):
    _save(agent, ["zebra " + "word " * 200, "zebra short lake", "zebra tiny"])
    res = _asm(max_items=3, max_tokens=40, reranker=Prefer("word")).assemble(
        {"topic": "zebra"}, agent_id=agent
    )
    # The long record ranks first and is always admitted; nothing else fits.
    assert len(res.records) == 1 and "word" in res.records[0].content


def test_fact_substitution_and_neighbours_apply_after_rerank(agent):
    turns = _save(agent, ["morning", "what did you paint", "a sunset", "nice"])
    _save(agent, ["zebra zebra elsewhere"], thread="s2")
    fact = DefaultMemory(
        agent_id=agent,
        content="zebra painting fact",
        memory_kind="fact",
        derived_from=[_key(turns[2])],
    )
    fact.save()
    res = _asm(max_items=1, neighbours=1, reranker=Prefer("painting")).assemble(
        {"topic": "zebra"}, agent_id=agent
    )
    assert [r.content for r in res.records] == [
        "a sunset",
        "what did you paint",
        "nice",
    ]
    assert "zebra painting fact" not in res.formatted


def test_other_agents_records_never_reach_the_reranker(agent):
    other = f"rr-{uuid.uuid4().hex[:8]}"
    try:
        _save(agent, ["zebra mine"])
        _save(other, ["zebra theirs"])
        rr = Prefer("theirs")
        res = _asm(max_items=5, reranker=rr).assemble(
            {"topic": "zebra"}, agent_id=agent
        )
        assert all("theirs" not in t for _, texts in rr.calls for t in texts)
        assert [r.content for r in res.records] == ["zebra mine"]
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_reranker_error_propagates(agent):
    _save(agent, LAKE)

    def boom(q, t):
        raise RuntimeError("model down")

    with pytest.raises(RuntimeError, match="model down"):
        _asm(max_items=2, reranker=boom).assemble({"topic": "zebra"}, agent_id=agent)


def test_reranker_wrong_length_raises(agent):
    _save(agent, LAKE)
    with pytest.raises(ValueError, match="scores for"):
        _asm(max_items=2, reranker=lambda q, t: [1.0]).assemble(
            {"topic": "zebra"}, agent_id=agent
        )


def test_cross_encoder_reranker_names_package_when_missing(monkeypatch):
    import builtins

    from popoto.recipes.reranker import CrossEncoderReranker

    real_import = builtins.__import__

    def no_st(name, *a, **kw):
        if name.startswith("sentence_transformers"):
            raise ImportError("no")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_st)
    with pytest.raises(ImportError, match="pip install sentence-transformers"):
        CrossEncoderReranker()


def test_cross_encoder_reranker_scores_relevant_text_higher():
    pytest.importorskip("sentence_transformers")
    from popoto.recipes.reranker import CrossEncoderReranker

    try:
        rr = CrossEncoderReranker()
    except Exception as exc:  # model download unavailable offline
        pytest.skip(f"cross-encoder model unavailable: {exc}")
    a, b = rr(
        "Where did Alex go on holiday?",
        ["Alex spent the holiday in Lisbon.", "The printer is out of toner."],
    )
    assert a > b
    assert rr("q", []) == []
