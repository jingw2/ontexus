"""The runner must make incomplete cases visible and fail closed."""
from __future__ import annotations

from benchmarks.runner.__main__ import _run_error_report, _score_insight_batch


def test_error_report_counts_case_once_and_keeps_reasons():
    report = _run_error_report(
        [{"case_id": "a"}, {"case_id": "b"}, {"case_id": "c"}],
        [
            {"case_id": "a", "status": "complete"},
            {"case_id": "b", "status": "scored_with_error", "score_error": "judge"},
            {"case_id": "b", "status": "failed", "error": "timeout"},
        ],
    )
    assert report["expected_count"] == 3
    assert report["result_count"] == 3
    assert report["complete_count"] == 1
    assert report["error_count"] == 2
    assert report["missing_case_ids"] == ["c"]
    assert report["duplicate_case_ids"] == ["b"]
    assert "score_error" in report["cases"]["b"]
    assert "status:failed" in report["cases"]["b"]


def test_wrong_answer_is_not_an_incomplete_case():
    report = _run_error_report(
        [{"case_id": "a"}],
        [{"case_id": "a", "status": "scored", "ex": False}],
    )
    assert report["error_count"] == 0
    assert report["complete_count"] == 1


def test_insight_batch_scores_only_fresh_generated_rows_in_result_order():
    cases = [{"case_id": "insight-a"}, {"case_id": "insight-b"}, {"case_id": "insight-c"}]
    results = [
        {"case_id": "insight-a", "status": "generated_unscored", "resumed": False},
        {"case_id": "insight-b", "status": "generated_unscored", "resumed": False},
        {"case_id": "insight-b", "status": "generated_unscored", "resumed": False},
        {"case_id": "insight-c", "status": "complete", "resumed": True},
        {"case_id": "insight-extra", "status": "generated_unscored", "resumed": False},
    ]
    judged = []

    class Adapter:
        @staticmethod
        def score_generated(case, _cfg, _store, row):
            judged.append(case["case_id"])
            return {**row, "status": "complete"}

    scored = _score_insight_batch(Adapter(), cases, results, object(), object())

    assert judged == ["insight-a", "insight-b", "insight-b"]
    assert [row["case_id"] for row in scored] == [
        "insight-a", "insight-b", "insight-b", "insight-c", "insight-extra",
    ]
    assert scored[3]["status"] == "complete"
    assert scored[4]["status"] == "generated_unscored"
