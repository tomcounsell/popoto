"""Consolidation: turn a finished thread into dated fact records (opt-in).

A conversation stored turn by turn answers "what did they say just there" well
and "how many times", "what is it now", "what do they prefer" badly: the
answer is spread over many turns, often in different sessions, and a reader
has to find and combine all of them. :func:`consolidate_thread` reads one
thread's turns, asks a model for the short, self-contained facts in it (who,
what, and when, with relative dates resolved against the turn's date), and
saves each fact as a record of the same model beside the raw turns. The turns
are never changed; every fact names the turns it came from.

Nothing here runs by itself. There is no hook in ``save()`` and no background
job: an application calls :func:`consolidate_thread` when a thread is finished
(the end of a session, say), with a provider it chooses. That is the only
place this module makes a model call.

How the recipe finds its fields
-------------------------------

By class declaration only, the same way ``ContextAssembler`` finds speaker,
time, thread and order (``DefaultMemory`` declares all six)::

    _memory_thread_field   = "thread"        # which turns belong together
    _memory_order_field    = "occurred_at"   # their order in the thread
    _memory_speaker_field  = "speaker"       # optional, rendered and copied
    _memory_time_field     = "occurred_at"   # optional, rendered and copied
    _memory_kind_field     = "memory_kind"   # "turn" (default) or "fact"
    _memory_sources_field  = "derived_from"  # keys of a fact's source turns

A model that declares no kind, sources or thread field cannot be consolidated
(``ValueError``); nothing is guessed from field names.

What a fact record holds
------------------------

* kind ``"fact"`` and the source turns' keys;
* the agent of the thread (facts never cross agents);
* the speaker, when every source turn has the same one;
* the fact's own date when the model gave one, else its latest source turn's
  time;
* **no thread value.** A fact is not a message in the conversation, so
  ``ContextAssembler(neighbours=N)`` never loads one as a neighbour or uses
  one as an anchor, and turn rendering is unchanged by facts being present.
  Which thread a fact came from is recorded in :class:`ConsolidationState`.

Turn order
----------

Turns are read in thread order: by the order field, ties broken by record
key. A turn with no order value (for ``DefaultMemory``, a turn saved without
``occurred_at``) is still included, after the ordered turns, in key order;
nothing in the thread is dropped.

Re-running
----------

:class:`ConsolidationState` keeps, per (model, agent, thread), a hash of the
rendered turns and the keys of the facts written. Re-running on an unchanged
thread makes no model call and writes nothing. A changed thread (a turn added
or edited) replaces exactly the facts its state lists; a listed fact deleted
meanwhile (by eviction, say) is skipped. A provider failure (an exception, or
output that is not the expected JSON) writes nothing and leaves the turns,
the old facts and the state as they were.

Eviction
--------

Facts are records like any other and count toward a model's per-agent cap.
``DefaultMemory`` keeps 1000 records per agent and evicts the stalest past
that, so consolidating an agent near its cap can evict raw turns to make room
for facts. That is deliberate: exempting facts would let consolidation grow
an agent past its cap. An application that consolidates should raise the cap
(``DefaultMemory._max_records_per_agent`` on a subclass, or
``POPOTO_DEFAULT_MEMORY_MAX_RECORDS``) by the number of facts it expects.

Example::

    from popoto.recipes import DefaultMemory
    from popoto.recipes.consolidation import (
        ChatExtractionProvider, consolidate_thread,
    )

    def complete(prompt: str) -> str:   # any chat model: OpenAI, Claude, local
        return my_llm(prompt)

    result = consolidate_thread(
        DefaultMemory, "agent-1", "session-42", ChatExtractionProvider(complete)
    )
    result.facts_written   # facts now stored beside the session's turns
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Callable, List, Optional, Sequence

from ..extraction import AbstractExtractionProvider, ExtractedFact
from ..fields.shortcuts import FloatField, KeyField, ListField, StringField
from ..models.base import Model

logger = logging.getLogger(__name__)

#: Kind value of a consolidated fact record.
FACT_KIND = "fact"

#: Kinds a provider may give a fact; anything else is stored as ``"fact"``'s
#: plain sense and the label is dropped.
FACT_LABELS = ("fact", "preference", "event", "plan")


CONSOLIDATION_PROMPT = """\
You are writing a memory for an assistant. Below is one conversation, one \
numbered message per line. Each line may start with the date it was written \
and who wrote it.

Write down every fact in it that could matter later, as a list of short, \
self-contained statements. Each statement must make sense on its own, months \
later, without the conversation:
- Name the person it is about (use their name, or "the user" when the speaker \
is the user); never "I", "he", "she" or "they" without a name.
- Put dates in absolute form. Resolve "yesterday", "last week", "two days \
ago" against the date of the message that says it, and give the result \
(YYYY-MM-DD, or "the week before 2023-05-08" when that is all that is known).
- Keep numbers, names, places, titles, quantities and amounts exactly.
- Record what people did, own, like, dislike, plan, decided, changed or \
stopped, and anything they counted or listed. When something changed, say \
both what it was and what it is now.
- From the assistant, keep only what it specifically recommended, named or \
gave the user (a title, a place, a number, a step), not general advice.
- One statement per fact; do not merge unrelated facts. Skip greetings and \
small talk.

Answer with JSON only: a list of objects
{"text": "<the statement>", "kind": "fact" | "preference" | "event" | "plan", \
"date": "<YYYY-MM-DD when the fact happened, or null>", "sources": \
[<numbers of the messages it comes from>]}
Answer [] when there is nothing worth keeping.

Conversation:
{conversation}
"""


class ConsolidationError(RuntimeError):
    """A provider's output could not be read as a fact list."""


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


def _json_values(text: str) -> List[Any]:
    """Every top-level JSON value in ``text``, in order.

    Reads a bare list, an object, JSON Lines, or objects separated by commas,
    skipping prose between values. Stops at the first unreadable value after
    something was read (a cut-off reply keeps what came before it).
    """
    decoder = json.JSONDecoder()
    values: List[Any] = []
    i, n = 0, len(text)
    while i < n:
        j = min(
            (k for k in (text.find("{", i), text.find("[", i)) if k >= 0),
            default=-1,
        )
        if j < 0:
            break
        try:
            value, end = decoder.raw_decode(text, j)
        except ValueError:
            if values:
                break
            i = j + 1
            continue
        values.append(value)
        i = end
    return values


def parse_fact_list(raw: str) -> List[ExtractedFact]:
    """Parse a provider's JSON fact list into :class:`ExtractedFact` objects.

    Accepts the list bare or inside a fenced code block, an object holding it
    under ``"facts"``, or the fact objects one per line (JSON Lines) or
    separated by commas, which smaller models often return instead of a
    list. Entries without text are skipped; ``sources`` that are not
    integers are dropped. Raises :class:`ConsolidationError` when no fact
    list can be read at all, so a malformed answer is never mistaken for
    "nothing to keep".
    """
    text = (raw or "").strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    values = _json_values(text)
    data: Any = None
    if len(values) == 1 and isinstance(values[0], list):
        data = values[0]
    elif len(values) == 1 and isinstance(values[0], dict):
        one = values[0]
        if isinstance(one.get("facts"), list):
            data = one["facts"]
        elif "text" in one:
            data = [one]
    elif values and all(isinstance(v, dict) for v in values):
        data = values
    if not isinstance(data, list):
        raise ConsolidationError("no JSON fact list in provider output")
    facts: List[ExtractedFact] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        body = entry.get("text")
        if not isinstance(body, str) or not body.strip():
            continue
        kind = entry.get("kind")
        sources = entry.get("sources") or []
        if not isinstance(sources, list):
            sources = [sources]
        indices = []
        for s in sources:
            if isinstance(s, bool):
                continue
            if isinstance(s, int):
                indices.append(s)
            elif isinstance(s, str) and s.strip().isdigit():
                indices.append(int(s.strip()))
        date = entry.get("date")
        entity = entry.get("entity")
        facts.append(
            ExtractedFact(
                text=body.strip(),
                entities=(
                    [entity.strip()]
                    if isinstance(entity, str) and entity.strip()
                    else []
                ),
                kind=kind if kind in FACT_LABELS else None,
                occurred_at=date if isinstance(date, str) and date.strip() else None,
                source_indices=indices,
            )
        )
    return facts


class ChatExtractionProvider(AbstractExtractionProvider):
    """Extraction through any chat model, given as ``complete(prompt) -> text``.

    No SDK dependency: the caller wraps whatever client it already has
    (OpenAI, Anthropic, OpenRouter, a local model). ``extract(text)`` fills
    the consolidation prompt with ``text`` (a numbered conversation, as
    :func:`consolidate_thread` renders it) and parses the JSON fact list.

    Unlike the fail-open turn extractors, ``extract`` raises
    :class:`ConsolidationError` on a reply with no readable fact list: an
    empty list means "nothing worth keeping" to :func:`consolidate_thread`,
    which would replace a thread's old facts with it.

    Args:
        complete: Callable taking the full prompt and returning the model's
            reply text.
        prompt: Template with a ``{conversation}`` placeholder. Default
            :data:`CONSOLIDATION_PROMPT`.
    """

    def __init__(
        self, complete: Callable[[str], str], prompt: str = CONSOLIDATION_PROMPT
    ):
        if "{conversation}" not in prompt:
            raise ValueError("prompt must contain a {conversation} placeholder")
        self._complete = complete
        self._prompt = prompt
        #: Identifies the prompt in :class:`ConsolidationState`'s hash, so a
        #: changed prompt re-consolidates instead of keeping stale facts.
        self.version = hashlib.sha256(prompt.encode()).hexdigest()[:16]

    def extract(self, text: str) -> List[ExtractedFact]:
        return parse_fact_list(
            self._complete(self._prompt.replace("{conversation}", text))
        )


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class ConsolidationState(Model):
    """What :func:`consolidate_thread` last wrote for one thread.

    One record per (model class, agent, thread). ``content_hash`` covers the
    rendered turns and the provider's prompt version; ``fact_keys`` lists the
    facts written, which a re-consolidation replaces.
    """

    state_id = KeyField()
    model_name = StringField(default="")
    agent_id = StringField(default="")
    thread = StringField(default="")
    content_hash = StringField(default="")
    fact_keys = ListField(default=list)
    updated_at = FloatField(default=0.0)


def _state_id(model_class: Any, agent_id: Any, thread: Any) -> str:
    raw = json.dumps([model_class.__name__, str(agent_id), str(thread)])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ---------------------------------------------------------------------------
# consolidate_thread
# ---------------------------------------------------------------------------


@dataclass
class ConsolidationResult:
    """Outcome of one :func:`consolidate_thread` call.

    ``status`` is ``"consolidated"``, ``"unchanged"`` (state hash matched; no
    model call), ``"empty"`` (no turns in the thread) or ``"failed"`` (the
    provider raised or returned unreadable output; nothing was written).
    """

    thread: Any
    status: str
    facts_written: int = 0
    facts_removed: int = 0
    facts_dropped_unsourced: int = 0
    fact_keys: List[str] = dataclass_field(default_factory=list)
    error: Optional[str] = None


def _declared(model_class: Any, attr: str) -> Optional[str]:
    name = getattr(model_class, attr, None)
    if name and name in model_class._meta.fields:
        return name
    return None


def _key(record: Any) -> str:
    return record.db_key.redis_key


def _order_value(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=_dt.timezone.utc)
        return value.timestamp()
    if isinstance(value, _dt.date):
        return float(
            _dt.datetime(
                value.year, value.month, value.day, tzinfo=_dt.timezone.utc
            ).timestamp()
        )
    return None


def thread_turns(model_class: Any, agent_id: Any, thread: Any) -> List[Any]:
    """The turns of one thread of one agent, in thread order (see module doc).

    Records whose kind is ``"fact"`` are never turns.
    """
    thread_field = _declared(model_class, "_memory_thread_field")
    if thread_field is None:
        raise ValueError(
            f"{model_class.__name__} declares no _memory_thread_field; "
            "consolidation reads a thread's turns through it"
        )
    order_field = _declared(model_class, "_memory_order_field")
    kind_field = _declared(model_class, "_memory_kind_field")
    records = list(
        model_class.query.filter(agent_id=agent_id, **{thread_field: thread})
    )
    if kind_field:
        records = [r for r in records if getattr(r, kind_field, None) != FACT_KIND]

    def sort_key(r: Any) -> tuple[bool, float, str]:
        pos = _order_value(getattr(r, order_field, None)) if order_field else None
        return (pos is None, pos if pos is not None else 0.0, _key(r))

    return sorted(records, key=sort_key)


def render_turns(model_class: Any, turns: Sequence[Any]) -> str:
    """Number the turns for the provider: ``[1] [2023-05-08 Mon] Alex: text``.

    Uses the same per-record rendering as ``ContextAssembler``'s ``"content"``
    format, so what the provider reads is what an answer model would read.
    """
    from .context_assembler import _serialize_record

    speaker_field = _declared(model_class, "_memory_speaker_field")
    time_field = _declared(model_class, "_memory_time_field")
    content_field = "content" if "content" in model_class._meta.fields else None
    lines = []
    for i, r in enumerate(turns, 1):
        text = _serialize_record(r, "content", content_field, speaker_field, time_field)
        lines.append(f"[{i}] " + " ".join((text or "").split()))
    return "\n".join(lines)


def _parse_date(value: Any) -> Optional[_dt.datetime]:
    if not isinstance(value, str):
        return None
    m = re.match(r"\s*(\d{4})-(\d{2})-(\d{2})", value)
    if not m:
        return None
    try:
        return _dt.datetime(
            int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=_dt.timezone.utc
        )
    except ValueError:
        return None


def _fact_time(
    fact: ExtractedFact, sources: List[Any], time_field: Optional[str]
) -> Any:
    own = _parse_date(fact.occurred_at)
    if own is not None:
        return own
    if not time_field:
        return None
    keyed: List[tuple[float, Any]] = []
    for r in sources:
        t = getattr(r, time_field, None)
        pos = _order_value(t)
        if pos is not None:
            keyed.append((pos, t))
    if not keyed:
        return None
    return max(keyed, key=lambda kt: kt[0])[1]


def consolidate_thread(
    model_class: Any,
    agent_id: Any,
    thread: Any,
    provider: AbstractExtractionProvider,
) -> ConsolidationResult:
    """Consolidate one thread's turns into fact records (see module doc).

    Args:
        model_class: The memory model. Must declare ``_memory_kind_field``,
            ``_memory_sources_field`` and ``_memory_thread_field``, and have an
            ``agent_id`` field (the partition ``ContextAssembler`` filters on).
        agent_id: Whose thread. Only this agent's turns are read and facts are
            written under this agent.
        thread: The thread value.
        provider: Turns the numbered thread into facts whose
            ``source_indices`` point at its lines; normally a
            :class:`ChatExtractionProvider`.

    Returns:
        A :class:`ConsolidationResult`.

    Raises:
        ValueError: The model lacks one of the declarations above.
    """
    kind_field = _declared(model_class, "_memory_kind_field")
    sources_field = _declared(model_class, "_memory_sources_field")
    missing = [
        attr
        for attr, name in (
            ("_memory_kind_field", kind_field),
            ("_memory_sources_field", sources_field),
            ("_memory_thread_field", _declared(model_class, "_memory_thread_field")),
        )
        if name is None
    ]
    if (
        missing
        or kind_field is None
        or sources_field is None
        or "agent_id" not in model_class._meta.fields
    ):
        raise ValueError(
            f"{model_class.__name__} cannot be consolidated: declare "
            + ", ".join(missing or ["an agent_id field"])
        )
    speaker_field = _declared(model_class, "_memory_speaker_field")
    time_field = _declared(model_class, "_memory_time_field")

    turns = thread_turns(model_class, agent_id, thread)
    if not turns:
        return ConsolidationResult(thread=thread, status="empty")
    rendered = render_turns(model_class, turns)
    version = str(getattr(provider, "version", "") or type(provider).__name__)
    digest = hashlib.sha256((version + "\n" + rendered).encode()).hexdigest()

    sid = _state_id(model_class, agent_id, thread)
    state = ConsolidationState.query.get(state_id=sid)
    if state is not None and state.content_hash == digest:
        return ConsolidationResult(
            thread=thread, status="unchanged", fact_keys=list(state.fact_keys or [])
        )

    try:
        facts = provider.extract(rendered)
    except Exception as exc:  # noqa: BLE001 - a provider failure writes nothing
        logger.warning("consolidation of thread %r failed: %s", thread, exc)
        return ConsolidationResult(thread=thread, status="failed", error=str(exc))

    # Build every fact record before touching the store, so a failure here
    # also leaves the old facts in place.
    new_records = []
    dropped = 0
    for fact in facts:
        idx = sorted({i for i in (fact.source_indices or []) if 1 <= i <= len(turns)})
        if not idx:
            dropped += 1
            continue
        sources = [turns[i - 1] for i in idx]
        kwargs: dict[str, Any] = {
            "agent_id": agent_id,
            "content": fact.text,
            kind_field: FACT_KIND,
            sources_field: [_key(r) for r in sources],
        }
        if speaker_field:
            speakers = {getattr(r, speaker_field, None) for r in sources}
            if len(speakers) == 1 and next(iter(speakers)):
                kwargs[speaker_field] = next(iter(speakers))
        if time_field:
            when = _fact_time(fact, sources, time_field)
            if when is not None:
                kwargs[time_field] = when
        new_records.append(model_class(**kwargs))

    removed = 0
    if state is not None:
        for key in state.fact_keys or []:
            old = model_class.query.get(redis_key=key)
            if old is not None:
                old.delete()
                removed += 1

    keys = []
    for rec in new_records:
        if rec.save():
            keys.append(_key(rec))
    if state is None:
        state = ConsolidationState(
            state_id=sid,
            model_name=model_class.__name__,
            agent_id=str(agent_id),
            thread=str(thread),
        )
    state.content_hash = digest
    state.fact_keys = keys
    state.updated_at = time.time()
    state.save()
    return ConsolidationResult(
        thread=thread,
        status="consolidated",
        facts_written=len(keys),
        facts_removed=removed,
        facts_dropped_unsourced=dropped,
        fact_keys=keys,
    )


# ---------------------------------------------------------------------------
# Observations: one running note per person or topic, across threads
# ---------------------------------------------------------------------------

#: Kind value of an observation record.
OBSERVATION_KIND = "observation"

#: Facts sent to the provider per call. An agent with more facts is observed
#: in chunks, and the chunks' notes are observed again (same prompt) until one
#: call holds them all. A magic number for tuning, not user config.
OBSERVATION_CHUNK = 600

OBSERVATION_PROMPT = """\
You keep an assistant's notes about the people, places, projects and topics \
in its memory. Below are facts it has collected from many conversations, one \
numbered fact per line, oldest first, each with its date when known.

Group the facts by who or what they are about and the kind of thing they \
record (for example "Alex's trips", "the user's car", "Sam's hobbies", "the \
user's workout routine"). For every group of two or more facts, write one \
note:
- Start with the subject by name ("the user" when it is the user).
- List every item in the group with its date, oldest first. Keep numbers, \
names, places, titles and amounts exactly. When the items can be counted, \
give the count ("3 trips: ...").
- When a value changed over time, give each value with its date and say \
which is the latest.
- Use only what the facts say; add nothing.

Answer with JSON only: a list of objects
{"entity": "<who or what the note is about>", "text": "<the note>", \
"sources": [<numbers of the facts it uses>]}
Answer [] when no group has two or more facts.

Facts:
{conversation}
"""


OBSERVATION_MERGE_PROMPT = """\
You keep an assistant's notes about the people, places, projects and topics \
in its memory. Below are notes written from different parts of its memory, \
one numbered note per line.

Merge the notes that are about the same subject and the same kind of thing \
into one note that keeps every item and date from each, oldest first, with \
the count when the items can be counted and the latest value of anything \
that changed. Keep every other note as it is. Use only what the notes say.

Answer with JSON only: a list of objects
{"entity": "<who or what the note is about>", "text": "<the note>", \
"sources": [<numbers of the notes it comes from>]}

Notes:
{conversation}
"""


class ObservationState(Model):
    """What :func:`observe_entities` last wrote for one agent.

    One record per (model class, agent). ``content_hash`` covers the facts
    observed and the provider's prompt version; ``observation_keys`` lists
    the observations written, which a re-run replaces.
    """

    state_id = KeyField()
    model_name = StringField(default="")
    agent_id = StringField(default="")
    content_hash = StringField(default="")
    observation_keys = ListField(default=list)
    updated_at = FloatField(default=0.0)


def _observation_state_id(model_class: Any, agent_id: Any) -> str:
    raw = json.dumps([model_class.__name__, str(agent_id), "observations"])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


@dataclass
class ObservationResult:
    """Outcome of one :func:`observe_entities` call.

    ``status`` is ``"observed"``, ``"unchanged"`` (no model call), ``"empty"``
    (the agent has no facts) or ``"failed"`` (a provider call raised or
    returned unreadable output; nothing was written).
    """

    status: str
    observations_written: int = 0
    observations_removed: int = 0
    observations_dropped_unsourced: int = 0
    calls: int = 0
    observation_keys: List[str] = dataclass_field(default_factory=list)
    error: Optional[str] = None


@dataclass
class _Note:
    text: str
    when: Any
    sources: List[str]  # fact keys


def agent_facts(model_class: Any, agent_id: Any) -> List[Any]:
    """The agent's consolidated facts, oldest first (ties by text, then key)."""
    kind_field = _declared(model_class, "_memory_kind_field")
    time_field = _declared(model_class, "_memory_time_field")
    if kind_field is None:
        return []
    facts = [
        r
        for r in model_class.query.filter(agent_id=agent_id)
        if getattr(r, kind_field, None) == FACT_KIND
    ]

    content_field = "content" if "content" in model_class._meta.fields else None

    def sort_key(r: Any) -> tuple[bool, float, str, str]:
        # Ties by text, then key: the same facts render the same prompt
        # whatever keys they were saved under, so a provider cache can hit.
        pos = _order_value(getattr(r, time_field, None)) if time_field else None
        text = str(getattr(r, content_field, "") or "") if content_field else ""
        return (pos is None, pos if pos is not None else 0.0, text, _key(r))

    return sorted(facts, key=sort_key)


def _render_notes(notes: Sequence[_Note]) -> str:
    lines = []
    for i, n in enumerate(notes, 1):
        stamp = _format_time(n.when)
        body = " ".join((n.text or "").split())
        lines.append(f"[{i}] [{stamp}] {body}" if stamp else f"[{i}] {body}")
    return "\n".join(lines)


def _format_time(value: Any) -> str:
    from .context_assembler import _format_memory_time

    return _format_memory_time(value) if value is not None else ""


def _latest(values: Sequence[Any]) -> Any:
    keyed = [(p, v) for v in values if (p := _order_value(v)) is not None]
    return max(keyed, key=lambda kv: kv[0])[1] if keyed else None


def _observe_once(
    notes: Sequence[_Note], provider: AbstractExtractionProvider
) -> tuple[List[_Note], int]:
    """One provider call over ``notes``; returns new notes and the number of
    returned notes dropped for citing no valid source."""
    out: List[_Note] = []
    dropped = 0
    for obs in provider.extract(_render_notes(notes)):
        idx = sorted({i for i in (obs.source_indices or []) if 1 <= i <= len(notes)})
        if not idx:
            dropped += 1
            continue
        used = [notes[i - 1] for i in idx]
        keys = list(dict.fromkeys(k for n in used for k in n.sources))
        when = _parse_date(obs.occurred_at) or _latest([n.when for n in used])
        out.append(_Note(obs.text, when, keys))
    return out, dropped


def observe_entities(
    model_class: Any,
    agent_id: Any,
    provider: AbstractExtractionProvider,
    merge_provider: Optional[AbstractExtractionProvider] = None,
) -> ObservationResult:
    """Write one running note per person or topic from an agent's facts.

    Reads every fact :func:`consolidate_thread` wrote for ``agent_id``,
    across all threads, oldest first, and asks ``provider`` (normally
    ``ChatExtractionProvider(complete, prompt=OBSERVATION_PROMPT)``) to group
    them by subject into notes that list every item with its date and give
    the latest value of anything that changed. Each note is saved as a record
    of the same model with kind ``"observation"``, the keys of the facts it
    used as its sources, no thread (so it is never a neighbour or an anchor),
    and the latest source date. Turns and facts are never changed.

    An agent with more than :data:`OBSERVATION_CHUNK` facts is observed in
    chunks, and the chunks' notes go to ``merge_provider`` (normally
    ``ChatExtractionProvider(complete, prompt=OBSERVATION_MERGE_PROMPT)``;
    default ``provider``) until one call holds them all, so notes about one
    subject from different chunks become one.

    Re-running with unchanged facts makes no call and writes nothing;
    changed facts replace exactly the observations the
    :class:`ObservationState` lists (one already deleted is skipped). A
    provider failure writes nothing and keeps the old observations and
    state. Observations count toward a per-agent record cap like facts do.

    A matched observation is shown to an answer model as its own text by
    ``ContextAssembler`` (it is the aggregate; unlike a fact, it is not
    replaced by sources).

    Raises:
        ValueError: The model lacks ``_memory_kind_field`` or
            ``_memory_sources_field``, or an ``agent_id`` field.
    """
    kind_field = _declared(model_class, "_memory_kind_field")
    sources_field = _declared(model_class, "_memory_sources_field")
    if (
        kind_field is None
        or sources_field is None
        or ("agent_id" not in model_class._meta.fields)
    ):
        missing = [
            a
            for a, n in (
                ("_memory_kind_field", kind_field),
                ("_memory_sources_field", sources_field),
            )
            if n is None
        ] or ["an agent_id field"]
        raise ValueError(
            f"{model_class.__name__} cannot be observed: declare " + ", ".join(missing)
        )
    time_field = _declared(model_class, "_memory_time_field")
    content_field = "content" if "content" in model_class._meta.fields else None

    facts = agent_facts(model_class, agent_id)
    if not facts:
        return ObservationResult(status="empty")
    notes = [
        _Note(
            str(getattr(f, content_field, "") or "") if content_field else str(f),
            getattr(f, time_field, None) if time_field else None,
            [_key(f)],
        )
        for f in facts
    ]
    version = str(getattr(provider, "version", "") or type(provider).__name__)
    digest = hashlib.sha256(
        (
            version
            + "\n"
            + "\n".join(_key(f) for f in facts)
            + "\n"
            + _render_notes(notes)
        ).encode()
    ).hexdigest()

    sid = _observation_state_id(model_class, agent_id)
    state = ObservationState.query.get(state_id=sid)
    if state is not None and state.content_hash == digest:
        return ObservationResult(
            status="unchanged", observation_keys=list(state.observation_keys or [])
        )

    calls = 0
    dropped = 0
    merger = merge_provider or provider
    try:
        level, dropped = _observe_once(notes[:OBSERVATION_CHUNK], provider)
        calls = 1
        if len(notes) > OBSERVATION_CHUNK:
            for i in range(OBSERVATION_CHUNK, len(notes), OBSERVATION_CHUNK):
                got, d = _observe_once(notes[i : i + OBSERVATION_CHUNK], provider)
                calls += 1
                dropped += d
                level.extend(got)
            # Merge the chunks' notes, in passes of at most one chunk, until
            # one pass holds them all (or a pass merges nothing).
            while True:
                nxt: List[_Note] = []
                for i in range(0, len(level), OBSERVATION_CHUNK):
                    got, d = _observe_once(level[i : i + OBSERVATION_CHUNK], merger)
                    calls += 1
                    dropped += d
                    nxt.extend(got)
                done = len(level) <= OBSERVATION_CHUNK or len(nxt) >= len(level)
                level = nxt
                if done:
                    break
    except Exception as exc:  # noqa: BLE001 - a provider failure writes nothing
        logger.warning("observation of agent %r failed: %s", agent_id, exc)
        return ObservationResult(status="failed", calls=calls, error=str(exc))

    new_records = []
    for n in level:
        kwargs: dict[str, Any] = {
            "agent_id": agent_id,
            kind_field: OBSERVATION_KIND,
            sources_field: n.sources,
        }
        if content_field:
            kwargs[content_field] = n.text
        if time_field and n.when is not None:
            kwargs[time_field] = n.when
        new_records.append(model_class(**kwargs))

    removed = 0
    if state is not None:
        for key in state.observation_keys or []:
            old = model_class.query.get(redis_key=key)
            if old is not None:
                old.delete()
                removed += 1
    keys = [_key(r) for r in new_records if r.save()]
    if state is None:
        state = ObservationState(
            state_id=sid, model_name=model_class.__name__, agent_id=str(agent_id)
        )
    state.content_hash = digest
    state.observation_keys = keys
    state.updated_at = time.time()
    state.save()
    return ObservationResult(
        status="observed",
        observations_written=len(keys),
        observations_removed=removed,
        observations_dropped_unsourced=dropped,
        calls=calls,
        observation_keys=keys,
    )
