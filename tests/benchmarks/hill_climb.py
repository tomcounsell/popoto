"""Tools for the judged-accuracy hill climb (plan: memory_hill_climb_2026_12).

Two jobs, both pure over files so they are testable offline:

``make-subset``
    Freeze the development subset once, before any change: LoCoMo's scored
    (non-adversarial) questions and LongMemEval-S's questions, each sampled
    stratified by question type with a fixed seed. The ids go to a JSON file
    that ``run_external.py --subset`` reads, so every step of the climb runs
    on exactly the same questions.

``slim IN.json OUT.json``
    Copy a judged artifact without the per-question memory texts and
    assembled context (``retrieved_contents``, ``retrieved_context``,
    ``judged.context``), which make a full-dataset artifact tens of MB. Every
    score, label, generated answer, retrieval metric, judge identity and cost
    is kept, so ``compare`` gives the same result on slimmed files.

``rejudge ARTIFACT.json OUT.json --models PAIR``
    Re-judge an artifact's stored answers with another model pair's judge
    (same Mem0 prompt, same gold answers from the dataset) and report how often
    its labels agree with the stored ones: the capability test for a cheaper
    judge (plan memory_hill_climb_round2_2026_12, step 0).

``compare A.json B.json``
    Paired comparison of two judged artifacts on the questions both scored:
    accuracy of each, the difference, how many labels flipped each way, a
    95% interval on the paired difference, and the same per question type.
    Run on two baseline runs of identical code, the flip rate is the re-run
    noise floor a step's gain has to clear.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Dict, List

DEFAULT_SUBSET_PATH = Path(__file__).parent / "fixtures" / "hill_climb_subset.json"
LOCOMO_SUBSET_SIZE = 400
LONGMEMEVAL_SUBSET_SIZE = 150
SUBSET_SEED = 0


def make_subset(locomo_items, longmemeval_items) -> Dict[str, List[str]]:
    """Return ``{dataset: [item_id, ...]}`` for the frozen development subset.

    LoCoMo adversarial items are excluded before sampling because the headline
    judged accuracy never scores them.
    """
    from tests.benchmarks.datasets.sampling import sample_items
    from tests.benchmarks.run_external import _is_adversarial

    scored_locomo = [it for it in locomo_items if not _is_adversarial(it)]
    locomo = sample_items(
        scored_locomo, LOCOMO_SUBSET_SIZE, mode="stratified", seed=SUBSET_SEED
    )
    lme = sample_items(
        longmemeval_items,
        LONGMEMEVAL_SUBSET_SIZE,
        mode="stratified",
        seed=SUBSET_SEED,
    )
    return {
        "locomo": [it.item_id for it in locomo],
        "longmemeval-s": [it.item_id for it in lme],
    }


def _labels(artifact: dict) -> Dict[str, tuple]:
    """``{item_id: (question_type, correct)}`` for scored items of an artifact.

    Scored means judged ok and not adversarial, the same set the headline
    ``judged_accuracy`` counts.
    """
    out = {}
    for q in artifact.get("questions", []):
        j = q.get("judged")
        if not j or j.get("judge_status") != "ok" or j.get("adversarial"):
            continue
        qt = q.get("question_type") or (q.get("metadata") or {}).get("question_type")
        out[q["item_id"]] = (
            str(qt or "(unlabeled)"),
            j.get("judge_label") == "CORRECT",
        )
    return out


def _paired(pairs: List[tuple]) -> dict:
    """Paired stats over ``[(a_correct, b_correct), ...]``.

    The interval is the normal approximation for a paired difference of
    proportions: ``d ± 1.96 * sqrt((b + c) - (b - c)^2 / n) / n`` where ``b``
    and ``c`` are the discordant counts (Newcombe's simple form).
    """
    n = len(pairs)
    if n == 0:
        return {"n": 0}
    a_acc = sum(1 for a, _ in pairs if a) / n
    b_acc = sum(1 for _, b in pairs if b) / n
    gained = sum(1 for a, b in pairs if not a and b)
    lost = sum(1 for a, b in pairs if a and not b)
    diff = (gained - lost) / n
    var = max((gained + lost) - (gained - lost) ** 2 / n, 0.0)
    half = 1.96 * math.sqrt(var) / n
    return {
        "n": n,
        "a_accuracy": round(a_acc, 4),
        "b_accuracy": round(b_acc, 4),
        "diff": round(diff, 4),
        "ci95": [round(diff - half, 4), round(diff + half, 4)],
        "gained": gained,
        "lost": lost,
        "flip_rate": round((gained + lost) / n, 4),
    }


def compare(a: dict, b: dict) -> dict:
    """Paired comparison of two judged artifacts (A = before, B = after)."""
    la, lb = _labels(a), _labels(b)
    common = sorted(set(la) & set(lb))
    overall = _paired([(la[i][1], lb[i][1]) for i in common])
    by_type: Dict[str, list] = {}
    for i in common:
        by_type.setdefault(la[i][0], []).append((la[i][1], lb[i][1]))
    return {
        "overall": overall,
        "by_question_type": {qt: _paired(p) for qt, p in sorted(by_type.items())},
        "only_in_a": len(set(la) - set(lb)),
        "only_in_b": len(set(lb) - set(la)),
    }


#: Per-question keys dropped by :func:`slim`: the memory texts and context.
SLIM_DROPPED_METADATA = ("retrieved_contents", "retrieved_context")


def slim(artifact: dict) -> dict:
    """A copy of ``artifact`` without per-question memory texts (see module doc)."""
    out = dict(artifact)
    questions = []
    for q in artifact.get("questions", []):
        q = dict(q)
        if isinstance(q.get("metadata"), dict):
            q["metadata"] = {
                k: v for k, v in q["metadata"].items() if k not in SLIM_DROPPED_METADATA
            }
        if isinstance(q.get("judged"), dict):
            q["judged"] = {k: v for k, v in q["judged"].items() if k != "context"}
        questions.append(q)
    out["questions"] = questions
    out["slimmed"] = {
        "dropped": list(SLIM_DROPPED_METADATA) + ["judged.context"],
        "by": "tests/benchmarks/hill_climb.py slim",
    }
    return out


def rejudge_labels(
    artifact: dict, items_by_id: dict, judge_fn, workers: int = 1, pass_item=False
) -> Dict[str, str]:
    """``{item_id: label}`` from ``judge_fn(question, gold, answer)`` over the
    artifact's scored items (judged ok, not adversarial). With ``pass_item``
    the call is ``judge_fn(item, answer)`` instead, for protocols that need
    the item's id or question type (LongMemEval's official per-type prompts).

    Items missing from ``items_by_id`` are skipped. A ``judge_fn`` that raises
    leaves the item out (an error, not a label).
    """
    todo = []
    for q in artifact.get("questions", []):
        j = q.get("judged")
        if not j or j.get("judge_status") != "ok" or j.get("adversarial"):
            continue
        item = items_by_id.get(q["item_id"])
        if item is None:
            continue
        gold = str((item.metadata or {}).get("answer", "") or "")
        todo.append(
            (q["item_id"], item.query, gold, j.get("generated_answer", ""), item)
        )

    def one(t):
        try:
            if pass_item:
                return t[0], judge_fn(t[4], t[3])
            return t[0], judge_fn(t[1], t[2], t[3])
        except Exception:  # noqa: BLE001 - counted as missing, not a label
            return t[0], None

    if workers > 1:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(one, todo))
    else:
        results = [one(t) for t in todo]
    return {i: lab for i, lab in results if lab is not None}


def label_agreement(artifact: dict, new_labels: Dict[str, str]) -> dict:
    """How the re-judged labels agree with the artifact's stored labels.

    ``stricter`` counts stored CORRECT judged WRONG, ``more_lenient`` the
    reverse; ``disagreements`` lists their ids (for reading by hand).
    """
    stored = _labels(artifact)
    common = sorted(set(stored) & set(new_labels))
    stricter, lenient = [], []
    for i in common:
        old_ok = stored[i][1]
        new_ok = new_labels[i] == "CORRECT"
        if old_ok and not new_ok:
            stricter.append(i)
        elif new_ok and not old_ok:
            lenient.append(i)
    n = len(common)
    return {
        "n": n,
        "missing": len(set(stored) - set(new_labels)),
        "agreement": round((n - len(stricter) - len(lenient)) / n, 4) if n else None,
        "stored_accuracy": (
            round(sum(1 for i in common if stored[i][1]) / n, 4) if n else None
        ),
        "rejudged_accuracy": (
            round(sum(1 for i in common if new_labels[i] == "CORRECT") / n, 4)
            if n
            else None
        ),
        "stricter": len(stricter),
        "more_lenient": len(lenient),
        "by_question_type": _agreement_by_type(stored, new_labels, common),
        "disagreements": {"stricter": stricter, "more_lenient": lenient},
    }


def _agreement_by_type(stored: dict, new_labels: Dict[str, str], common) -> dict:
    """Stored and re-judged accuracy per question type, on the common ids."""
    groups: Dict[str, List[str]] = {}
    for i in common:
        groups.setdefault(stored[i][0], []).append(i)
    out = {}
    for qt in sorted(groups):
        ids = groups[qt]
        out[qt] = {
            "n": len(ids),
            "stored_accuracy": round(sum(stored[i][1] for i in ids) / len(ids), 4),
            "rejudged_accuracy": round(
                sum(new_labels[i] == "CORRECT" for i in ids) / len(ids), 4
            ),
        }
    return out


def official_rejudge_fn(client, model: str):
    """``judge_fn(item, answer)`` grading with LongMemEval's official per-type
    prompts and parse on ``model`` (the pinned official model is gpt-4o; this
    runs the same protocol on another judge). No ``max_tokens`` cap: a
    reasoning judge spends tokens before its yes/no."""
    from tests.benchmarks import lme_official_judge as lme

    def judge_fn(item, answer):
        meta = item.metadata or {}
        prompt = lme.official_prompt(
            str(meta.get("question_type", "")),
            item.query,
            str(meta.get("answer", "") or ""),
            answer,
            lme.is_abstention(item.item_id),
        )
        raw = client.chat(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            temperature=lme.OFFICIAL_TEMPERATURE,
        )
        return "CORRECT" if lme.parse_official(raw) else "WRONG"

    return judge_fn


def _dataset_items(name: str) -> dict:
    if name == "locomo":
        from tests.benchmarks.datasets.locomo import iter_items
    elif name in ("longmemeval-s", "longmemeval_s"):
        from tests.benchmarks.datasets.longmemeval_s import iter_items
    else:
        raise SystemExit(f"rejudge: unsupported dataset {name!r}")
    return {it.item_id: it for it in iter_items()}


def _format(result: dict) -> str:
    lines = []

    def row(name, r):
        if not r.get("n"):
            return f"{name:<28} n=0"
        return (
            f"{name:<28} n={r['n']:<5} {r['a_accuracy']:.3f} -> "
            f"{r['b_accuracy']:.3f}  diff {r['diff']:+.3f} "
            f"[{r['ci95'][0]:+.3f}, {r['ci95'][1]:+.3f}]  "
            f"+{r['gained']}/-{r['lost']}  flips {r['flip_rate']:.3f}"
        )

    lines.append(row("overall", result["overall"]))
    for qt, r in result["by_question_type"].items():
        lines.append(row(f"  {qt}", r))
    if result["only_in_a"] or result["only_in_b"]:
        lines.append(
            f"unpaired: {result['only_in_a']} only in A, "
            f"{result['only_in_b']} only in B"
        )
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    ms = sub.add_parser("make-subset", help="freeze the development subset")
    ms.add_argument("--output", type=Path, default=DEFAULT_SUBSET_PATH)
    sl = sub.add_parser("slim", help="drop memory texts from a judged artifact")
    sl.add_argument("src", type=Path)
    sl.add_argument("dst", type=Path)
    rj = sub.add_parser("rejudge", help="re-judge stored answers with a pair")
    rj.add_argument("src", type=Path)
    rj.add_argument("dst", type=Path)
    rj.add_argument("--models", required=True)
    rj.add_argument("--workers", type=int, default=8)
    rj.add_argument(
        "--protocol",
        choices=("mem0", "lme-official"),
        default="mem0",
        help="judge prompt: Mem0's (default) or LongMemEval's official per-type",
    )
    cp = sub.add_parser("compare", help="paired comparison of two artifacts")
    cp.add_argument("a", type=Path)
    cp.add_argument("b", type=Path)
    cp.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    if args.cmd == "make-subset":
        from tests.benchmarks.datasets.locomo import iter_items as iter_locomo
        from tests.benchmarks.datasets.longmemeval_s import (
            iter_items as iter_longmemeval,
        )

        subset = make_subset(iter_locomo(), iter_longmemeval())
        args.output.write_text(json.dumps(subset, indent=1) + "\n")
        print(
            f"wrote {args.output}: "
            + ", ".join(f"{k}={len(v)}" for k, v in subset.items())
        )
        return 0

    if args.cmd == "slim":
        args.dst.write_text(
            json.dumps(slim(json.loads(args.src.read_text())), separators=(",", ":"))
            + "\n"
        )
        print(f"wrote {args.dst} ({args.dst.stat().st_size // 1024} KB)")
        return 0

    if args.cmd == "rejudge":
        from tests.benchmarks import judge as judge_mod

        art = json.loads(args.src.read_text())
        client = judge_mod.build_openai_client(args.models)
        before = judge_mod.openrouter_key_usage()

        if args.protocol == "lme-official":
            official = official_rejudge_fn(client, client.judge_model)

            def judge_fn(item, answer):
                return judge_mod.call_with_retry(lambda: official(item, answer))

        else:

            def judge_fn(question, gold, answer):
                return judge_mod.call_with_retry(
                    lambda: judge_mod.judge_answer(client, question, gold, answer)
                )[0]

        labels = rejudge_labels(
            art,
            _dataset_items(art["dataset"]),
            judge_fn,
            workers=args.workers,
            pass_item=args.protocol == "lme-official",
        )
        after = judge_mod.openrouter_key_usage()
        out = {
            "source": str(args.src),
            "dataset": art["dataset"],
            "judge": judge_mod.judge_identity(pair=args.models),
            "protocol": args.protocol,
            "agreement": label_agreement(art, labels),
            "labels": labels,
            "usage": dict(
                client.ledger.to_dict(),
                key_usage_delta_usd=(
                    round(after - before, 6)
                    if before is not None and after is not None
                    else None
                ),
            ),
        }
        args.dst.write_text(json.dumps(out, indent=1) + "\n")
        a = out["agreement"]
        print(
            f"{art['dataset']}: n={a['n']} agreement={a['agreement']} "
            f"stored={a['stored_accuracy']} rejudged={a['rejudged_accuracy']} "
            f"stricter={a['stricter']} lenient={a['more_lenient']} "
            f"missing={a['missing']} cost=${out['usage']['cost_usd']}"
        )
        return 0

    result = compare(json.loads(args.a.read_text()), json.loads(args.b.read_text()))
    print(json.dumps(result, indent=1) if args.json else _format(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
