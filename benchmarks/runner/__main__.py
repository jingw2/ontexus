"""Unified benchmark runner entrypoint.

Usage::

    python -m benchmarks.runner run --dataset bird|insight|ddr --run-id <id> \\
        --out <persistent dir> [--limit N --workers K --ids a,b,c] \\
        [--evo-root <dir> --judge-deps <dir> --model <m> --max-rounds N \\
         --api-base <url> --db-url <url>]

Every path is also overridable by env (see ``benchmarks.runner.config``).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from dotenv import load_dotenv

# The InsightBench G-Eval scorer needs its pinned Arrow build before pandas
# imports the venv's older pyarrow. Prepend the judge deps ahead of adapters.
_JUDGE_DEPS = os.environ.get("ONTEXUS_BENCH_JUDGE_DEPS")
if _JUDGE_DEPS and os.path.isdir(_JUDGE_DEPS) and _JUDGE_DEPS not in sys.path:
    sys.path.insert(0, _JUDGE_DEPS)

from . import bridge
from .adapters import ADAPTERS
from .checkpoint import CaseStore
from .common import atomic_json, atomic_jsonl
from .config import REPO_ROOT, Config
from .manifest import (
    benchmark_switches,
    build_manifest,
    config_fingerprint,
    dataset_content_hashes,
    evaluator_code_hashes,
    runner_hash,
    working_tree_patch_hash,
)
from .summary import build_summary


_COMPLETE_STATUSES = frozenset({"complete", "scored"})


def _score_insight_batch(adapter, cases: list[dict], results: list[dict], cfg, store) -> list[dict]:
    """Score generated Insight cases after the generation worker pool closes."""
    case_by_id = {str(case["case_id"]): case for case in cases}
    scored_rows: list[dict] = []
    for row in results:
        case = case_by_id.get(str(row.get("case_id")))
        if case is not None and not row.get("resumed") and row.get("status") == "generated_unscored":
            row = adapter.score_generated(case, cfg, store, row)
        scored_rows.append(row)
    return scored_rows


def _run_error_report(expected_cases: list[dict], results: list[dict]) -> dict:
    """Build a durable, case-level error ledger for a benchmark run."""
    expected_ids = [str(case.get("case_id")) for case in expected_cases]
    expected_set = set(expected_ids)
    result_ids = [str(row.get("case_id")) for row in results
                  if row.get("case_id") is not None]
    result_set = set(result_ids)
    duplicates = sorted({case_id for case_id in result_ids
                         if result_ids.count(case_id) > 1})
    missing = sorted(expected_set - result_set)
    unexpected = sorted(result_set - expected_set)
    cases: dict[str, list[str]] = {}

    def add(case_id: str, reason: str) -> None:
        cases.setdefault(case_id, []).append(reason)

    for case_id in duplicates:
        add(case_id, "duplicate-result")
    for case_id in missing:
        add(case_id, "missing-result")
    for case_id in unexpected:
        add(case_id, "unexpected-result")
    for row in results:
        case_id = str(row.get("case_id") or "<missing-case-id>")
        status = str(row.get("status") or "missing")
        if status not in _COMPLETE_STATUSES:
            add(case_id, f"status:{status}")
        for field in ("error", "score_error", "extract_error", "evaluation_error"):
            if row.get(field):
                add(case_id, field)
        runtime = row.get("runtime") or {}
        if isinstance(runtime, dict) and runtime.get("failed"):
            add(case_id, "runtime-failed")
        evaluation = row.get("evaluation") or {}
        if isinstance(evaluation, dict):
            if evaluation.get("error"):
                add(case_id, "evaluation-error")
            if evaluation.get("judge_failures"):
                add(case_id, "judge-failures")

    return {
        "expected_count": len(expected_cases),
        "result_count": len(results),
        "complete_count": sum(
            1 for row in results if str(row.get("status") or "") in _COMPLETE_STATUSES
        ),
        "error_count": len(cases),
        "missing_case_ids": missing,
        "unexpected_case_ids": unexpected,
        "duplicate_case_ids": duplicates,
        "cases": {key: sorted(set(value)) for key, value in sorted(cases.items())},
    }


def _build_config(args: argparse.Namespace) -> Config:
    cfg = Config(
        dataset=args.dataset,
        run_id=args.run_id,
        out_dir=args.out,
        limit=args.limit,
        workers=args.workers,
        ids=[x.strip() for x in (args.ids or "").split(",") if x.strip()],
    )
    if args.model:
        cfg.model = args.model
    if args.api_base:
        cfg.api_base = args.api_base
    if args.max_rounds is not None:
        cfg.max_rounds = args.max_rounds
    if args.db_url:
        cfg.database_url = args.db_url
    if args.evo_root:
        cfg.evo_root = args.evo_root
    if args.judge_deps:
        cfg.judge_deps = args.judge_deps
    cfg.resolve_dataset_paths()
    return cfg


def _select_cases(adapter, cfg: Config, split_spec: dict | None = None) -> list[dict]:
    cases = adapter.load_cases(cfg)
    wanted_ids = list(cfg.ids)
    if split_spec:
        wanted_ids = [str(value) for value in split_spec.get("ids", [])]
    if wanted_ids:
        wanted = set(wanted_ids)
        available = {
            str(value)
            for case in cases
            for value in (case.get("case_id"), case.get("entity_id"), case.get("flag_id"))
            if value is not None
        }
        missing = sorted(wanted - available)
        if missing and split_spec is not None:
            raise ValueError(
                "split contains IDs that are absent from the adapter input: "
                + ", ".join(missing[:8])
                + (" ..." if len(missing) > 8 else "")
            )
        cases = [case for case in cases if case.get("case_id") in wanted or str(case.get("entity_id")) in wanted or str(case.get("flag_id")) in wanted]
        if split_spec:
            order = {value: index for index, value in enumerate(wanted_ids)}
            cases.sort(key=lambda case: order.get(case.get("case_id"),
                                                  order.get(str(case.get("entity_id")),
                                                            order.get(str(case.get("flag_id")), 10**9))))
    if cfg.limit:
        cases = cases[:cfg.limit]
    return cases


def cmd_run(args: argparse.Namespace) -> int:
    load_dotenv(REPO_ROOT / ".env", override=False)
    cfg = _build_config(args)
    adapter = ADAPTERS[cfg.dataset]
    split_spec = None
    if getattr(args, "split_file", None):
        split_spec = json.loads(args.split_file.read_text(encoding="utf-8"))
    cases = _select_cases(adapter, cfg, split_spec)
    if not cases:
        print("no cases selected", file=sys.stderr)
        return 1

    run_dir = cfg.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    dataset_paths = _dataset_paths(cfg)
    dataset_hashes = dict(adapter.dataset_hashes(cfg))
    dataset_hashes.update(dataset_content_hashes(dataset_paths))
    product_hash = working_tree_patch_hash(REPO_ROOT)
    switches = benchmark_switches()
    evaluator_hashes = evaluator_code_hashes(dataset_paths)
    manifest = build_manifest(
        repo_root=REPO_ROOT,
        dataset=cfg.dataset, model=cfg.model, api_base=cfg.api_base,
        max_rounds=cfg.max_rounds, workers=cfg.workers,
        dataset_hashes=dataset_hashes, database_url=cfg.database_url,
        dataset_paths=dataset_paths, product_hash=product_hash,
        switches=switches, evaluator_hashes=evaluator_hashes,
    )
    manifest["cache_mode"] = "fresh" if args.fresh else "resume"
    manifest["prepared_before_timing"] = bool(args.prepare)
    fingerprint = config_fingerprint(
        dataset=cfg.dataset, model=cfg.model, api_base=cfg.api_base,
        max_rounds=cfg.max_rounds, runner=runner_hash(), dataset_hashes=dataset_hashes,
        product_hash=product_hash, switches=switches,
        evaluator_hashes=evaluator_hashes,
    )
    manifest["config_fingerprint"] = fingerprint
    store = CaseStore(run_dir, fingerprint, reuse=not args.fresh)

    split_weights = {str(key): max(1, int(value))
                     for key, value in (split_spec or {}).get("weights", {}).items()}
    case_weights = {
        str(case.get("case_id")): max(1, int(case.get("weight") or 1)) * split_weights.get(str(case.get("case_id")), 1)
        for case in cases
    }
    unique_count = len(cases)
    weighted_count = sum(case_weights.values())
    evaluation_level = str((split_spec or {}).get("level") or ("limited" if cfg.limit else "full"))
    declared_ids = [str(value) for value in (split_spec or {}).get("ids", [])]
    split = {"dataset": cfg.dataset, "count": len(cases),
             "declared_count": len(declared_ids) if declared_ids else len(cases),
             "declared_ids": declared_ids or [case.get("case_id") for case in cases],
             "unique_count": unique_count, "weighted_count": weighted_count,
             "expanded_count": weighted_count, "latency_case_count": unique_count,
             "ids": [case.get("case_id") for case in cases],
             "groups": list((split_spec or {}).get("groups", [])),
             "weights": case_weights, "evaluation_level": evaluation_level}
    manifest["evaluation_level"] = evaluation_level
    manifest["evaluation_counts"] = {"unique": unique_count, "weighted": weighted_count,
                                      "latency_cases": unique_count}
    # Keep the exact planned population in the manifest as well as split.json.
    # This makes an exported run self-describing and lets the comparator reject
    # a pair where the same-looking result directories contain different
    # identities or duplicate weights.
    manifest["planned_scope"] = {
        "dataset": cfg.dataset,
        "level": evaluation_level,
        "ids": list(split["ids"]),
        "declared_ids": list(split["declared_ids"]),
        "declared_count": int(split["declared_count"]),
        "weights": dict(split["weights"]),
        "unique_count": unique_count,
        "weighted_count": weighted_count,
        "latency_case_count": unique_count,
    }
    atomic_json(run_dir / "manifest.json", manifest)
    atomic_json(run_dir / "split.json", split)

    bridge.configure(model=cfg.model, api_base=cfg.api_base,
                     database_url=cfg.database_url, workdir=cfg.workdir)
    cold_start = None
    if args.prepare:
        cold_start = {"units": adapter.prepare(cases, cfg)}
        cold_start["total_seconds"] = round(
            sum(unit["seconds"] for unit in cold_start["units"]), 4)
        atomic_json(run_dir / "cold_start.json", cold_start)
    bridge.ensure_ready()

    wall_started = time.perf_counter()
    ordered: dict[str, dict] = {case["case_id"]: case for case in cases}
    results: list[dict] = []
    submitted_at: dict[str, float] = {}

    def run_one(case: dict) -> dict:
        case_id = str(case["case_id"])
        started_at = time.perf_counter()
        queue_seconds = max(0.0, started_at - submitted_at.get(case_id, started_at))
        try:
            if cfg.dataset == "insight":
                result = adapter.one(case, cfg, store, score=False)
            else:
                result = adapter.one(case, cfg, store)
        except Exception as exc:  # worker-level guard: never lose a case silently
            result = {"case_id": case_id, "status": "failed",
                    "error": f"worker:{type(exc).__name__}:{exc}",
                    "resumed": False, "trace_id": uuid.uuid4().hex}
        # Queue delay is scheduler/judge contention evidence, not product
        # latency.  Persist it separately from the adapter's service timers.
        result = dict(result)
        result["queue_seconds"] = round(queue_seconds, 4)
        # Keep a reusable checkpoint fresh: writing ``resumed=true`` back to
        # it would intentionally make the next run ineligible for reuse.
        if not result.get("resumed"):
            store.save(case_id, result)
        return result

    workers = max(1, min(cfg.workers, len(cases)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = []
        for case in cases:
            submitted_at[str(case["case_id"])] = time.perf_counter()
            futures.append(pool.submit(run_one, case))
        for future in as_completed(futures):
            results.append(future.result())

    results.sort(key=lambda row: list(ordered).index(row["case_id"]) if row["case_id"] in ordered else 10**9)
    if cfg.dataset == "insight":
        results = _score_insight_batch(adapter, cases, results, cfg, store)
    wall_seconds = time.perf_counter() - wall_started

    timings = [{"case_id": row.get("case_id"), "trace_id": row.get("trace_id"),
                "status": row.get("status"), "resumed": bool(row.get("resumed")),
                "weight": int(row.get("weight") or 1),
                "source_indices": row.get("source_indices") or ([row.get("source_index")] if row.get("source_index") is not None else []),
                "queue_seconds": row.get("queue_seconds"),
                "request_seconds": row.get("request_seconds"),
                "end_to_end_seconds": row.get("end_to_end_seconds"),
                "scoring_seconds": row.get("scoring_seconds"),
                "elapsed_seconds": row.get("elapsed_seconds"),
                "model_requested": row.get("model_requested"),
                "model_returned": row.get("model_returned"),
                "stages": row.get("stages")} for row in results]
    scores = [{"case_id": row.get("case_id"), "trace_id": row.get("trace_id"),
               "status": row.get("status"), "resumed": bool(row.get("resumed")),
               **adapter.score_row(row)} for row in results]
    summary = build_summary(manifest=manifest, metrics=adapter.metrics(results),
                            rows=results, wall_seconds=wall_seconds, updated_at=time.time(),
                            cold_start=cold_start)
    run_status = _run_error_report(cases, results)
    summary["run_status"] = run_status

    atomic_jsonl(run_dir / "timings.jsonl", timings)
    atomic_jsonl(run_dir / "scores.jsonl", scores)
    atomic_json(run_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    # Persist every artifact before reporting failure so partial runs remain
    # auditable and can be resumed without losing their error ledger.
    return 1 if run_status["error_count"] else 0


def _dataset_paths(cfg: Config) -> dict[str, str]:
    return {key: str(value) for key, value in (
        ("bird_json", cfg.bird_json), ("bird_db_root", cfg.bird_db_root),
        ("insight_json_dir", cfg.insight_json_dir), ("insight_csv_dir", cfg.insight_csv_dir),
        ("ddr_db", cfg.ddr_db), ("ddr_ids", cfg.ddr_ids), ("ddr_qa", cfg.ddr_qa),
        ("evo_root", cfg.evo_root), ("judge_deps", cfg.judge_deps),
    ) if value}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.runner")
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run", help="replay one benchmark dataset")
    run_p.add_argument("--dataset", required=True, choices=sorted(ADAPTERS))
    run_p.add_argument("--run-id", required=True)
    run_p.add_argument("--out", required=True, type=lambda p: __import__("pathlib").Path(p))
    run_p.add_argument("--limit", type=int, default=0)
    run_p.add_argument("--workers", type=int, default=int(os.environ.get("ONTEXUS_BENCH_WORKERS", "1")))
    run_p.add_argument("--ids", default="")
    run_p.add_argument("--evo-root", type=lambda p: __import__("pathlib").Path(p), default=None)
    run_p.add_argument("--judge-deps", type=lambda p: __import__("pathlib").Path(p), default=None)
    run_p.add_argument("--model", default=None)
    run_p.add_argument("--max-rounds", type=int, default=None)
    run_p.add_argument("--api-base", default=None)
    run_p.add_argument("--db-url", default=None)
    run_p.add_argument("--prepare", action="store_true",
                       help="publish ontologies before timing the steady-state batch")
    run_p.add_argument("--fresh", action="store_true",
                       help="ignore cached case checkpoints; required for formal timing batches")
    run_p.add_argument("--split-file", type=lambda p: __import__("pathlib").Path(p), default=None,
                       help="JSON split file with ids, groups and weights")
    args = parser.parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
