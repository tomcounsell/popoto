"""LongMemEval's official answer judge (plan memory_hill_climb_2026_12, step 3).

Reported *alongside* the headline Mem0-prompt judged accuracy, never instead
of it, so popoto's LongMemEval-S number can be read against tables that use
the official protocol. Harness only: it grades answers, it does not change
them.

Source: ``get_anscheck_prompt`` and the judge call in
``src/evaluation/evaluate_qa.py`` of https://github.com/xiaowu0162/LongMemEval
(main at 9e0b455f4ef0e2ab8f2e582289761153549043fc, 2026-05-11; MIT License,
Copyright (c) 2024 Di Wu). The templates below are that file's strings,
extracted byte for byte; their SHA-256 is pinned in the tests. The judge call
matches the script: ``gpt-4o-2024-08-06``, temperature 0, ``max_tokens=10``,
one user message, and a response counts as correct when ``"yes"`` appears
anywhere in it (lowercased). Abstention is decided by ``"_abs"`` in the
question id, as the script does.
"""

from __future__ import annotations

import hashlib

#: The official script's judge model for its published numbers.
OFFICIAL_JUDGE_MODEL = "gpt-4o-2024-08-06"
OFFICIAL_TEMPERATURE = 0
OFFICIAL_MAX_TOKENS = 10

_GENERIC = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. \n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
_TEMPORAL = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response is equivalent to the correct answer or contains all the intermediate steps to get the correct answer, you should also answer yes. If the response only contains a subset of the information required by the answer, answer no. In addition, do not penalize off-by-one errors for the number of days. If the question asks for the number of days/weeks/months, etc., and the model makes off-by-one errors (e.g., predicting 19 days when the answer is 18), the model's response is still correct. \n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
_KNOWLEDGE_UPDATE = "I will give you a question, a correct answer, and a response from a model. Please answer yes if the response contains the correct answer. Otherwise, answer no. If the response contains some previous information along with an updated answer, the response should be considered as correct as long as the updated answer is the required answer.\n\nQuestion: {}\n\nCorrect Answer: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
_PREFERENCE = "I will give you a question, a rubric for desired personalized response, and a response from a model. Please answer yes if the response satisfies the desired response. Otherwise, answer no. The model does not need to reflect all the points in the rubric. The response is correct as long as it recalls and utilizes the user's personal information correctly.\n\nQuestion: {}\n\nRubric: {}\n\nModel Response: {}\n\nIs the model response correct? Answer yes or no only."
_ABSTENTION = "I will give you an unanswerable question, an explanation, and a response from a model. Please answer yes if the model correctly identifies the question as unanswerable. The model could say that the information is incomplete, or some other information is given but the asked information is not.\n\nQuestion: {}\n\nExplanation: {}\n\nModel Response: {}\n\nDoes the model correctly identify the question as unanswerable? Answer yes or no only."

#: Question type -> template, as the official ``get_anscheck_prompt`` branches.
TEMPLATES = {
    "single-session-user": _GENERIC,
    "single-session-assistant": _GENERIC,
    "multi-session": _GENERIC,
    "temporal-reasoning": _TEMPORAL,
    "knowledge-update": _KNOWLEDGE_UPDATE,
    "single-session-preference": _PREFERENCE,
}
ABSTENTION_TEMPLATE = _ABSTENTION


def templates_sha256() -> str:
    """One SHA-256 over all five templates in source order (pinned in tests)."""
    joined = "\x00".join(
        [_GENERIC, _TEMPORAL, _KNOWLEDGE_UPDATE, _PREFERENCE, _ABSTENTION]
    )
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def is_abstention(question_id: str) -> bool:
    """The official rule: an abstention question has ``_abs`` in its id."""
    return "_abs" in (question_id or "")


def official_prompt(
    question_type: str, question: str, answer: str, response: str, abstention: bool
) -> str:
    """Build the official judge prompt.

    Raises:
        NotImplementedError: An unknown question type on a non-abstention
            item, as the official script does.
    """
    if abstention:
        return ABSTENTION_TEMPLATE.format(question, answer, response)
    if question_type not in TEMPLATES:
        raise NotImplementedError(question_type)
    return TEMPLATES[question_type].format(question, answer, response)


def parse_official(text: str) -> bool:
    """The official parse: correct iff ``"yes"`` occurs in the lowercased text."""
    return "yes" in (text or "").strip().lower()


def judge_official(client, item_id, question_type, question, answer, response):
    """Grade one answer with the official protocol. Returns ``(correct, raw)``."""
    prompt = official_prompt(
        question_type, question, answer, response, is_abstention(item_id)
    )
    raw = client.chat(
        model=OFFICIAL_JUDGE_MODEL,
        messages=[{"role": "user", "content": prompt}],
        temperature=OFFICIAL_TEMPERATURE,
        max_tokens=OFFICIAL_MAX_TOKENS,
    )
    return parse_official(raw), raw


def identity() -> dict:
    return {
        "protocol": "longmemeval-official",
        "protocol_ref": "xiaowu0162/LongMemEval@9e0b455f src/evaluation/evaluate_qa.py",
        "judge_model": OFFICIAL_JUDGE_MODEL,
        "temperature": OFFICIAL_TEMPERATURE,
        "max_tokens": OFFICIAL_MAX_TOKENS,
        "templates_sha256": templates_sha256(),
    }
