"""Offline feasibility probe for the release-scoped BIRD SQL compiler.

This probe builds the same catalog shape as the benchmark bridge from each
SQLite schema, then runs the conservative compiler against a frozen split.
It never calls a model and never passes BIRD answers to the compiler.  Gold
SQL is used only after compilation by the official execution scorer.
"""
from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import time
from pathlib import Path
from typing import Any

from app.services.query_engine.bird_sql import compile_sql_question
from app.services.query_engine.catalog import SchemaCatalog
from benchmarks.runner.scorer import score_bird


def _value_type(declared: str) -> str:
    value = declared.casefold()
    if any(token in value for token in ("int", "bool")):
        return "integer" if "bool" not in value else "boolean"
    if any(token in value for token in ("real", "floa", "doub", "dec", "num")):
        return "number"
    if "date" in value and "time" not in value:
        return "date"
    if any(token in value for token in ("time", "timestamp")):
        return "datetime"
    return "string"


def _catalog(db_path: Path) -> SchemaCatalog:
    connection = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        names = [row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        entities: list[dict[str, Any]] = []
        table_names = set(names)
        for name in names:
            info = list(connection.execute(f'PRAGMA table_info("{name}")'))
            fks = list(connection.execute(f'PRAGMA foreign_key_list("{name}")'))
            references: dict[str, list[dict[str, str]]] = {}
            for fk in fks:
                target = str(fk[2])
                if target in table_names and fk[3] and fk[4]:
                    references.setdefault(str(fk[3]), []).append({
                        "table": target,
                        "column": str(fk[4]),
                        "cardinality": "many_to_one",
                        "direction": "directed",
                        "source": "declared_foreign_key",
                    })
            properties = []
            for row in info:
                column = str(row[1])
                constraints: dict[str, Any] = {
                    "source_table": name,
                    "source_column": column,
                    "declared_type": str(row[2] or ""),
                }
                if row[5]:
                    constraints["primary_key"] = True
                if column in references:
                    constraints["references"] = references[column]
                properties.append({
                    "name": column,
                    "type": _value_type(str(row[2] or "")),
                    "constraints": constraints,
                })
            entities.append({
                "id": f"table:{name}",
                "name": name,
                "type": f"table:{name}",
                "property_definitions": properties,
            })
        return SchemaCatalog.from_manifest("diagnostic", {"entities": entities})
    finally:
        connection.close()


def _percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    values = sorted(values)
    position = (len(values) - 1) * quantile
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return values[low]
    return values[low] + (values[high] - values[low]) * (position - low)


def _load_split(questions: list[dict[str, Any]], split: Path | None) -> list[dict[str, Any]]:
    if split is None:
        return questions
    selected = json.loads(split.read_text(encoding="utf-8")).get("ids") or []
    wanted = set(map(str, selected))
    return [row for row in questions
            if f"bird-{row.get('question_id')}-{row.get('db_id')}" in wanted]


def run(*, questions_path: Path, db_root: Path, split: Path | None,
        evo_root: Path, out_path: Path) -> dict[str, Any]:
    questions = json.loads(questions_path.read_text(encoding="utf-8"))
    cases = _load_split(questions, split)
    rows: list[dict[str, Any]] = []
    compile_times: list[float] = []
    for question in cases:
        case_id = f"bird-{question.get('question_id')}-{question.get('db_id')}"
        db_path = db_root / str(question["db_id"]) / f"{question['db_id']}.sqlite"
        catalog = _catalog(db_path)
        started = time.perf_counter()
        compiled = compile_sql_question(
            catalog=catalog,
            question_text=str(question.get("question") or ""),
            task_input={"evidence": str(question.get("evidence") or "")},
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
        compile_times.append(elapsed_ms)
        result: dict[str, Any] = {
            "case_id": case_id,
            "db_id": question.get("db_id"),
            "question_id": question.get("question_id"),
            "compiled": compiled is not None,
            "compile_ms": round(elapsed_ms, 4),
        }
        if compiled is None:
            result["outcome"] = "abstain"
        else:
            ex, ves, error = score_bird(
                compiled.sql, str(question.get("SQL") or ""), str(db_path), evo_root
            )
            result.update({
                "outcome": "correct" if ex else "incorrect",
                "exact_match": bool(ex),
                "ves": ves,
                "score_error": error,
                "sql": compiled.sql,
                "confidence": compiled.confidence,
                "rationale": compiled.rationale,
                "tables": list(compiled.tables),
            })
        rows.append(result)
    compiled_rows = [row for row in rows if row["compiled"]]
    correct = sum(row.get("exact_match", False) for row in rows)
    result = {
        "probe": "bird_sql_compiler",
        "offline": True,
        "question_count": len(rows),
        "compiled_count": len(compiled_rows),
        "coverage_percent": 100 * len(compiled_rows) / len(rows) if rows else 0.0,
        "compiled_exact_count": sum(row.get("exact_match", False) for row in compiled_rows),
        "compiled_exact_percent": (
            100 * sum(row.get("exact_match", False) for row in compiled_rows) / len(compiled_rows)
            if compiled_rows else 0.0
        ),
        "overall_exact_count": correct,
        "overall_exact_percent": 100 * correct / len(rows) if rows else 0.0,
        "compile_latency_ms": {
            "p50": _percentile(compile_times, 0.50),
            "p95": _percentile(compile_times, 0.95),
            "mean": statistics.mean(compile_times) if compile_times else None,
        },
        "cases": rows,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--questions", type=Path, required=True)
    parser.add_argument("--db-root", type=Path, required=True)
    parser.add_argument("--split", type=Path)
    parser.add_argument("--evo-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = run(
        questions_path=args.questions,
        db_root=args.db_root,
        split=args.split,
        evo_root=args.evo_root,
        out_path=args.out,
    )
    print(json.dumps({key: value for key, value in result.items() if key != "cases"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
