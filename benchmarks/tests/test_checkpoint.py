"""Checkpoint/resume semantics: quality-only reuse, latency exclusion."""
from __future__ import annotations

import json

from benchmarks.runner.checkpoint import CaseStore
from benchmarks.runner.summary import latency_stats


def test_reuse_complete_with_matching_fingerprint(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "complete", "request_seconds": 1.0})
    cached = store.reusable("a")
    assert cached is not None
    assert cached["status"] == "complete"


def test_no_reuse_on_fingerprint_change(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "complete", "request_seconds": 1.0})
    other = CaseStore(tmp_path, "fp-2")
    assert other.reusable("a") is None


def test_no_reuse_of_failed_case(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "failed", "error": "boom"})
    assert store.reusable("a") is None


def test_scored_wrong_is_reused_not_retried(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "scored", "ex": False})
    assert store.reusable("a") is not None


def test_atomic_save_leaves_no_tmp(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "complete"})
    assert not list(tmp_path.rglob("*.tmp"))
    assert json.loads(store.result_path("a").read_text())["case_id"] == "a"


def test_latency_stats_exclude_resumed(tmp_path):
    store = CaseStore(tmp_path, "fp-1")
    store.save("a", {"case_id": "a", "status": "complete", "request_seconds": 1.0, "scoring_seconds": 0.1, "resumed": False})
    store.save("b", {"case_id": "b", "status": "complete", "request_seconds": 9.0, "scoring_seconds": 0.9, "resumed": True})
    stats = latency_stats([
        {"resumed": False, "status": "complete", "request_seconds": 1.0, "scoring_seconds": 0.1},
        {"resumed": True, "status": "complete", "request_seconds": 9.0, "scoring_seconds": 0.9},
    ])
    assert stats["fresh_count"] == 1
    assert stats["resumed_count"] == 1
    assert stats["request_seconds"]["mean"] == 1.0
    assert stats["scoring_seconds"]["mean"] == 0.1
