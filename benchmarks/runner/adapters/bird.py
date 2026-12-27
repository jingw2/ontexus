"""BIRD Mini-Dev adapter. Prompts and protocol match the frozen driver."""
from __future__ import annotations

import json
import hashlib
import time
import uuid
from pathlib import Path
from typing import Any

from .. import bridge, scorer
from ..common import result_text, sha256_file, stage_timestamps
from ..sql_extract import extract_sql
from ..timing import CaseTimer

NAME = "bird"


def sqlite_uri(path: Path) -> str:
    return f"file:{path.resolve()}?mode=ro&immutable=1"


def load_cases(cfg) -> list[dict[str, Any]]:
    rows = json.loads(cfg.require(cfg.bird_json, "BIRD question file").read_text(encoding="utf-8"))
    rows.sort(key=lambda row: int(row.get("question_id", 0)))
    grouped: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for index, row in enumerate(rows):
        # The public Mini-Dev file contains two exact duplicate rows (137 and
        # 138).  Group only the source payload, never a runner-generated field,
        # so an input copy is represented once with an explicit weight.
        source = {key: value for key, value in row.items()
                  if key not in {"source_index", "source_indices", "case_id", "weight"}}
        key = json.dumps(source, sort_keys=True, ensure_ascii=False, default=str)
        grouped.setdefault(key, []).append((index, row))

    cases: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for key, members in grouped.items():
        first = dict(members[0][1])
        indices = [index for index, _ in members]
        base_id = f"bird-{first.get('question_id')}-{first.get('db_id')}"
        case_id = base_id
        # If a malformed source has two different rows with the same question
        # and database, retain both rather than letting a dict overwrite one.
        if case_id in used_ids:
            case_id = f"{base_id}-{hashlib.sha256(key.encode()).hexdigest()[:10]}"
        while case_id in used_ids:
            case_id += "-1"
        used_ids.add(case_id)
        first["source_index"] = indices[0]
        first["source_indices"] = indices
        first["weight"] = len(indices)
        first["case_id"] = case_id
        cases.append(first)
    cases.sort(key=lambda row: int(row.get("source_index", 0)))
    return cases


def dataset_hashes(cfg) -> dict[str, str]:
    return {"questions": sha256_file(cfg.require(cfg.bird_json, "BIRD question file"))}


def _db_path(question: dict[str, Any], cfg) -> Path:
    return cfg.require(cfg.bird_db_root, "BIRD db root") / str(question["db_id"]) / f"{question['db_id']}.sqlite"


def _prompt(question: dict[str, Any]) -> str:
    prompt = (
        "You are solving one BIRD Mini-Dev text-to-SQL task. Use the database "
        "through the tools exposed by Ontexus. Explore schema, verify joins and "
        f"return exactly one SQLite query prefixed with FINISH:.\n\nQuestion: {question.get('question','')}"
    )
    evidence = str(question.get("evidence") or "").strip()
    if evidence:
        prompt += f"\n\nOracle knowledge supplied by BIRD:\n{evidence}"
    return prompt


def prepare(cases: list[dict[str, Any]], cfg) -> list[dict[str, Any]]:
    """Publish each database ontology before the timed steady-state batch."""
    rows = []
    for question in cases:
        db_path = _db_path(question, cfg)
        started = time.perf_counter()
        meta = bridge.prepare_source(db_path, _prompt(question))
        rows.append({"case_id": question["case_id"], "source_key": meta["key"],
                     "seconds": round(time.perf_counter() - started, 4)})
    return rows


def one(question: dict[str, Any], cfg, store) -> dict[str, Any]:
    case_id = question["case_id"]
    cached = store.reusable(case_id)
    if cached is not None:
        cached["resumed"] = True
        return cached

    timer = CaseTimer()
    timer.start_end_to_end()
    db_path = _db_path(question, cfg)
    case_dir = store.case_dir(case_id)
    case_dir.mkdir(parents=True, exist_ok=True)
    trace_id = uuid.uuid4().hex
    prompt = _prompt(question)
    case_metadata = {
        "source_index": question.get("source_index"),
        "source_indices": list(question.get("source_indices") or [question.get("source_index")]),
        "weight": int(question.get("weight") or 1),
        "question_id": question.get("question_id"),
        "db_id": question.get("db_id"),
        "difficulty": question.get("difficulty"),
        "question": question.get("question"),
    }

    started = time.perf_counter()
    try:
        with timer.generation():
            runtime_result = bridge.run_case(
                source=db_path, prompt=prompt, max_rounds=cfg.max_rounds,
                output_dir=case_dir, metadata={
                    "benchmark": "bird", "db_id": question["db_id"],
                    "db_path": str(db_path), "sqlite_uri": sqlite_uri(db_path),
                    "task_input": {"question": question.get("question") or "",
                                   "evidence": question.get("evidence") or ""},
                },
                trace_id=trace_id,
            )
        if runtime_result.get("failed"):
            raise RuntimeError(f"runtime turn failed: {runtime_result['failed']}")
        final_text = result_text(runtime_result)
        if not final_text.strip():
            raise RuntimeError("runtime returned an empty final response")
        predicted, extract_error = extract_sql(final_text)
        # The final usable BIRD answer is the extracted SQL.  Stop before
        # scoring so evaluator latency cannot leak into service latency.
        timer.stop_end_to_end()
        if extract_error:
            result = {
                "case_id": case_id, **case_metadata,
                "pred_sql": None, "ex": False, "ves": None, "extract_error": extract_error,
                "status": "complete", "final_text": final_text, "runtime": runtime_result,
                "max_rounds": cfg.max_rounds,
            }
        else:
            with timer.scoring():
                ex, ves, score_error = scorer.score_bird(predicted, str(question.get("SQL") or ""), str(db_path), cfg.evo_root)
            result = {
                "case_id": case_id, **case_metadata,
                "pred_sql": predicted, "ex": ex, "ves": ves,
                "status": "complete" if not score_error else "scored_with_error",
                "score_error": score_error, "final_text": final_text, "runtime": runtime_result,
                "max_rounds": cfg.max_rounds,
            }
    except Exception as exc:
        timer.stop_end_to_end()
        result = {"case_id": case_id, **case_metadata,
                  "status": "failed", "error": f"{type(exc).__name__}: {exc}",
                  "max_rounds": cfg.max_rounds}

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
    return {"ex": row.get("ex"), "ves": row.get("ves"), "extract_error": row.get("extract_error"),
            "weight": int(row.get("weight") or 1),
            "source_indices": row.get("source_indices") or [row.get("source_index")]}


def metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    weight = lambda row: max(1, int(row.get("weight") or 1))
    unique_total = len(rows)
    weighted_total = sum(weight(row) for row in rows)
    correct = sum(weight(row) for row in rows if row.get("ex"))
    scored = [row for row in rows if row.get("status") in {"complete", "scored"}]
    scored_weight = sum(weight(row) for row in scored)
    ves_rows = [row for row in rows if row.get("ves") is not None]
    ves_weight = sum(weight(row) for row in ves_rows)
    by_difficulty: dict[str, dict[str, int | float]] = {}
    for row in rows:
        cell = by_difficulty.setdefault(str(row.get("difficulty") or "?"), {"total": 0, "correct": 0})
        cell["total"] += weight(row)
        cell["correct"] += weight(row) * int(bool(row.get("ex")))
    for cell in by_difficulty.values():
        cell["ex_percent"] = 100 * cell["correct"] / cell["total"] if cell["total"] else 0
    failed_rows = [row for row in rows if row.get("status") == "failed"]
    error_rows = [row for row in rows if row.get("score_error") or row.get("extract_error")]
    return {"total": weighted_total, "unique_total": unique_total,
            "weighted_total": weighted_total, "scored": scored_weight,
            "unique_scored": len(scored), "correct": correct,
            "unique_correct": sum(bool(row.get("ex")) for row in rows),
            "ex_percent": 100 * correct / weighted_total if weighted_total else 0,
            "ves_mean": sum(float(row.get("ves") or 0) * weight(row) for row in ves_rows) / ves_weight if ves_weight else None,
            "ves_scored": ves_weight,
            "failed": sum(weight(row) for row in failed_rows),
            "unique_failed": len(failed_rows),
            "score_errors": sum(weight(row) for row in error_rows),
            "unique_score_errors": len(error_rows),
            "by_difficulty": by_difficulty}
