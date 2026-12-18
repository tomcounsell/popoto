# Consolidation: facts from a finished conversation

A memory stored turn by turn answers "what did they say just there" well, and
"how many times", "what is it now" or "what do they prefer" badly: the answer
is spread over many turns, often in different sessions, and whoever reads the
memories has to find and combine all of them. Consolidation reads one finished
thread (a session, a conversation, a document) and writes down the short,
self-contained facts in it as records of their own, beside the raw turns:

```
- [2023-05-08 Mon] Sam: A sunset over the lake. I finished it yesterday.   <- turn
- [2023-05-07 Sun] (fact) Sam painted a sunset over the lake.             <- fact
```

Each fact names who it is about, carries an absolute date (relative dates like
"yesterday" are resolved against the turn's own date), and keeps the keys of
the turns it came from. The turns are never changed.

## Using it

Consolidation is an explicit call. Nothing runs in `save()` and there is no
background job; call it when a thread is finished, with a model of your
choice:

```python
from popoto.recipes import DefaultMemory
from popoto.recipes.consolidation import ChatExtractionProvider, consolidate_thread

def complete(prompt: str) -> str:
    # Any chat model: OpenAI, Anthropic, OpenRouter, a local model.
    return client.chat.completions.create(
        model="...", messages=[{"role": "user", "content": prompt}], temperature=0
    ).choices[0].message.content

result = consolidate_thread(
    DefaultMemory, "agent-1", "session-42", ChatExtractionProvider(complete)
)
result.status          # "consolidated", "unchanged", "empty" or "failed"
result.facts_written
```

`ChatExtractionProvider` takes any `prompt -> text` function, so it adds no
dependency. It fills a fixed consolidation prompt
(`popoto.recipes.consolidation.CONSOLIDATION_PROMPT`) with the numbered thread
and reads the model's JSON fact list; it also accepts the facts one per line or
comma-separated, which smaller models often return instead of a list. Unlike
the turn extractors, which return an empty list when they fail, it raises on a
reply with no readable fact list: to `consolidate_thread` an empty list means
"nothing worth keeping" and would replace the thread's old facts with nothing,
so a failure has to look like one. Any
`AbstractExtractionProvider` whose facts set `source_indices` works in its
place.

The turns are read with `DefaultMemory`'s declarations: `thread` groups them,
`occurred_at` orders them (ties break by record key; turns without
`occurred_at` are kept, after the dated ones), and `speaker` and `occurred_at`
are shown to the model the same way `ContextAssembler` shows them to yours.
Save conversational memories with `thread`, `speaker` and `occurred_at` set.

## What a fact record holds

| Field | Value |
|---|---|
| `content` | the fact |
| `memory_kind` | `"fact"` (turns are `"turn"`, the default) |
| `derived_from` | keys of the turns it came from; a fact the model gave no valid source for is not written |
| `agent_id` | the thread's agent; facts never cross agents |
| `speaker` | set when every source turn has the same speaker |
| `occurred_at` | the fact's own date when the model gave one, else its latest source turn's |
| `thread` | **unset**: a fact is not a message in the conversation, so `neighbours` never treats it as one |

Another model can be consolidated by declaring the same class attributes
`DefaultMemory` declares: `_memory_thread_field`, `_memory_order_field`,
`_memory_kind_field`, `_memory_sources_field` (required) and
`_memory_speaker_field`, `_memory_time_field` (optional), plus an `agent_id`
field. A model missing a required declaration raises `ValueError`; nothing is
guessed from field names.

## Re-running

`ConsolidationState` keeps, per (model, agent, thread), a hash of the rendered
turns and the provider's prompt version, and the keys of the facts written.

- An unchanged thread makes no model call and writes nothing, so calling
  `consolidate_thread` again is cheap.
- A changed thread (a turn added or edited, or a new prompt) replaces exactly
  the facts the state lists; one already deleted (by eviction, say) is skipped.
- A provider error, or a reply with no readable fact list, writes nothing and
  leaves the turns, the old facts and the state as they were
  (`status == "failed"`, `result.error` says why).

## Reading facts back

`ContextAssembler` finds facts through `_memory_kind_field`. With the default
`derived="show"` they rank like any other record and render with a `(fact)`
marker in the `"content"` format; turns render exactly as before.
`derived="sources"` lets a fact be matched but gives its place to the turns it
came from (same partition, not already selected, within `max_items`), so the
context holds only original turns. A model that declares no kind field behaves
the same under either.

## Eviction

Facts are records like any other and count toward a model's per-agent cap.
`DefaultMemory` keeps 1000 records per agent and evicts the stalest past that,
so consolidating an agent near its cap evicts raw turns to make room. That is
deliberate: exempting facts would let consolidation grow an agent past its
cap. If you consolidate, raise the cap by the facts you expect (about one fact
per one to three turns in conversational data), with
`POPOTO_DEFAULT_MEMORY_MAX_RECORDS` or `_max_records_per_agent`.

## Cost

One model call per thread, over the thread's text. A thread of 20 turns is a
few thousand tokens in and a few hundred to a thousand out; on a small model
that is a fraction of a cent. Calls happen only in `consolidate_thread`.
