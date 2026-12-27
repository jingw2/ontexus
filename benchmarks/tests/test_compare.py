"""Formal benchmark comparison rejects invalid timing evidence."""
from __future__ import annotations

import json

from benchmarks.runner.compare import _latency_metric, _quality_components, compare_runs


def _run(root, *, rows, fingerprint="fp", hashes=None, level="dev100"):
    root.mkdir()
    (root / "cases").mkdir()
    ids = [str(row["case_id"]) for row in rows]
    weights = {str(row["case_id"]): int(row.get("weight") or 1) for row in rows}
    (root / "manifest.json").write_text(json.dumps({
        "dataset": "bird", "dataset_hashes": hashes or {"input": "sha"},
        "model": "deepseek-flash", "api_base": "https://api.deepseek.com",
        "max_rounds": 30, "workers": 1, "runner_hash": "runner",
        "benchmark_switches": {}, "product_hash": "product",
        "comparison_contract": {"version": 1, "scorer": "bird.execution_accuracy.v1",
                                 "judge_model": None, "judge_api_base": None,
                                 "resources": {"database_endpoint": "db", "evo_root": "evo", "judge_deps": ""}},
        "cache_mode": "fresh", "prepared_before_timing": True,
        "evaluation_level": level,
        "config_fingerprint": fingerprint,
        "evaluation_counts": {"unique": len(ids), "weighted": sum(weights.values()),
                               "latency_cases": len(ids)},
        "planned_scope": {"dataset": "bird", "level": level, "ids": ids,
                          "weights": weights, "unique_count": len(ids),
                          "weighted_count": sum(weights.values()), "latency_case_count": len(ids)},
    }), encoding="utf-8")
    (root / "split.json").write_text(json.dumps({
        "dataset": "bird", "level": level, "ids": ids, "weights": weights,
        "unique_count": len(ids), "weighted_count": sum(weights.values()),
        "latency_case_count": len(ids), "evaluation_level": level,
    }), encoding="utf-8")
    for row in rows:
        case_dir = root / "cases" / str(row["case_id"])
        case_dir.mkdir()
        (case_dir / "result.json").write_text(json.dumps(row), encoding="utf-8")


def _row(case_id, *, seconds, ex=True, status="complete", weight=1, **extra):
    return {"case_id": case_id, "status": status, "config_fingerprint": "fp",
            "resumed": False, "request_seconds": seconds, "ex": ex, "ves": 1.0,
            "weight": weight, **extra}


def test_formal_compare_uses_unique_latency_and_weighted_quality(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    rows_a = [_row("bird-1-db", seconds=10, ex=True), _row("bird-137-financial", seconds=20, ex=False, weight=2)]
    rows_b = [_row("bird-1-db", seconds=1, ex=True), _row("bird-137-financial", seconds=2, ex=False, weight=2)]
    _run(run_a, rows=rows_a)
    _run(run_b, rows=rows_b)

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "eligible"
    assert report["latency_case_count"] == 2
    assert report["quality_weighted_count"] == 3
    assert report["speedup_of_a_over_b"]["p50_ratio"] == 10
    assert report["quality_a"] == 100 / 3
    assert report["quality_components_a"]["ves_percent"] == 100


def test_end_to_end_latency_metric_applies_to_every_dataset():
    rows_a = [{"end_to_end_seconds": 2.0}]
    rows_b = [{"end_to_end_seconds": 1.0}]
    for dataset in ("bird", "insight", "ddr"):
        assert _latency_metric(dataset, rows_a, rows_b) == ("end_to_end_seconds", False)
        assert _latency_metric(dataset, [{}], [{}]) == ("request_seconds", False)


def test_bird_ves_ratio_always_converts_to_percent():
    assert _quality_components({"ex": True, "ves": 1.3815275041783786})["ves_percent"] == 138.15275041783786
    assert _quality_components({"ex": True, "ves": 0.99})["ves_percent"] == 99.0


def test_failed_case_cannot_be_reported_as_formal_speedup(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    _run(run_a, rows=[_row("bird-1-db", seconds=10, status="failed", ex=False)])
    _run(run_b, rows=[_row("bird-1-db", seconds=1)])

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert report["speedup_of_a_over_b"]["p50_ratio"] is None
    assert any("status:failed" in reason for reason in report["formal_rejection_reasons"])


def test_data_hash_mismatch_rejects_formal_speedup(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    rows = [_row("bird-1-db", seconds=10)]
    _run(run_a, rows=rows, hashes={"input": "a"})
    _run(run_b, rows=[_row("bird-1-db", seconds=1)], hashes={"input": "b"})

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert "data-hash-mismatch" in report["formal_rejection_reasons"]


def test_worker_cache_and_preparation_mismatch_rejects_formal_speedup(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    rows = [_row("bird-1-db", seconds=10)]
    _run(run_a, rows=rows)
    _run(run_b, rows=[_row("bird-1-db", seconds=1)])
    manifest = json.loads((run_b / "manifest.json").read_text())
    manifest["workers"] = 2
    manifest["cache_mode"] = "resume"
    manifest["prepared_before_timing"] = False
    (run_b / "manifest.json").write_text(json.dumps(manifest))

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert "workers-mismatch" in report["formal_rejection_reasons"]
    assert "b:not-fresh" in report["formal_rejection_reasons"]
    assert "b:not-prepared-before-timing" in report["formal_rejection_reasons"]


def test_planned_case_omission_and_missing_side_metric_rejects(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    _run(run_a, rows=[_row("bird-1-db", seconds=10), _row("bird-2-db", seconds=11)])
    _run(run_b, rows=[_row("bird-1-db", seconds=1, **{"ves": None}),
                      _row("bird-2-db", seconds=1)])
    (run_a / "cases" / "bird-2-db" / "result.json").unlink()

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert "a:planned-cases-missing-or-unexpected" in report["formal_rejection_reasons"]
    assert any("missing-quality-component:ves_percent" in reason
               for reason in report["formal_rejection_reasons"])


def test_product_hash_difference_is_provenance_only(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    rows = [_row("bird-1-db", seconds=10)]
    _run(run_a, rows=rows)
    _run(run_b, rows=[_row("bird-1-db", seconds=1)])
    for path, value in ((run_a / "manifest.json", "old-product"),
                        (run_b / "manifest.json", "new-product")):
        manifest = json.loads(path.read_text())
        manifest["product_hash"] = value
        path.write_text(json.dumps(manifest))

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "eligible"


def test_l4_pair_is_not_final_acceptance_when_scope_is_incomplete(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    _run(run_a, rows=[_row("bird-1-db", seconds=10)], level="L4")
    _run(run_b, rows=[_row("bird-1-db", seconds=1)], level="L4")

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "eligible"
    assert report["acceptance_eligibility"] == "rejected"
    assert "scope-incomplete-final" in report["acceptance_rejection_reasons"]
    assert "missing-end-to-end-timing" in report["acceptance_rejection_reasons"]


def test_final_scope_rejects_nonfinite_end_to_end_timing(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    _run(run_a, rows=[_row("bird-1-db", seconds=10,
                            end_to_end_seconds=float("nan"))], level="full")
    _run(run_b, rows=[_row("bird-1-db", seconds=1,
                            end_to_end_seconds=float("nan"))], level="full")

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert any("invalid-end_to_end_seconds" in reason
               for reason in report["formal_rejection_reasons"])


def test_insight_one_sided_end_to_end_timing_is_rejected(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    rows_a = [_row("bird-1-db", seconds=10)]
    rows_b = [_row("bird-1-db", seconds=1)]
    _run(run_a, rows=rows_a)
    _run(run_b, rows=rows_b)
    for path in (run_a / "manifest.json", run_b / "manifest.json"):
        manifest = json.loads(path.read_text())
        manifest["dataset"] = "insight"
        manifest["comparison_contract"]["scorer"] = "insightbench.g_eval.v1"
        manifest["comparison_contract"]["judge_model"] = "deepseek-flash"
        path.write_text(json.dumps(manifest))
    row_path = run_a / "cases" / "bird-1-db" / "result.json"
    row = json.loads(row_path.read_text())
    row["score_insights"] = 0.5
    row["score_summary"] = 0.5
    row["end_to_end_seconds"] = 20.0
    row_path.write_text(json.dumps(row))
    for root in (run_b,):
        row_path = root / "cases" / "bird-1-db" / "result.json"
        row = json.loads(row_path.read_text())
        row["score_insights"] = 0.5
        row["score_summary"] = 0.5
        row_path.write_text(json.dumps(row))

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert "one-sided-end-to-end-timing" in report["formal_rejection_reasons"]


def test_returned_non_flash_model_rejects_formal_pair(tmp_path):
    run_a = tmp_path / "a"
    run_b = tmp_path / "b"
    _run(run_a, rows=[_row("bird-1-db", seconds=10)])
    _run(run_b, rows=[_row("bird-1-db", seconds=1)])
    for root in (run_a, run_b):
        row_path = root / "cases" / "bird-1-db" / "result.json"
        row = json.loads(row_path.read_text())
        returned = "deepseek-chat" if root == run_b else "deepseek-flash"
        row["runtime"] = {"model_trace": [{"response": {"model": returned}}]}
        row["model_returned"] = [returned]
        row_path.write_text(json.dumps(row))

    report = compare_runs(run_a, run_b)

    assert report["formal_eligibility"] == "rejected"
    assert any("returned-model-mismatch" in reason
               for reason in report["formal_rejection_reasons"])


def test_insight_trace_model_call_requires_returned_model():
    from benchmarks.runner.compare import _model_identity_error

    row = {
        "model_returned": [],
        "trace": [{
            "stage": "summary",
            "summary_runtime": {
                "model_trace": [{"response": {"model": "deepseek-flash"}}],
                "events": [{"event_type": "model_call", "payload": {}}],
                "models_returned": [],
            },
        }],
    }
    # The event is only a start marker. The per-call trace response carries
    # the verified provider identity, so an empty aggregate list cannot mask
    # or invalidate that response.
    assert _model_identity_error(row, "deepseek-flash") is None
    row["model_returned"] = ["deepseek-flash"]
    assert _model_identity_error(row, "deepseek-flash") is None


def test_nested_runtime_identity_cannot_be_masked_by_row_summary():
    from benchmarks.runner.compare import _model_identity_error

    row = {
        "model_returned": ["deepseek-flash"],
        "trace": [{
            "stage": "summary",
            "summary_runtime": {
                "model_trace": [{"response": {"model": "deepseek-chat"}}],
                "events": [{"event_type": "model_call",
                             "payload": {"model": "deepseek-chat"}}],
                "models_returned": ["deepseek-chat"],
            },
        }],
    }
    error = _model_identity_error(row, "deepseek-flash")
    assert error is not None and "returned-model-mismatch" in error


def test_missing_nested_response_identity_cannot_be_masked_by_row_summary():
    from benchmarks.runner.compare import _model_identity_error

    row = {
        "model_returned": ["deepseek-flash"],
        "trace": [{
            "stage": "summary",
            "summary_runtime": {
                "model_trace": [{"response": {}}],
                "models_returned": ["deepseek-flash"],
            },
        }],
    }
    error = _model_identity_error(row, "deepseek-flash")
    assert error is not None and "missing-returned-model" in error


def test_insight_deterministic_trace_without_calls_passes_identity_check():
    from benchmarks.runner.compare import _model_identity_error

    row = {
        "model_returned": [],
        "trace": [{
            "stage": "root",
            "runtime": {"model_trace": [], "events": [
                {"event_type": "fast_path_used", "payload": {}}
            ], "models_returned": []},
        }],
    }
    assert _model_identity_error(row, "deepseek-flash") is None
