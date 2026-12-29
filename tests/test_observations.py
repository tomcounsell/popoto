"""Observations across threads (plan memory_hill_climb_round3_2026_12, step 2):
``popoto.recipes.consolidation.observe_entities``."""

import datetime as dt
import uuid

import pytest

from popoto.extraction import AbstractExtractionProvider, ExtractedFact
from popoto.recipes import DefaultMemory
from popoto.recipes import consolidation as cons
from popoto.recipes.consolidation import (
    OBSERVATION_PROMPT,
    ChatExtractionProvider,
    ConsolidationState,
    ObservationState,
    observe_entities,
    parse_fact_list,
)
from popoto.recipes.context_assembler import ContextAssembler

UTC = dt.timezone.utc
T0 = dt.datetime(2023, 5, 8, 13, 0, tzinfo=UTC)


@pytest.fixture
def agent():
    agent_id = f"obs-{uuid.uuid4().hex[:8]}"
    yield agent_id
    for m in DefaultMemory.query.filter(agent_id=agent_id):
        m.delete()
    for s in ConsolidationState.query.filter(agent_id=agent_id):
        s.delete()
    for s in ObservationState.query.filter(agent_id=agent_id):
        s.delete()


class FakeProvider(AbstractExtractionProvider):
    """``reply(text) -> list of dicts``; records every text it was given."""

    def __init__(self, reply, version="o1", error=None):
        self.reply = reply
        self.version = version
        self.error = error
        self.calls = []

    def extract(self, text):
        self.calls.append(text)
        if self.error:
            raise self.error
        out = self.reply(text) if callable(self.reply) else self.reply
        return [
            ExtractedFact(
                text=o["text"],
                entities=[o["entity"]] if o.get("entity") else [],
                occurred_at=o.get("date"),
                source_indices=list(o.get("sources", [])),
            )
            for o in out
        ]


def _key(r):
    return r.db_key.redis_key


def _turn(agent, thread, text, minute=0):
    m = DefaultMemory(
        agent_id=agent,
        content=text,
        speaker="Alex",
        thread=thread,
        occurred_at=T0 + dt.timedelta(minutes=minute),
    )
    m.save()
    return m


def _fact(agent, text, day, source):
    f = DefaultMemory(
        agent_id=agent,
        content=text,
        memory_kind="fact",
        derived_from=[_key(source)],
        occurred_at=T0 + dt.timedelta(days=day),
    )
    f.save()
    return f


def _setup(agent):
    """Two threads, three facts about trips (out of date order) and one other."""
    t1 = _turn(agent, "s1", "I went to Lisbon")
    t2 = _turn(agent, "s2", "Back from Kyoto!")
    facts = [
        _fact(agent, "Alex went to Kyoto", 30, t2),
        _fact(agent, "Alex went to Lisbon", 1, t1),
        _fact(agent, "Alex likes tea", 2, t1),
    ]
    return [t1, t2], facts


def _kind(agent, kind):
    return [
        m for m in DefaultMemory.query.filter(agent_id=agent) if m.memory_kind == kind
    ]


def _snapshot(records):
    return sorted(
        (m.content, m.speaker, m.thread, m.occurred_at, m.memory_kind, m.derived_from)
        for m in records
    )


TRIPS = [{"entity": "Alex", "text": "Alex's 2 trips: Lisbon, Kyoto", "sources": [1, 3]}]


def test_observation_record_carries_kind_sources_date_agent_and_no_thread(agent):
    turns, facts = _setup(agent)
    prov = FakeProvider(TRIPS)
    res = observe_entities(DefaultMemory, agent, prov)
    assert res.status == "observed" and res.observations_written == 1
    (obs,) = _kind(agent, "observation")
    assert obs.content == "Alex's 2 trips: Lisbon, Kyoto"
    # Facts are read oldest first, so [1] Lisbon and [3] Kyoto.
    assert prov.calls[0].splitlines()[0].endswith("Alex went to Lisbon")
    assert sorted(obs.derived_from) == sorted([_key(facts[1]), _key(facts[0])])
    assert obs.agent_id == agent and not obs.thread
    assert obs.occurred_at == facts[0].occurred_at  # latest source date
    assert res.observation_keys == [_key(obs)]


def test_turns_and_facts_are_untouched(agent):
    turns, facts = _setup(agent)
    before = _snapshot(turns + facts)
    observe_entities(DefaultMemory, agent, FakeProvider(TRIPS))
    after = _snapshot(_kind(agent, "turn") + _kind(agent, "fact"))
    assert after == before


def test_other_agents_facts_never_enter_the_prompt(agent):
    other = f"obs-{uuid.uuid4().hex[:8]}"
    try:
        t = _turn(other, "x", "secret")
        _fact(other, "Other agent's secret fact", 0, t)
        _setup(agent)
        prov = FakeProvider(TRIPS)
        observe_entities(DefaultMemory, agent, prov)
        assert "secret" not in prov.calls[0]
        assert _kind(other, "observation") == []
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()


def test_unchanged_facts_make_no_call_and_write_nothing(agent):
    _setup(agent)
    prov = FakeProvider(TRIPS)
    first = observe_entities(DefaultMemory, agent, prov)
    again = observe_entities(DefaultMemory, agent, prov)
    assert again.status == "unchanged" and len(prov.calls) == 1
    assert again.observation_keys == first.observation_keys
    assert len(_kind(agent, "observation")) == 1


def test_changed_facts_replace_exactly_the_listed_observations(agent):
    turns, facts = _setup(agent)
    prov = FakeProvider(TRIPS)
    first = observe_entities(DefaultMemory, agent, prov)
    keep = DefaultMemory(agent_id=agent, content="not ours", memory_kind="observation")
    keep.save()
    _fact(agent, "Alex went to Oslo", 40, turns[1])
    prov.reply = [{"text": "Alex's 3 trips", "sources": [1, 3, 4]}]
    res = observe_entities(DefaultMemory, agent, prov)
    assert res.status == "observed" and res.observations_removed == 1
    contents = sorted(o.content for o in _kind(agent, "observation"))
    assert contents == ["Alex's 3 trips", "not ours"]
    assert first.observation_keys[0] not in res.observation_keys


def test_already_deleted_observation_is_skipped_on_replace(agent):
    turns, _ = _setup(agent)
    first = observe_entities(DefaultMemory, agent, FakeProvider(TRIPS))
    DefaultMemory.query.get(redis_key=first.observation_keys[0]).delete()
    _fact(agent, "Alex went to Oslo", 40, turns[1])
    res = observe_entities(DefaultMemory, agent, FakeProvider(TRIPS, version="o1"))
    assert res.status == "observed" and res.observations_removed == 0
    assert len(_kind(agent, "observation")) == 1


def test_chunks_are_observed_then_merged(agent, monkeypatch):
    monkeypatch.setattr(cons, "OBSERVATION_CHUNK", 2)
    _setup(agent)  # oldest first: Lisbon, tea | Kyoto -> two chunks

    def chunk_reply(text):
        return [
            {"text": "trip note " + ln.split()[-1], "sources": [i]}
            for i, ln in enumerate(text.splitlines(), 1)
            if "went to" in ln
        ]

    def merge_reply(text):
        n = len(text.splitlines())
        return [
            {
                "entity": "Alex",
                "text": "Alex's trips: Lisbon, Kyoto",
                "sources": list(range(1, n + 1)),
            }
        ]

    prov, merger = FakeProvider(chunk_reply), FakeProvider(merge_reply)
    res = observe_entities(DefaultMemory, agent, prov, merge_provider=merger)
    assert res.calls == 3  # two chunks, one merge
    assert len(prov.calls) == 2 and len(merger.calls) == 1
    assert (
        "trip note Lisbon" in merger.calls[0] and "trip note Kyoto" in merger.calls[0]
    )
    (obs,) = _kind(agent, "observation")
    assert obs.content == "Alex's trips: Lisbon, Kyoto"
    facts = {f.content: _key(f) for f in _kind(agent, "fact")}
    # The merged note's sources are the union of its notes' facts.
    assert sorted(obs.derived_from) == sorted(
        [facts["Alex went to Lisbon"], facts["Alex went to Kyoto"]]
    )


def test_merge_without_merge_provider_uses_the_provider(agent, monkeypatch):
    monkeypatch.setattr(cons, "OBSERVATION_CHUNK", 2)
    _setup(agent)
    prov = FakeProvider(lambda text: [{"text": "note", "sources": [1]}])
    res = observe_entities(DefaultMemory, agent, prov)
    assert res.status == "observed" and len(prov.calls) == res.calls == 3


@pytest.mark.parametrize(
    "prov",
    [
        FakeProvider([], error=RuntimeError("down")),
        ChatExtractionProvider(lambda p: "not json at all", prompt=OBSERVATION_PROMPT),
    ],
)
def test_provider_failure_writes_nothing_and_keeps_state(agent, prov):
    turns, _ = _setup(agent)
    first = observe_entities(DefaultMemory, agent, FakeProvider(TRIPS))
    _fact(agent, "Alex went to Oslo", 40, turns[1])
    res = observe_entities(DefaultMemory, agent, prov)
    assert res.status == "failed"
    assert [_key(o) for o in _kind(agent, "observation")] == first.observation_keys
    state = ObservationState.query.get(
        state_id=cons._observation_state_id(DefaultMemory, agent)
    )
    assert state.observation_keys == first.observation_keys


def test_unsourced_observation_is_dropped(agent):
    _setup(agent)
    res = observe_entities(
        DefaultMemory,
        agent,
        FakeProvider([{"text": "no source", "sources": [99]}, TRIPS[0]]),
    )
    assert res.observations_written == 1 and res.observations_dropped_unsourced == 1


def test_no_facts_is_empty_and_makes_no_call(agent):
    _turn(agent, "s1", "hello")
    prov = FakeProvider(TRIPS)
    assert observe_entities(DefaultMemory, agent, prov).status == "empty"
    assert prov.calls == []


def test_model_without_declarations_is_refused():
    from popoto import Field, KeyField, Model

    class Bare(Model):
        key = KeyField()
        agent_id = Field(type=str, default="")
        content = Field(type=str, default="")

    with pytest.raises(ValueError, match="_memory_kind_field"):
        observe_entities(Bare, "a", FakeProvider(TRIPS))


def test_no_model_call_unless_observe_entities_is_called(agent):
    prov = FakeProvider(TRIPS)
    _setup(agent)
    ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content"
    ).assemble({"topic": "trips"}, agent_id=agent)
    assert prov.calls == []


def test_observations_never_turns_never_neighbours_and_never_substituted(agent):
    turns, _ = _setup(agent)
    observe_entities(
        DefaultMemory,
        agent,
        FakeProvider([{"text": "zebra summary of trips", "sources": [1, 3]}]),
    )
    asm = ContextAssembler(
        DefaultMemory,
        {"relevance": 1.0},
        output_format="content",
        max_items=1,
        neighbours=1,
    )
    res = asm.assemble({"topic": "zebra"}, agent_id=agent)
    # A matched observation is shown as its own text, without neighbours.
    assert [r.memory_kind for r in res.records] == ["observation"]
    assert "zebra summary of trips" in res.formatted
    assert all(
        r.memory_kind == "turn" for r in asm._thread_records("s1", {"agent_id": agent})
    )
    assert [t.content for t in cons.thread_turns(DefaultMemory, agent, "s1")] == [
        "I went to Lisbon"
    ]


def test_assembly_byte_identical_without_observations(agent):
    turns, _ = _setup(agent)
    q = {"topic": "Lisbon Kyoto"}
    asm = ContextAssembler(
        DefaultMemory, {"relevance": 1.0}, output_format="content", neighbours=1
    )
    before = asm.assemble(q, agent_id=agent).formatted
    observe_entities(DefaultMemory, agent, FakeProvider([]))  # writes none
    assert asm.assemble(q, agent_id=agent).formatted == before


def test_entity_is_parsed_into_entities():
    (f,) = parse_fact_list('[{"entity": "Alex", "text": "t", "sources": [1]}]')
    assert f.entities == ["Alex"]
    (g,) = parse_fact_list('[{"text": "t", "sources": [1]}]')
    assert g.entities == []


def test_observing_at_the_cap_evicts_by_the_existing_rule(agent, monkeypatch):
    from popoto.recipes import default_memory as dm_module
    from popoto.redis_db import get_REDIS_DB

    turns, facts = _setup(agent)  # 5 records
    monkeypatch.setattr(DefaultMemory, "_max_records_per_agent", 5)
    monkeypatch.delenv("POPOTO_DEFAULT_MEMORY_MAX_RECORDS", raising=False)
    counter_key = f"{dm_module.EVICTION_COUNTER_PREFIX}:{agent}:evicted"
    before = int(get_REDIS_DB().get(counter_key) or 0)
    res = observe_entities(DefaultMemory, agent, FakeProvider(TRIPS))
    assert res.observations_written == 1
    assert len(list(DefaultMemory.query.filter(agent_id=agent))) == 5
    assert int(get_REDIS_DB().get(counter_key) or 0) == before + 1


def test_same_facts_render_the_same_prompt_whatever_their_keys(agent):
    t = _turn(agent, "s1", "x")
    _fact(agent, "b same day", 0, t)
    _fact(agent, "a same day", 0, t)
    p1 = FakeProvider(TRIPS)
    observe_entities(DefaultMemory, agent, p1)
    lines = p1.calls[0].splitlines()
    assert lines[0].endswith("a same day") and lines[1].endswith("b same day")


def test_two_ingests_of_the_same_facts_render_the_same_prompt(agent):
    # Same facts saved twice, under different random keys and in a different
    # save order: the prompt (and so a reply cache keyed on it) is the same.
    other = f"{agent}-b"
    try:
        prompts = []
        for a, order in ((agent, ("b", "a", "c")), (other, ("c", "a", "b"))):
            t = _turn(a, "s1", "x")
            for name in order:
                _fact(a, f"{name} same day", 0, t)
            p = FakeProvider(TRIPS)
            observe_entities(DefaultMemory, a, p)
            prompts.append(p.calls[0])
        assert prompts[0] == prompts[1]
    finally:
        for m in DefaultMemory.query.filter(agent_id=other):
            m.delete()
        for s in ObservationState.query.filter(agent_id=other):
            s.delete()


def test_same_date_same_text_facts_fall_back_to_key_order(agent):
    t = _turn(agent, "s1", "x")
    f1 = _fact(agent, "same", 0, t)
    f2 = _fact(agent, "same", 0, t)
    got = [_key(f) for f in cons.agent_facts(DefaultMemory, agent)]
    assert got == sorted([_key(f1), _key(f2)])
