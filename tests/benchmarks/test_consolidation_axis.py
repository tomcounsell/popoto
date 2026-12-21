"""Harness consolidation arm (plan memory_hill_climb_round2_2026_12, step 1):
the reply cache, per-item consolidation over the bench model, state cleanup.
No network."""

import json
import uuid

import pytest

from src.popoto.extraction import AbstractExtractionProvider, ExtractedFact
from src.popoto.recipes.consolidation import ConsolidationState, _state_id
from tests.benchmarks import consolidation_axis
from tests.benchmarks.scenarios.external_base import _build_external_model_class


def test_cached_complete_hits_persists_and_never_caches_errors(tmp_path):
    path = tmp_path / "cache.jsonl"
    calls = []

    def call(prompt):
        calls.append(prompt)
        if prompt == "boom":
            raise RuntimeError("api down")
        return f"reply:{prompt}"

    c = consolidation_axis.CachedComplete(call, "m1", path)
    assert c("a") == "reply:a" and c("a") == "reply:a"
    assert calls == ["a"] and (c.hits, c.misses) == (1, 1)
    with pytest.raises(RuntimeError):
        c("boom")
    with pytest.raises(RuntimeError):
        c("boom")
    assert calls.count("boom") == 2  # a failed call is retried, not cached
    # A new instance reads the file; another model id is a different key.
    c2 = consolidation_axis.CachedComplete(call, "m1", path)
    assert c2("a") == "reply:a" and c2.hits == 1
    c3 = consolidation_axis.CachedComplete(call, "m2", path)
    c3("a")
    assert calls.count("a") == 2
    assert all("k" in json.loads(line) for line in path.read_text().splitlines())


class _Prov(AbstractExtractionProvider):
    version = "t"

    def extract(self, text):
        n = text.count("\n") + 1
        return [ExtractedFact(text=f"fact over {n}", source_indices=[1, n])]


def test_consolidate_item_over_bench_model_and_drop_states():
    model = _build_external_model_class(uuid.uuid4().hex[:8])
    agent = "bench-agent"
    saved = []
    try:
        for sid, n in (("s1", 3), ("s2", 2)):
            for i in range(n):
                r = model(
                    agent_id=agent, content=f"{sid} turn {i}", thread=sid, turn_index=i
                )
                r.save()
                saved.append(r)
        stats = consolidation_axis.ConsolidationStats()
        res = consolidation_axis.consolidate_item(
            model, agent, ["s1", "s1", "s2", None], _Prov(), stats=stats, workers=2
        )
        assert [r.status for r in res] == ["consolidated", "consolidated"]
        assert stats.to_dict()["facts_written"] == 2
        facts = [
            m for m in model.query.filter(agent_id=agent) if m.memory_kind == "fact"
        ]
        assert sorted(f.content for f in facts) == ["fact over 2", "fact over 3"]
        assert all(f.thread is None and len(f.derived_from) == 2 for f in facts)
        assert consolidation_axis.drop_states(model, agent, ["s1", "s2"]) == 2
        assert (
            ConsolidationState.query.get(state_id=_state_id(model, agent, "s1")) is None
        )
    finally:
        for m in model.query.filter(agent_id=agent):
            m.delete()


def test_default_cache_path_root_from_env_or_home(tmp_path):
    from pathlib import Path

    p = consolidation_axis.default_cache_path(
        "meta/muse-ember-1.1", environ={"POPOTO_BENCH_CACHE_DIR": str(tmp_path)}
    )
    assert p == tmp_path / "consolidation" / "meta__muse-ember-1.1.jsonl"
    home = tmp_path / "home"
    p = consolidation_axis.default_cache_path("m", environ={}, home=home)
    assert p == home / ".cache" / "popoto_benchmarks" / "consolidation" / "m.jsonl"
    assert not home.exists()  # resolving writes nothing
    # The real default resolves under the user's home, checked as a path only.
    real = consolidation_axis.default_cache_path("m", environ={})
    assert real.is_relative_to(Path.home() / ".cache" / "popoto_benchmarks")


def test_cache_under_tmp_root_is_reused_and_keyed_by_prompt(tmp_path):
    path = consolidation_axis.default_cache_path(
        "m1", environ={"POPOTO_BENCH_CACHE_DIR": str(tmp_path)}
    )
    calls = []

    def call(prompt):
        calls.append(prompt)
        return f"reply:{prompt}"

    c = consolidation_axis.CachedComplete(call, "m1", path)
    assert c("prompt v1") == "reply:prompt v1"
    assert path.exists() and path.is_relative_to(tmp_path)
    c2 = consolidation_axis.CachedComplete(call, "m1", path)
    assert c2("prompt v1") == "reply:prompt v1"
    assert c2("prompt v2") == "reply:prompt v2"  # a changed prompt misses
    assert calls == ["prompt v1", "prompt v2"]
