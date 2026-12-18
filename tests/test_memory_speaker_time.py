"""Who said it and when, on memories (plan memory_hill_climb_2026_12, step 1).

``DefaultMemory`` carries optional ``speaker`` and ``occurred_at`` fields, and
``ContextAssembler``'s ``"content"`` output renders them before the text when
a model *declares* them (``_memory_speaker_field`` / ``_memory_time_field``, or
the ``speaker_field`` / ``time_field`` kwargs). A model that only happens to
have fields of those names renders exactly as before.
"""

import datetime as dt
import uuid

import pytest

import popoto
from popoto.fields.bm25_field import BM25Field
from popoto.fields.decaying_sorted_field import DecayingSortedField
from popoto.recipes import DefaultMemory
from popoto.recipes.context_assembler import (
    ContextAssembler,
    _format_memory_time,
    format_content,
)

UTC = dt.timezone.utc
WEIGHTS = {"relevance": 1.0}


@pytest.fixture
def agent():
    agent_id = f"st-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()


def _assemble(agent_id, topic, **kw):
    now = kw.pop("now", None)
    a = ContextAssembler(DefaultMemory, WEIGHTS, output_format="content", **kw)
    return a.assemble(query_cues={"topic": topic}, agent_id=agent_id, now=now)


# ---------------------------------------------------------------------------
# DefaultMemory fields
# ---------------------------------------------------------------------------


def test_fields_roundtrip_aware_utc(agent):
    when = dt.datetime(2023, 5, 8, 13, 56, tzinfo=UTC)
    m = DefaultMemory(agent_id=agent, content="adopted a puppy", speaker="Alex")
    m.occurred_at = when
    m.save()
    got = DefaultMemory.query.get(redis_key=m.db_key.redis_key)
    assert got.speaker == "Alex"
    assert got.occurred_at == when
    assert got.occurred_at.tzinfo is not None


def test_record_saved_before_the_fields_existed_loads_unset(agent):
    m = DefaultMemory(agent_id=agent, content="old memory about a puppy")
    m.save()
    # A pre-step-1 hash has no speaker / occurred_at entries at all.
    popoto.get_redis().hdel(m.db_key.redis_key, "speaker", "occurred_at")
    got = DefaultMemory.query.get(redis_key=m.db_key.redis_key)
    assert got.speaker is None
    assert got.occurred_at is None
    assert format_content([got], "content", "speaker", "occurred_at") == (
        "- old memory about a puppy"
    )
    res = _assemble(agent, "puppy")
    assert res.formatted == "- old memory about a puppy"


def test_occurred_at_does_not_touch_the_decay_clock(agent):
    long_ago = dt.datetime(2001, 1, 1, tzinfo=UTC)
    m = DefaultMemory(agent_id=agent, content="ancient event", occurred_at=long_ago)
    m.save()
    got = DefaultMemory.query.get(redis_key=m.db_key.redis_key)
    # relevance is the last-touched clock: recent, not the event time.
    assert got.relevance > dt.datetime(2020, 1, 1, tzinfo=UTC).timestamp()


def test_structured_output_unchanged_when_unset(agent):
    DefaultMemory(agent_id=agent, content="plain puppy memory").save()
    a = ContextAssembler(DefaultMemory, WEIGHTS)
    out = a.assemble(query_cues={"topic": "puppy"}, agent_id=agent).formatted
    assert '"speaker"' not in out and '"occurred_at"' not in out


# ---------------------------------------------------------------------------
# content rendering
# ---------------------------------------------------------------------------


def test_render_date_speaker_both_neither(agent):
    when = dt.datetime(2023, 5, 8, 13, 56, tzinfo=UTC)
    DefaultMemory(
        agent_id=agent, content="both puppy", speaker="Alex", occurred_at=when
    ).save()
    DefaultMemory(agent_id=agent, content="speaker puppy", speaker="Sam").save()
    DefaultMemory(agent_id=agent, content="date puppy", occurred_at=when).save()
    DefaultMemory(agent_id=agent, content="neither puppy").save()
    lines = set(_assemble(agent, "puppy").formatted.split("\n"))
    assert lines == {
        "- [2023-05-08 Mon] Alex: both puppy",
        "- Sam: speaker puppy",
        "- [2023-05-08 Mon] date puppy",
        "- neither puppy",
    }


def test_aware_non_utc_time_renders_its_utc_date():
    # 23:30 at UTC-5 on 8 May is 04:30 UTC on 9 May.
    t = dt.datetime(2023, 5, 8, 23, 30, tzinfo=dt.timezone(dt.timedelta(hours=-5)))
    assert _format_memory_time(t) == "2023-05-09 Tue"
    assert _format_memory_time(dt.date(2023, 5, 8)) == "2023-05-08 Mon"
    assert _format_memory_time(1683554160.0) == "2023-05-08 Mon"
    assert _format_memory_time("spring 2023") == "spring 2023"
    assert _format_memory_time(None) == ""


def test_now_header_only_when_passed(agent):
    DefaultMemory(agent_id=agent, content="puppy memory").save()
    now = dt.datetime(2023, 5, 20, tzinfo=UTC)
    assert _assemble(agent, "puppy").formatted == "- puppy memory"
    with_now = _assemble(agent, "puppy", now=now).formatted
    assert with_now == "Current date: 2023-05-20 Sat\n- puppy memory"


def test_now_ignored_by_structured_format(agent):
    DefaultMemory(agent_id=agent, content="puppy memory").save()
    a = ContextAssembler(DefaultMemory, WEIGHTS)
    out = a.assemble(
        query_cues={"topic": "puppy"},
        agent_id=agent,
        now=dt.datetime(2023, 5, 20, tzinfo=UTC),
    ).formatted
    assert out.startswith("[")
    assert "Current date" not in out


def test_another_agents_records_never_appear(agent):
    other = f"{agent}-other"
    try:
        DefaultMemory(agent_id=other, content="puppy secret", speaker="Eve").save()
        DefaultMemory(agent_id=agent, content="puppy mine", speaker="Alex").save()
        out = _assemble(agent, "puppy").formatted
        assert out == "- Alex: puppy mine"
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_unknown_field_name_is_ignored_with_warning(agent, caplog):
    DefaultMemory(agent_id=agent, content="puppy", speaker="Alex").save()
    with caplog.at_level("WARNING"):
        out = _assemble(agent, "puppy", speaker_field="nope").formatted
    assert out == "- puppy"
    assert "speaker_field='nope'" in caplog.text


# ---------------------------------------------------------------------------
# Other models: declaration, never inference from field names
# ---------------------------------------------------------------------------


class ChatLog(popoto.Model):
    """A user model that already has its own ``speaker`` / ``occurred_at``."""

    log_id = popoto.AutoKeyField()
    agent_id = popoto.KeyField()
    content = popoto.StringField(default="")
    speaker = popoto.StringField(null=True)
    occurred_at = popoto.StringField(null=True)  # a string, not a datetime
    channel = popoto.StringField(null=True)
    importance = popoto.FloatField(default=1.0)
    relevance = DecayingSortedField(
        base_score_field="importance", partition_by="agent_id"
    )
    content_bm25 = BM25Field(source="content")


@pytest.fixture
def chatlog(agent):
    ChatLog(
        agent_id=agent,
        content="the puppy arrived",
        speaker="Robin",
        occurred_at="yesterday-ish",
        channel="#pets",
    ).save()
    yield agent
    for m in ChatLog.query.filter(agent_id=agent):
        m.delete()


def _chat(agent_id, **kw):
    a = ContextAssembler(ChatLog, WEIGHTS, output_format="content", **kw)
    return a.assemble(query_cues={"topic": "puppy"}, agent_id=agent_id).formatted


def test_undeclared_model_with_same_field_names_renders_unchanged(chatlog):
    assert _chat(chatlog) == "- the puppy arrived"


def test_kwargs_opt_a_model_in(chatlog):
    assert (
        _chat(chatlog, speaker_field="speaker", time_field="occurred_at")
        == "- [yesterday-ish] Robin: the puppy arrived"
    )


def test_explicit_kwarg_overrides_class_declaration(chatlog, monkeypatch):
    monkeypatch.setattr(ChatLog, "_memory_speaker_field", "speaker", raising=False)
    assert _chat(chatlog) == "- Robin: the puppy arrived"
    assert _chat(chatlog, speaker_field="channel") == "- #pets: the puppy arrived"
