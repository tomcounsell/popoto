"""
Memory-extraction providers for Popoto's SubconsciousMemory recipe.

This module provides the AbstractExtractionProvider interface, the
ExtractedFact dataclass, and the built-in zero-dependency heuristic
provider used to turn raw LLM turn text into typed memory facts.

Providers are pluggable -- pass a provider instance to
SubconsciousMemory(extraction_provider=...). The default
HeuristicExtractionProvider preserves the historical sentence-splitting
behavior exactly and requires no external dependencies.

Available providers:
    - HeuristicExtractionProvider: zero-dependency sentence-split heuristic
      (the recipe default; stdlib-only, eagerly imported here)
    - RawTurnExtractionProvider: zero-dependency verbatim pass-through, one
      fact per turn. The default on the harness path
      (``popoto.integrations``) because issue #489 measured it ahead of the
      heuristic on judged accuracy.
    - ClaudeExtractionProvider (popoto.extraction.claude): opt-in LLM-based
      extraction via the Anthropic API (requires the ``anthropic`` package;
      imported lazily -- see popoto.extraction.claude, not re-exported here)
"""

import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import List, Optional

# Imported eagerly rather than through the lazy hook below: _anthropic_compat
# depends on nothing but the standard library, so it does not reach for the
# optional `anthropic` package and cannot break this module's contract.
from ._anthropic_compat import (  # noqa: F401
    MINIMUM_ANTHROPIC_VERSION,
    AnthropicVersionError,
)

DEFAULT_MIN_LENGTH = 10
"""Minimum sentence length (chars) to be considered a fact worth saving.

Matches ``DEFAULT_EXTRACTION_MIN_LENGTH`` in
``popoto.recipes.subconscious_memory`` -- the historical default preserved
by ``HeuristicExtractionProvider``.
"""


@dataclass
class ExtractedFact:
    """A single fact extracted from LLM turn text.

    Attributes:
        text: The fact's text content -- becomes the saved Memory record's
            content.
        entities: Proper nouns / named entities mentioned in the fact.
            Empty list means no entities were identified (or the provider
            doesn't extract entities, e.g. the heuristic provider).
        importance: Provider's opinion on this fact's importance, in
            [0.0, 1.0]. ``None`` means "no opinion; use the caller-supplied
            default importance instead" (importance-on-write fallback).
        confidence: Provider's opinion on how certain this fact is, in
            [0.0, 1.0]. ``None`` means "no opinion; leave the model's
            ConfidenceField at its default initial value".
        span_start: Start offset of the source span in the turn text.
        span_end: End offset of the source span in the turn text.

            **Invariant (pinned, auditable path only):** ``span_start``/
            ``span_end`` are always the exact ``(start, end)`` pair off the
            :class:`~popoto.extraction.candidates.Candidate` this fact was
            assembled from -- never recomputed, re-searched or adjusted --
            so ``turn_text[span_start:span_end]`` is byte-identical to
            that candidate's ``text`` (a half-open interval: ``span_end``
            is one past the span's last character, matching
            ``Candidate.end``'s own contract). That equality holds against
            ``verbatim`` whenever ``verbatim`` is set, but **not**
            necessarily against ``text``: once reference resolution (M4,
            #563) rewrites the statement, ``text`` can be
            ``resolution.statement``, a different string, while
            ``span_start``/``span_end``/``verbatim`` keep pointing at the
            original, unmodified span. A refactor that starts deriving
            these offsets from anything other than the originating
            ``Candidate`` (e.g. re-locating the resolved ``text`` in the
            turn) would silently violate this. See
            ``TestExtractedFactSpanInvariant`` in
            ``tests/test_auditable_extraction.py`` for the pin. Unset
            (``None``) on providers outside the auditable path, which
            never populate these fields at all.
        turn_id: The turn this fact was extracted from.
        candidate_id: Identity of the candidate this fact was assembled
            from, matching the ``cand:`` subject tag on its journal entry.
        generator_rule: Which deterministic rule produced the candidate.
        verbatim: The original, unmodified candidate span (M4, #563).
            ``None`` unless the auditable path ran reference resolution;
            ``text`` may differ from this once resolved.
        resolution_status: The aggregate
            :class:`~popoto.extraction.resolution.ResolutionStatus` value
            (``resolved | assumed | evidence_gap | indeterminate``) for
            this fact's reference resolution, or ``None`` when resolution
            never ran (M4, #563).
        assumption: A joined, one-line-per-reference summary of any
            stated assumptions the resolution stage made, or ``None``
            when none were made or resolution never ran (M4, #563). The
            full detail lives in the ``ResolutionRecord`` sidecar.
        kind: What sort of fact it is (``fact``, ``preference``,
            ``event``, ``plan``), or ``None`` when the provider gives none.
        occurred_at: When the fact happened, as the provider wrote it
            (``YYYY-MM-DD`` when known), or ``None``.
        source_indices: Which numbered lines of the input the fact came
            from (1-based), for providers that read a numbered thread
            (:mod:`popoto.recipes.consolidation`); empty otherwise.

    The three fields after ``assumption`` are set only by thread
    consolidation and default to empty, like the eight above.

    The eight fields above ``text``/``entities``/``importance``/
    ``confidence`` are populated only by the auditable extraction path
    (#562, #563) and default to ``None`` everywhere else, so existing
    provider outputs and existing callers are unaffected.
    """

    text: str
    entities: List[str] = field(default_factory=list)
    importance: Optional[float] = None
    confidence: Optional[float] = None
    span_start: Optional[int] = None
    span_end: Optional[int] = None
    turn_id: Optional[str] = None
    candidate_id: Optional[str] = None
    generator_rule: Optional[str] = None
    verbatim: Optional[str] = None
    resolution_status: Optional[str] = None
    assumption: Optional[str] = None
    kind: Optional[str] = None
    occurred_at: Optional[str] = None
    source_indices: List[int] = field(default_factory=list)


class AbstractExtractionProvider(ABC):
    """Abstract interface for memory-extraction providers.

    Implementations turn raw LLM response text into a list of
    ``ExtractedFact`` records. ``SubconsciousMemory.extract_memories()``
    delegates to a configured provider's ``extract()`` method.
    """

    @abstractmethod
    def extract(self, text: str) -> List[ExtractedFact]:
        """Extract facts from the given text.

        Args:
            text: Raw text to extract facts from (typically an LLM's
                response text for one turn).

        Returns:
            List of ExtractedFact records. Empty list if no facts were
            found, or on any recoverable failure -- implementations should
            not raise for ordinary extraction failures (see
            ClaudeExtractionProvider for the fail-open contract).
        """
        ...


class HeuristicExtractionProvider(AbstractExtractionProvider):
    """Zero-dependency sentence-splitting extraction provider.

    Wraps the historical sentence-split + min-length-filter behavior of
    ``SubconsciousMemory.extract_memories()`` exactly: splits on
    sentence-ending punctuation (.!?) followed by whitespace or
    end-of-string, strips each sentence, and drops any shorter than
    ``min_length``. Every surviving sentence becomes an
    ``ExtractedFact`` with no entities and no importance/confidence
    opinion (both ``None``), so downstream wiring falls back to the
    caller-supplied importance and leaves confidence untouched --
    byte-identical behavior to the pre-extraction-package heuristic.

    This is the default provider: no API key, no network call, no
    optional dependency.

    Args:
        min_length: Minimum sentence length (chars) to keep. Default
            ``DEFAULT_MIN_LENGTH`` (10).
    """

    def __init__(self, min_length: int = DEFAULT_MIN_LENGTH):
        self._min_length = min_length

    def extract(self, text: str) -> List[ExtractedFact]:
        """Split text into sentences and filter by minimum length.

        Args:
            text: Input text to extract facts from.

        Returns:
            List of ExtractedFact, one per surviving sentence, each with
            empty entities and ``importance=None``, ``confidence=None``.
        """
        if not text or not text.strip():
            return []

        sentences = self._split_sentences(text)
        facts = []
        for sentence in sentences:
            sentence = sentence.strip()
            if len(sentence) < self._min_length:
                continue
            facts.append(ExtractedFact(text=sentence))
        return facts

    @staticmethod
    def _split_sentences(text: str) -> List[str]:
        """Split text into sentences using a simple regex heuristic.

        Splits on sentence-ending punctuation (.!?) followed by whitespace
        or end-of-string. Preserves abbreviations like "e.g." and "Dr."
        reasonably well for typical LLM output.

        Args:
            text: Input text to split.

        Returns:
            List of sentence strings.
        """
        parts = re.split(r"(?<=[.!?])\s+", text.strip())
        return [p for p in parts if p]


class RawTurnExtractionProvider(AbstractExtractionProvider):
    """Verbatim pass-through: one turn in, one ``ExtractedFact`` out.

    No sentence splitting, no length filter, no rewriting. The turn text is
    stripped of surrounding whitespace and returned as a single fact, so the
    saved record is the turn itself.

    Why this exists, and why it is the harness default (issue #489):
    PR #510 evaluated LLM extraction, heuristic sentence-splitting, and raw
    turn ingestion against the same slice. Every extraction arm lost to raw
    ingestion on judged accuracy -- heuristic scored **0.2078** against raw's
    **0.3636**. Sentence-splitting an assistant turn discards the context
    that makes each sentence answerable, and it multiplies one turn into
    many low-value records.

    ``popoto.integrations`` (the agent-harness hook and MCP path) writes
    through this provider by default, because a hook fires on every turn and
    would otherwise generate more memories through the measured-worst path
    than every other Popoto usage combined. Set
    ``POPOTO_MEMORY_INGEST=heuristic`` to opt into the split behavior.

    This provider states no importance or confidence opinion (both ``None``),
    so ``SubconsciousMemory.extract_memories()`` falls back to the
    caller-supplied importance and leaves ``ConfidenceField`` at its prior.

    Args:
        max_chars: Optional cap on the fact's length. ``None`` (default)
            stores the turn in full. When set, the text is truncated to
            ``max_chars`` characters -- use it only when turns are large
            enough to threaten Redis value limits, since truncation is the
            same information loss this provider exists to avoid.
    """

    def __init__(self, max_chars: Optional[int] = None):
        self._max_chars = max_chars

    def extract(self, text: str) -> List[ExtractedFact]:
        """Return the turn verbatim as a single fact.

        Args:
            text: Raw turn text.

        Returns:
            A one-element list holding the stripped text, or an empty list
            when the text is empty or whitespace-only.
        """
        if not text or not text.strip():
            return []

        content = text.strip()
        if self._max_chars is not None and len(content) > self._max_chars:
            content = content[: self._max_chars]
        return [ExtractedFact(text=content)]


__all__ = [
    "ExtractedFact",
    "AbstractExtractionProvider",
    "HeuristicExtractionProvider",
    "RawTurnExtractionProvider",
    # anthropic SDK floor enforcement (#670).
    "AnthropicVersionError",
    "MINIMUM_ANTHROPIC_VERSION",
    # Auditable extraction (#562). Imported lazily by name below so that
    # `import popoto.extraction` stays free of the optional anthropic
    # probe in verdict.py.
    "Candidate",
    "generate_candidates",
    "Verdict",
    "ReasonCode",
    "VerdictResult",
    "llm_verdict",
    "DecisionRecord",
    "DecisionLog",
    "Metrics",
    "AuditableExtractionConfig",
    # Reference resolution (#563). Imported lazily by name below so that
    # `import popoto.extraction` stays free of the optional anthropic
    # probe in resolution.py.
    "ResolutionStatus",
    "ReferenceKind",
    "TemporalRole",
    "Reference",
    "WindowTurn",
    "TurnContext",
    "Resolution",
    "resolve_references",
    "ResolutionRecord",
    "ResolutionLog",
]


def __getattr__(name):
    """Lazily re-export the auditable-extraction surface (PEP 562).

    Kept lazy rather than imported at module scope for one reason:
    ``verdict.py`` probes for the optional ``anthropic`` package at import
    time, and this module's contract (see the module docstring) is that
    ``import popoto.extraction`` never reaches for an optional dependency.
    """
    if name in ("Candidate", "generate_candidates"):
        from . import candidates

        return getattr(candidates, name)
    if name in ("Verdict", "ReasonCode", "VerdictResult", "llm_verdict"):
        from . import verdict

        return getattr(verdict, name)
    if name in (
        "DecisionRecord",
        "DecisionLog",
        "Metrics",
        "AuditableExtractionConfig",
    ):
        from . import decision_log

        return getattr(decision_log, name)
    if name in (
        "ResolutionStatus",
        "ReferenceKind",
        "TemporalRole",
        "Reference",
        "WindowTurn",
        "TurnContext",
        "Resolution",
        "resolve_references",
    ):
        from . import resolution

        return getattr(resolution, name)
    if name in ("ResolutionRecord", "ResolutionLog"):
        from . import resolution_log

        return getattr(resolution_log, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
