"""Regression tests for the governed deterministic runtime path."""
from __future__ import annotations

import asyncio
import os
from unittest.mock import patch

from app.runtime.langgraph_adapter import assemble_turn_context
from app.runtime.langgraph_runtime import LangGraphRuntime
from app.services.data_access import DataBranch
from app.services.query_engine.fastpath import FastPathOutcome
from app.tasks.agent_turn import (
    _infer_production_task,
    _server_financial_evidence_enabled,
    _server_sql_plan_enabled,
)


def _context(**extra):
    return assemble_turn_context(
        turn_id="turn-fast",
        session_id="session-fast",
        agent_id="agent-fast",
        agent_version_id="version-fast",
        user_message="How many rows?",
        release_id="release-fast",
        model_config_version_id="model-version-fast",
        model_name="deepseek-flash",
        ontology_bindings=[{
            "ontology_id": "ontology-fast",
            "capabilities": ["read_instances"],
            "selected_tools": ["query:ontology-fast"],
        }],
        **extra,
    )


def test_adapter_allowlists_explicit_fast_path_metadata():
    context = assemble_turn_context(
        turn_id="turn-fast", session_id="session-fast", agent_id="agent-fast",
        agent_version_id="version-fast", user_message="How many rows?",
        task_kind="sql_query", task_input={"source": "published"},
    )

    assert context.extra["task_kind"] == "sql_query"
    assert context.extra["task_input"] == {"source": "published"}

    planned = assemble_turn_context(
        turn_id="turn-fast", session_id="session-fast", agent_id="agent-fast",
        agent_version_id="version-fast", user_message="How many rows?",
        task_kind="sql_query", sql_plan_guidance=True,
        task_input={"sql_plan_guidance": False},
    )
    assert planned.extra["sql_plan_guidance"] is True
    untrusted = assemble_turn_context(
        turn_id="turn-fast", session_id="session-fast", agent_id="agent-fast",
        agent_version_id="version-fast", user_message="How many rows?",
        task_kind="sql_query", task_input={"sql_plan_guidance": True},
    )
    assert "sql_plan_guidance" not in untrusted.extra
    financial = assemble_turn_context(
        turn_id="turn-fast", session_id="session-fast", agent_id="agent-fast",
        agent_version_id="version-fast", user_message="Analyze CIK 1467858",
        task_kind="financial_research", sql_plan_guidance=True,
    )
    assert "sql_plan_guidance" not in financial.extra

    invalid = assemble_turn_context(
        turn_id="turn-fast", session_id="session-fast", agent_id="agent-fast",
        agent_version_id="version-fast", user_message="How many rows?",
        task_kind="execute_arbitrary_code", task_input={"answer": "secret"},
    )
    assert "task_kind" not in invalid.extra
    assert "task_input" not in invalid.extra


def test_fastpath_completion_records_safe_model_metadata():
    calls = []

    def caller(info, messages, tools):
        calls.append((info, messages, tools))
        return {
            "content": "deterministic summary",
            "tool_calls": [],
            "model": "deepseek-flash-actual",
            "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        }

    runtime = LangGraphRuntime(db=None, caller=caller)
    runtime._caller_info = {"provider": "openai", "model": "deepseek-flash"}
    content = runtime._fastpath_complete(
        _context(), [{"role": "user", "content": "summarize"}], 128,
    )

    assert content == "deterministic summary"
    assert len(calls) == 1
    assert calls[0][2] == []
    assert runtime._fastpath_model_calls == [{
        "model": "deepseek-flash-actual",
        "requested_model": "deepseek-flash",
        "provider": "openai",
        "model_config_version_id": "model-version-fast",
        "max_tokens": 128,
        "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
        "elapsed_ms": runtime._fastpath_model_calls[0]["elapsed_ms"],
    }]


def test_fastpath_completion_passes_solver_budget_to_capable_caller():
    budgets = []

    def caller(info, messages, tools, *, max_tokens):
        budgets.append(max_tokens)
        return {"content": "ok", "model": "deepseek-flash-actual", "usage": {"total_tokens": 2}}

    runtime = LangGraphRuntime(db=None, caller=caller)
    runtime._caller_info = {"provider": "openai", "model": "deepseek-flash"}
    assert runtime._fastpath_complete(_context(), [], 280) == "ok"
    assert budgets == [280]


def test_worker_intent_inference_requires_exact_query_only_scope(monkeypatch):
    binding = {
        "ontology_id": "ontology-fast",
        "capabilities": ["read_instances"],
        "selected_tools": ["query:ontology-fast"],
    }
    infer = lambda selected=binding, message="请生成 SQL 查询订单数量": _infer_production_task(
        db=None, turn_id="turn-sql", user_message=message,
        ontology_bindings=[selected], release_id="release-sql",
    )
    assert infer() == ("sql_query", None)
    assert infer(message="请查询订单数量") == (None, None)
    assert infer(selected={**binding, "selected_tools": []}) == (None, None)
    assert infer(selected={**binding, "allowlists": {"fields": ["id"]}}) == (None, None)
    assert infer(selected={**binding, "selected_tools": ["query:ontology-fast", "action:ontology-fast"]}) == (None, None)
    assert infer(selected={**binding, "capabilities": ["read_instances", "action"]}) == (None, None)
    assert infer(selected={**binding, "enabled_categories": ["query", "action"]}) == (None, None)
    monkeypatch.delenv("ONTEXUS_SQL_PLAN", raising=False)
    monkeypatch.setenv("ONTEXUS_BENCH_SQL_PLAN", "1")
    assert _server_sql_plan_enabled() is False
    monkeypatch.setenv("ONTEXUS_SQL_PLAN", "true")
    assert _server_sql_plan_enabled() is True


def test_production_financial_intent_builds_server_owned_task_input_and_context():
    binding = {
        "ontology_id": "ontology-financial",
        "capabilities": ["read_instances"],
        "selected_tools": ["query:ontology-financial"],
    }
    # Production evidence is opt-in. This test exercises the trusted enabled
    # path explicitly instead of relying on a process-wide default.
    with patch.dict(os.environ, {"ONTEXUS_FINANCIAL_EVIDENCE": "1"}):
        kind, task_input = _infer_production_task(
            db=None,
            turn_id="turn-financial",
            user_message="Analyze the financials for company CIK 1467858.",
            ontology_bindings=[binding],
            release_id="release-financial",
        )
    assert kind == "financial_research"
    assert task_input == {
        "stage": "research", "mode": "model", "enabled": True,
        "entity_id": "1467858",
    }
    context = assemble_turn_context(
        turn_id="turn-financial", session_id="session-financial",
        agent_id="agent-financial", agent_version_id="version-financial",
        user_message="Analyze the financials for company CIK 1467858.",
        release_id="release-financial", ontology_bindings=[binding],
        task_kind=kind, task_input=task_input,
    )
    assert context.extra["task_kind"] == "financial_research"
    assert context.extra["task_input"] == task_input


def test_production_financial_evidence_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ONTEXUS_FINANCIAL_EVIDENCE", raising=False)
    assert _server_financial_evidence_enabled() is False


def test_production_financial_intent_supports_chinese_and_rejects_ambiguity():
    binding = {
        "ontology_id": "ontology-financial",
        "capabilities": ["read_instances"],
        "selected_tools": ["query:ontology-financial"],
    }
    kind, task_input = _infer_production_task(
        db=None, turn_id="turn-financial", release_id="release-financial",
        user_message="请分析 CIK为1467858 公司的财务状况。",
        ontology_bindings=[binding],
    )
    assert kind == "financial_research"
    assert task_input["entity_id"] == "1467858"
    assert _infer_production_task(
        db=None, turn_id="turn-financial", release_id="release-financial",
        user_message="Analyze CIK 1467858 and CIK 47111 financials.",
        ontology_bindings=[binding],
    ) == (None, None)
    assert _infer_production_task(
        db=None, turn_id="turn-financial", release_id="release-financial",
        user_message="Analyze the financials for CIK 1467858.",
        ontology_bindings=[binding], skill_bindings=[{"alias": "signed"}],
    ) == (None, None)
    assert _infer_production_task(
        db=None, turn_id="turn-financial", release_id="release-financial",
        user_message="Analyze the financials for CIK 1467858.",
        ontology_bindings=[binding], pending_approval=True,
    ) == (None, None)
    assert _infer_production_task(
        db=None, turn_id="turn-financial", release_id="release-financial",
        user_message="Analyze the financials for CIK 1467858.",
        ontology_bindings=[{**binding, "enabled_categories": ["action"]}],
    ) == (None, None)


def test_production_data_summary_stays_on_context_preserving_model_path():
    binding = {
        "ontology_id": "ontology-data",
        "capabilities": ["read_instances"],
        "selected_tools": ["query:ontology-data"],
    }
    assert _infer_production_task(
        db=None, turn_id="turn-data", release_id="release-data",
        user_message="Summarize the top findings and trends in this dataset.",
        ontology_bindings=[binding],
    ) == (None, None)


def test_unrestricted_fastpath_rejects_mixed_data_branches(monkeypatch):
    from app.services.query_engine import fastpath

    branches = [
        DataBranch("full", None, None, None, None),
        DataBranch("limited", None, frozenset({"name"}), None, None),
    ]
    monkeypatch.setattr("app.services.data_access.effective_data_branches", lambda *a, **k: branches)
    assert fastpath.has_unrestricted_read(object(), user_id="u", ontology_id="o") is False


def test_start_turn_prepares_and_resolves_before_fast_path(monkeypatch):
    order = []
    runtime = LangGraphRuntime(db=None, caller=lambda *_: {"content": "ok", "tool_calls": []})
    runtime._fastpath_model_calls.append({
        "model": "deepseek-flash", "requested_model": "deepseek-flash",
        "usage": None, "elapsed_ms": 0.1,
    })

    def prepare(context):
        order.append("prepare")
        runtime._bindings = [{"ontology_id": "ontology-fast"}]

    def resolve(context):
        order.append("resolve_pending")

    def fast_path(context):
        order.append("fast_path")
        return FastPathOutcome("answer", {"engine": "test"})

    monkeypatch.setattr(runtime, "_prepare", prepare)
    monkeypatch.setattr(runtime, "_resolve_pending_action", resolve)
    monkeypatch.setattr(runtime, "_try_fast_path", fast_path)

    events = asyncio.run(runtime.start_turn(_context()))

    assert order == ["prepare", "resolve_pending", "fast_path"]
    assert [event.event_type for event in events] == [
        "turn_started", "resolve_snapshot", "fast_path_used",
        "final_response", "turn_succeeded",
    ]


def test_production_financial_intent_enables_runtime_evidence_context(monkeypatch):
    monkeypatch.setenv("ONTEXUS_FINANCIAL_EVIDENCE", "1")
    runtime = LangGraphRuntime.__new__(LangGraphRuntime)
    runtime.db = object()
    runtime._bindings = [{
        "ontology_id": "ontology-financial",
        "capabilities": ["read_instances"],
        "selected_tools": ["query:ontology-financial"],
        "allowlists": {},
    }]
    runtime._release_by_ontology = {"ontology-financial": "release-financial"}
    runtime._owner_user_id = "user-financial"
    runtime._has_unresolved_approval = lambda _context: False
    runtime._validate_fastpath_snapshot = lambda _context, require_solver=True: True

    kind, task_input = _infer_production_task(
        db=None,
        turn_id="turn-financial",
        user_message="Analyze the financials for company CIK 1467858.",
        ontology_bindings=[{
            "ontology_id": "ontology-financial",
            "capabilities": ["read_instances"],
            "selected_tools": ["query:ontology-financial"],
        }],
        release_id="release-financial",
    )
    context = assemble_turn_context(
        turn_id="turn-financial", session_id="session-financial",
        agent_id="agent-financial", agent_version_id="version-financial",
        user_message="Analyze the financials for company CIK 1467858.",
        release_id="release-financial",
        ontology_bindings=[{
            "ontology_id": "ontology-financial",
            "capabilities": ["read_instances"],
            "selected_tools": ["query:ontology-financial"],
        }],
        task_kind=kind, task_input=task_input,
    )
    safe_context = {
        "data": [
            {"kind": "fact", "fact": "revenue", "value": 10.0, "unit": "USD",
             "period_end": "2024-12-31", "fiscal_year": 2024,
             "fiscal_period": "FY", "form": "10-K", "source_index": 1},
            {"kind": "fact", "fact": "net_income", "value": 2.0, "unit": "USD",
             "period_end": "2024-12-31", "fiscal_year": 2024,
             "fiscal_period": "FY", "form": "10-K", "source_index": 2},
        ],
        "coverage": {"evidence_count": 2, "reported_evidence_count": 2,
                     "source_tables": ["financial_facts"],
                     "covered_facts": ["net_income", "revenue"],
                     "covered_metrics": []},
    }
    monkeypatch.setattr("app.services.query_engine.fastpath.has_agent_run_grant", lambda *a, **k: True)
    monkeypatch.setattr("app.services.query_engine.fastpath.has_unrestricted_read", lambda *a, **k: True)
    monkeypatch.setattr("app.services.query_engine.fastpath.load_release_manifest", lambda *a, **k: {"entities": []})
    monkeypatch.setattr("app.services.query_engine.financial_research.build_research_context", lambda *a, **k: safe_context)
    events = []
    assert runtime._financial_research_context(context, events) is not None
    assert events and events[-1].payload["kind"] == "financial_evidence_context"
