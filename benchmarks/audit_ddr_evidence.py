"""Offline audit for DDR evidence coverage and report retention.

This script reads only saved run artifacts and the read-only source SQLite
database. It reports, per company, how much source evidence exists, how much
the runtime retrieved through raw SQL versus governed ontology queries, and
how many delivered numeric facts/insights are still present in the final
report. It never calls a model or the evaluator.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any


_NUMBER_RE = re.compile(r"-?\d[\d,]*(?:\.\d+)?%?")


def numbers_in_text(value: Any) -> list[float]:
    result: list[float] = []
    for match in _NUMBER_RE.finditer(str(value or "")):
        token = match.group(0).rstrip("%").replace(",", "")
        try:
            number = float(token)
        except ValueError:
            continue
        if math.isfinite(number):
            result.append(number)
    return result


def _value_retained(value: Any, report_numbers: list[float]) -> bool:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(number):
        return False
    candidates = [number]
    if abs(number) >= 1_000:
        candidates.extend([number / 1_000, number / 1_000_000, number / 1_000_000_000])
    for candidate in candidates:
        tolerance = max(0.05, abs(candidate) * 0.01)
        if any(abs(observed - candidate) <= tolerance for observed in report_numbers):
            return True
    return False


def _source_coverage(db_path: Path, entity_id: str) -> dict[str, Any]:
    connection = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro&immutable=1", uri=True)
    try:
        facts = connection.execute(
            "SELECT COUNT(*), COUNT(DISTINCT fact_name) FROM financial_facts WHERE cik = ?",
            (entity_id,),
        ).fetchone()
        dimensioned = connection.execute(
            "SELECT COUNT(*) FROM financial_facts WHERE cik = ? "
            "AND ((dimension_segment IS NOT NULL AND dimension_segment != '') "
            "OR (dimension_geography IS NOT NULL AND dimension_geography != ''))",
            (entity_id,),
        ).fetchone()[0]
        filings = connection.execute(
            "SELECT COUNT(*) FROM filings WHERE cik = ?", (entity_id,)
        ).fetchone()[0]
        forms = connection.execute(
            "SELECT form, COUNT(*) FROM filings WHERE cik = ? GROUP BY form",
            (entity_id,),
        ).fetchall()
        return {
            "financial_fact_rows": int(facts[0] or 0),
            "distinct_fact_names": int(facts[1] or 0),
            "dimensioned_fact_rows": int(dimensioned or 0),
            "filing_rows": int(filings or 0),
            "top_forms": dict(sorted(((str(form), int(count)) for form, count in forms),
                                     key=lambda item: (-item[1], item[0]))[:5]),
        }
    finally:
        connection.close()


def _evidence_from_first_request(runtime: dict[str, Any]) -> list[dict[str, Any]]:
    trace = runtime.get("model_trace") or []
    for turn in trace:
        if not isinstance(turn, dict):
            continue
        if turn.get("request_kind") == "auxiliary":
            continue
        for message in turn.get("request_messages_delta") or []:
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
            content = str(message.get("content") or "")
            if not content.startswith('{"data_type":"financial_evidence"'):
                continue
            try:
                payload = json.loads(content)
            except (TypeError, ValueError):
                continue
            records = payload.get("records")
            if isinstance(records, list):
                return [record for record in records if isinstance(record, dict)]
    return []


def _tool_coverage(events: list[dict[str, Any]]) -> dict[str, Any]:
    tools: Counter[str] = Counter()
    raw_rows = 0
    ontology_items = 0
    ontology_calls = 0
    raw_calls = 0
    for event in events:
        if not isinstance(event, dict) or event.get("event_type") != "tool_executed":
            continue
        payload = event.get("payload") or {}
        descriptor = str(payload.get("descriptor_id") or "")
        tools[descriptor] += 1
        if descriptor.startswith("raw_"):
            raw_calls += 1
            raw_rows += int(payload.get("row_count") or 0)
        elif descriptor.startswith(("query:", "traverse:")):
            ontology_calls += 1
            ontology_items += int(payload.get("item_count") or 0)
    return {
        "raw_calls": raw_calls,
        "raw_rows_returned": raw_rows,
        "ontology_calls": ontology_calls,
        "ontology_items_returned": ontology_items,
        "descriptors": dict(sorted(tools.items())),
    }


def audit_case(case_path: Path, db_path: Path) -> dict[str, Any]:
    result = json.loads(case_path.read_text(encoding="utf-8"))
    runtime = result.get("runtime") or {}
    events = runtime.get("events") or []
    entity_id = str(result.get("entity_id") or case_path.parent.name.removeprefix("ddr-"))
    final_text = str(runtime.get("final_message") or "")
    report_numbers = numbers_in_text(final_text)
    evidence_event = next(
        ((event.get("payload") or {}) for event in events
         if isinstance(event, dict) and event.get("event_type") == "message"
         and (event.get("payload") or {}).get("kind") == "financial_evidence_context"),
        None,
    )
    records = _evidence_from_first_request(runtime)
    derived = [record for record in records if record.get("kind") == "derived"]
    facts = [record for record in records if record.get("kind") == "fact"]
    derived_retained = [record.get("metric") for record in derived
                        if _value_retained(record.get("value"), report_numbers)]
    fact_retained = sum(1 for record in facts
                        if _value_retained(record.get("value"), report_numbers))
    insights = [str((event.get("payload") or {}).get("insight") or "")
                for event in events
                if isinstance(event, dict) and event.get("event_type") == "insight_generated"
                and (event.get("payload") or {}).get("insight")]
    insight_retained = 0
    for insight in insights:
        numbers = [value for value in numbers_in_text(insight) if abs(value) > 3]
        if not numbers or any(_value_retained(value, report_numbers) for value in numbers):
            insight_retained += 1
    summary = (((result.get("evaluation") or {}).get("entity_result") or {})
               .get("summary") or {})
    return {
        "case_id": result.get("case_id"),
        "status": result.get("status"),
        "coverage_error": (result.get("evaluation") or {}).get("coverage_error"),
        "source": _source_coverage(db_path, entity_id),
        "evidence_event": evidence_event,
        "first_request_evidence_records": len(records),
        "delivered_facts": len(facts),
        "delivered_derived": len(derived),
        "derived_retained": {
            "count": len(derived_retained),
            "total": len(derived),
            "rate": (len(derived_retained) / len(derived)) if derived else None,
            "metrics": derived_retained,
        },
        "fact_numeric_retained": {
            "count": fact_retained,
            "total": len(facts),
            "rate": (fact_retained / len(facts)) if facts else None,
        },
        "insights": {
            "count": len(insights),
            "numeric_retained": insight_retained,
            "rate": (insight_retained / len(insights)) if insights else None,
        },
        "tools": _tool_coverage(events),
        "judge": {
            "trajectory_percent": (summary.get("chat_wise_context") or {}).get("correct_percentage"),
            "message_percent": (summary.get("message_wise_context") or {}).get("correct_percentage"),
        },
    }


def audit_run(run_dir: Path, db_path: Path | None = None) -> dict[str, Any]:
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    if db_path is None:
        raw = (manifest.get("dataset_paths") or {}).get("ddr_db")
        if not raw:
            raise ValueError(f"DDR database path missing in {run_dir}")
        db_path = Path(raw)
    cases = []
    for path in sorted((run_dir / "cases").glob("*/result.json")):
        cases.append(audit_case(path, db_path))
    derived_total = sum(case["derived_retained"]["total"] for case in cases)
    derived_count = sum(case["derived_retained"]["count"] for case in cases)
    fact_total = sum(case["fact_numeric_retained"]["total"] for case in cases)
    fact_count = sum(case["fact_numeric_retained"]["count"] for case in cases)
    insight_total = sum(case["insights"]["count"] for case in cases)
    insight_count = sum(case["insights"]["numeric_retained"] for case in cases)
    return {
        "run": str(run_dir),
        "database": str(db_path),
        "dataset": manifest.get("dataset"),
        "product_hash": manifest.get("product_hash"),
        "runner_hash": manifest.get("runner_hash"),
        "switches": manifest.get("benchmark_switches"),
        "cases": cases,
        "totals": {
            "source_financial_fact_rows": sum(case["source"]["financial_fact_rows"] for case in cases),
            "first_request_evidence_records": sum(case["first_request_evidence_records"] for case in cases),
            "delivered_derived_retention": derived_count / derived_total if derived_total else None,
            "delivered_fact_numeric_retention": fact_count / fact_total if fact_total else None,
            "insight_numeric_retention": insight_count / insight_total if insight_total else None,
            "raw_calls": sum(case["tools"]["raw_calls"] for case in cases),
            "raw_rows_returned": sum(case["tools"]["raw_rows_returned"] for case in cases),
            "ontology_calls": sum(case["tools"]["ontology_calls"] for case in cases),
            "ontology_items_returned": sum(case["tools"]["ontology_items_returned"] for case in cases),
            "insight_generated": sum(case["insights"]["count"] for case in cases),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.audit_ddr_evidence")
    parser.add_argument("run", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--db", type=Path)
    args = parser.parse_args(argv)
    report = audit_run(args.run, args.db)
    output = args.output or (args.run / "evidence_audit.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"run": report["run"], "totals": report["totals"],
                      "cases": {case["case_id"]: {
                          "status": case["status"],
                          "evidence_records": case["first_request_evidence_records"],
                          "derived_retention": case["derived_retained"]["rate"],
                          "fact_numeric_retention": case["fact_numeric_retained"]["rate"],
                          "insight_numeric_retention": case["insights"]["rate"],
                          "tools": case["tools"]["raw_calls"],
                          "ontology_calls": case["tools"]["ontology_calls"],
                      } for case in report["cases"]}},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
