"""Warm the observation reply cache for a dataset, several items at once.

Harness speed only (plan memory_hill_climb_round4_2026_12, step 1). A judged
``run_external --observe`` run observes one item at a time, about three
sequential provider calls of a minute each per LongMemEval-S item. This script
runs the same ingest -> consolidate -> observe path for many items in parallel
(each item has its own ``ExtMem<hash>`` model class), with no answer, judge
or reranker, so the judged run that follows takes every consolidation and
observation reply from the on-disk cache. Prompts and cache keys are exactly
the judged run's, so a warmed reply is the reply that run would have drawn.

    POPOTO_BENCH_DB=15 REDIS_URL=redis://localhost:6379/15 \\
      python -m tests.benchmarks.warm_observation_cache longmemeval-s \\
      [--question-type multi-session] [--workers 6]

Never run beside another harness process on the same bench DB: both sweep
the harness's key shapes at start and exit.
"""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor

from tests.benchmarks import consolidation_axis
from tests.benchmarks import judge as judge_mod
from tests.benchmarks import run_external as R


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("dataset", choices=("longmemeval-s", "locomo"))
    ap.add_argument("--question-type", default=None)
    ap.add_argument("--models", default="muse-ember-1.1")
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args(argv)

    bench_db = R._select_bench_db()
    items = list(
        R.iter_longmemeval() if args.dataset == "longmemeval-s" else R.iter_locomo()
    )
    if args.question_type:
        wanted = {t.strip() for t in args.question_type.split(",")}
        items = [it for it in items if str(it.metadata.get("question_type")) in wanted]
    if args.dataset == "locomo":
        # Every question of one conversation shares its history: observe each
        # conversation once.
        seen, uniq = set(), []
        for it in items:
            k = it.item_id.split("::")[0]
            if k not in seen:
                seen.add(k)
                uniq.append(it)
        items = uniq
    client = judge_mod.build_openai_client(args.models)
    cache = consolidation_axis.default_cache_path(client.answer_model)
    provider, cached = consolidation_axis.build_provider(client, cache)
    obs = consolidation_axis.observation_provider(cached)
    cstats = consolidation_axis.ConsolidationStats()
    ostats = consolidation_axis.ObservationStats()

    def one(it):
        r = R.run_item(
            it,
            assembler_options={"neighbours": 1},
            consolidation_provider=provider,
            consolidation_stats=cstats,
            consolidation_workers=4,
            observation_provider=obs,
            observation_stats=ostats,
        )
        return r.status

    t0 = time.monotonic()
    try:
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            for i, status in enumerate(ex.map(one, items), 1):
                if i % 10 == 0 or i == len(items):
                    print(
                        f"{i}/{len(items)} {time.monotonic() - t0:.0f}s "
                        f"hits={cached.hits} misses={cached.misses} "
                        f"obs_failed={ostats.failed}",
                        flush=True,
                    )
    finally:
        R._teardown_bench_db(bench_db)
    print(
        json.dumps(
            {
                "items": len(items),
                "cache_hits": cached.hits,
                "cache_misses": cached.misses,
                "observations": ostats.to_dict(),
                "seconds": round(time.monotonic() - t0),
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
