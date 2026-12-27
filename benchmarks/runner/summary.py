"""Aggregate latency statistics that exclude resumed (cached) rows."""
from __future__ import annotations

import statistics
import math
from typing import Any


def latency_stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
    fresh = [row for row in rows if not row.get("resumed")]

    def formally_eligible(row: dict[str, Any]) -> bool:
        if row.get("status") not in {"complete", "scored"}:
            return False
        if row.get("score_error") or row.get("extract_error") or row.get("evaluation_error"):
            return False
        if row.get("error"):
            return False
        evaluation = row.get("evaluation") or {}
        if evaluation.get("error") or evaluation.get("judge_failures"):
            return False
        runtime = row.get("runtime") or {}
        if isinstance(runtime, dict) and runtime.get("failed"):
            return False
        try:
            request_seconds = float(row.get("request_seconds"))
        except (TypeError, ValueError):
            return False
        if not math.isfinite(request_seconds) or request_seconds <= 0:
            return False
        if row.get("scoring_seconds") is not None:
            try:
                scoring_seconds = float(row.get("scoring_seconds"))
            except (TypeError, ValueError):
                return False
            if not math.isfinite(scoring_seconds) or scoring_seconds < 0:
                return False
        return True

    formal_fresh = [row for row in fresh if formally_eligible(row)]
    request = [float(row["request_seconds"]) for row in formal_fresh]
    scoring = [float(row["scoring_seconds"]) for row in formal_fresh
               if row.get("scoring_seconds") is not None]

    def valid_positive(row: dict[str, Any], field: str) -> bool:
        try:
            value = float(row.get(field))
        except (TypeError, ValueError):
            return False
        return math.isfinite(value) and value > 0

    def valid_nonnegative(row: dict[str, Any], field: str) -> bool:
        try:
            value = float(row.get(field))
        except (TypeError, ValueError):
            return False
        return math.isfinite(value) and value >= 0

    formal_end_to_end_rows = [row for row in formal_fresh
                              if valid_positive(row, "end_to_end_seconds")]
    end_to_end = [float(row["end_to_end_seconds"]) for row in formal_end_to_end_rows]
    diagnostic_end_to_end = [float(row["end_to_end_seconds"]) for row in fresh
                             if valid_positive(row, "end_to_end_seconds")]
    diagnostic_queue = [float(row["queue_seconds"]) for row in fresh
                        if valid_nonnegative(row, "queue_seconds")]
    # New runs provide end-to-end timing for every formal case.  Legacy rows
    # can still be summarized by request_seconds without silently mixing the
    # two metrics in one headline.
    use_end_to_end = bool(formal_fresh) and len(formal_end_to_end_rows) == len(formal_fresh)

    def valid_request(row: dict[str, Any]) -> bool:
        try:
            value = float(row.get("request_seconds"))
        except (TypeError, ValueError):
            return False
        return math.isfinite(value) and value > 0

    def valid_scoring(row: dict[str, Any]) -> bool:
        if row.get("scoring_seconds") is None:
            return False
        try:
            value = float(row.get("scoring_seconds"))
        except (TypeError, ValueError):
            return False
        return math.isfinite(value) and value >= 0

    diagnostic_request = [float(row["request_seconds"]) for row in fresh if valid_request(row)]
    diagnostic_scoring = [float(row["scoring_seconds"]) for row in fresh if valid_scoring(row)]

    def percentile(ordered: list[float], q: float) -> float:
        if len(ordered) == 1:
            return ordered[0]
        position = (len(ordered) - 1) * q
        low = int(position)
        high = min(low + 1, len(ordered) - 1)
        fraction = position - low
        return ordered[low] + (ordered[high] - ordered[low]) * fraction

    def summarize(values: list[float]) -> dict[str, Any]:
        if not values:
            return {"count": 0, "mean": None, "median": None, "total": None,
                    "p50": None, "p95": None, "p99": None}
        ordered = sorted(values)
        return {
            "count": len(values),
            "mean": round(statistics.fmean(values), 4),
            "median": round(statistics.median(values), 4),
            "p50": round(percentile(ordered, 0.50), 4),
            "p95": round(percentile(ordered, 0.95), 4),
            "p99": round(percentile(ordered, 0.99), 4),
            "total": round(sum(values), 4),
        }

    return {
        "fresh_count": len(fresh),
        "resumed_count": len(rows) - len(fresh),
        "formal_eligible_count": len(formal_fresh),
        "formal_excluded_count": len(fresh) - len(formal_fresh),
        "latency_metric": "end_to_end_seconds" if use_end_to_end else "request_seconds",
        "request_seconds": summarize(request),
        "end_to_end_seconds": summarize(end_to_end),
        "service_seconds": summarize(end_to_end if use_end_to_end else request),
        "scoring_seconds": summarize(scoring),
        "queue_seconds": summarize(diagnostic_queue),
        "diagnostic_request_seconds": summarize(diagnostic_request),
        "diagnostic_end_to_end_seconds": summarize(diagnostic_end_to_end),
        "diagnostic_scoring_seconds": summarize(diagnostic_scoring),
    }


def build_summary(*, manifest: dict[str, Any], metrics: dict[str, Any], rows: list[dict[str, Any]],
                  wall_seconds: float, updated_at: float,
                  cold_start: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "configuration": manifest,
        "metrics": metrics,
        "latency": latency_stats(rows),
        "cold_start": cold_start,
        "wall_seconds": round(wall_seconds, 3),
        "updated_at": updated_at,
    }
