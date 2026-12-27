"""Manifest hashing: stable runner hash, env fingerprint."""
from __future__ import annotations

import re
import json

from benchmarks.runner.config import REPO_ROOT
from benchmarks.runner.manifest import (
    benchmark_switches,
    build_manifest,
    config_fingerprint,
    evaluator_code_hashes,
    git_head,
    runner_hash,
    working_tree_patch_hash,
)


def test_git_head_is_a_commit_or_unknown():
    head = git_head(REPO_ROOT)
    assert head == "unknown" or re.fullmatch(r"[0-9a-f]{40}", head)


def test_working_tree_patch_hash_is_sha256():
    value = working_tree_patch_hash(REPO_ROOT)
    assert re.fullmatch(r"[0-9a-f]{64}", value)


def test_runner_hash_is_stable():
    assert runner_hash() == runner_hash()
    assert re.fullmatch(r"[0-9a-f]{64}", runner_hash())


def test_config_fingerprint_changes_with_model():
    base = dict(dataset="bird", model="deepseek-flash", api_base="https://api.deepseek.com",
                max_rounds=30, runner="abc", dataset_hashes={})
    a = config_fingerprint(**base)
    b = config_fingerprint(**{**base, "model": "deepseek-v4-pro"})
    assert a != b
    assert re.fullmatch(r"[0-9a-f]{64}", a)


def test_config_fingerprint_changes_with_evaluator_source():
    base = dict(dataset="bird", model="deepseek-flash", api_base="https://api.deepseek.com",
                max_rounds=30, runner="abc", dataset_hashes={})
    a = config_fingerprint(**base, evaluator_hashes={"evo_root": "a"})
    b = config_fingerprint(**base, evaluator_hashes={"evo_root": "b"})
    assert a != b


def test_benchmark_switches_include_non_bench_behavior_and_redact_secrets():
    switches = benchmark_switches({
        "ONTEXUS_BENCH_ONTOLOGY_ONLY": "1",
        "ONTEXUS_BENCH_SQL_PLAN": "1",
        "ONTEXUS_ONTOLOGY_BIRD_ROWS_PER_TABLE": "2000",
        "ONTEXUS_SQL_PLAN": "1",
        "OPENAI_TIMEOUT": "60",
        "DEEPSEEK_API_KEY": "secret-value",
        "ONTEXUS_PRIVATE_TEST_VALUE": "do-not-persist",
        "ONTEXUS_BENCH_DATABASE_URL": "postgresql://user:password@example.test:5432/db?token=x",
    })
    assert switches["ONTEXUS_BENCH_ONTOLOGY_ONLY"] == "1"
    assert switches["ONTEXUS_ONTOLOGY_BIRD_ROWS_PER_TABLE"] == "2000"
    assert switches["ONTEXUS_SQL_PLAN"] == "1"
    assert switches["OPENAI_TIMEOUT"] == "60"
    assert switches["DEEPSEEK_API_KEY"] == "<set>"
    assert switches["ONTEXUS_BENCH_DATABASE_URL"] == "postgresql://example.test:5432/db"
    assert "password" not in repr(switches)
    assert "ONTEXUS_PRIVATE_TEST_VALUE" not in switches


def test_manifest_serialization_redacts_endpoint_credentials(tmp_path):
    manifest = build_manifest(
        repo_root=REPO_ROOT,
        dataset="insight",
        model="deepseek-flash",
        api_base="https://api.example.test/v1?api_key=api-secret",
        max_rounds=1,
        workers=1,
        dataset_hashes={},
        database_url="postgresql://runner:db-secret@example.test:5432/bench?token=url-secret",
        dataset_paths={},
        product_hash="p",
        switches={},
        evaluator_hashes={},
    )
    serialized = json.dumps(manifest, sort_keys=True)
    assert "db-secret" not in serialized
    assert "url-secret" not in serialized
    assert "api-secret" not in serialized
    assert manifest["env"]["database_url"] == "postgresql://example.test:5432/bench"
    assert manifest["comparison_contract"]["judge_api_base"] == "https://api.example.test/v1"


def test_evaluator_code_hashes_pin_external_source_trees(tmp_path):
    evo = tmp_path / "evo"
    deps = tmp_path / "deps"
    (evo / "benchmarks").mkdir(parents=True)
    deps.mkdir()
    (evo / "benchmarks" / "score.py").write_text("score = 1\n")
    (deps / "judge.py").write_text("judge = 1\n")
    first = evaluator_code_hashes({"evo_root": str(evo), "judge_deps": str(deps)})
    (evo / "benchmarks" / "score.py").write_text("score = 2\n")
    second = evaluator_code_hashes({"evo_root": str(evo), "judge_deps": str(deps)})
    assert first["evo_root"] != second["evo_root"]
    assert first["judge_deps"] == second["judge_deps"]


def test_configure_api_base_reaches_harness_options(monkeypatch):
    from benchmarks.runner import bridge

    monkeypatch.setattr(bridge, "_DEFAULT_HARNESS", None)
    monkeypatch.setattr(bridge, "DEFAULT_API_BASE", "https://api.deepseek.com")
    bridge.configure(api_base="http://127.0.0.1:18375/full-bird")
    assert bridge._harness_options()["api_base"] == "http://127.0.0.1:18375/full-bird"
