from benchmarks.runner.raw_tools import _query_key, _should_summarize_raw_sql


def test_raw_summary_is_limited_to_ddr():
    assert _should_summarize_raw_sql("financial_research", "SELECT 1") is True
    assert _should_summarize_raw_sql("sql_query", "SELECT 1") is False
    assert _should_summarize_raw_sql("data_analysis", "SELECT 1") is False
    assert _should_summarize_raw_sql("financial_research", "SELECT DISTINCT x FROM t") is False


def test_query_key_preserves_sql_text_and_limit():
    assert _query_key(" SELECT  1;\n", 20) != _query_key("select 1", 20)
    assert _query_key("select 1", 20) != _query_key("select 1", 21)
    assert _query_key("select 1", 0) == ("select 1", 100)


def test_ontology_query_emits_model_insight_for_financial_research(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.runtime.langgraph_runtime import LangGraphRuntime
    from benchmarks.runner.raw_tools import FullRuntimeWithRawTools

    def fake_super(_self, _context, _events, _call):
        return {
            "descriptor_id": "query:ontology-1",
            "outcome": "read",
            "payload": {"item_count": 2, "items": [
                {"row_data": {"cik": "1467858", "fact_name": "Revenues", "fact_value": 1}},
                {"row_data": {"cik": "1467858", "fact_name": "NetIncomeLoss", "fact_value": 2}},
            ]},
        }

    calls = []
    runtime = FullRuntimeWithRawTools.__new__(FullRuntimeWithRawTools)
    runtime._caller_info = {}
    runtime._name_to_descriptor = {
        "query_ontology_1": {"descriptor_id": "query:ontology-1", "capability": "read_instances"},
    }
    runtime.caller = lambda info, messages, tools: calls.append(messages) or {
        "content": "Revenues and net income were returned for CIK 1467858.",
        "model": "deepseek-flash",
    }
    context = SimpleNamespace(turn_id="turn-1", extra={"task_kind": "financial_research"})
    events = []
    with patch.object(LangGraphRuntime, "_execute_tool_call", fake_super):
        result = runtime._execute_tool_call(
            context, events,
            {"name": "query_ontology_1", "arguments_json": '{"query":"1467858","limit":20}'},
        )
    assert result["payload"]["item_count"] == 2
    assert len(calls) == 1
    insights = [event for event in events if event.event_type == "insight_generated"]
    assert len(insights) == 1
    assert insights[0].payload["descriptor_id"] == "query:ontology-1"
    assert "query:ontology-1" in insights[0].payload["query"]
    assert "Revenues" in insights[0].payload["insight"]


def test_ontology_query_insight_is_disabled_for_other_tasks(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import patch

    from app.runtime.langgraph_runtime import LangGraphRuntime
    from benchmarks.runner.raw_tools import FullRuntimeWithRawTools

    def fake_super(_self, _context, _events, _call):
        return {"descriptor_id": "query:ontology-1", "outcome": "read",
                "payload": {"item_count": 1, "items": [{"row_data": {"x": 1}}]}}

    calls = []
    runtime = FullRuntimeWithRawTools.__new__(FullRuntimeWithRawTools)
    runtime._caller_info = {}
    runtime._name_to_descriptor = {
        "query_ontology_1": {"descriptor_id": "query:ontology-1", "capability": "read_instances"},
    }
    runtime.caller = lambda *args: calls.append(args) or {"content": "should not run"}
    context = SimpleNamespace(turn_id="turn-1", extra={"task_kind": "data_analysis"})
    events = []
    with patch.object(LangGraphRuntime, "_execute_tool_call", fake_super):
        runtime._execute_tool_call(
            context, events,
            {"name": "query_ontology_1", "arguments_json": "{}"},
        )
    assert calls == []
    assert not [event for event in events if event.event_type == "insight_generated"]
