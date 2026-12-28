"""Run manifest: environment facts that pin a run to the exact product state."""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .common import sha256_bytes, sha256_file

RUNNER_DIR = Path(__file__).resolve().parent

# These are outside the BENCH namespace but change the published benchmark
# input or the runtime/scorer behavior. Keep the list explicit so arbitrary
# process variables are never copied into a persisted manifest.
_BEHAVIOR_ENV_KEYS = frozenset({
    "OPENAI_TIMEOUT",
    "G_EVAL_MAX_RETRIES",
    "ONTEXUS_ONTOLOGY_BIRD_ROWS_PER_TABLE",
    "ONTEXUS_SQL_PLAN",
    "ONTEXUS_FINANCIAL_EVIDENCE",
    "ONTEXUS_ANALYSIS_EVIDENCE",
})
_BENCHMARK_ENV_KEYS = frozenset({
    "ONTEXUS_BENCH_API_BASE",
    "ONTEXUS_BENCH_BIRD_DB_ROOT",
    "ONTEXUS_BENCH_BIRD_JSON",
    "ONTEXUS_BENCH_DATABASE_URL",
    "ONTEXUS_BENCH_DDR_DB",
    "ONTEXUS_BENCH_DDR_EVIDENCE",
    "ONTEXUS_BENCH_DDR_IDS",
    "ONTEXUS_BENCH_DDR_QA",
    "ONTEXUS_BENCH_ENTITY_FIELDS",
    "ONTEXUS_BENCH_EVO_ROOT",
    "ONTEXUS_BENCH_FACET_PREFETCH",
    "ONTEXUS_BENCH_INSIGHT_BRANCH_DEPTH",
    "ONTEXUS_BENCH_INSIGHT_CSV_DIR",
    "ONTEXUS_BENCH_INSIGHT_JSON_DIR",
    "ONTEXUS_BENCH_INSIGHT_MAX_QUESTIONS",
    "ONTEXUS_BENCH_INSIGHT_MAX_ROUNDS",
    "ONTEXUS_BENCH_INSIGHTBENCH_DIR",
    "ONTEXUS_BENCH_JUDGE_DEPS",
    "ONTEXUS_BENCH_MAX_ROUNDS",
    "ONTEXUS_BENCH_MODEL",
    "ONTEXUS_BENCH_ONTOLOGY_ONLY",
    "ONTEXUS_BENCH_RELATION_JOINS",
    "ONTEXUS_BENCH_SANDBOX_EXTRA_READ",
    "ONTEXUS_BENCH_SQLITE_TIMEOUT_S",
    "ONTEXUS_BENCH_SQL_HINT",
    "ONTEXUS_BENCH_SQL_PLAN",
    "ONTEXUS_BENCH_WORKDIR",
    "ONTEXUS_BENCH_WORKERS",
    "ONTEXUS_BENCH_PYTHON",
    "ONTEXUS_BENCH_DATA_ROOT",
})
_SECRET_ENV_KEYS = frozenset({
    "DEEPSEEK_API_KEY",
    "AGENT_API_KEY",
    "EVAL_API_KEY",
    "ENCRYPTION_KEY",
})
_SECRET_ENV_PARTS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL",
                     "PRIVATE", "COOKIE", "AUTH")


def _git(path: Path, *args: str) -> str:
    try:
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()
    except Exception:
        return ""


def git_head(repo_root: Path) -> str:
    return _git(repo_root, "rev-parse", "HEAD") or "unknown"


def working_tree_patch_hash(repo_root: Path) -> str:
    """Hash tracked diffs and the contents of untracked product files.

    A filename-only untracked-file hash lets a checkpoint survive a source
    change when the file name is unchanged.  The runner is deliberately
    conservative here: every non-ignored untracked file is included by name
    and bytes, so a resume cannot silently cross an untracked product build.
    """
    h = hashlib.sha256()
    diff = subprocess.run(["git", "-C", str(repo_root), "diff", "HEAD"],
                          capture_output=True)
    h.update(diff.stdout or b"")
    untracked = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--others", "--exclude-standard"],
        capture_output=True, text=True)
    for name in sorted((untracked.stdout or "").splitlines()):
        path = repo_root / name
        h.update(name.encode())
        h.update(b"\0")
        try:
            if path.is_file():
                h.update(path.read_bytes())
            else:
                h.update(b"<missing>")
        except OSError:
            h.update(b"<unreadable>")
    return h.hexdigest()


def runner_hash() -> str:
    """Hash of the runner source so two harness revisions never share a run."""
    h = hashlib.sha256()
    for path in sorted(RUNNER_DIR.rglob("*.py")):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    return h.hexdigest()


def _path_content_hash(path: Path) -> str:
    """Hash a dataset file or directory, including relative file names."""
    h = hashlib.sha256()
    if path.is_file():
        return sha256_file(path)
    if not path.is_dir():
        h.update(f"<missing>:{path}".encode())
        return h.hexdigest()
    for child in sorted((item for item in path.rglob("*") if item.is_file()),
                        key=lambda item: item.relative_to(path).as_posix()):
        relative = child.relative_to(path).as_posix()
        h.update(relative.encode())
        h.update(b"\0")
        try:
            h.update(sha256_file(child).encode())
        except OSError:
            h.update(b"<unreadable>")
    return h.hexdigest()


def dataset_content_hashes(dataset_paths: dict[str, str]) -> dict[str, str]:
    """Return content hashes for real benchmark inputs.

    Adapter hashes cover the canonical question/database files.  These
    additional hashes cover directory-backed inputs (for example BIRD's
    SQLite directory and Insight's CSV/JSON trees), preventing reuse when a
    non-canonical data file changes.  Runtime/judge installation roots are
    intentionally excluded because they are environment dependencies rather
    than benchmark data.
    """
    excluded = {"evo_root", "judge_deps"}
    return {
        key: _path_content_hash(Path(value))
        for key, value in sorted(dataset_paths.items())
        if value and key not in excluded
    }


def _source_tree_hash(path: Path) -> str:
    """Hash source files in an external evaluator tree.

    The runner hash covers our adapter and scorer shim.  The official
    evaluator is loaded from ``evo_root`` and ``judge_deps`` and must be
    pinned separately.  Bytecode, caches, and data files are excluded because
    they are generated artifacts rather than scoring logic.
    """
    h = hashlib.sha256()
    if not path.exists():
        h.update(f"<missing>:{path}".encode())
        return h.hexdigest()
    files = [path] if path.is_file() else [
        child for child in path.rglob("*")
        if child.is_file() and "__pycache__" not in child.parts
        and child.suffix in {".py", ".json", ".yaml", ".yml", ".toml"}
    ]
    for child in sorted(files, key=lambda item: item.relative_to(path).as_posix()
                       if path.is_dir() else item.name):
        name = child.relative_to(path).as_posix() if path.is_dir() else child.name
        h.update(name.encode())
        h.update(b"\0")
        try:
            h.update(child.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
    return h.hexdigest()


def evaluator_code_hashes(dataset_paths: dict[str, str]) -> dict[str, str]:
    """Return hashes for the external official evaluator source trees."""
    result: dict[str, str] = {}
    for name in ("evo_root", "judge_deps"):
        value = dataset_paths.get(name)
        if value:
            result[name] = _source_tree_hash(Path(value))
    return result


def _safe_environment_value(key: str, value: str) -> str:
    upper = key.upper()
    if any(part in upper for part in _SECRET_ENV_PARTS):
        return "<set>" if value else "<unset>"
    if key.endswith("_URL") or key.endswith("_URI") or key.endswith("_BASE"):
        try:
            parsed = urlsplit(value)
            if parsed.scheme and parsed.netloc:
                # Drop user-info and query parameters, which frequently carry
                # passwords or access tokens.  Preserve the endpoint identity.
                host = parsed.hostname or ""
                if parsed.port:
                    host = f"{host}:{parsed.port}"
                return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
        except ValueError:
            return "<invalid-url>"
        # Also handle libpq-style DSNs, which are not URLs but may contain
        # ``password=`` or ``token=`` fields.
        return re.sub(
            r"(?i)(password|passwd|token|secret|api[_-]?key)=([^\s]+)",
            r"\1=<redacted>", value,
        )
    return value


def benchmark_switches(environ: dict[str, str] | None = None) -> dict[str, str]:
    """Capture benchmark and runtime switches without persisting secrets."""
    values = os.environ if environ is None else environ
    switches: dict[str, str] = {}
    for key, value in sorted(values.items()):
        if not (key in _BENCHMARK_ENV_KEYS or key in _BEHAVIOR_ENV_KEYS
                or key in _SECRET_ENV_KEYS):
            continue
        switches[key] = _safe_environment_value(key, value)
    return switches


def build_manifest(*, repo_root: Path, dataset: str, model: str, api_base: str,
                   max_rounds: int, workers: int, dataset_hashes: dict[str, str],
                   database_url: str | None, dataset_paths: dict[str, str],
                   product_hash: str | None = None,
                   switches: dict[str, str] | None = None,
                   evaluator_hashes: dict[str, str] | None = None) -> dict[str, Any]:
    product_hash = product_hash or working_tree_patch_hash(repo_root)
    switches = dict(switches or benchmark_switches())
    evaluator_hashes = dict(evaluator_hashes or evaluator_code_hashes(dataset_paths))
    scorer_name = {
        "bird": "bird.execution_accuracy.v1",
        "insight": "insightbench.g_eval.v1",
        "ddr": "ddr_10k.entity_scorer.v1",
    }.get(dataset, f"{dataset}.scorer.v1")
    # These values describe the evaluator and external resources.  The
    # product hash is deliberately kept as provenance and is not a pairing
    # requirement in compare.py because quality runs are expected to differ
    # in product code.
    comparison_contract = {
        "version": 1,
        "scorer": scorer_name,
        "judge_model": model if dataset in {"insight", "ddr"} else None,
        "judge_api_base": (
            _safe_environment_value("ONTEXUS_BENCH_API_BASE", api_base)
            if dataset in {"insight", "ddr"} else None
        ),
        "resources": {
            "database_endpoint": _safe_environment_value(
                "ONTEXUS_BENCH_DATABASE_URL", database_url or ""
            ),
            "evo_root": dataset_paths.get("evo_root") or "",
            "judge_deps": dataset_paths.get("judge_deps") or "",
        },
        "evaluator_code_hashes": evaluator_hashes,
    }
    return {
        "git_head": git_head(repo_root),
        "working_tree_patch_hash": product_hash,
        "product_hash": product_hash,
        "runner_hash": runner_hash(),
        "dataset": dataset,
        "dataset_hashes": dataset_hashes,
        "dataset_paths": dataset_paths,
        "evaluator_code_hashes": evaluator_hashes,
        "benchmark_switches": switches,
        "comparison_contract": comparison_contract,
        "model": model,
        "api_base": _safe_environment_value("ONTEXUS_BENCH_API_BASE", api_base),
        "max_rounds": max_rounds,
        "workers": workers,
        "env": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "database_url": _safe_environment_value(
                "ONTEXUS_BENCH_DATABASE_URL", database_url or ""
            ),
            "deepseek_api_key_present": bool(os.environ.get("DEEPSEEK_API_KEY")),
        },
    }


def config_fingerprint(*, dataset: str, model: str, api_base: str, max_rounds: int,
                       runner: str, dataset_hashes: dict[str, str],
                       product_hash: str = "",
                       switches: dict[str, str] | None = None,
                       evaluator_hashes: dict[str, str] | None = None) -> str:
    """Stable key used to decide whether a cached case is reusable on resume."""
    h = hashlib.sha256()
    payload = {
        "dataset": dataset,
        "model": model,
        "api_base": api_base,
        "max_rounds": max_rounds,
        "runner": runner,
        "dataset_hashes": dict(sorted(dataset_hashes.items())),
        "product_hash": product_hash,
        "switches": dict(sorted((switches or {}).items())),
        "evaluator_hashes": dict(sorted((evaluator_hashes or {}).items())),
    }
    h.update(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
    return h.hexdigest()
