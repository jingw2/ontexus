"""Official scorer wrappers.

Each scorer runs after generation only, and every call is kept inside the
adapter's ``scoring`` timer. The evo scorers import a top-level ``benchmarks``
package that collides with this harness's own package, so they are imported
under a temporary sys.path/sys.modules swap and the originals are restored
afterwards.
"""
from __future__ import annotations

import contextlib
import sys
import threading
from pathlib import Path
from typing import Any

from .common import sha256_file

# Scorer modules swap sys.path/sys.modules entries; serialize every call so
# worker threads never import while another thread has swapped the package.
_SCORER_LOCK = threading.RLock()


def _locked(fn):
    def wrapper(*args, **kwargs):
        with _SCORER_LOCK:
            return fn(*args, **kwargs)
    return wrapper


@contextlib.contextmanager
def _evo_benchmarks(evo_root: Path):
    saved_modules: dict[str, Any] = {}
    for name in [k for k in list(sys.modules) if k == "benchmarks" or k.startswith("benchmarks.")]:
        saved_modules[name] = sys.modules.pop(name)
    saved_path = list(sys.path)
    sys.path[:] = [p for p in sys.path if not (Path(p) / "benchmarks" / "runner").is_dir()]
    sys.path.insert(0, str(evo_root))
    try:
        yield
    finally:
        for name in list(sys.modules):
            if name == "benchmarks" or name.startswith("benchmarks."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        sys.path[:] = saved_path


@_locked
def score_bird(predicted: str, gold: str, db_path: str, evo_root: Path) -> tuple[bool, float | None, str]:
    """Official public BIRD scorer, after generation only."""
    try:
        with _evo_benchmarks(evo_root):
            from benchmarks.bird.run_evaluation import evaluate_sql
            ex, ves = evaluate_sql(predicted, gold, str(db_path))
        return bool(ex), float(ves), ""
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"


_INSIGHT_MODULES: dict[str, Any] = {}


@_locked
def score_insight(pred_insights: list[str], pred_summary: str,
                  gold_insights: list[str], gold_summary: str,
                  evo_root: Path, judge_deps: Path | None, model: str,
                  score_name: str = "g_eval",
                  api_base: str = "https://api.deepseek.com") -> tuple[float, float, str]:
    """Official InsightBench G-Eval scorer, pinned to the DeepSeek endpoint."""
    import os

    # Keep HF/evaluate module caches isolated per process so concurrent
    # scorer processes cannot corrupt each other's Arrow extension cache.
    cache_root = Path(os.environ.get(
        "ONTEXUS_BENCH_EVAL_CACHE", str(Path.home() / ".cache" / "ontexus-bench-eval")
    )) / f"p{os.getpid()}"
    cache_root.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(cache_root / "hf"))
    os.environ.setdefault("HF_MODULES_CACHE", str(cache_root / "modules"))
    os.environ.setdefault("HF_DATASETS_CACHE", str(cache_root / "datasets"))
    # A stalled judge HTTP request must fail fast and retry, not hold a worker
    # for the library's 300 s default plus five retries.
    os.environ.setdefault("OPENAI_TIMEOUT", "60")
    os.environ.setdefault("G_EVAL_MAX_RETRIES", "2")
    os.environ["AGENT_API_KEY"] = os.environ.get("DEEPSEEK_API_KEY", "")
    os.environ["AGENT_BASE_URL"] = api_base
    os.environ["EVAL_API_KEY"] = os.environ.get("DEEPSEEK_API_KEY", "")
    os.environ["EVAL_BASE_URL"] = api_base
    os.environ["EVAL_MODEL_NAME"] = model
    insightbench_path = evo_root / "benchmarks" / "insightbench"
    module_key = str(insightbench_path)
    try:
        if module_key not in _INSIGHT_MODULES:
            with _SCORER_LOCK:
                if module_key not in _INSIGHT_MODULES:
                    saved_path = list(sys.path)
                    try:
                        if judge_deps and judge_deps.is_dir():
                            sys.path.insert(0, str(judge_deps))
                        sys.path.insert(0, str(insightbench_path))
                        from insightbench import benchmarks
                        from insightbench.utils import eval_utils

                        timeout = float(os.environ.get("OPENAI_TIMEOUT", "60"))

                        def _client_with_timeout():
                            import httpx
                            from openai import OpenAI

                            kwargs = {
                                "api_key": eval_utils._get_eval_api_key(),
                                "timeout": timeout,
                                "max_retries": 2,
                                "http_client": httpx.Client(
                                    verify=eval_utils._get_verify_ssl(),
                                    trust_env=False,
                                    timeout=timeout,
                                ),
                            }
                            base_url = eval_utils._get_eval_base_url()
                            if base_url:
                                kwargs["base_url"] = base_url
                            return OpenAI(**kwargs)

                        eval_utils._create_openai_client = _client_with_timeout
                    finally:
                        sys.path[:] = saved_path
                    _INSIGHT_MODULES[module_key] = benchmarks
        benchmarks = _INSIGHT_MODULES[module_key]
        score_insights = float(benchmarks.evaluate_insights(pred_insights, gold_insights, score_name=score_name))
        score_summary = float(benchmarks.evaluate_summary(pred_summary, gold_summary, score_name=score_name))
        return score_insights, score_summary, ""
    except Exception as exc:
        return 0.0, 0.0, f"{type(exc).__name__}: {exc}"


@_locked
def score_ddr(entity_id: str, run_root: Path, qa_path: Path, evo_root: Path,
              model: str, api_base: str = "https://api.deepseek.com") -> dict[str, Any]:
    """Official DDR-Bench 10-K evaluator, after generation only."""
    import os
    import time

    import httpx

    api = api_base.rstrip("/") + "/chat/completions"
    key = os.environ.get("DEEPSEEK_API_KEY", "")
    try:
        with _evo_benchmarks(evo_root):
            from benchmarks.ddr_10k.evaluate import UnifiedEvaluator

            class FixedEvaluator(UnifiedEvaluator):
                def __init__(self) -> None:
                    super().__init__(scenario="10k", vllm_url=api, provider="vllm",
                                     openai_model=model, openai_api_key=key,
                                     max_retries=3, retry_delay=1.0, eval_max_tokens=4096,
                                     eval_temperature=0.0)
                    self.judge_calls = 0
                    self.judge_failures = 0

                def call_vllm_api(self, messages: list[dict[str, str]], max_tokens: int = 4096) -> str:
                    payload = {"model": model, "messages": messages, "max_tokens": max_tokens,
                               "temperature": 0, "thinking": {"type": "disabled"}, "stream": False}
                    last = ""
                    for attempt in range(self.max_retries):
                        self.judge_calls += 1
                        try:
                            response = httpx.post(api, json=payload,
                                                  headers={"Authorization": f"Bearer {key}",
                                                           "Content-Type": "application/json"},
                                                  timeout=180)
                            response.raise_for_status()
                            return str(response.json()["choices"][0]["message"].get("content") or "").strip()
                        except Exception as exc:
                            last = f"{type(exc).__name__}: {exc}"
                            if attempt + 1 < self.max_retries:
                                time.sleep(2 ** attempt)
                    self.judge_failures += 1
                    return ""

            evaluator = FixedEvaluator()
            qa_map = evaluator.load_qa_data(str(qa_path))
            logs_map = evaluator.load_logs_data(str(run_root))
            key_id = str(entity_id)
            if key_id not in qa_map:
                return {"error": "missing_qa", "entity_id": key_id}
            if key_id not in logs_map:
                return {"error": "runtime_artifacts_not_found", "entity_id": key_id,
                        "run_root": str(run_root)}
            entity = evaluator._evaluate_one_entity(key_id, qa_map[key_id], logs_map[key_id])
            if entity is None:
                return {"error": "evaluator_skipped", "entity_id": key_id}
            return {"entity_id": key_id, "summary": entity.get("summary", {}),
                    "entity_result": entity,
                    "judge_calls": evaluator.judge_calls, "judge_failures": evaluator.judge_failures}
    except Exception as exc:
        return {"entity_id": str(entity_id), "error": f"{type(exc).__name__}: {exc}"}


def hash_file_or_none(path: Path | None) -> str:
    return sha256_file(path) if path and path.is_file() else ""
