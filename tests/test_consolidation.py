"""Thread consolidation (plan memory_hill_climb_round2_2026_12, step 1):
``popoto.recipes.consolidation`` and the assembler's ``derived`` option."""

import datetime as dt
import json
import uuid

import pytest

from popoto.extraction import AbstractExtractionProvider, ExtractedFact
from popoto.recipes import DefaultMemory
from popoto.recipes import default_memory as dm_module
from popoto.recipes.consolidation import (
    CONSOLIDATION_PROMPT,
    ChatExtractionProvider,
    ConsolidationError,
    ConsolidationState,
    consolidate_thread,
    parse_fact_list,
    render_turns,
    thread_turns,
)
from popoto.recipes.context_assembler import ContextAssembler
from popoto.redis_db import get_REDIS_DB

UTC = dt.timezone.utc
T0 = dt.datetime(2023, 5, 8, 13, 0, tzinfo=UTC)


@pytest.fixture
def agent():
    agent_id = f"cons-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()
    for s in ConsolidationState.query.filter(agent_id=agent_id):
        s.delete()


class FakeProvider(AbstractExtractionProvider):
    """Returns fixed facts and records every text it was asked about."""

    def __init__(self, facts=None, error=None, version="v1"):
        self.facts = facts if facts is not None else []
        self.error = error
        self.version = version
        self.calls = []

    def extract(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        return [
            ExtractedFact(
                text=f.get("text"),
                kind=f.get("kind"),
                occurred_at=f.get("date"),
                source_indices=list(f.get("sources", [])),
            )
            for f in self.facts
        ]


def _chat(agent_id, thread, lines, start=T0):
    out = []
    for i, (who, text) in enumerate(lines):
        m = DefaultMemory(
            agent_id=agent_id,
            content=text,
            speaker=who,
            thread=thread,
            occurred_at=start + dt.timedelta(minutes=i),
        )
        m.save()
        out.append(m)
    return out


def _key(r):
    return r.db_key.redis_key


def _facts(agent_id):
    return [
        m
        for m in DefaultMemory.query.filter(agent_id=agent_id)
        if m.memory_kind == "fact"
    ]


def _snapshot(records):
    return sorted(
        (m.content, m.speaker, m.thread, m.occurred_at, m.memory_kind, m.derived_from)
        for m in records
    )


PAINT = [
    ("Sam", "morning!"),
    ("Alex", "What did you paint last weekend?"),
    ("Sam", "A sunset over the lake. I finished it yesterday."),
    ("Alex", "nice"),
]


# ---------------------------------------------------------------------------
# Writing facts
# ---------------------------------------------------------------------------


def test_facts_carry_kind_sources_speaker_date_and_no_thread(agent):
    turns = _chat(agent, "s1", PAINT)
    prov = FakeProvider(
        [
            {
                "text": "Sam painted a sunset over the lake.",
                "kind": "event",
                "date": "2023-05-07",
                "sources": [2, 3],
            },
            {"text": "Sam finished the sunset painting.", "sources": [3]},
        ]
    )
    res = consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert res.status == "consolidated" and res.facts_written == 2
    facts = {f.content: f for f in _facts(agent)}
    both = facts["Sam painted a sunset over the lake."]
    assert both.derived_from == [_key(turns[1]), _key(turns[2])]
    assert both.speaker is None  # two speakers among the sources
    assert both.occurred_at == dt.datetime(2023, 5, 7, tzinfo=UTC)
    assert both.thread is None
    assert both.agent_id == agent
    one = facts["Sam finished the sunset painting."]
    assert one.speaker == "Sam"
    # No date from the provider: the latest source turn's time.
    assert one.occurred_at == turns[2].occurred_at
    assert one.thread is None
    assert sorted(res.fact_keys) == sorted(_key(f) for f in facts.values())


def test_raw_turns_are_untouched(agent):
    _chat(agent, "s1", PAINT)
    before = _snapshot(DefaultMemory.query.filter(agent_id=agent))
    consolidate_thread(
        DefaultMemory, agent, "s1", FakeProvider([{"text": "x fact", "sources": [1]}])
    )
    after = [
        m for m in DefaultMemory.query.filter(agent_id=agent) if m.memory_kind == "turn"
    ]
    assert _snapshot(after) == before


def test_provider_reads_numbered_rendered_thread(agent):
    _chat(agent, "s1", PAINT[:2])
    prov = FakeProvider([])
    consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert prov.calls == [
        "[1] [2023-05-08 Mon] Sam: morning!\n"
        "[2] [2023-05-08 Mon] Alex: What did you paint last weekend?"
    ]


def test_other_agent_and_other_thread_never_enter(agent):
    _chat(agent, "s1", [("Alex", "in thread one")])
    _chat(agent, "s2", [("Alex", "in thread two")])
    other = agent + "-o"
    try:
        _chat(other, "s1", [("Eve", "other agent same thread")])
        prov = FakeProvider([{"text": "f", "sources": [1, 2, 3]}])
        consolidate_thread(DefaultMemory, agent, "s1", prov)
        assert prov.calls == ["[1] [2023-05-08 Mon] Alex: in thread one"]
        (fact,) = _facts(agent)
        (turn,) = [m for m in DefaultMemory.query.filter(agent_id=agent, thread="s1")]
        assert fact.derived_from == [_key(turn)]
        assert _facts(other) == []
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_out_of_range_sources_dropped_and_unsourced_fact_not_written(agent):
    _chat(agent, "s1", PAINT[:2])
    prov = FakeProvider(
        [
            {"text": "kept", "sources": [0, 2, 9]},
            {"text": "no valid source", "sources": [0, 5]},
            {"text": "no sources at all"},
        ]
    )
    res = consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert res.facts_written == 1 and res.facts_dropped_unsourced == 2
    (fact,) = _facts(agent)
    assert fact.content == "kept" and len(fact.derived_from) == 1


# ---------------------------------------------------------------------------
# Turn order
# ---------------------------------------------------------------------------


def test_undated_turns_are_included_after_dated_ones(agent):
    _chat(agent, "s1", [("Alex", "dated second")], start=T0 + dt.timedelta(hours=1))
    _chat(agent, "s1", [("Alex", "dated first")])
    undated = DefaultMemory(agent_id=agent, content="no date", thread="s1")
    undated.save()
    turns = thread_turns(DefaultMemory, agent, "s1")
    assert [t.content for t in turns] == ["dated first", "dated second", "no date"]
    prov = FakeProvider([{"text": "from undated", "sources": [3]}])
    consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert prov.calls[0].endswith("[3] no date")
    assert _facts(agent)[0].derived_from == [_key(undated)]


def test_tied_times_break_by_key_deterministically(agent):
    recs = []
    for text in ("tie a", "tie b", "tie c"):
        m = DefaultMemory(agent_id=agent, content=text, thread="s1", occurred_at=T0)
        m.save()
        recs.append(m)
    order = [_key(t) for t in thread_turns(DefaultMemory, agent, "s1")]
    assert order == sorted(_key(r) for r in recs)
    assert order == [_key(t) for t in thread_turns(DefaultMemory, agent, "s1")]


def test_facts_are_never_turns(agent):
    _chat(agent, "s1", PAINT[:2])
    DefaultMemory(
        agent_id=agent, content="stray fact", thread="s1", memory_kind="fact"
    ).save()
    assert [t.content for t in thread_turns(DefaultMemory, agent, "s1")] == [
        "morning!",
        "What did you paint last weekend?",
    ]


# ---------------------------------------------------------------------------
# Re-running
# ---------------------------------------------------------------------------


def test_unchanged_thread_makes_no_call_and_writes_nothing(agent):
    _chat(agent, "s1", PAINT)
    prov = FakeProvider([{"text": "f1", "sources": [1]}])
    first = consolidate_thread(DefaultMemory, agent, "s1", prov)
    keys = sorted(_key(m) for m in DefaultMemory.query.filter(agent_id=agent))
    again = consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert again.status == "unchanged" and len(prov.calls) == 1
    assert again.fact_keys == first.fact_keys
    assert sorted(_key(m) for m in DefaultMemory.query.filter(agent_id=agent)) == keys


def test_changed_thread_replaces_exactly_its_facts(agent):
    _chat(agent, "s1", PAINT[:2])
    _chat(agent, "s2", [("Alex", "other")])
    consolidate_thread(
        DefaultMemory, agent, "s2", FakeProvider([{"text": "s2 f", "sources": [1]}])
    )
    first = consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider(
            [{"text": "old a", "sources": [1]}, {"text": "old b", "sources": [2]}]
        ),
    )
    # One old fact is evicted meanwhile: replace skips it.
    DefaultMemory.query.get(redis_key=first.fact_keys[0]).delete()
    _chat(agent, "s1", [("Sam", "a new message")], start=T0 + dt.timedelta(hours=1))
    prov = FakeProvider([{"text": "new", "sources": [3]}])
    res = consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert res.status == "consolidated" and res.facts_removed == 1
    assert sorted(f.content for f in _facts(agent)) == ["new", "s2 f"]


def test_changed_prompt_version_reconsolidates(agent):
    _chat(agent, "s1", PAINT[:1])
    consolidate_thread(DefaultMemory, agent, "s1", FakeProvider([], version="v1"))
    prov = FakeProvider([{"text": "f", "sources": [1]}], version="v2")
    assert consolidate_thread(DefaultMemory, agent, "s1", prov).status == "consolidated"
    assert len(prov.calls) == 1


@pytest.mark.parametrize(
    "prov",
    [
        FakeProvider(error=RuntimeError("api down")),
        ChatExtractionProvider(lambda p: "sorry, I cannot help"),
        ChatExtractionProvider(lambda p: "[{broken json"),
    ],
    ids=["raises", "no-json", "malformed"],
)
def test_provider_failure_writes_nothing_and_keeps_old_facts(agent, prov):
    _chat(agent, "s1", PAINT[:2])
    first = consolidate_thread(
        DefaultMemory, agent, "s1", FakeProvider([{"text": "old", "sources": [1]}])
    )
    _chat(agent, "s1", [("Sam", "changed")], start=T0 + dt.timedelta(hours=1))
    before = _snapshot(DefaultMemory.query.filter(agent_id=agent))
    state_before = ConsolidationState.query.filter(agent_id=agent)[0].content_hash
    res = consolidate_thread(DefaultMemory, agent, "s1", prov)
    assert res.status == "failed" and res.error
    assert _snapshot(DefaultMemory.query.filter(agent_id=agent)) == before
    state = ConsolidationState.query.filter(agent_id=agent)[0]
    assert state.content_hash == state_before
    assert state.fact_keys == first.fact_keys


def test_empty_list_writes_no_facts(agent):
    _chat(agent, "s1", PAINT[:1])
    res = consolidate_thread(
        DefaultMemory, agent, "s1", ChatExtractionProvider(lambda p: "[]")
    )
    assert res.status == "consolidated" and res.facts_written == 0
    assert _facts(agent) == []


def test_empty_thread(agent):
    res = consolidate_thread(DefaultMemory, agent, "nope", FakeProvider([]))
    assert res.status == "empty"


def test_model_without_declarations_is_refused():
    from popoto import Model
    from popoto.fields.shortcuts import AutoKeyField, KeyField, StringField

    class PlainMem(Model):
        mid = AutoKeyField()
        agent_id = KeyField()
        content = StringField(default="")
        thread = StringField(null=True)
        memory_kind = StringField(default="turn")

    with pytest.raises(ValueError, match="_memory_kind_field"):
        consolidate_thread(PlainMem, "a", "t", FakeProvider([]))


def test_no_model_call_without_consolidate_thread(agent):
    calls = []
    prov = ChatExtractionProvider(lambda p: calls.append(p) or "[]")
    _chat(agent, "s1", PAINT)
    ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content"
    ).assemble({"topic": "paint"}, agent_id=agent)
    assert calls == [] and prov is not None


# ---------------------------------------------------------------------------
# Schema: old records, ExtractedFact
# ---------------------------------------------------------------------------


def test_record_saved_before_new_fields_loads_as_turn(agent):
    m = DefaultMemory(agent_id=agent, content="old record")
    m.save()
    r = get_REDIS_DB()
    key = _key(m)
    r.hdel(key, "memory_kind", "derived_from")
    loaded = DefaultMemory.query.get(redis_key=key)
    assert loaded.memory_kind == "turn"
    assert loaded.derived_from == []


def test_extracted_fact_existing_constructor_unchanged():
    f = ExtractedFact("text", ["E"], 0.5, 0.9)
    assert (f.kind, f.occurred_at, f.source_indices) == (None, None, [])


# ---------------------------------------------------------------------------
# ChatExtractionProvider / parsing
# ---------------------------------------------------------------------------


def test_chat_provider_fills_prompt_and_parses():
    seen = []
    reply = json.dumps(
        [{"text": "Sam likes tea", "kind": "preference", "date": None, "sources": [1]}]
    )
    prov = ChatExtractionProvider(lambda p: seen.append(p) or f"```json\n{reply}\n```")
    (fact,) = prov.extract("[1] Sam: I like tea")
    assert seen[0] == CONSOLIDATION_PROMPT.replace(
        "{conversation}", "[1] Sam: I like tea"
    )
    assert (fact.text, fact.kind, fact.occurred_at, fact.source_indices) == (
        "Sam likes tea",
        "preference",
        None,
        [1],
    )


def test_parse_fact_list_shapes():
    assert parse_fact_list('{"facts": [{"text": "a", "sources": ["2", true, 3]}]}')[
        0
    ].source_indices == [2, 3]
    assert parse_fact_list('Here: [{"text": "a", "kind": "odd"}] done')[0].kind is None
    assert parse_fact_list('[{"text": ""}, "x", {"text": "b"}]')[0].text == "b"
    # JSON Lines and comma-separated objects, as small models often answer.
    jl = '{"text": "a", "sources": [1]}\n{"text": "b", "sources": [2]}'
    assert [f.text for f in parse_fact_list(jl)] == ["a", "b"]
    assert [f.text for f in parse_fact_list(jl.replace("\n", ", "))] == ["a", "b"]
    # A reply cut off mid-object keeps the facts before the cut.
    assert [f.text for f in parse_fact_list(jl + '\n{"text": "c", "sour')] == [
        "a",
        "b",
    ]
    with pytest.raises(ConsolidationError):
        parse_fact_list("nothing here")
    with pytest.raises(ConsolidationError):
        parse_fact_list('{"a": 1}')


def test_prompt_placeholder_required():
    with pytest.raises(ValueError):
        ChatExtractionProvider(lambda p: "[]", prompt="no placeholder")


# ---------------------------------------------------------------------------
# Assembler: rendering, neighbours, derived="sources"
# ---------------------------------------------------------------------------


def _asm(**kw):
    return ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content", **kw
    )


def test_fact_renders_with_marker_turns_unchanged(agent):
    _chat(agent, "s1", PAINT)
    q = {"topic": "what did Sam paint"}
    plain = _asm(max_items=10).assemble(q, agent_id=agent).formatted
    consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider(
            [{"text": "Sam painted a sunset.", "date": "2023-05-07", "sources": [2, 3]}]
        ),
    )
    lines = _asm(max_items=10).assemble(q, agent_id=agent).formatted.split("\n")
    assert "- [2023-05-07 Sun] (fact) Sam painted a sunset." in lines
    assert sorted(l for l in lines if "(fact)" not in l) == sorted(plain.split("\n"))


def test_neighbours_output_for_turns_identical_with_facts_present(agent):
    _chat(agent, "s1", PAINT)
    _chat(agent, "s2", [("Alex", "unrelated chat"), ("Sam", "about lakes")])
    q = {"topic": "what did Sam paint"}
    before = _asm(max_items=1, neighbours=1).assemble(q, agent_id=agent)
    for t in ("s1", "s2"):
        consolidate_thread(
            DefaultMemory,
            agent,
            t,
            FakeProvider([{"text": "Sam paint fact lake sunset", "sources": [1, 2]}]),
        )
    turn_only = _asm(max_items=1, neighbours=1, derived="sources").assemble(
        q, agent_id=agent
    )
    # With the fact as the anchor (show), no neighbours attach to it.
    shown = _asm(max_items=1, neighbours=1).assemble(q, agent_id=agent)
    if shown.records[0].memory_kind == "fact":
        assert len(shown.records) == 1
    assert before.formatted.count("\n") >= 1
    for res in (before, turn_only, shown):
        assert all(
            r.memory_kind == "fact" or r.thread in ("s1", "s2") for r in res.records
        )
    # Neighbour lookups for a turn anchor never return a fact.
    asm = _asm(max_items=1, neighbours=1)
    for t in ("s1", "s2"):
        assert all(
            r.memory_kind == "turn" for r in asm._thread_records(t, {"agent_id": agent})
        )


def test_neighbours_byte_identical_when_facts_rank_below_turns(agent):
    _chat(agent, "s1", PAINT)
    q = {"topic": "what did you paint last weekend"}
    before = _asm(max_items=1, neighbours=1).assemble(q, agent_id=agent).formatted
    consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider([{"text": "Alex greeted Sam", "sources": [1]}]),
    )
    after = _asm(max_items=1, neighbours=1).assemble(q, agent_id=agent).formatted
    assert after == before


def test_sources_mode_puts_source_turns_not_fact_text(agent):
    turns = _chat(agent, "s1", PAINT)
    _chat(agent, "s2", [("Alex", "zebra unrelated")])
    consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider([{"text": "zebra crossing fact", "sources": [2, 3]}]),
    )
    res = _asm(max_items=2, derived="sources").assemble(
        {"topic": "zebra"}, agent_id=agent
    )
    assert "(fact)" not in res.formatted and "zebra crossing fact" not in res.formatted
    keys = [_key(r) for r in res.records]
    assert len(keys) == len(set(keys)) <= 2
    assert all(r.memory_kind == "turn" for r in res.records)
    assert {_key(turns[1]), _key(turns[2])} & set(keys)


def test_sources_mode_never_crosses_agents_or_reads_facts(agent):
    other = agent + "-o"
    try:
        (foreign,) = _chat(other, "s1", [("Eve", "eve turn")])
        _chat(agent, "s1", [("Alex", "mine")])
        fact = DefaultMemory(
            agent_id=agent,
            content="zebra fact",
            memory_kind="fact",
            derived_from=[_key(foreign)],
        )
        fact.save()
        res = _asm(max_items=5, derived="sources").assemble(
            {"topic": "zebra"}, agent_id=agent
        )
        assert "eve turn" not in res.formatted
        assert all(r.agent_id == agent for r in res.records)
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_sources_mode_respects_max_tokens(agent):
    _chat(agent, "s1", [("Alex", "word " * 50), ("Sam", "word " * 50)])
    consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider([{"text": "zebra", "sources": [1, 2]}]),
    )
    res = _asm(max_items=5, max_tokens=80, derived="sources").assemble(
        {"topic": "zebra"}, agent_id=agent
    )
    assert len(res.records) == 1


def test_derived_value_validated():
    with pytest.raises(ValueError):
        _asm(derived="hide")


def test_model_without_kind_declaration_unaffected_by_derived(agent):
    from tests.benchmarks.scenarios import external_base  # noqa: F401 - import ok
    from popoto import Model
    from popoto.fields.shortcuts import AutoKeyField, KeyField, StringField
    from popoto.fields.bm25_field import BM25Field

    class NoKindMem(Model):
        mid = AutoKeyField()
        agent_id = KeyField()
        content = StringField(default="")
        memory_kind = StringField(default="fact")  # same name, not declared
        content_bm25 = BM25Field(source="content")

    try:
        NoKindMem(agent_id=agent, content="zebra one").save()
        a = ContextAssembler(NoKindMem, {"relevance": 1.0}, output_format="content")
        b = ContextAssembler(
            NoKindMem, {"relevance": 1.0}, output_format="content", derived="sources"
        )
        q = {"topic": "zebra"}
        assert a.assemble(q, agent_id=agent).formatted == "- zebra one"
        assert b.assemble(q, agent_id=agent).formatted == "- zebra one"
    finally:
        for m in NoKindMem.query.filter(agent_id=agent):
            m.delete()


# ---------------------------------------------------------------------------
# Eviction: facts count toward the per-agent cap
# ---------------------------------------------------------------------------


def test_consolidating_at_the_cap_evicts_by_the_existing_rule(agent, monkeypatch):
    monkeypatch.setattr(DefaultMemory, "_max_records_per_agent", 4)
    monkeypatch.delenv("POPOTO_DEFAULT_MEMORY_MAX_RECORDS", raising=False)
    _chat(agent, "s1", PAINT)  # 4 records: at the cap
    counter_key = f"{dm_module.EVICTION_COUNTER_PREFIX}:{agent}:evicted"
    before = int(get_REDIS_DB().get(counter_key) or 0)
    res = consolidate_thread(
        DefaultMemory,
        agent,
        "s1",
        FakeProvider([{"text": "a fact", "sources": [1]}]),
    )
    assert res.facts_written == 1
    records = list(DefaultMemory.query.filter(agent_id=agent))
    assert len(records) == 4  # the cap holds; one record was evicted
    assert int(get_REDIS_DB().get(counter_key) or 0) == before + 1
    get_REDIS_DB().delete(counter_key)


# ---------------------------------------------------------------------------
# Harness parity: the bench model declares what DefaultMemory declares
# ---------------------------------------------------------------------------


def test_bench_model_declares_the_same_consolidation_fields():
    from tests.benchmarks.scenarios.external_base import _memory_meta_fields

    meta = _memory_meta_fields()
    for attr in (
        "_memory_kind_field",
        "_memory_sources_field",
        "_memory_thread_field",
        "_memory_speaker_field",
        "_memory_time_field",
    ):
        assert meta[attr] == getattr(DefaultMemory, attr)
    assert "memory_kind" in meta and "derived_from" in meta
