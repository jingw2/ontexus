"""Contract tests for the deterministic runtime registry runner."""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace
from pathlib import Path

import pytest

import tests.runtime.run_registered_cases as runner
from tests.runtime.run_registered_cases import (
    assert_deterministic_report,
    load_case_execution_report,
    run_all_registered_cases,
)


REPO_ROOT = Path(__file__).resolve().parents[3]
MANIFEST = REPO_ROOT / "test_data/runtime/manifest.json"


def test_runner_executes_a_registered_deterministic_target_once_and_writes_sanitized_report(tmp_path):
    report_path = tmp_path / "registered-cases.json"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "cases": [
                    next(
                        case
                        for case in json.loads(MANIFEST.read_text(encoding="utf-8"))["cases"]
                        if case["case_id"] == "normal"
                    )
                ]
            }
        ),
        encoding="utf-8",
    )

    results = run_all_registered_cases(manifest_path, report_path=report_path)

    assert [result.case_id for result in results] == ["normal"]
    assert results[0].status == "passed"
    assert results[0].skipped is False
    report = load_case_execution_report(report_path)
    assert_deterministic_report(report)
    assert "stdout" not in report_path.read_text(encoding="utf-8")
    assert "stderr" not in report_path.read_text(encoding="utf-8")


def test_runner_never_selects_a_real_model_browser_case(tmp_path):
    report_path = tmp_path / "registered-cases.json"
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "cases": [
                    next(
                        case
                        for case in json.loads(MANIFEST.read_text(encoding="utf-8"))["cases"]
                        if case["case_id"] == "journey-supply-chain"
                    )
                ]
            }
        ),
        encoding="utf-8",
    )

    assert run_all_registered_cases(manifest_path, report_path=report_path) == ()
    assert load_case_execution_report(report_path).results == ()


def test_report_rejects_missing_duplicate_failed_or_skipped_results(tmp_path):
    report_path = tmp_path / "bad-report.json"
    report_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "model_calls": 0,
                "missing": ["normal"],
                "duplicates": ["normal"],
                "results": [{
                    "case_id": "normal",
                    "target": "backend/tests/example.py::test_example",
                    "status": "skipped",
                    "skipped": True,
                    "exit_code": 0,
                }],
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(AssertionError):
        assert_deterministic_report(load_case_execution_report(report_path))


def test_batched_scheduler_separates_duplicate_and_integration_targets(monkeypatch):
    paths = {
        "a": "backend/tests/runtime/test_a.py::test_a",
        "b": "backend/tests/runtime/test_b.py::test_b",
        "a2": "backend/tests/runtime/test_a.py::test_a",
        "db": "backend/tests/runtime/integration/test_db.py::test_db",
        "db2": "backend/tests/runtime/integration/test_db.py::test_db",
    }
    monkeypatch.setattr(runner, "assert_case_registry", lambda case: None)
    monkeypatch.setattr(runner, "targets_for", lambda case_id: [SimpleNamespace(kind="pytest", path=paths[case_id])])

    batches = runner._build_batches([{"case_id": key} for key in paths], workers=2)

    assert Counter(item["case_id"] for batch in batches for item in batch) == Counter(paths.keys())
    assert all(len({item["target"] for item in batch}) == len(batch) for batch in batches)
    integration_batches = [batch for batch in batches if any("/integration/" in item["target"] for item in batch)]
    assert len(integration_batches) == 2
    assert sum("/integration/" in item["target"] for item in integration_batches[0]) == 1
    assert integration_batches[1][0]["_serial"] == "1"


def test_worker_payload_rejects_missing_phase_and_unexpected_target():
    expected = [{"case_id": "normal", "target": "backend/tests/example.py::test_example"}]
    payload = {
        "results": [{
            "target": expected[0]["target"],
            "phases": ["setup", "call"],
            "outcomes": ["passed", "passed"],
            "skipped": False,
            "xfail": False,
            "exit_code": 0,
        }],
    }
    with pytest.raises(ValueError):
        runner._validate_worker_payload(payload, expected)

    failed = {
        "results": [{
            "target": expected[0]["target"],
            "phases": ["setup", "call", "teardown"],
            "outcomes": ["passed", "failed", "passed"],
            "skipped": False,
            "xfail": False,
            "exit_code": 1,
        }],
    }
    assert runner._validate_worker_payload(failed, expected, require_pass=False)
    with pytest.raises(ValueError):
        runner._validate_worker_payload(failed, expected)

    plugin = runner._BatchPlugin(expected)
    plugin.pytest_runtest_logreport(SimpleNamespace(
        nodeid=expected[0]["target"].removeprefix("backend/"),
        when="call", outcome="passed", wasxfail="",
    ))
    assert plugin.xfails == {expected[0]["target"].removeprefix("backend/")}

    payload["results"][0]["phases"] = ["setup", "call", "teardown"]
    payload["results"][0]["outcomes"] = ["passed"] * 3
    payload["results"][0]["target"] = "backend/tests/other.py::test_other"
    with pytest.raises(ValueError):
        runner._validate_worker_payload(payload, expected)


def test_opt_in_runner_executes_a_case_in_a_worker(tmp_path, monkeypatch):
    source = json.loads(MANIFEST.read_text(encoding="utf-8"))
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps({"cases": [next(case for case in source["cases"] if case["case_id"] == "normal")]}), encoding="utf-8")
    monkeypatch.setenv("ONTEXUS_REGISTRY_WORKERS", "2")

    results = runner.run_all_registered_cases(manifest_path, report_path=tmp_path / "report.json")

    assert [(result.case_id, result.status, result.exit_code) for result in results] == [("normal", "passed", 0)]


def test_worker_attributes_a_single_failed_node(monkeypatch):
    batch = [
        {"case_id": "pass", "target": "backend/tests/example.py::test_pass"},
        {"case_id": "fail", "target": "backend/tests/example.py::test_fail"},
    ]
    payload = {
        "results": [
            {"target": batch[0]["target"], "phases": ["setup", "call", "teardown"], "outcomes": ["passed"] * 3,
             "skipped": False, "xfail": False, "exit_code": 0},
            {"target": batch[1]["target"], "phases": ["setup", "call", "teardown"], "outcomes": ["passed", "failed", "passed"],
             "skipped": False, "xfail": False, "exit_code": 1},
        ],
    }

    def fake_run(command, **kwargs):
        output = Path(command[command.index("--worker-output") + 1])
        output.write_text(json.dumps(payload), encoding="utf-8")
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(runner.subprocess, "run", fake_run)

    payload = runner._run_batch(batch)

    by_target = {item["target"]: item for item in payload}
    assert by_target[batch[0]["target"]]["exit_code"] == 0
    assert by_target[batch[1]["target"]]["exit_code"] == 1

    def fake_internal_failure(command, **kwargs):
        output = Path(command[command.index("--worker-output") + 1])
        output.write_text(json.dumps({"results": [dict(item, outcomes=["passed"] * 3, exit_code=0) for item in payload]}), encoding="utf-8")
        return SimpleNamespace(returncode=2)

    monkeypatch.setattr(runner.subprocess, "run", fake_internal_failure)
    with pytest.raises(ValueError):
        runner._run_batch(batch)
