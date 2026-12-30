"""Offline tests for the hill-climb harness pieces (plan memory_hill_climb_2026_12):
the OpenRouter adapter (provider pin, usage accounting, measured cost), the
frozen subset, and the paired comparison that measures the re-run noise floor.
No network, no API key."""

import json
from types import SimpleNamespace

import pytest

from tests.benchmarks import hill_climb
from tests.benchmarks import judge as judge_mod
from tests.benchmarks import run_external
from tests.benchmarks.datasets import BenchmarkItem

# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class _FakeCompletions:
    def __init__(self, provider="OpenAI", cost=0.001, usage=True):
        self.provider = provider
        self.cost = cost
        self.usage = usage
        self.requests = []

    def create(self, **kwargs):
        self.requests.append(kwargs)
        usage = None
        if self.usage:
            extra = {} if self.cost is None else {"cost": self.cost}
            usage = SimpleNamespace(
                prompt_tokens=100, completion_tokens=10, model_extra=extra
            )
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="ok"))],
            usage=usage,
            model_extra={"provider": self.provider},
        )


def _client(**kw):
    comp = _FakeCompletions(**kw)
    return SimpleNamespace(chat=SimpleNamespace(completions=comp)), comp


def test_openrouter_request_pins_provider_and_asks_for_usage():
    client, comp = _client()
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    assert adapter.chat("gpt-4o-mini", [{"role": "user", "content": "x"}], 0) == "ok"
    req = comp.requests[0]
    assert req["model"] == "openai/gpt-4o-mini"
    assert req["temperature"] == 0
    assert req["extra_body"]["provider"] == {
        "order": ["OpenAI"],
        "allow_fallbacks": False,
    }
    assert req["extra_body"]["usage"] == {"include": True}


def test_openrouter_cost_and_provider_recorded():
    client, _ = _client(cost=0.002)
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    adapter.chat("gpt-4o-mini", [], 0)
    adapter.chat("gpt-4o-mini", [], 0)
    u = adapter.ledger.to_dict()
    assert u["calls"] == 2
    assert u["cost_usd"] == pytest.approx(0.004)
    assert u["cost_missing_calls"] == 0
    assert u["cost_complete"] is True
    assert u["providers"] == {"OpenAI": 2}
    assert u["prompt_tokens"] == 200


def test_missing_cost_is_counted_missing_never_zero():
    client, _ = _client(cost=None)
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    adapter.chat("gpt-4o-mini", [], 0)
    client2, _ = _client(usage=False)
    adapter2 = judge_mod._OpenAIAdapter(client2, openrouter=True)
    adapter2.chat("gpt-4o-mini", [], 0)
    for a in (adapter, adapter2):
        u = a.ledger.to_dict()
        assert u["cost_missing_calls"] == 1
        assert u["cost_complete"] is False
        assert u["cost_usd"] == 0.0  # nothing reported, nothing summed


def test_wrong_provider_raises_and_is_recorded():
    client, _ = _client(provider="Azure")
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    with pytest.raises(judge_mod.ServedByWrongProviderError):
        adapter.chat("gpt-4o-mini", [], 0)
    assert adapter.ledger.to_dict()["providers"] == {"Azure": 1}


def test_wrong_provider_becomes_judge_error_not_a_score():
    client, _ = _client(provider="Azure")
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    item = BenchmarkItem("q1", [], "question?", set(), {"answer": "a"})
    q = SimpleNamespace(metadata={"retrieved_contents": ["m"], "question_type": 1})
    res = run_external.judge_one(item, q, adapter, retry_sleep=lambda s: None)
    assert res["judge_status"] == "judge_error"
    assert res["judge_label"] == ""


def test_openai_direct_path_sends_no_openrouter_fields():
    client, comp = _client()
    adapter = judge_mod._OpenAIAdapter(client, openrouter=False)
    adapter.chat("gpt-4o-mini", [], 0)
    assert comp.requests[0]["model"] == "gpt-4o-mini"
    assert "extra_body" not in comp.requests[0]


def test_endpoint_selection(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert judge_mod.endpoint_name() == "openrouter"
    ident = judge_mod.judge_identity()
    assert ident["endpoint"] == "openrouter"
    assert ident["provider_pin"] == "OpenAI"
    # The pinned models are unchanged whichever endpoint serves them.
    assert ident["judge_model"] == "gpt-4o-mini"
    assert ident["generation_model"] == "gpt-4o-mini"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    assert judge_mod.endpoint_name() == "openai"
    assert judge_mod.judge_identity()["provider_pin"] is None


def test_build_client_uses_openrouter_when_key_set(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    c = judge_mod.build_openai_client()
    assert c._openrouter is True
    assert c.endpoint == judge_mod.OPENROUTER_BASE_URL
    monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    c2 = judge_mod.build_openai_client()
    assert c2._openrouter is False


def test_key_usage_none_without_key(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert judge_mod.openrouter_key_usage() is None


# ---------------------------------------------------------------------------
# Subset
# ---------------------------------------------------------------------------


def _item(i, qt, adversarial=False):
    return BenchmarkItem(
        f"id{i}", [], "q", set(), {"question_type": qt, "adversarial": adversarial}
    )


def test_apply_subset_keeps_listed_ids_in_corpus_order(tmp_path):
    items = [_item(i, 1) for i in range(5)]
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"locomo": ["id3", "id1"]}))
    kept = run_external.apply_subset(items, p, "locomo")
    assert [it.item_id for it in kept] == ["id1", "id3"]


def test_apply_subset_missing_id_is_an_error(tmp_path):
    p = tmp_path / "s.json"
    p.write_text(json.dumps({"locomo": ["id1", "gone"]}))
    with pytest.raises(ValueError):
        run_external.apply_subset([_item(1, 1)], p, "locomo")
    with pytest.raises(KeyError):
        run_external.apply_subset([_item(1, 1)], p, "longmemeval-s")


def test_make_subset_excludes_adversarial_and_is_stable(monkeypatch):
    monkeypatch.setattr(hill_climb, "LOCOMO_SUBSET_SIZE", 6)
    monkeypatch.setattr(hill_climb, "LONGMEMEVAL_SUBSET_SIZE", 3)
    locomo = [_item(i, (i % 4) + 1) for i in range(40)] + [
        _item(100 + i, 5, adversarial=True) for i in range(10)
    ]
    lme = [_item(200 + i, ["a", "b", "c"][i % 3]) for i in range(30)]
    s1 = hill_climb.make_subset(locomo, lme)
    s2 = hill_climb.make_subset(locomo, lme)
    assert s1 == s2
    assert len(s1["locomo"]) == 6 and len(s1["longmemeval-s"]) == 3
    assert not any(int(i[2:]) >= 100 for i in s1["locomo"])


def test_committed_subset_fixture_shape():
    data = json.loads(hill_climb.DEFAULT_SUBSET_PATH.read_text())
    assert len(data["locomo"]) == hill_climb.LOCOMO_SUBSET_SIZE
    assert len(data["longmemeval-s"]) == hill_climb.LONGMEMEVAL_SUBSET_SIZE
    assert len(set(data["locomo"])) == len(data["locomo"])


# ---------------------------------------------------------------------------
# Paired comparison / noise floor
# ---------------------------------------------------------------------------


def _artifact(labels):
    """labels: {item_id: (question_type, correct, adversarial)}"""
    qs = []
    for iid, (qt, ok, adv) in labels.items():
        qs.append(
            {
                "item_id": iid,
                "question_type": qt,
                "judged": {
                    "judge_status": "ok",
                    "adversarial": adv,
                    "judge_label": "CORRECT" if ok else "WRONG",
                },
            }
        )
    return {"questions": qs}


def test_compare_counts_flips_and_pairs_only_common_scored():
    a = _artifact(
        {
            "1": (1, True, False),
            "2": (1, False, False),
            "3": (2, True, False),
            "4": (2, True, False),
            "5": (5, False, True),  # adversarial: never scored
            "6": (1, True, False),  # only in A
        }
    )
    b = _artifact(
        {
            "1": (1, True, False),
            "2": (1, True, False),  # gained
            "3": (2, False, False),  # lost
            "4": (2, True, False),
            "5": (5, True, True),
        }
    )
    r = hill_climb.compare(a, b)
    o = r["overall"]
    assert o["n"] == 4
    assert (o["gained"], o["lost"]) == (1, 1)
    assert o["flip_rate"] == 0.5
    assert o["diff"] == 0.0
    assert r["only_in_a"] == 1
    assert r["by_question_type"]["1"]["gained"] == 1
    assert r["by_question_type"]["2"]["lost"] == 1


def test_compare_reads_question_type_from_metadata():
    a = {
        "questions": [
            {
                "item_id": "1",
                "metadata": {"question_type": "temporal-reasoning"},
                "judged": {"judge_status": "ok", "judge_label": "CORRECT"},
            }
        ]
    }
    assert list(hill_climb.compare(a, a)["by_question_type"]) == ["temporal-reasoning"]


def test_compare_identical_runs_have_zero_floor():
    a = _artifact({str(i): (1, i % 2 == 0, False) for i in range(10)})
    r = hill_climb.compare(a, a)
    assert r["overall"]["flip_rate"] == 0.0
    assert r["overall"]["ci95"] == [0.0, 0.0]


def test_compare_interval_brackets_diff():
    a = _artifact({str(i): (1, False, False) for i in range(100)})
    b = _artifact({str(i): (1, i < 20, False) for i in range(100)})
    o = hill_climb.compare(a, b)["overall"]
    assert o["diff"] == 0.2
    assert o["ci95"][0] > 0 and o["ci95"][1] > 0.2


# ---------------------------------------------------------------------------
# Step 1 harness: session dates, question date, speaker/time on records
# ---------------------------------------------------------------------------

import datetime as _dt  # noqa: E402
import os  # noqa: E402
import time as _time  # noqa: E402
from pathlib import Path  # noqa: E402

from tests.benchmarks.datasets import locomo as locomo_ds  # noqa: E402
from tests.benchmarks.datasets import longmemeval_s as lme_ds  # noqa: E402
from tests.benchmarks.scenarios.external_base import ExternalScenario  # noqa: E402

FIXTURES = Path(__file__).parent / "datasets" / "fixtures"
UTC = _dt.timezone.utc


def _utc_day(epoch):
    return _dt.datetime.fromtimestamp(epoch, tz=UTC).strftime("%Y-%m-%d %H:%M")


def test_locomo_session_date_parser():
    assert _utc_day(locomo_ds.parse_session_date("1:56 pm on 8 May, 2023")) == (
        "2023-05-08 13:56"
    )
    assert _utc_day(locomo_ds.parse_session_date("12:09 am on 13 October, 2023")) == (
        "2023-10-13 00:09"
    )
    assert _utc_day(locomo_ds.parse_session_date("10:37 am on 27 Jun, 2023")) == (
        "2023-06-27 10:37"
    )
    for bad in (None, "", "sometime in May", "1:56 pm on 31 Smarch, 2023", 5):
        assert locomo_ds.parse_session_date(bad) is None


def test_locomo_fixture_turns_carry_session_date_and_speaker():
    items = locomo_ds.iter_items(fixture_path=FIXTURES / "locomo_sample.json")
    turn = items[0].history[0]
    assert turn["speaker"] == "Caroline"
    assert _utc_day(turn["session_date"]) == "2023-05-08 13:56"
    assert items[0].metadata["unparsed_session_dates"] == 0


def test_locomo_unparseable_date_is_counted_not_invented(tmp_path):
    import json

    data = json.loads((FIXTURES / "locomo_sample.json").read_text())
    data[0]["conversation"]["session_1_date_time"] = "a while back"
    p = tmp_path / "l.json"
    p.write_text(json.dumps(data))
    items = locomo_ds.iter_items(fixture_path=p)
    assert items[0].history[0]["session_date"] is None
    assert items[0].metadata["unparsed_session_dates"] == 1


@pytest.fixture
def bangkok_tz():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "Asia/Bangkok"
    _time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    _time.tzset()


def test_lme_dates_are_the_datasets_day_in_any_host_zone(bangkok_tz):
    # 02:21 is before 07:00: a local-time (UTC+7) read would land on the 19th.
    epoch = lme_ds._parse_session_date("2023/05/20 (Sat) 02:21")
    assert _utc_day(epoch) == "2023-05-20 02:21"
    items = lme_ds.iter_items(fixture_path=FIXTURES / "longmemeval_s_sample.json")
    first = items[0]
    assert _utc_day(first.history[0]["session_date"]) == "2023-05-20 02:21"
    assert _utc_day(first.metadata["question_date"]) == "2023-05-30 23:40"


def test_lme_question_date_missing_is_none():
    assert lme_ds._parse_session_date(None) is None
    assert lme_ds._parse_session_date("not a date") is None


def _lme_item():
    return lme_ds.iter_items(fixture_path=FIXTURES / "longmemeval_s_sample.json")[0]


def _locomo_item():
    return locomo_ds.iter_items(fixture_path=FIXTURES / "locomo_sample.json")[0]


def test_speaker_time_arm_renders_dates_speakers_and_question_date():
    sc = ExternalScenario(_lme_item())
    res = sc.execute()
    ctx = res.metadata["retrieved_context"]
    assert ctx.startswith("Current date: 2023-05-30 Tue\n")
    assert "] User: " in ctx or "] Assistant: " in ctx
    assert res.metadata["now_passed"] is True
    # Records carry the fields, aware UTC.
    rec = sc._saved_records[0]
    assert rec.occurred_at.tzinfo is not None
    assert rec.speaker in ("User", "Assistant")


def test_locomo_passes_no_now():
    sc = ExternalScenario(_locomo_item())
    res = sc.execute()
    ctx = res.metadata["retrieved_context"]
    assert "Current date" not in ctx
    assert res.metadata["now_passed"] is False
    assert "[2023-05-08 Mon] Caroline: " in ctx or "[2023-05-08 Mon] Melanie: " in ctx


def test_no_now_flag_drops_only_the_question_date():
    res = ExternalScenario(_lme_item(), use_now=False).execute()
    ctx = res.metadata["retrieved_context"]
    assert "Current date" not in ctx
    assert "] User: " in ctx or "] Assistant: " in ctx


def test_none_arm_is_bare_text():
    sc = ExternalScenario(_locomo_item(), memory_metadata="none")
    res = sc.execute()
    ctx = res.metadata["retrieved_context"]
    assert "[" not in ctx.split("\n")[0][:3]
    assert "Caroline: " not in ctx and "Current date" not in ctx
    assert sc._saved_records[0].speaker is None
    # Bare rendering is exactly the old bullet list of contents.
    assert ctx == "\n".join(f"- {c}" for c in res.metadata["retrieved_contents"])


def test_unknown_memory_metadata_arm_rejected():
    with pytest.raises(ValueError):
        ExternalScenario(_locomo_item(), memory_metadata="bogus")


def test_generate_answer_uses_rendered_context_verbatim():
    seen = {}

    class C:
        def chat(self, model, messages, temperature):
            seen["p"] = messages[0]["content"]
            return "x"

    judge_mod.generate_answer(C(), "q?", ["raw"], context="- [2023-05-08 Mon] A: raw")
    assert "- [2023-05-08 Mon] A: raw" in seen["p"]
    judge_mod.generate_answer(C(), "q?", ["raw"])
    assert "- raw" in seen["p"]


# ---------------------------------------------------------------------------
# Step 2: reference answer prompt
# ---------------------------------------------------------------------------

#: SHA-256 of the #458 answer prompt, as recorded in every judged artifact
#: committed before the hill climb.
MINIMAL_PROMPT_SHA256 = (
    "f8c5a04fd8287048281cd2ee7e974209ceac4cae2bcd0d2d9d4c2e91a64d7171"
)


def test_minimal_prompt_is_the_original_byte_for_byte():
    assert judge_mod.prompt_sha256(judge_mod.MINIMAL_ANSWER_PROMPT) == (
        MINIMAL_PROMPT_SHA256
    )


def test_identity_records_which_answer_prompt():
    ref = judge_mod.judge_identity("reference")
    mini = judge_mod.judge_identity("minimal")
    assert ref["generation_prompt"] == "reference"
    assert mini["generation_prompt_sha256"] == MINIMAL_PROMPT_SHA256
    assert ref["generation_prompt_sha256"] != MINIMAL_PROMPT_SHA256
    # The judge is the same whichever answer prompt is used.
    assert ref["judge_prompt_sha256"] == mini["judge_prompt_sha256"]
    assert ref["judge_model"] == mini["judge_model"] == "gpt-4o-mini"


def test_generate_answer_fills_the_chosen_template():
    seen = {}

    class C:
        def chat(self, model, messages, temperature):
            seen["p"] = messages[0]["content"]
            return "x"

    judge_mod.generate_answer(C(), "When?", [], context="- m")
    assert seen["p"].startswith("You are answering a question from memories")
    assert "Question: When?" in seen["p"] and "- m" in seen["p"]
    judge_mod.generate_answer(
        C(), "When?", [], context="- m", prompt_template=judge_mod.MINIMAL_ANSWER_PROMPT
    )
    assert seen["p"].startswith("You are a helpful assistant")


def test_reference_prompt_has_no_benchmark_specific_text():
    p = judge_mod.ANSWER_GENERATION_PROMPT.lower()
    for word in ("locomo", "longmemeval", "caroline", "melanie", "gold"):
        assert word not in p


# ---------------------------------------------------------------------------
# Step 3: LongMemEval official judge, alongside
# ---------------------------------------------------------------------------

from tests.benchmarks import lme_official_judge as official  # noqa: E402

#: SHA-256 of the five official templates (xiaowu0162/LongMemEval@9e0b455f),
#: joined with NUL in source order. An edit to any template fails here.
OFFICIAL_TEMPLATES_SHA256 = (
    "140234c31249c1c446f9bdd57492d71ee8a906d9cae8db1a7551ee7c4917aaff"
)


def test_official_templates_pinned():
    assert official.templates_sha256() == OFFICIAL_TEMPLATES_SHA256
    assert official.OFFICIAL_JUDGE_MODEL == "gpt-4o-2024-08-06"


def test_official_template_selection_per_type_and_abstention():
    p = official.official_prompt("temporal-reasoning", "Q", "A", "R", False)
    assert "off-by-one" in p and p.endswith("Answer yes or no only.")
    p = official.official_prompt("knowledge-update", "Q", "A", "R", False)
    assert "updated answer" in p
    p = official.official_prompt("single-session-preference", "Q", "A", "R", False)
    assert "Rubric: A" in p
    for qt in ("single-session-user", "single-session-assistant", "multi-session"):
        assert official.official_prompt(qt, "Q", "A", "R", False).startswith(
            "I will give you a question, a correct answer"
        )
    # Abstention wins over the type, as in the official script.
    p = official.official_prompt("multi-session", "Q", "A", "R", True)
    assert "unanswerable" in p
    with pytest.raises(NotImplementedError):
        official.official_prompt("bogus", "Q", "A", "R", False)
    assert official.is_abstention("0a995998_abs")
    assert not official.is_abstention("0a995998")


def test_official_parse_is_yes_anywhere():
    assert official.parse_official("Yes.") is True
    assert official.parse_official(" no ") is False
    assert official.parse_official("") is False


class _OfficialFake:
    def __init__(self, official_answer="yes"):
        self.official_answer = official_answer
        self.calls = []

    def chat(self, model, messages, temperature, max_tokens=None):
        self.calls.append((model, max_tokens))
        if model == official.OFFICIAL_JUDGE_MODEL:
            return self.official_answer
        if messages[0]["role"] == "system":
            return '{"label": "WRONG"}'
        return "an answer"


def test_judge_one_adds_official_label_beside_mem0_label():
    item = BenchmarkItem("x_abs", [], "q?", set(), {"answer": "a"})
    q = SimpleNamespace(
        metadata={"retrieved_contents": ["m"], "question_type": "multi-session"}
    )
    fake = _OfficialFake("Yes")
    res = run_external.judge_one(item, q, fake, official_judge=True)
    assert res["judge_label"] == "WRONG"  # Mem0 judge untouched
    assert res["official_label"] == "CORRECT"
    assert (official.OFFICIAL_JUDGE_MODEL, 10) in fake.calls
    res2 = run_external.judge_one(item, q, _OfficialFake(), official_judge=False)
    assert "official_label" not in res2


def test_official_block_counts_errors_and_types():
    rows = [
        {
            "judge_status": "ok",
            "adversarial": False,
            "question_type": "a",
            "official_label": "CORRECT",
        },
        {
            "judge_status": "ok",
            "adversarial": False,
            "question_type": "a",
            "official_label": "WRONG",
        },
        {
            "judge_status": "ok",
            "adversarial": False,
            "question_type": "b",
            "official_label": "",
        },
        {"judge_status": "judge_error", "adversarial": False, "question_type": "b"},
    ]
    blk = run_external.compute_official_block(rows)
    assert (blk["n"], blk["n_correct"], blk["n_official_errors"]) == (2, 1, 1)
    assert blk["by_question_type"]["a"]["accuracy"] == 0.5


def test_official_judge_flag_rejected_off_lme(monkeypatch):
    monkeypatch.setattr(
        "sys.argv", ["x", "--dataset", "locomo", "--judged", "--official-judge"]
    )
    assert run_external.main() == 1


def test_docs_carry_the_recommended_prompt_verbatim():
    # The docs recommend the inference prompt since round 4 (step 4) and keep
    # the reference prompt's one differing line as the strict alternative.
    doc = (
        Path(__file__).parents[2] / "docs" / "features" / "context-assembler.md"
    ).read_text()
    assert judge_mod.INFERENCE_ANSWER_PROMPT in doc
    assert "Use only the memories as your source of facts." in doc


def test_assembler_options_reach_the_assembler():
    item = _lme_item()
    full = ExternalScenario(item).execute()
    assert len(full.metadata["retrieved_contents"]) > 1
    res = ExternalScenario(item, assembler_options={"max_items": 1}).execute()
    assert len(res.metadata["retrieved_contents"]) == 1


def test_neighbours_option_adds_session_turns():
    item = _locomo_item()
    base = ExternalScenario(item, assembler_options={"max_items": 1}).execute()
    sc = ExternalScenario(item, assembler_options={"max_items": 1, "neighbours": 1})
    res = sc.execute()
    assert len(res.metadata["retrieved_contents"]) > len(
        base.metadata["retrieved_contents"]
    )
    indexes = sorted(r.turn_index for r in sc._saved_records if r.thread == "session_1")
    assert indexes == list(range(len(indexes)))


def test_slim_keeps_scores_and_drops_memory_texts():
    a = _artifact({"1": (1, True, False), "2": (2, False, False)})
    for q in a["questions"]:
        q["metadata"] = {
            "question_type": q["question_type"],
            "retrieved_contents": ["x"],
            "retrieved_context": "- x",
            "evidence_coverage": 1.0,
        }
        q["judged"]["context"] = "- x"
        q["judged"]["generated_answer"] = "ans"
    a["judged"] = {"judged_accuracy": 0.5}
    s = hill_climb.slim(a)
    assert s["judged"] == a["judged"]
    q = s["questions"][0]
    assert "retrieved_contents" not in q["metadata"]
    assert "retrieved_context" not in q["metadata"]
    assert "context" not in q["judged"]
    assert q["judged"]["generated_answer"] == "ans"
    assert q["metadata"]["evidence_coverage"] == 1.0
    assert hill_climb.compare(a, a) == hill_climb.compare(s, s)
    # The input is not mutated.
    assert "retrieved_contents" in a["questions"][0]["metadata"]


# ---------------------------------------------------------------------------
# Model pairs (plan memory_hill_climb_round2_2026_12, step 0)
# ---------------------------------------------------------------------------


def test_default_pair_is_gpt_4o_mini_and_identity_unchanged(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    assert judge_mod.DEFAULT_MODEL_PAIR == "gpt-4o-mini"
    pair = judge_mod.MODEL_PAIRS["gpt-4o-mini"]
    assert (pair.answer_model, pair.judge_model) == ("gpt-4o-mini", "gpt-4o-mini")
    # The default block has exactly the keys it had before pairs existed.
    assert judge_mod.judge_identity("reference", "gpt-4o-mini") == (
        judge_mod.judge_identity("reference")
    )
    assert set(judge_mod.judge_identity()) == {
        "protocol",
        "protocol_ref",
        "judge_model",
        "generation_model",
        "temperature",
        "judge_prompt_sha256",
        "generation_prompt",
        "generation_prompt_sha256",
        "endpoint",
        "provider_pin",
    }


def test_muse_pair_request_pins_meta_and_sends_reasoning_effort():
    client, comp = _client(provider="Meta")
    pair = judge_mod.MODEL_PAIRS["muse-ember-1.1"]
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True, pair=pair)
    judge_mod.generate_answer(adapter, "q?", ["m"])
    judge_mod.judge_answer(adapter, "q?", "gold", "ans")
    for req in comp.requests:
        assert req["model"] == "meta/muse-ember-1.1"
        assert req["extra_body"]["provider"] == {
            "order": ["Meta"],
            "allow_fallbacks": False,
        }
        assert req["extra_body"]["reasoning"] == {"effort": "minimal"}
        assert req["extra_body"]["usage"] == {"include": True}
    assert adapter.ledger.to_dict()["providers"] == {"Meta": 2}


def test_openai_models_send_no_reasoning_field():
    client, comp = _client()
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    adapter.chat("gpt-4o-mini", [], 0)
    assert "reasoning" not in comp.requests[0]["extra_body"]


def test_muse_pair_served_by_other_provider_is_an_error():
    client, _ = _client(provider="Google")
    pair = judge_mod.MODEL_PAIRS["muse-ember-1.1"]
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True, pair=pair)
    with pytest.raises(judge_mod.ServedByWrongProviderError):
        adapter.chat(pair.judge_model, [], 0)


def test_unreported_provider_is_recorded_not_raised():
    client, _ = _client(provider=None)
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    assert adapter.chat("gpt-4o-mini", [], 0) == "ok"
    assert adapter.ledger.to_dict()["providers"] == {"(unreported)": 1}


def test_unknown_openrouter_model_has_no_pin_and_is_refused():
    client, comp = _client()
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True)
    with pytest.raises(ValueError):
        adapter.chat("someone/unpinned-model", [], 0)
    assert comp.requests == []


def test_muse_pair_identity_records_pair_pins_and_efforts(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    ident = judge_mod.judge_identity("reference", "muse-ember-1.1")
    assert ident["model_pair"] == "muse-ember-1.1"
    assert ident["judge_model"] == ident["generation_model"] == "meta/muse-ember-1.1"
    assert ident["judge_provider_pin"] == "Meta"
    assert ident["judge_reasoning_effort"] == "minimal"
    # The prompts are the same whichever pair runs.
    base = judge_mod.judge_identity("reference")
    assert ident["judge_prompt_sha256"] == base["judge_prompt_sha256"]
    assert ident["generation_prompt_sha256"] == base["generation_prompt_sha256"]


def test_build_client_carries_pair(monkeypatch):
    pytest.importorskip("openai")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-test")
    c = judge_mod.build_openai_client("muse-ember-1.1")
    assert c.answer_model == c.judge_model == "meta/muse-ember-1.1"
    monkeypatch.delenv("OPENROUTER_API_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    with pytest.raises(RuntimeError):
        judge_mod.build_openai_client("muse-ember-1.1")


def _art(labels):
    return {
        "questions": [
            {
                "item_id": i,
                "metadata": {"question_type": "t"},
                "judged": {
                    "judge_status": "ok",
                    "adversarial": adv,
                    "judge_label": lab,
                    "generated_answer": f"ans-{i}",
                },
            }
            for i, lab, adv in labels
        ]
    }


def test_rejudge_labels_and_agreement():
    art = _art(
        [
            ("a", "CORRECT", False),
            ("b", "CORRECT", False),
            ("c", "WRONG", False),
            ("d", "WRONG", False),
            ("adv", "CORRECT", True),
        ]
    )
    items = {
        i: BenchmarkItem(i, [], f"q-{i}?", set(), {"answer": f"g-{i}"})
        for i in ("a", "b", "c", "d", "adv")
    }
    seen = []

    def judge_fn(q, gold, ans):
        seen.append((q, gold, ans))
        if q == "q-d?":
            raise RuntimeError("api down")
        return {"q-a?": "CORRECT", "q-b?": "WRONG", "q-c?": "CORRECT"}[q]

    labels = hill_climb.rejudge_labels(art, items, judge_fn)
    assert labels == {"a": "CORRECT", "b": "WRONG", "c": "CORRECT"}
    assert ("q-a?", "g-a", "ans-a") in seen
    assert all(q != "q-adv?" for q, _, _ in seen)  # adversarial never re-judged
    agr = hill_climb.label_agreement(art, labels)
    assert agr["n"] == 3 and agr["missing"] == 1
    assert agr["agreement"] == pytest.approx(1 / 3, abs=1e-4)
    assert agr["disagreements"] == {"stricter": ["b"], "more_lenient": ["c"]}
    assert agr["stored_accuracy"] == pytest.approx(2 / 3, abs=1e-4)
    assert agr["rejudged_accuracy"] == pytest.approx(2 / 3, abs=1e-4)


# ---------------------------------------------------------------------------
# Round 3 step 0b: Hindsight's judge model for re-judging only
# ---------------------------------------------------------------------------


def test_gpt_oss_judge_pins_deepinfra_and_keeps_muse_answers():
    client, comp = _client(provider="DeepInfra")
    pair = judge_mod.MODEL_PAIRS["gpt-oss-120b-judge"]
    assert pair.answer_model == "meta/muse-ember-1.1"
    adapter = judge_mod._OpenAIAdapter(client, openrouter=True, pair=pair)
    judge_mod.judge_answer(adapter, "q?", "gold", "ans")
    req = comp.requests[0]
    assert req["model"] == "openai/gpt-oss-120b"
    assert req["extra_body"]["provider"] == {
        "order": ["DeepInfra"],
        "allow_fallbacks": False,
    }
    assert req["extra_body"]["reasoning"] == {"effort": "low"}
    # An openai/ id without its own settings still pins OpenAI, as before.
    assert judge_mod.openrouter_settings("gpt-4o-mini").provider == "OpenAI"
    ident = judge_mod.judge_identity("reference", "gpt-oss-120b-judge")
    assert ident["judge_provider_pin"] == "DeepInfra"
    assert ident["judge_prompt_sha256"] == judge_mod.prompt_sha256(
        judge_mod.LLM_JUDGE_PROMPT
    )


def test_agreement_reports_each_question_type():
    art = {
        "questions": [
            {
                "item_id": i,
                "question_type": qt,
                "judged": {
                    "judge_status": "ok",
                    "adversarial": False,
                    "judge_label": lab,
                },
            }
            for i, qt, lab in [
                ("a", "x", "CORRECT"),
                ("b", "x", "CORRECT"),
                ("c", "y", "WRONG"),
            ]
        ]
    }
    agr = hill_climb.label_agreement(
        art, {"a": "CORRECT", "b": "WRONG", "c": "CORRECT"}
    )
    assert agr["by_question_type"] == {
        "x": {"n": 2, "stored_accuracy": 1.0, "rejudged_accuracy": 0.5},
        "y": {"n": 1, "stored_accuracy": 0.0, "rejudged_accuracy": 1.0},
    }


def test_official_rejudge_uses_per_type_prompt_on_given_model():
    from tests.benchmarks import lme_official_judge as lme

    sent = []

    class Fake:
        def chat(self, model, messages, temperature, max_tokens=None):
            sent.append((model, messages[0]["content"], max_tokens))
            return "Reasoning... yes" if "Paris" in messages[0]["content"] else "no"

    fn = hill_climb.official_rejudge_fn(Fake(), "openai/gpt-oss-120b")
    item = BenchmarkItem(
        "q1",
        [],
        "Where?",
        set(),
        {"answer": "Paris", "question_type": "temporal-reasoning"},
    )
    assert fn(item, "in Paris") == "CORRECT"
    model, prompt, max_tokens = sent[0]
    assert model == "openai/gpt-oss-120b" and max_tokens is None
    assert prompt == lme.TEMPLATES["temporal-reasoning"].format(
        "Where?", "Paris", "in Paris"
    )
    abs_item = BenchmarkItem(
        "q2_abs",
        [],
        "Who?",
        set(),
        {"answer": "unknown", "question_type": "multi-session"},
    )
    assert fn(abs_item, "no idea") == "WRONG"
    assert sent[1][1].startswith("I will give you an unanswerable question")


def test_rejudge_pass_item_hands_the_item_to_the_judge():
    art = _art([("a", "CORRECT", False), ("adv", "CORRECT", True)])
    items = {
        i: BenchmarkItem(i, [], f"q-{i}?", set(), {"answer": "g"}) for i in ("a", "adv")
    }
    seen = []

    def judge_fn(item, answer):
        seen.append((item.item_id, answer))
        return "WRONG"

    assert hill_climb.rejudge_labels(art, items, judge_fn, pass_item=True) == {
        "a": "WRONG"
    }
    assert seen == [("a", "ans-a")]


def test_token_budget_reads_context_tokens_per_item():
    from tests.benchmarks.run_external import load_token_budget

    art = {
        "questions": [
            {"item_id": "a", "metadata": {"context_tokens": 812}},
            {"item_id": "b", "metadata": {"context_tokens": None}},
            {"item_id": "c", "metadata": {}},
        ]
    }
    assert load_token_budget(art) == {"a": 812}
