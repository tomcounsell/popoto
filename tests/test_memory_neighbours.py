"""ContextAssembler's neighbours option (plan memory_hill_climb_2026_12, step 5):
the records either side of a match in its thread."""

import datetime as dt
import uuid

import pytest

from popoto.recipes import DefaultMemory
from popoto.recipes.context_assembler import ContextAssembler

UTC = dt.timezone.utc


@pytest.fixture
def agent():
    agent_id = f"tt-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()


# ---------------------------------------------------------------------------
# neighbours
# ---------------------------------------------------------------------------


def _chat(agent_id, thread, lines, start=dt.datetime(2023, 5, 8, 13, 0, tzinfo=UTC)):
    for i, (who, text) in enumerate(lines):
        DefaultMemory(
            agent_id=agent_id,
            content=text,
            speaker=who,
            thread=thread,
            occurred_at=start + dt.timedelta(minutes=i),
        ).save()


def _asm(**kw):
    return ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content", **kw
    )


def test_neighbours_bring_the_reply_next_to_the_match(agent):
    _chat(
        agent,
        "s1",
        [
            ("Sam", "morning!"),
            ("Alex", "What did you paint last weekend?"),
            ("Sam", "A sunset over the lake."),
            ("Alex", "nice"),
        ],
    )
    q = {"topic": "what did Sam paint"}
    plain = _asm(max_items=1).assemble(q, agent_id=agent)
    assert "sunset" not in plain.formatted
    res = _asm(max_items=1, neighbours=1).assemble(q, agent_id=agent)
    lines = res.formatted.split("\n")
    assert lines == [
        "- [2023-05-08 Mon] Sam: morning!",
        "- [2023-05-08 Mon] Alex: What did you paint last weekend?",
        "- [2023-05-08 Mon] Sam: A sunset over the lake.",
    ]
    # Ranked record first in records, neighbours after it.
    assert res.records[0].content.startswith("What did you paint")
    assert len(res.records) == 3


def test_neighbours_stay_in_thread_and_agent(agent):
    _chat(agent, "s1", [("Alex", "paint question here"), ("Sam", "s1 reply")])
    _chat(agent, "s2", [("Sam", "s2 other thread")])
    other = agent + "-o"
    try:
        _chat(
            other,
            "s1",
            [("Eve", "eve before"), ("Eve", "paint question here"), ("Eve", "eve")],
        )
        res = _asm(max_items=1, neighbours=2).assemble(
            {"topic": "paint question"}, agent_id=agent
        )
        text = res.formatted
        assert "s1 reply" in text
        assert "s2 other thread" not in text
        assert "eve" not in text.lower()
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_no_expansion_without_thread_or_order(agent):
    DefaultMemory(agent_id=agent, content="paint alone", thread="s1").save()
    DefaultMemory(
        agent_id=agent,
        content="neighbour",
        thread="s1",
        occurred_at=dt.datetime(2023, 1, 1, tzinfo=UTC),
    ).save()
    # The anchor has no occurred_at: no position, so no neighbours.
    res = _asm(max_items=1, neighbours=3).assemble({"topic": "paint"}, agent_id=agent)
    assert res.formatted == "- paint alone"


def test_neighbours_respect_token_budget(agent):
    _chat(
        agent,
        "s1",
        [("Sam", "x " * 200), ("Alex", "paint question"), ("Sam", "short reply")],
    )
    res = _asm(max_items=1, neighbours=1, max_tokens=40).assemble(
        {"topic": "paint question"}, agent_id=agent
    )
    assert "short reply" in res.formatted
    assert "x x x" not in res.formatted
    assert res.metadata["token_count"] <= 40


def test_neighbours_zero_is_unchanged(agent):
    _chat(agent, "s1", [("Alex", "paint q"), ("Sam", "reply")])
    a = _asm(max_items=1).assemble({"topic": "paint"}, agent_id=agent)
    b = _asm(max_items=1, neighbours=0).assemble({"topic": "paint"}, agent_id=agent)
    assert a.formatted == b.formatted and len(b.records) == 1


def test_neighbours_rejects_negative():
    with pytest.raises(ValueError):
        ContextAssembler(DefaultMemory, {"relevance": 1.0}, neighbours=-1)


def test_record_gate_applies_to_neighbours(agent):
    _chat(agent, "s1", [("Alex", "paint question"), ("Sam", "SECRET sunset")])
    res = _asm(max_items=1, neighbours=1).assemble(
        {"topic": "paint question"},
        agent_id=agent,
        record_gate=lambda r: "SECRET" not in r.content,
    )
    assert "SECRET" not in res.formatted
    assert [r.content for r in res.records] == ["paint question"]


def test_record_gate_error_denies_neighbour(agent):
    _chat(agent, "s1", [("Alex", "paint question"), ("Sam", "boom reply")])

    def gate(r):
        if "boom" in r.content:
            raise RuntimeError("gate failure")
        return True

    res = _asm(max_items=1, neighbours=1).assemble(
        {"topic": "paint question"}, agent_id=agent, record_gate=gate
    )
    assert "boom" not in res.formatted


def test_exclude_keys_apply_to_neighbours(agent):
    _chat(agent, "s1", [("Alex", "paint question"), ("Sam", "hidden reply")])
    hidden = [
        m.db_key.redis_key
        for m in DefaultMemory.query.filter(agent_id=agent)
        if m.content == "hidden reply"
    ]
    res = _asm(max_items=1, neighbours=1).assemble(
        {"topic": "paint question"}, agent_id=agent, exclude_keys=hidden
    )
    assert "hidden reply" not in res.formatted
