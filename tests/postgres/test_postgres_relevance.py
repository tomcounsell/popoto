"""``[PG-only]`` ``find_relevant``: recall over the caller's candidates, then the
judge, keeping only what passes the grade bar. Stub embedding provider and a
stub judge; made-up records."""

import datetime as dt

import pytest

np = pytest.importorskip("numpy")

import popoto  # noqa: E402
from popoto.backends import BackendCapabilityError  # noqa: E402
from popoto.embeddings import AbstractEmbeddingProvider  # noqa: E402
from popoto.fields.constants import Defaults  # noqa: E402
from popoto.recipes.relevance import (  # noqa: E402
    LLMRelevanceJudge,
    RelevanceJudgeError,
    find_relevant,
)

DIM = 8
#: Words that mean the same thing to the stub embedder: "credential" texts and
#: "secret" texts embed alike though they share no token.
SYNONYMS = {"credential": 0, "secret": 0, "password": 0, "lunch": 1, "pizza": 1}


class MeaningProvider(AbstractEmbeddingProvider):
    def embed(self, texts, input_type=None):
        out = []
        for text in texts:
            v = np.full(DIM, 0.01)
            for word in text.lower().split():
                axis = SYNONYMS.get(word.strip(".,?!:"))
                if axis is not None:
                    v[axis] += 1.0
            v[DIM - 1] += (sum(map(ord, text)) % 13) / 100.0
            out.append(v.tolist())
        return out

    @property
    def dimensions(self):
        return DIM

    @property
    def max_batch_size(self):
        return 64


PROVIDER = MeaningProvider()


class Note(popoto.Model):
    note_id = popoto.KeyField()
    team = popoto.KeyField(default="a")
    stamp = popoto.SortedField(type=float, default=0.0, partition_by="team")
    content = popoto.StringField(default="")
    words = popoto.BM25Field(source="content")
    embedding = popoto.EmbeddingField(source="content", provider=PROVIDER)
    speaker = popoto.StringField(null=True, default=None)
    occurred_at = popoto.DatetimeField(null=True, default=None)
    _memory_speaker_field = "speaker"
    _memory_time_field = "occurred_at"

    class Meta:
        backend = "postgres"


class BareNote(popoto.Model):
    """No declared time or speaker field; a field merely named ``speaker``."""

    note_id = popoto.KeyField()
    body = popoto.StringField(default="")
    speaker = popoto.StringField(null=True, default=None)
    words = popoto.BM25Field(source="body")

    class Meta:
        backend = "postgres"


class NoSearch(popoto.Model):
    note_id = popoto.KeyField()
    body = popoto.StringField(default="")

    class Meta:
        backend = "postgres"


class RedisNote(popoto.Model):
    note_id = popoto.KeyField()
    content = popoto.StringField(default="")
    words = popoto.BM25Field(source="content")


class ScriptedJudge:
    """``complete`` that grades candidates by a substring -> grade map and
    keeps every prompt it was sent."""

    def __init__(self, grades=None, reply=None):
        self.grades = grades or {}
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        if self.reply is not None:
            return self.reply
        out = []
        for line in prompt.splitlines():
            if not line.startswith("[") or "] " not in line:
                continue
            ident = line[1 : line.index("]")]
            if not ident.isdigit():
                continue
            for needle, grade in self.grades.items():
                if needle in line:
                    out.append(f'{{"id": {ident}, "grade": {grade}}}')
                    break
        return "[" + ", ".join(out) + "]"

    def candidates(self):
        (prompt,) = self.prompts
        return [ln for ln in prompt.splitlines() if ln[:1] == "[" and ln[1:2].isdigit()]


def _note(nid, content, team="a", speaker=None, day=None):
    when = dt.datetime(2026, 11, day, tzinfo=dt.timezone.utc) if day else None
    n = Note(note_id=nid, team=team, content=content, speaker=speaker, occurred_at=when)
    n.save()
    return n


def _key(nid, team="a"):
    return Note(note_id=nid, team=team).db_key.redis_key


def _corpus():
    _note("n1", "the staging password is in the team vault", speaker="Ana", day=6)
    _note("n2", "staging deploy runs at noon", speaker="Sam", day=7)
    _note("n3", "pizza for lunch on friday", speaker="Lee", day=8)
    _note("n4", "staging is down again", speaker="Sam", day=9)


def test_only_grades_at_or_above_the_bar_best_first(pg):
    _corpus()
    stub = ScriptedJudge({"vault": 3, "deploy": 2, "down again": 3, "pizza": 1})
    hits = find_relevant(Note, "staging", judge=LLMRelevanceJudge(stub))
    assert Defaults.RELEVANCE_MIN_GRADE == 3
    assert {r.note_id for r, _g in hits} == {"n1", "n4"}
    assert all(g == 3 for _r, g in hits)


def test_order_is_grade_then_first_stage_rank_and_capped(pg, monkeypatch):
    _corpus()
    monkeypatch.setattr(Defaults, "RELEVANCE_MIN_GRADE", 2)
    monkeypatch.setattr(Defaults, "RELEVANCE_LIMIT", 2)
    stub = ScriptedJudge({"vault": 2, "deploy": 3, "down again": 2})
    hits = find_relevant(Note, "staging", judge=LLMRelevanceJudge(stub))
    assert len(hits) == 2
    assert hits[0][0].note_id == "n2" and hits[0][1] == 3
    pool = [r.note_id for r, _ in Note.query.recall("staging", limit=30)]
    second = min(("n1", "n4"), key=pool.index)
    assert hits[1][0].note_id == second


def test_nothing_passes_returns_empty(pg):
    _corpus()
    stub = ScriptedJudge({"staging": 2})
    assert find_relevant(Note, "staging", judge=LLMRelevanceJudge(stub)) == []
    assert len(stub.prompts) == 1


def test_an_empty_pool_makes_no_judge_call(pg):
    _corpus()
    stub = ScriptedJudge({"vault": 3})
    assert (
        find_relevant(Note, "staging", judge=LLMRelevanceJudge(stub), allowed=[]) == []
    )
    assert stub.prompts == []


def test_allowed_scope_and_filters_bound_what_the_judge_sees(pg):
    _corpus()
    _note("x1", "staging password for team b", team="b")
    stub = ScriptedJudge({"staging": 3})
    find_relevant(
        Note,
        "staging",
        judge=LLMRelevanceJudge(stub),
        allowed=[_key("n2"), _key("n4"), _key("x1", "b")],
        scope="a",
    )
    seen = " ".join(stub.candidates())
    assert "deploy runs" in seen and "down again" in seen
    assert "vault" not in seen and "team b" not in seen
    stub2 = ScriptedJudge({"staging": 3})
    find_relevant(
        Note, "staging", judge=LLMRelevanceJudge(stub2), filters={"team": "b"}
    )
    assert [c for c in stub2.candidates()] and all(
        "team b" in c for c in stub2.candidates()
    )


def test_a_record_sharing_no_word_is_found_by_meaning(pg):
    """The vector arm finds a record in other words: "secret" for
    "credential", with no token in common."""
    _note("m1", "the secret lives in the vault", speaker="Ana", day=6)
    _note("m2", "pizza for lunch", speaker="Lee", day=7)
    stub = ScriptedJudge({"secret": 3})
    hits = find_relevant(Note, "credential?", judge=LLMRelevanceJudge(stub))
    assert [r.note_id for r, _ in hits] == ["m1"]
    assert Note.query.recall("credential?", weights={"vector": 0}) == []


def test_candidates_carry_date_and_speaker_and_the_prompt_now_and_context(pg):
    _corpus()
    stub = ScriptedJudge({})
    find_relevant(
        Note,
        "staging",
        judge=LLMRelevanceJudge(stub),
        context="Sam: anyone know the staging login?",
        now=dt.datetime(2026, 12, 31, tzinfo=dt.timezone.utc),
    )
    seen = stub.candidates()
    assert any(
        "] [2026-11-06 Fri] Ana: the staging password is in the team vault" in c
        for c in seen
    )
    (prompt,) = stub.prompts
    assert "Today is 2026-12-31 Thu." in prompt
    assert "anyone know the staging login?" in prompt


def test_text_field_and_an_undeclared_speaker(pg):
    BareNote(note_id="b1", body="staging password in vault", speaker="Ana").save()
    stub = ScriptedJudge({"vault": 3})
    hits = find_relevant(BareNote, "staging", judge=LLMRelevanceJudge(stub))
    assert [r.note_id for r, _ in hits] == ["b1"]
    assert stub.candidates() == ["[1] staging password in vault"]
    stub2 = ScriptedJudge({"Ana": 3})
    hits = find_relevant(
        BareNote, "staging", judge=LLMRelevanceJudge(stub2), text_field="speaker"
    )
    assert stub2.candidates() == ["[1] Ana"]


def test_a_model_with_no_search_source_or_an_unknown_text_field_raises(pg):
    stub = ScriptedJudge({})
    with pytest.raises(ValueError, match="text_field"):
        find_relevant(NoSearch, "x", judge=LLMRelevanceJudge(stub))
    with pytest.raises(ValueError, match="nope"):
        find_relevant(Note, "x", judge=LLMRelevanceJudge(stub), text_field="nope")


def test_an_unreadable_judge_reply_propagates(pg):
    _corpus()
    with pytest.raises(RelevanceJudgeError):
        find_relevant(
            Note, "staging", judge=LLMRelevanceJudge(ScriptedJudge(reply="?"))
        )


def test_redis_bound_models_are_refused():
    with pytest.raises(BackendCapabilityError):
        find_relevant(RedisNote, "x", judge=LLMRelevanceJudge(ScriptedJudge({})))
