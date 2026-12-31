"""Relevant recall: the few stored records a reply to a message needs, or none.

A first stage that matches words or vectors finds what *looks like* the
message; what a reply needs is often a record in other words (the fact behind
the question), and what looks most like it is often a look-alike (another
message of the same template). Ranking cannot fix the second: a ranker always
returns its top N. So relevant recall is two stages:

1. **Find** -- :meth:`Query.recall`: BM25 and the vector arm fused by RRF,
   over the caller's candidate set (``allowed=``), scope and filters. The
   vector arm is what finds a record that shares no word with the message.
2. **Judge** -- :class:`LLMRelevanceJudge`: one model call reads the message
   and every candidate and grades each 0-3. Only grades at or above
   ``Defaults.RELEVANCE_MIN_GRADE`` are shown, at most
   ``Defaults.RELEVANCE_LIMIT``, and the answer is often "nothing".

The judge takes ``complete(prompt) -> text``, so popoto depends on no LLM SDK:
wrap whatever client you have (Anthropic, OpenAI, OpenRouter, a local model),
as :class:`popoto.recipes.consolidation.ChatExtractionProvider` does.

Example::

    from popoto.recipes.relevance import LLMRelevanceJudge, find_relevant

    judge = LLMRelevanceJudge(lambda prompt: my_llm(prompt))
    for record, grade in find_relevant(Memory, "is the key in the vault?",
                                       judge=judge, now=time.time()):
        print(grade, record.content)

:func:`find_relevant` is Postgres-only, as ``recall`` is. The judge is also a
reranker (``callable(query, texts) -> scores``) for
``ContextAssembler(reranker=judge)`` on either backend; there it only
**reorders** -- the assembler drops nothing for a low grade -- and it sees
texts alone, without dates, speakers or the conversation.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, List, Optional, Sequence

from ..fields.constants import Defaults

__all__ = [
    "RELEVANCE_PROMPT",
    "LLMRelevanceJudge",
    "RelevanceJudgeError",
    "find_relevant",
    "sentence_arm",
    "split_sentences",
]


class RelevanceJudgeError(ValueError):
    """The judge's reply held no readable grades. Never guessed around: a
    silent fallback would show unjudged records as if they had passed."""


RELEVANCE_PROMPT = """\
You pick which stored memories someone needs in front of them to reply well
to a new message. Most memories that look similar are not needed: they share
words or a template with the message but are about something else.
{now}
{context}
The new message:
<message>
{message}
</message>

Stored memories, numbered:
<memories>
{candidates}
</memories>

Grade each memory:
- 3 needed: a correct reply depends on it. It states a fact, decision,
  instruction, preference or earlier answer the reply must use or must not
  contradict, about the specific thing the message is about.
- 2 helpful: about the same specific thing, and the reply is better with it.
- 1 related: same general topic, but it would not change the reply; or it only
  looks like the message (same words, same kind of post, other subject).
- 0 unrelated.

A memory that only repeats the message, or announces the same kind of event
about something else, is 1 at most. Judge the meaning, not shared words: a
memory in completely different words can be needed.

Reply with JSON only: a list of the memories you grade 2 or 3, like
[{"id": 4, "grade": 3}, {"id": 9, "grade": 2}], or [] if none is.
"""


def _parse_grades(raw: str, n: int) -> List[int]:
    """Grades for candidates ``1..n`` from the judge's reply. Accepts the list
    bare, in a fenced block, or after leading prose. Unlisted candidates grade 0; ids out of range
    are ignored, and a repeated id keeps its first grade."""
    text = (raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start = text.find("[")
    if start < 0:
        raise RelevanceJudgeError("no JSON in the relevance judge's reply")
    try:
        data, _end = json.JSONDecoder().raw_decode(text, start)
    except ValueError as exc:
        raise RelevanceJudgeError(
            "unreadable JSON in the relevance judge's reply"
        ) from exc
    if not isinstance(data, list):
        raise RelevanceJudgeError("no grade list in the relevance judge's reply")
    pairs: list[tuple[Any, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise RelevanceJudgeError("relevance grades must be objects")
        pairs.append((entry.get("id"), entry.get("grade")))
    grades = [0] * n
    seen: set[int] = set()
    for ident, grade in pairs:
        try:
            i, g = int(ident), int(grade)
        except (TypeError, ValueError):
            continue
        if not 1 <= i <= n or i in seen:
            continue
        seen.add(i)
        grades[i - 1] = max(0, min(3, g))
    return grades


def _cut(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _date_line(now: Any) -> str:
    if now is None:
        return ""
    if isinstance(now, (int, float)):
        now = datetime.fromtimestamp(float(now), timezone.utc)
    if isinstance(now, datetime):
        return f"\nToday is {now.strftime('%Y-%m-%d %a')}.\n"
    return f"\nToday is {now}.\n"


class LLMRelevanceJudge:
    """Grade candidates 0-3 for what a reply to a message needs, in one call.

    Args:
        complete: ``complete(prompt) -> reply text``, any chat model.
        prompt: Template with ``{message}``, ``{candidates}``, ``{now}`` and
            ``{context}`` placeholders. Default :data:`RELEVANCE_PROMPT`.

    Raises:
        RelevanceJudgeError: from :meth:`grade` on a reply with no readable
            grades.
    """

    def __init__(self, complete: Callable[[str], str], prompt: str = RELEVANCE_PROMPT):
        for slot in ("{message}", "{candidates}", "{now}", "{context}"):
            if slot not in prompt:
                raise ValueError(f"prompt must contain a {slot} placeholder")
        self._complete = complete
        self.prompt = prompt

    def render(
        self,
        message: str,
        candidates: Sequence[str],
        *,
        context: Optional[str] = None,
        now: Any = None,
    ) -> str:
        """The prompt :meth:`grade` sends. A missing ``now`` or ``context``
        leaves its line out."""
        limit = int(Defaults.RELEVANCE_CANDIDATE_CHARS)
        numbered = "\n".join(
            f"[{i}] {_cut(text, limit)}" for i, text in enumerate(candidates, 1)
        )
        ctx = ""
        if context and context.strip():
            ctx = (
                "\nThe conversation just before it (for reference; it is not a"
                " memory):\n<conversation>\n"
                + str(context).strip()[-int(Defaults.RELEVANCE_CONTEXT_CHARS) :]
                + "\n</conversation>\n"
            )
        return (
            self.prompt.replace("{now}", _date_line(now))
            .replace("{context}", ctx)
            .replace("{candidates}", numbered)
            .replace("{message}", str(message).strip())
        )

    def grade(
        self,
        message: str,
        candidates: Sequence[str],
        *,
        context: Optional[str] = None,
        now: Any = None,
    ) -> List[int]:
        """One grade (0-3) per candidate, in order. No candidates, no call."""
        if not candidates:
            return []
        reply = self._complete(
            self.render(message, candidates, context=context, now=now)
        )
        return _parse_grades(reply, len(candidates))

    def __call__(self, query: str, texts: Sequence[str]) -> List[float]:
        """The reranker form, ``ContextAssembler(reranker=judge)``: grades as
        scores. The assembler only reorders by them."""
        return [float(g) for g in self.grade(query, list(texts))]


def _declared(model_class: Any, attr: str) -> Optional[str]:
    name = getattr(model_class, attr, None)
    if name and name in model_class._meta.fields:
        return name
    return None


def _text_field(model_class: Any, text_field: Optional[str]) -> str:
    from ..fields.bm25_field import BM25Field
    from ..fields.embedding_field import EmbeddingField

    fields = model_class._meta.fields
    if text_field is not None:
        if text_field not in fields:
            raise ValueError(f"{model_class.__name__} has no field {text_field!r}")
        return text_field
    for kind in (BM25Field, EmbeddingField):
        for field in fields.values():
            if isinstance(field, kind) and getattr(field, "source", None):
                return str(field.source)
    raise ValueError(
        f"{model_class.__name__} has no BM25Field or EmbeddingField source; "
        "pass text_field="
    )


def find_relevant(
    model_class: Any,
    query: str,
    *,
    judge: LLMRelevanceJudge,
    allowed: Optional[Any] = None,
    scope: Any = None,
    filters: Optional[dict[str, Any]] = None,
    extra_arms: Optional[dict[str, Any]] = None,
    weights: Optional[dict[str, float]] = None,
    text_field: Optional[str] = None,
    context: Optional[str] = None,
    now: Any = None,
) -> list[tuple[Any, int]]:
    """``[PG-only]`` The records a reply to ``query`` needs: ``[(record,
    grade)]``, best grade first (first-stage rank breaks ties), at most
    ``Defaults.RELEVANCE_LIMIT``, each graded at least
    ``Defaults.RELEVANCE_MIN_GRADE``. ``[]`` when none qualifies -- the
    common case, and the point.

    Args:
        model_class: A Postgres-bound model with a ``BM25Field`` and/or an
            ``EmbeddingField`` (both, for search on meaning).
        query: The message.
        judge: The second stage.
        allowed, scope, filters, extra_arms, weights: Passed to
            :meth:`Query.recall`, which finds ``Defaults.RELEVANCE_POOL``
            candidates.
        text_field: The field the judge reads; default the ``source`` of the
            model's ``BM25Field``, else of its ``EmbeddingField``.
        context: The conversation before the message, for the judge only.
        now: The current time (epoch seconds or ``datetime``), for the judge.

    Each candidate is shown to the judge as ``[n] [2026-11-06 Fri] Alex:
    text``, with the date and speaker from the fields the model declares as
    ``_memory_time_field`` and ``_memory_speaker_field`` (as
    ``ContextAssembler`` and consolidation read them); a model that declares
    neither shows the text alone.

    Raises:
        BackendCapabilityError: on a Redis-bound model.
        RelevanceJudgeError: the judge's reply was unreadable.
    """
    from .context_assembler import _memory_prefix

    field = _text_field(model_class, text_field)
    speaker_field = _declared(model_class, "_memory_speaker_field")
    time_field = _declared(model_class, "_memory_time_field")
    hits = model_class.query.recall(
        query,
        allowed=allowed,
        scope=scope,
        filters=filters,
        extra_arms=extra_arms,
        weights=weights,
        limit=int(Defaults.RELEVANCE_POOL),
    )
    records = [r for r, _score in hits]
    texts = [
        _memory_prefix(r, speaker_field, time_field) + str(getattr(r, field, "") or "")
        for r in records
    ]
    grades = judge.grade(query, texts, context=context, now=now)
    bar = int(Defaults.RELEVANCE_MIN_GRADE)
    kept = [(g, i) for i, g in enumerate(grades) if g >= bar]
    kept.sort(key=lambda gi: (-gi[0], gi[1]))
    return [(records[i], g) for g, i in kept[: int(Defaults.RELEVANCE_LIMIT)]]


#: A sentence ends at ``.``, ``?`` or ``!`` (and any closing quote or bracket)
#: before whitespace and a capital, digit, quote or non-Latin character -- not
#: before a lowercase word, so "e.g. this" and "approx. two" stay whole, and a
#: dot inside a token ("v1.11.0", a URL) never ends one.
_SENTENCE_END = re.compile(r"""[.?!]['")\]]*(?=\s+[^a-z\s])""")
#: A list bullet: ``-``, ``*``, ``•`` or ``1.``/``1)`` at the start of a line.
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def split_sentences(text: str) -> list[str]:
    """``text`` as its sentences, in order: split at line breaks and at
    sentence ends, list bullets stripped, empty pieces dropped. A ``-``
    inside a line ("2-3", "follow-up") is not a bullet."""
    out: list[str] = []
    for line in str(text or "").splitlines():
        line = _BULLET.sub("", line).strip()
        start = 0
        for end in _SENTENCE_END.finditer(line):
            out.append(line[start : end.end()].strip())
            start = end.end()
        out.append(line[start:].strip())
    return [piece for piece in out if piece]


def sentence_arm(
    model_class: Any,
    text: str,
    *,
    allowed: Optional[Any] = None,
    scope: Any = None,
    filters: Optional[dict[str, Any]] = None,
    weights: Optional[dict[str, float]] = None,
    depth: Optional[int] = None,
) -> list[str]:
    """``[PG-only]`` Record keys for ``text`` searched one sentence at a time,
    for ``find_relevant(extra_arms={"reply": ...})``.

    One embedding of a long text that covers several things matches none of
    them well; each sentence searched on its own does. The first
    ``Defaults.RELEVANCE_MAX_SENTENCES`` sentences (:func:`split_sentences`)
    are each ranked as :meth:`Query.recall` ranks a query (BM25 and vector,
    fused), ``depth`` deep (default ``Defaults.RELEVANCE_POOL``), in one
    embedding call and one statement. A record keeps its best rank over all
    sentences; ties go to the earlier sentence, then to key order.

    ``weights`` set the ``bm25`` and ``vector`` arms. There is no decay arm:
    it would rank the same records first for every sentence. The vector arm
    is exact over the candidates, so on a large model pass ``allowed`` or
    ``scope``.

    Raises:
        BackendCapabilityError: on a Redis-bound model.
    """
    from ..backends import BackendCapabilityError, get_backend
    from ..models.query import QueryBuilder

    sentences = split_sentences(text)[: int(Defaults.RELEVANCE_MAX_SENTENCES)]
    backend = get_backend(model_class)
    if not hasattr(backend, "recall_each"):
        raise BackendCapabilityError(
            f"{model_class.__name__}: sentence_arm() is Postgres-only"
        )
    if not sentences:
        return []
    return backend.recall_each(
        model_class._meta.spec,
        sentences,
        scope=scope,
        filters=filters,
        weights=weights,
        limit=int(depth if depth is not None else Defaults.RELEVANCE_POOL),
        validity_field=QueryBuilder._validity_gate_field(model_class),
        allowed=allowed,
    )
