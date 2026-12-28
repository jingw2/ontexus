"""Timing separation: scoring never leaks into request_seconds."""
from __future__ import annotations

import pytest

import benchmarks.runner.timing as timing_mod
from benchmarks.runner.timing import CaseTimer


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def test_generation_and_scoring_are_separated(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(timing_mod.time, "perf_counter", clock)
    timer = CaseTimer()
    with timer.generation():
        clock.advance(0.1)
    with timer.scoring():
        clock.advance(0.2)
    assert timer.request_seconds == pytest.approx(0.1)
    assert timer.scoring_seconds == pytest.approx(0.2)
    assert timer.elapsed_seconds == pytest.approx(0.3)
    assert timer.as_dict()["request_seconds"] == pytest.approx(0.1)


def test_scoring_time_not_in_request_seconds(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(timing_mod.time, "perf_counter", clock)
    timer = CaseTimer()
    with timer.generation():
        clock.advance(1.0)
    with timer.scoring():
        clock.advance(5.0)
    assert timer.request_seconds == pytest.approx(1.0)
    assert timer.scoring_seconds == pytest.approx(5.0)
    assert timer.request_seconds < timer.elapsed_seconds


def test_end_to_end_stops_before_scoring(monkeypatch):
    clock = FakeClock()
    monkeypatch.setattr(timing_mod.time, "perf_counter", clock)
    timer = CaseTimer()
    timer.start_end_to_end()
    clock.advance(1.0)
    timer.stop_end_to_end()
    with timer.scoring():
        clock.advance(5.0)
    assert timer.end_to_end_seconds == pytest.approx(1.0)
    assert timer.as_dict()["end_to_end_seconds"] == pytest.approx(1.0)


def test_empty_timer_reports_zero():
    timer = CaseTimer()
    d = timer.as_dict()
    assert d["request_seconds"] == 0.0
    assert d["end_to_end_seconds"] is None
    assert d["scoring_seconds"] == 0.0


def test_latency_stats_exclude_ineligible_rows_from_formal_percentiles():
    from benchmarks.runner.summary import latency_stats

    rows = [
        {"request_seconds": 10.0, "scoring_seconds": 1.0, "status": "complete", "ex": True},
        {"request_seconds": 0.001, "scoring_seconds": 0.0, "status": "failed", "ex": False},
        {"request_seconds": 0.001, "scoring_seconds": 0.0, "status": "complete", "ex": False, "score_error": "bad"},
    ]
    stats = latency_stats(rows)
    assert stats["formal_eligible_count"] == 1
    assert stats["formal_excluded_count"] == 2
    assert stats["request_seconds"]["p50"] == 10.0
    assert stats["diagnostic_request_seconds"]["count"] == 3


def test_latency_stats_rejects_nonfinite_or_nonpositive_timing():
    from benchmarks.runner.summary import latency_stats

    stats = latency_stats([
        {"request_seconds": float("nan"), "scoring_seconds": 0.0,
         "status": "complete", "ex": True},
        {"request_seconds": 0.0, "scoring_seconds": 0.0,
         "status": "complete", "ex": True},
        {"request_seconds": 2.0, "scoring_seconds": 0.0,
         "status": "complete", "ex": True},
    ])
    assert stats["formal_eligible_count"] == 1
    assert stats["request_seconds"]["p50"] == 2.0
    assert stats["diagnostic_request_seconds"]["count"] == 1


def test_latency_stats_prefers_complete_end_to_end_and_keeps_queue_separate():
    from benchmarks.runner.summary import latency_stats

    stats = latency_stats([
        {"request_seconds": 1.0, "end_to_end_seconds": 4.0,
         "scoring_seconds": 2.0, "queue_seconds": 9.0,
         "status": "complete"},
    ])
    assert stats["latency_metric"] == "end_to_end_seconds"
    assert stats["service_seconds"]["p50"] == 4.0
    assert stats["request_seconds"]["p50"] == 1.0
    assert stats["queue_seconds"]["p50"] == 9.0
