"""Offline final-suite acceptance gate.

The gate consumes a declaration of already-completed baseline/candidate run
pairs. It never starts a benchmark or calls a model. A passing result means
that the declared evidence satisfies the mechanical checks. Human review,
confidence intervals, permission review, and operational measurements remain
explicitly open.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable

from .runner.compare import (
    _quality_components,
    compare_runs,
    load_cases,
)


DATASETS = ("bird", "insight", "ddr")
ROUNDS = 3
EXPECTED_UNIQUE = {"bird": 498, "insight": 100, "ddr": 100}
EXPECTED_WEIGHTED = {"bird": 500, "insight": 100, "ddr": 100}
PRIMARY = {
    "bird": ("exact_match_percent", 75.0),
    "insight": ("insight_percent", 60.0),
    "ddr": ("trajectory_percent", 91.0),
}
QUALITY_COMPONENTS = {
    "bird": {"exact_match_percent", "ves_percent"},
    "insight": {"insight_percent", "summary_percent"},
    "ddr": {"trajectory_percent", "message_percent"},
}
# These are the historical lower bounds stated in section 3.2 of the plan.
# The BIRD VES floor is deliberately absent because the plan does not freeze a
# historical VES value. It is still protected by per-pair non-regression.
HISTORICAL_FLOOR_KEYS = {
    "bird": {"exact_match_percent"},
    "insight": {"insight_percent", "summary_percent"},
    "ddr": {"trajectory_percent", "message_percent"},
}
# Minimum floors are part of the frozen acceptance contract.  A declaration may
# choose a stricter floor for a particular frozen Q run, but cannot lower these
# values to make an otherwise regressing candidate pass.
MINIMUM_HISTORICAL_FLOORS = {
    "bird": {"exact_match_percent": 72.4},
    "insight": {"insight_percent": 54.2, "summary_percent": 42.2},
    "ddr": {"trajectory_percent": 89.5, "message_percent": 31.526984},
}
DDR_TOTAL_QUESTIONS = 849


class GateError(ValueError):
    """Malformed or incomplete offline evidence."""


def _finite(value: Any) -> bool:
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _switches(manifest: dict[str, Any]) -> dict[str, Any] | None:
    value = manifest.get("benchmark_switches")
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()
            if str(key) != "ONTEXUS_BENCH_WORKDIR"}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GateError(f"invalid JSON: {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise GateError(f"JSON object required: {path}")
    return value


def _manifest(run: Path) -> dict[str, Any]:
    if not run.is_dir():
        raise GateError(f"run directory missing: {run}")
    return _read_json(run / "manifest.json")


def _run_signature(run: Path) -> str | None:
    """Hash immutable run evidence to reject copied rounds.

    Synthetic comparator tests may intentionally omit case files.  Real suite
    evidence must contain at least one result, and identical immutable
    artifacts across declared rounds are treated as a copied run.
    """
    case_files = sorted((run / "cases").glob("*/result.json"))
    if not case_files:
        return None
    # Keep the product manifest out of this identity. A copied run can have
    # its manifest edited to look like another round while retaining the exact
    # generated cases and timing evidence.
    files = [run / "split.json", *case_files]
    existing = [path for path in files if path.is_file()]
    if len(existing) != len(files):
        return None
    digest = hashlib.sha256()
    for path in existing:
        digest.update(path.relative_to(run).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _case_regressions(baseline: Path, candidate: Path) -> list[dict[str, Any]]:
    base = load_cases(baseline, include_resumed=True)
    cand = load_cases(candidate, include_resumed=True)
    rows: list[dict[str, Any]] = []
    for case_id in sorted(set(base) & set(cand)):
        before = _quality_components(base[case_id])
        after = _quality_components(cand[case_id])
        for name in sorted(set(before) & set(after)):
            if after[name] + 1e-12 < before[name]:
                rows.append({"case_id": case_id, "component": name,
                             "baseline": before[name], "candidate": after[name]})
    return rows


def _ddr_denominators(run: Path) -> dict[str, Any]:
    rows = load_cases(run, include_resumed=True)
    if len(rows) != EXPECTED_UNIQUE["ddr"]:
        raise GateError(f"DDR requires 100 scored companies: {run} has {len(rows)}")
    totals = {"trajectory_percent": 0, "message_percent": 0}
    correct = {"trajectory_percent": 0, "message_percent": 0}
    for case_id, row in rows.items():
        if row.get("resumed") or row.get("status") != "scored":
            raise GateError(f"DDR case is not fresh/scored: {run} {case_id}")
        evaluation = row.get("evaluation") or {}
        entity = evaluation.get("entity_result") or {}
        summary = entity.get("summary") or {}
        for view, key in (("chat_wise_context", "trajectory_percent"),
                          ("message_wise_context", "message_percent")):
            cell = summary.get(view)
            if not isinstance(cell, dict):
                raise GateError(f"DDR denominator missing: {run} {case_id} {view}")
            try:
                total = int(cell.get("total_questions"))
                value = int(cell.get("correct", cell.get("total_correct", 0)) or 0)
            except (TypeError, ValueError) as exc:
                raise GateError(f"DDR denominator malformed: {run} {case_id} {view}") from exc
            if total <= 0 or value < 0 or value > total:
                raise GateError(f"DDR denominator invalid: {run} {case_id} {view}")
            totals[key] += total
            correct[key] += value
    for key in totals:
        if totals[key] != DDR_TOTAL_QUESTIONS:
            raise GateError(f"DDR must total 849 questions in {run} {key}: {totals[key]}")
    summary = _read_json(run / "summary.json")
    metrics = summary.get("metrics") or {}
    for view, key in (("trajectory_wise", "trajectory_percent"),
                      ("message_wise", "message_percent")):
        cell = metrics.get(view) or {}
        if int(cell.get("total") or 0) != DDR_TOTAL_QUESTIONS:
            raise GateError(f"DDR summary denominator mismatch: {run} {view}")
        if int(cell.get("correct") or 0) != correct[key]:
            raise GateError(f"DDR summary correct count mismatch: {run} {view}")
    return {"total": totals, "correct": correct}


def _validate_floor_declaration(spec: dict[str, Any]) -> dict[str, dict[str, float]]:
    floors = spec.get("historical_floors")
    if not isinstance(floors, dict):
        raise GateError("historical_floors is required")
    result: dict[str, dict[str, float]] = {}
    for dataset in DATASETS:
        value = floors.get(dataset)
        if not isinstance(value, dict):
            raise GateError(f"historical floor missing for {dataset}")
        required = HISTORICAL_FLOOR_KEYS[dataset]
        if not required.issubset(value):
            raise GateError(f"historical floor components missing for {dataset}")
        result[dataset] = {}
        for name in required:
            if not _finite(value[name]):
                raise GateError(f"historical floor is non-finite: {dataset}.{name}")
            floor = float(value[name])
            if floor < MINIMUM_HISTORICAL_FLOORS[dataset][name]:
                raise GateError(
                    f"historical floor below frozen minimum: {dataset}.{name}"
                )
            result[dataset][name] = floor
    return result


def evaluate_suite(spec: dict[str, Any], *, comparator: Callable[[Path, Path], dict[str, Any]] = compare_runs) -> dict[str, Any]:
    """Evaluate a declared three-dataset, three-round evidence bundle."""
    if not isinstance(spec, dict):
        raise GateError("suite declaration must be a JSON object")
    floors = _validate_floor_declaration(spec)
    pairs = spec.get("pairs")
    if not isinstance(pairs, dict):
        raise GateError("pairs is required")
    all_paths: list[Path] = []
    pair_reports: dict[str, list[dict[str, Any]]] = {}
    quality_reports: dict[str, list[dict[str, Any]]] = {}
    metadata: list[tuple[str, str, Path, dict[str, Any]]] = []
    quality_spec = spec.get("quality_reference")
    if not isinstance(quality_spec, dict):
        raise GateError("quality_reference is required")
    for dataset in DATASETS:
        declared = pairs.get(dataset)
        if not isinstance(declared, list) or len(declared) != ROUNDS:
            raise GateError(f"{dataset} requires exactly {ROUNDS} run pairs")
        quality_declared = quality_spec.get(dataset)
        if not isinstance(quality_declared, list) or len(quality_declared) != ROUNDS:
            raise GateError(f"{dataset} requires exactly {ROUNDS} quality reference runs")
        reports: list[dict[str, Any]] = []
        q_reports: list[dict[str, Any]] = []
        for index, pair in enumerate(declared, 1):
            if not isinstance(pair, dict):
                raise GateError(f"{dataset} pair {index} must be an object")
            try:
                baseline = Path(str(pair["baseline"])).expanduser().resolve()
                candidate = Path(str(pair["candidate"])).expanduser().resolve()
            except (KeyError, TypeError, ValueError) as exc:
                raise GateError(f"{dataset} pair {index} paths are required") from exc
            if baseline == candidate:
                raise GateError(f"{dataset} pair {index} reuses one path")
            all_paths.extend((baseline, candidate))
            manifest_a, manifest_b = _manifest(baseline), _manifest(candidate)
            metadata.extend(((dataset, "baseline", baseline, manifest_a),
                             (dataset, "candidate", candidate, manifest_b)))
            report = comparator(baseline, candidate)
            if not isinstance(report, dict):
                raise GateError(f"comparator returned malformed output for {dataset} pair {index}")
            report = dict(report)
            report["round"] = index
            report["baseline"] = str(baseline)
            report["candidate"] = str(candidate)
            if report.get("formal_eligibility") != "eligible":
                raise GateError(f"{dataset} pair {index} is not formally eligible: "
                                + ";".join(map(str, report.get("formal_rejection_reasons", []))))
            if report.get("scope_eligibility") != "eligible":
                raise GateError(f"{dataset} pair {index} is not final-scope eligible: "
                                + ";".join(map(str, report.get("scope_rejection_reasons", []))))
            if report.get("latency_metric") != "end_to_end_seconds":
                raise GateError(f"{dataset} pair {index} lacks final end-to-end timing")
            components_a = report.get("quality_components_a")
            components_b = report.get("quality_components_b")
            if not isinstance(components_a, dict) or not isinstance(components_b, dict):
                raise GateError(f"{dataset} pair {index} lacks quality components")
            required = QUALITY_COMPONENTS[dataset]
            if not required.issubset(components_a) or not required.issubset(components_b):
                raise GateError(f"{dataset} pair {index} lacks side quality metrics")
            for name in required:
                if not (_finite(components_a[name]) and _finite(components_b[name])):
                    raise GateError(f"{dataset} pair {index} has non-finite {name}")
                if float(components_b[name]) + 1e-12 < float(components_a[name]):
                    raise GateError(f"{dataset} pair {index} regresses {name}")
            target_name, target_floor = PRIMARY[dataset]
            if float(components_b[target_name]) < target_floor:
                raise GateError(f"{dataset} pair {index} misses primary target {target_name}")
            for name, floor in floors[dataset].items():
                if float(components_b[name]) < floor:
                    raise GateError(f"{dataset} pair {index} misses historical floor {name}")
                if float(components_b[name]) + 1e-12 < float(components_a[name]):
                    raise GateError(f"{dataset} pair {index} regresses {name}")
            speeds = report.get("formal_speedup_of_a_over_b") or {}
            for name in ("p50_ratio", "p95_ratio"):
                if not _finite(speeds.get(name)) or float(speeds[name]) < 100.0:
                    raise GateError(f"{dataset} pair {index} misses 100x {name}")
            report["case_regressions"] = _case_regressions(baseline, candidate)
            reports.append(report)
            try:
                quality_path = Path(str(quality_declared[index - 1])).expanduser().resolve()
            except (TypeError, ValueError) as exc:
                raise GateError(f"{dataset} quality reference {index} path is required") from exc
            if quality_path in (baseline, candidate):
                raise GateError(f"{dataset} quality reference {index} reuses a paired run")
            all_paths.append(quality_path)
            quality_manifest = _manifest(quality_path)
            metadata.append((dataset, "quality", quality_path, quality_manifest))
            q_report = comparator(quality_path, candidate)
            if not isinstance(q_report, dict):
                raise GateError(f"{dataset} quality reference {index} comparator output malformed")
            q_report = dict(q_report)
            if q_report.get("formal_eligibility") != "eligible":
                raise GateError(f"{dataset} quality reference {index} is not formally eligible: "
                                + ";".join(map(str, q_report.get("formal_rejection_reasons", []))))
            if q_report.get("scope_eligibility") != "eligible":
                raise GateError(f"{dataset} quality reference {index} is not final-scope eligible: "
                                + ";".join(map(str, q_report.get("scope_rejection_reasons", []))))
            if q_report.get("latency_metric") != "end_to_end_seconds":
                raise GateError(f"{dataset} quality reference {index} lacks final end-to-end timing")
            q_components = q_report.get("quality_components_a")
            f_components = q_report.get("quality_components_b")
            if not isinstance(q_components, dict) or not isinstance(f_components, dict):
                raise GateError(f"{dataset} quality reference {index} lacks quality components")
            if not QUALITY_COMPONENTS[dataset].issubset(q_components):
                raise GateError(f"{dataset} quality reference {index} lacks required metrics")
            for name in QUALITY_COMPONENTS[dataset]:
                if not (_finite(q_components[name]) and _finite(f_components.get(name))):
                    raise GateError(f"{dataset} quality reference {index} has non-finite {name}")
                if float(f_components[name]) + 1e-12 < float(q_components[name]):
                    raise GateError(f"{dataset} candidate regresses frozen quality reference {name}")
            q_report["round"] = index
            q_report["quality_reference"] = str(quality_path)
            q_reports.append(q_report)
        pair_reports[dataset] = reports
        quality_reports[dataset] = q_reports

    if len(set(all_paths)) != len(all_paths):
        raise GateError("run paths overlap or repeat across declared pairs")
    signatures: dict[str, Path] = {}
    for path in all_paths:
        signature = _run_signature(path)
        if signature is None:
            continue
        previous = signatures.get(signature)
        if previous is not None:
            raise GateError(
                f"duplicate run evidence: {path} is byte-identical to {previous}"
            )
        signatures[signature] = path
    products: dict[str, set[str]] = {"baseline": set(), "candidate": set(), "quality": set()}
    drivers: set[str] = set()
    for _, side, path, manifest in metadata:
        product = manifest.get("product_hash") or manifest.get("working_tree_patch_hash")
        driver = manifest.get("runner_hash")
        if not isinstance(product, str) or not product:
            raise GateError(f"product hash missing: {path}")
        if not isinstance(driver, str) or not driver:
            raise GateError(f"runner hash missing: {path}")
        products[side].add(product)
        drivers.add(driver)
        if manifest.get("model") != "deepseek-flash":
            raise GateError(f"non-Flash model in manifest: {path}")
        if manifest.get("cache_mode") != "fresh" or manifest.get("prepared_before_timing") is not True:
            raise GateError(f"run is not fresh/prepared: {path}")
    if len(products["baseline"]) != 1 or len(products["candidate"]) != 1:
        raise GateError("baseline/candidate product hashes are not frozen across the suite")
    if products["baseline"] == products["candidate"]:
        raise GateError("baseline and candidate product hashes are identical")
    if len(products["quality"]) != 1:
        raise GateError("quality reference product hash is not frozen across the suite")
    if len(drivers) != 1:
        raise GateError("runner/driver hash is not frozen across the suite")
    frozen_switches = set()
    for _, _, path, manifest in metadata:
        switches = _switches(manifest)
        if switches is None:
            raise GateError(f"benchmark switches missing: {path}")
        frozen_switches.add(json.dumps(switches, sort_keys=True, ensure_ascii=False))
    if len(frozen_switches) != 1:
        raise GateError("benchmark switches are not frozen across the suite")
    for dataset in ("bird", "insight"):
        # The formal comparator enforces the final weighted scope. Re-check the
        # unique count here so BIRD's 500 rows cannot silently become 500 unique
        # rows or a smaller sample.
        for report in pair_reports[dataset]:
            for scope_name in ("planned_scope_a", "planned_scope_b"):
                scope = report.get(scope_name) or {}
                if scope.get("unique_count") != EXPECTED_UNIQUE[dataset] or scope.get("weighted_count") != EXPECTED_WEIGHTED[dataset]:
                    raise GateError(f"{dataset} final scope denominator is incomplete")
    for report in pair_reports["ddr"]:
        _ddr_denominators(Path(report["baseline"]))
        _ddr_denominators(Path(report["candidate"]))
    for report in quality_reports["ddr"]:
        _ddr_denominators(Path(report["quality_reference"]))

    return {
        "status": "offline-gate-pass-manual-review-required",
        "passed": True,
        "datasets": DATASETS,
        "rounds_per_dataset": ROUNDS,
        "pair_reports": pair_reports,
        "quality_reference_reports": quality_reports,
        "frozen_products": {key: sorted(value) for key, value in products.items()},
        "frozen_runner": sorted(drivers),
        "manual_checks_required": [
            "Compute paired one-sided 95% confidence bounds over the declared full runs.",
            "Audit actual API service/model revision and returned model identities.",
            "Review permissions, evidence provenance, and all 849 DDR question traces.",
            "Report throughput, cold start, update latency, failures, and cost separately.",
            "Combine the three dataset results only after all three gates pass.",
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="benchmarks.acceptance")
    parser.add_argument("declaration", type=Path,
                        help="JSON file declaring three pairs and three frozen quality references per dataset")
    args = parser.parse_args(argv)
    try:
        result = evaluate_suite(_read_json(args.declaration))
    except GateError as exc:
        print(json.dumps({"status": "offline-gate-failed", "passed": False,
                          "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
