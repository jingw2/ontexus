"""DDR-Bench 10-K adapter. Prompts and protocol match the frozen driver."""
from __future__ import annotations

import csv
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from .. import bridge, scorer
from ..common import json_dump, sha256_file, stage_timestamps
from ..timing import CaseTimer

NAME = "ddr"


def sqlite_uri(path: Path) -> str:
    return f"file:{path.resolve()}?mode=ro&immutable=1"


def load_cases(cfg) -> list[dict[str, Any]]:
    ids = [str(value) for value in json.loads(cfg.require(cfg.ddr_ids, "DDR entity ids").read_text(encoding="utf-8"))]
    return [{"entity_id": entity_id, "case_id": f"ddr-{entity_id}"} for entity_id in ids]


def dataset_hashes(cfg) -> dict[str, str]:
    return {
        "database": sha256_file(cfg.require(cfg.ddr_db, "DDR database")),
        "entity_ids": sha256_file(cfg.require(cfg.ddr_ids, "DDR entity ids")),
        "qa": sha256_file(cfg.require(cfg.ddr_qa, "DDR qa")),
    }


def _write_native_logs(entity_id: str, runtime_result: dict[str, Any], case_dir: Path) -> None:
    """Materialize the runtime trajectory in the public DDR log contract."""
    stamp = str(int(time.time() * 1000))
    events = runtime_result.get("events") or []
    model_trace = runtime_result.get("model_trace") or []
    final = str(runtime_result.get("final_message") or "")
    agent_messages = []
    for turn in model_trace:
        response = turn.get("response") or {}
        message = str(response.get("content") or "")
        if message:
            agent_messages.append(message)
    if not agent_messages:
        for event in events:
            if event.get("event_type") == "final_response":
                message = str((event.get("payload") or {}).get("message") or "")
                if message:
                    agent_messages.append(message)
    if final and not agent_messages:
        agent_messages.append(final)
    generated_insights = []
    for event in events:
        if event.get("event_type") == "insight_generated":
            insight_payload = event.get("payload") or {}
            if insight_payload.get("insight"):
                generated_insights.append({
                    "timestamp": stamp,
                    "assistant_message": "",
                    "user_message": str(insight_payload.get("query") or ""),
                    "insight": str(insight_payload["insight"]),
                    "fact_names_queried": "",
                    "concept": "",
                })
    # A governed query result is not a model-generated insight.  Do not turn
    # it into a synthetic message because the DDR message-wise evaluator must
    # expose missing model evidence instead of rewarding an adapter artifact.
    with (case_dir / f"insights_{stamp}.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=["timestamp", "assistant_message", "user_message", "insight", "fact_names_queried", "concept"])
        writer.writeheader()
        writer.writerows(generated_insights)
    with (case_dir / f"chat_messages_{stamp}.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.DictWriter(stream, fieldnames=["timestamp", "role", "content", "tool_call", "tool_result"])
        writer.writeheader()
        for turn in model_trace:
            response = turn.get("response") or {}
            writer.writerow({"timestamp": stamp, "role": "assistant",
                             "content": str(response.get("content") or ""),
                             "tool_call": json.dumps(response.get("tool_calls") or [], ensure_ascii=False),
                             "tool_result": ""})
            for message in turn.get("request_messages_delta") or []:
                role = str(message.get("role") or "")
                if role == "tool":
                    writer.writerow({"timestamp": stamp, "role": role, "content": str(message.get("content") or "")[:20000],
                                     "tool_call": "", "tool_result": str(message.get("content") or "")[:20000]})
    tool_events = [event for event in events if event.get("event_type") == "tool_executed"]
    session = {
        "session_id": str(runtime_result.get("session_id") or f"ddr-{entity_id}-{stamp}"),
        "task": f"Analyze company with CIK {entity_id}", "completed": not runtime_result.get("failed"),
        "status": "generated" if not runtime_result.get("failed") else "failed",
        "total_turns": len(tool_events) + 1, "total_messages": len(agent_messages),
        "total_agent_messages": len(agent_messages), "total_user_messages": 1,
        "total_tool_calls": len(tool_events),
        "successful_tool_calls": sum(event.get("payload", {}).get("outcome") == "read" for event in tool_events),
        "failed_tool_calls": sum(event.get("payload", {}).get("outcome") not in {"read", "success"} for event in tool_events),
        "model": runtime_result.get("model", ""), "max_tool_rounds": runtime_result.get("max_tool_rounds", 20),
        "final_summary": final or (agent_messages[-1] if agent_messages else ""),
        "trajectory": model_trace,
        "event_types": [event.get("event_type") for event in events],
        "error": str(runtime_result.get("failed") or ""),
    }
    json_dump(case_dir / f"session_stats_{stamp}.json", session)


def _prompt(entity_id: str) -> str:
    return (
        "Analyze the company identified by CIK " + entity_id + ". Explore the "
        "read-only financial database, produce a detailed evidence-grounded "
        "analysis, and summarize the most important findings."
    )


def _expected_qa_count(qa_path: Path, entity_id: str) -> int | None:
    """Read only the expected question count from the frozen QA contract."""
    try:
        payload = json.loads(qa_path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError):
        return None
    for result in payload.get("results", []) if isinstance(payload, dict) else []:
        if str(result.get("entity_id")) != str(entity_id):
            continue
        pairs = result.get("qa_pairs")
        return len(pairs) if isinstance(pairs, list) else None
    return None


def _evaluation_coverage_error(evaluation: dict[str, Any], expected: int | None) -> str | None:
    """Require both evaluator views to cover every frozen QA pair."""
    if expected is None:
        return "missing_expected_qa_count"
    summary = evaluation.get("summary") if isinstance(evaluation, dict) else None
    if not isinstance(summary, dict):
        return "missing_evaluation_summary"
    for view in ("message_wise_context", "chat_wise_context"):
        cell = summary.get(view)
        if not isinstance(cell, dict):
            return f"missing_{view}"
        try:
            total = int(cell.get("total_questions") or 0)
        except (TypeError, ValueError):
            return f"invalid_{view}_count"
        if total != expected:
            return f"{view}_coverage_{total}_of_{expected}"
    return None


def prepare(cases: list[dict[str, Any]], cfg) -> list[dict[str, Any]]:
    """Publish each company ontology before the timed steady-state batch."""
    db = cfg.require(cfg.ddr_db, "DDR database")
    rows = []
    for case in cases:
        entity_id = str(case["entity_id"])
        started = time.perf_counter()
        meta = bridge.prepare_source(db, _prompt(entity_id))
        rows.append({"case_id": case["case_id"], "source_key": meta["key"],
                     "seconds": round(time.perf_counter() - started, 4)})
    return rows


def one(case: dict[str, Any], cfg, store) -> dict[str, Any]:
    entity_id = case["entity_id"]
    case_id = case["case_id"]
    cached = store.reusable(case_id)
    if cached is not None:
        cached["resumed"] = True
        return cached

    timer = CaseTimer()
    timer.start_end_to_end()
    case_dir = store.case_dir(case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    logs_dir = store.run_dir / "runs" / f"company_{entity_id}"
    logs_dir.mkdir(parents=True, exist_ok=True)
    trace_id = uuid.uuid4().hex
    started = time.perf_counter()
    prompt = _prompt(entity_id)
    db = cfg.require(cfg.ddr_db, "DDR database")
    try:
        metadata = {"benchmark": "ddr_10k", "entity_id": entity_id,
                    "db_path": str(db), "sqlite_uri": sqlite_uri(db)}
        # Financial evidence is an explicit ablation.  The default benchmark
        # path must remain the original governed model/tool protocol.
        if os.environ.get("ONTEXUS_BENCH_DDR_EVIDENCE", "0") != "0":
            metadata["task_input"] = {
                "stage": "research", "mode": "model", "enabled": True,
                "entity_id": entity_id,
            }
        with timer.generation():
            runtime_result = bridge.run_case(
                source=db, prompt=prompt, max_rounds=cfg.max_rounds,
                output_dir=case_dir, metadata=metadata,
                trace_id=trace_id,
            )
        if runtime_result.get("failed"):
            raise RuntimeError(f"runtime turn failed: {runtime_result['failed']}")
        if not str(runtime_result.get("final_message") or "").strip():
            raise RuntimeError("runtime returned an empty final response")
        # The final DDR response is usable before evaluator-log materialization;
        # keep both archival work and scoring out of the service timing.
        timer.stop_end_to_end()
        _write_native_logs(entity_id, runtime_result, logs_dir)
        expected_questions = _expected_qa_count(
            cfg.require(cfg.ddr_qa, "DDR qa"), entity_id,
        )
        with timer.scoring():
            evaluation = scorer.score_ddr(entity_id, store.run_dir / "runs", cfg.require(cfg.ddr_qa, "DDR qa"), cfg.evo_root, cfg.model, api_base=cfg.api_base)
        coverage_error = _evaluation_coverage_error(evaluation, expected_questions)
        if coverage_error:
            evaluation["coverage_error"] = coverage_error
        status = ("scored" if not evaluation.get("error")
                  and not evaluation.get("judge_failures")
                  and not coverage_error else "generated_unscored")
        result = {"entity_id": entity_id, "case_id": case_id, "status": status,
                  "runtime": runtime_result, "evaluation": evaluation,
                  "max_rounds": cfg.max_rounds}
    except Exception as exc:
        timer.stop_end_to_end()
        result = {"entity_id": entity_id, "case_id": case_id, "status": "failed",
                  "error": f"{type(exc).__name__}: {exc}", "max_rounds": cfg.max_rounds}

    result.update(timer.as_dict())
    result["case_wall_seconds"] = round(time.perf_counter() - started, 3)
    result["model_requested"] = cfg.model
    runtime = result.get("runtime") or {}
    result["model_returned"] = runtime.get("models_returned") or []
    result["trace_id"] = trace_id
    result["stages"] = stage_timestamps(runtime)
    result["resumed"] = False
    store.save(case_id, result)
    return result


def score_row(row: dict[str, Any]) -> dict[str, Any]:
    evaluation = row.get("evaluation") or {}
    return {"evaluation_error": evaluation.get("error") or evaluation.get("coverage_error"),
            "judge_calls": evaluation.get("judge_calls"),
            "judge_failures": evaluation.get("judge_failures")}


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    entity_results = [r.get("evaluation", {}).get("entity_result") for r in rows
                      if r.get("status") == "scored"]
    entity_results = [r for r in entity_results if isinstance(r, dict)]
    msg_correct = msg_total = traj_correct = traj_total = 0
    for result in entity_results:
        summary = result.get("summary", {})
        for name, target in (("message_wise_context", "msg"), ("chat_wise_context", "traj")):
            cell = summary.get(name, {}) or {}
            if target == "msg":
                msg_total += int(cell.get("total_questions") or 0)
                msg_correct += int(cell.get("correct") or cell.get("total_correct") or 0)
            else:
                traj_total += int(cell.get("total_questions") or 0)
                traj_correct += int(cell.get("correct") or cell.get("total_correct") or 0)
    macro_msg = []
    macro_traj = []
    for result in entity_results:
        summary = result.get("summary", {})
        for name, bucket in (("message_wise_context", macro_msg), ("chat_wise_context", macro_traj)):
            cell = summary.get(name, {}) or {}
            total = int(cell.get("total_questions") or 0)
            if total:
                bucket.append(100 * int(cell.get("correct") or cell.get("total_correct") or 0) / total)
    return {"entities": len(rows), "scored_entities": len(entity_results),
            "failed_entities": sum(r.get("status") == "failed" for r in rows),
            "message_wise": {"correct": msg_correct, "total": msg_total,
                             "percent": 100 * msg_correct / msg_total if msg_total else None,
                             "company_macro_percent": sum(macro_msg) / len(macro_msg) if macro_msg else None,
                             "companies_scored": len(macro_msg)},
            "trajectory_wise": {"correct": traj_correct, "total": traj_total,
                                "percent": 100 * traj_correct / traj_total if traj_total else None,
                                "company_macro_percent": sum(macro_traj) / len(macro_traj) if macro_traj else None,
                                "companies_scored": len(macro_traj)}}
