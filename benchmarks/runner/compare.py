"""Compare two benchmark runs with explicit formal-eligibility checks."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any


COMPLETE_STATUSES = {"complete", "scored"}
FINAL_SCOPE_LEVELS = {"L4", "full", "full100", "full500"}


def _expected_quality_components(dataset: str | None) -> set[str]:
    return {
        "bird": {"exact_match_percent", "ves_percent"},
        "insight": {"insight_percent", "summary_percent"},
        "ddr": {"trajectory_percent", "message_percent"},
    }.get(str(dataset or "").casefold(), set())


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def _read_case_rows(run_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in sorted((run_dir / "cases").glob("*/result.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            rows.append(data)
    return rows


def load_cases(run_dir: Path, *, include_resumed: bool = False) -> dict[str, dict[str, Any]]:
    """Load one row per case, excluding cache hits by default."""
    rows: dict[str, dict[str, Any]] = {}
    for data in _read_case_rows(run_dir):
        if data.get("resumed") and not include_resumed:
            continue
        case_id = str(data.get("case_id") or "")
        if case_id:
            rows[case_id] = data
    return rows


def _manifest(run_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _comparable_switches(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    # This points at a per-run scratch directory and has no effect on the
    # measured service. Other switches remain strict pair requirements.
    return {str(key): item for key, item in value.items()
            if str(key) != "ONTEXUS_BENCH_WORKDIR"}


def _latency_metric(dataset: Any, rows_a: list[dict[str, Any]],
                    rows_b: list[dict[str, Any]]) -> tuple[str, bool]:
    has_a = any(row.get("end_to_end_seconds") is not None for row in rows_a)
    has_b = any(row.get("end_to_end_seconds") is not None for row in rows_b)
    if has_a and has_b:
        return "end_to_end_seconds", False
    return "request_seconds", has_a != has_b


def _planned_scope(run_dir: Path, manifest: dict[str, Any]) -> dict[str, Any] | None:
    """Read the immutable planned population for a run.

    The split file is the source of truth for an old run.  New runs duplicate
    it in ``planned_scope`` so a copied manifest remains auditable on its own.
    A missing or malformed scope is never silently inferred from completed
    result rows because that would turn an omitted case into a valid run.
    """
    data: dict[str, Any] | None = None
    try:
        value = json.loads((run_dir / "split.json").read_text(encoding="utf-8"))
        if isinstance(value, dict):
            data = value
    except (OSError, ValueError):
        data = None
    embedded = manifest.get("planned_scope")
    if data is None and isinstance(embedded, dict):
        data = embedded
    if not isinstance(data, dict):
        return None
    raw_ids = data.get("ids")
    raw_weights = data.get("weights")
    if not isinstance(raw_ids, list) or not isinstance(raw_weights, dict):
        return None
    ids = [str(value) for value in raw_ids if str(value)]
    if len(ids) != len(raw_ids) or len(set(ids)) != len(ids):
        return None
    try:
        weights = {str(key): int(value) for key, value in raw_weights.items()}
    except (TypeError, ValueError):
        return None
    if set(weights) != set(ids) or any(value <= 0 for value in weights.values()):
        return None
    level = data.get("evaluation_level", data.get("level"))
    if not isinstance(level, str) or not level:
        return None
    raw_declared_ids = data.get("declared_ids", ids)
    if not isinstance(raw_declared_ids, list):
        return None
    declared_ids = [str(value) for value in raw_declared_ids]
    try:
        declared_count = int(data.get("declared_count", len(declared_ids)))
    except (TypeError, ValueError):
        return None
    if declared_count != len(declared_ids) or not declared_ids:
        return None
    try:
        unique_count = int(data.get("unique_count", len(ids)))
        weighted_count = int(data.get("weighted_count", sum(weights.values())))
        latency_case_count = int(data.get("latency_case_count", len(ids)))
    except (TypeError, ValueError):
        return None
    if (unique_count != len(ids) or weighted_count != sum(weights.values())
            or latency_case_count != len(ids)):
        return None
    return {
        "dataset": str(data.get("dataset") or manifest.get("dataset") or ""),
        "level": level,
        "ids": ids,
        "declared_ids": declared_ids,
        "declared_count": declared_count,
        "weights": weights,
        "unique_count": unique_count,
        "weighted_count": weighted_count,
        "latency_case_count": latency_case_count,
    }


def _as_percent(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    # Insight scores are normally normalized to [0, 1], while a few summaries
    # are already percentages. The public comparison contract is 0..100.
    return number * 100.0 if -1.0 <= number <= 1.0 else number


def _ratio_as_percent(value: Any) -> float | None:
    """Convert a scorer ratio to the public percentage scale.

    BIRD VES is a ratio and may be greater than one.  It must therefore not
    use the bounded heuristic in ``_as_percent``.  A VES of 1.38 is 138%,
    while a VES of 0.99 is 99%.
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number * 100.0


def _ratio_percent(cell: Any) -> float | None:
    if not isinstance(cell, dict):
        return None
    total = int(cell.get("total_questions") or 0)
    if total <= 0:
        return None
    correct = cell.get("correct")
    if correct is None:
        correct = cell.get("total_correct")
    try:
        return 100.0 * float(correct or 0) / total
    except (TypeError, ValueError):
        return None


def _quality_components(row: dict[str, Any]) -> dict[str, float]:
    """Return all available quality dimensions on a common percentage scale."""
    if row.get("ex") is not None:
        components: dict[str, float] = {"exact_match_percent": 100.0 if row.get("ex") else 0.0}
        ves = _ratio_as_percent(row.get("ves"))
        if ves is not None:
            components["ves_percent"] = ves
        return components
    if row.get("score_insights") is not None:
        components = {}
        insights = _as_percent(row.get("score_insights"))
        summary = _as_percent(row.get("score_summary"))
        if insights is not None:
            components["insight_percent"] = insights
        if summary is not None:
            components["summary_percent"] = summary
        return components

    evaluation = row.get("evaluation") or {}
    entity = evaluation.get("entity_result") or {}
    summary = entity.get("summary") or {}
    trajectory = _ratio_percent(summary.get("chat_wise_context"))
    message = _ratio_percent(summary.get("message_wise_context"))
    components = {}
    if trajectory is not None:
        components["trajectory_percent"] = trajectory
    if message is not None:
        components["message_percent"] = message
    return components


def _correct(row: dict[str, Any]) -> float:
    """Backward-compatible primary quality accessor, expressed as percent."""
    components = _quality_components(row)
    for name in ("exact_match_percent", "insight_percent", "trajectory_percent"):
        if name in components:
            return components[name]
    return 0.0


def _weight(row: dict[str, Any]) -> int:
    try:
        return max(1, int(row.get("weight") or 1))
    except (TypeError, ValueError):
        return 1


def _row_weight(row: dict[str, Any]) -> int | None:
    """Return a case's declared weight without normalizing bad input."""
    if "weight" not in row:
        return 1
    try:
        value = int(row["weight"])
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _runtime_results(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every per-stage runtime record carried by one case row.

    BIRD and DDR store a single ``runtime`` object. Insight records one runtime
    per protocol stage under ``trace``, including the Flash summary runtime;
    all of them must contribute to model-call and identity checks.
    """
    results: list[dict[str, Any]] = []
    runtime = row.get("runtime")
    if isinstance(runtime, dict):
        results.append(runtime)
    trace = row.get("trace")
    if isinstance(trace, list):
        for entry in trace:
            if not isinstance(entry, dict):
                continue
            for key in ("runtime", "analysis_runtime", "interpretation_runtime",
                        "summary_runtime"):
                value = entry.get(key)
                if isinstance(value, dict):
                    results.append(value)
    return results


def _model_identity_error(row: dict[str, Any], expected_model: Any) -> str | None:
    """Validate returned model identity when a row actually called a model.

    A deterministic, fully audited fast path can legitimately have no model
    calls and an empty ``model_returned`` list. When calls exist, an absent or
    non-matching returned model would make a Flash comparison unverifiable.
    """
    runtimes = _runtime_results(row)
    expected = str(expected_model or "").strip().casefold()
    observed: list[str] = []
    called = False
    for runtime_index, runtime in enumerate(runtimes):
        traces = runtime.get("model_trace")
        if isinstance(traces, list) and traces:
            called = True
            for trace_index, trace in enumerate(traces):
                response = trace.get("response") if isinstance(trace, dict) else None
                model = response.get("model") if isinstance(response, dict) else None
                if not isinstance(model, str) or not model.strip():
                    return f"missing-returned-model:runtime-{runtime_index}:trace-{trace_index}"
                observed.append(model.strip())
        events = runtime.get("events") or []
        if isinstance(events, list):
            for event_index, event in enumerate(events):
                if not isinstance(event, dict) or event.get("event_type") != "model_call":
                    continue
                called = True
                payload = event.get("payload")
                model = payload.get("model") if isinstance(payload, dict) else None
                if not isinstance(model, str) or not model.strip():
                    # ``model_call`` is a start marker in the normal runtime
                    # transcript. Its response identity is recorded in the
                    # matching model_trace entry above.
                    if traces:
                        continue
                    return f"missing-returned-model:runtime-{runtime_index}:event-{event_index}"
                observed.append(model.strip())
        # ``models_returned`` is a runtime-level audit summary. It cannot
        # replace the per-call identities above, but any value it contains is
        # still evidence that must agree with the requested model.
        returned = runtime.get("models_returned")
        if returned is not None:
            if not isinstance(returned, (list, tuple, set)):
                returned = [returned]
            for model in returned:
                if not isinstance(model, str) or not model.strip():
                    return f"missing-returned-model:runtime-{runtime_index}"
                observed.append(model.strip())
    # The row-level summary is checked as an additional audit source. It is
    # never allowed to mask a missing or mismatching nested call identity.
    returned = row.get("model_returned")
    if returned is not None:
        if not isinstance(returned, (list, tuple, set)):
            returned = [returned]
        for model in returned:
            if not isinstance(model, str) or not model.strip():
                return "missing-returned-model"
            observed.append(model.strip())
    if called and not observed:
        return "missing-returned-model"
    if expected and any(name.casefold() != expected for name in observed):
        return "returned-model-mismatch:" + ",".join(sorted(set(observed)))
    return None


def _row_invalid(row: dict[str, Any], expected_fingerprint: str | None,
                 expected_components: set[str] | None = None,
                 timing_field: str = "request_seconds",
                 expected_model: Any = None) -> str | None:
    status = str(row.get("status") or "missing")
    if row.get("resumed"):
        return "cached/resumed"
    if status not in COMPLETE_STATUSES:
        return f"status:{status}"
    if row.get("error"):
        return "row-error"
    model_error = _model_identity_error(row, expected_model)
    if model_error:
        return model_error
    if expected_fingerprint is None:
        return "missing-run-fingerprint"
    if row.get("config_fingerprint") != expected_fingerprint:
        return "config-fingerprint-mismatch"
    if row.get("score_error") or row.get("extract_error") or row.get("evaluation_error"):
        return "partial/score-error"
    evaluation = row.get("evaluation") or {}
    runtime = row.get("runtime") or {}
    if isinstance(runtime, dict) and runtime.get("failed"):
        return "runtime-error"
    if evaluation.get("error") or evaluation.get("judge_failures"):
        return "partial/judge-error"
    request_seconds = row.get("request_seconds")
    if request_seconds is None:
        return "missing-request-timing"
    try:
        request_seconds = float(request_seconds)
    except (TypeError, ValueError):
        return "invalid-request-timing"
    if not math.isfinite(request_seconds) or request_seconds <= 0:
        return "invalid-request-timing"
    if row.get("scoring_seconds") is not None:
        try:
            scoring_seconds = float(row["scoring_seconds"])
        except (TypeError, ValueError):
            return "invalid-scoring-timing"
        if not math.isfinite(scoring_seconds) or scoring_seconds < 0:
            return "invalid-scoring-timing"
    if timing_field != "request_seconds":
        value = row.get(timing_field)
        if value is None:
            return f"missing-{timing_field}"
        try:
            value = float(value)
        except (TypeError, ValueError):
            return f"invalid-{timing_field}"
        if not math.isfinite(value) or value <= 0:
            return f"invalid-{timing_field}"
    components = _quality_components(row)
    if not components:
        return "missing-quality"
    expected = expected_components or set()
    missing = sorted(expected - set(components))
    if missing:
        return "missing-quality-component:" + ",".join(missing)
    return None


def _mean_components(rows: list[dict[str, Any]]) -> dict[str, float]:
    totals: dict[str, float] = {}
    weights: dict[str, int] = {}
    for row in rows:
        row_weight = _weight(row)
        for name, value in _quality_components(row).items():
            totals[name] = totals.get(name, 0.0) + value * row_weight
            weights[name] = weights.get(name, 0) + row_weight
    return {name: totals[name] / weights[name] for name in sorted(totals) if weights.get(name)}


def _latency(rows: dict[str, dict[str, Any]], case_ids: list[str],
             field: str = "request_seconds") -> list[float]:
    # One request per unique case is intentional. BIRD's 500 source rows are
    # represented by 498 generated cases; duplicate source rows affect quality
    # weights, never the latency denominator.
    values: list[float] = []
    for case_id in case_ids:
        try:
            value = float(rows[case_id].get(field))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            values.append(value)
    return values


def _speedup(rows_a: dict[str, dict[str, Any]], rows_b: dict[str, dict[str, Any]],
             case_ids: list[str], field: str = "request_seconds") -> dict[str, float | None]:
    lat_a = _latency(rows_a, case_ids, field)
    lat_b = _latency(rows_b, case_ids, field)
    ratios: list[float] = []
    for cid in case_ids:
        try:
            value_a = float(rows_a[cid].get(field))
            value_b = float(rows_b[cid].get(field))
        except (TypeError, ValueError):
            continue
        if (math.isfinite(value_a) and math.isfinite(value_b)
                and value_a > 0 and value_b > 0):
            ratios.append(value_a / value_b)
    p50_a, p50_b = percentile(lat_a, 0.5), percentile(lat_b, 0.5)
    p95_a, p95_b = percentile(lat_a, 0.95), percentile(lat_b, 0.95)
    return {
        "p50_ratio": p50_a / p50_b if p50_a is not None and p50_b else None,
        "p95_ratio": p95_a / p95_b if p95_a is not None and p95_b else None,
        "paired_median_ratio": statistics.median(ratios) if ratios else None,
    }


def compare_runs(run_a: Path, run_b: Path) -> dict[str, Any]:
    manifest_a, manifest_b = _manifest(run_a), _manifest(run_b)
    all_a, all_b = _read_case_rows(run_a), _read_case_rows(run_b)
    rows_a = load_cases(run_a)
    rows_b = load_cases(run_b)
    paired = sorted(set(rows_a) & set(rows_b))
    reasons: list[str] = []
    scope_a = _planned_scope(run_a, manifest_a)
    scope_b = _planned_scope(run_b, manifest_b)
    latency_metric, one_sided_end_to_end = _latency_metric(
        manifest_a.get("dataset") or manifest_b.get("dataset"), all_a, all_b)

    if not manifest_a or not manifest_b:
        reasons.append("missing-manifest")
    if manifest_a.get("dataset") != manifest_b.get("dataset"):
        reasons.append("dataset-mismatch")
    hashes_a, hashes_b = manifest_a.get("dataset_hashes"), manifest_b.get("dataset_hashes")
    if not hashes_a or not hashes_b or hashes_a != hashes_b:
        reasons.append("data-hash-mismatch")
    required_fields = ("model", "api_base", "max_rounds", "workers", "runner_hash",
                       "benchmark_switches", "comparison_contract", "product_hash")
    for key in required_fields:
        if key not in manifest_a or manifest_a.get(key) in (None, ""):
            reasons.append(f"missing-manifest-field-a:{key}")
        if key not in manifest_b or manifest_b.get(key) in (None, ""):
            reasons.append(f"missing-manifest-field-b:{key}")
        # Product hashes are provenance. They intentionally need not match
        # because the point of an A/B run is to compare two product builds.
        if key == "benchmark_switches":
            if _comparable_switches(manifest_a.get(key)) != _comparable_switches(manifest_b.get(key)):
                reasons.append(f"{key}-mismatch")
        elif key != "product_hash" and manifest_a.get(key) != manifest_b.get(key):
            reasons.append(f"{key}-mismatch")

    if one_sided_end_to_end:
        reasons.append("one-sided-end-to-end-timing")

    for side, manifest in (("a", manifest_a), ("b", manifest_b)):
        if manifest.get("prepared_before_timing") is not True:
            reasons.append(f"{side}:not-prepared-before-timing")
        if manifest.get("cache_mode") != "fresh":
            reasons.append(f"{side}:not-fresh")

    level_a = manifest_a.get("evaluation_level")
    level_b = manifest_b.get("evaluation_level")
    if level_a != level_b:
        reasons.append("evaluation-scope-mismatch")
    if scope_a is None:
        reasons.append("missing-planned-scope-a")
    if scope_b is None:
        reasons.append("missing-planned-scope-b")
    if scope_a is not None and scope_b is not None:
        if scope_a["dataset"] != manifest_a.get("dataset"):
            reasons.append("planned-dataset-mismatch-a")
        if scope_b["dataset"] != manifest_b.get("dataset"):
            reasons.append("planned-dataset-mismatch-b")
        if scope_a["dataset"] != scope_b["dataset"]:
            reasons.append("planned-dataset-mismatch")
        if scope_a["level"] != level_a or scope_b["level"] != level_b:
            reasons.append("planned-scope-level-mismatch")
        if sorted(scope_a["ids"]) != sorted(scope_b["ids"]):
            reasons.append("planned-case-set-mismatch")
        if sorted(scope_a["declared_ids"]) != sorted(scope_b["declared_ids"]):
            reasons.append("declared-case-set-mismatch")
        if scope_a["declared_count"] != scope_b["declared_count"]:
            reasons.append("declared-case-count-mismatch")
        if scope_a["weights"] != scope_b["weights"]:
            reasons.append("planned-weight-mismatch")
        count_names = {
            "unique_count": "unique", "weighted_count": "weighted",
            "latency_case_count": "latency_cases",
        }
        for name, manifest_name in count_names.items():
            if scope_a[name] != scope_b[name]:
                reasons.append(f"planned-{name}-mismatch")
            if manifest_a.get("evaluation_counts", {}).get(manifest_name) != scope_a[name]:
                reasons.append(f"a:{name}-manifest-mismatch")
            if manifest_b.get("evaluation_counts", {}).get(manifest_name) != scope_b[name]:
                reasons.append(f"b:{name}-manifest-mismatch")

    ids_a = [str(row.get("case_id") or "") for row in all_a]
    ids_b = [str(row.get("case_id") or "") for row in all_b]
    if len(set(ids_a)) != len(ids_a):
        reasons.append("duplicate-case-id-a")
    if len(set(ids_b)) != len(ids_b):
        reasons.append("duplicate-case-id-b")
    if any(row.get("resumed") for row in all_a):
        reasons.append("cached/resumed-a")
    if any(row.get("resumed") for row in all_b):
        reasons.append("cached/resumed-b")
    if scope_a is not None and set(ids_a) != set(scope_a["ids"]):
        reasons.append("a:planned-cases-missing-or-unexpected")
    if scope_b is not None and set(ids_b) != set(scope_b["ids"]):
        reasons.append("b:planned-cases-missing-or-unexpected")
    if len(rows_a) != len(rows_b) or set(rows_a) != set(rows_b):
        reasons.append("case-set-mismatch")

    fp_a = manifest_a.get("config_fingerprint")
    fp_b = manifest_b.get("config_fingerprint")
    expected_components = _expected_quality_components(manifest_a.get("dataset"))
    invalid_a = {cid: _row_invalid(row, fp_a, expected_components, latency_metric,
                                   manifest_a.get("model")) for cid, row in rows_a.items()}
    invalid_b = {cid: _row_invalid(row, fp_b, expected_components, latency_metric,
                                   manifest_b.get("model")) for cid, row in rows_b.items()}
    for cid, reason in invalid_a.items():
        if reason:
            reasons.append(f"a:{cid}:{reason}")
    for cid, reason in invalid_b.items():
        if reason:
            reasons.append(f"b:{cid}:{reason}")

    valid_pairs = [cid for cid in paired if not invalid_a.get(cid) and not invalid_b.get(cid)]
    for cid in paired:
        if _weight(rows_a[cid]) != _weight(rows_b[cid]):
            reasons.append(f"weight-mismatch:{cid}")
        if scope_a is not None and _row_weight(rows_a[cid]) != scope_a["weights"].get(cid):
            reasons.append(f"a:weight-not-planned:{cid}")
        if scope_b is not None and _row_weight(rows_b[cid]) != scope_b["weights"].get(cid):
            reasons.append(f"b:weight-not-planned:{cid}")
    if len(valid_pairs) != len(paired) or len(valid_pairs) != len(rows_a) or len(valid_pairs) != len(rows_b):
        reasons.append("incomplete-or-partial-cases")
    weighted_a = sum(_weight(rows_a[cid]) for cid in valid_pairs)
    weighted_b = sum(_weight(rows_b[cid]) for cid in valid_pairs)
    if weighted_a != weighted_b:
        reasons.append("weighted-case-count-mismatch")

    components_a = _mean_components([rows_a[cid] for cid in valid_pairs])
    components_b = _mean_components([rows_b[cid] for cid in valid_pairs])
    if set(components_a) != set(components_b):
        reasons.append("quality-component-mismatch")
    reasons = list(dict.fromkeys(reasons))
    formal = not reasons and bool(valid_pairs)
    diagnostic_ids = paired
    diagnostic_speed = _speedup(rows_a, rows_b, diagnostic_ids, latency_metric) if diagnostic_ids else {
        "p50_ratio": None, "p95_ratio": None, "paired_median_ratio": None}
    formal_speed = _speedup(rows_a, rows_b, valid_pairs, latency_metric) if formal else {
        "p50_ratio": None, "p95_ratio": None, "paired_median_ratio": None}
    latency_ids = valid_pairs if formal else diagnostic_ids
    lat_a = _latency(rows_a, latency_ids, latency_metric)
    lat_b = _latency(rows_b, latency_ids, latency_metric)
    quality_a = components_a.get("exact_match_percent",
                                 components_a.get("insight_percent",
                                                 components_a.get("trajectory_percent")))
    quality_b = components_b.get("exact_match_percent",
                                 components_b.get("insight_percent",
                                                 components_b.get("trajectory_percent")))
    scope_reasons: list[str] = []
    if level_a not in FINAL_SCOPE_LEVELS:
        scope_reasons.append("scope-not-final")
    if level_a in FINAL_SCOPE_LEVELS and latency_metric != "end_to_end_seconds":
        scope_reasons.append("missing-end-to-end-timing")
    expected_final_counts = {"bird": 500, "insight": 100, "ddr": 100}
    expected_final_unique = {"bird": 498, "insight": 100, "ddr": 100}
    expected_final = expected_final_counts.get(str(manifest_a.get("dataset") or "").casefold())
    if level_a in FINAL_SCOPE_LEVELS and scope_a is not None and expected_final is not None:
        dataset_key = str(manifest_a.get("dataset") or "").casefold()
        if (scope_a["unique_count"] != expected_final_unique[dataset_key]
                or scope_a["weighted_count"] != expected_final
                or scope_a["declared_count"] != expected_final):
            scope_reasons.append("scope-incomplete-final")
    scope_reasons = list(dict.fromkeys(scope_reasons))
    scope_eligible = formal and not scope_reasons

    target_reasons = list(reasons) + list(scope_reasons)
    dataset_name = str(manifest_a.get("dataset") or "").casefold()
    primary_name = {
        "bird": "exact_match_percent",
        "insight": "insight_percent",
        "ddr": "trajectory_percent",
    }.get(dataset_name)
    primary_threshold = {"bird": 75.0, "insight": 60.0, "ddr": 91.0}.get(dataset_name)
    if primary_name is not None and primary_threshold is not None:
        if quality_b is None or quality_b < primary_threshold:
            target_reasons.append(
                f"primary-below-target:{primary_name}<{primary_threshold:g}"
            )
    for name, baseline_value in components_a.items():
        candidate_value = components_b.get(name)
        if candidate_value is not None and candidate_value + 1e-12 < baseline_value:
            target_reasons.append(f"quality-regression:{name}")
    if formal:
        for name in ("p50_ratio", "p95_ratio"):
            speedup = formal_speed.get(name)
            if speedup is None or speedup < 100.0:
                target_reasons.append(f"speedup-below-target:{name}<100")
    target_reasons = list(dict.fromkeys(target_reasons))
    target_eligible = scope_eligible and not target_reasons
    # One pair can establish a dataset-level result only. The three-dataset
    # suite claim requires three separately eligible final-scope comparisons.
    acceptance = target_eligible
    return {
        "run_a": str(run_a), "run_b": str(run_b),
        "dataset": manifest_a.get("dataset") or manifest_b.get("dataset"),
        "evaluation_level": level_a,
        "latency_metric": latency_metric,
        "n_a": len(rows_a), "n_b": len(rows_b), "paired": len(paired),
        "planned_scope_a": scope_a, "planned_scope_b": scope_b,
        "latency_case_count": len(latency_ids),
        "quality_weighted_count": weighted_a if formal else 0,
        "latency_a": {"p50": percentile(lat_a, 0.5), "p95": percentile(lat_a, 0.95),
                      "median": statistics.median(lat_a) if lat_a else None},
        "latency_b": {"p50": percentile(lat_b, 0.5), "p95": percentile(lat_b, 0.95),
                      "median": statistics.median(lat_b) if lat_b else None},
        "speedup_of_a_over_b": formal_speed,
        "formal_speedup_of_a_over_b": formal_speed,
        "diagnostic_speedup_of_a_over_b": diagnostic_speed,
        "quality_a": quality_a,
        "quality_b": quality_b,
        "quality_components_a": components_a,
        "quality_components_b": components_b,
        "quality_component_delta_b_minus_a": {
            name: components_b[name] - components_a[name]
            for name in sorted(set(components_a) & set(components_b))
        },
        "quality_delta_b_minus_a": (quality_b - quality_a) if quality_a is not None and quality_b is not None else None,
        "formal_eligibility": "eligible" if formal else "rejected",
        "formal_rejection_reasons": reasons,
        "scope_eligibility": "eligible" if scope_eligible else "rejected",
        "scope_rejection_reasons": list(dict.fromkeys(reasons + scope_reasons)),
        "target_eligibility": "eligible" if target_eligible else "rejected",
        "target_rejection_reasons": target_reasons,
        "acceptance_eligibility": "eligible" if acceptance else "rejected",
        "acceptance_rejection_reasons": target_reasons,
        "suite_acceptance": "requires-three-dataset-pairs",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.runner.compare")
    parser.add_argument("run_a", type=Path)
    parser.add_argument("run_b", type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(compare_runs(args.run_a, args.run_b), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
