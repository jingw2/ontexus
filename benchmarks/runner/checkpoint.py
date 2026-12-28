"""Per-case checkpoint store with resume semantics.

A cached case result is reused only when it is complete/scored *and* its
config fingerprint matches the current run. Reused rows are marked
``resumed=true`` so latency aggregation can exclude cache hits. Only
infrastructure failures (status ``failed``) are re-run; a scored-wrong answer
is never retried to chase a better score.
"""
from __future__ import annotations

import json
import math
import threading
from pathlib import Path
from typing import Any

from .common import atomic_json

COMPLETE_STATUSES = {"complete", "scored"}


class CaseStore:
    def __init__(self, run_dir: Path, fingerprint: str, *, reuse: bool = True) -> None:
        self.run_dir = Path(run_dir)
        self.fingerprint = fingerprint
        self.reuse = reuse
        self._lock = threading.Lock()

    def case_dir(self, case_id: str) -> Path:
        return self.run_dir / "cases" / case_id

    def result_path(self, case_id: str) -> Path:
        return self.case_dir(case_id) / "result.json"

    def reusable(self, case_id: str) -> dict[str, Any] | None:
        """Return the cached case result when it is a quality result for this config."""
        if not self.reuse:
            return None
        path = self.result_path(case_id)
        if not path.is_file():
            return None
        try:
            cached = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if cached.get("status") not in COMPLETE_STATUSES:
            return None
        if cached.get("error") or cached.get("score_error") or cached.get("extract_error") \
                or cached.get("evaluation_error"):
            return None
        evaluation = cached.get("evaluation") or {}
        if isinstance(evaluation, dict) and (
                evaluation.get("error") or evaluation.get("judge_failures")):
            return None
        runtime = cached.get("runtime") or {}
        if isinstance(runtime, dict) and runtime.get("failed"):
            return None
        if cached.get("request_seconds") is not None:
            try:
                request_seconds = float(cached["request_seconds"])
            except (TypeError, ValueError):
                return None
            if not math.isfinite(request_seconds) or request_seconds <= 0:
                return None
        if cached.get("scoring_seconds") is not None:
            try:
                scoring_seconds = float(cached["scoring_seconds"])
            except (TypeError, ValueError):
                return None
            if not math.isfinite(scoring_seconds) or scoring_seconds < 0:
                return None
        # A resumed row is provenance, not a fresh result.  Do not allow a
        # copied/exported cache row to become the source of another resume.
        if cached.get("resumed"):
            return None
        if cached.get("config_fingerprint") != self.fingerprint:
            return None
        return cached

    def save(self, case_id: str, result: dict[str, Any]) -> None:
        result = dict(result)
        # Always stamp the active fingerprint; a result object can originate
        # from a worker or an older checkpoint and must not carry its old key.
        result["config_fingerprint"] = self.fingerprint
        with self._lock:
            atomic_json(self.result_path(case_id), result)

    def load(self, case_id: str) -> dict[str, Any] | None:
        path = self.result_path(case_id)
        if not path.is_file():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def scan(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cases = self.run_dir / "cases"
        if not cases.is_dir():
            return rows
        for path in sorted(cases.glob("*/result.json")):
            try:
                rows.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return rows
