"""ContextAssembler's max_per_thread and time_order (plan memory_hill_climb_2026_12,
steps 4-5): thread-diverse selection and oldest-first rendering."""

import datetime as dt
import uuid

import pytest

from popoto.recipes import DefaultMemory
from popoto.recipes.context_assembler import (
    ContextAssembler,
    _cap_per_thread,
    _time_ordered,
)

UTC = dt.timezone.utc


class R:
    def __init__(self, name, thread=None, when=None):
        self.name, self.thread, self.when = name, thread, when


def test_cap_per_thread_partitions_stably_and_backfills():
    rs = [R("a1", "A"), R("a2", "A"), R("a3", "A"), R("b1", "B"), R("n", None)]
    out = [r.name for r in _cap_per_thread(rs, "thread", 2)]
    assert out == ["a1", "a2", "b1", "n", "a3"]


def test_cap_never_drops_and_untagged_never_capped():
    rs = [R(str(i), None) for i in range(5)]
    assert [r.name for r in _cap_per_thread(rs, "thread", 1)] == list("01234")


def test_time_ordered_only_when_every_record_has_a_time():
    t = lambda d: dt.datetime(2023, 5, d, tzinfo=UTC)  # noqa: E731
    rs = [R("c", when=t(3)), R("a", when=t(1)), R("b", when=dt.date(2023, 5, 2))]
    assert _time_ordered(rs, ["c", "a", "b"], "when") == ["a", "b", "c"]
    rs[1].when = None
    assert _time_ordered(rs, ["c", "a", "b"], "when") == ["c", "a", "b"]
    rs[1].when = "sometime"
    assert _time_ordered(rs, ["c", "a", "b"], "when") == ["c", "a", "b"]


def test_time_ordered_ties_keep_rank():
    t = dt.datetime(2023, 5, 1, tzinfo=UTC)
    rs = [R("x", when=t), R("y", when=t)]
    assert _time_ordered(rs, ["x", "y"], "when") == ["x", "y"]


@pytest.fixture
def agent():
    agent_id = f"tt-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()


def test_max_per_thread_spreads_selection_across_threads(agent):
    for i in range(4):
        DefaultMemory(
            agent_id=agent,
            content=f"festival festival festival note {i}",
            thread="s1",
        ).save()
    DefaultMemory(agent_id=agent, content="festival in s2", thread="s2").save()
    DefaultMemory(agent_id=agent, content="festival in s3", thread="s3").save()
    plain = ContextAssembler(DefaultMemory, {"relevance": 1.0}, max_items=3)
    capped = ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, max_items=3, max_per_thread=1
    )
    q = {"topic": "festival"}
    threads_plain = {r.thread for r in plain.assemble(q, agent_id=agent).records}
    threads_capped = {r.thread for r in capped.assemble(q, agent_id=agent).records}
    assert threads_plain == {"s1"}
    assert threads_capped == {"s1", "s2", "s3"}


def test_max_per_thread_backfills_when_threads_run_out(agent):
    for i in range(3):
        DefaultMemory(agent_id=agent, content=f"festival {i}", thread="s1").save()
    a = ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, max_items=3, max_per_thread=1
    )
    assert len(a.assemble({"topic": "festival"}, agent_id=agent).records) == 3


def test_max_per_thread_rejects_nonpositive():
    with pytest.raises(ValueError):
        ContextAssembler(DefaultMemory, {"relevance": 1.0}, max_per_thread=0)


def test_time_order_renders_oldest_first_records_stay_ranked(agent):
    DefaultMemory(
        agent_id=agent,
        content="festival festival later",
        occurred_at=dt.datetime(2023, 6, 1, tzinfo=UTC),
    ).save()
    DefaultMemory(
        agent_id=agent,
        content="festival earlier",
        occurred_at=dt.datetime(2023, 5, 1, tzinfo=UTC),
    ).save()
    ranked = ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content"
    ).assemble({"topic": "festival"}, agent_id=agent)
    ordered = ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content", time_order=True
    ).assemble({"topic": "festival"}, agent_id=agent)
    assert [r.content for r in ordered.records] == [r.content for r in ranked.records]
    assert ordered.formatted.split("\n") == [
        "- [2023-05-01 Mon] festival earlier",
        "- [2023-06-01 Thu] festival festival later",
    ]


def test_other_agents_threads_never_counted(agent):
    other = agent + "-o"
    try:
        for i in range(3):
            DefaultMemory(agent_id=other, content=f"festival {i}", thread="s1").save()
        DefaultMemory(agent_id=agent, content="festival mine", thread="s1").save()
        a = ContextAssembler(
            DefaultMemory, {"relevance": 1.0}, max_items=5, max_per_thread=1
        )
        recs = a.assemble({"topic": "festival"}, agent_id=agent).records
        assert [r.content for r in recs] == ["festival mine"]
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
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
