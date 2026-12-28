"""DDR native log contract mappings."""
from __future__ import annotations

import csv
import json
import json

from benchmarks.runner.adapters.ddr import (
    _evaluation_coverage_error,
    _expected_qa_count,
    _write_native_logs,
)


def test_native_logs_do_not_fabricate_message_evidence(tmp_path):
    runtime_result = {
        "final_message": "report",
        "model_trace": [],
        "events": [
            {
                "event_type": "tool_executed",
                "payload": {
                    "descriptor_id": "query:ontology-1",
                    "outcome": "read",
                    "item_count": 1,
                    "items": [{"row_data": {"cik": "1467858", "name": "General Motors Co"}}],
                },
            },
            {"event_type": "final_response", "payload": {"message": "report"}},
        ],
    }
    _write_native_logs("1467858", runtime_result, tmp_path)
    insights_files = list(tmp_path.glob("insights_*.csv"))
    assert len(insights_files) == 1
    with insights_files[0].open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    assert rows == []


def test_evaluation_coverage_requires_both_views_to_match_frozen_qa_count():
    complete = {
        "summary": {
            "message_wise_context": {"total_questions": 9},
            "chat_wise_context": {"total_questions": 9},
        }
    }
    assert _evaluation_coverage_error(complete, 9) is None
    assert _evaluation_coverage_error(complete, 8) == "message_wise_context_coverage_9_of_8"
    assert _evaluation_coverage_error({"summary": {}}, 9) == "missing_message_wise_context"


def test_expected_qa_count_reads_only_question_cardinality(tmp_path):
    path = tmp_path / "qa.json"
    path.write_text(json.dumps({"results": [{
        "entity_id": "1467858",
        "qa_pairs": [{"question": "q", "answer": "answer"}, {"question": "q2", "answer": "a2"}],
    }]}), encoding="utf-8")
    assert _expected_qa_count(path, "1467858") == 2
