"""Core model system for Popoto Redis ORM.

This module implements the Django-inspired ORM pattern for Redis, providing a
declarative way to define data models that persist to Redis as hash maps. The
design philosophy centers on three key principles:

1. **Familiarity**: Developers familiar with Django's ORM can immediately
   understand Popoto's syntax. Models are classes, fields are class attributes,
   and queries use filter/get patterns.

2. **Redis-Native**: Unlike SQL ORMs that abstract away the database, Popoto
   embraces Redis's strengths. KeyFields directly map to Redis key structure,
   SortedFields use Redis sorted sets, and GeoFields leverage Redis geospatial
   commands.

3. **Explicit Over Implicit**: Public model attributes must be Field instances.
   This prevents accidental data persistence and makes the schema self-documenting.

Architecture Overview:
    - ModelBase (metaclass): Intercepts class creation to process Field
      definitions and build ModelOptions metadata.
    - ModelOptions: Registry of field metadata enabling query optimization
      and key generation.
    - Model: Base class providing CRUD operations and validation.
    - Query: Attached to each Model class for Django-style querying.

Example:
    class User(Model):
        email = KeyField()  # Part of Redis key
        name = Field(type=str)
        score = SortedField()  # Enables range queries

    user = User(email="test@example.com", name="Test")
    user.save()

    # Query using Django-style syntax
    User.query.filter(score__gte=100)
"""

import logging
from asyncio import to_thread
from typing import TYPE_CHECKING, Any, Dict, Iterable, Optional, Tuple, Union, cast

import redis

if TYPE_CHECKING:
    from redis.client import Pipeline

from .encoding import (
    _decode_field_value,
    decode_lazy_field,
)
from .canonical_key import canonical_key_str
from .db_key import DB_key
from .query import Query
from ..fields.auto_field_mixin import AutoFieldMixin
from ..fields.field import Field, VALID_FIELD_TYPES
from ..fields.indexed_field_mixin import IndexedFieldMixin
from ..fields.key_field_mixin import KeyFieldMixin
from ..fields.sorted_field_mixin import SortedFieldMixin
from ..fields.geo_field import GeoField
from ..fields.relationship import Relationship
from ..redis_db import get_REDIS_DB, run_lua
from ..batch import Batch
from ..backends import (
    BACKEND_NAMES,
    ModelSpec,
    RecordId,
    UnitOfWork,
    build_model_spec,
    get_backend,
    validate_spec,
)
from ..backends.redis import RedisHashRow
from ..exceptions import (
    CorruptFieldError,
    ModelException,
    KeyMutationError,
    NeverRecordException,
    SkipSaveException,
)

logger = logging.getLogger("POPOTO.model_base")


def _require_redis(model_class: Any, api: str, why: str) -> None:
    """Refuse a Redis-only API on a model bound to another backend, rather
    than let it read Redis for a record that lives elsewhere (#759 M1b)."""
    if get_backend(model_class).name != "redis":
        from ..backends import BackendCapabilityError

        raise BackendCapabilityError(
            f"{model_class.__name__}.{api} is not available on the "
            f"{get_backend(model_class).name!r} backend ({why})"
        )


async def _off_loop(model_class: Any, fn: Any, /, *args: Any, **kwargs: Any) -> Any:
    """How an ``async_*`` model method runs its sync twin ``fn``.

    A Redis-bound model keeps today's worker thread (``to_thread``), byte for
    byte. A model bound to another backend runs ``fn`` on that backend's
    async twin (#759 M5): on Postgres, ``AsyncPostgresBackend``, whose I/O is
    ``psycopg.AsyncConnection`` on the running loop (no thread).
    """
    from ..backends.routing import non_redis_backend

    backend = non_redis_backend(model_class)
    if backend is None:
        return await to_thread(fn, *args, **kwargs)
    from ..backends.postgres.aio import run_async

    return await run_async(backend, fn, *args, **kwargs)


def _as_uow(pipeline: Any, backend: Any = None) -> "Optional[UnitOfWork]":
    """What a ``pipeline=`` kwarg becomes at the backend seam: a unit of work
    passes through as it is (a Postgres ``transaction()``, #759 M1b), a Redis
    pipeline is wrapped, and no pipeline is ``None``.

    ``backend`` (#759 M5): a ``popoto.batch()`` handed to a non-Redis
    backend's write becomes the batch's Postgres unit of work; handed to a
    Redis write while it holds one, it is refused before anything queues
    (:func:`popoto.batch.join_unit`). Redis writes are otherwise unchanged."""
    if isinstance(pipeline, UnitOfWork):
        return pipeline
    if backend is not None:
        from ..batch import join_unit

        joined = join_unit(pipeline, backend)
        if joined is not None:
            return joined
    return UnitOfWork(pipeline) if pipeline else None


def _joined_batch(pipeline: Any, uow: Any) -> bool:
    """Whether ``uow`` is the Postgres unit a ``popoto.batch()`` ``pipeline``
    joined (#759 M5): the write ran in the batch's transaction, and the
    caller gets the batch back, as a queued Redis write returns it."""
    return isinstance(pipeline, Batch) and uow is not None and uow.pipeline is None


#: Remove one orphan's index memberships, only if its hash is still gone.
#: KEYS[1] is the hash, KEYS[2..] the index keys; ARGV[i] is "s" (set) or
#: "z" (sorted set) for KEYS[i+1]. The EXISTS check inside the script is
#: what makes the purge safe against a concurrent re-create.
PURGE_ORPHAN_LUA = """
if redis.call('EXISTS', KEYS[1]) == 1 then
    return 0
end
local member = KEYS[1]
local removed = 0
for i = 2, #KEYS do
    local kind = ARGV[i - 1]
    if kind == 'z' then
        removed = removed + redis.call('ZREM', KEYS[i], member)
    else
        removed = removed + redis.call('SREM', KEYS[i], member)
    end
end
return removed
"""


global RELATED_MODEL_LOAD_SEQUENCE
RELATED_MODEL_LOAD_SEQUENCE = set()


# Length of hex digest used for index hashes. 16 hex chars = 64 bits,
# sufficient for index key uniqueness within a single model's field combinations.
INDEX_HASH_LENGTH = 16


class RebuildIndexesResult(int):
    """What :meth:`Model.rebuild_indexes` returns: a count that carries detail.

    Subclasses ``int`` deliberately. ``rebuild_indexes()`` returned a bare
    count for its whole history and the documented usage is
    ``count = User.rebuild_indexes()``, so widening the return to a report
    object would break every existing caller. As an ``int`` it still compares,
    formats and arithmetics exactly as before, while carrying the rows the
    rebuild refused to index.

    Attributes:
        diverged_keys: Stored keys skipped because the key derived from the
            row's decoded values disagreed with the key it is stored under.
            Indexing these would name a hash that does not exist (#537/#538).
    """

    def __new__(cls, count: int, diverged_keys=None):
        instance = super().__new__(cls, count)
        instance.diverged_keys = list(diverged_keys or [])
        return instance

    @property
    def diverged_count(self) -> int:
        return len(self.diverged_keys)

    def __str__(self):
        # int does not define __str__ (it inherits object's, which defers to
        # __repr__), so defining __repr__ alone would make f"{count}" render
        # the repr instead of the number it has always rendered.
        return int.__repr__(self)

    def __format__(self, format_spec):
        return int.__format__(self, format_spec)

    def __repr__(self):
        return (
            f"RebuildIndexesResult(indexed={int(self)}, "
            f"diverged={self.diverged_count})"
        )


class ModelOptions:
    """Metadata container for a Model class, analogous to Django's Options.

    Tracks fields, key fields, sorted fields, geo fields, relationships,
    indexes, TTL, and default ordering. Created automatically by
    :class:`ModelBase` during class definition.

    ModelOptions serves as the central registry for all field metadata on a
    Model class. It is created during class definition by the ModelBase
    metaclass and attached as `Model._meta`.

    Design Rationale:
        Rather than repeatedly inspecting class attributes at runtime, all
        field information is collected once during class creation. This
        enables efficient query building and key generation without
        reflection overhead.

    The class tracks several field categories for specialized behavior:
        - key_field_names: Fields that comprise the Redis key (primary key)
        - auto_field_names: Fields with auto-generated values (e.g., UUIDs)
        - sorted_field_names: Fields backed by Redis sorted sets for range queries
        - geo_field_names: Fields using Redis geospatial indexes
        - relationship_field_names: Fields linking to other Model instances

    Attributes:
        model_name: The class name, used as prefix in Redis keys.
        db_class_key: Redis key prefix for this model type.
        db_class_set_key: Redis key for the set tracking all instances.
        explicit_fields: User-defined public fields (no underscore prefix).
        hidden_fields: Private fields (underscore prefix) still persisted.
        filter_query_params_by_field: Maps field names to valid query params.

    Example:
        class Product(Model):
            sku = KeyField()
            price = SortedField()

        Product._meta.key_field_names  # {'sku'}
        Product._meta.sorted_field_names  # {'price'}
    """

    def __init__(self, model_name):
        self.model_name = model_name
        self.db_class_key = DB_key(self.model_name)
        self.db_class_set_key = DB_key("$Class", self.db_class_key)

        self.hidden_fields = dict()
        self.explicit_fields = dict()
        self.key_field_names = set()
        self.auto_field_names = set()
        # self.list_field_names = set()
        # self.set_field_names = set()
        self.relationship_field_names = set()
        self.sorted_field_names = set()
        self.geo_field_names = set()
        self.indexed_field_names = set()
        # todo: should this be a dict of related objects or just a list of field names?
        # self.related_fields = {}  # model becomes graph node

        self.filter_query_params_by_field = dict()  # field_name: set(query_params,..)

        self.abstract = False
        self.unique_together = []
        self.index_together = []
        self.parents = []
        self.auto_created = False
        self.base_meta = None
        self.order_by = None  # Default ordering for queries
        self.ttl = None  # Default TTL in seconds for all instances
        self.indexes = ()  # Tuple of ((field_names,), is_unique) tuples
        # Storage backend (#759): "redis" | "postgres", or None for the
        # process default (POPOTO_BACKEND, else "redis").
        self.backend: Optional[str] = None
        self.mixins: frozenset[str] = frozenset()
        self._spec: "Optional[ModelSpec]" = None

    def add_field(self, field_name: str, field: Field):
        """Register a field with this model's metadata.

        Called during class creation by ModelBase metaclass. Validates the
        field name against naming conventions and categorizes the field
        based on its mixins (KeyFieldMixin, SortedFieldMixin, etc.).

        This method enforces Popoto's "explicit schema" design: every
        persisted attribute must be a Field instance, preventing accidental
        data storage and making the model self-documenting.

        Args:
            field_name: The attribute name for this field.
            field: The Field instance to register.

        Raises:
            ModelException: If field_name doesn't start lowercase, uses a
                reserved name, or is already registered.

        Note:
            Fields starting with underscore are "hidden" - they persist to
            Redis but signal internal/computed data.
        """
        if not field_name[0] == "_" and not field_name[0].islower():
            raise ModelException(
                f"{field_name} field name must start with a lowercase letter."
            )
        elif field_name in ["limit", "order_by", "values"]:
            raise ModelException(
                f"{field_name} is a reserved field name. "
                f"See https://popoto.io/fields/#reserved-field-names"
            )
        elif field_name.startswith("_") and field_name not in self.hidden_fields:
            self.hidden_fields[field_name] = field
        elif field_name not in self.explicit_fields:
            self.explicit_fields[field_name] = field
        else:
            raise ModelException(f"{field_name} is already a Field on the model")

        # Set the field name for expression-based queries
        field.name = field_name

        if isinstance(field, KeyFieldMixin):
            self.key_field_names.add(field_name)
        if isinstance(field, AutoFieldMixin):
            self.auto_field_names.add(field_name)
        if isinstance(field, SortedFieldMixin):
            self.sorted_field_names.add(field_name)
        if isinstance(field, GeoField):
            self.geo_field_names.add(field_name)
        if isinstance(field, IndexedFieldMixin):
            self.indexed_field_names.add(field_name)
        # if isinstance(field, ListField):
        #     self.list_field_names.add(field_name)
        if isinstance(field, Relationship):
            self.relationship_field_names.add(field_name)

        self.filter_query_params_by_field[field_name] = field.get_filter_query_params(
            field_name
        )
        # A field added after the spec was built changes it: rebuild it on
        # next use. (The implicit _auto_key is registered at class creation
        # now, #826, so ordinary models never take this path after import.)
        self._spec = None

    @property
    def spec(self) -> "ModelSpec":
        """This model's backend-neutral :class:`~popoto.backends.ModelSpec`
        (#759), built on first use and rebuilt after :meth:`add_field`."""
        spec = self._spec
        if spec is None:
            spec = self._spec = build_model_spec(self)
        return spec

    @property
    def fields(self) -> dict:
        """All registered fields, both public and hidden.

        Returns:
            Dict mapping field names to Field instances.
        """
        return {**self.explicit_fields, **self.hidden_fields}

    @property
    def field_names(self) -> list:
        """List of all field names on this model.

        Returns:
            List of field name strings.
        """
        return list(self.fields.keys())

    @property
    def db_key_length(self) -> int:
        """Number of segments in the Redis key.

        Redis keys follow the pattern: ClassName:key1:key2:...
        So length is 1 (class name) + number of KeyFields.

        Returns:
            Integer count of key segments.
        """
        return 1 + len(self.key_field_names)

    def get_db_key_index_position(self, field_name: str) -> int:
        """Get the position of a KeyField in the Redis key string.

        KeyFields are sorted alphabetically in the Redis key. This method
        returns the 1-based index (0 is the class name) for extracting
        field values from key strings without loading the full object.

        Args:
            field_name: Name of a KeyField on this model.

        Returns:
            Integer position in the colon-separated Redis key.

        Example:
            # For key "User:alice:123" with KeyFields email, user_id
            _meta.get_db_key_index_position('email')  # 1
            _meta.get_db_key_index_position('user_id')  # 2
        """
        return 1 + sorted(self.key_field_names).index(field_name)

    def get_index_key(self, field_names: tuple) -> str:
        """Generate Redis key for an index."""
        field_key = ":".join(field_names)
        return f"$Index:{self.model_name}:{field_key}"

    def compute_index_hash(self, model_instance, field_names: tuple) -> str:
        """Compute hash of field values for index uniqueness check.

        Returns None if any field value is None (NULL handling: multiple NULLs allowed).

        Values render through ``canonical_key_str`` for the same reason
        ``DB_key`` does: a ``datetime`` inside a ``Meta.indexes`` tuple would
        otherwise hash differently depending on how it decoded (#537/#538).
        Non-datetime values hash exactly as before.
        """
        import hashlib

        values = []
        for field_name in field_names:
            value = getattr(model_instance, field_name, None)
            if value is None:
                return None  # Don't index NULL values (allows multiple NULLs)
            values.append(canonical_key_str(value))
        combined = ":".join(values)
        return hashlib.sha256(combined.encode()).hexdigest()[:INDEX_HASH_LENGTH]

    def compute_index_hash_from_values(
        self, field_names: tuple, field_values: dict
    ) -> str:
        """Compute hash from a dict of field values (for cleanup of old values).

        Returns None if any field value is None.

        Must stay byte-identical to :meth:`compute_index_hash`, which is why it
        renders through the same helper -- this is the cleanup side, and a
        rendering mismatch would leave the old index entry undeleted.
        """
        import hashlib

        values = []
        for field_name in field_names:
            value = field_values.get(field_name)
            if value is None:
                return None
            values.append(canonical_key_str(value))
        combined = ":".join(values)
        return hashlib.sha256(combined.encode()).hexdigest()[:INDEX_HASH_LENGTH]


class ModelBase(type):
    """Metaclass for all Popoto Models.

    ModelBase intercepts class creation to transform Field class attributes
    into a structured metadata registry (ModelOptions). This follows the
    same pattern as Django's ModelBase metaclass.

    Key Responsibilities:
        1. Separate Field instances from methods and private attributes
        2. Build ModelOptions with categorized field metadata
        3. Attach Query interface as class attribute (Model.query)
        4. Enforce the "public attrs must be Fields" constraint

    Design Philosophy:
        By processing fields at class creation time rather than instance
        creation, we pay the introspection cost once. The resulting
        ModelOptions enables O(1) field lookups during save/load operations.

    The metaclass handles inheritance by checking for ModelBase parents,
    allowing the base Model class to skip field processing while all
    subclasses are fully configured.

    Example:
        class User(Model):  # ModelBase.__new__ is called here
            email = KeyField()
            name = Field()

        # After metaclass processing:
        # - User._meta contains ModelOptions with field registry
        # - User.query is a Query instance for this model
        # - User.objects aliases User.query (Django compatibility)
    """

    def __new__(cls, name, bases, attrs, **kwargs):
        # Initialization is only performed for a Model and its subclasses
        parents = [b for b in bases if isinstance(b, ModelBase)]
        if not parents:
            return super().__new__(cls, name, bases, attrs, **kwargs)

        # logger.debug({k: v for k, v in attrs.items() if not k.startswith('__')})
        module = attrs.pop("__module__")
        new_attrs = {"__module__": module}
        attr_meta = attrs.pop("Meta", None)
        options = ModelOptions(name)
        options.parents = parents

        for obj_name, obj in attrs.items():
            if obj_name.startswith("__"):
                # builtin or inherited private vars and methods
                new_attrs[obj_name] = obj

            elif isinstance(obj, Field):
                # save field instance
                # attr will be overwritten as a field.type
                # model will handle this and set default values
                obj.name = obj_name  # Set field name for expression-based queries
                options.add_field(obj_name, obj)
                # Keep Field as class attribute for expression queries (Model.field > value)
                new_attrs[obj_name] = obj

            elif callable(obj) or hasattr(obj, "__func__") or hasattr(obj, "__set__"):
                # a callable method or property
                new_attrs[obj_name] = obj

            elif obj_name.startswith("_"):
                # a private static attr not to be saved in the db
                new_attrs[obj_name] = obj

            else:
                raise ModelException(
                    f"public model attributes must inherit from class Field. "
                    f"Try using a private var (eg. _{obj_name})_"
                )

        # A model without a KeyField is keyed by a hidden AutoKeyField. It is
        # registered here, at class creation, so ``key_field_names`` is right
        # from import time. It used to be added by the first ``__init__``,
        # which left a process that only *loaded* records (``filter``/``all``
        # decode without ``__init__``) with no key field: an edited record
        # saved under the bare class name and its original was deleted
        # (#826). Registered after every declared field, as ``__init__`` did,
        # so field order, the spec and the wire are what they always were;
        # like there, it is metadata only (no class attribute).
        if not options.key_field_names:
            from ..fields.shortcuts import AutoKeyField

            options.add_field("_auto_key", AutoKeyField())

        # todo: handle multiple inheritance
        # for base in parents:
        #     for field_name, field in base.auto_fields.items():
        #         options.add_field(field_name, field)

        new_class = super().__new__(cls, name, bases, new_attrs)

        options.abstract = getattr(attr_meta, "abstract", False)
        options.order_by = getattr(attr_meta, "order_by", None)
        options.ttl = getattr(attr_meta, "ttl", None)
        options.indexes = getattr(attr_meta, "indexes", ())
        # Popoto mixins in the MRO (#759 M2a): a mixin that keeps per-record
        # state (AccessTrackerMixin) needs columns of its own on Postgres.
        options.mixins = frozenset(
            klass.__name__
            for klass in new_class.__mro__
            if klass.__name__.endswith("Mixin")
            and (klass.__module__ or "").startswith(("popoto.", "src.popoto."))
        )

        # Validate order_by field exists
        if options.order_by:
            field_name = options.order_by.lstrip("-")
            if field_name not in options.fields:
                raise ModelException(
                    f"Meta.order_by references '{field_name}' but this field does not exist on {name}"
                )

        # Validate ttl is a positive integer if provided
        if options.ttl is not None and (
            not isinstance(options.ttl, int) or options.ttl <= 0
        ):
            raise ModelException(
                f"Meta.ttl must be a positive integer (seconds), got {options.ttl}"
            )

        # Validate indexes structure
        if options.indexes:
            if not isinstance(options.indexes, (tuple, list)):
                raise ModelException(
                    f"Meta.indexes must be a tuple or list, got {type(options.indexes)}"
                )
            for index in options.indexes:
                if not isinstance(index, (tuple, list)) or len(index) != 2:
                    raise ModelException(
                        f"Each index must be a 2-tuple (field_names, is_unique), got {index}"
                    )
                field_names, is_unique = index
                if not isinstance(field_names, (tuple, list)):
                    raise ModelException(
                        f"Index field names must be a tuple/list, got {type(field_names)}"
                    )
                if not isinstance(is_unique, bool):
                    raise ModelException(
                        f"Index uniqueness flag must be boolean, got {type(is_unique)}"
                    )
                # Validate all field names exist
                for field_name in field_names:
                    if field_name not in options.fields:
                        raise ModelException(
                            f"Unknown field '{field_name}' in Meta.indexes for {name}"
                        )

        # Storage backend (#759, plan §4). Declaration only: a pure static
        # check against the backend's capability table, never a connection
        # (bind() is lazy -- first query or save -- so importing a model
        # module never dials a database).
        options.backend = getattr(attr_meta, "backend", None)
        if options.backend is not None:
            if options.backend not in BACKEND_NAMES:
                raise ModelException(
                    f"Meta.backend must be one of {', '.join(BACKEND_NAMES)}, "
                    f"got {options.backend!r}"
                )
            if not options.abstract:
                validate_spec(options.spec, options.backend)

        options.meta = attr_meta or getattr(new_class, "Meta", None)
        options.base_meta = getattr(new_class, "_meta", None)
        new_class._meta = options
        for _field in options.fields.values():
            # A field that must know its model to refuse a Redis-only call on
            # another backend (DecayingSortedField.rank_decayed, #759 M2a).
            bind_owner = getattr(_field, "_bind_owner", None)
            if bind_owner is not None:
                bind_owner(new_class)
        new_class.objects = new_class.query = Query(new_class)
        return new_class


class Model(metaclass=ModelBase):
    """Base class for all Popoto models providing Redis persistence.

    Define public attributes as :class:`~popoto.Field` instances. The model is
    persisted as a Redis hash at the key ``ClassName:key1:key2:...``.

    Model is the foundation of Popoto's ORM, combining declarative field
    definitions with Django-inspired CRUD operations. Each Model subclass
    maps to a collection of Redis hash maps, with instances identified by
    composite keys derived from KeyField values.

    Storage Architecture:
        - Each instance is stored as a Redis HSET (hash map)
        - The Redis key follows pattern: ClassName:keyfield1:keyfield2:...
        - A Redis SET tracks all keys for each model class (for .all() queries)
        - Specialized fields (Sorted, Geo) maintain secondary indexes

    Key Design Decisions:
        1. **Composite Keys**: Multiple KeyFields combine alphabetically,
           enabling natural multi-column primary keys.

        2. **Auto-Key Fallback**: Models without explicit KeyFields get an
           automatic UUID-based `_auto_key` field, registered when the class
           is created.

        3. **Pipeline Support**: All operations accept an optional Redis
           pipeline for batching multiple operations atomically.

        4. **Relationship Loading**: Related models are loaded eagerly with
           cycle detection to prevent infinite recursion.

    Class Attributes:
        query: A :class:`~popoto.models.query.Query` instance for this model.
        objects: Alias for query (Django compatibility).
        _meta: ModelOptions containing field metadata.

    Instance Attributes:
        _redis_key: The actual Redis key after save (may differ from db_key
            if KeyField values changed).
        _db_content: Cached serialized content from last save.
        obsolete_redis_key: Previous key if KeyFields changed (triggers
            delete of old key on save).

    Example:
        class Article(Model):
            slug = KeyField()
            title = Field(type=str)
            views = SortedField()

        # Create and save
        article = Article(slug="hello-world", title="Hello World")
        article.save()

        # Query
        Article.query.get(slug="hello-world")
        Article.query.filter(views__gte=100, order_by="-views")
    """

    query: Query
    _meta: "ModelOptions"

    def __init__(self, **kwargs):
        """Initialize a model instance with field values.

        Handles the complete initialization sequence:
            1. Apply any base parameters from kwargs
            2. Generate values for AutoFields (e.g., UUIDs); a model with
               no KeyField has its ``_auto_key`` from class creation (#826)
            3. Set field defaults for unspecified fields
            4. Apply kwargs values over defaults
            5. Load related models (with cycle detection)
            6. Validate all field values

        Args:
            **kwargs: Field values to set on the instance. Keys should
                match field names defined on the model class.

        Raises:
            ModelException: If validation fails for any field value.

        Note:
            The instance is not saved to Redis during __init__. Call
            save() to persist, or use Model.create() for atomic
            create-and-save.
        """
        # Quarantine record for fields whose stored bytes could not be
        # decoded (#573). Empty on every healthy instance, so callers can test
        # it without hasattr(). This MUST be the literal first statement of
        # __init__: the defaults loop and the kwargs loop below both call
        # setattr() for every declared field, and __setattr__ clears a field's
        # quarantine on assignment -- initializing it any later would make
        # that clear raise AttributeError on an ordinary Model(name="x").
        self._corrupt_fields: dict[str, bytes] = {}

        # allow init kwargs to set any base parameters
        self.__dict__.update(kwargs)

        # A model without a KeyField already has its _auto_key: ModelBase
        # registers it at class creation (#826).

        # prep AutoKeys with new default ids
        for field in self._meta.fields.values():
            if hasattr(field, "auto") and field.auto:
                field.set_auto_key_value()

        # set defaults (support callable defaults like uuid.uuid4 or dict)
        for field_name, field in self._meta.fields.items():
            default_value = (
                field.default() if callable(field.default) else field.default
            )
            setattr(self, field_name, default_value)

        # set field values from init kwargs
        for field_name in self._meta.fields.keys() & kwargs.keys():
            setattr(self, field_name, kwargs.get(field_name))

        # load relationships
        if len(self._meta.relationship_field_names):
            self._load_relationships()

        # Wrap capped ListField values in CappedListProxy
        from ..fields.shortcuts import ListField, CappedListProxy

        for field_name, field in self._meta.fields.items():
            if isinstance(field, ListField) and field._capped:
                current_value = getattr(self, field_name, None)
                if not isinstance(current_value, CappedListProxy):
                    proxy = CappedListProxy(
                        data=current_value if current_value else [],
                        model_instance=self,
                        field_name=field_name,
                        max_length=field.max_length,
                    )
                    setattr(self, field_name, proxy)

        # Set TTL from Meta.ttl as default if not already set via kwargs
        if not hasattr(self, "_ttl") or self._ttl is None:
            self._ttl = self._meta.ttl
        if not hasattr(self, "_expire_at"):
            self._expire_at = None  # Can be set per-instance as datetime

        # validate initial attributes
        if not self.is_valid(
            null_check=False
        ):  # exclude null, will validate null values on pre-save
            raise ModelException(f"Could not instantiate class {self}")

        self._redis_key = None
        # _db_key used by Redis cannot be known without performance cost
        # _db_key is predicted until synced during save() call
        if None not in [
            getattr(self, key_field_name)
            for key_field_name in self._meta.key_field_names
        ]:
            self._redis_key = self.db_key.redis_key
        self.obsolete_redis_key = (
            None  # to be used when db_key changes between loading and saving the object
        )
        self._db_content = dict()  # empty until synced during save() call
        self._saved_field_values = (
            dict()
        )  # stores field values at last save for proper on_delete cleanup
        self._is_persisted = False  # True after pipeline.execute() confirms write

        # todo: create set of possible custom field keys

    @property
    def pk(self) -> str:
        """The primary key string for this instance.

        Returns the cached Redis key if available, otherwise computes it
        from current KeyField values. Follows Django convention.

        Returns:
            The Redis key string identifying this instance.
        """
        return self._redis_key or self.db_key.redis_key

    @property
    def db_key(self) -> DB_key:
        """Compute the Redis key for this instance.

        The key structure is: ClassName:keyfield1_value:keyfield2_value:...

        KeyField values are sorted alphabetically by field name to ensure
        deterministic key generation. This means the order of KeyField
        definitions doesn't affect the key structure.

        Returns:
            DB_key instance that can be used as a Redis key string.

        Note:
            This property computes the key from current field values. If
            KeyField values change after loading, the computed key differs
            from _redis_key (the original storage location). The save()
            method handles this by deleting the obsolete key.

            Partials are passed to DB_key as *raw values*, not pre-stringified.
            DB_key renders them through ``canonical_key_str``, which is what
            makes a ``datetime`` KeyField's identity the instant rather than
            its decoded representation (#537/#538). Pre-stringifying here would
            canonicalize the ``$KeyF:`` index key while leaving the primary hash
            key raw, and a half-canonicalized keyspace is worse than an
            uncanonicalized one. The ``"None"`` placeholder that
            ``_has_unstable_db_key`` depends on is preserved: a missing
            attribute falls back to the literal string, and a None value
            renders "None" through ``str()``.

        Example:
            class User(Model):
                org = KeyField()
                email = KeyField()

            user = User(org="acme", email="alice@example.com")
            str(user.db_key)  # "User:alice@example.com:acme"
            # Note: 'email' comes before 'org' alphabetically
        """
        return DB_key(
            self._meta.db_class_key,
            [
                getattr(self, key_field_name, "None")
                for key_field_name in sorted(self._meta.key_field_names)
            ],
        )

    def __repr__(self):
        """Return developer-friendly representation with Redis key."""
        return f"<{self.__class__.__name__} Popoto object at {self.db_key.redis_key}>"

    def __str__(self):
        """Return the Redis key as string representation."""
        return str(self.db_key)

    def _has_unstable_db_key(self) -> bool:
        """True if this instance's db_key does not identify a stored record.

        db_key renders a missing KeyField as the literal string "None", so an
        unsaved instance with unset keys collapses onto a placeholder key
        (``U:None``) shared by every other such instance of its class.

        Both conditions are required:

        - *Every* KeyField is None, not merely one of them. A partially-set
          key still addresses one specific record, and ``KeyField(null=True)``
          makes None a legitimate stored key component -- typically paired
          with an AutoKeyField, whose generated value keeps the key unique.
          Treating any single None KeyField as transient would wrongly make
          those persisted records equal only to themselves.
        - ``_redis_key is None`` -- never assigned a concrete key by save().

        Reads values via getattr, not ``self._meta.fields.get(name)``, which
        returns the Field descriptor and is never None.

        Known edge case: a model whose entire key is nullable and which has
        no AutoKeyField can persist a single all-None-key record. Reloading
        it re-runs __init__, which leaves _redis_key None (it is only set
        when no KeyField is None), so two loaded copies of that one record
        compare by identity rather than db_key.
        """
        if self._redis_key is not None:
            return False
        return all(
            getattr(self, key_field_name, None) is None
            for key_field_name in self._meta.key_field_names
        )

    def __eq__(self, other):
        """Compare instances by their Redis key identity.

        Two instances are equal if they have the same class and the same
        Redis key (derived from KeyField values). This is identity equality,
        not value equality.

        Special Cases:
            - A never-saved instance whose KeyFields are all None is only
              equal to itself (object-identity check), since its db_key is a
              placeholder shared class-wide.
            - Different classes are never equal, even with same key structure.

        Args:
            other: Another object to compare against.

        Returns:
            True if same class and same db_key, False otherwise.

        Note:
            For full value comparison across all fields, compare the
            serialized field dictionaries directly rather than using ==.
        """
        try:
            if not isinstance(other, self.__class__):
                return False
            # A never-saved instance with unset KeyFields has no stable
            # identity: its db_key is a placeholder shared by every other such
            # instance of its class. Compare by object identity so it is equal
            # only to itself. See _has_unstable_db_key.
            if self._has_unstable_db_key() or other._has_unstable_db_key():
                return self is other
            return self.db_key == other.db_key
        except (AttributeError, TypeError):
            return False

    def __hash__(self):
        """Hash by Redis key identity, consistent with __eq__.

        Defining __eq__ without __hash__ sets __hash__ to None, which made
        every model unhashable -- ``{User(name="a")}`` raised TypeError, so
        instances could not be used in sets or as dict keys.

        Instances that __eq__ compares by db_key hash by db_key, so equal
        instances hash equally. Instances __eq__ treats as identity-only (a
        never-saved, all-None key) raise TypeError rather than hashing by
        id(): their db_key is a class-wide placeholder that becomes a real
        key on save, and an id()-based hash would silently change at that
        point, corrupting any set or dict already holding them. This mirrors
        Django, which raises for instances with no primary key.

        KeyFields are immutable once saved (see KeyMutationError), so a
        stored instance's hash is stable for its lifetime.

        Raises:
            TypeError: If the instance has never been saved and all of its
                KeyFields are None.
        """
        if self._has_unstable_db_key():
            raise TypeError(
                f"{self.__class__.__name__} instance is unhashable until it has "
                f"a key: all KeyFields "
                f"({', '.join(sorted(self._meta.key_field_names))}) are None and "
                f"it has never been saved. Set a KeyField value or save it first."
            )
        return hash(self.db_key.redis_key)

    def __getattribute__(self, name):
        """Get attribute with lazy field loading support.

        For lazily-loaded model instances (created via decode_popoto_model_hashmap
        with lazy=True), field values are decoded from msgpack on first access.
        This reduces deserialization overhead when only a subset of fields are used.

        The lazy loading mechanism:
            1. Check if instance has _lazy_fields (lazy-loaded from Redis)
            2. If the field hasn't been decoded yet, decode and cache it
            3. Return the cached decoded value

        Args:
            name: Attribute name to retrieve.

        Returns:
            The attribute value, decoded from msgpack if lazy-loaded.
        """
        # Use object.__getattribute__ to avoid recursion
        try:
            lazy_fields = object.__getattribute__(self, "_lazy_fields")
        except AttributeError:
            # Not a lazy instance, use normal attribute access
            return object.__getattribute__(self, name)

        # Check if this is a lazy field that needs decoding
        if name in lazy_fields:
            decoded_fields = object.__getattribute__(self, "_decoded_fields")
            if name not in decoded_fields:
                # Decode and cache the field value through the guarded seam
                # (#573). decode_lazy_field() itself stays 1-arg and unchanged
                # for callers that have no model instance to quarantine onto
                # (recipes/memory_lifecycle.py); the wrapping happens here,
                # where self can supply type(self), name and _redis_key.
                decoded_ok, decoded_value = _decode_field_value(
                    type(self),
                    name,
                    lazy_fields[name],
                    object.__getattribute__(self, "_redis_key"),
                )
                if not decoded_ok:
                    # Quarantined: record the raw bytes and cache the declared
                    # default. Caching is what makes the warning fire once per
                    # decode rather than once per attribute read.
                    try:
                        object.__getattribute__(self, "_corrupt_fields")[
                            name
                        ] = decoded_value
                    except AttributeError:  # pragma: no cover - defensive
                        pass
                    field = type(self)._meta.fields.get(name)
                    if field is None:
                        decoded_value = None
                    elif callable(field.default):
                        decoded_value = field.default()
                    else:
                        decoded_value = field.default
                decoded_fields[name] = decoded_value
            return decoded_fields[name]

        # For non-field attributes or already decoded fields, use normal access
        return object.__getattribute__(self, name)

    def __setattr__(self, name, value):
        """Set attribute with lazy field cache update.

        When setting a field value on a lazy-loaded instance, update the
        decoded fields cache to ensure consistency.

        Args:
            name: Attribute name to set.
            value: Value to assign.
        """
        # Check if this is a lazy instance and we're setting a lazy field
        try:
            lazy_fields = object.__getattribute__(self, "_lazy_fields")
            if name in lazy_fields:
                # Assigning a value repairs a quarantined field (#573). The
                # clear MUST be here, inside the lazy branch and before its
                # return: quarantine is created on lazy instances by
                # __getattribute__'s decode above, and this branch returns
                # early for every name in _lazy_fields -- a clear placed after
                # it would never run and `obj.field = value; obj.save()` would
                # raise CorruptFieldError forever on a lazily-loaded row.
                if not object.__getattribute__(self, "__dict__").get(
                    "_quarantine_clear_suppressed"
                ):
                    try:
                        object.__getattribute__(self, "_corrupt_fields").pop(name, None)
                    except AttributeError:
                        pass
                decoded_fields = object.__getattribute__(self, "_decoded_fields")
                decoded_fields[name] = value
                return
        except AttributeError:
            pass

        # Same quarantine clear on the normal (eager instance) path. Guarded
        # because __init__ and Model construction paths assign attributes, and
        # _corrupt_fields may not exist yet on an instance built by other
        # means. "_quarantine_clear_suppressed" is set by pre_save()'s
        # format-round-trip loop, which re-assigns every field with its own
        # value and must not be mistaken for a repair (#573).
        if not object.__getattribute__(self, "__dict__").get(
            "_quarantine_clear_suppressed"
        ):
            try:
                object.__getattribute__(self, "_corrupt_fields").pop(name, None)
            except AttributeError:
                pass

        # Normal attribute setting
        object.__setattr__(self, name, value)

    # @property
    # def field_names(self):
    #     return [
    #         k for k, v in self.__dict__.items()
    #         if all([not k.startswith("_"), k + "_meta" in self.__dict__])
    #     ]

    def is_valid(self, null_check: bool = True) -> bool:
        """Validate all field values against their field constraints.

        Performs comprehensive validation including:
            - Type checking (coerces compatible types when possible)
            - Null/None checking for non-nullable fields
            - String max_length enforcement
            - Field-specific validation via Field.is_valid()
            - Mutual exclusion of ttl and expire_at

        Args:
            null_check: If False, skip null validation. Useful during
                initialization when required fields may not yet be set.

        Returns:
            True if all validations pass, False otherwise.

        Note:
            Validation errors are logged but not raised. Check logs for
            details when is_valid() returns False. This design allows
            batch validation without exception handling complexity.
        """

        # Check TTL/expire_at mutual exclusion (model-level, not per-field)
        if self._ttl and self._expire_at:
            raise ModelException("Can set either ttl and expire_at. Not both.")

        # Single pass over all fields with cached lookups
        for field_name, field in self._meta.fields.items():
            value = getattr(self, field_name)

            # Type coercion: convert compatible types before validation
            # Skip coercion for Relationship fields — they handle their own
            # validation and legitimately hold str redis_key values when
            # lazy-loaded from Redis.
            from ..fields.relationship import Relationship

            from ..fields.shortcuts import CappedListProxy

            if (
                value is not None
                and not isinstance(value, field.type)
                and not isinstance(field, Relationship)
                and not isinstance(value, CappedListProxy)
            ):
                try:
                    if field.type in VALID_FIELD_TYPES:
                        coerced = field.type(value)
                        setattr(self, field_name, coerced)
                        value = coerced
                    if not isinstance(value, field.type):
                        raise TypeError(
                            f"Expected {field_name} to be type {field.type}. "
                            f"It is type {type(value)}"
                        )
                except TypeError as e:
                    logger.error(
                        f"{str(e)} \n Change the value or modify type on {self.__class__.__name__}.{field_name}"
                    )
                    return False

            # Field-level validation (handles null check, type check, max_length, etc.)
            field_class = field.__class__
            if not field_class.is_valid(field, value, null_check=null_check):
                logger.error(f"Validation on [{field_name}] Field failed")
                return False

        return True

    def _load_relationships(self) -> None:
        """Resolve each ``Relationship`` key string to its instance, guarded
        against cycles by ``RELATED_MODEL_LOAD_SEQUENCE``.

        What ``__init__`` does when a Redis read decodes eagerly (``get``,
        ``get_many``); a decoded-row backend's eager reads call it too
        (``hydrate_decoded_row(eager=True)``, #759 M1.1). Lazy reads leave the
        key string in place.
        """
        global RELATED_MODEL_LOAD_SEQUENCE
        is_parent_model = len(RELATED_MODEL_LOAD_SEQUENCE) == 0
        for field_name in self._meta.relationship_field_names:
            if f"{self.__class__.__name__}.{field_name}" in RELATED_MODEL_LOAD_SEQUENCE:
                continue
            RELATED_MODEL_LOAD_SEQUENCE.add(f"{self.__class__.__name__}.{field_name}")

            field_value = getattr(self, field_name)
            if isinstance(field_value, Model):
                setattr(self, field_name, field_value)
            elif isinstance(field_value, str):
                setattr(
                    self,
                    field_name,
                    self._meta.fields[field_name].model.query.get(
                        redis_key=field_value
                    ),
                )

            # todo: lazy load the instance from the db
            elif not field_value:
                setattr(self, field_name, None)
            else:
                raise ModelException(
                    f"{field_name} expects model instance or redis_key"
                )
        if is_parent_model:
            RELATED_MODEL_LOAD_SEQUENCE = set()

    def _backend_unique_conflict(self, pipeline: Any = None) -> Optional[str]:
        """``pre_save``'s two uniqueness reads -- unique ``Meta.indexes``
        tuples, then unique fields -- through the model's (non-Redis)
        backend's ``select`` (#759 M1.1). Returns the message Redis raises for
        the first conflict, or ``None``.

        When the save was handed a unit of work that already holds a
        connection (a ``transaction()``, or a ``popoto.batch()`` with a
        Postgres write in it), the reads run on that connection (#776): a
        second checkout could never be served once every pooled connection
        is held by such a unit, and it would read committed state rather
        than the unit's own -- a holder the unit deleted would still
        conflict, and a value the unit just claimed would not. The backend's
        ``UNIQUE`` index stays the authority for a concurrent unit's
        uncommitted claim, which no read can see.

        A tuple with a ``None`` in it is skipped (NULLs are distinct), as is
        a value that is ``None``. A sole key field or an auto field is not
        read: the first conflicts only with its own record (an upsert), and
        the second is a generated UUID whose UNIQUE index stays the backstop.
        """
        from ..backends import And, Cond, Op, QueryPlan
        from ..batch import open_unit_of

        backend = get_backend(type(self))
        spec = self._meta.spec
        own = {key for key in (self._redis_key, self.db_key.redis_key) if key}
        unit = open_unit_of(pipeline, backend)
        on_unit = {"uow": unit} if unit is not None else {}

        def taken(conds: "list[Any]") -> bool:
            where = conds[0] if len(conds) == 1 else And(tuple(conds))
            rows = backend.select(
                spec, QueryPlan(where=where, limit=len(own) + 1, project=()), **on_unit
            )
            return any(row["_id"].canonical not in own for row in rows)

        indexes: "tuple[tuple[Any, bool], ...]" = tuple(self._meta.indexes)
        for field_names, is_unique in indexes:
            if not is_unique:
                continue
            values = [getattr(self, name, None) for name in field_names]
            if any(value is None for value in values):
                continue
            if taken([Cond(n, Op.EXACT, v) for n, v in zip(field_names, values)]):
                shown = ", ".join(str(getattr(self, name)) for name in field_names)
                return (
                    f"Unique index violation on {field_names}: ({shown}) already exists"
                )

        sole_key = (
            next(iter(self._meta.key_field_names))
            if len(self._meta.key_field_names) == 1
            else None
        )
        for field_name, field in self._meta.fields.items():
            if not getattr(field, "unique", False):
                continue
            if field_name == sole_key or field_name in self._meta.auto_field_names:
                continue
            value = getattr(self, field_name)
            if value is None:
                continue
            if taken([Cond(field_name, Op.EXACT, value)]):
                return (
                    f"Unique constraint violated: {field_name}={value} "
                    f"already exists on another instance"
                )
        return None

    def pre_save(
        self,
        pipeline: redis.client.Pipeline = None,
        ignore_errors: bool = False,
        skip_auto_now: bool = False,
        update_fields: list = None,
        **kwargs,
    ):
        """Prepare instance for saving by validating and formatting fields.

        Called automatically by save(). Runs full validation and applies
        any field-specific formatting (via Field.format_value_pre_save).

        Args:
            pipeline: Optional Redis pipeline for batched operations.
            ignore_errors: If True, log validation errors instead of raising.
            skip_auto_now: If True, suppress auto_now timestamp updates.
            update_fields: Optional list of field names to validate/format.
                When provided, only listed fields are processed (partial save).
                When None, all fields are processed (full save).
            **kwargs: Additional arguments passed to field formatters.

        Returns:
            The pipeline if provided, True on success, or False on
            validation failure with ignore_errors=True.

        Raises:
            ModelException: If validation fails and ignore_errors=False,
                or if update_fields contains unknown field names.
        """
        if update_fields is not None:
            # Partial save: only validate and format listed fields
            #
            # #573: this loop re-assigns each listed field with its own
            # formatted value, same as the full-save round-trip loop below --
            # __setattr__ clears a field's quarantine on assignment, so
            # without the suppression an update_fields save targeting the
            # *corrupted* field itself would silently drop its own
            # quarantine record here, before _raise_if_quarantine_blocks ever
            # runs, and go on to overwrite the preserved raw bytes with the
            # packed declared default -- the exact silent-overwrite this
            # guard exists to prevent, just reached through the partial-save
            # path instead of the full one.
            self.__dict__["_quarantine_clear_suppressed"] = True
            try:
                for field_name in update_fields:
                    if field_name not in self._meta.fields:
                        raise ModelException(
                            f"Unknown field '{field_name}' in update_fields"
                        )
                    field = self._meta.fields[field_name]
                    setattr(
                        self,
                        field_name,
                        field.format_value_pre_save(
                            getattr(self, field_name),
                            skip_auto_now=skip_auto_now,
                        ),
                    )
            finally:
                self.__dict__.pop("_quarantine_clear_suppressed", None)
            return pipeline if pipeline else True

        # Full save path (existing behavior, unchanged)
        if not self.is_valid():
            error_message = "Model instance parameters invalid. Failed to save."
            if ignore_errors:
                logger.error(error_message)
            else:
                raise ModelException(error_message)
            return False

        # On any other backend the same two uniqueness reads go through the
        # backend's own select (#759 M1.1): the same check, the same text, at
        # the same point -- before any write. The backend's UNIQUE indexes
        # remain the authority for a write that races past this read.
        if (
            self._meta.indexes
            or any(getattr(f, "unique", False) for f in self._meta.fields.values())
        ) and get_backend(type(self)).name != "redis":
            error_message = self._backend_unique_conflict(pipeline)
            if error_message is None:
                pass
            elif ignore_errors:
                logger.error(error_message)
                return False
            else:
                raise ModelException(error_message)
            _unique_reads_on_redis = False
        else:
            _unique_reads_on_redis = True

        # Check unique indexes
        for field_names, is_unique in self._meta.indexes:
            if not _unique_reads_on_redis:
                break
            if not is_unique:
                continue  # Only check unique indexes

            index_key = self._meta.get_index_key(tuple(field_names))
            index_hash = self._meta.compute_index_hash(self, tuple(field_names))

            # Skip NULL values (multiple NULLs allowed per SQL standard)
            if index_hash is None:
                continue

            # Check if hash exists in Redis HASH
            existing_key = get_REDIS_DB().hget(index_key, index_hash)
            if existing_key:
                existing_key_str = (
                    existing_key.decode()
                    if isinstance(existing_key, bytes)
                    else existing_key
                )
                # Skip self if updating (same db_key)
                if self._redis_key and existing_key_str == self._redis_key:
                    continue
                if existing_key_str == self.db_key.redis_key:
                    continue

                field_values = [str(getattr(self, f)) for f in field_names]
                error_message = (
                    f"Unique index violation on {field_names}: "
                    f"({', '.join(field_values)}) already exists"
                )
                if ignore_errors:
                    logger.error(error_message)
                    return False
                else:
                    raise ModelException(error_message)

        # Check unique field constraints (individual fields with unique=True)
        # Uses SCARD + SISMEMBER instead of SMEMBERS for ~20x faster lookups.
        # Redis only: another backend ran the same check above through its
        # own select, and reading Redis sets here would consult the wrong
        # store (#759 M1b, M1.1).
        for field_name, field in self._meta.fields.items():
            if not _unique_reads_on_redis:
                break
            if not getattr(field, "unique", False):
                continue
            field_value = getattr(self, field_name)
            if field_value is None:
                continue
            unique_set_key = DB_key(
                field.get_special_use_field_db_key(self, field_name), field_value
            )
            set_size = get_REDIS_DB().scard(unique_set_key.redis_key)
            if set_size == 0:
                continue
            own_key = self.db_key.redis_key
            own_key_bytes = own_key.encode() if isinstance(own_key, str) else own_key
            is_self = get_REDIS_DB().sismember(unique_set_key.redis_key, own_key_bytes)
            if set_size > 1 or (set_size == 1 and not is_self):
                error_message = (
                    f"Unique constraint violated: {field_name}={field_value} "
                    f"already exists on another instance"
                )
                if ignore_errors:
                    logger.error(error_message)
                    return False
                else:
                    raise ModelException(error_message)

        # run any necessary formatting on field data before saving
        #
        # #573: this loop re-assigns every field with its own formatted value.
        # __setattr__ clears a field's quarantine on assignment -- that clear
        # is the documented *user* repair (obj.field = value), not an internal
        # round-trip -- so without the suppression below this loop would erase
        # every quarantine record on its way into save() and the
        # CorruptFieldError guard would never fire. Worse on a lazy instance:
        # the getattr() inside the loop is the first access, so it *creates*
        # the quarantine and the setattr in the same iteration would drop it.
        # Anything the caller genuinely repaired before save() was already
        # popped from _corrupt_fields and is unaffected either way.
        self.__dict__["_quarantine_clear_suppressed"] = True
        try:
            for field_name, field in self._meta.fields.items():
                setattr(
                    self,
                    field_name,
                    field.format_value_pre_save(
                        getattr(self, field_name),
                        skip_auto_now=skip_auto_now,
                    ),
                )
        finally:
            self.__dict__.pop("_quarantine_clear_suppressed", None)
        return pipeline if pipeline else True

    def _raise_if_quarantine_blocks(self, validate_names: Iterable[str]) -> None:
        """Refuse a write that would overwrite quarantined field bytes (#573).

        Called from ``save()`` **after** ``encode_popoto_model_obj()`` and
        **before** any Redis command is issued. The placement is load-bearing:
        on a lazily-loaded instance the quarantine does not exist when
        ``save()`` starts, because ``encode_popoto_model_obj``'s own
        ``getattr(obj, field_name)`` loop is the first *access* that creates
        it. A pre-encode check reads an empty dict, passes, and the following
        ``HSET`` writes the packed declared default over the preserved corrupt
        bytes -- silent data loss on the default (``lazy=True``) query path.

        The refusal is scoped to the fields actually being written:
        ``save(update_fields=["last_seen"])`` on a row whose *unrelated* field
        is poisoned still succeeds, because ``save()`` filters the mapping down
        to ``update_fields`` and that write never touches the poisoned field.
        A full save (``update_fields=None``) writes every field and keeps the
        strict behaviour.

        Non-declared entries -- stray hash fields, undecodable field names --
        never block: they are not in the mapping, so ``HSET`` leaves them
        physically untouched.

        Args:
            validate_names: The field names this save will write
                (``update_fields``, or every declared field for a full save).

        Raises:
            CorruptFieldError: if any of them is still quarantined.
        """
        corrupt = getattr(self, "_corrupt_fields", None)
        if not corrupt:
            return
        blocking = sorted(set(corrupt) & set(validate_names))
        if not blocking:
            return
        raise CorruptFieldError(
            f"Refusing to save {type(self).__name__} "
            f"({self._redis_key or self.db_key.redis_key}): "
            f"{blocking} could not be decoded from storage and would be "
            f"overwritten with their declared defaults. The raw bytes are "
            f"preserved in Redis. Repair with `obj.{blocking[0]} = <value>` "
            f"then save(), or write only unaffected fields with "
            f"save(update_fields=[...])."
        )

    def save(
        self,
        pipeline: "Pipeline" = None,
        ignore_errors: bool = False,
        skip_auto_now: bool = False,
        update_fields: list = None,
        migrate_key: bool = False,
        skip_write_filter: bool = False,
        **kwargs,
    ) -> Union["Pipeline", int, bool]:
        """Persist the model instance to Redis.

        Executes the complete save workflow:
            0. Never-record firewall, if the model carries NeverRecordMixin
               (runs first, before every step below -- see below)
            1. Validate and format field values (pre_save)
            2. Serialize instance to Redis hash map
            3. Store hash map with HSET command
            4. Add key to model's class set (for .all() queries)
            5. Handle key migration if KeyFields changed
            6. Trigger Field.on_save() hooks for secondary indexes

        Gate order note (#561): a model carrying
        :class:`~popoto.privacy.never_record.NeverRecordMixin` is scanned for
        credential-shaped and off-the-record content BEFORE the write filter
        and before pre_save(). A blocked save returns False and writes
        nothing -- no hash, no index, no BM25 posting, no embedding call.
        That ordering is the guarantee, so do not move the check later.
        Disable deploy-wide with POPOTO_NEVER_RECORD_DISABLE=1.

        Args:
            pipeline: Optional Redis pipeline for atomic batch operations.
                When provided, commands are queued but not executed - caller
                must call pipeline.execute().
            ignore_errors: If True, log validation errors and return False
                instead of raising ModelException.
            skip_auto_now: If True, suppress auto_now timestamp updates.
            update_fields: Optional list of field names for partial save.
                When provided, only listed fields are serialized, validated,
                and indexed. None means full save (default behavior).
                Empty list is a no-op.
            migrate_key: If True, allow KeyField value changes (key migration).
                By default, changing a KeyField value after initial save raises
                KeyMutationError to prevent accidental identity changes.
            skip_write_filter: If True, bypass WriteFilterMixin's write gate
                (the SkipSaveException check) for this call, so the save
                proceeds even if it would otherwise be rejected by the
                model's write filter. Default False preserves today's
                behavior exactly (gate is honored). CAUTION: save() accepts
                arbitrary **kwargs, so a misspelled keyword such as
                skip_write_filtr=True is silently absorbed into **kwargs and
                has NO effect -- the gate remains enforced with no error or
                warning. Double-check the spelling at call sites that rely
                on this flag.
            **kwargs: Passed to field on_save hooks.

        Returns:
            - If pipeline: The pipeline with queued commands
            - If no pipeline: Redis HSET response (number of fields set)
            - On error with ignore_errors: False

        Raises:
            KeyMutationError: If a KeyField value has changed since last save
                and migrate_key is not True.

        Note:
            When KeyField values change between load and save, the old Redis
            key is automatically deleted. This enables "rename" operations
            while maintaining data integrity.

            When no pipeline is provided, save() uses an internal pipeline
            and calls execute() before returning. This guarantees that all
            index writes are visible to subsequent filter() calls. When an
            external pipeline is provided, index writes are queued but NOT
            flushed -- the caller must call pipeline.execute() before
            querying, or filter() may miss the saved record.

        Example:
            # Single save (immediately queryable after return)
            user.save()

            # Batched saves (NOT queryable until execute)
            pipe = redis.pipeline()
            user1.save(pipeline=pipe)
            user2.save(pipeline=pipe)
            pipe.execute()  # indexes now visible to filter()

            # Partial save (only update specific fields)
            user.name = "new_name"
            user.save(update_fields=["name"])

            # Key migration (intentional identity change)
            instance.name = "new_key_value"
            instance.save(migrate_key=True)
        """

        # Handle update_fields empty list as no-op
        if update_fields is not None and len(update_fields) == 0:
            return pipeline or 0

        # Immutability guard: prevent accidental KeyField mutation
        # Only fires when _saved_field_values is populated (loaded from DB or
        # previously saved) and migrate_key is not explicitly True.
        if not migrate_key and self._saved_field_values:
            for key_field_name in self._meta.key_field_names:
                # Skip auto key fields -- they are set once and never change
                if key_field_name in self._meta.auto_field_names:
                    continue
                old_value = self._saved_field_values.get(key_field_name)
                new_value = getattr(self, key_field_name, None)
                if old_value is not None and old_value != new_value:
                    raise KeyMutationError(
                        f"Cannot change KeyField '{key_field_name}' from "
                        f"'{old_value}' to '{new_value}' without "
                        f"migrate_key=True. KeyField values form the model's "
                        f"Redis identity and cannot be changed accidentally."
                    )

        # NeverRecordMixin: the never-record firewall (#561). Runs BEFORE the
        # write filter and before pre_save(), so blocked content is never
        # serialized, never HSET, and never reaches an index, BM25 tokenizer,
        # embedding provider, or co-occurrence edge. This ordering is the
        # whole guarantee -- do not move it below pre_save().
        from ..fields.constants import Defaults
        from ..privacy.never_record import NeverRecordMixin

        if isinstance(self, NeverRecordMixin) and Defaults.NEVER_RECORD_ENABLED:
            try:
                self._check_never_record(pipeline=pipeline)
            except NeverRecordException:
                return pipeline if pipeline else False

        # WriteFilterMixin: check write filter before any save work
        from ..fields.write_filter import WriteFilterMixin

        if isinstance(self, WriteFilterMixin) and not skip_write_filter:
            try:
                self._check_write_filter()
            except SkipSaveException:
                return pipeline if pipeline else False

        # EventStreamMixin: detect create vs update before persistence
        # _db_content is {} on fresh instances, populated after first save
        from ..fields.event_stream import EventStreamMixin

        _is_create = isinstance(self, EventStreamMixin) and not self._db_content

        pipeline_or_success = self.pre_save(
            pipeline=pipeline,
            ignore_errors=ignore_errors,
            skip_auto_now=skip_auto_now,
            update_fields=update_fields,
            **kwargs,
        )
        if not pipeline_or_success:
            return pipeline or False
        elif pipeline:
            pipeline = pipeline_or_success

        # The field pre-save validation hook: the last chance to refuse a save
        # before ANY write is issued or queued (#588 plan D5). ONE site,
        # deliberately: the
        # two eager indexed-field loops both sit inside the `else:` arm of an
        # external-pipeline test that has already returned by then, so a
        # per-loop dispatch would skip every caller-supplied-pipeline save --
        # including SupersessionProtocol.save_and_supersede's own (#588
        # round-2 B1).
        #
        # Placed AFTER the pre_save gate rather than at the top of save(): the
        # never-record firewall, the write filter, and pre_save's own early
        # return all *decline* a save by returning rather than raising, and a
        # declined save must not raise on its way out. Declining comes first,
        # validating second.
        _validate_names = (
            update_fields if update_fields is not None else self._meta.fields.keys()
        )
        # Check every constraint before any of this save's writes are queued.
        # The key field hooks record claims only as their SADDs are queued.
        if isinstance(pipeline, Batch) and pipeline._unique_key_owners:
            for field_name in self._meta.key_field_names:
                field = self._meta.fields[field_name]
                if not field.unique:
                    continue
                value = getattr(self, field_name)
                index = DB_key(
                    field.get_special_use_field_db_key(self, field_name), value
                )
                owner = pipeline._unique_key_owners.get(index.redis_key)
                if owner is None or owner == self.db_key.redis_key:
                    continue
                if migrate_key and owner == self._redis_key:
                    continue
                message = (
                    f"Unique constraint violated: {field_name}={value} "
                    f"already exists on another instance"
                )
                if ignore_errors:
                    logger.error(message)
                    return pipeline
                raise ModelException(message)
        for field_name in _validate_names:
            self._meta.fields[field_name].pre_save_validate(
                self,
                field_name=field_name,
                field_value=getattr(self, field_name),
                # #776: a check that reads (ValidityField's stored valid_from)
                # runs on this save's unit of work, if it holds a connection.
                pipeline=pipeline,
                **kwargs,
            )

        # Storage moved to RedisBackend.save (#759 M1a). What stays here is
        # above the seam: the gates before it, and the write-filter tag and
        # event-stream XADD after it, which the moved body used to issue last
        # on each path -- so they still run at exactly that point.
        backend = get_backend(type(self))
        uow = _as_uow(pipeline, backend)
        # A popoto.batch() a Postgres model joined is that backend's unit of
        # work (#759 M5), not a queue: the post-save effects below run as
        # they do for a transaction(), and the batch is what save returns.
        joined = _joined_batch(pipeline, uow)
        queued = isinstance(pipeline, redis.client.Pipeline) and not joined
        previous_key = self._redis_key
        # EventStreamMixin on a non-Redis backend (#759 M5): the mutation
        # entry is handed to the save, which appends it in its own
        # transaction -- the record and its entry commit or roll back
        # together. On Redis the XADD follows the save, below.
        native_stream = isinstance(self, EventStreamMixin) and backend.name != "redis"
        stream_kwargs = (
            {
                "stream_entries": self._native_stream_entries(
                    "create" if _is_create else "update",
                    update_fields=update_fields,
                    strict=pipeline is not None,
                )
            }
            if native_stream
            else {}
        )
        outcome = backend.save(
            self,
            fields=update_fields,
            previous_id=(
                RecordId.from_key(self._meta.model_name, previous_key)
                if previous_key
                else None
            ),
            uow=uow,
            ignore_errors=ignore_errors,
            **stream_kwargs,
            **kwargs,
        )
        result = pipeline if joined else outcome.result
        mutation_kwargs = (
            {"update_fields": update_fields} if update_fields is not None else {}
        )
        # Every Redis side effect of the save below runs at the same point
        # on each path: queued on a Redis pipeline (one MULTI/EXEC with the
        # write); registered on a Postgres unit of work's after_commit hook,
        # so it runs once that transaction commits and never for a rolled
        # back write (#759 M4b B2); otherwise immediately, which is after the
        # save's own commit. (A non-Redis model's stream entry is no longer
        # one of them: it went into the save itself, above -- #759 M5.)
        after_commit = getattr(uow, "after_commit", None)
        # WriteFilterMixin: tag priority after successful save
        if isinstance(self, WriteFilterMixin):
            if queued:
                self._tag_priority(pipeline=result)
            elif after_commit is not None:
                after_commit(self._tag_priority)
            else:
                self._tag_priority()
        # EventStreamMixin: log mutation after successful save
        if isinstance(self, EventStreamMixin) and not native_stream:
            _op = "create" if _is_create else "update"
            if queued:
                self._xadd_mutation(_op, pipeline=result, **mutation_kwargs)
            else:
                self._xadd_mutation(_op, **mutation_kwargs)
        return result

    @classmethod
    def create(
        cls,
        pipeline: "Pipeline" = None,
        **kwargs,
    ) -> Union["Pipeline", "Model"]:
        """Create a new instance, save it to Redis, and return it.

        Convenience method combining instantiation and save() in one call.
        Useful when you don't need to modify the instance before persisting.

        Args:
            pipeline: Optional Redis pipeline for batch operations.
            **kwargs: Field values passed to __init__.

        Returns:
            - If pipeline: The pipeline with queued commands
            - If no pipeline: The saved model instance

        Example:
            user = User.create(email="test@example.com", name="Test")
        """
        instance = cls(**kwargs)
        pipeline_or_db_response = instance.save(pipeline=pipeline)
        return pipeline_or_db_response if pipeline else instance

    @classmethod
    def get_or_create(cls, defaults: dict = None, **lookup) -> Tuple["Model", bool]:
        """
        Look up an object by lookup kwargs. If not found, create it with
        lookup + defaults.

        Args:
            defaults: Field values to use only when creating (not for lookup)
            **lookup: Field values to use for lookup AND creation

        Returns:
            (instance, created) tuple where created is True if object was created

        Example:
            user, created = User.get_or_create(
                email="alice@example.com",
                defaults={'name': 'Alice', 'role': 'member'}
            )
        """
        # 1. Try to get existing
        instance = cls.query.get(**lookup)
        if instance:
            return instance, False

        # 2. Create if missing
        create_kwargs = {**lookup}
        if defaults:
            create_kwargs.update(defaults)

        try:
            instance = cls.create(**create_kwargs)
            return instance, True
        except ModelException as e:
            # Race condition: another process created it between get and create
            # Retry get once
            if "unique" in str(e).lower() or "already exists" in str(e).lower():
                instance = cls.query.get(**lookup)
                if instance:
                    return instance, False
            raise  # Re-raise if not a uniqueness issue or retry failed

    @classmethod
    def update_or_create(cls, defaults: dict = None, **lookup) -> Tuple["Model", bool]:
        """
        Look up an object by lookup kwargs. If found, update it with defaults
        and save. If not found, create with lookup + defaults.

        Args:
            defaults: Field values to update (if exists) or use for creation
            **lookup: Field values to use for lookup AND creation

        Returns:
            (instance, created) tuple where created is True if object was created

        Example:
            tracker, created = Tracker.update_or_create(
                session_id=session_id,
                defaults={'last_seen': datetime.now()}
            )
        """
        defaults = defaults or {}

        # 1. Try to get existing
        instance = cls.query.get(**lookup)
        if instance:
            # 2a. Update existing with defaults
            for key, value in defaults.items():
                setattr(instance, key, value)
            instance.save()
            return instance, False

        # 2b. Create if missing
        create_kwargs = {**lookup, **defaults}

        try:
            instance = cls.create(**create_kwargs)
            return instance, True
        except ModelException as e:
            # Race condition: retry as get + update
            if "unique" in str(e).lower() or "already exists" in str(e).lower():
                instance = cls.query.get(**lookup)
                if instance:
                    for key, value in defaults.items():
                        setattr(instance, key, value)
                    instance.save()
                    return instance, False
            raise

    @classmethod
    def load(
        cls,
        db_key: str = None,
        **kwargs,
    ) -> Optional["Model"]:
        """Load an existing instance from Redis by *db_key* or field values.

        Provides two loading patterns:
            1. Direct key lookup: Pass db_key parameter
            2. KeyField lookup: Pass KeyField values as kwargs

        Args:
            db_key: Direct Redis key string to load.
            **kwargs: KeyField values to construct the lookup key.

        Returns:
            Model instance if found, None otherwise.

        Example:
            # By key
            user = User.load(db_key="User:test@example.com")

            # By KeyField values
            user = User.load(email="test@example.com")
        """
        return cls.query.get(db_key=db_key or cls(**kwargs).db_key)

    @classmethod
    def exists(
        cls,
        db_key: Union[str, DB_key, None] = None,
        redis_key: Optional[str] = None,
        **kwargs: Any,
    ) -> bool:
        """Return ``True`` when a record for this key is stored in Redis.

        One ``EXISTS`` round trip and no deserialization -- the cheap way to
        answer "is this record there" without paying for
        :meth:`load`/``query.get``. Three ways to name the record, mirroring
        :meth:`load`:

        Args:
            db_key: A :class:`DB_key`, or a full Redis key **string**. A string
                is treated as ``redis_key`` (see the note below).
            redis_key: A full Redis key string, named explicitly.
            **kwargs: KeyField values, from which the key is built.

        Returns:
            True if a Redis key with that value exists, False otherwise.

        Note:
            A ``str`` passed as ``db_key`` is short-circuited to ``redis_key``
            rather than fed to ``DB_key(...)``, exactly as
            :meth:`Query.get` does. ``DB_key`` treats a string as ONE key
            partial and :meth:`DB_key.clean` escapes the ``:`` inside it, so
            ``DB_key("User:alice").redis_key`` is ``User{&#58;}alice`` -- a key
            that never exists. This is why ``load`` is safe: it delegates to
            ``query.get``, which short-circuits the same way.

        Example:
            User.exists(email="test@example.com")     # by KeyField values
            User.exists("User:test@example.com")      # by Redis key string
            User.exists(redis_key=some_key)           # the same, explicit
        """
        key: Optional[str] = redis_key or None
        if key is None:
            if isinstance(db_key, str):
                key = db_key
            else:
                resolved: DB_key = db_key if db_key else cls(**kwargs).db_key
                key = resolved.redis_key
        (found,) = get_backend(cls).exists(
            cls._meta.spec, [RecordId.from_key(cls._meta.model_name, key)]
        )
        return found

    @classmethod
    def idle_seconds(
        cls,
        db_key: Union[str, DB_key, None] = None,
        redis_key: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[float]:
        """Return seconds since this key was last *accessed*, via ``OBJECT IDLETIME``.

        One ``OBJECT IDLETIME`` round trip and no deserialization. Three ways
        to name the record, mirroring :meth:`exists`:

        Args:
            db_key: A :class:`DB_key`, or a full Redis key **string**. A string
                is treated as ``redis_key`` (see the note below).
            redis_key: A full Redis key string, named explicitly.
            **kwargs: KeyField values, from which the key is built.

        Returns:
            ``float(reply)`` when Redis answers, or ``None`` when the reply is
            ``None`` (key absent). ``None`` is deliberately distinct from
            ``0.0`` -- ``0.0`` means "touched just now", ``None`` means "no
            answer".

        Note:
            A ``str`` passed as ``db_key`` is short-circuited to ``redis_key``
            rather than fed to ``DB_key(...)``, exactly as :meth:`exists` and
            :meth:`Query.get` do.

        Caution:
            ``OBJECT IDLETIME`` measures time since the key was last *read or
            written*, not how old the record is -- a record can be ancient
            and still report ``0.0`` because something just accessed it.
            Callers that relocate this value must not launder that
            approximation into a stronger claim about record age.

            It is a **core command on both Redis and Valkey** (Valkey has
            shipped it since 2.2.3) -- not a Redis-only or module command.
            The one caveat, identical on both servers: it is unavailable
            when ``maxmemory-policy`` is an LFU policy (``allkeys-lfu`` or
            ``volatile-lfu``), since LFU tracks an access-frequency counter
            in the same object-header bits IDLETIME reads.

        Raises:
            redis.ResponseError: Propagated from the server, notably under an
                LFU ``maxmemory-policy``, where ``OBJECT IDLETIME`` is not
                available. Nothing is swallowed here -- returning a
                fabricated ``0.0`` would read as "just accessed" and quietly
                exempt every record from any idleness-based policy, so the
                caller decides how to handle it.
        """
        key: Optional[str] = redis_key or None
        if key is None:
            if isinstance(db_key, str):
                key = db_key
            else:
                resolved: DB_key = db_key if db_key else cls(**kwargs).db_key
                key = resolved.redis_key
        backend = get_backend(cls)
        if backend.name != "redis":
            # #759 M4: whole seconds since the row's last write or confirmed
            # read (docs/features/postgres-backend.md); None with no row.
            return cast(
                Optional[float],
                backend.field_call(
                    cls._meta.spec,
                    "_idle",
                    "seconds",
                    RecordId.from_key(cls._meta.model_name, key),
                ),
            )
        # The subcommand string goes on the wire verbatim, so its case is
        # load-bearing, not cosmetic: the caller this method was extracted
        # from (recipes/memory_lifecycle.py) sends lowercase "idletime", and
        # #649's contract is a byte-identical command sequence. Upper-casing
        # it here shows up as a real diff in that PR's parity capture.
        reply = get_REDIS_DB().object("idletime", key)
        return None if reply is None else float(reply)

    @classmethod
    def load_fields(cls, redis_key: str, *names: str) -> Dict[str, Any]:
        """Load and decode a subset of this record's hash fields.

        Args:
            redis_key: The full Redis key string of the record.
            *names: One or more field names to load. At least one is
                required.

        Returns:
            A dict mapping field name to decoded value, with a three-way
            outcome per requested name:

            - the raw value is ``None`` (key or field absent) -> the
                field is **omitted** from the returned dict entirely.
            - the raw value is present but decoding it raises -> the
                field is **present**, mapped to ``None``.
            - a Redis-level error (connection, protocol, etc.) ->
                propagates, it is not caught here.

            This distinction matters to callers that need to tell "key gone"
            (skip -- nothing was ever there) apart from "tier unreadable"
            (proceed -- something is there but corrupt). Collapsing the two
            would silently change caller behavior in a way no wire-level diff
            could ever catch.

        Raises:
            ValueError: if ``names`` is empty.
        """
        if not names:
            raise ValueError("load_fields() requires at least one field name")
        # Command choice is a parity requirement, not an optimization: the
        # recipe call site this replaces issues HGET for a single field.
        # Always emitting HMGET here -- even for one name -- would change the
        # wire trace and break the byte-identical-behavior contract this PR
        # is gated on. Do not "simplify" this to always-HMGET.
        (row,) = get_backend(cls).load(
            cls._meta.spec,
            [RecordId.from_key(cls._meta.model_name, redis_key)],
            fields=list(names),
            pipelined=False,
        )
        if row is not None and not isinstance(row, RedisHashRow):
            # A decoded row (Postgres, #759 M1b): values arrive decoded, and a
            # NULL column is "absent", as a missing hash field is on Redis.
            return {name: row[name] for name in names if row.get(name) is not None}
        raw = row.raw if isinstance(row, RedisHashRow) else (row or {})
        raw_values: Iterable[Any] = [raw.get(name) for name in names]
        result: Dict[str, Any] = {}
        for name, raw_value in zip(names, raw_values):
            if raw_value is None:
                continue
            try:
                result[name] = decode_lazy_field(raw_value)
            except Exception:
                result[name] = None
        return result

    @classmethod
    def load_raw_hash(cls, redis_key: str) -> Dict[Any, Any]:
        """Load a record's entire hash, undecoded -- one ``HGETALL``.

        Returns keys and values exactly as Redis returned them (``bytes``),
        with no MessagePack decoding applied.

        A decoded variant here would be a correctness bug, not just a
        missed optimization: the caller round-trips this result through
        ``decode_popoto_model_hashmap``, which requires the hash to survive
        byte-for-byte -- decoding (and therefore losing the original bytes)
        before that hand-off would break the round trip.

        Args:
            redis_key: The full Redis key string of the record.

        Returns:
            ``dict[bytes, bytes]`` as returned by ``HGETALL``. Empty dict
            when the key does not exist.
        """
        _require_redis(cls, "load_raw_hash", "a Redis-only debug API")
        return get_REDIS_DB().hgetall(redis_key)

    def delete(
        self,
        pipeline: "Pipeline" = None,
        *args,
        **kwargs,
    ) -> Union["Pipeline", bool, "UnitOfWork"]:
        """Delete this instance from Redis.

        Executes the complete deletion workflow:
            1. Trigger Field.on_delete() hooks to clean secondary indexes
               (run first, while the hash still exists -- see #476: reading
               index-pointer state after the hash was already gone silently
               fell back to a possibly-stale in-memory snapshot)
            2. Delete the Redis hash map (HSET data)
            3. Remove key from model's class set
            4. Clear internal state (_db_content)

        Args:
            pipeline: Optional Redis pipeline for batch operations.
            **kwargs: Passed to field on_delete hooks.

        Returns:
            - If pipeline provided initially: The pipeline with queued commands
            - If no pipeline: Boolean indicating if object existed and was deleted

        Note:
            Field on_delete hooks are critical for maintaining index integrity.
            For example, SortedField removes the instance from its sorted set,
            and KeyField removes from its lookup set.

        Example:
            if user.delete():
                print("User was deleted")
            else:
                print("User did not exist")
        """
        # #573: delete() is deliberately NOT guarded by _corrupt_fields.
        # save() refuses on a quarantined field because it would overwrite the
        # preserved bytes with a default; delete() removes the row outright, so
        # there is nothing to overwrite and refusing would strand every
        # poisoned row permanently. The index cleanup below stays correct too:
        # IndexedFieldMixin.on_delete() reads the live "$IdxPtr:"/"$TagPtr:"
        # side key (#540 / PR #547) rather than _saved_field_values, so a
        # quarantined field's defaulted value cannot misdirect its SREM. A
        # non-indexed quarantined field has no index to misdirect.
        delete_redis_key = self._redis_key or self.db_key.redis_key

        # Storage moved to RedisBackend.delete (#759 M1a): existence check,
        # on_delete hooks, DEL/SREM, index and mixin-key cleanup, one pipeline.
        backend = get_backend(type(self))
        uow = _as_uow(pipeline, backend)
        existed = backend.delete(
            self._meta.spec,
            [RecordId.from_key(self._meta.model_name, delete_redis_key)],
            uow=uow,
            objs=[self],
            **kwargs,
        )
        if uow is not None:
            if _joined_batch(pipeline, uow):
                return pipeline  # a popoto.batch() a Postgres model joined
            # A Postgres unit of work has no pipeline: hand back the unit.
            return uow.pipeline if uow.pipeline is not None else uow
        return bool(existed)

    def atomic_increment(
        self,
        field_name: str,
        delta,
        pipeline: "Pipeline" = None,
    ):
        """Atomically increment a numeric field value in Redis.

        Uses a Lua script to read, decode (msgpack), increment, re-encode,
        and write back the field value in a single atomic Redis operation.
        This prevents lost updates from concurrent read-modify-write cycles.

        After the atomic Redis update, the in-memory instance attribute and
        _saved_field_values are updated to reflect the new value. If the
        field is a SortedField, its sorted set index score is also updated
        via ZINCRBY.

        Args:
            field_name: Name of the field to increment. Must be a numeric
                field (int, float, or Decimal type).
            delta: The amount to add. Use negative values to decrement.
                Must not be None. Type should be compatible with the field.
            pipeline: Optional Redis pipeline for batched operations. When
                provided, the Lua script and ZINCRBY are queued but not
                executed -- the caller must call pipeline.execute().

        Returns:
            The new field value after incrementing. Returns the same type
            as the field (int for IntField, float for FloatField, Decimal
            for DecimalField).

        Raises:
            TypeError: If the model has not been saved (no redis_key),
                if the field is not a numeric type, or if delta is None.
            AttributeError: If field_name does not exist on the model.

        Example:
            episode = Episode.query.get(id="abc")
            new_count = episode.atomic_increment('deviation_count', 1)
            # Atomically increments in Redis, returns 1, updates instance

            # Decrement
            new_count = episode.atomic_increment('deviation_count', -1)

            # Float fields
            new_score = episode.atomic_increment('score', 0.5)
        """
        from decimal import Decimal as _Decimal

        # Validate field exists
        if field_name not in self._meta.fields:
            raise AttributeError(
                f"'{self.__class__.__name__}' has no field '{field_name}'"
            )

        # Validate model is saved (must have been persisted to Redis).
        # _db_content is populated only after save(); _redis_key is set in
        # __init__ when KeyField values are provided, so it's not reliable.
        if not self._db_content and not self._saved_field_values:
            raise TypeError(
                "Cannot call atomic_increment on an unsaved model instance. "
                "Save the model first."
            )
        redis_key = self._redis_key or self.db_key.redis_key

        # Validate delta is not None
        if delta is None:
            raise TypeError("delta must be a numeric value, not None")

        # Validate field is numeric
        field = self._meta.fields[field_name]
        numeric_types = (int, float, _Decimal)
        if field.type not in numeric_types:
            raise TypeError(
                f"atomic_increment requires a numeric field (int, float, Decimal). "
                f"'{field_name}' is type {field.type.__name__}"
            )

        # Storage moved to RedisBackend.increment (#759 M1a): the inline Lua,
        # ZINCRBY for a sorted field, and this instance's in-memory value.
        backend = get_backend(type(self))
        uow = _as_uow(pipeline, backend) if pipeline is not None else None
        return backend.increment(
            self._meta.spec,
            RecordId.from_key(self._meta.model_name, redis_key),
            field_name,
            delta,
            uow=uow,
            obj=self,
        )

    def touch(self, field_name, pipeline=None):
        """Update a DecayingSortedField's timestamp without a full save.

        Refreshes the decay clock by updating the sorted set score to
        the current timestamp. Does not modify the model hash.

        Args:
            field_name: Name of a DecayingSortedField on the model.
            pipeline: Optional Redis pipeline for batched operations.

        Returns:
            The new timestamp (float), or the pipeline if one was provided.

        Raises:
            TypeError: If model is unsaved or field is not a DecayingSortedField.
            AttributeError: If field_name does not exist.
        """
        from ..fields.decaying_sorted_field import DecayingSortedField

        if field_name not in self._meta.fields:
            raise AttributeError(
                f"'{self.__class__.__name__}' has no field '{field_name}'"
            )

        field = self._meta.fields[field_name]
        if not isinstance(field, DecayingSortedField):
            raise TypeError(
                f"touch() requires a DecayingSortedField. "
                f"'{field_name}' is {type(field).__name__}"
            )

        if not self._db_content and not self._saved_field_values:
            raise TypeError(
                "Cannot call touch() on an unsaved model instance. "
                "Save the model first."
            )

        import time

        now = time.time()
        redis_key = self._redis_key or self.db_key.redis_key

        backend = get_backend(type(self))
        if backend.name != "redis":
            # #759 M2a: one UPDATE of the clock column. A Redis pipeline
            # handed to a Postgres model cannot carry it, so the write runs at
            # once and the pipeline comes back untouched, as save() does.
            backend.touch(
                self._meta.spec,
                RecordId.from_key(self._meta.model_name, redis_key),
                field_name,
                at=now,
                uow=_as_uow(pipeline, backend),
            )
            setattr(self, field_name, now)
            if self._saved_field_values is not None:
                self._saved_field_values[field_name] = now
            return pipeline if pipeline is not None else now

        sortedset_db_key = field.__class__.get_partitioned_sortedset_db_key(
            self, field_name
        )

        if isinstance(pipeline, redis.client.Pipeline):
            pipeline.zadd(sortedset_db_key.redis_key, {redis_key: now})
            setattr(self, field_name, now)
            if self._saved_field_values is not None:
                self._saved_field_values[field_name] = now
            return pipeline
        else:
            get_REDIS_DB().zadd(sortedset_db_key.redis_key, {redis_key: now})
            setattr(self, field_name, now)
            if self._saved_field_values is not None:
                self._saved_field_values[field_name] = now
            return now

    def resolve_pressure(self, field_name, pipeline=None):
        """Reset homeostatic pressure for a CyclicDecayField member.

        Discharges accumulated urgency by updating ``last_resolved`` to
        the current time in the pressure companion hash.

        Args:
            field_name: Name of a CyclicDecayField on the model.
            pipeline: Optional Redis pipeline for batched operations.

        Returns:
            The new last_resolved timestamp (float), or the pipeline
            if one was provided.

        Raises:
            TypeError: If model is unsaved, field is not a CyclicDecayField,
                or pressure_rate is 0.
            AttributeError: If field_name does not exist.
        """
        from ..fields.cyclic_decay_field import CyclicDecayField

        if field_name not in self._meta.fields:
            raise AttributeError(
                f"'{self.__class__.__name__}' has no field '{field_name}'"
            )

        field = self._meta.fields[field_name]
        if not isinstance(field, CyclicDecayField):
            raise TypeError(
                f"resolve_pressure() requires a CyclicDecayField. "
                f"'{field_name}' is {type(field).__name__}"
            )

        if field.pressure_rate <= 0:
            raise TypeError(
                f"resolve_pressure() requires pressure_rate > 0. "
                f"'{field_name}' has pressure_rate={field.pressure_rate}"
            )

        if not self._db_content and not self._saved_field_values:
            raise TypeError(
                "Cannot call resolve_pressure() on an unsaved model instance. "
                "Save the model first."
            )

        import time
        import msgpack

        now = time.time()
        member_key = self._redis_key or self.db_key.redis_key

        backend = get_backend(type(self))
        if backend.name != "redis":
            # #759 M5: the blind HSET, as one UPDATE of the row's pressure
            # columns. A Redis pipeline cannot carry it: the write runs at
            # once and the pipeline comes back untouched, as touch() does; a
            # popoto.batch() joins its transaction (and comes back).
            backend.field_call(
                self._meta.spec,
                field_name,
                "resolve_pressure",
                RecordId.from_key(self._meta.model_name, member_key),
                field.pressure_rate,
                now,
                uow=_as_uow(pipeline, backend),
            )
            return pipeline if pipeline is not None else now

        pressure_hash_key = field.get_pressure_hash_key(self, field_name)

        pressure_data = {
            "rate": field.pressure_rate,
            "last_resolved": now,
        }
        packed = msgpack.packb(pressure_data)

        if isinstance(pipeline, redis.client.Pipeline):
            pipeline.hset(pressure_hash_key, member_key, packed)
            return pipeline
        else:
            get_REDIS_DB().hset(pressure_hash_key, member_key, packed)
            return now

    def strengthen_cycle(self, field_name, factor=1.2, pipeline=None):
        """Multiply cycle amplitudes by factor (>1.0 strengthens).

        Reads current cycles from companion hash, multiplies each amplitude
        by factor, writes back. Amplitudes are clamped to [0.0, 100.0].

        Args:
            field_name: Name of a CyclicDecayField on the model.
            factor: Multiplier for amplitudes. Default 1.2.
            pipeline: Optional Redis pipeline for batched operations.

        Returns:
            The updated cycles list (``[period, amplitude, phase]`` sublists),
            or the pipeline if one was provided. The stored entry may carry an
            additional, internal declared-baseline slot (#698;
            ``CyclicDecayField.on_save``) which is deliberately not exposed
            through this return value.

        Raises:
            TypeError: If model is unsaved or field is not a CyclicDecayField.
            AttributeError: If field_name does not exist.
        """
        return self._adjust_cycle_amplitudes(field_name, factor, pipeline)

    def weaken_cycle(self, field_name, factor=0.8, pipeline=None):
        """Multiply cycle amplitudes by factor (<1.0 weakens).

        Reads current cycles from companion hash, multiplies each amplitude
        by factor, writes back. Amplitudes below 0.01 are treated as zero.

        Args:
            field_name: Name of a CyclicDecayField on the model.
            factor: Multiplier for amplitudes. Default 0.8.
            pipeline: Optional Redis pipeline for batched operations.

        Returns:
            The updated cycles list (``[period, amplitude, phase]`` sublists),
            or the pipeline if one was provided. The stored entry may carry an
            additional, internal declared-baseline slot (#698;
            ``CyclicDecayField.on_save``) which is deliberately not exposed
            through this return value.

        Raises:
            TypeError: If model is unsaved or field is not a CyclicDecayField.
            AttributeError: If field_name does not exist.
        """
        return self._adjust_cycle_amplitudes(field_name, factor, pipeline)

    def _adjust_cycle_amplitudes(self, field_name, factor, pipeline=None):
        """Internal: multiply all cycle amplitudes by factor with clamping.

        Shared implementation for strengthen_cycle and weaken_cycle.
        Amplitudes are clamped to [0.0, 100.0]. Values below 0.01
        are snapped to 0.0.

        Args:
            field_name: Name of a CyclicDecayField on the model.
            factor: Multiplier for amplitudes.
            pipeline: Optional Redis pipeline for batched operations.

        Returns:
            The updated cycles list truncated to 3-element sublists
            (``[period, amplitude, phase]``), or the pipeline if one was
            provided. The value packed to Redis keeps any 4th (declared
            baseline, #698) slot the stored entry already carried — this
            method never writes or strips it, only truncates the public
            return.

        Note:
            The read-clamp-write is one atomic server-side script
            (``CYCLES_ADJUST_LUA``, #699), closing the lost-update race
            against a concurrent ``save()``/``strengthen_cycle()``/
            ``weaken_cycle()`` on the same member. When ``pipeline`` is
            given and the member currently has no stored cycles entry, this
            now queues one ``EVALSHA`` where the pre-#699 client-side
            existence check queued nothing — the no-entry short-circuit
            moved server-side, so the pipeline is one command longer than
            before in that specific case.
        """
        from ..fields.cyclic_decay_field import CYCLES_ADJUST_LUA, CyclicDecayField

        if field_name not in self._meta.fields:
            raise AttributeError(
                f"'{self.__class__.__name__}' has no field '{field_name}'"
            )

        field = self._meta.fields[field_name]
        if not isinstance(field, CyclicDecayField):
            raise TypeError(
                f"strengthen_cycle()/weaken_cycle() requires a CyclicDecayField. "
                f"'{field_name}' is {type(field).__name__}"
            )

        if not self._db_content and not self._saved_field_values:
            raise TypeError(
                "Cannot adjust cycle amplitudes on an unsaved model instance. "
                "Save the model first."
            )

        import msgpack

        member_key = self._redis_key or self.db_key.redis_key

        max_amplitude = 100.0
        min_threshold = 0.01

        backend = get_backend(type(self))
        if backend.name != "redis":
            # #759 M5: CYCLES_ADJUST_LUA as one UPDATE of the amplitudes. With
            # a Redis pipeline the write runs at once and the pipeline comes
            # back, as touch() does; a backend unit of work carries it, and a
            # popoto.batch() joins its transaction (and comes back).
            cycles = backend.field_call(
                self._meta.spec,
                field_name,
                "adjust",
                RecordId.from_key(self._meta.model_name, member_key),
                str(factor),
                max_amplitude,
                min_threshold,
                uow=_as_uow(pipeline, backend),
            )
            if pipeline is not None:
                return pipeline
            if cycles is None:
                return []
            return [[c[0], float(c[1]), float(c[2])] for c in cycles]

        cycles_hash_key = field.get_cycles_hash_key(self, field_name)

        if isinstance(pipeline, redis.client.Pipeline):
            run_lua(
                pipeline,
                CYCLES_ADJUST_LUA,
                1,
                cycles_hash_key,
                member_key,
                str(factor),
                str(max_amplitude),
                str(min_threshold),
            )
            return pipeline

        packed = run_lua(
            get_REDIS_DB(),
            CYCLES_ADJUST_LUA,
            1,
            cycles_hash_key,
            member_key,
            str(factor),
            str(max_amplitude),
            str(min_threshold),
        )
        if packed is None:
            # No cycles stored — nothing to adjust (critique B2: the script
            # returns Lua nil for this case, never a bare table/number, so
            # it survives the wire without a stray integer truncation).
            return []

        cycles = msgpack.unpackb(packed, raw=False)
        # Truncate at the return site only (#698, critique B1): the public
        # return contract of strengthen_cycle()/weaken_cycle() is
        # "[period, amplitude, phase]" and must stay 3-element even once
        # stored entries carry a 4th, internal baseline slot. cmsgpack packs
        # an integral Lua amplitude as a msgpack integer (Lua has one number
        # type), so amplitude is coerced back to float here for callers that
        # rely on isinstance(x, float); period is left alone since it may
        # legitimately be a string.
        return [[cycle[0], float(cycle[1]), float(cycle[2])] for cycle in cycles]

    @classmethod
    def get_info(cls) -> dict:
        """Return a dict with the model name, field names, and available query filters.

        Useful for debugging, documentation generation, and building
        dynamic query interfaces. Returns the model name, all field
        names, and all valid query filter parameters.

        Returns:
            Dict with keys:
                - name: Model class name
                - fields: List of all field names
                - query_filters: List of valid filter() parameter names

        Example:
            User.get_info()
            # {'name': 'User',
            #  'fields': ['email', 'name', 'score'],
            #  'query_filters': ['email', 'score__gte', 'score__lte']}
        """
        from itertools import chain

        query_filters = list(
            chain(
                *[
                    field.get_filter_query_params(field_name)
                    for field_name, field in cls._meta.fields.items()
                ]
            )
        )
        return {
            "name": cls.__name__,
            "fields": cls._meta.field_names,
            "query_filters": query_filters,
        }

    def to_dict(
        self,
        include=None,
        exclude=None,
        relationships=False,
        max_depth=None,
        _seen=None,
    ) -> dict:
        """Convert the model instance to a plain dictionary.

        Iterates over all explicit (public) fields and collects their current
        values via ``getattr()``.  Relationship fields receive special handling
        so that circular references are safely detected and the caller can
        choose between shallow (redis_key string) and deep (nested dict)
        representations.

        Args:
            include: Optional set or list of field names to include.  When
                provided, only these fields appear in the output.
            exclude: Optional set or list of field names to exclude.
            relationships: If ``True``, recursively call ``to_dict()`` on
                related Model instances to produce nested dicts.  Defaults
                to ``False``, which emits the redis_key string instead.
            max_depth: Maximum recursion depth for nested relationships.
                ``None`` means unlimited.  When the depth counter reaches
                ``0``, related instances fall back to their redis_key string
                regardless of the ``relationships`` flag.
            _seen: Internal set of redis_key strings used for circular
                reference detection.  Callers should not pass this directly.

        Returns:
            A dict mapping field names to their Python values.

        Examples:
            Basic usage -- all fields, relationships as redis_key strings::

                user = User(email="alice@example.com", name="Alice")
                user.to_dict()
                # {'email': 'alice@example.com', 'name': 'Alice'}

            With include/exclude filtering::

                user.to_dict(include={'email'})
                # {'email': 'alice@example.com'}

                user.to_dict(exclude={'name'})
                # {'email': 'alice@example.com'}

            Expanding relationships into nested dicts::

                class Author(Model):
                    name = KeyField()

                class Book(Model):
                    title = KeyField()
                    author = Relationship(model=Author)

                book.to_dict(relationships=True)
                # {'title': 'Hobbit', 'author': {'name': 'Tolkien'}}

            Circular reference protection::

                # When two models reference each other, the second occurrence
                # is serialised as the redis_key string to break the cycle.
                a.to_dict(relationships=True)
                # {'friend': {'friend': 'Person:a'}}
        """
        # Import Relationship at function level to avoid circular imports
        from ..fields.relationship import Relationship

        if include is not None:
            include = set(include)
        if exclude is not None:
            exclude = set(exclude)

        if _seen is None:
            _seen = set()

        # Register current instance to detect circular references
        current_key = self.db_key.redis_key
        _seen = _seen | {current_key}

        result = {}
        for field_name, field in self._meta.explicit_fields.items():
            # Apply include/exclude filtering
            if include is not None and field_name not in include:
                continue
            if exclude is not None and field_name in exclude:
                continue

            value = getattr(self, field_name)

            if isinstance(field, Relationship):
                if value is None:
                    result[field_name] = None
                elif isinstance(value, str):
                    # Lazy-loaded redis_key string
                    if relationships and (max_depth is None or max_depth > 0):
                        if value not in _seen:
                            # Try to load the related instance for expansion
                            related_instance = field.model.query.get(redis_key=value)
                            if related_instance is not None:
                                next_depth = (
                                    None if max_depth is None else max_depth - 1
                                )
                                result[field_name] = related_instance.to_dict(
                                    relationships=relationships,
                                    max_depth=next_depth,
                                    _seen=_seen,
                                )
                            else:
                                result[field_name] = value
                        else:
                            result[field_name] = value
                    else:
                        result[field_name] = value
                elif isinstance(value, Model):
                    related_key = value.db_key.redis_key
                    should_expand = (
                        relationships
                        and (max_depth is None or max_depth > 0)
                        and related_key not in _seen
                    )
                    if should_expand:
                        next_depth = None if max_depth is None else max_depth - 1
                        result[field_name] = value.to_dict(
                            relationships=relationships,
                            max_depth=next_depth,
                            _seen=_seen,
                        )
                    else:
                        result[field_name] = related_key
                else:
                    # Unexpected type -- include raw value
                    result[field_name] = value
            else:
                result[field_name] = value

        return result

    # Async methods using native redis.asyncio
    #
    # Note: async_save and async_delete use to_thread() because they involve
    # complex field hook operations (on_save, on_delete) that would require
    # updating all field classes. async_load uses native async for simple GET.
    #
    # On a Postgres-bound model every one of them goes through _off_loop to
    # the async backend instead (#759 M5): the sync twin runs with its
    # Postgres I/O on psycopg.AsyncConnection, on the running loop, no thread.

    async def async_save(
        self,
        pipeline: redis.client.Pipeline = None,
        ignore_errors: bool = False,
        skip_auto_now: bool = False,
        update_fields: list = None,
        migrate_key: bool = False,
        **kwargs,
    ):
        """Async version of save().

        Runs the synchronous save() method in a thread pool to avoid blocking
        the event loop.

        Note:
            Uses to_thread() rather than native async because save() involves
            complex field hook operations (on_save) across multiple field types.
            For most use cases, the thread pool overhead is negligible compared
            to network latency.

        Args:
            pipeline: Optional Redis pipeline for batching operations
            ignore_errors: If True, log errors instead of raising exceptions
            skip_auto_now: If True, suppress auto_now timestamp updates
            update_fields: Optional list of field names for partial save.
                When provided, only listed fields are serialized, validated,
                and indexed.
            migrate_key: If True, allow KeyField value changes (key migration).
            **kwargs: Additional arguments passed to save()

        Returns:
            Pipeline or db_response depending on whether pipeline was provided
        """
        return await _off_loop(
            type(self),
            self.save,
            pipeline=pipeline,
            ignore_errors=ignore_errors,
            skip_auto_now=skip_auto_now,
            update_fields=update_fields,
            migrate_key=migrate_key,
            **kwargs,
        )

    async def async_delete(
        self, pipeline: redis.client.Pipeline = None, *args, **kwargs
    ):
        """Async version of delete().

        Runs the synchronous delete() method in a thread pool to avoid blocking
        the event loop.

        Note:
            Uses to_thread() rather than native async because delete() involves
            complex field hook operations (on_delete) across multiple field types.

        Args:
            pipeline: Optional Redis pipeline for batching operations
            *args: Additional positional arguments passed to delete()
            **kwargs: Additional keyword arguments passed to delete()

        Returns:
            Pipeline or boolean(object existed AND was deleted)
        """
        return await _off_loop(
            type(self), self.delete, *args, pipeline=pipeline, **kwargs
        )

    @classmethod
    async def async_create(cls, pipeline: redis.client.Pipeline = None, **kwargs):
        """Async version of create().

        Creates a new model instance and saves it to Redis in a thread pool
        to avoid blocking the event loop.

        Note:
            Uses to_thread() because it internally calls save().

        Args:
            pipeline: Optional Redis pipeline for batching operations
            **kwargs: Field values for the new instance

        Returns:
            Pipeline or Model instance depending on whether pipeline was provided
        """
        return await _off_loop(cls, cls.create, pipeline=pipeline, **kwargs)

    @classmethod
    async def async_load(cls, db_key: str = None, **kwargs):
        """Async version of load() using native async Redis.

        Loads a model instance from Redis by db_key or field values using
        non-blocking I/O via redis.asyncio.

        Args:
            db_key: Optional db_key string to load
            **kwargs: Field values to construct db_key if not provided

        Returns:
            Model instance or None if not found
        """
        return await cls.query.async_get(db_key=db_key or cls(**kwargs).db_key)

    @classmethod
    async def async_get_or_create(
        cls, defaults: dict = None, **lookup
    ) -> Tuple["Model", bool]:
        """
        Async version of get_or_create.

        Look up an object by lookup kwargs. If not found, create it with
        lookup + defaults.

        Returns:
            (instance, created) tuple where created is True if object was created
        """
        return await _off_loop(cls, cls.get_or_create, defaults=defaults, **lookup)

    @classmethod
    async def async_update_or_create(
        cls, defaults: dict = None, **lookup
    ) -> Tuple["Model", bool]:
        """
        Async version of update_or_create.

        Look up an object by lookup kwargs. If found, update with defaults.
        If not found, create with lookup + defaults.

        Returns:
            (instance, created) tuple where created is True if object was created
        """
        return await _off_loop(cls, cls.update_or_create, defaults=defaults, **lookup)

    # Bulk operations

    @classmethod
    def bulk_create(cls, instances, batch_size: int = 1000):
        """Create multiple instances efficiently using Redis pipeline.

        Uses Redis pipelines to batch multiple save operations, significantly
        reducing network round-trips compared to individual save() calls.
        For very large datasets, operations are automatically batched to
        prevent excessive memory usage.

        Args:
            instances: List of model instances to create. Each instance should
                be a fully constructed Model object (not yet saved).
            batch_size: Number of operations per pipeline execution (default 1000).
                Lower values use less memory but require more round-trips.

        Returns:
            List of created instances (the same instances passed in, now saved).

        Example:
            restaurants = [
                Restaurant(name="A", rating=4.0),
                Restaurant(name="B", rating=4.5),
                Restaurant(name="C", rating=3.8),
            ]
            created = Restaurant.bulk_create(restaurants)

        Note:
            All instances must be of the same Model class (the class on which
            bulk_create is called). Validation runs on each instance during save.
        """
        if not instances:
            return []

        backend = get_backend(cls)
        if backend.name != "redis":
            # Composed in one transaction() (plan §2): all or nothing.
            with backend.transaction() as uow:
                for instance in instances:
                    instance.save(pipeline=uow)
            return list(instances)

        created = []
        pipeline = get_REDIS_DB().pipeline()
        count = 0

        for instance in instances:
            instance.save(pipeline=pipeline)
            created.append(instance)
            count += 1

            if count >= batch_size:
                pipeline.execute()
                pipeline = get_REDIS_DB().pipeline()
                count = 0

        if count > 0:
            pipeline.execute()

        return created

    @classmethod
    def export_records(
        cls,
        *q_objects,
        stream=None,
        chunk_size: int = 500,
        **filters,
    ):
        """Export this model's records as JSON Lines.

        Thin delegate to :func:`popoto.transfer.export_records`; see that
        function for the full contract. Filter arguments forward verbatim to
        ``cls.query.filter(...)``, so an unknown filter parameter raises
        ``QueryException`` rather than being ignored.

        Args:
            *q_objects: ``Q`` / ``Expression`` objects to filter by.
            stream: Text file-like object to write to. When ``None``, the
                JSONL text comes back on ``ExportResult.data``.
            chunk_size: Keys hydrated per round trip (bounds peak memory).
            **filters: Plain keyword filters.

        Returns:
            popoto.transfer.ExportResult

        Example:
            with open("memories.jsonl", "w") as fh:
                result = Memory.export_records(project_key="ai", stream=fh)
        """
        from ..transfer.export import export_records as _export_records

        return _export_records(
            cls, *q_objects, stream=stream, chunk_size=chunk_size, **filters
        )

    @classmethod
    def import_records(
        cls,
        stream,
        on_conflict: str = "error",
        on_write_gate: str = "reject",
        on_embedding_mismatch: str = "error",
        preserve_keys: bool = True,
        key_map: "dict[str, str] | None" = None,
    ):
        """Import records from a JSON Lines export into this model.

        Thin delegate to :func:`popoto.transfer.import_records`; see that
        function for the full contract. Keys are preserved by default, so a
        re-run converges rather than duplicating.

        Args:
            stream: Text file-like object positioned at the manifest line.
            on_conflict: ``"error"`` (default) / ``"skip"`` / ``"overwrite"``.
            on_write_gate: ``"reject"`` (default) / ``"bypass"``.
            on_embedding_mismatch: ``"error"`` (default) / ``"carry"`` /
                ``"regenerate"``.
            preserve_keys: ``True`` (default) carries keys verbatim.
                ``False`` mints a new key per record and remaps declared
                references; it is not idempotent, remaps only fields that
                declare a reference, and requires this model's key to be
                exactly one ``auto=True`` field.
            key_map: Old-to-new ``redis_key`` seed from a previous model's
                import, for chaining a multi-model migration. Only valid with
                ``preserve_keys=False``.

        Returns:
            popoto.transfer.ImportReport

        Example:
            with open("memories.jsonl") as fh:
                report = Memory.import_records(fh, on_conflict="overwrite")
            print(report.summary())
        """
        from ..transfer.import_ import import_records as _import_records

        return _import_records(
            cls,
            stream,
            on_conflict=on_conflict,
            on_write_gate=on_write_gate,
            on_embedding_mismatch=on_embedding_mismatch,
            preserve_keys=preserve_keys,
            key_map=key_map,
        )

    @classmethod
    def bulk_update(cls, queryset_or_instances, batch_size: int = 1000, **updates):
        """Update multiple instances efficiently using Redis pipeline.

        Applies field updates to all instances matching the queryset or in the
        provided list. Uses Redis pipelines to batch operations for efficiency.

        Args:
            queryset_or_instances: Either a list of Model instances, or the result
                of a query.filter() call (list of instances).
            batch_size: Number of operations per pipeline execution (default 1000).
            **updates: Field name/value pairs to update on each instance.
                Must be valid field names defined on the Model.

        Returns:
            Number of updated instances.

        Raises:
            ModelException: If validation fails on any instance during update.

        Example:
            # Update from queryset
            count = Restaurant.bulk_update(
                Restaurant.query.filter(status="pending"),
                status="active"
            )

            # Update from list
            restaurants = [r1, r2, r3]
            count = Restaurant.bulk_update(restaurants, is_featured=True)

        Note:
            Each instance is fully validated before saving. If an instance
            fails validation, a ModelException is raised.
        """
        if not updates:
            return 0

        # Handle both queryset results (list) and plain lists
        if hasattr(queryset_or_instances, "__iter__"):
            instances = list(queryset_or_instances)
        else:
            instances = [queryset_or_instances]

        if not instances:
            return 0

        backend = get_backend(cls)
        if backend.name != "redis":
            # Composed in one transaction() (plan §2): all or nothing.
            with backend.transaction() as uow:
                for instance in instances:
                    for field_name, value in updates.items():
                        setattr(instance, field_name, value)
                    instance.save(pipeline=uow)
            return len(instances)

        pipeline = get_REDIS_DB().pipeline()
        count = 0
        updated_count = 0

        for instance in instances:
            # Apply updates to the instance
            for field_name, value in updates.items():
                setattr(instance, field_name, value)

            instance.save(pipeline=pipeline)
            updated_count += 1
            count += 1

            if count >= batch_size:
                pipeline.execute()
                pipeline = get_REDIS_DB().pipeline()
                count = 0

        if count > 0:
            pipeline.execute()

        return updated_count

    @classmethod
    def bulk_delete(cls, queryset_or_instances, batch_size: int = 1000):
        """Delete multiple instances efficiently using Redis pipeline.

        Removes all instances matching the queryset or in the provided list
        from Redis. Uses pipelines for efficient batch deletion.

        Args:
            queryset_or_instances: Either a list of Model instances, or the result
                of a query.filter() call (list of instances).
            batch_size: Number of operations per pipeline execution (default 1000).

        Returns:
            Number of deleted instances.

        Example:
            # Delete from queryset
            count = Restaurant.bulk_delete(
                Restaurant.query.filter(status="inactive")
            )

            # Delete from list
            old_restaurants = [r1, r2, r3]
            count = Restaurant.bulk_delete(old_restaurants)

        Note:
            This method properly cleans up all associated indexes (sorted fields,
            geo fields, unique constraints, etc.) by calling delete() on each
            instance within the pipeline.
        """
        # Handle both queryset results (list) and plain lists
        if hasattr(queryset_or_instances, "__iter__"):
            instances = list(queryset_or_instances)
        else:
            instances = [queryset_or_instances]

        if not instances:
            return 0

        backend = get_backend(cls)
        if backend.name != "redis":
            # Composed in one transaction() (plan §2): all or nothing.
            with backend.transaction() as uow:
                for instance in instances:
                    instance.delete(pipeline=uow)
            return len(instances)

        pipeline = get_REDIS_DB().pipeline()
        count = 0
        deleted_count = 0

        for instance in instances:
            instance.delete(pipeline=pipeline)
            deleted_count += 1
            count += 1

            if count >= batch_size:
                pipeline.execute()
                pipeline = get_REDIS_DB().pipeline()
                count = 0

        if count > 0:
            pipeline.execute()

        return deleted_count

    @classmethod
    def delete_all(cls, batch_size: int = 1000) -> int:
        """Delete all instances of this model, including all secondary indexes.

        This is a convenience wrapper around bulk_delete() that deletes every
        instance of the model. All secondary indexes (sorted fields, geo fields,
        unique constraints, etc.) are properly cleaned up.

        Args:
            batch_size: Number of instances to delete per pipeline batch.
                Default is 1000.

        Returns:
            Number of instances deleted.

        Example:
            # Delete all restaurants
            deleted = Restaurant.delete_all()
            print(f"Deleted {deleted} restaurants")

            # Clean up multiple models (delete referencing models first)
            for model in [Order, MenuItem, Restaurant]:
                model.delete_all()

        Note:
            When deleting models with Relationships, delete the referencing
            models before the referenced ones to avoid dangling references.
        """
        instances = list(cls.query.all())
        if not instances:
            return 0
        return cls.bulk_delete(instances, batch_size=batch_size)

    @classmethod
    async def async_delete_all(cls, batch_size: int = 1000) -> int:
        """Async version of delete_all().

        Deletes all instances in a thread pool to avoid blocking the event loop.

        Args:
            batch_size: Number of instances to delete per pipeline batch.

        Returns:
            Number of instances deleted.
        """
        return await _off_loop(cls, cls.delete_all, batch_size=batch_size)

    @classmethod
    async def async_bulk_create(cls, instances, batch_size: int = 1000):
        """Async version of bulk_create().

        Creates multiple instances using Redis pipeline in a thread pool
        to avoid blocking the event loop.

        Args:
            instances: List of model instances to create
            batch_size: Number of operations per pipeline execution

        Returns:
            List of created instances
        """
        return await _off_loop(cls, cls.bulk_create, instances, batch_size=batch_size)

    @classmethod
    async def async_bulk_update(
        cls, queryset_or_instances, batch_size: int = 1000, **updates
    ):
        """Async version of bulk_update().

        Updates multiple instances using Redis pipeline in a thread pool
        to avoid blocking the event loop.

        Args:
            queryset_or_instances: List of instances or queryset result
            batch_size: Number of operations per pipeline execution
            **updates: Field values to update

        Returns:
            Number of updated instances
        """
        return await _off_loop(
            cls,
            cls.bulk_update,
            queryset_or_instances,
            batch_size=batch_size,
            **updates,
        )

    @classmethod
    async def async_bulk_delete(cls, queryset_or_instances, batch_size: int = 1000):
        """Async version of bulk_delete().

        Deletes multiple instances using Redis pipeline in a thread pool
        to avoid blocking the event loop.

        Args:
            queryset_or_instances: List of instances or queryset result
            batch_size: Number of operations per pipeline execution

        Returns:
            Number of deleted instances
        """
        return await _off_loop(
            cls, cls.bulk_delete, queryset_or_instances, batch_size=batch_size
        )

    # datetime KeyField identity: audit and migration (#537, #538)

    @classmethod
    def audit_datetime_keys(cls):
        """Report datetime-keyed rows that are not on their canonical key.

        Read-only. Finds rows written before 1.9.0 (whose key carried the UTC
        offset only when the value happened to decode aware) and rows duplicated
        by the pre-1.8.2 bug (#538), where two hashes belong on one canonical
        key and may have diverged.

        Returns:
            A ``DatetimeKeyAudit``. ``print()`` it for an operator-readable
            report with a per-field diff of every duplicate pair.

        Example:
            print(Event.audit_datetime_keys())
        """
        from .datetime_key_migration import audit_datetime_keys

        return audit_datetime_keys(cls)

    @classmethod
    def migrate_datetime_keys(
        cls,
        dry_run: bool = True,
        allow_inbound_relationships: bool = False,
        allow_orphaned_per_instance_fields: bool = False,
    ):
        """Move datetime-keyed rows onto their canonical key. Dry run by default.

        Refuses to run at all when :meth:`audit_datetime_keys` reports a
        duplicate pair: the copies can have diverged, so which one survives is
        the operator's call, not the library's. Also refuses when the model
        declares a ``BM25Field``, ``EmbeddingField``, ``ConfidenceField``,
        ``CoOccurrenceField``, or ``ContentField`` -- their per-instance data
        is keyed by the instance's redis_key through a path this migration
        does not rename, so a rename would silently orphan it. See migration
        cookbook recipes 19 and 20.

        Returns:
            A ``DatetimeKeyMigrationReport``.

        Example:
            print(Event.migrate_datetime_keys())              # preview
            print(Event.migrate_datetime_keys(dry_run=False)) # apply
        """
        from .datetime_key_migration import migrate_datetime_keys

        return migrate_datetime_keys(
            cls,
            dry_run=dry_run,
            allow_inbound_relationships=allow_inbound_relationships,
            allow_orphaned_per_instance_fields=allow_orphaned_per_instance_fields,
        )

    # Index rebuild operations

    @classmethod
    def rebuild_indexes(
        cls, batch_size: int = 1000, bloom_hash_version: "int | None" = None
    ) -> "RebuildIndexesResult":
        """Delete all secondary indexes and reconstruct them from source hash data.

        This method is useful for repairing corrupted indexes, after bulk data
        imports that bypassed normal save() hooks, or when upgrading field types
        that change index structure.

        The rebuild process:
            1. Delete all secondary index keys (sorted sets, key field sets,
               geo indexes, class set, and composite indexes)
            2. SCAN all instance keys matching ClassName:*
            3. For each batch, load instances and re-run on_save() hooks
               via pipeline to reconstruct all indexes
            4. Re-add each instance key to the class set

        ``ExistenceFilter`` filters keep their hash version by default: each
        is re-saved into in place, exactly as before #775. Pass
        ``bloom_hash_version=2`` to convert v1 (and missing) filters to the
        v2 hash (#775). **Only do that once every process that reads or
        writes this model runs popoto with #775**: older code reads a v2
        filter with the v1 hash, so its reads of tokens added since give
        false negatives and its writes land where v2 reads never look.

        A conversion takes the filter's rebuild lock before anything else
        is changed, fills a staging filter from the records (every save that
        races it also writes there), and swaps it over the old filter in one
        compare-and-rename that succeeds only while the lock still holds its
        token. A background thread renews the lock every third of its TTL
        for the whole time it is held, step 1 included. Readers see the complete old filter
        until that step and the complete v2 filter after it. One conversion
        of a filter runs at a time: a second raises
        ``BloomRebuildInProgressError`` before it has deleted any index. If
        a conversion raises or dies, the old filter is untouched and its
        staging key expires. v2 filters are never converted back.

        Rows whose derived key disagrees with the key they are stored under are
        **skipped, not indexed** (#537/#538). Rebuild reconstructs indexes from
        the *decoded* values, so for such a row it would faithfully write an
        index entry naming a key that holds no hash -- leaving ``query.all()``
        returning the row while ``query.filter()`` returns a dangling
        reference. Skipping and reporting is the honest outcome; the repair is
        ``audit_datetime_keys()`` / ``migrate_datetime_keys()``.

        Args:
            batch_size: Number of instances to process per pipeline batch.
                Default is 1000. Lower values use less memory but require
                more round-trips.
            bloom_hash_version: ``None`` (default) keeps every bloom
                filter's hash version; ``2`` converts v1 filters to v2.
                Ignored off Redis, where there is no bit array.

        Raises:
            ValueError: ``bloom_hash_version`` is neither ``None`` nor ``2``.
            BloomRebuildInProgressError: another conversion of one of this
                model's filters is running. Nothing was changed.
            BloomRebuildLostLockError: a conversion lost its lock before its
                swap (it stalled past ``Defaults.BLOOM_REBUILD_LOCK_TTL_MS``).
                Every other index was rebuilt; that filter is unchanged.

        Returns:
            A :class:`RebuildIndexesResult` -- an ``int`` subclass equal to the
            number of instances indexed, so existing callers that treat the
            result as a count keep working. Skipped rows are on
            ``.diverged_keys`` and ``.diverged_count``.

        Example:
            # Rebuild all indexes for User model
            count = User.rebuild_indexes()
            print(f"Rebuilt indexes for {count} users")

            # With smaller batches for memory-constrained environments
            count = User.rebuild_indexes(batch_size=100)

            # Check whether any row was skipped as diverged
            result = Event.rebuild_indexes()
            if result.diverged_count:
                print(Event.audit_datetime_keys())
        """
        if bloom_hash_version not in (None, 2):
            raise ValueError(
                f"bloom_hash_version must be None (keep each filter's hash) or 2 "
                f"(convert v1 filters to v2), got {bloom_hash_version!r}; a v2 "
                f"filter is never converted back"
            )
        backend = get_backend(cls)
        if backend.name != "redis":
            # #759 M5: another backend recomputes its own derived state
            # (Postgres: the companion tables, then REINDEX + ANALYZE;
            # docs/features/postgres-backend.md, "Index maintenance").
            count, diverged = backend.maintain(
                cls._meta.spec, "rebuild", batch_size=batch_size, model=cls
            )
            return RebuildIndexesResult(count, diverged)

        model_name = cls._meta.model_name

        # Opt-in v2 bloom conversion (#775): take every filter's lock first,
        # so a refusal (another conversion running) leaves the store exactly
        # as it was. The saves below dual-write each staging key; each is
        # swapped in by a compare-and-rename once every record is re-saved.
        # The locks are renewed on a timer from the moment they are taken
        # until just before the swap (PR #801 review, N1): renewal must not
        # depend on the rebuild visiting a record, because step 1 visits none.
        from ..fields.existence_filter import BloomLockRenewer

        blooms = cls._begin_bloom_rebuilds() if bloom_hash_version == 2 else []
        renewer = BloomLockRenewer(cls, blooms)
        try:
            with renewer:
                count, diverged_keys = cls._rebuild_indexes_redis(batch_size)
        except BaseException:
            for bloom, token in blooms:
                bloom._abort_v2_rebuild(cls, token)
            raise
        # The renewer is stopped; its last renewal left at least two thirds
        # of the TTL, ample for the swaps.
        lost = []
        for bloom, token in blooms:
            try:
                if any(f is bloom for f in renewer.lost):
                    # A renewal already saw the lock gone: refuse without
                    # asking (the compare-and-rename would refuse too).
                    bloom._refuse_v2_swap(cls, token)
                bloom._finish_v2_rebuild(cls, token)
            except BaseException as exc:
                lost.append(exc)

        if diverged_keys:
            logger.warning(
                "%s.rebuild_indexes() skipped %d row(s) whose stored key does not "
                "match the key derived from their decoded values; they were left "
                "unindexed rather than indexed to a nonexistent key. Run "
                "%s.audit_datetime_keys() to see them and "
                "%s.migrate_datetime_keys() to repair them. First skipped: %s",
                model_name,
                len(diverged_keys),
                model_name,
                model_name,
                diverged_keys[0],
            )
        if lost:
            raise lost[0]

        return RebuildIndexesResult(count, diverged_keys)

    @classmethod
    def _rebuild_indexes_redis(cls, batch_size: int) -> "tuple[int, list[str]]":
        """Steps 1 and 2 of :meth:`rebuild_indexes` on Redis."""
        # Step 1: Delete all secondary index keys

        # Delete class set
        get_REDIS_DB().delete(cls._meta.db_class_set_key.redis_key)

        # Delete sorted field indexes
        for field_name in cls._meta.sorted_field_names:
            field = cls._meta.fields[field_name]
            # Build the base sorted set key pattern
            base_key = field.get_special_use_field_db_key(cls, field_name)
            # Use SCAN to find all keys matching this pattern (handles partitioned fields)
            pattern = base_key.redis_key + "*"
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                get_REDIS_DB().delete(key)

        # Delete key field index sets
        for field_name in cls._meta.key_field_names:
            field = cls._meta.fields[field_name]
            # Skip auto fields - they don't maintain index sets
            if getattr(field, "auto", False):
                continue
            base_key = field.get_special_use_field_db_key(cls, field_name)
            pattern = base_key.redis_key + ":*"
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                get_REDIS_DB().delete(key)

        # Delete geo field indexes
        for field_name in cls._meta.geo_field_names:
            field = cls._meta.fields[field_name]
            geo_key = GeoField.get_geo_db_key(cls, field_name)
            get_REDIS_DB().delete(geo_key.redis_key)

        # Delete composite indexes
        for field_names, is_unique in cls._meta.indexes:
            index_key = cls._meta.get_index_key(tuple(field_names))
            get_REDIS_DB().delete(index_key)

        return cls._rebuild_from_records(batch_size)

    @classmethod
    def _bloom_fields(cls) -> "list[Any]":
        """The model's ``ExistenceFilter`` fields, in declaration order."""
        from ..fields.existence_filter import ExistenceFilter

        return [f for f in cls._meta.fields.values() if isinstance(f, ExistenceFilter)]

    @classmethod
    def _begin_bloom_rebuilds(cls) -> "list[tuple[Any, str]]":
        """``[(field, token)]``: a v2 rebuild lock for each non-v2 filter.

        All or nothing: if any filter's lock is held elsewhere, the ones
        already taken are released and ``BloomRebuildInProgressError``
        propagates before anything has been changed.
        """
        out: "list[tuple[Any, str]]" = []
        try:
            for field in cls._bloom_fields():
                token = field._begin_v2_rebuild(cls)
                if token is not None:
                    out.append((field, token))
        except BaseException:
            for field, token in out:
                field._abort_v2_rebuild(cls, token)
            raise
        return out

    @classmethod
    def _rebuild_from_records(cls, batch_size: int) -> "tuple[int, list[str]]":
        """Step 2 of :meth:`rebuild_indexes`: re-run every record's hooks.

        Returns ``(count, diverged_keys)``.
        """
        from .encoding import decode_popoto_model_hashmap

        # Step 2: SCAN all instance keys and rebuild indexes
        instance_pattern = cls._meta.db_class_key.redis_key + ":*"
        count = 0
        diverged_keys: "list[str]" = []
        pipeline = get_REDIS_DB().pipeline()
        batch_count = 0

        for redis_key in get_REDIS_DB().scan_iter(match=instance_pattern, count=1000):
            # Decode the key to a string
            if isinstance(redis_key, bytes):
                redis_key_str = redis_key.decode("utf-8")
            else:
                redis_key_str = redis_key

            # Filter out non-instance keys (e.g., keys with special prefixes
            # that happen to match the pattern). Instance keys should have
            # exactly the right number of segments.
            key_parts = redis_key_str.split(":")
            if len(key_parts) != cls._meta.db_key_length:
                continue

            # Load the raw hash from Redis
            redis_hash = get_REDIS_DB().hgetall(redis_key)
            if not redis_hash:
                continue

            # Decode into a model instance, telling it which key it came from
            # so on_save hooks and the divergence check below agree on identity.
            instance = decode_popoto_model_hashmap(
                cls, redis_hash, source_redis_key=redis_key_str
            )
            if instance is None:
                continue

            # Divergence guard (#537/#538). on_save indexes
            # `instance.db_key.redis_key`, which is *derived* from the decoded
            # values, not the key we scanned. When the two disagree -- a row
            # written before the datetime keys were canonicalized, or any
            # future decode change -- indexing it would point the index at a
            # key with no hash behind it, which is strictly worse than leaving
            # the row unindexed. Skip it, count it, and say so.
            derived_key_str = instance.db_key.redis_key
            if derived_key_str != redis_key_str:
                diverged_keys.append(redis_key_str)
                continue

            # Re-add to class set
            pipeline.sadd(cls._meta.db_class_set_key.redis_key, redis_key_str)

            # Run on_save for each field to rebuild indexes
            for field_name, field in cls._meta.fields.items():
                field.on_save(
                    instance,
                    field_name=field_name,
                    field_value=getattr(instance, field_name),
                    pipeline=pipeline,
                )

            # Rebuild composite indexes
            for field_names_tuple, is_unique in cls._meta.indexes:
                field_names_t = tuple(field_names_tuple)
                index_key = cls._meta.get_index_key(field_names_t)
                index_hash = cls._meta.compute_index_hash(instance, field_names_t)
                if index_hash:
                    pipeline.hset(index_key, index_hash, redis_key_str)

            count += 1
            batch_count += 1

            if batch_count >= batch_size:
                pipeline.execute()
                pipeline = get_REDIS_DB().pipeline()
                batch_count = 0

        # Execute any remaining commands in the pipeline
        if batch_count > 0:
            pipeline.execute()

        return count, diverged_keys

    @classmethod
    def _get_auto_key_field_name(cls) -> "str | None":
        """Return the name of the model's single AutoKeyField, or None.

        Used by check_indexes() and clean_indexes() to gate "partial-write
        orphan" detection. Returns the field name only when the model has
        EXACTLY ONE field with `auto=True` (i.e., a single AutoKeyField,
        explicit or implicit). Returns None for:

        - Models with zero AutoKeyFields (composite KeyField models).
        - Models with multiple AutoKeyFields (ambiguous primary key).

        A model defined without any explicit KeyField has its implicit
        `_auto_key` AutoKeyField from class creation (#826), so this reads
        `_meta` alone and never instantiates the class. (It used to build an
        instance to trigger a registration that only ``__init__`` did, and
        returned None when that instance could not be built.)

        Returns:
            The name of the lone AutoKeyField, or None if the model is
            ineligible for partial-write detection.
        """
        auto_names = [
            name
            for name, field in cls._meta.fields.items()
            if getattr(field, "auto", False)
        ]

        if len(auto_names) == 1:
            return auto_names[0]
        return None

    @classmethod
    def _classify_class_set_orphans(
        cls,
        members: list,
        batch_size: int,
        auto_key_field_name: "str | None",
    ) -> "tuple[list, list]":
        """Classify class-set members into (absent_orphans, partial_write_orphans).

        Pipelines EXISTS for every member in batches. When `auto_key_field_name`
        is provided, the same pipeline batch ALSO issues HGET on the auto-key
        field for each member — interleaved one-EXISTS-one-HGET — so a single
        ``pipe.execute()`` round-trip per batch handles both checks. The 2:1
        result-pairing is unzipped via index arithmetic (see inline comment).

        Categorization:
        - ``EXISTS == 0`` -> "absent orphan" (existing behavior; SREM target).
        - ``EXISTS == 1`` AND ``HGET in (None, b"", "")`` -> "partial-write
          orphan" (new; SREM + DEL target).
        - ``EXISTS == 1`` AND ``HGET == <value>`` -> healthy (no action).

        When `auto_key_field_name is None` (composite-KeyField models, ineligible
        for partial-write detection), the pipeline issues EXISTS only and the
        partial-write list is always empty — preserves the original behavior.

        Whitespace-only HGET values count as healthy (no whitespace stripping).

        Args:
            members: Class-set members (Redis keys) to classify.
            batch_size: Pipeline batch size.
            auto_key_field_name: Name of the model's AutoKeyField, or None.

        Returns:
            Tuple ``(absent_orphans, partial_write_orphans)`` of lists of keys.
        """
        absent_orphans: list = []
        partial_write_orphans: list = []
        eligible_for_partial = auto_key_field_name is not None

        for i in range(0, len(members), batch_size):
            batch = members[i : i + batch_size]
            pipe = get_REDIS_DB().pipeline()
            for key in batch:
                pipe.exists(key)
                if eligible_for_partial:
                    # Interleaved with EXISTS so one round-trip handles both.
                    pipe.hget(key, auto_key_field_name)
            results = pipe.execute()

            if eligible_for_partial:
                # 2:1 result-pairing: results[2*i] == EXISTS for batch[i],
                # results[2*i + 1] == HGET for batch[i].
                for j, key in enumerate(batch):
                    exists = results[2 * j]
                    hget_value = results[2 * j + 1]
                    if not exists:
                        absent_orphans.append(key)
                    elif hget_value is None or hget_value == b"" or hget_value == "":
                        partial_write_orphans.append(key)
            else:
                for key, exists in zip(batch, results):
                    if not exists:
                        absent_orphans.append(key)

        return absent_orphans, partial_write_orphans

    @classmethod
    def check_indexes(cls, batch_size: int = 1000) -> dict:
        """Read-only health check that counts orphaned index entries.

        Scans all five index types (class set, key fields, sorted fields,
        geo fields, composite indexes) and checks whether each referenced
        instance key still exists in Redis. Returns a structured dict with
        orphan counts per index type.

        For models whose primary key is a single ``AutoKeyField``, the
        class-set scan additionally detects **partial-write orphans**:
        hashes that exist in Redis but are missing the auto-key field
        (``id`` / ``uuid`` / ``_auto_key`` etc). These appear as ghost rows
        in ``query.all()`` and are reported under the ``partial_writes`` key.
        Models with composite KeyFields (no single AutoKeyField) skip this
        check; their ``partial_writes`` count is always 0.

        This method makes zero writes to Redis. It is safe to call in
        production at any time. Note that counts are point-in-time snapshots;
        concurrent writes may cause minor discrepancies. Avoid running during
        active migrations or HDEL-based field migrations: a brief HDEL window
        on the auto-key field can produce false-positive partial-write counts.

        Args:
            batch_size: Number of EXISTS commands per pipeline batch.
                Default is 1000. Lower values use less memory but require
                more round-trips. For AutoKeyField-eligible models, the
                class-set batch issues one EXISTS + one HGET per key in a
                single pipeline (one network round-trip per batch).

        Returns:
            Dict with orphan counts per index type::

                {
                    'class_set': int,         # absent-hash orphans
                    'partial_writes': int,    # hash exists but missing auto-key
                    'key_fields': {field_name: int, ...},
                    'sorted_fields': {field_name: int, ...},
                    'geo_fields': {field_name: int, ...},
                    'composite_indexes': {index_key: int, ...},
                    'legacy_hash': [field_name, ...],  # informational, below
                    'stale_bloom_staging': [redis_key, ...],  # likewise
                    'total': int,             # sum of all the above
                }

            ``legacy_hash`` names the ``ExistenceFilter`` fields whose filter
            is built with the v1 hash (#775). They answer correctly for every
            token they hold -- this is not an orphan count and is not in
            ``total`` -- but v1 packs similar tokens onto few bits, so their
            false-positive rate is far above ``error_rate``. Once every
            process runs popoto with #775, ``rebuild_indexes(
            bloom_hash_version=2)`` converts them.

            ``stale_bloom_staging`` lists staging keys a v2 bloom rebuild
            left behind when it died. Nothing reads or writes them; they
            expire on their own and the next v2 rebuild deletes them. Also
            informational and not in ``total``.

        Example:
            result = User.check_indexes()
            if result['total'] > 0:
                print(f"Found {result['total']} orphaned index entries")
                if result['partial_writes'] > 0:
                    print(
                        f"Of those, {result['partial_writes']} are corrupt "
                        f"hashes that will be DEL'd by clean_indexes()."
                    )
                User.rebuild_indexes()

        On a model bound to another backend (#759 M5) the same dict comes
        back from that backend's ``maintain("check")``; on Postgres it adds
        ``side_tables`` (orphan / missing / stale companion rows per field)
        and the five Redis index kinds are always ``0`` -- they are the
        table and its B-trees there (docs/features/postgres-backend.md).
        """
        backend = get_backend(cls)
        if backend.name != "redis":
            return backend.maintain(
                cls._meta.spec, "check", batch_size=batch_size, model=cls
            )

        def _count_orphans(keys_to_check: list) -> int:
            """Pipeline EXISTS in batches, return count of non-existent keys."""
            orphan_count = 0
            for i in range(0, len(keys_to_check), batch_size):
                batch = keys_to_check[i : i + batch_size]
                pipe = get_REDIS_DB().pipeline()
                for key in batch:
                    pipe.exists(key)
                results = pipe.execute()
                orphan_count += sum(1 for exists in results if not exists)
            return orphan_count

        def _scan_set_members(set_key: str) -> list:
            """SSCAN all members of a Redis set."""
            members = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().sscan(set_key, cursor, count=1000)
                members.extend(batch)
                if cursor == 0:
                    break
            return members

        def _scan_sorted_set_members(zset_key: str) -> list:
            """ZSCAN all members of a Redis sorted set."""
            members = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().zscan(zset_key, cursor, count=1000)
                members.extend(member for member, _score in batch)
                if cursor == 0:
                    break
            return members

        def _scan_hash_values(hash_key: str) -> list:
            """HSCAN all values of a Redis hash."""
            values = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().hscan(hash_key, cursor, count=1000)
                values.extend(batch.values())
                if cursor == 0:
                    break
            return values

        result: dict[str, Any] = {
            "class_set": 0,
            "partial_writes": 0,
            "key_fields": {},
            "sorted_fields": {},
            "geo_fields": {},
            "composite_indexes": {},
            "legacy_hash": [],
            "stale_bloom_staging": [],
            "total": 0,
        }

        # 1. Check class set (and detect partial-write orphans for
        #    AutoKeyField-eligible models).
        class_set_key = cls._meta.db_class_set_key.redis_key
        members = _scan_set_members(class_set_key)
        if members:
            auto_key_field_name = cls._get_auto_key_field_name()
            absent, partial_writes = cls._classify_class_set_orphans(
                members, batch_size, auto_key_field_name
            )
            result["class_set"] = len(absent)
            result["partial_writes"] = len(partial_writes)

        # 2. Check key field sets
        for field_name in cls._meta.key_field_names:
            field = cls._meta.fields[field_name]
            # Skip auto fields - they don't maintain index sets
            if getattr(field, "auto", False):
                continue
            base_key = field.get_special_use_field_db_key(cls, field_name)
            pattern = base_key.redis_key + ":*"
            field_orphans = 0
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                members = _scan_set_members(key)
                if members:
                    field_orphans += _count_orphans(members)
            result["key_fields"][field_name] = field_orphans

        # 3. Check sorted field sets
        for field_name in cls._meta.sorted_field_names:
            field = cls._meta.fields[field_name]
            base_key = field.get_special_use_field_db_key(cls, field_name)
            pattern = base_key.redis_key + "*"
            field_orphans = 0
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                members = _scan_sorted_set_members(key)
                if members:
                    field_orphans += _count_orphans(members)
            result["sorted_fields"][field_name] = field_orphans

        # 4. Check geo fields
        for field_name in cls._meta.geo_field_names:
            geo_key = GeoField.get_geo_db_key(cls, field_name)
            members = _scan_sorted_set_members(geo_key.redis_key)
            field_orphans = 0
            if members:
                field_orphans = _count_orphans(members)
            result["geo_fields"][field_name] = field_orphans

        # 5. Check composite indexes
        for field_names, is_unique in cls._meta.indexes:
            index_key = cls._meta.get_index_key(tuple(field_names))
            values = _scan_hash_values(index_key)
            index_orphans = 0
            if values:
                index_orphans = _count_orphans(values)
            result["composite_indexes"][index_key] = index_orphans

        # 6. Bloom filters on the v1 hash (#775), and staging keys a dead v2
        #    rebuild left. Informational: a v1 filter answers correctly for
        #    every token it holds, and a stale staging key is read by nothing,
        #    so neither is an orphan and both stay out of the total.
        blooms = cls._bloom_fields()
        result["legacy_hash"] = [
            field.name for field in blooms if field.hash_version(cls) == 1
        ]
        result["stale_bloom_staging"] = [
            key for field in blooms for key in field.stale_rebuild_staging(cls)
        ]

        # Compute total (includes partial-write orphans).
        result["total"] = (
            result["class_set"]
            + result["partial_writes"]
            + sum(result["key_fields"].values())
            + sum(result["sorted_fields"].values())
            + sum(result["geo_fields"].values())
            + sum(result["composite_indexes"].values())
        )

        return result

    @classmethod
    def _purge_orphan_keys(cls, redis_keys: "list[str] | set[str]") -> int:
        """Drop index memberships for hashes that no longer exist.

        ``Meta.ttl`` expires the hash only; Redis cannot expire a member of
        a set or sorted set. So a read that finds an index member with no
        hash behind it repairs the indexes it can derive from the key
        alone: the class set, every non-auto ``KeyField`` pointer set, and
        every sorted-set index whose partition values are key fields. Each
        orphan is handled by one Lua call that re-checks ``EXISTS`` on the
        hash before touching anything, so a record re-created under the
        same key between the read and the purge keeps its fresh index
        entries. One pipeline, no scan.

        Not covered, because they need the vanished field values:
        ``IndexedField``/``UniqueField``/``TagField`` pointer sets,
        ``GeoField`` indexes, ``Relationship`` reverse indexes, and sorted
        sets partitioned on non-key fields. :meth:`clean_indexes` handles
        those.

        Returns:
            Number of orphan keys processed.
        """
        keys = [
            k.decode("utf-8") if isinstance(k, bytes) else str(k) for k in redis_keys
        ]
        if not keys:
            return 0
        if get_backend(cls).name != "redis":
            # #759 M4: a non-Redis backend's indexes are transactional with
            # the row, so a vanished record leaves no membership behind.
            return 0
        meta = cls._meta  # type: ignore[attr-defined]
        pipe = get_REDIS_DB().pipeline()
        class_set_key = meta.db_class_set_key.redis_key
        for key in keys:
            index_keys: list[str] = [class_set_key]
            kinds: list[str] = ["s"]
            try:
                parts = DB_key.from_redis_key(key)
            except Exception:
                parts = None
            values: dict[str, str] = {}
            if parts is not None:
                for field_name in meta.key_field_names:
                    try:
                        values[field_name] = parts[
                            meta.get_db_key_index_position(field_name)
                        ]
                    except Exception:
                        continue
            for field_name in meta.key_field_names:
                field = meta.fields[field_name]
                if getattr(field, "auto", False) or field_name not in values:
                    continue
                index_keys.append(
                    DB_key(
                        field.get_special_use_field_db_key(cls, field_name),
                        values[field_name],
                    ).redis_key
                )
                kinds.append("s")
            for field_name in meta.sorted_field_names:
                field = meta.fields[field_name]
                partition = tuple(getattr(field, "partition_by", ()) or ())
                if any(name not in values for name in partition):
                    continue
                zset_key = field.get_sortedset_db_key(cls, field_name)
                for name in partition:
                    zset_key.append(values[name])
                index_keys.append(zset_key.redis_key)
                kinds.append("z")
            run_lua(
                pipe,
                PURGE_ORPHAN_LUA,
                1 + len(index_keys),
                key,
                *index_keys,
                *kinds,
            )
        try:
            pipe.execute()
        except Exception as exc:
            logger.warning("orphan purge for %s failed: %s", cls.__name__, exc)
        return len(keys)

    @classmethod
    def clean_indexes(cls, batch_size: int = 1000) -> int:
        """Remove orphaned entries from all secondary indexes.

        Scans all five index types (class set, key fields, sorted fields,
        geo fields, composite indexes) and removes entries that reference
        instance keys which no longer exist in Redis. This is the write
        counterpart to check_indexes().

        For models whose primary key is a single ``AutoKeyField``, the
        class-set scan additionally detects **partial-write orphans**:
        hashes that exist in Redis but are missing the auto-key field.
        Such hashes are unrecoverable from the application's perspective
        (``id`` is None, ``_redis_key`` cannot be computed, ``delete()``
        silently no-ops). For these orphans, ``clean_indexes()`` removes
        the class-set membership AND issues ``DEL`` on the corrupt hash —
        no Redis memory is left behind. Models with composite KeyFields
        (no single AutoKeyField) skip this check; their behavior is
        identical to before.

        Uses SCAN-based iteration (SSCAN, ZSCAN, HSCAN) instead of the
        KEYS command, making it safe to run on production databases.
        For best results, run during low-traffic periods to minimize
        the chance of race conditions with concurrent writes. **Do not
        run during active migrations or HDEL-based field migrations**: a
        brief HDEL window on the auto-key field can cause healthy hashes
        to be misclassified as partial-write orphans and deleted.

        Args:
            batch_size: Number of EXISTS/removal commands per pipeline
                batch. Default is 1000. Lower values use less memory
                but require more round-trips. For AutoKeyField-eligible
                models, the class-set batch issues one EXISTS + one HGET
                per key in a single pipeline (one network round-trip per
                batch).

        Returns:
            Total number of orphaned index entries removed (absent
            orphans + partial-write orphans + per-field orphans).

        Example:
            # Check first, then clean
            result = User.check_indexes()
            if result['total'] > 0:
                removed = User.clean_indexes()
                print(f"Removed {removed} orphaned index entries")

        On a model bound to another backend (#759 M5) this is that backend's
        ``maintain("clean")``: on Postgres, orphan companion rows and
        partial-write rows are deleted (docs/features/postgres-backend.md).
        """
        backend = get_backend(cls)
        if backend.name != "redis":
            return backend.maintain(
                cls._meta.spec, "clean", batch_size=batch_size, model=cls
            )

        def _collect_orphans(keys_to_check: list) -> list:
            """Pipeline EXISTS in batches, return list of non-existent keys."""
            orphans = []
            for i in range(0, len(keys_to_check), batch_size):
                batch = keys_to_check[i : i + batch_size]
                pipe = get_REDIS_DB().pipeline()
                for key in batch:
                    pipe.exists(key)
                results = pipe.execute()
                for key, exists in zip(batch, results):
                    if not exists:
                        orphans.append(key)
            return orphans

        def _scan_set_members(set_key: str) -> list:
            """SSCAN all members of a Redis set."""
            members = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().sscan(set_key, cursor, count=1000)
                members.extend(batch)
                if cursor == 0:
                    break
            return members

        def _scan_sorted_set_members(zset_key: str) -> list:
            """ZSCAN all members of a Redis sorted set."""
            members = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().zscan(zset_key, cursor, count=1000)
                members.extend(member for member, _score in batch)
                if cursor == 0:
                    break
            return members

        def _scan_hash_entries(hash_key: str) -> list:
            """HSCAN all key-value pairs of a Redis hash."""
            entries = []
            cursor = 0
            while True:
                cursor, batch = get_REDIS_DB().hscan(hash_key, cursor, count=1000)
                entries.extend(batch.items())
                if cursor == 0:
                    break
            return entries

        removed = 0

        # 1. Clean class set (and DEL partial-write orphans for
        #    AutoKeyField-eligible models).
        class_set_key = cls._meta.db_class_set_key.redis_key
        members = _scan_set_members(class_set_key)
        if members:
            auto_key_field_name = cls._get_auto_key_field_name()
            absent, partial_writes = cls._classify_class_set_orphans(
                members, batch_size, auto_key_field_name
            )
            if absent or partial_writes:
                pipe = get_REDIS_DB().pipeline()
                # Absent orphans: SREM the stale class-set membership
                # (hash is already gone — nothing to DEL).
                for orphan in absent:
                    pipe.srem(class_set_key, orphan)
                # Partial-write orphans: SREM AND DEL — the corrupt hash
                # is unrecoverable and must not linger in Redis.
                for orphan in partial_writes:
                    pipe.srem(class_set_key, orphan)
                    pipe.delete(orphan)
                pipe.execute()
                removed += len(absent) + len(partial_writes)

        # 2. Clean key field sets
        for field_name in cls._meta.key_field_names:
            field = cls._meta.fields[field_name]
            # Skip auto fields - they don't maintain index sets
            if getattr(field, "auto", False):
                continue
            base_key = field.get_special_use_field_db_key(cls, field_name)
            pattern = base_key.redis_key + ":*"
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                members = _scan_set_members(key)
                if members:
                    orphans = _collect_orphans(members)
                    if orphans:
                        pipe = get_REDIS_DB().pipeline()
                        for orphan in orphans:
                            pipe.srem(key, orphan)
                        pipe.execute()
                        removed += len(orphans)

        # 3. Clean sorted field sets
        for field_name in cls._meta.sorted_field_names:
            field = cls._meta.fields[field_name]
            base_key = field.get_special_use_field_db_key(cls, field_name)
            pattern = base_key.redis_key + "*"
            for key in get_REDIS_DB().scan_iter(match=pattern, count=1000):
                if isinstance(key, bytes):
                    key = key.decode("utf-8")
                members = _scan_sorted_set_members(key)
                if members:
                    orphans = _collect_orphans(members)
                    if orphans:
                        pipe = get_REDIS_DB().pipeline()
                        for orphan in orphans:
                            pipe.zrem(key, orphan)
                        pipe.execute()
                        removed += len(orphans)

        # 4. Clean geo fields
        for field_name in cls._meta.geo_field_names:
            geo_key = GeoField.get_geo_db_key(cls, field_name)
            members = _scan_sorted_set_members(geo_key.redis_key)
            if members:
                orphans = _collect_orphans(members)
                if orphans:
                    pipe = get_REDIS_DB().pipeline()
                    for orphan in orphans:
                        pipe.zrem(geo_key.redis_key, orphan)
                    pipe.execute()
                    removed += len(orphans)

        # 5. Clean composite indexes
        for field_names, is_unique in cls._meta.indexes:
            index_key = cls._meta.get_index_key(tuple(field_names))
            entries = _scan_hash_entries(index_key)
            if entries:
                # values are instance redis keys, keys are index hashes
                values_to_check = [value for _hash_field, value in entries]
                orphans = _collect_orphans(values_to_check)
                if orphans:
                    orphan_set = set(orphans)
                    pipe = get_REDIS_DB().pipeline()
                    for hash_field, value in entries:
                        if value in orphan_set:
                            pipe.hdel(index_key, hash_field)
                    pipe.execute()
                    removed += len(orphan_set)

        return removed

    # The three index-maintenance twins go through `_off_loop` (#788 review):
    # a Redis-bound model keeps the worker thread (`to_thread`, byte for byte),
    # and a Postgres-bound one runs `maintain` on the async backend, so every
    # statement -- the REINDEX CONCURRENTLY on its dedicated connection
    # included -- is an AsyncConnection on the running loop.

    @classmethod
    async def async_check_indexes(cls, batch_size: int = 1000) -> dict:
        """Async version of check_indexes().

        Runs the synchronous check_indexes() method off the event loop: in a
        worker thread on Redis, on the async backend on Postgres.

        Args:
            batch_size: Number of EXISTS commands per pipeline batch.

        Returns:
            Dict with orphan counts per index type (same as check_indexes).

        Example:
            result = await User.async_check_indexes()
            if result['total'] > 0:
                await User.async_rebuild_indexes()
        """
        return await _off_loop(cls, cls.check_indexes, batch_size=batch_size)

    @classmethod
    async def async_clean_indexes(cls, batch_size: int = 1000) -> int:
        """Async version of clean_indexes().

        Runs the synchronous clean_indexes() method off the event loop: in a
        worker thread on Redis, on the async backend on Postgres.

        Args:
            batch_size: Number of EXISTS/removal commands per pipeline
                batch.

        Returns:
            Total number of orphaned index entries removed.

        Example:
            result = await User.async_check_indexes()
            if result['total'] > 0:
                removed = await User.async_clean_indexes()
        """
        return await _off_loop(cls, cls.clean_indexes, batch_size=batch_size)

    @classmethod
    async def async_rebuild_indexes(
        cls, batch_size: int = 1000, bloom_hash_version: "int | None" = None
    ) -> int:
        """Async version of rebuild_indexes().

        Runs the synchronous rebuild_indexes() method off the event loop: in a
        worker thread on Redis, on the async backend on Postgres.

        Args:
            batch_size: Number of instances to process per pipeline batch.
            bloom_hash_version: As for :meth:`rebuild_indexes`: ``2``
                converts v1 bloom filters to v2 (only once every process runs
                popoto with #775), ``None`` keeps them.

        Returns:
            Number of instances processed.
        """
        return await _off_loop(
            cls,
            cls.rebuild_indexes,
            batch_size=batch_size,
            bloom_hash_version=bloom_hash_version,
        )

    @classmethod
    def raw_update(
        cls, redis_keys: list, batch_size: int = 1000, **field_values
    ) -> int:
        """Perform direct HSET updates on Redis hashes without hooks or validation.

        This is a low-level bulk update method designed for data migrations and
        transformations. It writes field values directly to Redis using HSET,
        bypassing all ORM machinery (on_save hooks, sorted set index updates,
        auto_now fields, validation, and class set membership).

        Values are msgpack-encoded to match the format used by normal Model.save(),
        so data written by raw_update can be read back by normal Model.query.get().

        Because indexes are NOT updated, you should call rebuild_indexes() after
        raw_update if any SortedField or other indexed fields were modified.

        Args:
            redis_keys: List of Redis key strings to update. Each key should be
                a valid model instance key (e.g., "ClassName:key_value").
            batch_size: Number of HSET commands to pipeline before executing.
                Larger values use more memory but reduce round-trips. Default 1000.
            **field_values: Field name/value pairs to set. Field names must
                correspond to fields defined on the model. Values are encoded
                using the same msgpack encoding as Model.save().

        Returns:
            Number of keys that were updated.

        Example:
            # Update all instances' name field without triggering hooks
            keys = [inst.db_key.redis_key for inst in MyModel.query.all()]
            MyModel.raw_update(keys, name="new_value")

            # Rebuild indexes if sorted/indexed fields were changed
            MyModel.rebuild_indexes()
        """
        if not redis_keys:
            return 0

        backend = get_backend(cls)
        if backend.name != "redis":
            # #759 M5: an UPDATE of those columns, with no hooks and no
            # side-table work, on the record rows that exist (Postgres).
            from ..backends.postgres.maintain import MAINTAIN_FIELD

            return backend.field_call(
                cls._meta.spec,
                MAINTAIN_FIELD,
                "raw_update",
                list(redis_keys),
                field_values,
                model=cls,
                batch_size=batch_size,
            )

        from .encoding import TYPE_ENCODER_DECODERS
        from ..redis_db import ENCODING

        import msgpack

        # Pre-encode all field values once (same encoding for every key)
        encoded_mapping = {}
        for field_name, value in field_values.items():
            field = cls._meta.fields.get(field_name)
            field_name_bytes = str(field_name).encode(ENCODING)

            if (
                value is not None
                and field is not None
                and field.type in TYPE_ENCODER_DECODERS
            ):
                encoded_value = msgpack.packb(
                    TYPE_ENCODER_DECODERS[field.type].encoder(value)
                )
            else:
                encoded_value = msgpack.packb(value)

            encoded_mapping[field_name_bytes] = encoded_value

        # Pipeline HSET commands in batches
        count = 0
        pipeline = get_REDIS_DB().pipeline()
        for i, redis_key in enumerate(redis_keys, start=1):
            pipeline.hset(redis_key, mapping=encoded_mapping)
            count += 1

            if i % batch_size == 0:
                pipeline.execute()
                pipeline = get_REDIS_DB().pipeline()

        # Execute any remaining commands in the pipeline
        if count % batch_size != 0:
            pipeline.execute()

        return count
