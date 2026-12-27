"""BIRD source-row deduplication and weighted metrics."""
from __future__ import annotations

import json
from types import SimpleNamespace

from benchmarks.runner.adapters import bird


def _cfg(path):
    return SimpleNamespace(bird_json=path, require=lambda value, name: value)


def test_exact_duplicate_source_rows_are_one_case_with_weight(tmp_path):
    rows = [
        {"question_id": 137, "db_id": "financial", "question": "same", "SQL": "select 1"},
        {"question_id": 137, "db_id": "financial", "question": "same", "SQL": "select 1"},
        {"question_id": 4, "db_id": "other", "question": "different", "SQL": "select 2"},
    ]
    source = tmp_path / "questions.json"
    source.write_text(json.dumps(rows), encoding="utf-8")

    cases = bird.load_cases(_cfg(source))

    assert len(cases) == 2
    duplicate = next(case for case in cases if case["question_id"] == 137)
    assert duplicate["case_id"] == "bird-137-financial"
    assert duplicate["source_indices"] == [1, 2]
    assert duplicate["weight"] == 2


def test_weighted_metrics_keep_quality_and_latency_denominators_distinct():
    rows = [
        {"case_id": "bird-1-db", "weight": 1, "status": "complete", "ex": True, "ves": 1.0},
        {"case_id": "bird-137-financial", "weight": 2, "status": "complete", "ex": False, "ves": 0.5},
    ]

    metrics = bird.metrics(rows)

    assert metrics["unique_total"] == 2
    assert metrics["weighted_total"] == 3
    assert metrics["total"] == 3
    assert metrics["correct"] == 1
    assert metrics["ex_percent"] == 100 / 3
    assert metrics["ves_mean"] == (1 + 2 * 0.5) / 3
