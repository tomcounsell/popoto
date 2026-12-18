"""Time windows named in a query (plan memory_hill_climb_2026_12, step 4)."""

import datetime as dt
import uuid

import pytest

from popoto.recipes import DefaultMemory
from popoto.recipes.context_assembler import ContextAssembler, _in_window_first
from popoto.recipes.time_phrases import query_time_window

UTC = dt.timezone.utc
NOW = dt.datetime(2023, 5, 30, 12, 0, tzinfo=UTC)


def _days(window):
    return [(NOW - t).days for t in window]


def test_n_units_ago_digits_and_words():
    lo, hi = query_time_window("What did I buy 10 days ago?", NOW)
    assert lo <= NOW - dt.timedelta(days=10) <= hi
    assert hi <= NOW
    lo2, hi2 = query_time_window("an event two weeks ago", NOW)
    assert lo2 <= NOW - dt.timedelta(days=14) <= hi2
    lo3, hi3 = query_time_window("a month ago", NOW)
    assert lo3 <= NOW - dt.timedelta(days=30) <= hi3
    # The tolerance grows with distance.
    assert (hi3 - lo3) > (hi - lo)


def test_past_n_and_yesterday_and_last_unit():
    lo, hi = query_time_window("in the past three months", NOW)
    assert hi == NOW and (NOW - lo).days >= 90
    lo, hi = query_time_window("yesterday", NOW)
    assert lo <= NOW - dt.timedelta(days=1) <= hi
    lo, hi = query_time_window("last week", NOW)
    assert lo <= NOW - dt.timedelta(days=7) <= hi
    lo, hi = query_time_window("last month", NOW)
    assert lo <= dt.datetime(2023, 4, 1, tzinfo=UTC) and hi >= dt.datetime(
        2023, 4, 30, tzinfo=UTC
    )
    lo, hi = query_time_window("last year", NOW)
    assert lo.year == 2021 and hi.year == 2023  # 2022 plus a week either side


def test_last_month_in_january_is_december():
    lo, hi = query_time_window("last month", dt.datetime(2024, 1, 10, tzinfo=UTC))
    assert lo.year == 2023 and lo.month in (11, 12)


def test_this_period():
    lo, hi = query_time_window("this month", NOW)
    assert hi == NOW and lo <= dt.datetime(2023, 5, 1, tzinfo=UTC)


def test_in_month_with_and_without_year():
    lo, hi = query_time_window("What happened in March 2022?", None)
    assert lo <= dt.datetime(2022, 3, 1, tzinfo=UTC) and hi >= dt.datetime(
        2022, 3, 31, tzinfo=UTC
    )
    lo, hi = query_time_window("in June", NOW)  # most recent June up to now
    assert lo.year == 2022
    lo, hi = query_time_window("in May", NOW)
    assert lo.year == 2023
    assert query_time_window("in May", None) is None


def test_relative_phrases_need_now_and_unparseable_is_none():
    assert query_time_window("10 days ago", None) is None
    assert query_time_window("What is my favourite colour?", NOW) is None
    assert query_time_window("", NOW) is None
    assert query_time_window("the days before", NOW) is None


def test_now_as_epoch_or_naive():
    a = query_time_window("yesterday", NOW.timestamp())
    b = query_time_window("yesterday", NOW.replace(tzinfo=None))
    assert a == b == query_time_window("yesterday", NOW)


class R:
    def __init__(self, n, when):
        self.n, self.when = n, when


def test_in_window_first_keeps_rank_and_never_drops():
    w = (dt.datetime(2023, 5, 1, tzinfo=UTC), dt.datetime(2023, 5, 31, tzinfo=UTC))
    rs = [
        R("old", dt.datetime(2022, 1, 1, tzinfo=UTC)),
        R("none", None),
        R("in1", dt.datetime(2023, 5, 3, tzinfo=UTC)),
        R("in2", dt.datetime(2023, 5, 20, tzinfo=UTC)),
    ]
    assert [r.n for r in _in_window_first(rs, "when", w)] == [
        "in1",
        "in2",
        "old",
        "none",
    ]


@pytest.fixture
def agent():
    agent_id = f"tw-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()


def test_assemble_prefers_records_in_the_named_window(agent):
    # Three strong lexical matches dated long ago, one weaker one 10 days ago.
    for i in range(3):
        DefaultMemory(
            agent_id=agent,
            content=f"bought kitchen appliance kitchen appliance {i}",
            occurred_at=dt.datetime(2022, 1, 1 + i, tzinfo=UTC),
        ).save()
    DefaultMemory(
        agent_id=agent,
        content="bought a blender, a kitchen appliance",
        occurred_at=NOW - dt.timedelta(days=10),
    ).save()
    a = ContextAssembler(DefaultMemory, {"relevance": 1.0}, max_items=1)
    q = {"topic": "What kitchen appliance did I buy 10 days ago?"}
    plain = a.assemble(q, agent_id=agent)
    assert "blender" not in plain.records[0].content
    assert "time_window" not in plain.metadata
    timed = a.assemble(q, agent_id=agent, now=NOW)
    assert "blender" in timed.records[0].content
    assert timed.metadata["time_window"][0].startswith("2023-05")


def test_no_window_no_change(agent):
    for i in range(3):
        DefaultMemory(
            agent_id=agent,
            content=f"kitchen appliance {i}",
            occurred_at=dt.datetime(2022, 1, 1 + i, tzinfo=UTC),
        ).save()
    a = ContextAssembler(DefaultMemory, {"relevance": 1.0})
    q = {"topic": "Which kitchen appliance do I like?"}
    r1 = a.assemble(q, agent_id=agent)
    r2 = a.assemble(q, agent_id=agent, now=NOW)
    assert [x.content for x in r1.records] == [x.content for x in r2.records]
    assert "time_window" not in r2.metadata
