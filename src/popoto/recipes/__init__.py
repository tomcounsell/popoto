"""Popoto Recipes — Reference patterns composing multiple Popoto primitives.

Recipes are self-contained modules that demonstrate how to compose Popoto's
field types, mixins, and utilities into application-level patterns. They
are importable and usable, but designed primarily as reference implementations.
"""

from .adaptive_assembler import AdaptiveAssembler
from .context_assembler import AssemblyResult, ContextAssembler, RetrievalQuality
from .default_memory import DefaultMemory
from .memory_lifecycle import LifecycleState, MemoryLifecycle
from .memory_telemetry import (
    AssemblyEvent,
    TelemetryAnalyzer,
    TelemetryRecorder,
    report_outcomes,
)
from .policy_cache import PolicyEntry, compute_fingerprint, update_q_value
from .provenance_journal import AnnotationResult, JournalEntry, ProvenanceJournal
from .relevance import LLMRelevanceJudge, RelevanceJudgeError, find_relevant
from .subconscious_memory import SubconsciousMemory
from .trajectory_memory import TrajectoryMemory
from .view_resolver import BeliefSheet, BeliefSheetResolver, Claim

__all__ = [
    "AdaptiveAssembler",
    "AnnotationResult",
    "AssemblyEvent",
    "AssemblyResult",
    "BeliefSheet",
    "BeliefSheetResolver",
    "Claim",
    "ContextAssembler",
    "DefaultMemory",
    "JournalEntry",
    "LLMRelevanceJudge",
    "LifecycleState",
    "MemoryLifecycle",
    "PolicyEntry",
    "ProvenanceJournal",
    "RelevanceJudgeError",
    "RetrievalQuality",
    "SubconsciousMemory",
    "TelemetryAnalyzer",
    "TelemetryRecorder",
    "TrajectoryMemory",
    "compute_fingerprint",
    "find_relevant",
    "report_outcomes",
    "update_q_value",
]
