"""``LLMRelevanceJudge``: the prompt it sends, how it reads the reply, and its
reranker form. The model is a stub ``complete``; no network."""

import pytest

import popoto
from popoto.fields.constants import Defaults
from popoto.recipes.context_assembler import ContextAssembler
from popoto.recipes.relevance import (
    RELEVANCE_PROMPT,
    LLMRelevanceJudge,
    RelevanceJudgeError,
    _parse_grades,
    split_sentences,
)


class Stub:
    def __init__(self, reply="[]"):
        self.reply = reply
        self.prompts = []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.reply


def test_prompt_numbers_every_candidate_with_now_and_context():
    stub = Stub('[{"id": 2, "grade": 3}]')
    judge = LLMRelevanceJudge(stub)
    grades = judge.grade(
        "where is the staging key?",
        ["[2026-11-06 Fri] Sam: unrelated", "[2026-11-07 Sat] Ana: it is in the vault"],
        context="Ana: we need staging access",
        now=1798675200.0,  # 2026-12-31 UTC
    )
    assert grades == [0, 3]
    (prompt,) = stub.prompts
    assert "[1] [2026-11-06 Fri] Sam: unrelated" in prompt
    assert "[2] [2026-11-07 Sat] Ana: it is in the vault" in prompt
    assert "where is the staging key?" in prompt
    assert "Today is 2026-12-31 Thu." in prompt
    assert "Ana: we need staging access" in prompt
    assert "{{" not in prompt and '[{"id": 4, "grade": 3}' in prompt


def test_prompt_without_now_or_context_leaves_those_lines_out():
    stub = Stub("[]")
    LLMRelevanceJudge(stub).grade("q", ["a"])
    (prompt,) = stub.prompts
    assert "Today is" not in prompt
    assert "<conversation>" not in prompt
    assert "{now}" not in prompt and "{context}" not in prompt


def test_candidate_text_is_cut_to_the_pinned_length(monkeypatch):
    monkeypatch.setattr(Defaults, "RELEVANCE_CANDIDATE_CHARS", 20)
    stub = Stub("[]")
    LLMRelevanceJudge(stub).grade("q", ["x" * 100])
    line = next(ln for ln in stub.prompts[0].splitlines() if ln.startswith("[1] "))
    assert len(line) == len("[1] ") + 20 and line.endswith("…")


def test_no_candidates_makes_no_call():
    stub = Stub()
    assert LLMRelevanceJudge(stub).grade("q", []) == []
    assert stub.prompts == []


@pytest.mark.parametrize(
    "reply, want",
    [
        ('[{"id": 1, "grade": 2}, {"id": 3, "grade": 3}]', [2, 0, 3]),
        ('```json\n[{"id": 2, "grade": 1}]\n```', [0, 1, 0]),
        ("[]", [0, 0, 0]),
        ('Here you go: [{"id": 1, "grade": 9}]', [3, 0, 0]),
        # out of range and repeated ids are ignored (first grade kept)
        (
            '[{"id": 0, "grade": 3}, {"id": 7, "grade": 3}, {"id": 2, "grade": 2},'
            ' {"id": 2, "grade": 0}]',
            [0, 2, 0],
        ),
        ('[{"id": "x", "grade": 3}, {"id": 1, "grade": null}]', [0, 0, 0]),
    ],
)
def test_grades_are_parsed(reply, want):
    assert _parse_grades(reply, 3) == want


@pytest.mark.parametrize("reply", ["", "no idea", "[1, 2]", "[{oops", '"three"'])
def test_unreadable_reply_raises(reply):
    with pytest.raises(RelevanceJudgeError):
        LLMRelevanceJudge(Stub(reply)).grade("q", ["a", "b"])


def test_a_prompt_must_keep_every_placeholder():
    with pytest.raises(ValueError, match="{context}"):
        LLMRelevanceJudge(Stub(), prompt=RELEVANCE_PROMPT.replace("{context}", ""))


def test_reranker_form_returns_grades_as_scores():
    judge = LLMRelevanceJudge(Stub('[{"id": 2, "grade": 3}]'))
    assert judge("q", ["a", "b"]) == [0.0, 3.0]


class JudgedNote(popoto.Model):
    note_id = popoto.AutoKeyField()
    content = popoto.StringField(default="")
    words = popoto.BM25Field(source="content")


def test_as_a_context_assembler_reranker_it_reorders_and_drops_nothing():
    for text in ("alpha one", "alpha two", "alpha three"):
        JudgedNote(content=text).save()
    try:
        stub = Stub()

        def complete(prompt):
            stub.prompts.append(prompt)
            # grade whichever candidate reads "alpha two" as needed
            lines = [ln for ln in prompt.splitlines() if ln[:1] == "["]
            pick = next(i for i, ln in enumerate(lines, 1) if "alpha two" in ln)
            return f'[{{"id": {pick}, "grade": 3}}]'

        assembler = ContextAssembler(
            model_class=JudgedNote,
            score_weights={"bm25": 1.0},
            max_items=3,
            reranker=LLMRelevanceJudge(complete),
        )
        result = assembler.assemble(query_cues={"topic": "alpha"})
        texts = [r.content for r in result.records]
        assert texts[0] == "alpha two"
        assert sorted(texts) == ["alpha one", "alpha three", "alpha two"]
        (prompt,) = stub.prompts
        assert "Today is" not in prompt and "<conversation>" not in prompt
    finally:
        for r in JudgedNote.query.all():
            r.delete()


@pytest.mark.parametrize(
    "text, want",
    [
        ("Hi there. How are you? Fine!", ["Hi there.", "How are you?", "Fine!"]),
        ("one line\nanother line", ["one line", "another line"]),
        (
            "- first\n  * second\n• third\n1. fourth\n2) fifth",
            ["first", "second", "third", "fourth", "fifth"],
        ),
        ("see e.g. this one. Next", ["see e.g. this one.", "Next"]),
        (
            "v1.11.0 is out. Read https://example.com/a.b now",
            ["v1.11.0 is out.", "Read https://example.com/a.b now"],
        ),
        (
            "takes 2-3 days, a follow-up - maybe",
            ["takes 2-3 days, a follow-up - maybe"],
        ),
        ('He said "done." Then left', ['He said "done."', "Then left"]),
        ("no end mark here", ["no end mark here"]),
        ("👍", ["👍"]),
        ("", []),
        ("  \n\t \n", []),
    ],
)
def test_split_sentences(text, want):
    assert split_sentences(text) == want
