"""Insight adapter protocol and metadata tests."""
from __future__ import annotations

import json
import time
from pathlib import Path

from benchmarks.runner.adapters import insight


class _Cfg:
    model = "deepseek-flash"
    insight_max_questions = 1
    insight_branch_depth = 1
    insight_max_rounds = 2
    api_base = "https://api.deepseek.com"

    def __init__(self, root: Path) -> None:
        self.insight_json_dir = root / "json"
        self.insight_csv_dir = root / "csv"
        self.evo_root = root / "evo"
        self.judge_deps = root / "deps"

    def require(self, path, _name):
        assert path is not None and Path(path).exists()
        return Path(path)


class _Store:
    def __init__(self, root: Path) -> None:
        self.root = root

    def reusable(self, _case_id):
        return None

    def case_dir(self, case_id):
        return self.root / "cases" / case_id

    def save(self, case_id, result):
        self.saved = result


def test_insight_result_includes_summary_runtime_in_model_identity_and_end_to_end(
    tmp_path, monkeypatch,
):
    json_dir = tmp_path / "json"
    csv_dir = tmp_path / "csv"
    json_dir.mkdir()
    csv_dir.mkdir()
    (csv_dir / "flag-1.csv").write_text("value,category\n1,A\n2,B\n", encoding="utf-8")
    (json_dir / "flag-1.json").write_text(json.dumps({
        "metadata": {"goal": "Find trends", "dataset_description": "demo"},
        "dataset_csv_path": "data/notebooks/csvs/flag-1.csv",
        "insights": ["gold insight"],
        "summary": "gold summary",
    }), encoding="utf-8")

    runtime_result = {
        "failed": None,
        "models_returned": ["deepseek-flash"],
        "events": [],
    }
    replies = 0

    def fake_run_case(*_args, prompt="", **_kwargs):
        nonlocal replies
        replies += 1
        time.sleep(0.002)
        if "Recommend at most" in prompt:
            text = "<question>What changed?</question>"
        elif "Analyze the supplied CSV" in prompt:
            text = "analysis_index=0\nfinding"
        elif "Interpret the analysis" in prompt:
            text = "<answer>answer</answer><insight>insight</insight><justification>why</justification>"
        elif "Suggest at most" in prompt:
            text = "<question>Follow one?</question><question>Follow two?</question>"
        elif "Select one follow-up" in prompt:
            text = "<question_id>0</question_id>"
        else:
            text = "<insight>summary insight</insight>"
        return {**runtime_result, "final_message": text}

    monkeypatch.setattr(insight.bridge, "run_case", fake_run_case)
    monkeypatch.setattr(insight.scorer, "score_insight", lambda *a, **k: (0.5, 0.5, ""))
    cfg = _Cfg(tmp_path)
    result = insight.one({"flag_id": 1, "case_id": "insight-1"}, cfg, _Store(tmp_path))

    assert result["status"] == "complete"
    assert result["model_returned"] == ["deepseek-flash"]
    assert result["end_to_end_seconds"] is not None and result["end_to_end_seconds"] > 0
    summary_entries = [entry for entry in result["trace"] if entry.get("stage") == "summary"]
    assert len(summary_entries) == 1
    assert summary_entries[0]["summary_runtime"]["models_returned"] == ["deepseek-flash"]
    assert any(row["stage"] == "summary" for row in result["stages"])
    assert replies >= 5


def test_insight_generation_can_defer_scoring_and_preserve_service_timing(
    tmp_path, monkeypatch,
):
    json_dir = tmp_path / "json"
    csv_dir = tmp_path / "csv"
    json_dir.mkdir()
    csv_dir.mkdir()
    (csv_dir / "flag-1.csv").write_text("value,category\n1,A\n2,B\n", encoding="utf-8")
    (json_dir / "flag-1.json").write_text(json.dumps({
        "metadata": {"goal": "Find trends", "dataset_description": "demo"},
        "dataset_csv_path": "data/notebooks/csvs/flag-1.csv",
        "insights": ["gold insight"], "summary": "gold summary",
    }), encoding="utf-8")

    runtime_result = {"failed": None, "models_returned": ["deepseek-flash"], "events": []}

    def fake_run_case(*_args, prompt="", **_kwargs):
        if "Recommend at most" in prompt:
            text = "<question>What changed?</question>"
        elif "Analyze the supplied CSV" in prompt:
            text = "analysis_index=0\nfinding"
        elif "Interpret the analysis" in prompt:
            text = "<answer>answer</answer><insight>insight</insight><justification>why</justification>"
        elif "Suggest at most" in prompt:
            text = "No follow-up questions."
        else:
            text = "<insight>summary insight</insight>"
        return {**runtime_result, "final_message": text}

    monkeypatch.setattr(insight.bridge, "run_case", fake_run_case)
    monkeypatch.setattr(
        insight.scorer, "score_insight",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("scoring was not deferred")),
    )
    cfg = _Cfg(tmp_path)
    store = _Store(tmp_path)
    generated = insight.one({"flag_id": 1, "case_id": "insight-1"}, cfg, store, score=False)

    assert generated["status"] == "generated_unscored"
    service_seconds = generated["end_to_end_seconds"]
    request_seconds = generated["request_seconds"]
    clock = [100.0]
    monkeypatch.setattr(insight.time, "perf_counter", lambda: clock[0])

    def fake_score(*args, **kwargs):
        clock[0] += 0.25
        return 0.5, 0.25, ""

    monkeypatch.setattr(insight.scorer, "score_insight", fake_score)

    scored = insight.score_generated({"flag_id": 1, "case_id": "insight-1"}, cfg, store, generated)

    assert scored["status"] == "complete"
    assert scored["end_to_end_seconds"] == service_seconds
    assert scored["request_seconds"] == request_seconds
    assert scored["scoring_seconds"] > 0
    assert scored["elapsed_seconds"] >= request_seconds
    assert store.saved["status"] == "complete"


def test_insight_deferred_scoring_preserves_judge_failure(tmp_path, monkeypatch):
    result = {
        "case_id": "insight-1", "status": "generated_unscored",
        "pred_insights": ["insight"], "pred_summary": "summary",
        "request_seconds": 1.0, "end_to_end_seconds": 0.5,
        "scoring_seconds": 0.0, "case_wall_seconds": 0.6, "resumed": False,
    }
    cfg = _Cfg(tmp_path)
    cfg.insight_json_dir.mkdir()
    (cfg.insight_json_dir / "flag-1.json").write_text(
        json.dumps({"insights": ["gold"], "summary": "gold"}), encoding="utf-8",
    )
    store = _Store(tmp_path)
    clock = [100.0]
    monkeypatch.setattr(insight.time, "perf_counter", lambda: clock[0])

    def failed_score(*args, **kwargs):
        clock[0] += 0.125
        raise RuntimeError("judge down")

    monkeypatch.setattr(insight.scorer, "score_insight", failed_score)

    scored = insight.score_generated({"flag_id": 1, "case_id": "insight-1"}, cfg, store, result)

    assert scored["status"] == "failed"
    assert "judge down" in scored["error"]
    assert scored["end_to_end_seconds"] == 0.5
    assert scored["request_seconds"] == 1.0
    assert scored["scoring_seconds"] == 0.125
