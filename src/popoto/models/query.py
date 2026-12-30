"""
Query Layer for Popoto Redis ORM.

This module provides the Query class, which serves as the primary interface for
retrieving Model instances from Redis. It follows a Django-inspired query API,
allowing developers familiar with Django's ORM to quickly adapt to Popoto.

Design Philosophy:
-----------------
Popoto treats Redis not as a simple key-value cache, but as a first-class
database with rich querying capabilities. The Query class abstracts away the
complexity of Redis data structures (sets, sorted sets, hash maps) and presents
a unified, intuitive interface.

Key architectural decisions:
1. **Set Intersection Strategy**: Filter operations return sets of Redis keys,
   which are then intersected to combine multiple filters. This leverages Redis's
   O(N*M) SINTER performance for efficient multi-criteria queries.

2. **Field-Delegated Filtering**: Each field type (KeyField, SortedField, etc.)
   implements its own `filter_query()` method. The Query class orchestrates these
   but delegates the actual Redis commands to the field implementations.

3. **Sorted Fields First**: When processing filters, sorted fields are evaluated
   before key fields. Sorted fields often produce smaller result sets (range queries)
   and may satisfy multiple filter parameters at once due to partitioning.

4. **Pipeline Optimization**: Bulk retrieval uses Redis pipelines to batch
   HGETALL commands, dramatically reducing round-trip latency when fetching
   multiple objects.

Usage Examples:
--------------
    # Get a single object by key fields
    user = User.query.get(username="alice")

    # Filter with multiple criteria
    products = Product.query.filter(category="electronics", price__lte=100.0)

    # Count without loading objects
    count = Order.query.count(status="pending")

    # Retrieve specific fields only (projection)
    names = User.query.filter(active=True, values=("name", "email"))

See Also:
---------
- `popoto.models.base.Model` - The base class that exposes `Model.query`
- `popoto.fields.key_field_mixin.KeyFieldMixin` - Key field filtering logic
- `popoto.fields.sorted_field_mixin.SortedFieldMixin` - Range query logic
"""

import asyncio
import logging
import threading
import weakref
from asyncio import to_thread
from dataclasses import dataclass, field as dataclass_field
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Generic,
    Optional,
    TypeVar,
    Union,
    cast,
    overload,
)

from .canonical_key import canonical_key_str
from .db_key import DB_key

if TYPE_CHECKING:
    from .base import Model, ModelOptions
    from ..fields.sorted_field_mixin import SortedFieldMixin

from ..redis_db import (
    get_REDIS_DB,
    get_async_redis_db,
    normalize_redis_keys,
)
from ..fields.constants import Defaults
from ..backends import (
    BackendCapabilityError,
    QueryCall,
    QueryPlan,
    RecordId,
    get_backend,
)
from ..backends.redis import RedisHashRow, RedisIdRow, RedisResultRow
from ..backends.planning import plan_from_call
from .encoding import hydrate_decoded_row

logger = logging.getLogger("POPOTO.Query")


# -- backend seam helpers (#759 M1a) ------------------------------------------


def _record_ids(model_class: Any, keys: Any) -> "list[RecordId]":
    """Wrap the caller's keys (``str`` or ``bytes``, in order) as ids; each
    keeps its key object as ``native`` so the wire token is unchanged."""
    name = model_class._meta.model_name
    return [RecordId.from_key(name, key) for key in keys]


def _raw_hash(row: Any) -> Any:
    """The hash a Redis ``load`` row carries, as Redis replied, for
    ``decode_popoto_model_hashmap``. A decoded row from a non-Redis backend
    has no hash; callers check :func:`_is_decoded` first and hydrate it with
    ``hydrate_decoded_row``."""
    if isinstance(row, RedisHashRow):
        return row.raw
    raise BackendCapabilityError(
        "a decoded Row has no Redis hash; hydrate it with hydrate_decoded_row"
    )


def _is_decoded(rows: Any) -> bool:
    """True when ``load`` rows came from a backend that returns decoded values
    (Postgres) rather than Redis hashes. ``None`` entries say nothing."""
    for row in rows:
        if row is not None:
            return not isinstance(row, RedisHashRow)
    return False


def _raw_hashes(model_class: Any, rows: Any) -> list[Any]:
    """``load`` rows back to today's ``hashes_list`` shape: the raw hash per
    key, ``{}`` where there was no record."""
    return [{} if row is None else _raw_hash(row) for row in rows]


def _row_result(row: Any) -> Any:
    """What a ``select`` row stands for in today's return value: the hydrated
    instance or projection dict the Redis backend produced."""
    if isinstance(row, RedisResultRow):
        return row.result
    raise BackendCapabilityError(
        "a decoded Row is hydrated by Query._execute_filter, not _row_result"
    )


def _decoded_backend(model_class: Any) -> bool:
    """True when ``model_class`` is bound to a backend other than Redis. The
    native-async query methods talk to ``redis.asyncio`` directly; for such a
    model they run the sync method through :func:`_run_decoded` instead."""
    return get_backend(model_class).name != "redis"


async def _run_decoded(model_class: Any, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    """An ``async_*`` query method of a non-Redis model: its sync twin on the
    model's async backend (#759 M5) -- on Postgres, ``AsyncPostgresBackend``,
    whose I/O is ``psycopg.AsyncConnection`` on the running loop; for any
    other backend, a worker thread, as before."""
    from ..backends.postgres.aio import run_async

    return await run_async(get_backend(model_class), fn, *args, **kwargs)


def _hydrate_keys(model_class: Any, keys: Any) -> list[Any]:
    """Instances for ``keys`` (in order, ``None`` where missing) from a
    non-Redis backend's ``load`` -- the ranked-list hydration the search
    paths do with a pipelined ``HGETALL`` on Redis (#759 M2b)."""
    from .encoding import hydrate_decoded_row

    if not keys:
        return []
    rows = get_backend(model_class).load(
        model_class._meta.spec, _record_ids(model_class, keys)
    )
    return [hydrate_decoded_row(model_class, row) for row in rows]


def _row_key(row: Any) -> Any:
    """An id-only ``select`` row back to the key ``Query.keys()`` returns:
    the class-set member exactly as Redis replied."""
    if isinstance(row, RedisIdRow):
        return row.key
    return row["_id"].key


@dataclass
class _PushdownState:
    """Per-call snapshot of the bookkeeping ``filter_for_keys_set`` writes.

    ``Query`` is instantiated once per model class (``models/base.py``), so
    every ``async_filter`` call on a model shares one ``self``. The sync path
    reads these attributes off ``self`` with no yield point between write and
    read; the async path has two awaits in between, so a second coroutine can
    overwrite all seven fields mid-flight. The async path therefore snapshots
    them into one of these inside the single ``to_thread`` hop and never reads
    ``self._pushdown_*`` again.

    ``geo_distances`` and ``geo_distance_unit`` are different from the seven
    fields above: they are written **directly** into this carrier by
    ``_filter_for_keys_set_with_state`` at the moment its geo tuple is
    unpacked, and they are never snapshotted off ``self`` afterwards (see
    ``_snapshot_pushdown_state``). Snapshotting them after the fact would
    reproduce the race this carrier exists to close — the window between
    another thread's ``update()`` (or reset) and the snapshot is exactly the
    hazard, so the only safe moment to record them is the moment they are
    produced, into the caller's own carrier.
    """

    sorted_field_order: "Optional[list[Any]]" = None
    sorted_field_name: "Optional[str]" = None
    pending_client_filters: "dict[str, Any]" = dataclass_field(default_factory=dict)
    pushdown_limit: "Optional[int]" = None
    pushdown_requested: int = 0
    pushdown_fetched: int = 0
    pushdown_partition: "dict[str, Any]" = dataclass_field(default_factory=dict)
    geo_distances: "dict[Any, float]" = dataclass_field(default_factory=dict)
    geo_distance_unit: "Optional[str]" = None


_T = TypeVar("_T")


class _PerThreadAttr(Generic[_T]):
    """Per-thread storage for bookkeeping that lives on a shared ``Query``.

    ``Query`` is instantiated once per model class (``models/base.py``), so an
    attribute written by ``filter_for_keys_set`` is otherwise visible to every
    thread that queries that model. Each of these names is written and read
    within a single call, so per-thread storage preserves every existing read
    while removing the cross-thread aliasing: two threads running ``filter()``
    on one model no longer hand each other their key lists or their bounds.

    Storage is a ``threading.local`` parked in ``obj.__dict__`` under
    ``_pushdown_tls``, so it is per-``Query``-instance *and* per-thread; two
    model classes never share a cell. Defaults are produced per thread from a
    factory, never shared, so one thread's mutation of a default ``{}`` cannot
    reach another's.

    Lifetime is bounded and self-managing. ``threading.local`` storage is owned
    by the thread and freed when the thread dies; the per-instance object holds
    no strong reference to any thread. The live footprint is therefore
    ``models x live threads x 8 small values`` — it does not grow with the
    number of threads a pool has retired.

    This is a *data* descriptor (it defines ``__set__``), so assignment reaches
    the per-thread cell rather than shadowing the descriptor in
    ``obj.__dict__``. White-box callers that assign these names directly
    (``tests/test_validity_field.py``) depend on that.

    The default is always a zero-argument factory, never a bare value: sniffing
    ``callable(default)`` to tell the two apart would misread a callable that is
    itself the intended default, and it types as ``object``.
    """

    __slots__ = ("_name", "_factory")

    def __init__(self, name: str, factory: "Callable[[], _T]"):
        self._name = name
        self._factory = factory

    def _store(self, obj: Any) -> Any:
        tls = obj.__dict__.get("_pushdown_tls")
        if tls is None:
            tls = threading.local()
            obj.__dict__["_pushdown_tls"] = tls
        return tls

    @overload
    def __get__(self, obj: None, objtype: Any = None) -> "_PerThreadAttr[_T]": ...

    @overload
    def __get__(self, obj: Any, objtype: Any = None) -> _T: ...

    def __get__(self, obj: Any, objtype: Any = None) -> "Union[_PerThreadAttr[_T], _T]":
        if obj is None:
            return self
        tls = self._store(obj)
        try:
            value: _T = getattr(tls, self._name)
        except AttributeError:
            value = self._factory()
            setattr(tls, self._name, value)
        return value

    def __set__(self, obj: Any, value: _T) -> None:
        setattr(self._store(obj), self._name, value)

    def __delete__(self, obj: Any) -> None:
        try:
            delattr(self._store(obj), self._name)
        except AttributeError:
            pass


# One lock per running event loop, built lazily. A module-level asyncio.Lock()
# constructed at import binds the first loop that awaits it and raises on every
# other one (redis_db._async_redis_lock has that shape, and tests/test_async.py
# carries an autouse fixture solely to reassign it per test). The
# WeakKeyDictionary self-cleans as loops are collected, so a per-test loop needs
# no fixture. The threading.Lock guards the dict only; no I/O happens under it.
_PUSHDOWN_LOCKS: (
    "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]"
) = weakref.WeakKeyDictionary()
_PUSHDOWN_LOCKS_GUARD = threading.Lock()


def _pushdown_lock_for_running_loop() -> "asyncio.Lock":
    """Return the pushdown lock belonging to the currently running loop."""
    loop = asyncio.get_running_loop()
    with _PUSHDOWN_LOCKS_GUARD:
        lock = _PUSHDOWN_LOCKS.get(loop)
        if lock is None:
            lock = asyncio.Lock()
            _PUSHDOWN_LOCKS[loop] = lock
        return lock


class QueryException(Exception):
    """Raised when a query is malformed or produces an unexpected result.

    Common causes include:
    - Using unknown filter parameters not supported by any field
    - Using `get()` when multiple objects match the criteria
    - Specifying `order_by` without including that field in `values`
    - Missing required partition fields for sorted field queries
    """

    pass


def _fire_on_read(model_class, instances):
    """Fire on_read() for AccessTrackerMixin models after hydration.

    Batches all RPUSH commands into a single pipeline for efficiency.
    Only fires when the model class uses AccessTrackerMixin and
    _track_reads is True.

    Args:
        model_class: The Model class being queried
        instances: List of hydrated model instances
    """
    from ..fields.access_tracker import AccessTrackerMixin

    if not issubclass(model_class, AccessTrackerMixin):
        return
    if not getattr(model_class, "_track_reads", True):
        return
    valid = [
        inst
        for inst in instances
        if hasattr(inst, "_redis_key") or hasattr(inst, "db_key")
    ]
    if not valid:
        return
    if _decoded_backend(model_class):
        # #759 M2a: one UPDATE stages every read, rows locked in _pk order.
        model_class._stage_reads_on_backend(get_backend(model_class), valid)
        return
    pipe = get_REDIS_DB().pipeline()
    for inst in valid:
        inst.on_read(pipeline=pipe)
    pipe.execute()


class _HydrationIterator:
    """Iterator over one hydration that knows whether it has yielded yet.

    `QueryBuilder.__iter__` parks one of these for `__len__` (#632). The
    materialization builtins ask for the length between getting the iterator
    and taking its first item, so "not yet advanced" is the precise condition
    under which the parked hydration is the answer to a length question. Once
    anything has been yielded, the builder is back to executing on `len()`.
    """

    __slots__ = ("results", "_iterator", "advanced")

    def __init__(self, results: list):
        self.results = results
        self._iterator = iter(results)
        self.advanced = False

    def __iter__(self):
        return self

    def __next__(self):
        self.advanced = True
        return next(self._iterator)

    def __length_hint__(self) -> int:
        return self._iterator.__length_hint__()


class QueryBuilder:
    """Chainable query builder that accumulates query state.

    This class provides a fluent interface for building queries incrementally.
    Each method returns self (or a new QueryBuilder) to enable method chaining.

    The QueryBuilder is returned by Query.filter() and accumulates filter
    parameters, ordering, and limits until execution methods like all() are called.

    Example:
        # Chainable query construction
        results = Model.query.filter(status="active").order_by("name").limit(10).all()

        # Multiple filter chaining
        results = Model.query.filter(status="active").filter(type="premium").all()

    Note:
        QueryBuilder also acts as a list-like object for backward compatibility.
        Iterating over a QueryBuilder or accessing len() will execute the query.
    """

    def __init__(self, query: "Query", filters: dict = None, q_objects: list = None):
        """Initialize a QueryBuilder with a reference to the parent Query.

        Args:
            query: The Query instance this builder operates on
            filters: Initial filter parameters (optional)
            q_objects: List of Q objects for complex query logic (optional)
        """
        self._query = query
        self._filters = filters.copy() if filters else {}
        self._q_objects = list(q_objects) if q_objects else []
        self._limit_value = None
        self._order_by_value = None
        self._values_tuple = None
        self._computed_sort_fn = None
        self._computed_sort_reverse = False
        self._no_track = False
        # Point-in-time epoch for validity gating (#580). None = "now". Set for
        # the duration of one composite_score() / top_by_decay() call so the
        # decay-Lua gate (layer 1) and the composite validity mask (layer 2)
        # evaluate membership at the SAME instant. Without it an as-of query
        # could only ever narrow the now-valid set, never reconstruct history.
        self._validity_as_of: Optional[float] = None
        # One-shot hydration handed from __iter__ to __len__ (#632). See
        # __iter__ for why this exists and _invalidate_iter_result for the
        # cases that drop it.
        self._iter_result: Optional[_HydrationIterator] = None

    def filter(self, *args, **kwargs) -> "QueryBuilder":
        """Add filter criteria and return a new QueryBuilder.

        Creates a new QueryBuilder with merged filter parameters, allowing
        multiple filter() calls to be chained. Supports Q objects and Expression
        objects for complex query logic with OR/AND/NOT operators.

        Args:
            *args: Q objects or Expression objects for complex query expressions
            **kwargs: Filter parameters to add to the query

        Returns:
            A new QueryBuilder with the combined filters

        Example:
            query = Model.query.filter(status="active").filter(type="premium")
            query = Model.query.filter(Q(status="active") | Q(type="premium"))
            query = Model.query.filter(Model.rating > 4.0)
        """
        from .q import Q
        from .expressions import Expression, CombinedExpression

        # Create a new QueryBuilder with merged filters and Q objects
        new_builder = QueryBuilder(self._query, self._filters, self._q_objects)
        new_builder._filters.update(kwargs)

        # Process args - can be Q objects or Expression objects
        for arg in args:
            if isinstance(arg, Q):
                new_builder._q_objects.append(arg)
            elif isinstance(arg, (Expression, CombinedExpression)):
                # Convert Expression to Q object
                new_builder._q_objects.append(arg.to_q())

        new_builder._limit_value = self._limit_value
        new_builder._order_by_value = self._order_by_value
        new_builder._values_tuple = self._values_tuple
        new_builder._computed_sort_fn = self._computed_sort_fn
        new_builder._computed_sort_reverse = self._computed_sort_reverse
        new_builder._no_track = self._no_track
        return new_builder

    def limit(self, n: int) -> "QueryBuilder":
        """Set the maximum number of results to return.

        Args:
            n: Maximum number of results

        Returns:
            Self for method chaining

        Example:
            results = Model.query.filter(status="active").limit(10).all()
        """
        self._limit_value = n
        self._invalidate_iter_result()
        return self

    def order_by(self, field: str) -> "QueryBuilder":
        """Set the field to order results by.

        Args:
            field: Field name to sort by. Prefix with "-" for descending order.

        Returns:
            Self for method chaining

        Example:
            results = Model.query.filter(status="active").order_by("-created_at").all()
        """
        self._order_by_value = field
        self._invalidate_iter_result()
        return self

    def values(self, *fields) -> "QueryBuilder":
        """Specify fields to return as dicts instead of model instances.

        Args:
            *fields: Field names to include in the result dicts

        Returns:
            Self for method chaining

        Example:
            results = Model.query.filter(status="active").values("name", "email").all()
        """
        self._values_tuple = fields
        self._invalidate_iter_result()
        return self

    def computed_sort(self, fn, reverse: bool = False) -> "QueryBuilder":
        """Sort results using a caller-provided key function.

        Applies a Python-side sort after fetching results from Redis, before
        applying limit(). This enables sorting by computed/derived values that
        are not stored as indexed fields.

        When both computed_sort() and order_by() are set, computed_sort() takes
        precedence and order_by() is ignored.

        Performance note: This is O(N log N) on the full result set before
        limiting. For large result sets (>10K records), consider using
        SortedField indexes instead.

        Args:
            fn: A callable that takes a model instance (or dict if values()
                is used) and returns a sort key. Must not be None.
            reverse: If True, sort in descending order. Default is False.

        Returns:
            Self for method chaining.

        Raises:
            TypeError: If fn is None.

        Example:
            # Sort by a computed activation score
            results = (
                Model.query.filter(status="active")
                .computed_sort(lambda x: x.priority * 0.5 + x.score * 0.5,
                               reverse=True)
                .limit(10)
                .all()
            )
        """
        if fn is None:
            raise TypeError("computed_sort() requires a callable, got None")
        self._computed_sort_fn = fn
        self._computed_sort_reverse = reverse
        self._invalidate_iter_result()
        return self

    def no_track(self) -> "QueryBuilder":
        """Suppress on_read() tracking for this query.

        Use for internal operations (reindex, migration) that shouldn't
        count as reads for AccessTrackerMixin models.

        Returns:
            Self for method chaining

        Example:
            results = Model.query.filter(status="active").no_track().all()
        """
        self._no_track = True
        self._invalidate_iter_result()
        return self

    def top_by_decay(
        self,
        field_name=None,
        n=10,
        decay_rate=None,
        base_score_field=None,
        *,
        as_of=None,
    ):
        """Return top-N instances ranked by time-decayed score.

        Executes a Lua script server-side that computes:
            decayed_score = base_score * elapsed_days ^ (-decay_rate)

        Args:
            field_name: Name of a DecayingSortedField on the model. Optional
                when the model has exactly one DecayingSortedField (or subclass).
            n: Maximum number of results to return. Default 10.
            decay_rate: Override the field's decay_rate for this query.
            base_score_field: Override the field's base_score_field for this query.
            as_of: Keyword-only. Epoch seconds at which validity membership is
                evaluated (issue #580). ``None`` means "now". Only meaningful
                for models declaring a ``ValidityField``; ignored otherwise.

        Returns:
            List of model instances in decayed-score order. Ordering is
            deterministic: ties are broken inside the Lua script by member
            key (redis_key) ascending, byte-wise, before the ``n``
            truncation, so identical calls always return identical
            orderings -- including which members survive the cutoff.

        Raises:
            QueryException: If field is not a DecayingSortedField or
                required partition_by filter is missing.
        """
        from ..fields.decaying_sorted_field import DecayingSortedField
        from .encoding import decode_popoto_model_hashmap

        model_class = self._query.model_class

        if field_name is None:
            dsf_names = [
                name
                for name, f in model_class._meta.fields.items()
                if isinstance(f, DecayingSortedField)
            ]
            if len(dsf_names) == 1:
                field_name = dsf_names[0]
            elif len(dsf_names) == 0:
                raise QueryException(
                    f"'{model_class.__name__}' has no DecayingSortedField"
                )
            else:
                raise QueryException(
                    f"Multiple DecayingSortedFields on '{model_class.__name__}': "
                    f"{dsf_names}. Specify field_name explicitly."
                )
        elif field_name not in model_class._meta.fields:
            raise QueryException(
                f"'{model_class.__name__}' has no field '{field_name}'"
            )

        field = model_class._meta.fields[field_name]
        if not isinstance(field, DecayingSortedField):
            raise QueryException(
                f"top_by_decay() requires a DecayingSortedField. "
                f"'{field_name}' is {type(field).__name__}"
            )

        # Use field defaults unless overridden
        effective_decay_rate = (
            decay_rate if decay_rate is not None else field.decay_rate
        )
        effective_base_score_field = (
            base_score_field
            if base_score_field is not None
            else (field.base_score_field or "")
        )

        if n <= 0:
            return []

        # Build the sorted set key respecting partition_by
        try:
            partition_values = [
                canonical_key_str(self._filters[pf]) for pf in field.partition_by
            ]
        except KeyError:
            missing = [pf for pf in field.partition_by if pf not in self._filters]
            raise QueryException(
                f"top_by_decay() on '{field_name}' requires partition filter(s): "
                f"{', '.join(missing)}"
            )

        if _decoded_backend(model_class):
            return self._top_by_decay_on_backend(
                model_class,
                field,
                field_name,
                n,
                effective_decay_rate,
                effective_base_score_field,
                as_of,
            )

        # Use actual field class for key generation (CyclicDecayField has
        # its own field_class_key prefix, distinct from DecayingSortedField)
        sortedset_db_key = field.__class__.get_sortedset_db_key(
            model_class, field_name, *partition_values
        )

        import time

        now = time.time()

        from ..fields.decaying_sorted_field import (
            confidence_modulation_args,
            validity_gate_args,
        )

        # Confidence-modulated decay (#491). Resolves to ("", "0", ...) whenever
        # modulation is off, which makes the Lua guard skip the extra HGET and
        # produce byte-identical scores.
        conf_hash_key, conf_s, conf_c0 = confidence_modulation_args(
            model_class, field, field_name, filters=self._filters
        )

        # Validity gating (#580, plan D5). Resolves to ("", "", "") whenever the
        # model has no ValidityField or the kill switch is off, which disables
        # the gate inside the script. On a plain DecayingSortedField,
        # top_by_decay is the one path where this layer is *authoritative*: its
        # result is the member list itself, with no ZUNIONSTORE afterwards to
        # reintroduce a skipped member.
        #
        # NOT so for a CyclicDecayField. The triple is passed to rank_decayed
        # unconditionally below, but CyclicDecayField.rank_decayed accepts and
        # deliberately *ignores* it: CYCLIC_DECAY_LUA's KEYS 1-4 are taken and
        # its header forbids renumbering, so that script has no validity gate
        # (an explicit No-Go). A *direct* top_by_decay() call on a
        # CyclicDecayField therefore returns superseded records. Assembler paths
        # are unaffected: they never call top_by_decay, and layers 2 and 3 cover
        # them. Pinned by tests/test_validity_field.py::TestCyclicDecayGatingGap
        # and documented under "Known limitations" in
        # docs/features/validity-and-supersession.md — if you ever gate the
        # cyclic script, update all three.
        gate_invalid_key, gate_valid_key, gate_as_of = validity_gate_args(
            model_class, as_of=as_of
        )

        # The KEYS array is the field's to build, not ours (#648, #662). The two
        # scripts bind incompatible layouts -- confidence is KEYS[2] in
        # DECAY_SCORE_LUA but KEYS[4] in CYCLIC_DECAY_LUA, where KEYS[2]/KEYS[3]
        # are cycles/pressure -- and mixing them up corrupts silently rather
        # than erroring. Dispatching on the field keeps each layout inside the
        # class that owns the script, so this call site cannot get it wrong.
        # `n` is passed explicitly: it is already guaranteed > 0 above, and
        # omitting it would make rank_decayed issue a ZCARD first.
        result = field.rank_decayed(
            sortedset_db_key.redis_key,
            now=now,
            n=n,
            confidence=(conf_hash_key, conf_s, conf_c0),
            validity=(gate_invalid_key, gate_valid_key, gate_as_of),
            decay_rate=effective_decay_rate,
            base_score_field=effective_base_score_field,
        )

        if not result:
            return []

        # Parse result: [key1, score1, key2, score2, ...]
        redis_keys = []
        for i in range(0, len(result), 2):
            key = result[i]
            if isinstance(key, bytes):
                key = key.decode()
            redis_keys.append(key)

        if not redis_keys:
            return []

        # Fetch model instances via pipeline
        pipe = get_REDIS_DB().pipeline()
        for key in redis_keys:
            pipe.hgetall(key)
        raw_results = pipe.execute()

        instances = []
        for key, data in zip(redis_keys, raw_results):
            if data:
                instance = decode_popoto_model_hashmap(
                    model_class, data, source_redis_key=key
                )
                instances.append(instance)

        if not self._no_track:
            _fire_on_read(model_class, instances)

        return instances

    def _decay_confidence_field(
        self, model_class: Any, field: Any, field_name: str
    ) -> Any:
        """The ``ConfidenceField`` modulating ``field`` on a non-Redis backend,
        or ``None``: the same resolution and switches as
        ``confidence_modulation_args``."""
        from ..fields.constants import Defaults
        from ..fields.decaying_sorted_field import (
            resolve_confidence_modulation_field,
        )

        conf_name, conf_field = resolve_confidence_modulation_field(
            model_class, field, field_name
        )
        if conf_field is None or not Defaults.DECAY_CONFIDENCE_MODULATION_STRENGTH:
            return None
        return conf_name

    def _decay_confidence_partition(
        self, model_class: Any, field: Any, field_name: str
    ) -> Any:
        """The partition a partitioned modulating ``ConfidenceField`` is read
        from on a non-Redis backend (#759 M3), or ``None``. The query must
        name it, with the same ``QueryException`` as on Redis (raised by
        ``confidence_modulation_args``, which builds keys and issues no
        command): Redis reads that one partition's companion hash, so a
        record outside it modulates as if it had no confidence data."""
        from ..fields.decaying_sorted_field import confidence_modulation_args

        conf_name = self._decay_confidence_field(model_class, field, field_name)
        if conf_name is None:
            return None
        confidence_modulation_args(
            model_class, field, field_name, filters=self._filters
        )
        partition_by = model_class._meta.fields[conf_name].partition_by
        if not partition_by:
            return None
        return {pf: self._filters[pf] for pf in partition_by}

    @staticmethod
    def _validity_gate_field(model_class: Any) -> Optional[str]:
        """The ``ValidityField`` that gates ranking on a non-Redis backend
        (#759 M3), or ``None``: ``validity_gate_args``' resolution, with the
        kill switch read now."""
        from ..fields.constants import Defaults
        from ..fields.decaying_sorted_field import resolve_validity_field_name

        if not Defaults.VALIDITY_GATING_ENABLED:
            return None
        return resolve_validity_field_name(model_class)

    def _top_by_decay_on_backend(
        self,
        model_class: Any,
        field: Any,
        field_name: str,
        n: int,
        decay_rate: Any,
        base_score_field: Any,
        as_of: Any,
    ) -> list[Any]:
        """``top_by_decay`` on a non-Redis backend (#759 M2a): the backend's
        ``rank_decayed`` -- one ``SELECT`` with the decay expression in
        ``ORDER BY`` -- then one ``load`` of the ranked rows, in rank order.

        Only the partition filters scope the scan, as on Redis, where they
        pick the sorted set and every other filter is ignored. ``as_of`` is
        the validity gate's instant (#759 M3): with a ``ValidityField`` a
        record closed by then, or not yet started, is not ranked."""
        import time

        from ..backends.postgres.memory import partition_where
        from .encoding import hydrate_decoded_row

        backend = get_backend(model_class)
        spec = model_class._meta.spec
        scored = backend.rank_decayed(
            spec,
            field_name,
            now=time.time(),
            n=n,
            where=partition_where({pf: self._filters[pf] for pf in field.partition_by}),
            decay_rate=decay_rate,
            base_score_field=base_score_field or None,
            confidence_field=self._decay_confidence_field(
                model_class, field, field_name
            ),
            as_of=as_of,
            validity_field=self._validity_gate_field(model_class),
            confidence_partition=self._decay_confidence_partition(
                model_class, field, field_name
            ),
        )
        if not scored:
            return []
        rows = backend.load(spec, [rid for rid, _score in scored])
        instances = [
            hydrate_decoded_row(model_class, row) for row in rows if row is not None
        ]
        if not self._no_track:
            _fire_on_read(model_class, instances)
        return instances

    def _composite_terms(
        self, model_class: Any, indexes: dict[str, float]
    ) -> list[Any]:
        """``composite_score``'s indexes as :class:`RankTerm` arms, with the
        same refusals ``_resolve_index`` raises. Two names that resolve to the
        same index keep the first one's position and the last one's weight,
        as the ``{zset_key: weight}`` dict does on Redis."""
        from ..backends import BackendCapabilityError, RankTerm
        from ..backends.postgres.memory import partition_where
        from ..fields.access_tracker import AccessTrackerMixin
        from ..fields.confidence_field import ConfidenceField
        from ..fields.decaying_sorted_field import DecayingSortedField
        from ..fields.sorted_field_mixin import SortedFieldMixin
        from ..fields.write_filter import WriteFilterMixin

        model_name = model_class.__name__
        arms: dict[tuple[str, Any], Any] = {}
        for field_name, weight in indexes.items():
            if field_name == "priority":
                if not issubclass(model_class, WriteFilterMixin):
                    raise QueryException(
                        f"'{model_name}' does not use WriteFilterMixin; "
                        f"cannot resolve 'priority' index"
                    )
                raise BackendCapabilityError(
                    "composite_score index 'priority': the WriteFilter priority "
                    "tier is not stored on Postgres (a no-op there)"
                )
            if field_name in ("access_count", "access_score"):
                if not issubclass(model_class, AccessTrackerMixin):
                    raise QueryException(
                        f"'{model_name}' does not use AccessTrackerMixin; "
                        f"cannot resolve '{field_name}' index"
                    )
                arms[("access", None)] = RankTerm("access", weight)
                continue
            if field_name not in model_class._meta.fields:
                raise QueryException(
                    f"'{model_name}' has no field '{field_name}'. "
                    f"Valid fields: {list(model_class._meta.fields.keys())}"
                )
            field = model_class._meta.fields[field_name]
            if isinstance(field, (DecayingSortedField, SortedFieldMixin)):
                try:
                    partition = {pf: self._filters[pf] for pf in field.partition_by}
                except KeyError:
                    missing = [
                        pf for pf in field.partition_by if pf not in self._filters
                    ]
                    raise QueryException(
                        f"composite_score() on '{field_name}' requires "
                        f"partition filter(s): {', '.join(missing)}"
                    )
                if isinstance(field, DecayingSortedField):
                    conf = self._decay_confidence_field(model_class, field, field_name)
                    arms[("decay", field_name)] = RankTerm(
                        "decay",
                        weight,
                        field_name,
                        partition_where(partition),
                        options={
                            "confidence_field": conf,
                            "confidence_partition": self._decay_confidence_partition(
                                model_class, field, field_name
                            ),
                        },
                    )
                else:
                    arms[("sorted", field_name)] = RankTerm(
                        "sorted", weight, field_name, partition_where(partition)
                    )
                continue
            if isinstance(field, ConfidenceField):
                # A partitioned field's arm is its query's partition (#759
                # M3): the one companion hash _materialize_confidence_field
                # reads, refused the same way when the filter is missing.
                conf_partition = None
                if field.partition_by:
                    missing = [p for p in field.partition_by if p not in self._filters]
                    if missing:
                        raise QueryException(
                            f"ConfidenceField '{field_name}' is partitioned by "
                            f"{', '.join(field.partition_by)}. "
                            f"Query must include filter(s) for: {', '.join(missing)}"
                        )
                    conf_partition = partition_where(
                        {pf: self._filters[pf] for pf in field.partition_by}
                    )
                arms[("confidence", field_name)] = RankTerm(
                    "confidence", weight, field_name, conf_partition
                )
                continue
            raise QueryException(
                f"Field '{field_name}' ({type(field).__name__}) does not have "
                f"a sorted set index and cannot be used in composite_score()"
            )
        return list(arms.values())

    def _composite_score_on_backend(
        self,
        model_class: Any,
        indexes: dict[str, float],
        limit: int,
        aggregate: str,
        min_score: Optional[float],
        post_filter: Any,
        co_occurrence_boost: Any,
        similarity_boost: Any,
        temperature: float,
        as_of: Optional[float],
    ) -> list[Any]:
        """``composite_score`` on a non-Redis backend (#759 M2a): the
        backend's ``rank_composite`` -- one ``SELECT`` with the weighted
        aggregate over each arm's domain -- then ``post_filter`` on the
        temperature-scaled scores and one ``load``, as the Redis path does
        after its ``ZREVRANGE``."""
        from .encoding import hydrate_decoded_row

        from ..backends import RankTerm

        terms = self._composite_terms(model_class, indexes)
        if co_occurrence_boost:
            # The temp ZSET of the Redis path, as a caller-supplied arm with
            # weight 1.0, after the indexes and before similarity_boost --
            # its position in the ZUNIONSTORE weights (#759 M4).
            terms.append(
                RankTerm(
                    "co_occurrence",
                    1.0,
                    scores={str(k): float(v) for k, v in co_occurrence_boost.items()},
                )
            )
        if similarity_boost:
            # The temp ZSET of the Redis path, as a caller-supplied arm with
            # weight 1.0 (the weight is already in the scores), last -- the
            # position its key takes in the ZUNIONSTORE weights (#759 M2b).
            terms.append(
                RankTerm(
                    "similarity",
                    1.0,
                    scores={str(k): float(v) for k, v in similarity_boost.items()},
                )
            )
        if not terms:
            return []
        backend = get_backend(model_class)
        spec = model_class._meta.spec
        scored = backend.rank_composite(
            spec,
            terms,
            limit=limit,
            aggregate=cast(Any, aggregate),
            min_score=min_score,
            where=None,
            as_of=as_of,
            temperature=temperature,
            validity_field=self._validity_gate_field(model_class),
        )
        ids = [
            rid
            for rid, score in scored
            if post_filter is None or post_filter(rid.canonical, score)
        ]
        if not ids:
            return []
        rows = backend.load(spec, ids)
        instances = [
            hydrate_decoded_row(model_class, row) for row in rows if row is not None
        ]
        if not self._no_track:
            _fire_on_read(model_class, instances)
        return instances

    def composite_score(
        self,
        indexes: dict,
        limit: int = 10,
        aggregate: str = "SUM",
        min_score: float = None,
        post_filter: Optional[Callable[[str, float], bool]] = None,
        co_occurrence_boost: dict = None,
        similarity_boost: dict = None,
        temperature: float = 1.0,
        *,
        as_of: Optional[float] = None,
    ) -> list:
        """Return top-K instances ranked by a weighted composite of multiple indexes.

        Combines N sorted set indexes with configurable weights via Redis
        ZUNIONSTORE and returns model instances ranked by composite score.

        Each index name maps to a field on the model. Supported field types:
            - DecayingSortedField / CyclicDecayField: Materializes decay-computed
              scores into a temp ZSET via the existing Lua decay script.
            - SortedFieldMixin fields: Uses the sorted set directly.
            - WriteFilter priority: Resolves ``$WF:{Class}:priority`` directly.
            - ConfidenceField: Materializes confidence values from companion hash.
            - AccessTracker: Materializes access_count from meta hashes.

        Args:
            indexes: Mapping of field names to weights, e.g.
                ``{"relevance": 0.4, "confidence": 0.3}``. Weights are arbitrary
                positive floats; relative ratios matter, not absolute values.
            limit: Maximum results to return. Default 10.
            aggregate: Aggregation mode for ZUNIONSTORE: "SUM", "MIN", or "MAX".
                Default "SUM".
            min_score: Optional minimum composite score threshold. Results below
                this score are excluded. Note: ``min_score`` is applied to raw
                composite scores **before** temperature scaling, while
                ``post_filter`` receives temperature-scaled scores.
            post_filter: Optional callable ``(redis_key, score) -> bool``. Applied
                after ZREVRANGE but before hydration. Return True to keep.
            co_occurrence_boost: Optional dict ``{redis_key: weight}`` from
                ``CoOccurrenceField.propagate()``. Injected as an additional
                index in the composite.
            similarity_boost: Optional dict ``{redis_key: score}`` from
                ``semantic_search()``. Injected as an additional index
                in the composite, identical mechanism to co_occurrence_boost.
            temperature: Scales composite scores by dividing each score by this
                value. Low temperature (0.02-0.1) sharpens discrimination so top
                scores dominate. Default 1.0 preserves current behavior. High
                temperature (2.0+) flattens scores toward uniform. Must be > 0.
            as_of: Keyword-only. Epoch seconds at which validity membership is
                evaluated (issue #580); ``None`` means "now". Both the decay-arm
                pre-trim and the post-union validity mask read this same instant,
                so ``as_of`` genuinely reconstructs the past rather than merely
                narrowing the currently-valid set. Ignored for models that
                declare no ``ValidityField``, which is every model that has not
                opted in.

        Returns:
            List of model instances ranked by composite score (descending).

        Raises:
            QueryException: If indexes is empty, contains invalid field names,
                references fields without sorted set indexes, or temperature <= 0.

        Example:
            results = Memory.query.filter(agent_id="agent-1").composite_score(
                indexes={"relevance": 0.4, "confidence": 0.3, "access_score": 0.2},
                limit=10,
                temperature=0.1,  # sharp retrieval -- top result dominates
            )
        """
        import uuid

        from .encoding import decode_popoto_model_hashmap

        model_class = self._query.model_class

        # Park the as-of on the builder for the duration of this call so
        # _materialize_decay_field (reached via _resolve_index) and
        # _apply_validity_mask agree on the instant, without threading a
        # parameter through _resolve_index's field-type dispatch.
        self._validity_as_of = as_of

        # --- Validate inputs ---
        if not indexes:
            raise QueryException("composite_score() requires a non-empty indexes dict")

        if limit <= 0:
            return []

        aggregate = aggregate.upper()
        if aggregate not in ("SUM", "MIN", "MAX"):
            raise QueryException(
                f"aggregate must be 'SUM', 'MIN', or 'MAX' (got '{aggregate}')"
            )

        if temperature <= 0:
            raise QueryException(f"temperature must be > 0 (got {temperature})")

        if _decoded_backend(model_class):
            self._validity_as_of = None
            return self._composite_score_on_backend(
                model_class,
                indexes,
                limit,
                aggregate,
                min_score,
                post_filter,
                co_occurrence_boost,
                similarity_boost,
                temperature,
                as_of,
            )

        # --- Resolve each index to a Redis sorted set key ---
        resolved_keys = {}  # {redis_zset_key: weight}
        temp_keys = []  # keys to clean up after
        uid = uuid.uuid4().hex[:8]
        model_name = model_class.__name__

        for field_name, weight in indexes.items():
            resolved_key = self._resolve_index(
                model_class, field_name, weight, uid, temp_keys
            )
            if resolved_key:
                resolved_keys[resolved_key] = weight

        # --- Handle co_occurrence_boost ---
        if co_occurrence_boost:
            co_key = f"$CSQ:{model_name}:co_occurrence:{uid}"
            get_REDIS_DB().zadd(
                co_key,
                {str(k): float(v) for k, v in co_occurrence_boost.items()},
            )
            get_REDIS_DB().expire(co_key, 5)
            temp_keys.append(co_key)
            resolved_keys[co_key] = 1.0  # weight already in the scores

        # --- Handle similarity_boost ---
        if similarity_boost:
            sim_key = f"$CSQ:{model_name}:similarity:{uid}"
            get_REDIS_DB().zadd(
                sim_key,
                {str(k): float(v) for k, v in similarity_boost.items()},
            )
            get_REDIS_DB().expire(sim_key, 5)
            temp_keys.append(sim_key)
            resolved_keys[sim_key] = 1.0  # weight already in the scores

        if not resolved_keys:
            self._cleanup_temp_keys(temp_keys)
            return []

        # --- ZUNIONSTORE ---
        composite_key = f"$CSQ:{model_name}:{uid}"
        temp_keys.append(composite_key)

        try:
            get_REDIS_DB().zunionstore(
                composite_key,
                resolved_keys,
                aggregate=aggregate,
            )
            get_REDIS_DB().expire(composite_key, 5)

            # --- Validity mask (#580, plan D5b) ---
            # Must run BEFORE the top-K read: the decay-Lua gate only makes a
            # closed member *absent from the decay arm*, and under AGGREGATE SUM
            # an absent member scores 0 rather than being removed -- so it still
            # surfaces on whatever a ConfidenceField / co-occurrence /
            # similarity arm gives it. Skipping is not excluding; this is.
            # Subtracts only demonstrably-invalid members: a record with no
            # interval entry is unmanaged and stays visible (see the method).
            self._apply_validity_mask(
                composite_key, model_name, uid, temp_keys, as_of=as_of
            )

            # --- ZREVRANGE top-K ---
            if min_score is not None:
                raw_results = get_REDIS_DB().zrevrangebyscore(
                    composite_key,
                    "+inf",
                    str(min_score),
                    start=0,
                    num=limit,
                    withscores=True,
                )
            else:
                raw_results = get_REDIS_DB().zrevrange(
                    composite_key, 0, limit - 1, withscores=True
                )

            if not raw_results:
                return []

            # --- Temperature scaling ---
            if temperature != 1.0:
                raw_results = [
                    (member, score / temperature) for member, score in raw_results
                ]

            # --- Post-filter ---
            pks = []
            for member, score in raw_results:
                if isinstance(member, bytes):
                    member = member.decode()
                if post_filter is not None and not post_filter(member, score):
                    continue
                pks.append(member)

            if not pks:
                return []

            # --- Hydrate models ---
            pipe = get_REDIS_DB().pipeline()
            for key in pks:
                pipe.hgetall(key)
            hashes = pipe.execute()

            instances = []
            for key, data in zip(pks, hashes):
                if data:
                    instance = decode_popoto_model_hashmap(
                        model_class, data, source_redis_key=key
                    )
                    instances.append(instance)

            if not self._no_track:
                _fire_on_read(model_class, instances)

            return instances

        finally:
            self._cleanup_temp_keys(temp_keys)
            self._validity_as_of = None

    def semantic_search(
        self,
        query_text: str,
        indexes: dict = None,
        limit: int = 10,
        aggregate: str = "SUM",
        min_score: float = None,
        post_filter: Optional[Callable[[str, float], bool]] = None,
        co_occurrence_boost: dict = None,
        temperature: float = 1.0,
    ) -> list:
        """Return top-K instances ranked by semantic similarity combined with memory signals.

        Embeds the query text via the configured provider, computes cosine
        similarity against all stored embeddings, and injects similarity
        scores into composite_score() via the similarity_boost parameter.

        Args:
            query_text: The text to search for semantically.
            indexes: Optional mapping of field names to weights for
                composite scoring alongside similarity. If None, returns
                results ranked by similarity alone.
            limit: Maximum results to return. Default 10.
            aggregate: Aggregation mode for ZUNIONSTORE. Default "SUM".
            min_score: Optional minimum composite score threshold.
            post_filter: Optional callable (redis_key, score) -> bool.
            co_occurrence_boost: Optional {redis_key: weight} dict.
            temperature: Score scaling factor. Default 1.0.

        Returns:
            List of model instances ranked by combined score (descending).
            Returns empty list if query_text is empty, no provider is
            configured, or no embeddings exist.

        Example:
            results = Memory.query.semantic_search(
                "revenue trends",
                indexes={"relevance": 0.4, "confidence": 0.3},
                limit=10,
            )
        """
        if not query_text or not query_text.strip():
            return []

        model_class = self._query.model_class

        # Find the EmbeddingField on the model
        from ..fields.embedding_field import EmbeddingField

        embedding_field = None
        for fname, field in model_class._meta.fields.items():
            if isinstance(field, EmbeddingField):
                embedding_field = field
                break

        if embedding_field is None:
            raise QueryException(
                f"{model_class.__name__} has no EmbeddingField for semantic_search()"
            )

        provider = embedding_field.provider
        if provider is None:
            return []

        # Embed the query text
        try:
            query_vectors = provider.embed([query_text], input_type="query")
            if not query_vectors or not query_vectors[0]:
                return []
        except Exception as e:
            logger.error(f"semantic_search embedding failed: {e}")
            return []

        # Load cached embeddings for this model class
        try:
            import numpy as np
        except ImportError:
            raise QueryException(
                "numpy is required for semantic_search(). "
                "Install with: pip install popoto[embeddings]"
            )

        matrix, keys = EmbeddingField.load_embeddings(model_class)
        if matrix is None or len(keys) == 0:
            return []

        # Compute cosine similarity (matrix is pre-normalized)
        query_vec = np.array(query_vectors[0], dtype=np.float32)
        query_norm = np.linalg.norm(query_vec)
        if query_norm == 0:
            return []
        query_vec = query_vec / query_norm

        similarities = matrix @ query_vec  # dot product on unit vectors

        # Build similarity_boost dict: {redis_key: similarity_score}
        similarity_boost = {}
        for i, score in enumerate(similarities):
            if score > 0:  # Only include positive similarities
                similarity_boost[keys[i]] = float(score)

        if not similarity_boost:
            return []

        # If no additional indexes provided, use similarity-only mode
        if not indexes:
            # Direct similarity ranking without composite_score overhead
            return self._similarity_only_search(
                model_class, similarity_boost, limit, temperature, post_filter
            )

        # Delegate to composite_score with similarity_boost
        return self.composite_score(
            indexes=indexes,
            limit=limit,
            aggregate=aggregate,
            min_score=min_score,
            post_filter=post_filter,
            co_occurrence_boost=co_occurrence_boost,
            similarity_boost=similarity_boost,
            temperature=temperature,
        )

    def _similarity_only_search(
        self, model_class, similarity_boost, limit, temperature, post_filter
    ):
        """Rank and return instances using only similarity scores.

        Used when semantic_search() is called without additional indexes.
        Creates a temp ZSET from similarity scores and hydrates top-K.
        """
        import uuid
        from .encoding import decode_popoto_model_hashmap

        if _decoded_backend(model_class):
            # Postgres (#759 M2b): ZREVRANGE's order without the temp ZSET --
            # score descending, equal scores by member bytes descending.
            ranked = sorted(
                ((str(k), float(v)) for k, v in similarity_boost.items()),
                key=lambda kv: (kv[1], kv[0].encode()),
                reverse=True,
            )
            # ZREVRANGE 0 (limit - 1): a limit <= 0 counts from the end.
            ranked = ranked[:limit] if limit > 0 else ranked[: len(ranked) + limit]
            if temperature != 1.0:
                ranked = [(k, s / temperature) for k, s in ranked]
            if post_filter is not None:
                ranked = [(k, s) for k, s in ranked if post_filter(k, s)]
            return [
                inst
                for inst in _hydrate_keys(model_class, [k for k, _s in ranked])
                if inst is not None
            ]

        uid = uuid.uuid4().hex[:8]
        model_name = model_class.__name__
        sim_key = f"$CSQ:{model_name}:sim_only:{uid}"

        try:
            get_REDIS_DB().zadd(
                sim_key,
                {str(k): float(v) for k, v in similarity_boost.items()},
            )
            get_REDIS_DB().expire(sim_key, 5)

            raw_results = get_REDIS_DB().zrevrange(
                sim_key, 0, limit - 1, withscores=True
            )

            if not raw_results:
                return []

            # Temperature scaling
            if temperature != 1.0:
                raw_results = [
                    (member, score / temperature) for member, score in raw_results
                ]

            # Post-filter
            pks = []
            for member, score in raw_results:
                if isinstance(member, bytes):
                    member = member.decode()
                if post_filter is not None and not post_filter(member, score):
                    continue
                pks.append(member)

            if not pks:
                return []

            # Hydrate
            pipe = get_REDIS_DB().pipeline()
            for key in pks:
                pipe.hgetall(key)
            hashes = pipe.execute()

            instances = []
            for key, data in zip(pks, hashes):
                if data:
                    instance = decode_popoto_model_hashmap(
                        model_class, data, source_redis_key=key
                    )
                    instances.append(instance)

            return instances
        finally:
            get_REDIS_DB().delete(sim_key)

    def keyword_search(
        self,
        query_text: str,
        field: str = None,
        limit: int = 10,
    ) -> list:
        """Return instances ranked by BM25 keyword relevance.

        Delegates to BM25Field.search() and hydrates model instances.
        The BM25 score is attached to each instance as ``_bm25_score``.

        Args:
            query_text: The search query string.
            field: Name of the BM25Field to search. Optional when the model
                has exactly one BM25Field.
            limit: Maximum results to return. Default 10.

        Returns:
            List of model instances ranked by BM25 score (descending).

        Raises:
            QueryException: If the model has no BM25Field or field name
                is invalid.
        """
        from .encoding import decode_popoto_model_hashmap
        from ..fields.bm25_field import BM25Field

        model_class = self._query.model_class

        # Auto-detect BM25Field if not specified
        if field is None:
            bm25_fields = [
                name
                for name, f in model_class._meta.fields.items()
                if isinstance(f, BM25Field)
            ]
            if len(bm25_fields) == 1:
                field = bm25_fields[0]
            elif len(bm25_fields) == 0:
                raise QueryException(
                    f"'{model_class.__name__}' has no BM25Field for keyword_search()"
                )
            else:
                raise QueryException(
                    f"Multiple BM25Fields on '{model_class.__name__}': "
                    f"{bm25_fields}. Specify field= explicitly."
                )

        # Get raw scored results
        scored = BM25Field.search(model_class, field, query_text, limit=limit)
        if not scored:
            return []

        if _decoded_backend(model_class):
            # Postgres (#759 M2b): one SELECT … = ANY for the ranked keys.
            instances = [
                inst
                for inst in _hydrate_keys(model_class, [k for k, _s in scored])
                if inst is not None
            ]
            scores = dict(scored)
            for inst in instances:
                inst._bm25_score = scores[inst._redis_key]
            if not self._no_track:
                _fire_on_read(model_class, instances)
            return instances

        # Hydrate model instances
        pipe = get_REDIS_DB().pipeline()
        for key, _score in scored:
            pipe.hgetall(key)
        hashes = pipe.execute()

        instances = []
        for (key, score), data in zip(scored, hashes):
            if data:
                instance = decode_popoto_model_hashmap(
                    model_class, data, source_redis_key=key
                )
                instance._bm25_score = score
                instances.append(instance)

        if not self._no_track:
            _fire_on_read(model_class, instances)

        return instances

    def fuse(
        self,
        k: int = 60,
        limit: int = 10,
        post_filter: Optional[Callable] = None,
        weights: Optional[dict] = None,
        **ranked_lists,
    ) -> list:
        """Reciprocal Rank Fusion across heterogeneous ranked lists.

        Combines multiple ranked lists from different retrieval signals
        (keyword search, semantic search, graph propagation, etc.) using
        the RRF formula: ``score(d) = sum(w_i / (k + rank_i(d)))``

        Each ranked list is a sequence of ``(redis_key, score)`` tuples.
        The scores are used only for ordering within each list -- RRF uses
        ranks, not raw scores.

        Args:
            k: RRF constant (default 60). Higher values reduce the influence
                of high-ranking items. Standard value from Cormack et al.
            limit: Maximum results to return. Default 10.
            post_filter: Optional ``(redis_key, rrf_score) -> bool`` callback.
                Return True to keep the result.
            weights: Optional ``{list_name: multiplier}`` mapping applying a
                per-list weight to the RRF sum. Lists not present in the
                mapping default to a weight of ``1.0``. ``None`` (the
                default) is byte-for-byte equivalent to unweighted RRF --
                fully backward compatible. Must be passed as an explicit
                keyword argument (never inside ``**ranked_lists``).
            **ranked_lists: Named ranked lists. Each value is a list of
                ``(redis_key, score)`` tuples sorted by score descending.

        Scope (#576): the ranked lists are supplied by the caller and carry no
        scope of their own -- ``BM25Field.search()`` and graph propagation both
        return every matching key in the database. So this builder's own
        keyword filters are applied to the fused set, before the top-K slice,
        which means ``Model.query.filter(agent_id=...).fuse(...)`` is scoped as
        it reads and the ``limit`` still backfills with in-scope candidates.
        Filters on unindexed plain ``Field``s are honored too, at the cost of
        hydrating the surviving candidates to evaluate them.

        Returns:
            List of model instances ranked by RRF score (descending).

        Raises:
            QueryException: If no ranked lists are provided, or if the builder
                carries Q-object filters. Q objects cannot be resolved to a key
                set here, and fusing an unscoped set under a query that reads
                as filtered is the leak this scoping exists to prevent, so
                fuse() refuses rather than silently widening. Use keyword
                filters or a ``post_filter`` callback instead.

        Example:
            results = Memory.query.fuse(
                keyword=BM25Field.search(Memory, "content", "redis", limit=50),
                semantic=[(key, sim) for key, sim in similarity_results],
                weights={"keyword": 1.0, "semantic": 0.4},
                k=60,
                limit=10,
            )
        """
        from .encoding import decode_popoto_model_hashmap

        model_class = self._query.model_class

        if not ranked_lists:
            raise QueryException(
                "fuse() requires at least one ranked list as a keyword argument"
            )

        # Compute RRF scores
        rrf_scores = {}  # doc_key -> accumulated RRF score

        for list_name, ranked_list in ranked_lists.items():
            if not ranked_list:
                continue
            list_weight = 1.0 if weights is None else weights.get(list_name, 1.0)
            for rank_idx, (doc_key, _score) in enumerate(ranked_list):
                # A protocol RecordId fuses as its canonical key (#759 M2b).
                doc_key = (
                    doc_key.canonical if isinstance(doc_key, RecordId) else str(doc_key)
                )
                rrf_scores[doc_key] = rrf_scores.get(doc_key, 0.0) + (
                    list_weight * (1.0 / (k + rank_idx + 1))
                )

        if not rrf_scores:
            return []

        # Sort by RRF score descending
        sorted_results = sorted(rrf_scores.items(), key=lambda x: x[1], reverse=True)

        # Apply this builder's own filters (#576). The ranked lists are supplied
        # by the caller and carry no scope of their own -- BM25Field.search() and
        # graph propagation both return every matching key in the database. So
        # `Model.query.filter(agent_id=...).fuse(...)` read as scoped while
        # fusing across every agent's records, leaking one agent's memories into
        # another's retrieval. Filtering happens BEFORE the top-K slice so the
        # limit backfills with the next-best in-scope candidates instead of
        # returning short.
        # Instances already decoded by the client-side filter pass below, reused
        # by hydration so a plain-field filter costs one HGETALL per candidate.
        prefetched: dict[str, Any] = {}
        if self._filters or self._q_objects:
            if self._q_objects:
                # filter_for_keys_set() resolves kwargs only. Rather than fuse an
                # unfiltered set under a query that reads as filtered, refuse.
                raise QueryException(
                    "fuse() cannot honor Q-object filters; the ranked lists are "
                    "unscoped and would fuse across the whole keyspace. Use "
                    "keyword filters, or pass a post_filter callback."
                )
        if self._filters and _decoded_backend(model_class):
            # Postgres (#759 M2b): the builder's filters -- plain fields
            # included -- compile to one WHERE, and the keys it matches scope
            # the fused set before the top-K slice, as below for Redis.
            plan = plan_from_call(
                QueryCall(query=self._query, kind="filter", kwargs=self._filters)
            )
            rows = get_backend(model_class).select(
                model_class._meta.spec, QueryPlan(where=plan.where, project=())
            )
            in_scope_keys = {row["_id"].canonical for row in rows}
            sorted_results = [
                (key, score) for key, score in sorted_results if key in in_scope_keys
            ]
            if not sorted_results:
                return []
        elif self._filters:
            # filter_for_keys_set() returns bytes; the ranked lists carry str.
            allowed_keys = normalize_redis_keys(
                self._query.filter_for_keys_set(**self._filters)
            )
            sorted_results = [
                (key, score) for key, score in sorted_results if key in allowed_keys
            ]
            # A filter on a plain (unindexed) Field has no index to resolve, so
            # filter_for_keys_set() stashes it in _pending_client_filters and
            # hands back the whole keyspace -- making the intersection above a
            # no-op and reopening the exact cross-scope leak (#576) for that
            # filter class. Every other read path applies the stash client-side;
            # do the same here, before the top-K slice so the limit still
            # backfills with in-scope candidates.
            client_filters = getattr(self._query, "_pending_client_filters", None) or {}
            if client_filters and sorted_results:
                pipe = get_REDIS_DB().pipeline()
                for key, _score in sorted_results:
                    pipe.hgetall(key)
                in_scope = []
                for (key, score), data in zip(sorted_results, pipe.execute()):
                    if not data:
                        continue
                    instance = decode_popoto_model_hashmap(
                        model_class, data, source_redis_key=key
                    )
                    if all(
                        getattr(instance, fname, None) == expected
                        for fname, expected in client_filters.items()
                    ):
                        prefetched[key] = instance
                        in_scope.append((key, score))
                sorted_results = in_scope
            if not sorted_results:
                return []

        # Apply post_filter
        if post_filter is not None:
            sorted_results = [
                (key, score) for key, score in sorted_results if post_filter(key, score)
            ]

        # Take top-K
        sorted_results = sorted_results[:limit]

        if not sorted_results:
            return []

        # Hydrate model instances
        missing = [(key, s) for key, s in sorted_results if key not in prefetched]
        if missing and _decoded_backend(model_class):
            keys = [key for key, _s in missing]
            for key, inst in zip(keys, _hydrate_keys(model_class, keys)):
                if inst is not None:
                    prefetched[key] = inst
        elif missing:
            pipe = get_REDIS_DB().pipeline()
            for key, _score in missing:
                pipe.hgetall(key)
            for (key, _score), data in zip(missing, pipe.execute()):
                if data:
                    prefetched[key] = decode_popoto_model_hashmap(
                        model_class, data, source_redis_key=key
                    )

        instances = []
        for key, score in sorted_results:
            hydrated = prefetched.get(key)
            if hydrated is not None:
                hydrated._rrf_score = score
                instances.append(hydrated)

        if not self._no_track:
            _fire_on_read(model_class, instances)

        return instances

    def _get_vector_scores(self, query_text: str, limit: int = 10) -> list:
        """Return (redis_key, cosine_similarity) tuples for hybrid RRF fusion.

        Mirrors the internals of semantic_search() but returns raw scored
        pairs instead of hydrated model instances. Used by
        ContextAssembler._pull_path_hybrid() to supply the vector signal to
        fuse().

        Returns:
            list[(redis_key, float)] sorted by similarity score descending.
            Empty list if:
            - ``query_text`` is empty or whitespace
            - no EmbeddingField found on the model
            - embedding provider is not configured
            - no stored embeddings exist for this model class
            - embedding call raises an exception (logs warning)
        """
        if not query_text or not query_text.strip():
            return []

        model_class = self._query.model_class

        from ..fields.embedding_field import EmbeddingField

        embedding_field = None
        for fname, field in model_class._meta.fields.items():
            if isinstance(field, EmbeddingField):
                embedding_field = field
                break

        if embedding_field is None:
            return []

        provider = embedding_field.provider
        if provider is None:
            return []

        try:
            query_vectors = provider.embed([query_text], input_type="query")
            if not query_vectors or not query_vectors[0]:
                return []
        except Exception as e:
            logger.warning("_get_vector_scores embedding failed: %s", e)
            return []

        if _decoded_backend(model_class):
            # Postgres (#759 M2b): the vector arm runs in SQL -- exact, or HNSW
            # with the recall guard past Defaults.PG_VECTOR_EXACT_MAX --
            # rather than loading every vector into numpy.
            scored = get_backend(model_class).vector_search(
                model_class._meta.spec,
                embedding_field.name,  # type: ignore[attr-defined]
                query_vectors[0],
                limit=limit,
            )
            return [(rid.canonical, score) for rid, score in scored]

        try:
            import numpy as np
        except ImportError:
            logger.warning(
                "_get_vector_scores: numpy not available; skipping vector signal"
            )
            return []

        matrix, keys = EmbeddingField.load_embeddings(model_class)
        if matrix is None or len(keys) == 0:
            return []

        query_vec = np.array(query_vectors[0], dtype=np.float32)
        query_norm = np.linalg.norm(query_vec)
        if query_norm == 0:
            return []
        query_vec = query_vec / query_norm

        similarities = matrix @ query_vec

        # Build sorted (redis_key, score) pairs, positive similarities only
        scored_pairs = [
            (keys[i], float(similarities[i]))
            for i in range(len(keys))
            if similarities[i] > 0
        ]
        scored_pairs.sort(key=lambda x: x[1], reverse=True)
        return scored_pairs[:limit]

    def _resolve_index(self, model_class, field_name, weight, uid, temp_keys):
        """Resolve a field name to a Redis sorted set key for composite scoring.

        Handles different field types by either returning existing ZSET keys
        directly or materializing data into temporary ZSETs.

        Args:
            model_class: The Model class.
            field_name: Name of the field or special index.
            weight: The weight for this index (used for naming temp keys).
            uid: Unique identifier for temp key namespacing.
            temp_keys: List to append any created temp keys to.

        Returns:
            str: Redis key of the sorted set to use, or None if unresolvable.

        Raises:
            QueryException: If field_name is invalid or unsupported.
        """
        from ..fields.access_tracker import AccessTrackerMixin
        from ..fields.confidence_field import ConfidenceField
        from ..fields.decaying_sorted_field import DecayingSortedField
        from ..fields.sorted_field_mixin import SortedFieldMixin
        from ..fields.write_filter import WriteFilterMixin

        model_name = model_class.__name__

        # --- Special case: "priority" for WriteFilter ---
        if field_name == "priority":
            if not issubclass(model_class, WriteFilterMixin):
                raise QueryException(
                    f"'{model_name}' does not use WriteFilterMixin; "
                    f"cannot resolve 'priority' index"
                )
            return f"$WF:{model_name}:priority"

        # --- Special case: "access_count" / "access_score" for AccessTracker ---
        if field_name in ("access_count", "access_score"):
            if not issubclass(model_class, AccessTrackerMixin):
                raise QueryException(
                    f"'{model_name}' does not use AccessTrackerMixin; "
                    f"cannot resolve '{field_name}' index"
                )
            return self._materialize_access_tracker(model_class, uid, temp_keys)

        # --- Look up the field on the model ---
        if field_name not in model_class._meta.fields:
            raise QueryException(
                f"'{model_name}' has no field '{field_name}'. "
                f"Valid fields: {list(model_class._meta.fields.keys())}"
            )

        field = model_class._meta.fields[field_name]

        # --- DecayingSortedField: materialize decay scores ---
        if isinstance(field, DecayingSortedField):
            return self._materialize_decay_field(
                model_class, field, field_name, uid, temp_keys
            )

        # --- ConfidenceField: materialize from companion hash ---
        if isinstance(field, ConfidenceField):
            return self._materialize_confidence_field(
                model_class, field, field_name, uid, temp_keys
            )

        # --- SortedFieldMixin: use existing sorted set directly ---
        if isinstance(field, SortedFieldMixin):
            try:
                partition_values = [
                    canonical_key_str(self._filters[pf]) for pf in field.partition_by
                ]
            except KeyError:
                missing = [pf for pf in field.partition_by if pf not in self._filters]
                raise QueryException(
                    f"composite_score() on '{field_name}' requires "
                    f"partition filter(s): {', '.join(missing)}"
                )
            sortedset_db_key = field.__class__.get_sortedset_db_key(
                model_class, field_name, *partition_values
            )
            return sortedset_db_key.redis_key

        # --- Unsupported field type ---
        raise QueryException(
            f"Field '{field_name}' ({type(field).__name__}) does not have "
            f"a sorted set index and cannot be used in composite_score()"
        )

    def _materialize_decay_field(self, model_class, field, field_name, uid, temp_keys):
        """Materialize a DecayingSortedField's decay-computed scores into a temp ZSET.

        Uses the existing Lua decay script to compute scores, then writes
        them to a temporary sorted set.

        Args:
            model_class: The Model class.
            field: The DecayingSortedField instance.
            field_name: Name of the field.
            uid: Unique identifier for temp key.
            temp_keys: List to append temp key to.

        Returns:
            str: Redis key of the temp sorted set.
        """
        import time

        model_name = model_class.__name__

        try:
            partition_values = [
                canonical_key_str(self._filters[pf]) for pf in field.partition_by
            ]
        except KeyError:
            missing = [pf for pf in field.partition_by if pf not in self._filters]
            raise QueryException(
                f"composite_score() on '{field_name}' requires "
                f"partition filter(s): {', '.join(missing)}"
            )

        sortedset_db_key = field.__class__.get_sortedset_db_key(
            model_class, field_name, *partition_values
        )

        now = time.time()

        # Confidence-modulated decay (#491) — same resolution as top_by_decay,
        # so composite_score and top_by_decay never disagree on a score.
        from ..fields.decaying_sorted_field import (
            confidence_modulation_args,
            validity_gate_args,
        )

        conf_hash_key, conf_s, conf_c0 = confidence_modulation_args(
            model_class, field, field_name, filters=self._filters
        )

        # Validity gating (#580, plan D5). Here the gate is a *pre-trim*, not the
        # membership guarantee: the decay arm's contribution is what gets
        # dropped, and ZUNIONSTORE/SUM would still surface a closed member that
        # another arm scores. `_apply_validity_mask` (plan D5b) is what actually
        # excludes it after the union. Both layers must read the SAME as-of --
        # composite_score parks it on self._validity_as_of for the duration of
        # the call rather than threading it through _resolve_index's signature.
        gate_invalid_key, gate_valid_key, gate_as_of = validity_gate_args(
            model_class, as_of=self._validity_as_of
        )

        # Get all decay scores via the field's own script dispatch (#648, #662).
        # See the KEYS-layout note in top_by_decay: the field owns the array so
        # this call site cannot mix the two incompatible layouts. `validity` is
        # ignored by the cyclic override, exactly as it is there.
        #
        # n=999999 is the pre-existing "get all members" sentinel, kept verbatim.
        # Passing n=None instead would make rank_decayed issue a ZCARD first and
        # short-circuit an empty ZSET, which is a different wire sequence.
        result = field.rank_decayed(
            sortedset_db_key.redis_key,
            now=now,
            n=999999,
            confidence=(conf_hash_key, conf_s, conf_c0),
            validity=(gate_invalid_key, gate_valid_key, gate_as_of),
        )

        temp_key = f"$CSQ:{model_name}:decay:{field_name}:{uid}"
        temp_keys.append(temp_key)

        if result:
            # Parse [key1, score1, key2, score2, ...] and write to temp ZSET
            zadd_mapping = {}
            for i in range(0, len(result), 2):
                member = result[i]
                if isinstance(member, bytes):
                    member = member.decode()
                score = float(result[i + 1])
                zadd_mapping[member] = score

            if zadd_mapping:
                get_REDIS_DB().zadd(temp_key, zadd_mapping)
                get_REDIS_DB().expire(temp_key, 5)

        return temp_key

    def _materialize_confidence_field(
        self, model_class, field, field_name, uid, temp_keys
    ):
        """Materialize a ConfidenceField's confidence values into a temp ZSET.

        Reads the companion hash and extracts confidence values for each member.
        When the field has partition_by and the query includes partition field
        values, reads only the partition-scoped hash. When partition fields are
        missing from a partitioned query, raises QueryException.

        Args:
            model_class: The Model class.
            field: The ConfidenceField instance.
            field_name: Name of the field.
            uid: Unique identifier for temp key.
            temp_keys: List to append temp key to.

        Returns:
            str: Redis key of the temp sorted set.

        Raises:
            QueryException: If a partitioned field is queried without providing
                values for all partition fields.
        """
        import msgpack

        model_name = model_class.__name__

        # Build companion hash key — partition-aware
        if field.partition_by:
            # Extract partition values from query filters
            partition_values = {}
            for pf in field.partition_by:
                if pf not in self._filters:
                    missing = [p for p in field.partition_by if p not in self._filters]
                    raise QueryException(
                        f"ConfidenceField '{field_name}' is partitioned by "
                        f"{', '.join(field.partition_by)}. "
                        f"Query must include filter(s) for: {', '.join(missing)}"
                    )
                partition_values[pf] = self._filters[pf]
            data_hash_key = field.get_data_hash_key_from_values(
                model_class, field_name, **partition_values
            )
        else:
            # Unpartitioned: single global hash
            data_hash_key = field.get_data_hash_key_from_values(model_class, field_name)

        # Read all entries from companion hash
        all_data = get_REDIS_DB().hgetall(data_hash_key)

        temp_key = f"$CSQ:{model_name}:confidence:{field_name}:{uid}"
        temp_keys.append(temp_key)

        if all_data:
            zadd_mapping = {}
            for member_key, raw_value in all_data.items():
                if isinstance(member_key, bytes):
                    member_key = member_key.decode()
                try:
                    data = msgpack.unpackb(raw_value, raw=False)
                    confidence = data.get("confidence", field.initial_confidence)
                except Exception:
                    logger.warning(
                        "Failed to unpack confidence data for %s", member_key
                    )
                    confidence = field.initial_confidence
                zadd_mapping[member_key] = float(confidence)

            if zadd_mapping:
                get_REDIS_DB().zadd(temp_key, zadd_mapping)
                get_REDIS_DB().expire(temp_key, 5)

        return temp_key

    def _materialize_access_tracker(self, model_class, uid, temp_keys):
        """Materialize AccessTracker access_count values into a temp ZSET.

        Iterates over all model instances and reads access_count from each
        instance's meta hash.

        .. note::
            This method uses ``SMEMBERS`` on the class set to discover all
            instances.  For models with very large instance counts (100K+),
            this scan can be expensive.  Consider using ``post_filter`` or
            partitioned queries to narrow the result set when working at
            that scale.

        Args:
            model_class: The Model class.
            uid: Unique identifier for temp key.
            temp_keys: List to append temp key to.

        Returns:
            str: Redis key of the temp sorted set.
        """
        model_name = model_class.__name__
        temp_key = f"$CSQ:{model_name}:access:{uid}"
        temp_keys.append(temp_key)

        # Get all instance keys
        all_keys = get_REDIS_DB().smembers(model_class._meta.db_class_set_key.redis_key)

        if all_keys:
            zadd_mapping = {}
            pipe = get_REDIS_DB().pipeline()
            decoded_keys = []
            for key in all_keys:
                if isinstance(key, bytes):
                    key = key.decode()
                decoded_keys.append(key)
                meta_key = f"$AT:{model_name}:meta:{key}"
                pipe.hget(meta_key, "access_count")

            results = pipe.execute()

            for key, count_raw in zip(decoded_keys, results):
                count = int(count_raw) if count_raw else 0
                if count > 0:
                    zadd_mapping[key] = float(count)

            if zadd_mapping:
                get_REDIS_DB().zadd(temp_key, zadd_mapping)
                get_REDIS_DB().expire(temp_key, 5)

        return temp_key

    def _apply_validity_mask(
        self,
        composite_key: str,
        model_name: str,
        uid: str,
        temp_keys: list[str],
        as_of: Optional[float] = None,
    ) -> None:
        """Remove *demonstrably invalid* members from a composite result (D5b).

        This is layer 2 of validity gating, and the only layer that enforces
        *membership* on the ``composite_score`` path. The decay-Lua gate (layer
        1) merely leaves a closed member out of the decay arm; ``ZUNIONSTORE
        ... AGGREGATE SUM`` then reads that absence as a 0 contribution, not as
        an exclusion, so the member still surfaces on the strength of any other
        weighted arm (a ``ConfidenceField`` index, ``co_occurrence_boost``,
        ``similarity_boost``). Subtracting an exclusion set removes it.

        THIS IS A SET DIFFERENCE, NOT AN INTERSECTION -- do not "simplify" it
        back to a ``ZINTERSTORE`` against a valid-member mask. The rule is
        *exclusion*, matching ``DECAY_SCORE_LUA``'s gate exactly: a member is
        dropped only when it is provably closed or provably not-yet-started. A
        record with **no entry in either interval ZSET** is an *unmanaged*
        record and stays fully retrievable. An intersect-with-whitelist mask
        would instead delete every such record -- i.e. every row that predates
        the day a ``ValidityField`` was added to an existing model, none of
        which has an interval until it is next saved. That is a silent
        data-visibility regression, not a stricter gate.

        Four core commands, no Lua and no Redis modules, so this is Valkey-safe:

        - ``ZRANGESTORE m_closed invalid_at -inf t  BYSCORE`` -> closed at ``t``
        - ``ZRANGESTORE m_future valid_from (t  +inf BYSCORE`` -> not yet started
        - ``ZUNIONSTORE m_excl 2 m_closed m_future WEIGHTS 0 0`` -> the excluded
        - ``ZDIFFSTORE composite_key 2 composite_key m_excl``

        ``ZDIFFSTORE`` keeps the left-hand scores, so composite scores pass
        through unchanged and only membership is affected. Both it and
        ``ZRANGESTORE`` require Redis >= 6.2 / Valkey — the same floor
        ``bm25_field.py`` already asserts for ``ZMSCORE``, so this adds no new
        compatibility surface.

        No-op (leaving the composite byte-identical to pre-#580) when the kill
        switch is off or the model declares no ``ValidityField``.

        Args:
            composite_key: The post-``ZUNIONSTORE`` key, filtered in place.
            model_name: Model class name, for the ``$CSQ:`` temp-key namespace.
            uid: The per-query unique suffix shared by every temp key.
            temp_keys: The caller's cleanup list; all three temps are appended.
            as_of: Epoch seconds to evaluate membership at. ``None`` = now.
        """
        from ..fields.decaying_sorted_field import validity_gate_args

        model_class = self._query.model_class
        invalid_at_key, valid_from_key, as_of_repr = validity_gate_args(
            model_class, as_of=as_of
        )
        if not invalid_at_key or not valid_from_key:
            return

        t = float(as_of_repr)
        closed_key = f"$CSQ:{model_name}:validclosed:{uid}"
        future_key = f"$CSQ:{model_name}:validfuture:{uid}"
        excluded_key = f"$CSQ:{model_name}:validexcl:{uid}"
        temp_keys.extend([closed_key, future_key, excluded_key])

        # invalid_at <= t -- already closed at t. Inclusive upper bound: a record
        # closed exactly at t is closed at t. The +inf open sentinel can never
        # fall in this range, so open records are never collected here.
        #
        # The per-argument ignores below are load-bearing: redis-py annotates
        # zrangestore's start/end as `int`, which is only correct for the
        # default index-range form. Under BYSCORE they are score bounds and must
        # be str/float -- "(", "-inf" and "+inf" have no int spelling -- so the
        # upstream annotation is simply too narrow.
        get_REDIS_DB().zrangestore(
            closed_key,
            invalid_at_key,
            "-inf",  # type: ignore[arg-type]
            t,  # type: ignore[arg-type]
            byscore=True,
        )
        # valid_from > t -- not yet started at t (exclusive lower bound).
        get_REDIS_DB().zrangestore(
            future_key,
            valid_from_key,
            f"({t}",  # type: ignore[arg-type]
            "+inf",  # type: ignore[arg-type]
            byscore=True,
        )
        get_REDIS_DB().expire(closed_key, 5)
        get_REDIS_DB().expire(future_key, 5)

        # Union, not intersect: a member is excluded if it fails EITHER end of
        # the interval test. Weights are 0 only for tidiness -- ZDIFFSTORE
        # ignores the right-hand scores entirely.
        get_REDIS_DB().zunionstore(excluded_key, {closed_key: 0, future_key: 0})
        get_REDIS_DB().expire(excluded_key, 5)

        # Set difference. Members with no interval entry appear in neither
        # exclusion set, so they survive -- see the docstring for why that is
        # the required behavior and not an oversight.
        get_REDIS_DB().zdiffstore(composite_key, [composite_key, excluded_key])
        get_REDIS_DB().expire(composite_key, 5)

    @staticmethod
    def _cleanup_temp_keys(temp_keys):
        """Delete temporary Redis keys created during composite scoring.

        Args:
            temp_keys: List of Redis key strings to delete.
        """
        if temp_keys:
            get_REDIS_DB().delete(*temp_keys)

    def all(self) -> list:
        """Execute the query and return all matching results.

        Combines all accumulated filters, ordering, and limits into a single
        query execution. When computed_sort() is set, it takes precedence over
        order_by() and applies after fetch but before limit.

        Returns:
            List of Model instances, or list of dicts if values() was called.
        """
        return self._execute(no_track=self._no_track)

    def _execute(
        self, *, apply_limit: bool = True, no_track: bool = False
    ) -> "list[Any]":
        """Execute the accumulated filters, ordering, and limit.

        This is the shared execution seam behind `all()` and the `Q`-object
        branch of `count()`. `all()` calls it with the builder's limit applied
        (`apply_limit=True`, the default) so it returns a bounded page.
        `count()` calls it with `apply_limit=False` so it returns the full
        matching population regardless of any `limit()` on the builder — a
        limit bounds the rows a caller receives, it must never bound a tally.

        Args:
            apply_limit: When True (default), bound the results to
                `self._limit_value` as `all()` does. When False (used by
                `count()`), no limit is applied and the full match set is
                returned/hydrated.
            no_track: Forwarded to `Query._execute_filter` as `_no_track`.
                `all()` passes the builder's own `self._no_track` here, so
                read tracking behaves exactly as before for every ORM read.
                `count()` passes `no_track=True` unconditionally: a tally is
                not a read and must record no accesses. Without this, an
                unbounded `Q` + `limit` count would fire a population-scale
                `RPUSH`+`EXPIRE` write per instance via `_fire_on_read`
                instead of the bounded page's worth.

        Returns:
            List of Model instances, or list of dicts if values() was called.
        """
        kwargs = self._filters.copy()

        if self._computed_sort_fn is not None:
            # When computed_sort is active:
            # 1. Remove order_by (computed_sort takes precedence)
            # 2. Remove limit (we need all results to sort, then slice)
            if self._order_by_value is not None:
                logger.warning(
                    "Both computed_sort() and order_by() are set; "
                    "computed_sort() takes precedence, order_by() is ignored."
                )
            if self._values_tuple is not None:
                kwargs["values"] = self._values_tuple
            results = self._query._execute_filter(
                q_objects=self._q_objects, _no_track=no_track, **kwargs
            )
            # Apply computed sort (O(N log N) on full result set)
            results = sorted(
                results,
                key=self._computed_sort_fn,
                reverse=self._computed_sort_reverse,
            )
            # Apply limit after sorting
            if apply_limit and self._limit_value is not None:
                results = results[: self._limit_value]
            return results

        # Standard path: no computed_sort
        if apply_limit and self._limit_value is not None:
            kwargs["limit"] = self._limit_value
        if self._order_by_value is not None:
            kwargs["order_by"] = self._order_by_value
        if self._values_tuple is not None:
            kwargs["values"] = self._values_tuple
        return self._query._execute_filter(
            q_objects=self._q_objects, _no_track=no_track, **kwargs
        )

    def count(self) -> int:
        """Count matching results without loading objects.

        Invariant: a `limit()` on the builder bounds the rows returned by
        `all()`; it never bounds the tally returned by `count()`. This holds
        on both branches below. The plain-field branch delegates to
        `Query.count(**self._filters)`, which never receives `limit` at all,
        so it complies implicitly. The `Q`-object branch must comply
        explicitly: it calls the shared `_execute()` seam with
        `apply_limit=False` so the full match set is counted, and with
        `no_track=True` because a tally is not a read and must not trigger
        read-tracking writes for the (potentially whole-population) rows it
        hydrates to count them.

        Returns:
            Integer count of matching instances
        """
        # For Q objects, we need to execute the full query and count
        if self._q_objects:
            return len(self._execute(apply_limit=False, no_track=True))
        return self._query.count(**self._filters)

    def first(self) -> "Model":
        """Return the first matching result, or None if no matches.

        Returns:
            First Model instance or None
        """
        results = self.limit(1).all()
        return results[0] if results else None

    def last(self) -> "Model":
        """Return the last matching result, or None if no matches.

        Note: For efficient access to the last item in sorted order, use
        order_by("-field").first() instead. This method fetches all results.

        Returns:
            Last Model instance or None
        """
        results = self.all()
        return results[-1] if results else None

    def _invalidate_iter_result(self) -> None:
        """Drop the one-shot iteration result.

        Called by every method that changes what the query would return, so a
        mutated builder can never hand a stale hydration to `__len__`.
        """
        self._iter_result = None

    # List-like behavior for backward compatibility
    def __iter__(self):
        """Iterate over query results (executes query).

        The result is also parked in `self._iter_result` for `__len__` to
        consume once. `list(builder)`, `tuple(builder)`, `sorted(builder)` and
        `[*builder]` all call `__iter__` and then ask the *iterable* for a
        length hint, which lands on `__len__`. Before #632 that second call ran
        the whole pipeline again, so a single materialization issued two
        HGETALLs per row -- a flat 2x on every read path in every consumer.

        The hand-off is deliberately one-directional and single-use. `__iter__`
        always executes, so re-iterating a builder still re-queries and still
        sees fresh data. `__len__` serves the parked result only while the
        iterator returned here has yielded nothing: that is the exact shape of
        the materialization protocol (get the iterator, ask for the length,
        then consume). A `for` loop or generator that consumed the iterator
        leaves a bare `len()` afterwards to re-execute, so a builder never
        answers a length from rows it already handed out.
        """
        iterator = _HydrationIterator(self.all())
        self._iter_result = iterator
        return iterator

    def __len__(self):
        """Return the number of results (executes query).

        Consumes the one-shot result parked by an immediately preceding
        `__iter__` when there is one -- this is the length-hint half of
        `list(builder)`, and answering it from the hydration that call just
        performed is what makes the pair cost one pass instead of two. With no
        parked result (a bare `len(builder)`), or a parked iterator that has
        already been advanced (a `len()` some time after a `for` loop), the
        query executes normally.
        """
        parked = self._iter_result
        if parked is not None:
            self._iter_result = None
            if not parked.advanced:
                return len(parked.results)
        return len(self.all())

    def __getitem__(self, index):
        """Access results by index (executes query)."""
        return self.all()[index]

    def __bool__(self):
        """Check if any results exist (executes query)."""
        return len(self.all()) > 0

    def __eq__(self, other):
        """Compare with another object (executes query for comparison).

        Supports comparison with lists and other QueryBuilders for backward
        compatibility with code like: `assert Model.query.filter(...) == []`
        """
        if isinstance(other, list):
            return self.all() == other
        if isinstance(other, QueryBuilder):
            return self.all() == other.all()
        return NotImplemented

    def __contains__(self, item):
        """Check if item is in query results (executes query)."""
        return item in self.all()

    def __repr__(self):
        return f"<QueryBuilder for {self._query.model_class.__name__} filters={self._filters}>"


class Query:
    """Query interface for a Popoto Model.

    Accessed via ``Model.query``. Provides ``get``, ``filter``, ``all``,
    ``count``, and ``keys`` methods, plus async variants of each.

    Every Model class automatically receives a Query instance as both `Model.query`
    and `Model.objects` (for Django compatibility). This class coordinates filtering,
    retrieval, and result preparation across different field types.

    Architecture:
    ------------
    Query acts as an orchestrator rather than implementing filter logic directly.
    Each field type knows how to filter itself via its `filter_query()` class method.
    Query's job is to:

    1. Route filter parameters to the appropriate fields
    2. Combine results from multiple field filters via set intersection
    3. Batch-load matching objects using Redis pipelines
    4. Apply post-query sorting and limiting

    This delegation pattern allows new field types to add query capabilities
    without modifying the Query class.

    Chainable Query API:
    -------------------
    In addition to the original kwargs-based API, Query now supports a fluent
    chainable interface via QueryBuilder:

        # Original API (still fully supported)
        results = Model.query.filter(status="active", limit=10, order_by="name")

        # Chainable API
        results = Model.query.filter(status="active").order_by("name").limit(10).all()

        # Chain multiple filters
        results = Model.query.filter(status="active").filter(type="premium").all()

    The filter() method returns a QueryBuilder when no limit/order_by/values kwargs
    are provided, enabling chaining. The QueryBuilder is also iterable for backward
    compatibility with code that iterates over filter() results directly.

    Attributes:
        model_class: The Model subclass this Query operates on
        options: The ModelOptions metadata for the model (fields, key names, etc.)

    Example:
        class Product(Model):
            sku = KeyField(type=str)
            price = SortedField(type=float)
            category = KeyField(type=str)

        # Query is automatically available
        cheap_electronics = Product.query.filter(
            category="electronics",
            price__lte=50.0,
            order_by="price",
            limit=10
        )
    """

    model_class: "Model"
    options: "ModelOptions"
    # Back-compat mirror of the per-call geo carrier; see _PerThreadAttr note
    # below and _filter_for_keys_set_with_state for where they are written.
    _geo_distances: "dict[Any, float]"
    _geo_distance_unit: "Optional[str]"

    # Sorted-range bound bookkeeping, reset per query by filter_for_keys_set.
    #
    # One Query instance is shared by every thread that queries a model class
    # (models/base.py), and filter_for_keys_set resets these mid-flight with
    # blocking Redis calls in between, so plain instance attributes let one
    # thread hydrate another thread's key list -- a cross-partition read (#600).
    # _PerThreadAttr keeps the reads and writes each call already performs, but
    # gives every thread its own cell. See _PerThreadAttr for the lifetime and
    # memory bound.
    _sorted_field_order: "_PerThreadAttr[Optional[list[Any]]]" = _PerThreadAttr(
        "_sorted_field_order", lambda: None
    )
    _sorted_field_name: "_PerThreadAttr[Optional[str]]" = _PerThreadAttr(
        "_sorted_field_name", lambda: None
    )
    _pending_client_filters: "_PerThreadAttr[dict[str, Any]]" = _PerThreadAttr(
        "_pending_client_filters", dict
    )
    _pushdown_limit: "_PerThreadAttr[Optional[int]]" = _PerThreadAttr(
        "_pushdown_limit", lambda: None
    )
    _pushdown_requested: "_PerThreadAttr[int]" = _PerThreadAttr(
        "_pushdown_requested", lambda: 0
    )
    _pushdown_fetched: "_PerThreadAttr[int]" = _PerThreadAttr(
        "_pushdown_fetched", lambda: 0
    )
    _pushdown_partition: "_PerThreadAttr[dict[str, Any]]" = _PerThreadAttr(
        "_pushdown_partition", dict
    )
    # Armed by _execute_filter / _filter_keys_with_pushdown and read by
    # _sorted_pushdown_args within the same call. Per-thread so a concurrent
    # `_allow_pushdown=False` retry cannot disarm another thread's in-flight
    # query.
    _pushdown_allowed: "_PerThreadAttr[bool]" = _PerThreadAttr(
        "_pushdown_allowed", lambda: False
    )
    # _geo_distances / _geo_distance_unit are deliberately NOT bound to
    # _PerThreadAttr here, even though they share the "shared Query instance"
    # problem the names above solve. async_filter resets/reads them on the
    # event-loop thread while filter_for_keys_set writes them inside the
    # asyncio.to_thread worker thread (see _filter_for_keys_set_with_state);
    # per-thread cells would put that write and that read in different cells,
    # so every async geo query would silently come back with no distances at
    # all. They are instead threaded through the call as a _PushdownState
    # carrier (an ordinary object, visible across the to_thread hop by
    # reference), with a write-only back-compat mirror kept on self. Do not
    # "simplify" this by adding them to the descriptor list above.

    def __init__(self, model_class: "Model"):
        """
        Initialize a Query instance bound to a specific Model class.

        This is called automatically by the ModelBase metaclass when a Model
        subclass is defined. Users should not need to instantiate Query directly.

        Args:
            model_class: The Model subclass this Query will operate on
        """
        self.model_class = model_class
        self.options = model_class._meta
        self._geo_distances = {}  # {redis_key: distance}
        self._geo_distance_unit = None  # unit for distance values

    def get(
        self,
        db_key: DB_key = None,
        redis_key: str = None,
        _no_track: bool = False,
        **kwargs,
    ) -> Optional["Model"]:
        """Retrieve a single model instance.

        Look up by *db_key*, *redis_key*, or keyword field values. Raises
        :class:`QueryException` if more than one match is found. Returns
        ``None`` when no match exists.

        This method provides multiple retrieval strategies, optimized for different
        use cases:

        1. **Direct key lookup** (fastest): If all KeyField values are provided,
           the Redis key can be computed directly without any search.

        2. **Raw Redis key**: If you already have the Redis key string (e.g., from
           a previous query or external source), pass it directly.

        3. **Filter fallback**: If non-key fields are provided, falls back to
           `filter()` but raises an exception if multiple objects match.

        Args:
            db_key: A DB_key instance pointing to the object
            redis_key: The raw Redis key string (e.g., "User:alice:123")
            _no_track: If True, suppress on_read() for AccessTrackerMixin models
                       on every path: the direct-key load skips `_fire_on_read`
                       and the filter fallback runs as `.no_track()`. For
                       internal loads that must not count as a read, such as
                       fetching a record only to delete it. Underscore-prefixed
                       (like `_execute_filter(_no_track=...)`) so it can never
                       shadow a field name.
            **kwargs: Field values to identify the object. If all KeyFields are
                      provided, enables direct lookup.

        Returns:
            The matching Model instance, or None if not found.

        Raises:
            QueryException: If the filter matches more than one object. This
                           indicates get() was used incorrectly; use filter() instead.

        Example:
            # Direct lookup when all keys are known (single Redis command)
            user = User.query.get(username="alice", tenant_id="acme")

            # Load without staging a read (AccessTrackerMixin models)
            doomed = Memory.query.get(redis_key=key, _no_track=True)

            # Positional redis_key string (e.g. from a previous query or external source)
            user = User.query.get("User:alice:acme")

            # Fallback to filter when using non-key fields
            user = User.query.get(email="alice@example.com")  # May be slower
        """
        if isinstance(db_key, str) and not redis_key:
            redis_key = db_key
            db_key = None

        if (
            not db_key
            and not redis_key
            and all([key in kwargs for key in self.options.key_field_names])
        ):
            db_key = self.model_class(**kwargs).db_key

        if db_key and not redis_key:
            redis_key = db_key.redis_key

        if redis_key:
            from ..models.encoding import decode_popoto_model_hashmap

            # One bare HGETALL on Redis (#759 M1a: via load).
            (row,) = get_backend(self.model_class).load(
                self.model_class._meta.spec,
                [RecordId.from_key(self.model_class._meta.model_name, redis_key)],
                pipelined=False,
            )
            if row is None:
                return None
            if isinstance(row, RedisHashRow):
                hashmap = _raw_hash(row)
                instance = decode_popoto_model_hashmap(
                    self.model_class, hashmap, source_redis_key=redis_key
                )
            else:  # a decoded row (Postgres, #759 M1b)
                instance = hydrate_decoded_row(self.model_class, row, eager=True)
            if not _no_track:
                _fire_on_read(self.model_class, [instance])

        else:
            # Materialize once: a QueryBuilder re-executes on every len()
            # and index, so the previous three-step check ran the query
            # three times. Two rows are enough to prove non-uniqueness.
            # Safe with plain-field (client-side) filters too: _execute_filter
            # suppresses the pre-hydration truncation whenever
            # _pending_client_filters is non-empty, so this limit is applied
            # only after those filters have run.
            kwargs.setdefault("limit", 2)
            builder = self.filter(**kwargs)
            if _no_track:
                builder = builder.no_track()
            instances = list(builder)
            if len(instances) > 1:
                raise QueryException(
                    f"{self.model_class.__name__} found more than one unique instance. Use `query.filter()`"
                )
            instance = instances[0] if len(instances) == 1 else None

        # or not hasattr(instance, 'db_key')
        return instance or None

    def get_many(self, redis_keys: list, skip_none: bool = False) -> list:
        """Retrieve multiple model instances by their Redis keys in a single pipeline.

        Uses a Redis pipeline to batch HGETALL calls, reducing N sequential
        round-trips to a single pipelined round-trip. Input order is preserved:
        each position in the returned list corresponds to the same position in
        ``redis_keys``.

        Unlike the internal ``get_many_objects()`` static method (which takes a
        set of bytes keys and silently drops missing entries), this public method
        takes a list of string keys, preserves order, and returns ``None`` for
        missing keys.

        Args:
            redis_keys: List of Redis key strings to look up (e.g.
                ``["User:alice:acme", "User:bob:acme"]``).
            skip_none: If True, filter out ``None`` entries from the result so
                that only successfully hydrated instances are returned. When
                False (default), the returned list has the same length as
                ``redis_keys`` with ``None`` at positions where the key was
                missing.

        Returns:
            List of Model instances (and/or ``None`` when *skip_none* is False).

        Example:
            # Bulk hydration after a set-based query
            keys = ["Product:widget:001", "Product:widget:002", "Product:widget:003"]
            products = Product.query.get_many(redis_keys=keys)
            # [<Product>, None, <Product>]  -- second key was missing

            # Skip missing entries
            products = Product.query.get_many(redis_keys=keys, skip_none=True)
            # [<Product>, <Product>]
        """
        if not redis_keys:
            return []

        from ..models.encoding import decode_popoto_model_hashmap

        # One pipelined HGETALL per key on Redis (#759 M1a: via load).
        rows = get_backend(self.model_class).load(
            self.model_class._meta.spec, _record_ids(self.model_class, redis_keys)
        )
        if _is_decoded(rows):  # Postgres (#759 M1b): one SELECT … = ANY
            results = [
                hydrate_decoded_row(self.model_class, row, eager=True) for row in rows
            ]
            live = [r for r in results if r is not None]
            if live:
                _fire_on_read(self.model_class, live)
            return live if skip_none else results
        hashes_list = _raw_hashes(self.model_class, rows)

        results = []
        live_instances = []
        for key, hashmap in zip(redis_keys, hashes_list):
            if hashmap:
                instance = decode_popoto_model_hashmap(
                    self.model_class, hashmap, source_redis_key=key
                )
                results.append(instance)
                live_instances.append(instance)
            else:
                results.append(None)

        if live_instances:
            _fire_on_read(self.model_class, live_instances)

        if skip_none:
            return [r for r in results if r is not None]
        return results

    def keys(self, catchall=False, clean=False, **kwargs) -> list:
        """Return a list of Redis key bytes for all instances of this model.

        By default, returns keys from the Model's class set (a Redis SET that
        tracks all instances). This is O(N) where N is the number of instances.

        Args:
            catchall: Debug flag. If True, uses Redis KEYS command with wildcard
                     pattern matching. This scans ALL keys in Redis and should
                     NEVER be used in production. Useful for finding orphaned keys
                     that aren't in the class set.
            clean: Debug flag. If True, removes dangling references from index sets.
                  This repairs inconsistencies where the class set or field indexes
                  reference objects that no longer exist. Run this if you see
                  "missing objects" errors in query results.
            **kwargs: Reserved for future filtering capabilities.

        Returns:
            List of Redis key strings (bytes) for all Model instances.

        Warning:
            Both `catchall` and `clean` use Redis KEYS command, which blocks the
            server and scans all keys. Never use these in production environments.

        Example:
            # Normal usage - get all keys from class set
            all_keys = Product.query.keys()

            # Debug - find any keys matching the model name
            orphaned = Product.query.keys(catchall=True)

            # Repair - clean up dangling references
            Product.query.keys(clean=True)
        """
        if (clean or catchall) and _decoded_backend(self.model_class):
            raise BackendCapabilityError(
                "Query.keys(clean=/catchall=) scans Redis keys and is Redis-only"
                f"; {self.model_class.__name__} is bound to "
                f"{get_backend(self.model_class).name!r}"
            )
        if clean:
            logger.warning(
                "Query.keys(clean=True) is deprecated. Use Model.clean_indexes() for production-safe orphan cleanup."
            )
            pipeline = get_REDIS_DB().pipeline()
            from ..fields.key_field_mixin import KeyFieldMixin
            from ..fields.relationship import Relationship

            for db_key in list(
                get_REDIS_DB().smembers(
                    self.model_class._meta.db_class_set_key.redis_key
                )
            ):
                hash = get_REDIS_DB().hgetall(db_key)
                if not len(hash):
                    pipeline = pipeline.srem(
                        self.model_class._meta.db_class_set_key.redis_key, db_key
                    )

            # find
            for field_name, field in self.model_class._meta.fields.items():  # 3
                if not isinstance(field, (KeyFieldMixin, Relationship)):
                    continue
                field_key_prefix = field.get_special_use_field_db_key(
                    self.model_class, field_name
                )
                for field_key in get_REDIS_DB().keys(f"{field_key_prefix}:*"):
                    for object_key in get_REDIS_DB().smembers(field_key):
                        hash = get_REDIS_DB().hgetall(object_key)
                        if not len(hash):
                            pipeline = pipeline.srem(field_key, object_key)

            pipeline.execute()

        if catchall:
            logger.warning(
                "{catchall} is for debugging purposes only. Not for use in production environment"
            )
            return list(get_REDIS_DB().keys(f"*{self.model_class.__name__}*"))
        else:
            # Id-only select (#759 M1a): SMEMBERS of the class set on Redis,
            # keys returned exactly as Redis replied (bytes).
            rows = get_backend(self.model_class).select(
                self.model_class._meta.spec,
                QueryPlan(
                    project=(),
                    source=QueryCall(query=self, kind="keys", kwargs=kwargs),
                ),
            )
            return [_row_key(row) for row in rows]

    def all(self, **kwargs) -> list:
        """Return all instances, with optional ``order_by``, ``limit``, and ``values``.

        Non-tracking by design: Query.all() does not fire _fire_on_read(). This asymmetry
        vs QueryBuilder.filter().all() is intentional — see QueryBuilder.no_track() for the
        explicit opt-out.

        Fetches every object tracked in the Model's class set. For large datasets,
        consider using `filter()` with appropriate constraints or `count()` to
        first assess the result size.

        Args:
            **kwargs: Supports the same result modifiers as `filter()`:
                - values: tuple of field names to return as dicts instead of objects
                - order_by: field name to sort by (prefix with "-" for descending)
                - limit: maximum number of results to return

        Returns:
            List of Model instances, or list of dicts if `values` is specified.

        Example:
            # Get all users
            users = User.query.all()

            # Get all users, sorted by creation date, newest first
            users = User.query.all(order_by="-created_at", limit=100)

            # Get only names and emails (more efficient for large objects)
            user_data = User.query.all(values=("name", "email"))
        """
        redis_db_keys_list = self.keys()

        # Apply default order_by from Meta if not explicitly provided
        if "order_by" not in kwargs and self.model_class._meta.order_by:
            kwargs["order_by"] = self.model_class._meta.order_by

        return self.prepare_results(
            Query.get_many_objects(
                self.model_class,
                set(redis_db_keys_list),
                order_by_attr_name=kwargs.get("order_by", None),
                values=kwargs.get("values", None),
            ),
            **kwargs,
        )

    def _snapshot_pushdown_state(
        self, into: "Optional[_PushdownState]" = None
    ) -> "_PushdownState":
        """Copy the bookkeeping ``filter_for_keys_set`` left on ``self``.

        Mutable members are copied, not aliased, so a later query on the same
        shared ``Query`` cannot mutate a snapshot already handed out.

        This copies the same seven non-geo pushdown fields it always has. It
        deliberately does NOT touch ``geo_distances`` / ``geo_distance_unit``:
        those are written directly into the carrier by
        ``_filter_for_keys_set_with_state`` at the moment they are produced,
        and snapshotting them here — after the fact, off ``self`` — would
        reopen the exact race this method exists to avoid for the other seven
        fields. When ``into`` is given, fill that carrier in place and return
        it, so any geo data already written into it survives; otherwise build
        a fresh ``_PushdownState``.
        """
        state = into if into is not None else _PushdownState()
        state.sorted_field_order = getattr(self, "_sorted_field_order", None)
        state.sorted_field_name = getattr(self, "_sorted_field_name", None)
        state.pending_client_filters = dict(
            getattr(self, "_pending_client_filters", None) or {}
        )
        state.pushdown_limit = getattr(self, "_pushdown_limit", None)
        state.pushdown_requested = getattr(self, "_pushdown_requested", 0)
        state.pushdown_fetched = getattr(self, "_pushdown_fetched", 0)
        state.pushdown_partition = dict(
            getattr(self, "_pushdown_partition", None) or {}
        )
        return state

    def _filter_keys_with_pushdown(
        self, allow_pushdown: bool, kwargs: "dict[str, Any]"
    ) -> "tuple[Any, _PushdownState]":
        """Arm the pushdown, run the key query, and snapshot — no await inside.

        The async path calls this through a single ``to_thread`` hop so that the
        arm, the query, and the snapshot cannot be interleaved with another
        coroutine's use of the same shared ``Query`` instance. Callers must hold
        the per-loop pushdown lock: two ``to_thread`` calls run in different
        worker threads, and ``filter_for_keys_set`` releases the GIL on Redis
        I/O, so its reset can otherwise land between another call's populate and
        its snapshot.
        """
        state = _PushdownState()
        self._pushdown_allowed = allow_pushdown
        try:
            db_keys = self._filter_for_keys_set_with_state(state, **kwargs)
        finally:
            self._pushdown_allowed = False
        return db_keys, self._snapshot_pushdown_state(into=state)

    def _bound_keys_before_hydration(
        self,
        db_keys: Any,
        q_objects: "Optional[list[Any]]",
        allow_pushdown: bool,
        kwargs: "dict[str, Any]",
        *,
        state: "Optional[_PushdownState]" = None,
    ) -> Any:
        """Slice the sorted key list to ``limit`` before anything is loaded.

        Returns ``db_keys`` untouched unless the query qualifies. The guard
        mirrors ``_sorted_pushdown_args``: no Q objects, no pending client-side
        filter, ordering supplied by the sorted field, and a positive int limit.

        Kept separate from the range-read bound because it applies in a strictly
        wider set of cases. A second indexed predicate blocks the Redis-side
        bound, since the sorted set alone cannot honor the other index, but not
        this one: the intersection is already reflected in _sorted_field_order.

        ``state`` is the caller's per-call snapshot: when supplied the guard
        reads it instead of re-reading ``self``, which is what keeps concurrent
        calls from clobbering each other's bound. ``None`` snapshots here
        instead, for callers that have no carrier of their own.

        The bound is written to ``state`` *and* mirrored onto ``self`` on both
        branches. The mirror is what keeps ``Model.query._pushdown_limit``
        readable by white-box callers after a sync ``filter()``; per-thread
        storage (see ``_PerThreadAttr``) makes it a thread-private write, so it
        costs nothing and cannot leak to another thread's query.
        """
        if state is None:
            state = self._snapshot_pushdown_state()

        if q_objects or not allow_pushdown:
            return db_keys
        if state.pending_client_filters:
            return db_keys
        if state.pushdown_limit:
            return db_keys  # the range read was already bounded, and in order
        ordered = state.sorted_field_order
        if not ordered:
            return db_keys

        limit = kwargs.get("limit", None)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            return db_keys

        order_by = kwargs.get("order_by", None) or self.model_class._meta.order_by
        desc = False
        if order_by:
            if not isinstance(order_by, str):
                return db_keys
            desc = order_by.startswith("-")
            if (order_by[1:] if desc else order_by) != state.sorted_field_name:
                return db_keys

        # _sorted_field_order is ascending by score; a descending query wants
        # the tail, so reverse before slicing rather than after.
        fetch = limit + Defaults.SORTED_PUSHDOWN_OVERFETCH_MARGIN
        bounded = list(reversed(ordered))[:fetch] if desc else list(ordered)[:fetch]
        state.pushdown_limit = limit
        state.pushdown_requested = fetch
        state.pushdown_fetched = len(bounded)
        self._pushdown_limit = limit
        self._pushdown_requested = fetch
        self._pushdown_fetched = len(bounded)
        return bounded

    def _short_result_action(
        self,
        n_objects: int,
        allow_pushdown: bool,
        state: "_PushdownState",
    ) -> bool:
        """Warn about a short bounded read; return True if it must be re-read.

        ``get_many_objects`` silently drops keys whose hash is gone, so a
        bounded read can spend its budget on members that hydrate to nothing.
        The over-fetch margin absorbs the ordinary case in the same round trip.
        Coming up short despite a full page is the signal that it did not; a
        partial page means the range was exhausted and the count is honest.
        A short bounded result is a wrong answer rather than a slow one, so
        neither branch below is allowed to pass silently.

        Decision and logging only: the caller owns the retry, because the sync
        and async paths recurse into different methods.
        """
        pushdown_limit: int = state.pushdown_limit or 0
        short = pushdown_limit > 0 and n_objects < pushdown_limit
        exhausted = state.pushdown_fetched < state.pushdown_requested
        orphans = state.pushdown_fetched - n_objects
        partition = (
            f", partition {state.pushdown_partition}"
            if state.pushdown_partition
            else ""
        )
        if allow_pushdown and short and not exhausted:
            logger.warning(
                f"{self.model_class.__name__}: bounded sorted read on "
                f"{state.sorted_field_name} returned {n_objects} of "
                f"{pushdown_limit} requested ({state.pushdown_fetched} index "
                f"members read, {orphans} hydrated to nothing{partition}). "
                f"Re-reading the full range so the answer is correct. Orphaned "
                f"index members are the cause, and re-reading only tolerates "
                f"them: clear them with "
                f"{self.model_class.__name__}.clean_indexes(), or inspect "
                f"with {self.model_class.__name__}.query.keys(clean=True)."
            )
            return True
        if short and orphans > 0:
            # The range ran out, so this is as complete as the index allows.
            # Still short, and still worth saying out loud.
            logger.warning(
                f"{self.model_class.__name__}: sorted read on "
                f"{state.sorted_field_name} returned {n_objects} rows of "
                f"{pushdown_limit} requested; {orphans} index members hydrated "
                f"to nothing{partition}. The range is exhausted, so the result "
                f"is short rather than wrong. Clear the orphans with "
                f"{self.model_class.__name__}.clean_indexes()."
            )
        return False

    def _sorted_pushdown_args(
        self,
        field_name: str,
        field: "SortedFieldMixin",
        unemployed_params: "set[str]",
        kwargs: "dict[str, Any]",
    ) -> "tuple[Optional[int], bool]":
        """Decide whether ``limit`` may be pushed into this field's range read.

        Returns ``(limit, desc)``, with ``limit`` None when the query does not
        qualify and the caller must read the full range as before.

        A bound applied inside the sorted-set read lands before hydration and
        before every later stage of the pipeline, so it is only sound when
        nothing downstream can drop a row. Each condition below removes one way
        that could happen:

        1. ``_pushdown_allowed`` — the caller is ``_execute_filter``'s plain
           path. Q objects union results from several ``filter_for_keys_set``
           calls, which is why they already null ``_sorted_field_order``.
        2. This field supplies the ordering (it is the first sorted field).
        3. ``limit`` is a positive int.
        4. ``order_by`` is absent or names this same field. Ordering by anything
           else means score order is not result order, so the top N by score is
           not the answer.
        5. No filter param survives this field and its partitions. A leftover
           param becomes either another index intersection or a client-side
           filter on an unindexed field, and both can eliminate rows after the
           bound has already been spent. This is the condition that would
           silently return short results if it were dropped.
        """
        if not getattr(self, "_pushdown_allowed", False):
            return None, False
        if self._sorted_field_order is not None:
            return None, False

        limit = kwargs.get("limit", None)
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            return None, False

        order_by = kwargs.get("order_by", None) or self.model_class._meta.order_by
        desc = False
        if order_by:
            if not isinstance(order_by, str):
                return None, False
            desc = order_by.startswith("-")
            if (order_by[1:] if desc else order_by) != field_name:
                return None, False

        remaining = (
            set(unemployed_params)
            - set(self.options.filter_query_params_by_field[field_name])
            - set(field.partition_by)
        )
        if remaining:
            return None, False

        return limit, desc

    def filter_for_keys_set(self, **kwargs) -> set:
        """
        Execute filter logic and return matching Redis keys (without loading objects).

        This is the core filtering engine. It routes filter parameters to the
        appropriate field types and combines their results via set intersection.
        Separated from `filter()` to support `count()` without the overhead of
        object instantiation.

        The bookkeeping this leaves behind (`_sorted_field_order`,
        `_pending_client_filters`, `_pushdown_*`) is readable **by the calling
        thread only**: those names are backed by per-thread storage, because one
        `Query` instance is shared by every thread that queries the model class.
        Code that needs the bookkeeping on another thread must take the
        `_PushdownState` carrier from `_filter_keys_with_pushdown` instead of
        reading these attributes back off the instance.

        Geo results (`_geo_distances` / `_geo_distance_unit`) travel through a
        per-call `_PushdownState` carrier rather than shared instance state —
        this wrapper builds a throwaway one and delegates to
        `_filter_for_keys_set_with_state`, which is also where callers that
        already hold a carrier (e.g. `_filter_keys_with_pushdown`, Q-object
        evaluation) route instead of coming through here. `self._geo_distances`
        / `self._geo_distance_unit` are still written as a back-compat mirror
        (by the delegate, so every path updates them), but nothing in this
        codebase reads them back — they exist only for an unknown downstream
        reader.

        Processing Order:
        ----------------
        1. **Sorted fields first**: SortedFields use Redis sorted sets with range
           queries (ZRANGEBYSCORE), which are often more selective than key lookups.
           Additionally, sorted fields may have partition dependencies (`partition_by`)
           that consume other filter parameters.

        2. **Remaining fields**: KeyFields and other field types are processed
           after sorted fields, using whatever parameters remain unconsumed.

        3. **Set intersection**: Each field's filter returns a set of matching keys.
           The final result is the intersection of all sets, implementing AND logic.

        Args:
            **kwargs: Filter parameters. Each parameter is matched to a field that
                     supports it. Reserved params (limit, order_by, values) are
                     excluded from field matching.

        Returns:
            Set of Redis key strings (bytes) matching ALL filter criteria.
            Returns empty set if no filters provided or no matches found.

        Raises:
            QueryException: If any kwargs don't match a known filter parameter.
                          This prevents silent failures from typos.

        Note:
            This method does not apply ordering or limits - it only identifies
            matching keys. Use `filter()` for the complete query pipeline.
        """
        # Throwaway carrier: this path has no caller-supplied one.
        return self._filter_for_keys_set_with_state(_PushdownState(), **kwargs)

    def _filter_for_keys_set_with_state(
        self, state: _PushdownState, /, **kwargs: Any
    ) -> set[Any]:
        """Delegate holding the body of `filter_for_keys_set`, state-taking.

        `state` is **positional-only** — note the `/`, which is load-bearing
        and not decoration. `**kwargs` here are candidate model field names,
        and this repo ships a field literally named `state`
        (`src/popoto/extraction/decision_log.py:182`,
        `state = StringField(default="")`). Declaring the parameter *before*
        `**kwargs` is not enough: an ordinary positional-or-keyword parameter
        still binds from a keyword, so `filter(state="accept")` raised
        `TypeError: got multiple values for argument 'state'` on every entry
        point — `.filter()`, `Q(...)` and the public `filter_for_keys_set()`.
        The `/` is what makes the name unreachable from `**kwargs`, so no
        model field can ever collide with the carrier.

        Regression test: `tests/test_query_thread_safety.py::
        TestCarrierParameterDoesNotShadowModelFields`.

        Geo results are written directly into `state.geo_distances` /
        `state.geo_distance_unit` at the moment they are produced — never
        snapshotted after the fact (see `_PushdownState` and
        `_snapshot_pushdown_state`). The back-compat mirror onto
        `self._geo_distances` / `self._geo_distance_unit` is written once,
        here, immediately before returning, so every caller (the public
        wrapper, `_filter_keys_with_pushdown`, Q-object evaluation) keeps it
        current.
        """
        db_keys_sets = []
        self._sorted_field_order = None
        self._sorted_field_name = None
        self._pending_client_filters = {}
        self._pushdown_limit = None
        self._pushdown_requested = 0
        self._pushdown_fetched = 0
        self._pushdown_partition = {}
        yet_employed_kwargs_set = set(kwargs.keys()).difference(
            {"limit", "order_by", "values"}
        )
        if not len(yet_employed_kwargs_set):
            # No filter criteria - return all keys (same as all()). No geo
            # field was queried, so state.geo_distances is still empty; fall
            # through to the single mirror-and-return at the bottom.
            return self._finish_filter_for_keys_set_with_state(state, set(self.keys()))

        # todo: use redis.SINTER for keyfield exact match filters

        # do sorted_fields first - because they can obviate some keyfield filters
        for field_name in self.options.sorted_field_names:
            field = self.options.fields[field_name]
            if not len(
                yet_employed_kwargs_set
                & self.options.filter_query_params_by_field[field_name]
            ):
                continue  # this field cannot use any of the available filter params
            logger.debug(
                f"query on {field_name} with {self.options.filter_query_params_by_field[field_name]}"
            )
            logger.debug(
                {
                    k: kwargs[k]
                    for k in self.options.filter_query_params_by_field[field_name]
                    if k in kwargs
                }
            )
            push_limit, push_desc = self._sorted_pushdown_args(
                field_name, field, yet_employed_kwargs_set, kwargs
            )
            # Ask for a margin beyond `limit`: orphaned index members hydrate to
            # nothing and would otherwise come off the result count, costing a
            # second round trip to discover. Only sorted-set fields accept the
            # bound; GeoField and friends share this loop and take plain query
            # params only.
            push_fetch = (
                push_limit + Defaults.SORTED_PUSHDOWN_OVERFETCH_MARGIN
                if push_limit
                else None
            )
            push_kwargs = (
                {"_limit": push_fetch, "_desc": push_desc} if push_limit else {}
            )
            result = field.__class__.filter_query(
                self.model_class, field_name, **push_kwargs, **kwargs
            )
            # Handle tuple return from GeoField with distances
            if isinstance(result, tuple) and len(result) == 3:
                keys_set, distances, unit = result
                state.geo_distances.update(distances)
                state.geo_distance_unit = unit
                db_keys_sets.append(keys_set)
            else:
                # result is now a list (preserving ZRANGEBYSCORE order)
                if self._sorted_field_order is None:
                    self._sorted_field_order = result
                    self._sorted_field_name = field_name
                if push_limit:
                    self._pushdown_limit = push_limit
                    self._pushdown_requested = int(push_fetch or 0)
                    self._pushdown_fetched = len(result)
                    self._pushdown_partition = {
                        name: kwargs.get(name) for name in field.partition_by
                    }
                db_keys_sets.append(set(result))  # convert to set for intersection
            yet_employed_kwargs_set = yet_employed_kwargs_set.difference(
                self.options.filter_query_params_by_field[field_name]
            ).difference(
                set(field.partition_by)
            )  # also remove the required partition_by field names

        for field_name in self.options.filter_query_params_by_field:
            if field_name in self.options.sorted_field_names:
                continue  # already handled
            params_for_field = yet_employed_kwargs_set & set(
                self.options.filter_query_params_by_field[field_name]
            )
            if not params_for_field:
                continue  # this field cannot use any of the available filter params

            field = self.options.fields[field_name]
            logger.debug(f"query on {field_name} with {params_for_field}")
            logger.debug({k: kwargs[k] for k in params_for_field})
            result = field.__class__.filter_query(
                self.model_class, field_name, **{k: kwargs[k] for k in params_for_field}
            )
            # Handle tuple return from GeoField with distances
            if isinstance(result, tuple) and len(result) == 3:
                keys_set, distances, unit = result
                state.geo_distances.update(distances)
                state.geo_distance_unit = unit
                db_keys_sets.append(keys_set)
            else:
                db_keys_sets.append(result)
            yet_employed_kwargs_set = yet_employed_kwargs_set.difference(
                params_for_field
            )

        # Separate plain field params (client-side filter) from truly unknown params
        if yet_employed_kwargs_set:
            plain_field_filters = {}
            unknown_params = set()
            for param in yet_employed_kwargs_set:
                if param in self.options.fields:
                    plain_field_filters[param] = kwargs[param]
                    logger.debug(
                        f"Client-side filter on unindexed field '{param}' "
                        f"— consider using SortedField for better performance"
                    )
                else:
                    unknown_params.add(param)
            if unknown_params:
                raise QueryException(
                    f"Invalid filter parameters: {','.join(unknown_params)}"
                )
            self._pending_client_filters = plain_field_filters

        logger.debug(db_keys_sets)
        if not len(db_keys_sets):
            if self._pending_client_filters:
                # Only plain field filters — load all keys for client-side filtering
                return self._finish_filter_for_keys_set_with_state(
                    state, set(self.keys())
                )
            return self._finish_filter_for_keys_set_with_state(state, set())
        # return intersection of all the db keys sets, effectively &&-ing all filters
        intersection = set.intersection(*db_keys_sets)
        if self._sorted_field_order is not None:
            matched_keys = intersection
            self._sorted_field_order = [
                k for k in self._sorted_field_order if k in matched_keys
            ]
        return self._finish_filter_for_keys_set_with_state(state, intersection)

    def _finish_filter_for_keys_set_with_state(
        self, state: "_PushdownState", result: "set[Any]"
    ) -> "set[Any]":
        """Write the back-compat geo mirror and return the delegate's result.

        Every return path of `_filter_for_keys_set_with_state` funnels
        through here so the mirror is written in exactly one place in this
        file, regardless of which early-return branch produced the result.
        """
        self._geo_distances = state.geo_distances
        self._geo_distance_unit = state.geo_distance_unit
        return result

    def _evaluate_filter_args(
        self,
        q_objects: list,
        kwargs: dict,
        *,
        state: "Optional[_PushdownState]" = None,
    ) -> "set[Any]":
        """Evaluate filter arguments including Q objects and return matching keys.

        This method handles both traditional kwargs filtering and Q object
        expressions. When Q objects are present, they are combined with any
        kwargs using AND logic.

        Args:
            q_objects: List of Q objects for complex query expressions
            kwargs: Dict of filter parameters and result modifiers
            state: Optional carrier. When given, every internal
                `filter_for_keys_set` call routes to
                `_filter_for_keys_set_with_state(state, ...)` instead, so geo
                distances produced by Q-object leaves and by the kwargs
                filter accumulate into the caller's carrier rather than being
                lost on a throwaway one.

        Returns:
            Set of Redis keys matching all filter criteria.

        Processing Logic:
        ----------------
        1. If no Q objects, delegate to filter_for_keys_set()
        2. If Q objects present:
           a. Evaluate each Q object to get its result set
           b. If kwargs filters exist, evaluate them too
           c. Intersect all result sets (AND logic between args)
        """
        from .q import evaluate_q

        # Extract result modifiers from kwargs
        filter_kwargs = {
            k: v for k, v in kwargs.items() if k not in {"limit", "order_by", "values"}
        }

        if not q_objects:
            # No Q objects - use traditional filtering
            if state is not None:
                return self._filter_for_keys_set_with_state(state, **kwargs)
            return self.filter_for_keys_set(**kwargs)

        # Evaluate Q objects
        result_sets = []
        all_keys = None  # Lazy-loaded for negation operations

        for q_obj in q_objects:
            result_sets.append(evaluate_q(self, q_obj, all_keys, state=state))

        # If there are also kwargs filters, include them
        if filter_kwargs:
            if state is not None:
                kwargs_result = self._filter_for_keys_set_with_state(state, **kwargs)
            else:
                kwargs_result = self.filter_for_keys_set(**kwargs)
            result_sets.append(kwargs_result)

        # Intersect all result sets (AND logic between multiple Q args and kwargs)
        if not result_sets:
            return set()
        return set.intersection(*result_sets) if result_sets else set()

    def filter(self, *args, **kwargs) -> "QueryBuilder":
        """
        Query for Model instances matching the specified criteria.

        This is the primary query method for Popoto, providing Django-like filtering
        syntax with Redis-optimized execution. All filter parameters are AND-ed
        together by default. Use Q objects for OR logic and complex combinations.

        Returns a QueryBuilder that supports method chaining. The QueryBuilder also
        behaves like a list for backward compatibility - you can iterate over it or
        pass it to len() and it will execute the query automatically.

        Filter Parameters:
        -----------------
        Available filters depend on the field types in your Model:

        **KeyField filters:**
        - `field=value` - Exact match
        - `field__in=[v1, v2]` - Match any value in list
        - `field__contains="x"` - Substring match (uses Redis KEYS, slow)
        - `field__startswith="x"` - Prefix match
        - `field__endswith="x"` - Suffix match
        - `field__isnull=True/False` - Null check

        **SortedField filters:**
        - `field=value` - Exact match
        - `field__gt=value` - Greater than
        - `field__gte=value` - Greater than or equal
        - `field__lt=value` - Less than
        - `field__lte=value` - Less than or equal

        **Q Objects (for complex logic):**
        - `Q(field=value)` - Basic Q object (equivalent to kwargs)
        - `Q(...) | Q(...)` - OR logic (union of results)
        - `Q(...) & Q(...)` - AND logic (intersection of results)
        - `~Q(...)` - NOT logic (exclusion)

        Result Modifiers (kwargs API):
        -----------------------------
        - `order_by="field"` - Sort ascending by field
        - `order_by="-field"` - Sort descending by field
        - `limit=N` - Return at most N results
        - `values=("field1", "field2")` - Return dicts with only specified fields
          instead of full Model instances (projection query, more efficient)

        Chainable Methods:
        -----------------
        - `.filter(**kwargs)` - Add more filter criteria
        - `.order_by("field")` - Sort results (prefix with "-" for descending)
        - `.limit(n)` - Limit number of results
        - `.values("field1", "field2")` - Return dicts instead of objects
        - `.all()` - Execute and return results
        - `.first()` - Execute and return first result or None
        - `.count()` - Count matching results without loading objects

        Args:
            *args: Q objects for complex query expressions
            **kwargs: Filter parameters and result modifiers as described above.

        Returns:
            QueryBuilder that can be chained or iterated directly.

        Raises:
            QueryException: If unknown filter parameters are provided.

        Example:
            # Original kwargs API (still fully supported)
            users = User.query.filter(
                status="active",
                tier="premium",
                created_at__gte=datetime(2024, 1, 1),
                order_by="-created_at",
                limit=50
            )

            # Chainable API
            users = User.query.filter(status="active").order_by("-created_at").limit(50).all()

            # Chain multiple filters
            users = User.query.filter(status="active").filter(tier="premium").all()

            # Efficient projection - only load specific fields
            emails = User.query.filter(status="active").values("email", "name").all()

            # OR logic with Q objects
            users = User.query.filter(Q(status="active") | Q(type="premium"))

            # Complex combinations
            users = User.query.filter(
                (Q(status="active") | Q(type="premium")) & Q(rating__gt=3.0)
            )
        """
        from .q import Q
        from .expressions import Expression, CombinedExpression

        # Process args - can be Q objects or Expression objects
        q_objects = []
        for arg in args:
            if isinstance(arg, Q):
                q_objects.append(arg)
            elif isinstance(arg, (Expression, CombinedExpression)):
                # Convert Expression to Q object
                q_objects.append(arg.to_q())

        # Extract result modifiers from kwargs for the QueryBuilder
        filters = {
            k: v for k, v in kwargs.items() if k not in {"limit", "order_by", "values"}
        }
        builder = QueryBuilder(self, filters, q_objects)

        # Apply result modifiers if provided in kwargs (for backward compatibility)
        if "limit" in kwargs:
            builder._limit_value = kwargs["limit"]
        if "order_by" in kwargs:
            builder._order_by_value = kwargs["order_by"]
        if "values" in kwargs:
            builder._values_tuple = kwargs["values"]

        return builder

    def top_by_decay(
        self,
        field_name=None,
        n=10,
        decay_rate=None,
        base_score_field=None,
        *,
        as_of=None,
    ):
        """Return top-N instances ranked by time-decayed score.

        Convenience method that creates a QueryBuilder and delegates.
        For partitioned fields, use query.filter(partition=value).top_by_decay().

        Args:
            field_name: Name of a DecayingSortedField on the model. Optional
                when the model has exactly one DecayingSortedField (or subclass).
            n: Maximum number of results to return. Default 10.
            decay_rate: Override the field's decay_rate for this query.
            base_score_field: Override the field's base_score_field for this query.

        Returns:
            List of model instances in decayed-score order.
        """
        builder = QueryBuilder(self)
        return builder.top_by_decay(
            field_name,
            n=n,
            decay_rate=decay_rate,
            base_score_field=base_score_field,
            as_of=as_of,
        )

    def composite_score(
        self,
        indexes: dict,
        limit: int = 10,
        aggregate: str = "SUM",
        min_score: float = None,
        post_filter: Optional[Callable[[str, float], bool]] = None,
        co_occurrence_boost: dict = None,
        similarity_boost: dict = None,
        temperature: float = 1.0,
        *,
        as_of: Optional[float] = None,
    ) -> list:
        """Return top-K instances ranked by weighted composite score.

        Convenience method that creates a QueryBuilder and delegates.
        For partitioned fields, use
        ``query.filter(partition=value).composite_score(...)``.

        Args:
            indexes: Mapping of field names to weights.
            limit: Maximum results to return. Default 10.
            aggregate: Aggregation mode: "SUM", "MIN", or "MAX".
            min_score: Optional minimum composite score threshold.
            post_filter: Optional callable (redis_key, score) -> bool.
            co_occurrence_boost: Optional {redis_key: weight} dict.
            similarity_boost: Optional {redis_key: score} dict from
                semantic_search().
            temperature: Score scaling factor. Default 1.0 (no scaling).
                Must be > 0.

        Returns:
            List of model instances ranked by composite score.
        """
        builder = QueryBuilder(self)
        return builder.composite_score(
            indexes=indexes,
            limit=limit,
            aggregate=aggregate,
            min_score=min_score,
            post_filter=post_filter,
            co_occurrence_boost=co_occurrence_boost,
            similarity_boost=similarity_boost,
            temperature=temperature,
            as_of=as_of,
        )

    def semantic_search(
        self,
        query_text: str,
        indexes: dict = None,
        limit: int = 10,
        aggregate: str = "SUM",
        min_score: float = None,
        post_filter: Optional[Callable[[str, float], bool]] = None,
        co_occurrence_boost: dict = None,
        temperature: float = 1.0,
    ) -> list:
        """Return top-K instances ranked by semantic similarity.

        Convenience method that creates a QueryBuilder and delegates.

        Args:
            query_text: The text to search for semantically.
            indexes: Optional field-weight mapping for composite scoring.
            limit: Maximum results to return. Default 10.
            aggregate: Aggregation mode. Default "SUM".
            min_score: Optional minimum score threshold.
            post_filter: Optional callable (redis_key, score) -> bool.
            co_occurrence_boost: Optional {redis_key: weight} dict.
            temperature: Score scaling factor. Default 1.0.

        Returns:
            List of model instances ranked by semantic similarity.
        """
        builder = QueryBuilder(self)
        return builder.semantic_search(
            query_text=query_text,
            indexes=indexes,
            limit=limit,
            aggregate=aggregate,
            min_score=min_score,
            post_filter=post_filter,
            co_occurrence_boost=co_occurrence_boost,
            temperature=temperature,
        )

    def keyword_search(
        self,
        query_text: str,
        field: str = None,
        limit: int = 10,
    ) -> list:
        """Return instances ranked by BM25 keyword relevance.

        Convenience method that creates a QueryBuilder and delegates.

        Args:
            query_text: The search query string.
            field: Name of the BM25Field to search. Optional when the model
                has exactly one BM25Field.
            limit: Maximum results to return. Default 10.

        Returns:
            List of model instances ranked by BM25 score (descending).
        """
        builder = QueryBuilder(self)
        return builder.keyword_search(
            query_text=query_text,
            field=field,
            limit=limit,
        )

    def recall(
        self,
        query_text: str,
        *,
        scope: Any = None,
        filters: Optional[dict[str, Any]] = None,
        tags: Any = None,
        tags_mode: str = "any",
        weights: Optional[dict[str, float]] = None,
        limit: int = 10,
        bm25_stats: str = "scope",
        k: int = 60,
        as_of: Optional[float] = None,
        allowed: Optional[Any] = None,
        extra_arms: Optional[dict[str, Any]] = None,
    ) -> list[tuple[Any, float]]:
        """``[PG-only]`` Hybrid recall: BM25, vector and decay arms fused by
        weighted RRF, ``score = Σ weight / (k + rank)``, returning
        ``[(instance, score)]`` best first (ties by key, bytewise).

        Postgres only (#759 plan §1.1): on a Redis-bound model it raises
        :class:`~popoto.backends.BackendCapabilityError`. The arms and the
        fusion run in one SQL statement that also returns the fused records'
        rows, so there is no second hydration round trip; an index-only count
        picks the vector path first, and on the HNSW path the vector arm runs
        as its own statement (docs/features/postgres-backend.md).

        Args:
            query_text: The query. It is tokenized for the BM25 arm (the
                model's ``BM25Field``) and embedded, with ``input_type=
                "query"``, for the vector arm (its ``EmbeddingField``); an arm
                whose field is missing, or whose query is empty or fails to
                embed, is left out.
            scope: The model's scope -- the ``partition_by`` of its
                ``DecayingSortedField`` (or of its first partitioned
                ``SortedField``): a value, or a mapping for a multi-column
                scope. ``None`` searches every scope.
            filters: ``{field: value}`` on ``KeyField``/``IndexedField``/
                ``Relationship`` fields (a list means any of them).
            tags: Tags on the model's ``TagField`` (a mapping when it has
                several), matched with ``tags_mode`` ``"any"`` (``&&``) or
                ``"all"`` (``@>``).
            weights: Per-arm RRF weights: ``"bm25"``, ``"vector"``,
                ``"decay"``; default ``1.0`` each, ``0`` drops the arm.
            limit: Records returned. Each arm ranks
                ``max(limit, Defaults.PG_RECALL_ARM_DEPTH)`` deep.
            bm25_stats: ``"scope"`` (default) computes BM25's ``N``,
                ``avgdl`` and ``df`` within the scope -- on a shared database
                one agent's corpus must not skew another's IDF (architect
                decision 3); ``"corpus"`` uses corpus-wide statistics, which
                is what ``BM25Field.search`` does on both backends.
            k: The RRF constant (60, Cormack et al.).
            as_of: Epoch seconds to evaluate the model's ``ValidityField``
                gate at (``None`` = now). On a model with a ``ValidityField``
                a record closed at or before it, or starting after it, is
                left out of **every** arm, as ``top_by_decay`` and the
                assembler leave it out; a model without one is unaffected.
            allowed: Record keys (strings, or instances / ``RecordId``s) to
                search among; ``None`` searches every record. A hard
                restriction on every arm's domain, not a filter after a
                top-N cut: an allowed record is ranked against the other
                allowed records only, however far down the whole model's
                ranking it sits. An empty collection returns ``[]``.
            extra_arms: Already-ranked key lists, ``{name: [key, ...]}``,
                fused beside the SQL arms with ``weights[name]`` (default
                ``1.0``) -- e.g. a keyword search for a rewritten query.
                They pass the same scope, filters and ``allowed``.

        Every scoping argument is optional, and they compose (``AND``).
        """
        backend = get_backend(self.model_class)
        if backend.name == "redis":
            raise BackendCapabilityError(
                f"{self.model_class.__name__}.query.recall() is Postgres-only"
                "; on Redis use keyword_search / "
                "semantic_search and fuse()"
            )
        rows = backend.recall(  # type: ignore[attr-defined]
            self.model_class._meta.spec,
            query_text,
            scope=scope,
            filters=filters,
            tags=tags,
            tags_mode=tags_mode,
            weights=weights,
            limit=limit,
            bm25_stats=bm25_stats,
            k=k,
            decay=self._relevance_arm(),
            validity_field=QueryBuilder._validity_gate_field(self.model_class),
            as_of=as_of,
            allowed=None if allowed is None else _recall_keys(allowed),
            extra_arms=(
                None
                if extra_arms is None
                else {n: _recall_keys(v) for n, v in extra_arms.items()}
            ),
        )
        out = []
        for row, score in rows:
            instance = hydrate_decoded_row(self.model_class, row)
            instance._rrf_score = score
            out.append((instance, score))
        return out

    def _relevance_arm(self, field_name: Optional[str] = None) -> Any:
        """``(decay_field, confidence_field_or_None)`` -- the decay x
        confidence ranking ``top_by_decay`` uses (the same field resolution
        and modulation switches) -- or ``False`` when the model has no single
        ``DecayingSortedField`` to rank by and none was named."""
        from ..fields.decaying_sorted_field import DecayingSortedField

        fields = self.model_class._meta.fields
        if field_name is None:
            names = [n for n, f in fields.items() if isinstance(f, DecayingSortedField)]
            if len(names) != 1:
                return False
            field_name = names[0]
        field = fields.get(field_name)
        if not isinstance(field, DecayingSortedField):
            raise QueryException(
                f"'{self.model_class.__name__}.{field_name}' is not a "
                "DecayingSortedField"
            )
        confidence = QueryBuilder(self)._decay_confidence_field(
            self.model_class, field, field_name
        )
        return field_name, confidence

    def top_by_relevance(
        self,
        scope: Any = None,
        limit: int = 10,
        *,
        field_name: Optional[str] = None,
        as_of: Optional[float] = None,
    ) -> list[tuple[Any, float]]:
        """``[PG-only]`` The ``limit`` most relevant records -- decay x
        confidence, the ``DECAY_SCORE_LUA`` score ``top_by_decay`` ranks by,
        computed in SQL over the M2a columns -- as ``[(instance, score)]``,
        best first (NaN last, ties by key bytewise). It replaces reading a
        decay sorted set with a raw ``ZREVRANGE`` (#758 D8).

        Postgres only (#759 plan §1.1): on a Redis-bound model it raises
        :class:`~popoto.backends.BackendCapabilityError`; use
        ``top_by_decay`` there.

        Args:
            scope: The decay field's ``partition_by`` value (a mapping for a
                multi-column partition). ``None`` ranks every partition
                together, which Redis's per-partition sorted sets cannot.
            limit: Records returned.
            field_name: The ``DecayingSortedField``; optional when the model
                has exactly one.
            as_of: Epoch seconds to evaluate the model's ``ValidityField``
                gate at (``None`` = now): a record closed at or before it, or
                starting after it, is not ranked, as in ``top_by_decay``.

        Reads are not tracked (no ``AccessTrackerMixin`` staging), as with
        ``recall``.
        """
        from ..backends.postgres.memory import partition_where

        backend = get_backend(self.model_class)
        if backend.name == "redis":
            raise BackendCapabilityError(
                f"{self.model_class.__name__}.query.top_by_relevance() is "
                "Postgres-only; on Redis use top_by_decay()"
            )
        arm = self._relevance_arm(field_name)
        if arm is False:
            raise QueryException(
                f"'{self.model_class.__name__}' needs exactly one "
                "DecayingSortedField for top_by_relevance(), or field_name="
            )
        name, confidence = arm
        field = self.model_class._meta.fields[name]
        partition = list(field.partition_by or ())
        where = None
        if scope is not None:
            if not partition:
                raise ValueError(
                    f"'{self.model_class.__name__}.{name}' has no partition_by; "
                    "top_by_relevance(scope=) needs one"
                )
            if isinstance(scope, dict):
                unknown = set(scope) - set(partition)
                if unknown:
                    raise ValueError(
                        f"top_by_relevance(scope=) names {sorted(unknown)}; "
                        f"the partition is {partition}"
                    )
                values = {pf: scope.get(pf) for pf in partition}
            elif len(partition) == 1:
                values = {partition[0]: scope}
            else:
                raise ValueError(
                    f"the partition is {partition}; pass scope= as a mapping"
                )
            where = partition_where(values)
        if limit is None or limit <= 0:
            return []
        import time

        spec = self.model_class._meta.spec
        scored = backend.rank_decayed(
            spec,
            name,
            now=time.time(),
            n=int(limit),
            where=where,
            as_of=as_of,
            base_score_field=getattr(field, "base_score_field", None) or None,
            confidence_field=confidence,
            validity_field=QueryBuilder._validity_gate_field(self.model_class),
        )
        if not scored:
            return []
        rows = backend.load(spec, [rid for rid, _score in scored])
        out = []
        for (_rid, score), row in zip(scored, rows):
            if row is not None:
                out.append((hydrate_decoded_row(self.model_class, row), float(score)))
        return out

    def fuse(
        self,
        k: int = 60,
        limit: int = 10,
        post_filter: Optional[Callable] = None,
        weights: Optional[dict] = None,
        **ranked_lists,
    ) -> list:
        """Reciprocal Rank Fusion across heterogeneous ranked lists.

        Convenience method that creates a QueryBuilder and delegates.

        Args:
            k: RRF constant (default 60).
            limit: Maximum results to return. Default 10.
            post_filter: Optional (redis_key, rrf_score) -> bool callback.
            weights: Optional ``{list_name: multiplier}`` mapping for
                per-list RRF weighting. ``None`` == unweighted (default).
                Must be an explicit keyword argument -- never swept into
                ``**ranked_lists``.
            **ranked_lists: Named ranked lists of (redis_key, score) tuples.

        Reached from ``Model.query``, this entry point carries no filters, so
        the fused set is unscoped -- the ranked lists are used exactly as
        given. To scope a fusion, filter first:
        ``Model.query.filter(agent_id=...).fuse(...)``. See
        :meth:`QueryBuilder.fuse` for what that applies (#576).

        Returns:
            List of model instances ranked by RRF score (descending).

        Raises:
            QueryException: If no ranked lists are provided. The Q-object
                refusal documented on :meth:`QueryBuilder.fuse` is not
                reachable here, since this path has no filters to carry.
        """
        builder = QueryBuilder(self)
        return builder.fuse(
            k=k,
            limit=limit,
            post_filter=post_filter,
            weights=weights,
            **ranked_lists,
        )

    def _execute_filter(
        self,
        q_objects: list = None,
        _no_track: bool = False,
        _allow_pushdown: bool = True,
        **kwargs,
    ) -> list:
        """Internal method to execute filter logic and return results.

        This is the actual filter execution, called by QueryBuilder.all() and
        the backward-compatible list operations on QueryBuilder.

        Args:
            q_objects: List of Q objects for complex query expressions
            _no_track: If True, suppress on_read() for AccessTrackerMixin models
            _allow_pushdown: If False, read the full sorted range even when the
                query qualifies for a bounded read. Set on the one retry that
                stale index members can force.
            **kwargs: Filter parameters and result modifiers

        Returns:
            List of Model instances or dicts
        """
        # Moved to the backend's select (#759 M1a). The Redis backend replays
        # this call through the filter code that used to live here, so the
        # key-set evaluation, pushdown retry, hydration, client-side filters,
        # ordering and on_read are unchanged.
        call = QueryCall(
            query=self,
            kind="filter",
            kwargs=kwargs,
            q_objects=q_objects,
            options={"_no_track": _no_track, "_allow_pushdown": _allow_pushdown},
        )
        backend = get_backend(self.model_class)
        if backend.name == "redis":
            plan = QueryPlan(
                limit=kwargs.get("limit"), project=kwargs.get("values"), source=call
            )
            rows = backend.select(self.model_class._meta.spec, plan)
            return [_row_result(row) for row in rows]
        # Every other backend compiles WHERE/ORDER BY from the plan's terms,
        # so populate them (#759 M1b; validation and ordering rules mirror
        # the Redis path, see popoto.backends.planning).
        rows = backend.select(self.model_class._meta.spec, plan_from_call(call))
        # A decoded-row backend (Postgres, #759 M1b) filtered, ordered and
        # limited in the database; what is left is hydration and on_read.
        values = kwargs.get("values")
        if values:
            return [{name: row.get(name) for name in values} for row in rows]
        results = [hydrate_decoded_row(self.model_class, row) for row in rows]
        for obj, row in zip(results, rows):
            # A geo search with_distances (#759 M5): the backend computed each
            # matched record's distance (QueryPlan.compute) and already
            # ordered by it, as the Redis path attaches and sorts.
            if "_geo_distance" in row:
                obj._geo_distance = row["_geo_distance"]
                obj._geo_distance_unit = row["_geo_distance_unit"]
        if not _no_track and results:
            _fire_on_read(self.model_class, results)
        return results

    def prepare_results(
        self,
        objects,
        order_by: str = "",
        values: tuple = (),
        limit: int = None,
        **kwargs,
    ):
        """Apply sorting and limiting to query results.

        This is a post-processing step that operates on already-loaded objects.
        For large result sets, sorting happens in Python rather than Redis,
        which may have performance implications.

        Design Note:
        -----------
        Sorting is applied after fetching because Redis doesn't support cross-key
        sorting natively. SortedFields maintain their own sorted sets for range
        queries, but general-purpose sorting across arbitrary fields requires
        loading objects first.

        For KeyFields, `get_many_objects()` can optimize sorting when the sort
        field is part of the key (extracting sort values from key strings without
        loading full objects). This method handles the remaining cases.

        Args:
            objects: List of Model instances or dicts (if values projection was used)
            order_by: Field name to sort by. Prefix with "-" for descending order.
            values: Tuple of field names if projection was used (affects sort behavior)
            limit: Maximum number of results to return after sorting
            **kwargs: Unused, accepts extra params for forward compatibility

        Returns:
            Sorted and limited list of objects or dicts.

        Raises:
            QueryException: If order_by field doesn't exist or isn't included in
                           values tuple when using projection.

        Note:
            Null values in the sort field are handled by substituting the field's
            default type value (e.g., "" for str, 0 for int), ensuring consistent
            ordering.
        """
        # Apply default order_by from Meta if not explicitly provided
        if not order_by and self.model_class._meta.order_by:
            order_by = self.model_class._meta.order_by

        reverse_order = False
        if order_by and order_by.startswith("-"):
            reverse_order = True
            order_by = order_by[1:]
        if order_by:
            order_by_attr_name = order_by
            if (
                not isinstance(order_by_attr_name, str)
            ) or order_by_attr_name not in self.model_class._meta.fields:
                raise QueryException(
                    f"order_by={order_by_attr_name} must be a field name (str)"
                )
            attr_type = self.model_class._meta.fields[order_by_attr_name].type
            if values and order_by_attr_name not in values:
                raise QueryException(
                    "field must be included in values=(fieldnames) in order to use order_by"
                )
            elif values:
                objects.sort(key=lambda item: item.get(order_by_attr_name))
            else:
                objects.sort(
                    key=lambda item: getattr(item, order_by_attr_name) or attr_type()
                )
            objects = (
                list(reversed(objects))[:limit] if reverse_order else objects[:limit]
            )

        if limit and len(objects) > limit:
            objects = objects[:limit]

        return objects

    def count(self, **kwargs) -> int:
        """Count instances matching the given filters (or all if no filters).

        More efficient than `len(filter(...))` because it avoids object
        instantiation. For unfiltered counts, uses Redis SCARD which is O(1).

        Args:
            **kwargs: Same filter parameters as `filter()`. If empty, counts
                     all instances of the Model.

        Returns:
            Integer count of matching instances.

        Performance:
        -----------
        - No filters: O(1) using Redis SCARD on the class set
        - With filters: O(N) where N is the result of filter intersection,
          but still avoids the overhead of HGETALL and object instantiation

        Example:
            # O(1) - count all products
            total = Product.query.count()

            # Filtered count - still more efficient than len(filter(...))
            active = Product.query.count(status="active", category="electronics")

        Note:
            Future optimization: Could use Redis SINTERCARD (Redis 7.0+) for
            filtered counts to avoid materializing the full key set.
        """
        # Moved to the backend's count (#759 M1a); on Redis, SCARD with no
        # filters, else the filter's key set.
        backend = get_backend(self.model_class)
        call = QueryCall(query=self, kind="count", kwargs=kwargs)
        plan = (
            QueryPlan(source=call) if backend.name == "redis" else plan_from_call(call)
        )
        return backend.count(self.model_class._meta.spec, plan)

    @classmethod
    def get_many_objects(
        cls,
        model: "type[Model]",
        db_keys: set,
        order_by_attr_name: str = None,
        limit: Optional[int] = None,
        values: tuple = None,
        lazy: bool = True,
    ) -> list:
        """
        Batch-load multiple Model instances from Redis using pipelined commands.

        This is the core bulk retrieval method, optimized for performance through
        several strategies:

        1. **Redis Pipelines**: All HGETALL/HMGET commands are batched into a single
           pipeline, reducing network round trips from O(N) to O(1).

        2. **KeyField Sorting Optimization**: If sorting by a KeyField, sort values
           can be extracted directly from key strings without loading objects,
           and limit can be applied BEFORE loading (reducing Redis commands).

        3. **Projection Optimization**: With `values` tuple:
           - If ALL requested fields are KeyFields, data is extracted from key
             strings without ANY Redis commands.
           - Otherwise, uses HMGET instead of HGETALL for partial field retrieval.

        Args:
            model: The Model class to instantiate
            db_keys: Set of Redis keys to load
            order_by_attr_name: Field to sort by (prefix with "-" for descending).
                               If this is a KeyField, sorting is optimized.
            limit: Maximum objects to load. Applied early if sorting by KeyField.
            values: Tuple of field names for projection. If specified, returns
                   dicts instead of Model instances.

        Returns:
            List of Model instances, or list of dicts if values is specified.
            Objects for missing/deleted keys are silently excluded (with a
            warning logged).

        Raises:
            QueryException: If values is not a tuple.

        Performance Notes:
        -----------------
        - N objects without projection: 1 pipeline with N HGETALL commands
        - N objects with projection: 1 pipeline with N HMGET commands
        - Projection with only KeyFields: 0 Redis commands (parsed from keys)
        - Sorting by KeyField with limit: Only `limit` objects loaded

        Example:
            # Internal usage - typically called by filter() or all()
            objects = Query.get_many_objects(
                User,
                {b"User:alice", b"User:bob"},
                order_by_attr_name="username",
                limit=10
            )
        """
        from .encoding import decode_popoto_model_hashmap

        reverse_order = False
        # order the hashes list or objects before applying limit
        if order_by_attr_name and order_by_attr_name.startswith("-"):
            order_by_attr_name = order_by_attr_name[1:]
            reverse_order = True

        if order_by_attr_name and order_by_attr_name in model._meta.key_field_names:
            field_position = model._meta.get_db_key_index_position(order_by_attr_name)
            db_keys = list(db_keys)
            db_keys.sort(key=lambda key: key.split(b":")[field_position])
            db_keys = (
                list(reversed(db_keys))[:limit] if reverse_order else db_keys[:limit]
            )

        if values:
            if not isinstance(values, tuple):
                raise QueryException(
                    "values takes a tuple. eg. query.filter(values=('name',))"
                )
            elif set(values).issubset(model._meta.key_field_names):
                db_keys = [DB_key.from_redis_key(db_key) for db_key in db_keys]
                return [
                    {
                        field_name: (
                            model._meta.fields[field_name].type(
                                db_key[
                                    model._meta.get_db_key_index_position(field_name)
                                ]
                            )
                            if db_key[model._meta.get_db_key_index_position(field_name)]
                            else None
                        )
                        for field_name in values
                    }
                    for db_key in db_keys
                ]
            else:
                # Storage moved to the backend's load (#759 M1a): one
                # pipelined HMGET per key on Redis.
                rows = get_backend(model).load(
                    model._meta.spec,
                    _record_ids(model, db_keys),
                    fields=values,
                )
                if _is_decoded(rows):  # Postgres (#759 M1b)
                    return [
                        {name: row.get(name) for name in values}
                        for row in rows
                        if row is not None
                    ]
                hashes_list = _raw_hashes(model, rows)

        else:
            # One pipelined HGETALL per key on Redis (#759 M1a: via load).
            rows = get_backend(model).load(
                model._meta.spec, _record_ids(model, db_keys)
            )
            if _is_decoded(rows):  # Postgres (#759 M1b)
                return [
                    hydrate_decoded_row(model, row, eager=not lazy)
                    for row in rows
                    if row is not None
                ]
            hashes_list = _raw_hashes(model, rows)

        if {} in hashes_list:
            # A member whose hash is gone (Meta.ttl expiry, or an external
            # DEL). Repair what the key alone can repair so the next read
            # is clean; clean_indexes() covers the rest.
            missing = [db_key for db_key, data in zip(db_keys, hashes_list) if not data]
            purged = model._purge_orphan_keys(missing)
            logger.info(
                "%s: purged %d expired index member(s); run "
                "%s.clean_indexes() for partitions this read cannot derive.",
                model.__name__,
                purged,
                model.__name__,
            )

        return [
            decode_popoto_model_hashmap(
                model,
                redis_hash,
                fields_only=bool(values),
                lazy=lazy and not values,
                source_redis_key=source_key,
            )
            for source_key, redis_hash in zip(db_keys, hashes_list)
            if redis_hash
        ]

    # Async methods using native redis.asyncio

    async def async_get(
        self,
        db_key: DB_key = None,
        redis_key: str = None,
        _no_track: bool = False,
        **kwargs,
    ) -> "Model":
        """Async version of get() using native async Redis.

        Retrieves a single model instance from Redis using non-blocking I/O.
        Uses redis.asyncio for true async operations without thread pool overhead.

        Args:
            db_key: Optional DB_key object
            redis_key: Optional Redis key string
            _no_track: If True, suppress on_read() for AccessTrackerMixin models,
                       mirroring `get(_no_track=True)`: the direct-key load
                       skips `_fire_on_read` and the filter fallback runs
                       `async_filter(_no_track=True)`.
            **kwargs: Field values to construct query

        Returns:
            Model instance or None if not found

        Raises:
            QueryException: If the filter matches more than one object.
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            found: Any = await _run_decoded(
                self.model_class,
                self.get,
                db_key,
                redis_key,
                _no_track=_no_track,
                **kwargs,
            )
            return found
        from ..models.encoding import decode_popoto_model_hashmap

        if (
            not db_key
            and not redis_key
            and all([key in kwargs for key in self.options.key_field_names])
        ):
            db_key = self.model_class(**kwargs).db_key

        if db_key and not redis_key:
            redis_key = db_key.redis_key

        if redis_key:
            async_redis = await get_async_redis_db()
            hashmap = await async_redis.hgetall(redis_key)
            if not hashmap:
                return None
            instance = decode_popoto_model_hashmap(
                self.model_class, hashmap, source_redis_key=redis_key
            )
            if not _no_track:
                await to_thread(_fire_on_read, self.model_class, [instance])
        else:
            instances = await self.async_filter(_no_track=_no_track, **kwargs)
            if len(instances) > 1:
                raise QueryException(
                    f"{self.model_class.__name__} found more than one unique instance. Use `query.filter()`"
                )
            instance = instances[0] if len(instances) == 1 else None

        return instance or None

    async def async_get_many(self, redis_keys: list, skip_none: bool = False) -> list:
        """Async version of get_many() using native async Redis.

        Retrieves multiple model instances by their Redis keys in a single
        async pipeline. See :meth:`Query.get_many` for full documentation.

        Args:
            redis_keys: List of Redis key strings to look up.
            skip_none: If True, filter out ``None`` entries from the result.

        Returns:
            List of Model instances (and/or ``None`` when *skip_none* is False).

        Example:
            keys = ["Product:widget:001", "Product:widget:002"]
            products = await Product.query.async_get_many(redis_keys=keys)
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            return await _run_decoded(
                self.model_class, self.get_many, redis_keys, skip_none
            )
        if not redis_keys:
            return []

        from ..models.encoding import decode_popoto_model_hashmap

        async_redis = await get_async_redis_db()
        pipeline = async_redis.pipeline()
        for key in redis_keys:
            pipeline.hgetall(key)
        hashes_list = await pipeline.execute()

        results = []
        live_instances = []
        for key, hashmap in zip(redis_keys, hashes_list):
            if hashmap:
                instance = decode_popoto_model_hashmap(
                    self.model_class, hashmap, source_redis_key=key
                )
                results.append(instance)
                live_instances.append(instance)
            else:
                results.append(None)

        if live_instances:
            await to_thread(_fire_on_read, self.model_class, live_instances)

        if skip_none:
            return [r for r in results if r is not None]
        return results

    async def async_filter(
        self, *, _allow_pushdown: bool = True, _no_track: bool = False, **kwargs
    ) -> list:
        """Async version of filter() using native async Redis.

        Filters model instances based on field values using non-blocking I/O.
        Currently uses to_thread() for complex filter operations that involve
        field-specific query logic, but uses native async for result fetching.

        Preserves sorted field ordering from ZRANGEBYSCORE when no explicit
        order_by is provided, matching the sync _execute_filter behavior.

        Precedence: explicit order_by > sorted field order > Meta.order_by

        Args:
            _allow_pushdown: If False, read the full sorted range even when the
                query qualifies for a bounded read. Set on the one retry that
                stale index members can force. Keyword-only so it stays out of
                **kwargs, which go straight to filter_for_keys_set.
            _no_track: If True, suppress on_read() for AccessTrackerMixin models
                after hydration, the async counterpart of
                `QueryBuilder.no_track()`. Keyword-only for the same reason.
            **kwargs: Filter parameters (field values, limit, order_by, values)

        Returns:
            List of model instances or dicts (if values= specified)

        Note:
            The filter_for_keys_set() operation currently uses sync Redis due to
            the complexity of field-specific filter_query() implementations.
            Object loading uses native async Redis for better performance on
            bulk data retrieval.
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            return await _run_decoded(
                self.model_class,
                self._execute_filter,
                _no_track=_no_track,
                _allow_pushdown=_allow_pushdown,
                **kwargs,
            )
        # A fresh _PushdownState per call (built inside
        # _filter_keys_with_pushdown below) is the reset — no separate
        # self._geo_* clear is needed, and none is safe here: async_filter
        # runs on the event-loop thread while filter_for_keys_set mutates
        # inside the to_thread worker, so a reset on self could race that
        # worker's write.
        # Get keys using sync method in thread pool (field query implementations
        # are sync). Arming the pushdown, running the query and snapshotting its
        # bookkeeping all happen inside that one hop, under a per-loop lock:
        # `self` is shared by every caller on this model class, so anything read
        # off it after an await may belong to another coroutine. Everything
        # below reads `state`, never self._pushdown_*. The lock covers only this
        # hop; hydration below stays fully concurrent.
        async with _pushdown_lock_for_running_loop():
            db_keys_set, state = await to_thread(
                self._filter_keys_with_pushdown, _allow_pushdown, kwargs
            )
        if not len(db_keys_set):
            return []

        # Apply default order_by from Meta if not explicitly provided,
        # but not when sorted field ordering is active (it's a smarter default)
        if (
            "order_by" not in kwargs
            and self.model_class._meta.order_by
            and not state.sorted_field_order
        ):
            kwargs["order_by"] = self.model_class._meta.order_by

        # Use sorted field order if available and no explicit order_by
        sorted_field_order = state.sorted_field_order
        explicit_order_by = kwargs.get("order_by", None)
        # Meta.order_by is a default - sorted field order takes precedence over it
        if sorted_field_order and not explicit_order_by:
            db_keys_set = sorted_field_order  # Use ordered list instead of set

        # Bound the key list before hydration when the range read could not be
        # bounded itself, exactly as _execute_filter does. There is no Q-object
        # path here, so q_objects is always None.
        db_keys_set = self._bound_keys_before_hydration(
            db_keys_set, None, _allow_pushdown, kwargs, state=state
        )

        # Use native async for bulk object loading. As in _execute_filter, a
        # pending client-side filter suppresses the pre-hydration limit so the
        # filter sees every candidate; prepare_results re-applies the limit.
        client_filters_pending = bool(state.pending_client_filters)
        objects = await self._async_get_many_objects(
            self.model_class,
            db_keys_set,
            order_by_attr_name=kwargs.get("order_by", None),
            limit=None if client_filters_pending else kwargs.get("limit", None),
            values=kwargs.get("values", None),
            no_track=_no_track,
        )

        if self._short_result_action(len(objects), _allow_pushdown, state):
            return await self.async_filter(
                _allow_pushdown=False, _no_track=_no_track, **kwargs
            )

        # Apply client-side filters for plain (unindexed) fields
        client_filters = state.pending_client_filters
        if client_filters:
            filtered = []
            for obj in objects:
                match = True
                for field_name, expected_value in client_filters.items():
                    if isinstance(obj, dict):
                        actual = obj.get(field_name)
                    else:
                        actual = getattr(obj, field_name, None)
                    if actual != expected_value:
                        match = False
                        break
                if match:
                    filtered.append(obj)
            objects = filtered

        # Attach geo distances to objects if available. Read off the carrier
        # (written by the worker thread inside _filter_keys_with_pushdown),
        # never self._geo_distances — see the note above about the
        # loop-thread/worker-thread split.
        if state.geo_distances:
            normalized_distances = {}
            for key, dist in state.geo_distances.items():
                if isinstance(key, bytes):
                    normalized_distances[key.decode()] = dist
                else:
                    normalized_distances[key] = dist

            for obj in objects:
                if isinstance(obj, dict):
                    continue
                redis_key = obj.db_key.redis_key
                if isinstance(redis_key, bytes):
                    redis_key = redis_key.decode()
                distance = normalized_distances.get(redis_key)
                if distance is not None:
                    obj._geo_distance = distance
                    obj._geo_distance_unit = state.geo_distance_unit

            model_objects = [o for o in objects if not isinstance(o, dict)]
            dict_objects = [o for o in objects if isinstance(o, dict)]
            model_objects.sort(key=lambda o: getattr(o, "_geo_distance", float("inf")))
            objects = model_objects + dict_objects

        return self.prepare_results(objects, **kwargs)

    async def async_all(self, **kwargs) -> list:
        """Async version of all() using native async Redis.

        Retrieves all model instances using non-blocking I/O.

        Args:
            **kwargs: Optional order_by and values parameters

        Returns:
            List of all model instances or dicts (if values= specified)
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            return await _run_decoded(self.model_class, self.all, **kwargs)
        async_redis = await get_async_redis_db()
        redis_db_keys_list = list(
            await async_redis.smembers(
                self.model_class._meta.db_class_set_key.redis_key
            )
        )

        # Apply default order_by from Meta if not explicitly provided
        if "order_by" not in kwargs and self.model_class._meta.order_by:
            kwargs["order_by"] = self.model_class._meta.order_by

        objects = await self._async_get_many_objects(
            self.model_class,
            set(redis_db_keys_list),
            order_by_attr_name=kwargs.get("order_by", None),
            values=kwargs.get("values", None),
        )

        return self.prepare_results(objects, **kwargs)

    async def async_count(self, **kwargs) -> int:
        """Async version of count() using native async Redis.

        Counts model instances matching filter criteria using non-blocking I/O.

        Args:
            **kwargs: Optional filter parameters

        Returns:
            Count of matching instances
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            return await _run_decoded(self.model_class, self.count, **kwargs)
        async_redis = await get_async_redis_db()

        if not len(kwargs):
            count = await async_redis.scard(
                self.model_class._meta.db_class_set_key.redis_key
            )
            return int(count or 0)

        # Use the sync key query in a thread pool for complex filter logic, and
        # take the client filters off the carrier it returns. Reading them back
        # off `self` here would read the event-loop thread's cell -- the query
        # ran in a worker thread, whose per-thread bookkeeping this thread
        # cannot see -- and silently return the unfiltered key count.
        db_keys, state = await to_thread(self._filter_keys_with_pushdown, False, kwargs)
        client_filters = state.pending_client_filters
        if client_filters:
            # Must load objects to apply client-side filters
            objects = await self._async_get_many_objects(self.model_class, db_keys)
            return sum(
                1
                for obj in objects
                if all(
                    getattr(obj, fname, None) == fval
                    for fname, fval in client_filters.items()
                )
            )
        return len(db_keys)

    async def async_keys(self, catchall=False, clean=False, **kwargs) -> list:
        """Async version of keys() using native async Redis.

        Retrieves Redis keys for model instances using non-blocking I/O.

        Args:
            catchall: If True, use KEYS pattern (debug only, not for production)
            clean: If True, clean up orphaned keys (debug only, not for production)
            **kwargs: Additional parameters

        Returns:
            List of Redis keys

        Note:
            The clean operation uses to_thread() as it involves complex pipeline
            operations. Regular key retrieval uses native async.
        """
        if _decoded_backend(self.model_class):  # #759 M5: the async backend
            return await _run_decoded(
                self.model_class, self.keys, catchall=catchall, clean=clean, **kwargs
            )
        if clean:
            # Clean operation is complex with pipelines, use thread pool
            return await to_thread(self.keys, catchall=catchall, clean=clean, **kwargs)

        async_redis = await get_async_redis_db()

        if catchall:
            logger.warning(
                "{catchall} is for debugging purposes only. Not for use in production environment"
            )
            return list(await async_redis.keys(f"*{self.model_class.__name__}*"))
        else:
            return list(
                await async_redis.smembers(
                    self.model_class._meta.db_class_set_key.redis_key
                )
            )

    @classmethod
    async def _async_get_many_objects(
        cls,
        model: "Model",
        db_keys: set,
        order_by_attr_name: str = None,
        limit: int = None,
        values: tuple = None,
        lazy: bool = True,
        no_track: bool = False,
    ) -> list:
        """Async version of get_many_objects using native async Redis.

        Batch-loads multiple Model instances from Redis using async pipelined
        commands for true non-blocking I/O.

        Args:
            model: The Model class to instantiate
            db_keys: Set of Redis keys to load
            order_by_attr_name: Field to sort by (prefix with "-" for descending)
            limit: Maximum objects to load
            values: Tuple of field names for projection
            no_track: If True, skip on_read() staging for AccessTrackerMixin
                models after hydration

        Returns:
            List of Model instances, or list of dicts if values is specified.
        """
        from .encoding import decode_popoto_model_hashmap
        from .db_key import DB_key

        async_redis = await get_async_redis_db()
        pipeline = async_redis.pipeline()

        reverse_order = False
        if order_by_attr_name and order_by_attr_name.startswith("-"):
            order_by_attr_name = order_by_attr_name[1:]
            reverse_order = True

        if order_by_attr_name and order_by_attr_name in model._meta.key_field_names:
            field_position = model._meta.get_db_key_index_position(order_by_attr_name)
            db_keys = list(db_keys)
            db_keys.sort(key=lambda key: key.split(b":")[field_position])
            db_keys = (
                list(reversed(db_keys))[:limit] if reverse_order else db_keys[:limit]
            )

        if values:
            if not isinstance(values, tuple):
                raise QueryException(
                    "values takes a tuple. eg. query.filter(values=('name',))"
                )
            elif set(values).issubset(model._meta.key_field_names):
                db_keys = [DB_key.from_redis_key(db_key) for db_key in db_keys]
                return [
                    {
                        field_name: (
                            model._meta.fields[field_name].type(
                                db_key[
                                    model._meta.get_db_key_index_position(field_name)
                                ]
                            )
                            if db_key[model._meta.get_db_key_index_position(field_name)]
                            else None
                        )
                        for field_name in values
                    }
                    for db_key in db_keys
                ]
            else:
                for db_key in db_keys:
                    pipeline.hmget(db_key, values)
                value_lists = await pipeline.execute()
                hashes_list = [
                    {field_name: result[i] for i, field_name in enumerate(values)}
                    for result in value_lists
                ]
        else:
            for db_key in db_keys:
                pipeline.hgetall(db_key)
            hashes_list = await pipeline.execute()

        if {} in hashes_list:
            logger.error(
                "one or more redis keys points to missing objects. Debug with Model.query.keys(clean=True)"
            )

        objects = [
            decode_popoto_model_hashmap(
                model,
                redis_hash,
                fields_only=bool(values),
                lazy=lazy and not values,
                source_redis_key=source_key,
            )
            for source_key, redis_hash in zip(db_keys, hashes_list)
            if redis_hash
        ]
        if not values and not no_track:
            await to_thread(_fire_on_read, model, objects)
        return objects


def _recall_keys(items: Any) -> list[str]:
    """Record keys for ``recall(allowed=, extra_arms=)``: strings as given,
    instances by their ``db_key``, ``RecordId``s by ``canonical``."""
    out = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
        elif hasattr(item, "canonical"):
            out.append(str(item.canonical))
        elif hasattr(item, "db_key"):
            out.append(item.db_key.redis_key)
        else:
            out.append(str(item))
    return out
