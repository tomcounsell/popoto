"""``[PG-only]`` ``allowed=`` on ``vector_search`` and ``recall``.

``allowed`` restricts a search to a caller's own candidate set (a computed set
of record keys). It is a hard predicate on the domain every arm ranks over --
the BM25, vector (HNSW statement included), decay and extra arms -- not a
filter applied after a top-N window: an allowed record that ranks far below
the arm depth over the whole model is still found. The same plumbing makes the
HNSW vector arm rank over recall's validity gate, which it used to apply only
after its top-``depth`` cut.
"""

import time

import pytest

np = pytest.importorskip("numpy")

import popoto  # noqa: E402
from popoto.backends import get_backend  # noqa: E402
from popoto.backends.postgres import search as search_mod  # noqa: E402
from popoto.embeddings import AbstractEmbeddingProvider  # noqa: E402
from popoto.fields.bm25_field import BM25Field  # noqa: E402
from popoto.fields.constants import Defaults  # noqa: E402
from popoto.fields.decaying_sorted_field import DecayingSortedField  # noqa: E402
from popoto.fields.embedding_field import EmbeddingField  # noqa: E402
from popoto.fields.supersession import SupersessionProtocol  # noqa: E402
from popoto.fields.validity_field import ValidityField  # noqa: E402

DIM = 8


class AxisProvider(AbstractEmbeddingProvider):
    """Text ``"near ..."`` points along axis 0 (where every query points),
    ``"far ..."`` along axis 1 with a small axis-0 component, anything else
    along axis 2. A small per-text offset keeps ranks strict."""

    def embed(self, texts, input_type=None):
        out = []
        for text in texts:
            v = np.zeros(DIM)
            if text.startswith("near"):
                v[0] = 1.0
            elif text.startswith("far"):
                v[0], v[1] = 0.2, 1.0
            else:
                v[2] = 1.0
            v[3] = (sum(map(ord, text)) % 97) / 1000.0
            out.append(v.tolist())
        return out

    @property
    def dimensions(self):
        return DIM

    @property
    def max_batch_size(self):
        return 64


PROVIDER = AxisProvider()


class AllowDoc(popoto.Model):
    name = popoto.UniqueKeyField()
    project = popoto.Field(type=str, default="p1")
    owner = popoto.IndexedField(type=str, null=True)
    stamp = popoto.SortedField(type=float, default=0.0, partition_by="project")
    text = popoto.StringField(default="")
    words = BM25Field(source="text")
    embedding = EmbeddingField(source="text", provider=PROVIDER)


class AllowFact(popoto.Model):
    name = popoto.UniqueKeyField()
    text = popoto.StringField(default="")
    words = BM25Field(source="text")
    embedding = EmbeddingField(source="text", provider=PROVIDER)
    relevance = DecayingSortedField()
    validity = ValidityField()


def _key(name, model=AllowDoc):
    return model(name=name).db_key.redis_key


def _crowd(n, project="p1", owner=None):
    """``n`` records nearer every query than any ``far`` one, matching the
    keyword ``alpha`` better too (it appears twice)."""
    for i in range(n):
        AllowDoc(
            name=f"near{i:03d}",
            text=f"near alpha alpha {i}",
            project=project,
            owner=owner,
        ).save()


def _vec(text="near query"):
    return PROVIDER.embed([text])[0]


@pytest.fixture
def hnsw(monkeypatch):
    """Take the HNSW path for any embedded count."""
    monkeypatch.setattr(Defaults, "PG_VECTOR_EXACT_MAX", 0)


# -- vector_search -------------------------------------------------------------


@pytest.mark.parametrize("path", ["exact", "hnsw"])
def test_vector_search_allowed_has_no_window(pg, monkeypatch, path):
    if path == "hnsw":
        monkeypatch.setattr(Defaults, "PG_VECTOR_EXACT_MAX", 0)
    depth = int(Defaults.PG_RECALL_ARM_DEPTH)
    _crowd(depth + 20)
    AllowDoc(name="target", text="far target").save()
    backend = get_backend(AllowDoc)
    spec = AllowDoc._meta.spec
    unrestricted = backend.vector_search(spec, "embedding", _vec(), limit=depth)
    assert _key("target") not in {rid.canonical for rid, _ in unrestricted}
    hits = backend.vector_search(
        spec, "embedding", _vec(), limit=3, allowed=[_key("target"), _key("near005")]
    )
    assert [rid.canonical for rid, _ in hits] == [_key("near005"), _key("target")]


def test_vector_search_allowed_empty_and_none(pg):
    _crowd(5)
    backend = get_backend(AllowDoc)
    spec = AllowDoc._meta.spec
    assert backend.vector_search(spec, "embedding", _vec(), limit=5, allowed=[]) == []
    plain = backend.vector_search(spec, "embedding", _vec(), limit=5)
    assert backend.vector_search(spec, "embedding", _vec(), limit=5, allowed=None) == (
        plain
    )
    assert len(plain) == 5


@pytest.mark.parametrize("path", ["exact", "hnsw"])
def test_vector_search_allowed_with_a_scope_where(pg, monkeypatch, path):
    """A ``where`` that is exactly a scope takes the narrow-table shortcut,
    which filters on the scope column alone; with ``allowed`` it must not."""
    if path == "hnsw":
        monkeypatch.setattr(Defaults, "PG_VECTOR_EXACT_MAX", 0)
    _crowd(10, project="p1")
    AllowDoc(name="other", text="near other", project="p2").save()
    backend = get_backend(AllowDoc)
    spec = AllowDoc._meta.spec
    from popoto.backends.types import Cond, Op

    where = Cond("project", Op.EXACT, "p1")
    allowed = [_key("near001"), _key("near002"), _key("other")]
    hits = backend.vector_search(
        spec, "embedding", _vec(), limit=10, where=where, allowed=allowed
    )
    assert {rid.canonical for rid, _ in hits} == {_key("near001"), _key("near002")}


def test_vector_search_accepts_record_ids_and_ignores_unknown_keys(pg):
    _crowd(4)
    backend = get_backend(AllowDoc)
    spec = AllowDoc._meta.spec
    from popoto.backends.types import RecordId

    rid = RecordId(spec.name, (), _key("near002"))
    hits = backend.vector_search(
        spec, "embedding", _vec(), limit=5, allowed=[rid, "AllowDoc:missing"]
    )
    assert [r.canonical for r, _ in hits] == [_key("near002")]


def test_vector_search_guard_fires_when_the_allowed_set_starves_hnsw(
    pg, monkeypatch, hnsw
):
    _crowd(30)
    backend = get_backend(AllowDoc)
    spec = AllowDoc._meta.spec
    starved = (
        "SET LOCAL hnsw.ef_search = 1; SET LOCAL hnsw.iterative_scan = off; "
        "SET LOCAL enable_seqscan = off; SET LOCAL enable_bitmapscan = off; "
        "SET LOCAL enable_sort = off; "
    )
    monkeypatch.setattr(
        search_mod.SearchMixin, "_hnsw_prefix", staticmethod(lambda: starved)
    )
    allowed = [_key(f"near{i:03d}") for i in (3, 17, 25)]
    from popoto.backends.postgres.search import _allowed_keys, _and_allowed

    cond = _and_allowed("TRUE", [], _allowed_keys(allowed))
    scored, info = backend._vector_arm(
        spec, "embedding", _vec(), limit=3, force="hnsw", cond=cond
    )
    assert info["embedded"] == 3
    assert info["guard"] is True
    assert {rid.canonical for rid, _ in scored} == set(allowed)


# -- recall ----------------------------------------------------------------------


@pytest.mark.parametrize("path", ["exact", "hnsw"])
def test_recall_allowed_has_no_window_in_either_arm(pg, monkeypatch, path):
    if path == "hnsw":
        monkeypatch.setattr(Defaults, "PG_VECTOR_EXACT_MAX", 0)
    depth = int(Defaults.PG_RECALL_ARM_DEPTH)
    _crowd(depth + 20)
    AllowDoc(name="target", text="far alpha target").save()
    backend = get_backend(AllowDoc)
    for weights in ({"bm25": 0}, {"vector": 0}):
        plain = AllowDoc.query.recall("near alpha", limit=depth, weights=weights)
        assert "target" not in {i.name for i, _ in plain}, weights
    allowed = [_key("target"), _key("near010")]
    for weights in ({"bm25": 0}, {"vector": 0}, None):
        hits = AllowDoc.query.recall(
            "near alpha", limit=5, allowed=allowed, weights=weights
        )
        assert {i.name for i, _ in hits} == {"target", "near010"}, weights
    assert backend._last_recall["vector"] == path


def test_recall_allowed_empty_none_and_instances(pg):
    _crowd(6)
    assert AllowDoc.query.recall("alpha", allowed=[]) == []
    plain = AllowDoc.query.recall("alpha", limit=6)
    same = AllowDoc.query.recall("alpha", limit=6, allowed=None)
    assert [(i.name, s) for i, s in same] == [(i.name, s) for i, s in plain]
    inst = AllowDoc.query.get(name="near004")
    hits = AllowDoc.query.recall("alpha", allowed=[inst, "AllowDoc:missing"])
    assert [i.name for i, _ in hits] == ["near004"]


@pytest.mark.parametrize("path", ["exact", "hnsw"])
def test_recall_allowed_and_scope_on_the_narrow_shortcut(pg, monkeypatch, path):
    """``scope=`` alone (no filters, no tags, no TTL) took the narrow-table
    shortcut, which filters on the scope column only. With ``allowed`` it is
    off, so the exact arm and the embedded count both see ``allowed``."""
    if path == "hnsw":
        monkeypatch.setattr(Defaults, "PG_VECTOR_EXACT_MAX", 0)
    _crowd(10, project="p1")
    AllowDoc(name="other", text="near alpha other", project="p2").save()
    backend = get_backend(AllowDoc)
    allowed = [_key("near001"), _key("near002"), _key("other")]
    hits = AllowDoc.query.recall(
        "alpha", scope="p1", allowed=allowed, weights={"bm25": 0}
    )
    assert {i.name for i, _ in hits} == {"near001", "near002"}
    assert backend._last_recall["embedded"] == 2
    assert backend._last_recall["vector"] == path


def test_recall_allowed_composes_with_filters(pg):
    _crowd(4, owner="alice")
    AllowDoc(name="bob1", text="near alpha bob", owner="bob").save()
    allowed = [_key("near001"), _key("bob1")]
    hits = AllowDoc.query.recall("alpha", filters={"owner": "alice"}, allowed=allowed)
    assert [i.name for i, _ in hits] == ["near001"]


def test_recall_extra_arms_are_fused_and_restricted(pg):
    _crowd(4)
    AllowDoc(name="zeta", text="unrelated words").save()
    # Only the extra arm ranks "zeta": the query matches no word of it and its
    # vector is orthogonal to the query's.
    hits = AllowDoc.query.recall(
        "alpha",
        limit=10,
        extra_arms={"rewrite": [_key("zeta")]},
        weights={"vector": 0},
    )
    assert "zeta" in {i.name for i, _ in hits}
    restricted = AllowDoc.query.recall(
        "alpha",
        limit=10,
        allowed=[_key("near001")],
        extra_arms={"rewrite": [_key("zeta")]},
    )
    assert [i.name for i, _ in restricted] == ["near001"]
    dropped = AllowDoc.query.recall(
        "alpha",
        limit=10,
        extra_arms={"rewrite": [_key("zeta")]},
        weights={"vector": 0, "rewrite": 0},
    )
    assert "zeta" not in {i.name for i, _ in dropped}


# -- the validity gate on the HNSW path (pre-existing bug) -------------------------


def test_recall_hnsw_vector_arm_ranks_within_the_validity_gate(pg, hnsw):
    """``depth`` closed records nearer the query than the one valid record
    used to fill the HNSW arm's top ``depth`` before the gate was applied, so
    the valid record never reached the vector arm."""
    depth = int(Defaults.PG_RECALL_ARM_DEPTH)
    now = time.time()
    keep = AllowFact(name="keep", text="far keep", validity=now - 1000)
    keep.save()
    for i in range(depth + 5):
        f = AllowFact(name=f"old{i:03d}", text=f"near old {i}", validity=now - 1000)
        f.save()
        SupersessionProtocol.invalidate(f, at=now - 500, superseded_by=keep)
    backend = get_backend(AllowFact)
    hits = AllowFact.query.recall("query", limit=5, weights={"bm25": 0, "decay": 0})
    assert backend._last_recall["vector"] == "hnsw"
    assert [i.name for i, _ in hits] == ["keep"]
