"""Offline BIRD error taxonomy for a saved run.

Classifies wrong answers by output-projection width against the gold query,
model/tool call counts, and repeated exact SQL calls. It reads saved run
artifacts and the read-only development SQLite databases only.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any


def _width(connection: sqlite3.Connection, sql: Any) -> int:
    text = str(sql or "").strip().rstrip(";")
    if not text:
        return -1
    try:
        cursor = connection.execute(f"SELECT * FROM ({text}\n) LIMIT 0")
        return len(cursor.description or ())
    except sqlite3.Error:
        return -1


def _classify(predicted_width: int, gold_width: int) -> str:
    if min(predicted_width, gold_width) < 0:
        return "error"
    if predicted_width > gold_width:
        return "extra_columns"
    if predicted_width < gold_width:
        return "missing_columns"
    return "semantics_or_values"


def _tool_activity(runtime: dict[str, Any]) -> tuple[Counter[str], int, int]:
    tools: Counter[str] = Counter()
    calls = 0
    queries: list[str] = []
    for event in runtime.get("events") or []:
        if isinstance(event, dict) and event.get("event_type") == "model_call":
            calls += 1
    for turn in runtime.get("model_trace") or []:
        if not isinstance(turn, dict):
            continue
        response = turn.get("response") or {}
        for call in response.get("tool_calls") or []:
            if not isinstance(call, dict):
                continue
            name = str(call.get("name") or "")
            tools[name] += 1
            if name == "raw_execute_query":
                try:
                    query = json.loads(call.get("arguments_json") or "{}").get("query")
                except (TypeError, ValueError, json.JSONDecodeError):
                    query = None
                if isinstance(query, str) and query:
                    queries.append(query)
    repeated = len(queries) - len(set(queries))
    return tools, calls, repeated


def analyze_run(run_dir: Path, questions_path: Path) -> dict[str, Any]:
    questions = {str(row["question_id"]): row for row in
                 json.loads(questions_path.read_text(encoding="utf-8"))}
    db_root = questions_path.parent / "dev_databases"
    rows: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()
    for path in sorted((run_dir / "cases").glob("*/result.json")):
        result = json.loads(path.read_text(encoding="utf-8"))
        if result.get("ex") is not False:
            continue
        question = questions[str(result.get("question_id"))]
        db_id = str(question["db_id"])
        connection = sqlite3.connect(
            f"file:{db_root / db_id / (db_id + '.sqlite')}?mode=ro", uri=True,
        )
        try:
            predicted_width = _width(connection, result.get("pred_sql"))
            gold_width = _width(connection, question.get("SQL"))
        finally:
            connection.close()
        category = _classify(predicted_width, gold_width)
        counts[category] += 1
        tools, calls, repeated = _tool_activity(result.get("runtime") or {})
        rows.append({
            "case_id": result.get("case_id"),
            "question_id": result.get("question_id"),
            "db_id": db_id,
            "class": category,
            "predicted_width": predicted_width,
            "gold_width": gold_width,
            "model_calls": calls,
            "repeated_sql_calls": repeated,
            "tool_names": dict(tools),
        })
    return {
        "run": str(run_dir),
        "wrong_count": len(rows),
        "classes": dict(counts),
        "high_call_wrong_cases": [row for row in rows if row["model_calls"] >= 5],
        "repeated_sql_cases": [row for row in rows if row["repeated_sql_calls"] > 0],
        "cases": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.analyze_bird_errors")
    parser.add_argument("run", type=Path)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    report = analyze_run(args.run, args.questions)
    output = args.output or (args.run / "bird_error_analysis.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key != "cases"},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
