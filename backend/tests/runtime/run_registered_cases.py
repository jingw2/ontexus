"""Execute the deterministic runtime fixture registry without model access.

The runner is deliberately small: it invokes one exact pytest node per
deterministic manifest case and stores only its stable outcome metadata.  Test
output is never retained because it may contain fixture values unsuitable for
release artifacts.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
RUNTIME_DATA = REPO_ROOT / "test_data/runtime"
if str(RUNTIME_DATA) not in sys.path:
    sys.path.insert(0, str(RUNTIME_DATA))

from registry import assert_case_registry, load_cases, targets_for  # noqa: E402


@dataclass(frozen=True)
class CaseExecutionResult:
    case_id: str
    target: str
    status: str
    skipped: bool
    exit_code: int


@dataclass(frozen=True)
class CaseExecutionReport:
    schema_version: int
    model_calls: int
    missing: tuple[str, ...]
    duplicates: tuple[str, ...]
    results: tuple[CaseExecutionResult, ...]


def _write_report(report_path: Path, report: CaseExecutionReport) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(
            {
                "schema_version": report.schema_version,
                "model_calls": report.model_calls,
                "missing": list(report.missing),
                "duplicates": list(report.duplicates),
                "results": [asdict(result) for result in report.results],
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def load_case_execution_report(path: Path) -> CaseExecutionReport:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return CaseExecutionReport(
        schema_version=int(data["schema_version"]),
        model_calls=int(data["model_calls"]),
        missing=tuple(data["missing"]),
        duplicates=tuple(data["duplicates"]),
        results=tuple(CaseExecutionResult(**result) for result in data["results"]),
    )


def assert_deterministic_report(report: CaseExecutionReport) -> None:
    assert report.schema_version == 1
    assert report.model_calls == 0
    assert not report.missing
    assert not report.duplicates
    case_ids = [result.case_id for result in report.results]
    assert len(case_ids) == len(set(case_ids))
    assert all(result.status == "passed" and not result.skipped and result.exit_code == 0 for result in report.results)


def run_registered_case(case: Mapping[str, object]) -> CaseExecutionResult:
    """Run exactly one registered deterministic pytest node for ``case``."""

    assert_case_registry(case)
    case_id = str(case["case_id"])
    if case["execution_mode"] != "deterministic":
        raise ValueError(f"case {case_id!r} is not deterministic")
    target = targets_for(case_id)[0]
    if target.kind != "pytest":
        raise ValueError(f"deterministic case {case_id!r} is not a pytest target")

    pytest_node = target.path.removeprefix("backend/")
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", pytest_node, "-q"],
        cwd=REPO_ROOT / "backend",
        text=True,
        capture_output=True,
        check=False,
    )
    output = f"{completed.stdout}\n{completed.stderr}".lower()
    skipped = " skipped" in output or "skipped " in output
    return CaseExecutionResult(
        case_id=case_id,
        target=target.path,
        status="passed" if completed.returncode == 0 and not skipped else "failed",
        skipped=skipped,
        exit_code=completed.returncode,
    )


def _registry_workers() -> int:
    raw = os.environ.get("ONTEXUS_REGISTRY_WORKERS", "")
    if not raw:
        return 1
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


def _target_path(case: Mapping[str, object]) -> str:
    case_id = str(case.get("case_id"))
    assert_case_registry(case)
    target = targets_for(case_id)[0]
    if target.kind != "pytest":
        raise ValueError(f"deterministic case {case_id!r} is not a pytest target")
    return target.path


def _build_batches(cases: Sequence[Mapping[str, object]], workers: int) -> list[list[dict[str, str]]]:
    """Assign cases to pytest processes without co-locating duplicate nodes.

    Pytest can collect a repeated node twice while executing it once. Each
    repeated target therefore gets a separate process. Integration tests are
    also isolated because they may share the external fixture database.
    """
    if workers < 1:
        raise ValueError("workers must be positive")
    records = [{"case_id": str(case["case_id"]), "target": _target_path(case)} for case in cases]
    batch_count = min(workers, max(1, len(records)))
    batches: list[list[dict[str, str]]] = [[] for _ in range(batch_count)]
    loads = [0] * batch_count
    integration = [record for record in records if "/integration/" in record["target"]]
    normal = [record for record in records if "/integration/" not in record["target"]]

    # Integration targets share the external fixture database. Keep their
    # first occurrence together in one process. Repeated integration targets
    # are separate serial batches, so they can never overlap one another.
    seen_integration: set[str] = set()
    serial: list[list[dict[str, str]]] = []
    for record in integration:
        if record["target"] in seen_integration:
            serial.append([{**record, "_serial": "1"}])
        else:
            seen_integration.add(record["target"])
            batches[0].append(record)
            loads[0] += 1

    frequencies = Counter(record["target"] for record in normal)
    normal.sort(key=lambda record: (-frequencies[record["target"]], record["case_id"]))
    for record in normal:
        eligible = [
            i for i, batch in enumerate(batches)
            if record["target"] not in {entry["target"] for entry in batch}
        ]
        if not eligible:
            batches.append([record])
            loads.append(1)
            continue
        index = min(eligible, key=lambda i: loads[i])
        batches[index].append(record)
        loads[index] += 1
    return [batch for batch in batches if batch] + serial


def _validate_worker_payload(
    payload: Mapping[str, Any], expected: Sequence[Mapping[str, str]], *, require_pass: bool = True
) -> list[dict[str, Any]]:
    expected_targets = [str(item["target"]) for item in expected]
    reported = payload.get("results")
    if not isinstance(reported, list):
        raise ValueError("worker did not return results")
    if Counter(str(item.get("target")) for item in reported) != Counter(expected_targets):
        raise ValueError("worker collection did not match expected targets")
    valid: list[dict[str, Any]] = []
    for item in reported:
        if not isinstance(item, dict):
            raise ValueError("worker returned an invalid result")
        phases = item.get("phases")
        if phases != ["setup", "call", "teardown"]:
            raise ValueError(f"worker did not pass all phases for {item.get('target')!r}")
        if require_pass and (item.get("outcomes") != ["passed"] * 3 or item.get("skipped") or item.get("xfail") or item.get("exit_code") != 0):
            raise ValueError(f"worker reported an invalid result for {item.get('target')!r}")
        valid.append(item)
    return valid


def _run_batch(batch: Sequence[Mapping[str, str]]) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory(prefix="ontexus-registry-") as directory:
        root = Path(directory)
        request = root / "request.json"
        response = root / "response.json"
        request.write_text(json.dumps(list(batch)), encoding="utf-8")
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker-input", str(request), "--worker-output", str(response)],
            cwd=REPO_ROOT / "backend",
            text=True,
            capture_output=True,
            check=False,
        )
        if not response.exists():
            raise ValueError("registry worker failed")
        payload = json.loads(response.read_text(encoding="utf-8"))
        results = _validate_worker_payload(payload, batch, require_pass=False)
        has_test_failure = any(
            item["outcomes"] != ["passed"] * 3 or item["skipped"] or item["xfail"] or item["exit_code"] != 0
            for item in results
        )
        if completed.returncode not in (0, 1) or (completed.returncode == 1 and not has_test_failure):
            raise ValueError("registry worker failed without an attributable test failure")
        return results


class _BatchPlugin:
    def __init__(self, expected: Sequence[Mapping[str, str]]):
        self.expected = [str(item["target"]) for item in expected]
        self.pytest_targets = [target.removeprefix("backend/") for target in self.expected]
        self.phases: dict[str, list[str]] = {}
        self.outcomes: dict[str, list[str]] = {}
        self.xfails: set[str] = set()

    def pytest_collection_finish(self, session: Any) -> None:
        collected = [item.nodeid for item in session.items]
        if Counter(collected) != Counter(self.pytest_targets):
            raise RuntimeError("unexpected pytest collection")

    def pytest_runtest_logreport(self, report: Any) -> None:
        self.phases.setdefault(report.nodeid, []).append(report.when)
        self.outcomes.setdefault(report.nodeid, []).append(report.outcome)
        if hasattr(report, "wasxfail"):
            self.xfails.add(report.nodeid)

    def payload(self, exit_code: int) -> dict[str, Any]:
        return {
            "exit_code": exit_code,
            "results": [
                {
                    "target": original,
                    "phases": self.phases.get(target, []),
                    "outcomes": self.outcomes.get(target, []),
                    "skipped": "skipped" in self.outcomes.get(target, []),
                    "xfail": target in self.xfails,
                    "exit_code": 0 if self.outcomes.get(target) == ["passed"] * 3 else exit_code,
                }
                for original, target in zip(self.expected, self.pytest_targets)
            ],
        }


def _run_worker(request_path: Path, response_path: Path) -> int:
    batch = json.loads(request_path.read_text(encoding="utf-8"))
    if not isinstance(batch, list) or not batch or len({item["target"] for item in batch}) != len(batch):
        return 2
    plugin = _BatchPlugin(batch)
    targets = [str(item["target"]).removeprefix("backend/") for item in batch]
    exit_code = pytest.main(["-q", *targets], plugins=[plugin])
    try:
        payload = plugin.payload(int(exit_code))
        _validate_worker_payload(payload, batch, require_pass=False)
    except (RuntimeError, ValueError):
        return 3
    response_path.write_text(json.dumps(payload), encoding="utf-8")
    return 0 if exit_code == 0 else 1


def run_all_registered_cases(manifest_path: Path, *, report_path: Path) -> tuple[CaseExecutionResult, ...]:
    """Run every deterministic manifest case once and write a sanitized report."""

    deterministic = [case for case in load_cases(Path(manifest_path)) if case.get("execution_mode") == "deterministic"]
    case_ids = [str(case.get("case_id")) for case in deterministic]
    duplicates = tuple(sorted(case_id for case_id in set(case_ids) if case_ids.count(case_id) > 1))
    missing: list[str] = []
    results: list[CaseExecutionResult] = []
    if not duplicates:
        if _registry_workers() == 1:
            for case in deterministic:
                try:
                    results.append(run_registered_case(case))
                except (AssertionError, KeyError, ValueError):
                    missing.append(str(case.get("case_id")))
        else:
            batches = _build_batches(deterministic, _registry_workers())
            from concurrent.futures import ThreadPoolExecutor

            parallel = [batch for batch in batches if not any(item.get("_serial") == "1" for item in batch)]
            serial = [batch for batch in batches if any(item.get("_serial") == "1" for item in batch)]

            def consume(batch: list[dict[str, str]], future: Any | None = None) -> None:
                try:
                    if future is None:
                        payload = _run_batch(batch)
                    else:
                        payload = future.result()
                except (OSError, ValueError, json.JSONDecodeError):
                    for case in batch:
                        results.append(CaseExecutionResult(str(case["case_id"]), str(case["target"]), "failed", False, 1))
                    return
                by_target = {str(item["target"]): item for item in payload}
                for case in batch:
                    item = by_target[str(case["target"])]
                    passed = item["outcomes"] == ["passed"] * 3 and not item["skipped"] and not item["xfail"] and item["exit_code"] == 0
                    results.append(CaseExecutionResult(
                        str(case["case_id"]), str(case["target"]), "passed" if passed else "failed",
                        bool(item["skipped"]), 0 if passed else 1,
                    ))

            with ThreadPoolExecutor(max_workers=_registry_workers()) as pool:
                futures = [pool.submit(_run_batch, batch) for batch in parallel]
                for batch, future in zip(parallel, futures):
                    consume(batch, future)
            for batch in serial:
                consume(batch)
            order = {str(case["case_id"]): index for index, case in enumerate(deterministic)}
            results.sort(key=lambda result: order[result.case_id])

    report = CaseExecutionReport(
        schema_version=1,
        model_calls=0,
        missing=tuple(sorted(missing)),
        duplicates=duplicates,
        results=tuple(results),
    )
    _write_report(Path(report_path), report)
    assert_deterministic_report(report)
    return report.results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--worker-input", type=Path)
    parser.add_argument("--worker-output", type=Path)
    args = parser.parse_args(argv)
    if args.worker_input or args.worker_output:
        if not args.worker_input or not args.worker_output:
            return 2
        return _run_worker(args.worker_input, args.worker_output)
    if not args.manifest or not args.report:
        parser.error("--manifest and --report are required")
    try:
        run_all_registered_cases(args.manifest, report_path=args.report)
    except AssertionError:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
