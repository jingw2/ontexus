"""Offline acceptance gate checks for frozen suite evidence."""
from __future__ import annotations

import json

import pytest

from benchmarks import acceptance


def _suite(tmp_path):
    floors = {
        "bird": {"exact_match_percent": 72.4},
        "insight": {"insight_percent": 54.2, "summary_percent": 42.2},
        "ddr": {"trajectory_percent": 89.5, "message_percent": 31.526984},
    }
    required = {
        "bird": {"exact_match_percent": 90.0, "ves_percent": 90.0},
        "insight": {"insight_percent": 90.0, "summary_percent": 90.0},
        "ddr": {"trajectory_percent": 95.0, "message_percent": 80.0},
    }
    pairs = {}
    quality_reference = {}
    for dataset in ("bird", "insight", "ddr"):
        entries = []
        quality_entries = []
        for round_index in range(3):
            base = tmp_path / f"{dataset}-{round_index}-base"
            cand = tmp_path / f"{dataset}-{round_index}-cand"
            quality = tmp_path / f"{dataset}-{round_index}-quality"
            for path, product in ((base, "base-product"),
                                  (cand, "cand-product"),
                                  (quality, "quality-product")):
                path.mkdir()
                (path / "manifest.json").write_text(json.dumps({
                    "dataset": dataset,
                    "product_hash": product,
                    "runner_hash": "runner",
                    "model": "deepseek-flash",
                    "cache_mode": "fresh",
                    "prepared_before_timing": True,
                    "benchmark_switches": {"ONTEXUS_BENCH_MODEL": "deepseek-flash"},
                }), encoding="utf-8")
            entries.append({"baseline": str(base), "candidate": str(cand)})
            quality_entries.append(str(quality))
        pairs[dataset] = entries
        quality_reference[dataset] = quality_entries

    scope_counts = {
        "bird": (498, 500),
        "insight": (100, 100),
        "ddr": (100, 100),
    }

    def comparator(baseline, candidate):
        dataset = baseline.name.split("-")[0]
        unique_count, weighted_count = scope_counts[dataset]
        scope = {"unique_count": unique_count, "weighted_count": weighted_count}
        return {
            "formal_eligibility": "eligible",
            "scope_eligibility": "eligible",
            "latency_metric": "end_to_end_seconds",
            "quality_components_a": dict(required[dataset]),
            "quality_components_b": dict(required[dataset]),
            "formal_speedup_of_a_over_b": {"p50_ratio": 100.0, "p95_ratio": 100.0},
            "planned_scope_a": scope,
            "planned_scope_b": scope,
        }

    return {"historical_floors": floors, "pairs": pairs,
            "quality_reference": quality_reference}, comparator


def test_acceptance_requires_frozen_switches_across_suite(tmp_path, monkeypatch):
    spec, comparator = _suite(tmp_path)
    monkeypatch.setattr(acceptance, "_ddr_denominators", lambda path: {})
    passed = acceptance.evaluate_suite(spec, comparator=comparator)
    assert passed["passed"] is True

    changed = tmp_path / "bird-0-cand" / "manifest.json"
    manifest = json.loads(changed.read_text(encoding="utf-8"))
    manifest["benchmark_switches"]["ONTEXUS_BENCH_SQL_PLAN"] = "1"
    changed.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(acceptance.GateError, match="benchmark switches"):
        acceptance.evaluate_suite(spec, comparator=comparator)


def test_acceptance_rejects_byte_identical_copied_rounds(tmp_path, monkeypatch):
    spec, comparator = _suite(tmp_path)
    monkeypatch.setattr(acceptance, "_ddr_denominators", lambda path: {})
    first = tmp_path / "bird-0-base"
    second = tmp_path / "bird-1-base"
    for path in (first, second):
        (path / "cases" / "bird-1-db").mkdir(parents=True, exist_ok=True)
        (path / "split.json").write_text(
            json.dumps({"dataset": "bird", "level": "full", "ids": ["bird-1-db"],
                        "weights": {"bird-1-db": 1}}), encoding="utf-8"
        )
        (path / "cases" / "bird-1-db" / "result.json").write_text(
            json.dumps({"case_id": "bird-1-db", "status": "complete"}),
            encoding="utf-8",
        )
    # Make the two baseline manifests byte-identical as a copied run would be.
    manifest = (first / "manifest.json").read_bytes()
    (second / "manifest.json").write_bytes(manifest)
    with pytest.raises(acceptance.GateError, match="duplicate run evidence"):
        acceptance.evaluate_suite(spec, comparator=comparator)


def test_acceptance_rejects_floor_below_frozen_contract(tmp_path):
    spec, _ = _suite(tmp_path)
    spec["historical_floors"]["ddr"]["message_percent"] = 31.5
    with pytest.raises(acceptance.GateError, match="below frozen minimum"):
        acceptance._validate_floor_declaration(spec)


def test_acceptance_quality_reference_is_not_a_speed_baseline(tmp_path, monkeypatch):
    spec, comparator = _suite(tmp_path)
    monkeypatch.setattr(acceptance, "_ddr_denominators", lambda path: {})
    # A fresh Q measurement may use the same product build as F. The evidence
    # paths remain distinct, so product identity alone must not reject it.
    for path in tmp_path.glob("*-quality/manifest.json"):
        manifest = json.loads(path.read_text())
        manifest["product_hash"] = "cand-product"
        path.write_text(json.dumps(manifest))

    def quality_comparator(baseline, candidate):
        report = comparator(baseline, candidate)
        if baseline.name.endswith("-quality"):
            report["formal_speedup_of_a_over_b"] = {"p50_ratio": 1.0, "p95_ratio": 1.0}
        return report

    result = acceptance.evaluate_suite(spec, comparator=quality_comparator)
    assert result["passed"] is True


def test_acceptance_rejects_candidate_quality_regression_against_reference(tmp_path,
                                                                            monkeypatch):
    spec, comparator = _suite(tmp_path)
    monkeypatch.setattr(acceptance, "_ddr_denominators", lambda path: {})

    def quality_comparator(baseline, candidate):
        report = comparator(baseline, candidate)
        if baseline.name == "bird-0-quality":
            report["quality_components_a"]["exact_match_percent"] = 95.0
            report["quality_components_b"]["exact_match_percent"] = 90.0
        return report

    with pytest.raises(acceptance.GateError, match="frozen quality reference"):
        acceptance.evaluate_suite(spec, comparator=quality_comparator)


def test_acceptance_rejects_candidate_side_ves_regression(tmp_path, monkeypatch):
    spec, comparator = _suite(tmp_path)
    monkeypatch.setattr(acceptance, "_ddr_denominators", lambda path: {})

    def side_regression_comparator(baseline, candidate):
        report = comparator(baseline, candidate)
        if baseline.name == "bird-0-base":
            report["quality_components_b"]["ves_percent"] = 80.0
        return report

    with pytest.raises(acceptance.GateError, match="regresses ves_percent"):
        acceptance.evaluate_suite(spec, comparator=side_regression_comparator)
