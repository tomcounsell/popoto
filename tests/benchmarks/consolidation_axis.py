"""Consolidation arm for the judged harness (plan memory_hill_climb_round2_2026_12).

With ``run_external.py --consolidate``, each item's sessions are consolidated
after ingest with popoto's own
:func:`popoto.recipes.consolidation.consolidate_thread` and
:class:`~popoto.recipes.consolidation.ChatExtractionProvider`, the code path
a user installs; the harness supplies only the model call and a cache.

The cache is harness, not popoto: LongMemEval-S haystacks repeat the same
filler sessions across questions and LoCoMo items share ten dialogues, so the
provider's prompt (the rendered thread) is hashed with the model id and the
reply stored on disk. Every arm and re-run then reads one extraction, and the
spend is paid once. A call that raises is never cached.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from src.popoto.recipes.consolidation import (
    OBSERVATION_MERGE_PROMPT,
    OBSERVATION_PROMPT,
    ChatExtractionProvider,
    ObservationResult,
    ObservationState,
    _observation_state_id,
    observe_entities,
    ConsolidationResult,
    ConsolidationState,
    _state_id,
    consolidate_thread,
)

#: Environment variable naming the benchmark cache root (default
#: ``~/.cache/popoto_benchmarks``, beside the downloaded datasets).
CACHE_ROOT_ENV = "POPOTO_BENCH_CACHE_DIR"


def default_cache_path(model: str, environ=None, home: Optional[Path] = None) -> Path:
    """Default ``--consolidation-cache`` file for ``model``.

    Outside any checkout or task workspace, so a paid extraction outlives the
    run that paid for it (round 2's ~$12 LongMemEval cache was lost with its
    workspace). Entries are still keyed by model and full prompt, so a changed
    consolidation prompt misses.
    """
    env = os.environ if environ is None else environ
    root = env.get(CACHE_ROOT_ENV)
    base = (
        Path(root) if root else (home or Path.home()) / ".cache" / "popoto_benchmarks"
    )
    return base / "consolidation" / (model.replace("/", "__") + ".jsonl")


class CachedComplete:
    """``complete(prompt) -> text`` with an on-disk JSONL cache.

    Keyed by ``sha256(model + prompt)``. Thread-safe; appends are flushed per
    entry so a killed run keeps what it paid for.
    """

    def __init__(self, call: Callable[[str], str], model: str, path: Optional[Path]):
        self._call = call
        self._model = model
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._cache: Dict[str, str] = {}
        self.hits = 0
        self.misses = 0
        if self._path and self._path.exists():
            for line in self._path.read_text().splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                self._cache[row["k"]] = row["v"]

    def _key(self, prompt: str) -> str:
        return hashlib.sha256((self._model + "\n" + prompt).encode()).hexdigest()

    def __call__(self, prompt: str) -> str:
        k = self._key(prompt)
        with self._lock:
            if k in self._cache:
                self.hits += 1
                return self._cache[k]
        reply = self._call(prompt)
        with self._lock:
            self.misses += 1
            self._cache[k] = reply
            if self._path:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a") as fh:
                    fh.write(json.dumps({"k": k, "v": reply}) + "\n")
        return reply


@dataclass
class ConsolidationStats:
    threads: int = 0
    consolidated: int = 0
    failed: int = 0
    facts_written: int = 0
    facts_dropped_unsourced: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()

    def add(self, r: ConsolidationResult) -> None:
        with self._lock:
            self.threads += 1
            if r.status == "consolidated":
                self.consolidated += 1
            elif r.status == "failed":
                self.failed += 1
            self.facts_written += r.facts_written
            self.facts_dropped_unsourced += r.facts_dropped_unsourced

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "threads": self.threads,
                "consolidated": self.consolidated,
                "failed": self.failed,
                "facts_written": self.facts_written,
                "facts_dropped_unsourced": self.facts_dropped_unsourced,
            }


def build_provider(client: Any, cache_path: Optional[Path]):
    """A :class:`ChatExtractionProvider` over the judged client's answer model.

    Returns ``(provider, cached_complete)``; the second carries hit/miss
    counts for the artifact.
    """
    from tests.benchmarks import judge as judge_mod

    model = getattr(client, "answer_model", judge_mod.GENERATION_MODEL)

    def call(prompt: str) -> str:
        return judge_mod.call_with_retry(
            lambda: client.chat(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                temperature=judge_mod.JUDGE_TEMPERATURE,
            )
        )

    cached = CachedComplete(call, model, cache_path)
    return ChatExtractionProvider(cached), cached


def observation_provider(cached: CachedComplete):
    """``(provider, merge_provider)`` for observations over the same cached
    model call."""
    return (
        ChatExtractionProvider(cached, prompt=OBSERVATION_PROMPT),
        ChatExtractionProvider(cached, prompt=OBSERVATION_MERGE_PROMPT),
    )


@dataclass
class ObservationStats:
    agents: int = 0
    observed: int = 0
    failed: int = 0
    calls: int = 0
    observations_written: int = 0
    observations_dropped_unsourced: int = 0

    def add(self, r: ObservationResult) -> None:
        self.agents += 1
        self.observed += r.status == "observed"
        self.failed += r.status == "failed"
        self.calls += r.calls
        self.observations_written += r.observations_written
        self.observations_dropped_unsourced += r.observations_dropped_unsourced

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def observe_item(model_class, agent_id, provider, stats=None) -> ObservationResult:
    """Observe one item's agent after its threads were consolidated."""
    r = observe_entities(model_class, agent_id, provider[0], merge_provider=provider[1])
    if stats is not None:
        stats.add(r)
    return r


def drop_observation_state(model_class, agent_id) -> bool:
    state = ObservationState.query.get(
        state_id=_observation_state_id(model_class, agent_id)
    )
    if state is None:
        return False
    state.delete()
    return True


def consolidate_item(
    model_class: Any,
    agent_id: Any,
    threads,
    provider: Any,
    stats: Optional[ConsolidationStats] = None,
    workers: int = 1,
) -> list:
    """Consolidate each thread of one item; returns the results in order."""
    threads = list(dict.fromkeys(t for t in threads if t))

    def one(t):
        return consolidate_thread(model_class, agent_id, t, provider)

    if workers > 1 and len(threads) > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(workers, len(threads))) as pool:
            results = list(pool.map(one, threads))
    else:
        results = [one(t) for t in threads]
    if stats is not None:
        for r in results:
            stats.add(r)
    return results


def drop_states(model_class: Any, agent_id: Any, threads) -> int:
    """Delete the per-thread :class:`ConsolidationState` records of one item.

    The harness builds a fresh model class per item, so its states are never
    read again; teardown removes them like the item's records.
    """
    dropped = 0
    for t in dict.fromkeys(t for t in threads if t):
        state = ConsolidationState.query.get(
            state_id=_state_id(model_class, agent_id, t)
        )
        if state is not None:
            state.delete()
            dropped += 1
    return dropped
