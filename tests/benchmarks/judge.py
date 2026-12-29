"""End-to-end judged-answer protocol (Tier 5) — Mem0/GAM, pinned gpt-4o-mini judge.

This module adds the *generation + LLM-judge* stage the retrieval harness
(``run_external.py``, #394) deliberately stops before, so Popoto's numbers are
comparable to the published judged-accuracy leaderboards (Hindsight, Mem0, Zep,
Memori, Backboard). Strategy: ``docs/plans/benchmarking_strategy_2026-07.md``
§1.2; plan: ``docs/plans/judged_answer_harness.md``; issue #458.

Design invariants (issue #458):

- **Judge model + prompt are PINNED in-repo.** ``JUDGE_MODEL == "gpt-4o-mini"``
  and ``LLM_JUDGE_PROMPT`` is the Mem0 / GAM ``ACCURACY_PROMPT`` reproduced
  verbatim (arXiv:2504.19413). Judged accuracy drifts several points across
  judge models, so the judge identity (model id + prompt SHA-256) is recorded in
  every artifact. Tests assert the model string and the prompt hash so a silent
  swap/edit is a test failure.
- **The generator is also pinned** to the same ``gpt-4o-mini`` so the documented
  cost figures stay valid; there is no model-override flag.
- **Both calls use ``temperature=0``** for run-to-run reproducibility.
- **No hard ``openai`` dependency.** ``openai`` is an optional extra; it is
  imported lazily inside :func:`build_openai_client`. Every unit test injects a
  :class:`JudgeProtocol` fake, so the default suite needs neither ``openai`` nor
  an API key. Live runs skip gracefully when the key/library is absent (the same
  posture as hybrid's model download).

Protocol provenance:
    The judge is the Mem0 LoCoMo ``ACCURACY_PROMPT`` (LLM-as-a-Judge), published
    with the Mem0 paper (arXiv:2504.19413) and reused verbatim by downstream
    harnesses (e.g. MemPro arXiv:2606.00619, MemTensor/MemOS). Reusing it is what
    makes Popoto's numbers line up with the published tables. The judge parses a
    trailing ``{"label": "CORRECT"|"WRONG"}`` JSON object exactly as the source
    harness does, and treats any ambiguous/unparseable response as ``WRONG`` (the
    conservative default).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Protocol, Tuple

# ---------------------------------------------------------------------------
# Pinned identity (issue #458 requirements 1 & 2)
# ---------------------------------------------------------------------------

#: Judge model — PINNED. A silent swap breaks the "numbers line up with the
#: published tables" contract, so a test asserts this exact string.
JUDGE_MODEL = "gpt-4o-mini"

#: Answer generator — also pinned to the judge model so the documented cost
#: figures (both calls priced at gpt-4o-mini) stay valid. No override flag.
GENERATION_MODEL = "gpt-4o-mini"

#: Sampling temperature for both the generation and judge calls. Pinned to 0 so
#: judged accuracy is reproducible run-to-run; recorded in the judge-identity
#: block of the artifact.
JUDGE_TEMPERATURE = 0

#: System prompt for the judge, verbatim from the Mem0/GAM LoCoMo grader.
JUDGE_SYSTEM_PROMPT = (
    "You are an expert grader that determines if answers to questions match a "
    "gold standard answer"
)

#: The Mem0 / GAM ``ACCURACY_PROMPT`` (LLM-as-a-Judge), reproduced VERBATIM from
#: the published protocol (arXiv:2504.19413; Mem0 & MemTensor/MemOS evaluation
#: harnesses). ``{question}``/``{gold_answer}``/``{generated_answer}`` are the
#: only substitutions. Do NOT edit this text — the committed SHA-256 pin
#: (asserted in test_judged.py) exists precisely to make any edit a loud failure,
#: because judged accuracy is not comparable across prompt variants.
LLM_JUDGE_PROMPT = """\
Your task is to label an answer to a question as 'CORRECT' or 'WRONG'. You will be given the following data:
    (1) a question (posed by one user to another user),
    (2) a 'gold' (ground truth) answer,
    (3) a generated answer
which you will score as CORRECT/WRONG.

The point of the question is to ask about something one user should know about the other user based on their prior conversations.
The gold answer will usually be a concise and short answer that includes the referenced topic, for example:
Question: Do you remember what I got the last time I went to Hawaii?
Gold answer: A shell necklace
The generated answer might be much longer, but you should be generous with your grading - as long as it touches on the same topic as the gold answer, it should be counted as CORRECT.

For time related questions, the gold answer will be a specific date, month, year, etc. The generated answer might be much longer or use relative time references (like "last Tuesday" or "next month"), but you should be generous with your grading - as long as it refers to the same date or time period as the gold answer, it should be counted as CORRECT. Even if the format differs (e.g., "May 7th" vs "7 May"), consider it CORRECT if it's the same date.

Now it's time for the real question:
Question: {question}
Gold answer: {gold_answer}
Generated answer: {generated_answer}

First, provide a short (one sentence) explanation of your reasoning, then finish with CORRECT or WRONG.
Do NOT include both CORRECT and WRONG in your response, or it will break the evaluation script.

Just return the label CORRECT or WRONG in a json format with the key as "label"."""

#: The first answer prompt (#458), kept so earlier artifacts can be reproduced
#: with ``--answer-prompt minimal``. Grounded and concise, but it never tells
#: the model how to use dates or speakers, and its "say you do not have that
#: information" clause made the model refuse whenever the answer had to be
#: put together from more than one memory.
MINIMAL_ANSWER_PROMPT = """\
You are a helpful assistant answering a question using ONLY the memories below, \
which are excerpts retrieved from a user's prior conversations.

Memories:
{context}

Question: {question}

Answer the question as concisely as possible using only the information in the \
memories. If the memories do not contain the information needed to answer, say \
you do not have that information. Do not invent facts that are not supported by \
the memories."""

#: Reference prompt for answering from assembled memories (plan
#: memory_hill_climb_2026_12, step 2). Harness, not popoto: it changes how the
#: answer model *uses* what popoto retrieved, and docs/features/
#: context-assembler.md recommends the same text to users. Written from the
#: failure classes seen in judged runs (relative dates left unresolved, facts
#: spread over several memories not combined, refusals when the evidence was
#: present), never from benchmark questions. Not part of the pinned judge
#: protocol; its SHA-256 goes in every artifact.
ANSWER_GENERATION_PROMPT = """\
You are answering a question from memories of past conversations. Each memory \
may begin with the date it happened, in brackets, and the name of who said it. \
The memories may begin with the current date.

Memories:
{context}

Question: {question}

How to answer:
- Use only the memories as your source of facts.
- Attribute facts to the right person: "I" in a memory is that memory's \
speaker. When the question says "I" or "my", it means the user asking.
- Resolve relative times ("yesterday", "last week", "next month") against the \
date of the memory they appear in, and answer with the resulting date or \
period. Work out durations and "how long ago" from the dates given.
- If the answer is spread over several memories, combine all of them: list, \
count, add up or compare across them, counting each thing once.
- If memories disagree, the most recent one is current, unless the question \
asks about an earlier time.
- If the question asks what someone would like, prefer or do, infer it from \
what the memories show about them.
- Answer concisely. Say you do not have the information only if no memory is \
relevant to the question."""

#: The reference prompt with inference allowed (plan
#: memory_hill_climb_round4_2026_12, step 4). Harness, not popoto. Written from
#: one failure class in judged runs: the answer model declining to infer when
#: the memories plus general knowledge settle it (a city named but "the
#: memories don't say which state"; traits shown but "no memory states" the
#: likely choice). Two lines differ from ``reference``: facts about the people
#: come from the memories, general knowledge may interpret them; and a "what
#: is likely" question gets the likeliest answer, marked as a guess.
INFERENCE_ANSWER_PROMPT = ANSWER_GENERATION_PROMPT.replace(
    "- Use only the memories as your source of facts.\n",
    "- Take facts about the people and events only from the memories. You may "
    "use general knowledge to interpret them (where a named place is, what a "
    "job or condition usually involves).\n",
).replace(
    "what the memories show about them.\n",
    "what the memories show about them. When the question asks what is likely "
    "or possible, give the likeliest answer the memories support and say it "
    "is a guess, rather than saying you do not know.\n",
)

#: Selectable answer prompts (``run_external.py --answer-prompt``).
ANSWER_PROMPTS = {
    "reference": ANSWER_GENERATION_PROMPT,
    "minimal": MINIMAL_ANSWER_PROMPT,
    "inference": INFERENCE_ANSWER_PROMPT,
}


# ---------------------------------------------------------------------------
# Prompt fingerprinting
# ---------------------------------------------------------------------------


def prompt_sha256(text: str) -> str:
    """Return the hex SHA-256 of ``text``.

    Used to fingerprint the exact judge / generation prompt in the committed
    artifact so any future edit is visible as a hash change.
    """
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Client protocol + OpenAI adapter (lazy import — no hard dependency)
# ---------------------------------------------------------------------------


class JudgeProtocol(Protocol):
    """Minimal chat interface the harness needs from an LLM client.

    Implemented by :class:`_OpenAIAdapter` for live runs and by a trivial fake in
    tests, so no test requires ``openai`` or an API key.
    """

    def chat(self, model: str, messages: List[dict], temperature: float) -> str:
        """Return the assistant message content for a chat completion."""
        ...


#: OpenRouter's OpenAI-compatible endpoint. Used when ``OPENROUTER_API_KEY`` is
#: set, so the climb's runs bill to one key whose spend is readable.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

#: The one upstream provider allowed to serve a call. OpenRouter can route
#: ``openai/gpt-4o-mini`` to more than one upstream, and a re-routed call is a
#: different model deployment, so judged scores would not be comparable across
#: runs. Requests pin it with fallbacks off; a call served by anyone else is
#: raised as an error (the per-item caller records it as a judge error).
OPENROUTER_PROVIDER = "OpenAI"


@dataclass(frozen=True)
class ModelSettings:
    """How one OpenRouter model id is called: the upstream it is pinned to,
    and its reasoning effort (``None`` sends no reasoning field)."""

    provider: str
    reasoning_effort: Optional[str] = None


#: Per-model call settings on OpenRouter, keyed by OpenRouter id. A model id
#: not listed here and not under ``openai/`` cannot be called through
#: OpenRouter (raised, so a typo never runs on an unpinned upstream).
OPENROUTER_MODEL_SETTINGS: Dict[str, ModelSettings] = {
    # Meta's own endpoint. Reasoning cannot be switched off on this model;
    # "minimal" is the lowest effort it accepts, and reasoning tokens bill as
    # output, so the effort is pinned with the model.
    "meta/muse-ember-1.1": ModelSettings("Meta", "minimal"),
    # Hindsight's paper judge (arXiv:2512.12818 section 7.3), used only to
    # re-judge stored answers for the side-by-side reading (plan
    # memory_hill_climb_round3_2026_12, step 0b). Open weights, many upstreams;
    # pinned to DeepInfra's bf16 endpoint, reasoning "low".
    "openai/gpt-oss-120b": ModelSettings("DeepInfra", "low"),
}


@dataclass(frozen=True)
class ModelPair:
    """A named, pinned (answer model, judge model) pair for a judged run."""

    name: str
    answer_model: str
    judge_model: str


#: Pairs selectable with ``run_external.py --models``. A climb fixes one pair
#: for every step so steps stay comparable; the pair is recorded in the
#: artifact's judge identity.
MODEL_PAIRS: Dict[str, ModelPair] = {
    "gpt-4o-mini": ModelPair("gpt-4o-mini", GENERATION_MODEL, JUDGE_MODEL),
    "muse-ember-1.1": ModelPair(
        "muse-ember-1.1", "meta/muse-ember-1.1", "meta/muse-ember-1.1"
    ),
    # Re-judging only (``hill_climb.py rejudge``): Hindsight's judge model over
    # answers the climb's pair already wrote. Never a climb pair.
    "gpt-oss-120b-judge": ModelPair(
        "gpt-oss-120b-judge", "meta/muse-ember-1.1", "openai/gpt-oss-120b"
    ),
}

DEFAULT_MODEL_PAIR = "gpt-4o-mini"


def _openrouter_id(model: str) -> str:
    return model if "/" in model else f"openai/{model}"


def openrouter_settings(model: str) -> ModelSettings:
    """Provider pin and reasoning effort for ``model`` on OpenRouter."""
    mid = _openrouter_id(model)
    if mid in OPENROUTER_MODEL_SETTINGS:
        return OPENROUTER_MODEL_SETTINGS[mid]
    if mid.startswith("openai/"):
        return ModelSettings(OPENROUTER_PROVIDER)
    raise ValueError(
        f"no provider pin for {mid!r}; add it to OPENROUTER_MODEL_SETTINGS"
    )


class ServedByWrongProviderError(RuntimeError):
    """Raised when OpenRouter reports a provider other than the pinned one."""


class UsageLedger:
    """Per-run tally of LLM calls, tokens, measured cost and served providers.

    ``cost_usd`` sums only costs the endpoint reported. A call whose response
    carried no cost is counted in ``cost_missing_calls`` and never added as 0,
    so a total with missing calls is visibly incomplete rather than low.
    Thread-safe: the judged stage may run calls concurrently.
    """

    def __init__(self) -> None:
        import threading

        self._lock = threading.Lock()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_usd = 0.0
        self.cost_missing_calls = 0
        self.providers: dict = {}

    def record(self, *, prompt_tokens, completion_tokens, cost, provider) -> None:
        with self._lock:
            self.calls += 1
            self.prompt_tokens += int(prompt_tokens or 0)
            self.completion_tokens += int(completion_tokens or 0)
            if cost is None:
                self.cost_missing_calls += 1
            else:
                self.cost_usd += float(cost)
            key = provider or "(unreported)"
            self.providers[key] = self.providers.get(key, 0) + 1

    def to_dict(self) -> dict:
        with self._lock:
            return {
                "calls": self.calls,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "cost_usd": round(self.cost_usd, 6),
                "cost_missing_calls": self.cost_missing_calls,
                "cost_complete": self.cost_missing_calls == 0,
                "providers": dict(self.providers),
            }


class _OpenAIAdapter:
    """Adapts an ``openai.OpenAI`` client to :class:`JudgeProtocol`.

    With ``openrouter=True`` bare OpenAI model ids are mapped to OpenRouter's
    ``openai/`` namespace, every request pins the model's provider (see
    :func:`openrouter_settings`) with fallbacks off, sends its reasoning
    effort when it has one, and asks for usage accounting; a call reported as
    served by another provider is raised. Either way, each call's usage is
    recorded in :attr:`ledger`. ``pair`` names the answer and judge models
    :func:`generate_answer` and :func:`judge_answer` use with this client.
    """

    def __init__(
        self, client, *, openrouter: bool = False, pair: Optional[ModelPair] = None
    ) -> None:
        self._client = client
        self._openrouter = openrouter
        self.pair = pair or MODEL_PAIRS[DEFAULT_MODEL_PAIR]
        self.answer_model = self.pair.answer_model
        self.judge_model = self.pair.judge_model
        self.ledger = UsageLedger()
        self.endpoint = OPENROUTER_BASE_URL if openrouter else "openai"

    def chat(
        self,
        model: str,
        messages: List[dict],
        temperature: float,
        max_tokens: int | None = None,
    ) -> str:
        kwargs: dict = {}
        if max_tokens is not None:
            kwargs["max_tokens"] = max_tokens
        pinned = None
        if self._openrouter:
            model = _openrouter_id(model)
            settings = openrouter_settings(model)
            pinned = settings.provider
            kwargs["extra_body"] = {
                "provider": {
                    "order": [pinned],
                    "allow_fallbacks": False,
                },
                "usage": {"include": True},
            }
            if settings.reasoning_effort is not None:
                kwargs["extra_body"]["reasoning"] = {
                    "effort": settings.reasoning_effort
                }
        resp = self._client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temperature,
            **kwargs,
        )
        usage = getattr(resp, "usage", None)
        provider = _extra(resp, "provider")
        self.ledger.record(
            prompt_tokens=getattr(usage, "prompt_tokens", 0) if usage else 0,
            completion_tokens=getattr(usage, "completion_tokens", 0) if usage else 0,
            cost=_extra(usage, "cost") if usage is not None else None,
            provider=provider if self._openrouter else "openai",
        )
        # An unreported provider is recorded as such, not raised: the request
        # already pinned the upstream with fallbacks off.
        if pinned is not None and provider is not None and provider != pinned:
            raise ServedByWrongProviderError(
                f"call served by {provider!r}, pinned {pinned!r}"
            )
        return resp.choices[0].message.content or ""


def _extra(obj, name):
    """Read a provider-specific field off an ``openai`` response object.

    OpenRouter adds fields (``provider``, ``usage.cost``) the SDK's models do
    not declare; they land in pydantic's ``model_extra`` or as attributes.
    """
    if obj is None:
        return None
    val = getattr(obj, name, None)
    if val is not None:
        return val
    extra = getattr(obj, "model_extra", None) or {}
    return extra.get(name)


def endpoint_name() -> str:
    """``"openrouter"`` when ``OPENROUTER_API_KEY`` is set, else ``"openai"``."""
    return "openrouter" if os.environ.get("OPENROUTER_API_KEY") else "openai"


def is_judge_available() -> bool:
    """True iff ``openai`` is importable AND an API key is set.

    Either ``OPENROUTER_API_KEY`` (preferred) or ``OPENAI_API_KEY``. Mirrors
    hybrid's capability check: a missing key/library is a graceful skip, not a
    failure.
    """
    if not (os.environ.get("OPENROUTER_API_KEY") or os.environ.get("OPENAI_API_KEY")):
        return False
    try:
        import openai  # noqa: F401
    except ImportError:
        return False
    return True


def build_openai_client(pair: str = DEFAULT_MODEL_PAIR) -> JudgeProtocol:
    """Construct a live :class:`JudgeProtocol` for the pinned models.

    Uses OpenRouter when ``OPENROUTER_API_KEY`` is set (pinned provider, usage
    accounting), else OpenAI directly with ``OPENAI_API_KEY``. Lazily imports
    ``openai`` (optional extra). Call :func:`is_judge_available` first to skip
    gracefully.

    ``pair`` names an entry of :data:`MODEL_PAIRS`; a pair whose models live
    outside OpenAI needs ``OPENROUTER_API_KEY``.

    Raises:
        RuntimeError: If ``openai`` is not installed or no API key is set.
    """
    model_pair = MODEL_PAIRS[pair]
    router_key = os.environ.get("OPENROUTER_API_KEY")
    if not (router_key or os.environ.get("OPENAI_API_KEY")):
        raise RuntimeError(
            "Neither OPENROUTER_API_KEY nor OPENAI_API_KEY is set — the judged "
            "harness needs an API key. Set one or run without --judged."
        )
    try:
        import openai
    except ImportError as exc:  # pragma: no cover - exercised via monkeypatch
        raise RuntimeError(
            "openai is required for --judged runs. Install it with: "
            "pip install -e '.[openai]'"
        ) from exc
    if router_key:
        return _OpenAIAdapter(
            openai.OpenAI(base_url=OPENROUTER_BASE_URL, api_key=router_key),
            openrouter=True,
            pair=model_pair,
        )
    if pair != DEFAULT_MODEL_PAIR:
        raise RuntimeError(f"model pair {pair!r} needs OPENROUTER_API_KEY")
    return _OpenAIAdapter(openai.OpenAI(), pair=model_pair)


def openrouter_key_usage() -> float | None:
    """Return the OpenRouter key's cumulative ``usage`` in USD, or ``None``.

    Read before and after a run; the delta cross-checks the summed per-call
    cost. Anything else using the same key in the window inflates the delta,
    so the per-call sum is the reported figure.
    """
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        return None
    try:
        import json
        import urllib.request

        req = urllib.request.Request(
            OPENROUTER_BASE_URL + "/key", headers={"Authorization": f"Bearer {key}"}
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return float(json.load(resp)["data"]["usage"])
    except Exception:  # noqa: BLE001 - a cross-check, never fatal
        return None


# ---------------------------------------------------------------------------
# Retry wrapper
# ---------------------------------------------------------------------------


def call_with_retry(
    fn, *, attempts: int = 3, base_delay: float = 1.0, sleep=time.sleep
):
    """Call ``fn()`` with exponential backoff on transient failures.

    A full LoCoMo judged run is ~4,000 serial API calls, so a transient
    429/5xx/timeout is near-certain; retrying rather than aborting avoids a full
    re-pay. Re-raises the last exception after ``attempts`` tries; the per-item
    caller catches it and records a ``judge_error`` so one bad item never crashes
    the run.

    Args:
        fn: Zero-arg callable performing the LLM call.
        attempts: Max attempts (default 3).
        base_delay: Base backoff seconds (doubled each retry).
        sleep: Injectable sleep (tests pass a no-op).
    """
    last_exc = None
    for i in range(attempts):
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - transient API errors are broad
            last_exc = exc
            if i < attempts - 1:
                sleep(base_delay * (2**i))
    raise last_exc


# ---------------------------------------------------------------------------
# Generation + judging
# ---------------------------------------------------------------------------


def generate_answer(
    client: JudgeProtocol,
    question: str,
    context_texts: List[str],
    context: str | None = None,
    prompt_template: str | None = None,
) -> str:
    """Generate an answer to ``question`` grounded in ``context_texts``.

    Uses the client's pair answer model (``client.answer_model``), else the
    pinned :data:`GENERATION_MODEL`, at :data:`JUDGE_TEMPERATURE`.

    Args:
        client: A :class:`JudgeProtocol` (live or fake).
        question: The benchmark question.
        context_texts: Retrieved memory texts, in rank order (top-k evidence).
        context: The assembled context as popoto rendered it (speaker and
            date prefixes, current-date line). Used verbatim when given;
            otherwise ``context_texts`` are bulleted.
        prompt_template: Answer prompt to fill; default
            :data:`ANSWER_GENERATION_PROMPT`.

    Returns:
        The generated answer string (stripped).
    """
    if not context:
        context = (
            "\n".join(f"- {t}" for t in context_texts) if context_texts else "(none)"
        )
    template = prompt_template or ANSWER_GENERATION_PROMPT
    prompt = template.format(context=context, question=question)
    content = client.chat(
        model=getattr(client, "answer_model", GENERATION_MODEL),
        messages=[{"role": "user", "content": prompt}],
        temperature=JUDGE_TEMPERATURE,
    )
    return (content or "").strip()


def _parse_label(text: str) -> str:
    """Parse a CORRECT/WRONG label from a judge response.

    Follows the Mem0/GAM parser: prefer a trailing ``{"label": "VALUE"}`` JSON
    object (single or double quoted), else fall back to a bare CORRECT/WRONG
    token. Any ambiguity (both tokens present, neither present, unparseable)
    normalizes to ``"WRONG"`` — the conservative default.

    Returns:
        Either ``"CORRECT"`` or ``"WRONG"``.
    """
    if not text:
        return "WRONG"

    # 1. Preferred: trailing {"label": "..."} JSON (matches the source harness's
    #    extract_label_json regex; supports single/double quotes).
    m = re.search(r'\{\s*"label"\s*:\s*["\']([^"\']*)["\']\s*\}', text)
    if m:
        label = m.group(1).strip().lower()
        if label == "correct":
            return "CORRECT"
        return "WRONG"

    # 2. Fallback: a bare, unambiguous CORRECT/WRONG token. If BOTH appear, the
    #    protocol says the response is broken → WRONG.
    upper = text.upper()
    has_correct = re.search(r"\bCORRECT\b", upper) is not None
    has_wrong = re.search(r"\bWRONG\b", upper) is not None
    if has_correct and not has_wrong:
        return "CORRECT"
    return "WRONG"


def judge_answer(
    client: JudgeProtocol,
    question: str,
    gold_answer: str,
    generated_answer: str,
) -> Tuple[str, str]:
    """Judge ``generated_answer`` against ``gold_answer`` via the Mem0/GAM prompt.

    Uses the client's pair judge model (``client.judge_model``), else the
    pinned :data:`JUDGE_MODEL`, with :data:`LLM_JUDGE_PROMPT` at
    :data:`JUDGE_TEMPERATURE`.

    Args:
        client: A :class:`JudgeProtocol` (live or fake).
        question: The benchmark question.
        gold_answer: The ground-truth answer.
        generated_answer: The model's generated answer.

    Returns:
        ``(label, raw)`` where ``label`` is ``"CORRECT"`` or ``"WRONG"`` and
        ``raw`` is the judge's full response text.
    """
    prompt = LLM_JUDGE_PROMPT.format(
        question=question,
        gold_answer=gold_answer,
        generated_answer=generated_answer,
    )
    raw = client.chat(
        model=getattr(client, "judge_model", JUDGE_MODEL),
        messages=[
            {"role": "system", "content": JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        temperature=JUDGE_TEMPERATURE,
    )
    return _parse_label(raw or ""), (raw or "")


# ---------------------------------------------------------------------------
# Cost estimation (documented before full runs — issue #458 requirement 5)
# ---------------------------------------------------------------------------

# gpt-4o-mini pricing (USD per 1M tokens), as of 2026-07. Assumption-based; the
# estimate is documented, never presented as a measured Popoto result.
_PRICE_INPUT_PER_1M = 0.15
_PRICE_OUTPUT_PER_1M = 0.60
# Rough per-call token assumptions: generation sees retrieved context (~1.5k in,
# ~150 out); judge sees the prompt + both answers (~0.5k in, ~30 out).
_GEN_INPUT_TOKENS = 1500
_GEN_OUTPUT_TOKENS = 150
_JUDGE_INPUT_TOKENS = 500
_JUDGE_OUTPUT_TOKENS = 30


def estimate_cost(n_items: int) -> dict:
    """Estimate the USD cost of judging ``n_items`` (1 generation + 1 judge each).

    Returns a dict with the per-item and total estimate plus the token/price
    assumptions used, so the number is inspectable and clearly assumption-based.
    """
    in_tokens = _GEN_INPUT_TOKENS + _JUDGE_INPUT_TOKENS
    out_tokens = _GEN_OUTPUT_TOKENS + _JUDGE_OUTPUT_TOKENS
    per_item = (
        in_tokens / 1_000_000 * _PRICE_INPUT_PER_1M
        + out_tokens / 1_000_000 * _PRICE_OUTPUT_PER_1M
    )
    return {
        "model": JUDGE_MODEL,
        "n_items": n_items,
        "calls_per_item": 2,
        "usd_per_item": round(per_item, 6),
        "usd_total_estimate": round(per_item * max(n_items, 0), 4),
        "assumptions": {
            "price_input_per_1m_usd": _PRICE_INPUT_PER_1M,
            "price_output_per_1m_usd": _PRICE_OUTPUT_PER_1M,
            "gen_input_tokens": _GEN_INPUT_TOKENS,
            "gen_output_tokens": _GEN_OUTPUT_TOKENS,
            "judge_input_tokens": _JUDGE_INPUT_TOKENS,
            "judge_output_tokens": _JUDGE_OUTPUT_TOKENS,
        },
    }


def judge_identity(
    answer_prompt: str = "reference", pair: str = DEFAULT_MODEL_PAIR
) -> dict:
    """Return the pinned judge-identity block recorded in every judged artifact.

    The default pair's block is unchanged from before pairs existed; another
    pair adds ``model_pair`` and each model's provider pin and reasoning
    effort.
    """
    if pair != DEFAULT_MODEL_PAIR:
        mp = MODEL_PAIRS[pair]
        ident = {
            "protocol": "mem0/gam",
            "protocol_ref": "arXiv:2504.19413",
            "model_pair": mp.name,
            "judge_model": mp.judge_model,
            "generation_model": mp.answer_model,
            "temperature": JUDGE_TEMPERATURE,
            "judge_prompt_sha256": prompt_sha256(LLM_JUDGE_PROMPT),
            "generation_prompt": answer_prompt,
            "generation_prompt_sha256": prompt_sha256(ANSWER_PROMPTS[answer_prompt]),
            "endpoint": endpoint_name(),
        }
        for role, model in (("judge", mp.judge_model), ("generation", mp.answer_model)):
            st = openrouter_settings(model)
            ident[f"{role}_provider_pin"] = st.provider
            ident[f"{role}_reasoning_effort"] = st.reasoning_effort
        return ident
    return {
        "protocol": "mem0/gam",
        "protocol_ref": "arXiv:2504.19413",
        "judge_model": JUDGE_MODEL,
        "generation_model": GENERATION_MODEL,
        "temperature": JUDGE_TEMPERATURE,
        "judge_prompt_sha256": prompt_sha256(LLM_JUDGE_PROMPT),
        "generation_prompt": answer_prompt,
        "generation_prompt_sha256": prompt_sha256(ANSWER_PROMPTS[answer_prompt]),
        "endpoint": endpoint_name(),
        "provider_pin": (
            OPENROUTER_PROVIDER if endpoint_name() == "openrouter" else None
        ),
    }
