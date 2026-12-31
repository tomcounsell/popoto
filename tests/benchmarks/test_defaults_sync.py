"""Drift detection: verify module-level constant aliases match Defaults.

Every module-level constant in MODULE_CONSTANTS should have the same
value as its corresponding Defaults attribute.  This catches cases where
a module constant is updated but Defaults is not (or vice versa).
"""

import os
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(SCRIPT_DIR)))

import pytest

from src.popoto.fields.constants import Defaults
from tests.benchmarks.overrides import MODULE_CONSTANTS


class TestDefaultsSync:
    """Verify every module-level alias matches its Defaults counterpart."""

    @pytest.mark.parametrize(
        "name,mod_attr",
        [(name, (mod, attr)) for name, (mod, attr) in MODULE_CONSTANTS.items()],
        ids=list(MODULE_CONSTANTS.keys()),
    )
    def test_module_alias_matches_defaults(self, name, mod_attr):
        mod, attr = mod_attr
        module_value = getattr(mod, attr)
        assert hasattr(Defaults, name), f"Defaults class is missing attribute '{name}'"
        defaults_value = getattr(Defaults, name)
        assert module_value == defaults_value, (
            f"Drift detected: {mod.__name__}.{attr} = {module_value} "
            f"but Defaults.{name} = {defaults_value}"
        )

    def test_all_defaults_covered_by_module_constants(self):
        """Every Defaults attribute that corresponds to a module constant
        should appear in MODULE_CONSTANTS."""
        # Get all uppercase attributes from Defaults (these are the constants)
        defaults_attrs = {
            name
            for name in dir(Defaults)
            if name.isupper() and not name.startswith("_")
        }
        module_constant_names = set(MODULE_CONSTANTS.keys())

        # Some Defaults attrs are field kwargs / class attrs, not module-level.
        # Those are expected to NOT be in MODULE_CONSTANTS.
        field_kwargs_and_class_attrs = {
            "DECAY_RATE",
            "INITIAL_CONFIDENCE",
            # ConfidenceField constructor kwarg default (evidence_cap, #407);
            # no module-level alias exists, so not in MODULE_CONSTANTS.
            "CONFIDENCE_EVIDENCE_CAP",
            "WF_MIN_THRESHOLD",
            "WF_PRIORITY_THRESHOLD",
            "CO_OCCURRENCE_DECAY_FACTOR",
            "CO_OCCURRENCE_INITIAL_WEIGHT",
            "CO_OCCURRENCE_DECAY_PER_HOP",
            # Derived contraction-invariant cap, not a swept constant (#416);
            # referenced only via Defaults.CO_OCCURRENCE_WEIGHT_CAP.
            "CO_OCCURRENCE_WEIGHT_CAP",
            "PL_CONFIDENCE_ERROR_THRESHOLD",
            "PL_CONFIDENCE_LOW_SIGNAL",
            "PL_AUTO_RESOLVE_ACTED",
            "PL_AUTO_RESOLVE_DISMISSED",
            "PL_AUTO_RESOLVE_CONTRADICTED",
            "PL_AUTO_RESOLVE_USED",
            "ADAPTIVE_QUALITY_WINDOW_SIZE",
            "TRAJECTORY_CLUSTER_THRESHOLD",
            # MemoryLifecycle class-level constants (recipes/memory_lifecycle.py)
            # Not module-level aliases — patched via CLASS_ATTR_CONSTANTS in overrides.py.
            "LIFECYCLE_PROMOTION_ACCESS_COUNT",
            "LIFECYCLE_PROMOTION_CONFIDENCE_THRESHOLD",
            "LIFECYCLE_PROMOTION_MIN_AGE_SECONDS",
            "LIFECYCLE_FORGET_IMPORTANCE_FLOOR",
            "LIFECYCLE_FORGET_IDLE_SECONDS",
            # Confidence-driven forgetting + tombstone retention (#491) —
            # resolved via MemoryLifecycle._LIFECYCLE_ATTRS, same as above.
            "LIFECYCLE_FORGET_CONFIDENCE_CEILING",
            "LIFECYCLE_FORGET_MIN_EVIDENCE",
            "LIFECYCLE_TOMBSTONE_RETENTION_LIMIT",
            # Confidence-modulated decay (#491) — read directly from Defaults
            # in the decay query path; no module-level alias exists, so not in
            # MODULE_CONSTANTS.
            "DECAY_CONFIDENCE_MODULATION_STRENGTH",
            "DECAY_CONFIDENCE_MODULATION_ENABLED",
            # Extraction (extraction/, #461) — read directly from Defaults
            # (popoto.extraction.claude, popoto.recipes.subconscious_memory);
            # no module-level alias exists, so not in MODULE_CONSTANTS.
            "EXTRACTION_DEFAULT_IMPORTANCE",
            "EXTRACTION_DEFAULT_CONFIDENCE",
            "EXTRACTION_ENTITY_PAIR_LINK_WEIGHT",
            "EXTRACTION_MAX_ENTITIES_PER_FACT",
            # TagField scoping kill switch (#492) — read directly from Defaults
            # in the assembler tag-scoping path (context_assembler.py); no
            # module-level alias exists, so not in MODULE_CONSTANTS.
            "TAG_SCOPING_ENABLED",
            # Sorted-range bound over-fetch margin — read directly from
            # Defaults in the query path (models/query.py); no module-level
            # alias exists, so not in MODULE_CONSTANTS.
            "SORTED_PUSHDOWN_OVERFETCH_MARGIN",
            # DefaultMemory per-agent record cap — a safety rail read as a
            # class attribute of recipes/default_memory.py, not a swept
            # constant; no module-level alias exists.
            "DEFAULT_MEMORY_MAX_RECORDS_PER_AGENT",
            # datetime KeyField identity kill switch (#537/#538) — a
            # deploy-level switch rather than a swept constant, read directly
            # from Defaults in models/canonical_key.py; no module-level alias
            # exists, so not in MODULE_CONSTANTS.
            "DATETIME_KEY_LEGACY",
            # ValidityField gating (#580) — read directly from Defaults at call
            # time by decaying_sorted_field.validity_gate_args and
            # ContextAssembler._resolve_excluded_keys; VALIDITY_OPEN_SENTINEL
            # likewise in validity_field.py. A module-level alias is deliberately
            # NOT created for the kill switch: an alias bound at import time
            # would defeat the whole point of a runtime-flippable deploy switch
            # for adopters who cannot edit model code. So not in
            # MODULE_CONSTANTS, exactly like TAG_SCOPING_ENABLED above.
            # (apply_overrides still reaches both via its
            # Defaults.<NAME_UPPER> fallback, so benchmark sweeps can flip them
            # without any registry entry.)
            "VALIDITY_GATING_ENABLED",
            "VALIDITY_OPEN_SENTINEL",
            # Validity-gate pre-trim budget (#585) — read directly from
            # Defaults at call time in decaying_sorted_field.rank_decayed and
            # passed as ARGV[8], for the same runtime-flippability reason as
            # VALIDITY_GATING_ENABLED; <= 0 restores the pre-#585 per-member
            # ZSCORE path. Not swept: it is a latency changeover point
            # calibrated against command counts, and no nDCG signal moves with
            # it — both branches return identical replies by construction
            # (tests/test_validity_field.py::TestValidityPretrim).
            "VALIDITY_GATE_PRETRIM_MAX_RATIO",
            # Never-record firewall (#561) — all read directly from Defaults
            # at scan time in privacy/never_record.py; no module-level alias
            # exists, so none are in MODULE_CONSTANTS. They are also
            # deliberately NOT sweepable: the firewall's thresholds are a
            # security posture, not a retrieval-quality dial, and there is no
            # nDCG signal that would make a sweep meaningful for them.
            "NR_ENTROPY_MIN_TOKEN_LEN",
            "NR_ENTROPY_MIN_BITS",
            "NR_ASSIGNMENT_MIN_VALUE_LEN",
            "NR_TOMBSTONE_LOG_MAX",
            # Deploy-level kill switch, like DATETIME_KEY_LEGACY above.
            "NEVER_RECORD_ENABLED",
            # Provenance journal (#560) — both read directly from Defaults at
            # call time in recipes/provenance_journal.py. No module-level alias
            # is created for the kill switch, for the same reason as
            # VALIDITY_GATING_ENABLED above: an alias bound at import time
            # would defeat the whole point of a runtime-flippable deploy
            # switch for adopters who cannot edit model code. JOURNAL_KINDS is
            # a frozen vocabulary rather than a swept constant — changing it
            # reclassifies stored entries, so there is no nDCG signal a sweep
            # could read.
            "JOURNAL_VALIDITY_COUPLING_ENABLED",
            "JOURNAL_KINDS",
            # Auditable extraction (#562) — the assembly claim's liveness
            # bound (SET ... NX PX <ttl>), read directly from Defaults at
            # claim time in extraction/decision_log.py; no module-level alias
            # exists, so it is not in MODULE_CONSTANTS. Deliberately NOT
            # sweepable, for the same reason as the never-record thresholds
            # above: it is a liveness bound, not a correctness bound and not a
            # retrieval-quality dial, so there is no nDCG signal a sweep could
            # read for it. Correctness under a claim that expires mid-flight
            # comes from the cand:-tag identity probe, not from this number.
            "M3_ASSEMBLY_CLAIM_TTL_MS",
            # Reference resolution (#563) — read directly from Defaults in
            # extraction/resolution.py; no module-level alias exists, so none
            # of these are in MODULE_CONSTANTS.
            # Deploy-level kill switch, like NEVER_RECORD_ENABLED above: an
            # alias bound at import time would defeat the whole point of a
            # runtime-flippable deploy switch for adopters who cannot edit
            # model code.
            "M4_RESOLUTION_ENABLED",
            # The remaining M4_* constants are pinned magic numbers with no
            # module-level alias (same shape as M3_ASSEMBLY_CLAIM_TTL_MS
            # above): window truncation bounds, reference/candidate/length
            # caps enforced by re-validation, and the valid_from role
            # vocabulary (Decision 4). None are swept -- they bound model
            # output shape and prompt size, not a retrieval-quality dial.
            "M4_WINDOW_MAX_TURNS",
            "M4_WINDOW_MAX_CHARS",
            "M4_MAX_REFERENCES_PER_CANDIDATE",
            "M4_EVIDENCE_GAP_MIN_CANDIDATES",
            "M4_EVIDENCE_GAP_MAX_CANDIDATES",
            "M4_ASSUMPTION_MAX_CHARS",
            "M4_QUESTION_MAX_CHARS",
            "M4_STATEMENT_MAX_GROWTH_FACTOR",
            "M4_STATEMENT_MAX_GROWTH_CHARS",
            "M4_VALID_FROM_ROLES",
            # Tombstone negative prior (#494) — all three are read directly
            # from Defaults at call time (fields/tombstone_prior.py:
            # penalty_for and TombstonePriorStore._enforce_limit), so no
            # module-level alias exists and none are in MODULE_CONSTANTS.
            # An alias would be actively wrong here for the same reason as
            # the deploy switches above: the tests monkeypatch
            # Defaults.TOMBSTONE_PRIOR_LIMIT and expect the next call to see
            # it, which an import-time-bound alias would not. apply_overrides
            # still reaches all three via its Defaults.<NAME_UPPER> fallback,
            # so benchmark sweeps can move them without a registry entry.
            "TOMBSTONE_PRIOR_LIMIT",
            "TOMBSTONE_PRIOR_DECAY",
            "TOMBSTONE_PRIOR_FLOOR",
            # Belief-sheet view resolver (#565) — read directly from
            # Defaults at call time by resolve_policy (per-resolve policy
            # resolution, overridable per call via the policy dict); no
            # module-level alias exists, so none are in MODULE_CONSTANTS.
            # An alias would be actively wrong for the same reason as the
            # tombstone constants above.
            "VIEW_RESOLVER_STALENESS_THRESHOLD",
            "VIEW_RESOLVER_GATE_OVERFETCH_MULTIPLIER",
            "VIEW_RESOLVER_MAX_BACKFILL_PULLS",
            # Postgres backend operational constants (#759 M1b): pool size,
            # timeouts, outage log window, retry count. Read from Defaults at
            # call time by popoto.backends.postgres (the outage tests
            # monkeypatch them and expect the next call to see it), and they
            # are deployment knobs, not retrieval-quality parameters a
            # benchmark sweep should move.
            "PG_POOL_MAX_SIZE",
            "PG_CONNECT_TIMEOUT_SECONDS",
            "PG_STATEMENT_TIMEOUT_MS",
            "PG_OUTAGE_LOG_WINDOW_SECONDS",
            "PG_TRANSACTION_RETRIES",
            # Postgres shared LISTEN session (#803): queue caps, TCP
            # keepalives and the liveness check, read from Defaults when a
            # subscriber is made or the hub connects/waits (the listen tests
            # monkeypatch them short). Tuning constants pinned in-repo (see
            # the Defaults docstring), not user config, and not scores a
            # benchmark sweep should move.
            "PG_LISTEN_QUEUE_MAX_MESSAGES",
            "PG_LISTEN_QUEUE_MAX_BYTES",
            "PG_LISTEN_KEEPALIVES",
            "PG_LISTEN_KEEPALIVES_IDLE_SECONDS",
            "PG_LISTEN_KEEPALIVES_INTERVAL_SECONDS",
            "PG_LISTEN_KEEPALIVES_COUNT",
            "PG_LISTEN_LIVENESS_INTERVAL_SECONDS",
            "PG_LISTEN_LIVENESS_TIMEOUT_SECONDS",
            # Postgres search constants (#759 M2b): read from Defaults when a
            # search or save runs (tests monkeypatch them to force the HNSW
            # path or a short backfill budget), and they shape a Postgres
            # query plan or a latency bound, not a Redis-side retrieval score.
            "PG_VECTOR_EXACT_MAX",
            "PG_HNSW_EF_SEARCH",
            "PG_RECALL_ARM_DEPTH",
            # popoto.recipes.relevance reads these at call time
            "RELEVANCE_POOL",
            "RELEVANCE_MIN_GRADE",
            "RELEVANCE_LIMIT",
            "RELEVANCE_CANDIDATE_CHARS",
            "RELEVANCE_CONTEXT_CHARS",
            "RELEVANCE_MAX_SENTENCES",
            "PG_BACKFILL_BATCH",
            "PG_BACKFILL_BUDGET_SECONDS",
            # Postgres TTL reaper (#759 M5): read from Defaults when a write
            # on a Meta.ttl model commits (the TTL tests monkeypatch them),
            # and they bound a maintenance statement's cost, not a score.
            "PG_REAPER_BATCH",
            "PG_REAPER_INTERVAL_SECONDS",
            "PG_REAPER_LOCK_TIMEOUT_MS",
            # Postgres graph constant (#759 M4): read from Defaults per
            # propagate() call to pick the recursive statement or the
            # per-layer one (tests and the graph probe monkeypatch it). Both
            # give the same answer, so it bounds latency, not a score.
            "PG_GRAPH_RECURSIVE_MAX_LAYERS",
            # Postgres index maintenance (#759 M5, #788 review): read from
            # Defaults when rebuild_indexes() opens its REINDEX connection
            # (the maintenance tests monkeypatch them short). They bound a
            # maintenance statement's waits, not a score.
            "PG_MAINTAIN_LOCK_TIMEOUT_MS",
            "PG_MAINTAIN_STATEMENT_TIMEOUT_MS",
            "PG_MAINTAIN_CLEANUP_LOCK_TIMEOUT_MS",
            # Postgres first-use DDL inside a unit (#776, PR #793 review):
            # read from Defaults each time the dedicated DDL connection opens.
            "PG_DDL_LOCK_TIMEOUT_MS",
            "PG_DDL_SCHEMA_LOCK_TIMEOUT_MS",
            "PG_DDL_STATEMENT_TIMEOUT_MS",
            # ExistenceFilter v2 rebuild lock expiry (#775, PR #801 review):
            # read from Defaults each time a conversion takes or renews its
            # lock (the rebuild-lock tests monkeypatch it short). It bounds
            # how long a crashed rebuild blocks the next, not a score.
            "BLOOM_REBUILD_LOCK_TTL_MS",
        }

        expected_in_module = defaults_attrs - field_kwargs_and_class_attrs
        missing = expected_in_module - module_constant_names
        assert not missing, (
            f"Defaults attributes not in MODULE_CONSTANTS: {missing}. "
            f"Either add them to MODULE_CONSTANTS or to field_kwargs_and_class_attrs."
        )
