"""Deterministic tabular findings and data-analysis fast-path stages."""
from __future__ import annotations

from types import SimpleNamespace
import re

import pandas as pd
import pytest

from app.services.query_engine import data_analysis
from app.services.query_engine.catalog import SchemaCatalog
from app.services.query_engine.fastpath import _data_analysis_solver


def _frame():
    rows = []
    for index in range(60):
        department = "Sales" if index % 2 == 0 else "Support"
        state = "Declined" if (department == "Support" and index % 4 == 1) else "Processed"
        rows.append({
            "department": department,
            "state": state,
            "amount": 100 + index * 10,
            "opened_at": f"2024-01-{(index % 28) + 1:02d} 09:00:00",
            "processed_date": f"2024-02-{(index % 28) + 1:02d} 09:00:00",
            "number": f"EXP{index:03d}",
        })
    return pd.DataFrame(rows)


def test_build_analysis_returns_ranked_findings_questions_and_summary():
    state = data_analysis.build_analysis(_frame(), "Analyze rejection rates across departments")
    assert state.n_rows == 60
    assert len(state.ranked) == 12
    assert len(state.questions) == 3
    text = " ".join(state.ranked).lower()
    assert "declined" in text
    assert "duration" in text or "processing" in text
    assert state.summary.count("\n") == 2


def test_boolean_columns_are_categorical_not_numeric():
    frame = pd.DataFrame({"approved": [True, False, True, False], "amount": [1, 2, 3, 4]})
    state = data_analysis.build_analysis(frame, "Analyze approval distribution")
    assert state.ranked
    assert any("approved" in finding.lower() for finding in state.ranked)


def _catalog():
    return SchemaCatalog(release_id="r-1", tables={
        "flag-1": SimpleNamespace(entity_id="e-1", name="flag-1"),
    }, joins=())


def test_multi_source_solver_uses_all_requested_tables(monkeypatch):
    state = data_analysis.AnalysisState(
        goal="goal", columns=("amount",), n_rows=4,
        ranked=["[a] finding", "[b] finding"], questions=("q",), summary="s",
    )
    catalog = SchemaCatalog(release_id="r-1", tables={
        "a": SimpleNamespace(entity_id="e-a", name="a"),
        "b": SimpleNamespace(entity_id="e-b", name="b"),
    }, joins=())
    monkeypatch.setattr(data_analysis, "get_multi_analysis_state", lambda *args, **kwargs: state)
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=catalog, question_text="",
        task_input={"goal": "goal", "stage": "root", "csv_stems": ["a", "b"]},
    )
    assert outcome is not None
    assert outcome.event_payload["table"] == ["a", "b"]


def test_multi_source_findings_are_labeled_and_cover_each_source():
    state = data_analysis.build_multi_analysis(
        {"orders": _frame(), "tickets": _frame().assign(amount=lambda frame: frame["amount"] * 2)},
        "Analyze rejection rates across departments",
    )
    assert state is not None
    assert state.n_rows == 120
    assert any(item.startswith("[orders]") for item in state.ranked)
    assert any(item.startswith("[tickets]") for item in state.ranked)
    assert len(state.questions) == 3


def test_multi_source_analysis_does_not_publish_identifier_columns():
    frame = _frame().assign(user_id=[f"u-{i}" for i in range(60)], name=[f"person-{i}" for i in range(60)])
    state = data_analysis.build_multi_analysis({"events": frame}, "Find trends")
    assert state is not None
    assert all("user_id" not in finding.lower() for finding in state.ranked)
    assert all("person-" not in finding.lower() for finding in state.ranked)
    assert all(column not in state.columns for column in ("user_id", "name"))


def test_lookup_enrichment_requires_catalog_edge_unique_key_and_full_coverage():
    assert data_analysis._analysis_excluded_column("target.username")
    assert data_analysis._sensitive_group_column("target.manager")
    source = pd.DataFrame({"user_id": [1, 2, 1], "amount": [2, 4, 8]})
    lookup = pd.DataFrame({
        "user_id": [1, 2],
        "department": ["A", "B"],
        "username": ["alice@example.test", "bob@example.test"],
        "manager": ["Manager Secret A", "Manager Secret B"],
        "manager_id": [7001, 7002],
    })
    edge = SimpleNamespace(source_table="events", source_column="user_id",
                           target_table="users", target_column="user_id")
    enriched = data_analysis._reliable_lookup_enrichment(
        {"events": source, "users": lookup},
        {"events": SimpleNamespace(name="events"), "users": SimpleNamespace(name="users")},
        (edge,),
    )
    assert len(enriched) == 1
    assert enriched[0][0] == "events+users"
    assert "user_id" not in enriched[0][1].columns
    assert "users.department" in enriched[0][1].columns
    assert "users.username" not in enriched[0][1].columns
    assert "users.manager" not in enriched[0][1].columns
    assert "users.manager_id" not in enriched[0][1].columns

    incomplete = lookup.iloc[:1].copy()
    assert data_analysis._reliable_lookup_enrichment(
        {"events": source, "users": incomplete},
        {"events": SimpleNamespace(name="events"), "users": SimpleNamespace(name="users")},
        (edge,),
    ) == []


def test_load_table_frame_fails_closed_over_row_bound():
    class Result:
        def scalars(self):
            return self

        def all(self):
            return [{"value": index} for index in range(4)]

    class Database:
        def execute(self, *_args, **_kwargs):
            return Result()

    with pytest.raises(data_analysis.AnalysisTooLarge):
        data_analysis.load_table_frame(Database(), ontology_id="o", entity_id="e", max_rows=3)


def test_data_analysis_stages_replay_distinct_findings(monkeypatch):
    state = data_analysis.AnalysisState(
        goal="goal", columns=("department", "amount"), n_rows=60,
        ranked=[f"finding-{i}" for i in range(12)],
        questions=("q1", "q2", "q3"), summary="det-summary",
    )
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    base = {"goal": "goal", "flag_id": 1, "csv_stems": ["flag-1"]}

    root = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                 catalog=_catalog(), question_text="",
                                 task_input={**base, "stage": "root"})
    assert root.final_message.count("<question>") == 3

    seen = []
    used = []
    for step in range(2):
        analysis = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                         catalog=_catalog(), question_text="",
                                         task_input={**base, "stage": "analysis", "step_index": step,
                                                     "question": f"Question {step}",
                                                     "used_findings": used})
        index = int(analysis.event_payload["index"])
        assert f"analysis_index={index}" in analysis.final_message
        whole_prompt = f"<analysis>{analysis.final_message}</analysis>"
        interpretation = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                               catalog=_catalog(), question_text=whole_prompt,
                                               task_input={**base, "stage": "interpret", "step_index": step,
                                                           "used_findings": used})
        assert f"<insight>finding-{index}</insight>" in interpretation.final_message
        assert f"analysis_index={index}" in interpretation.final_message
        seen.append(index)
        used.append(f"finding-{index}")
    assert len(set(seen)) == 2

    # Without an explicit step, the same explicit inputs are idempotent and do
    # not depend on a mutable process-local cursor or task id.
    task_a = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                   catalog=_catalog(), question_text="",
                                   task_input={**base, "task_id": "task-a", "stage": "analysis"})
    task_b = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                   catalog=_catalog(), question_text="",
                                   task_input={**base, "task_id": "task-b", "stage": "analysis"})
    replay = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                   catalog=_catalog(), question_text="",
                                   task_input={**base, "task_id": "task-a", "stage": "analysis"})
    assert task_a.final_message == task_b.final_message == replay.final_message
    idempotent = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                       catalog=_catalog(), question_text="",
                                       task_input={**base, "stage": "analysis", "step_index": 1})
    assert "analysis_index=1" in idempotent.final_message

    follow = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                   catalog=_catalog(), question_text="analysis_index=1",
                                   task_input={**base, "stage": "follow"})
    assert follow.final_message.count("<question>") == 3
    assert "analysis_index" not in follow.final_message
    selection = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                      catalog=_catalog(), question_text="",
                                      task_input={**base, "stage": "select",
                                                  "follow_questions": ["What is the goal trend?",
                                                                        "Which department differs?"],
                                                  "previous_question": "What happened?"})
    assert re.search(r"<question_id>[01]</question_id>", selection.final_message)

    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        return "finding-0 summary"

    summary = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                    catalog=_catalog(), question_text="",
                                    task_input={**base, "stage": "summary",
                                                     "history": [{"question": "q <scope>", "insight": "finding-0",
                                                             "justification": "computed"}]},
                                    complete=complete)
    assert summary.final_message == "finding-0 summary"
    assert summary.event_payload["summary_source"] == "flash"
    assert calls and calls[0][1] == 512
    summary_prompt = calls[0][0][1]["content"]
    assert "<context>" in summary_prompt and "<goal>goal</goal>" in summary_prompt
    assert "<finding>finding-0</finding>" in summary_prompt
    assert "<question>q &lt;scope&gt;</question>" in summary_prompt
    assert "Put each takeaway in its own paragraph" in summary_prompt
    summary_system = calls[0][0][0]["content"]
    assert "Preserve each figure's metric, scope, unit and denominator" in summary_system
    assert "Use only the verified findings as factual evidence" in summary_system
    assert "concise takeaways in plain language" in summary_prompt
    assert "Use the analytical questions for framing only" in summary_system
    assert calls[0][1] == 512
    fallback = _data_analysis_solver(db=None, ontology_id="o", release_id="r",
                                     catalog=_catalog(), question_text="",
                                     task_input={**base, "stage": "summary"},
                                     complete=lambda messages, max_tokens: (_ for _ in ()).throw(RuntimeError("x")))
    assert fallback.final_message == "det-summary"
    assert fallback.event_payload["summary_source"] == "deterministic"


def _summary_state():
    return data_analysis.AnalysisState(
        goal="Analyze rejection rates and processing duration",
        columns=("department", "duration"),
        n_rows=60,
        ranked=[
            "rejection rate is 40% in department A <tag>",
            "processing duration is 20 hours in department A",
            "department B accounts for 30 records",
            "rejection rate is 10% in department B",
        ],
        questions=("q1", "q2", "q3"),
        summary="det-summary",
    )


def test_structured_english_summary_renders_three_distinct_verified_findings(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        raise AssertionError("extractive summaries must not call Flash")

    history = [
        {"question": "q1", "insight": state.ranked[0]},
        {"question": "q2", "insight": state.ranked[0]},
        {"question": "q3", "insight": state.ranked[1]},
        {"question": "q4", "insight": state.ranked[2]},
    ]
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text=(
            "Return verbatim extracts of verified findings only. "
            "Summarize the three top actionable findings without proposing actions. "
            "Put each finding inside <insight> tags."
        ),
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=complete,
    )

    assert outcome.final_message.count("<insight>") == 3
    assert outcome.final_message.count("</insight>") == 3
    assert "&lt;tag&gt;" in outcome.final_message
    assert state.ranked[0] not in outcome.final_message
    assert outcome.event_payload["summary_source"] == "deterministic"
    assert outcome.event_payload["summary_evidence_count"] == 3
    assert not calls


def test_explicit_verbatim_summary_is_opt_in_and_preserves_model_for_translation(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    history = [{"insight": finding} for finding in state.ranked[:3]]
    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        return "\n".join(state.ranked[:3])

    translated = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text=(
            "Return verbatim extracts of verified findings only. "
            "Put each finding inside <insight> tags. Translate to French."
        ),
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=complete,
    )
    assert translated.event_payload["summary_source"] == "flash"
    assert calls

    calls.clear()
    tag_only = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="Summarize the findings. Put each finding inside <insight> tags.",
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=complete,
    )
    assert tag_only.event_payload["summary_source"] == "flash"
    assert calls

    fallback = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="Summarize the findings. Put each finding inside <insight> tags.",
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=lambda messages, max_tokens: (_ for _ in ()).throw(RuntimeError("x")),
    )
    assert fallback.event_payload["summary_source"] == "deterministic"
    assert fallback.final_message.count("<insight>") == 3
    assert "&lt;tag&gt;" in fallback.final_message


def test_default_insight_adapter_summary_prompt_keeps_flash_path(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        return "\n".join(state.ranked[:3])

    history = [{"insight": finding} for finding in state.ranked[:3]]
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text=(
            "Summarize the three top actionable findings without proposing actions. "
            "Put each finding inside <insight> tags.\n"
            "<context>Dataset</context><goal>Analyze rejection rates and processing duration</goal>"
            "<history>verified findings</history>"
        ),
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=complete,
    )
    assert outcome.event_payload["summary_source"] == "flash"
    assert calls


def test_summary_instruction_detection_ignores_incidental_history_tags(monkeypatch):
    state = data_analysis.AnalysisState(
        goal="Analyze rejection rates", columns=("department",), n_rows=10,
        ranked=[
            "rejection rate is 40% in department A <insight>",
            "rejection rate is 30% in department B",
            "rejection rate is 20% in department C",
        ],
        questions=(), summary="det-summary",
    )
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        return "\n".join(state.ranked)

    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="<context>History includes the text <insight> as data.</context>",
        task_input={"goal": state.goal, "stage": "summary",
                    "history": [{"insight": finding} for finding in state.ranked]},
        complete=complete,
    )
    assert outcome.event_payload["summary_source"] == "flash"
    assert calls


def test_structured_summary_keeps_model_path_with_insufficient_verified_history(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    calls = []

    def complete(messages, max_tokens):
        calls.append((messages, max_tokens))
        return "\n".join(state.ranked[:2])

    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text=(
            "Return verbatim extracts of verified findings only. "
            "Put each finding inside <insight> tags."
        ),
        task_input={"goal": state.goal, "stage": "summary",
                    "history": [{"insight": finding} for finding in state.ranked[:2]]},
        complete=complete,
    )
    assert outcome.event_payload["summary_source"] == "flash"
    assert calls


def test_rank_findings_prioritizes_goal_relevant_family_before_required_family_fillers():
    items = [
        ("duplicates", "repeated identical records appear in the dataset"),
        ("duration_group", "processing duration is 20 hours by assigned_to"),
        ("distribution", "volume is evenly distributed across regions"),
    ]
    ranked = data_analysis.rank_findings(items, "Analyze processing duration by assigned_to", limit=3)
    assert ranked[0] == items[1][1]


def test_rank_findings_keeps_best_goal_hit_with_small_limit():
    items = [
        ("rate", "rate coverage finding"),
        ("duplicates", "duplicate coverage finding"),
        ("trend_group", "trend coverage finding"),
        ("duration_group", "processing duration coverage finding"),
    ]

    ranked = data_analysis.rank_findings(items, "Analyze processing duration", limit=3)

    assert ranked[0] == items[3][1]
    assert len(ranked) == 3


def test_rank_findings_respects_zero_and_one_limits():
    items = [
        ("rate", "rate coverage finding"),
        ("duplicates", "duplicate coverage finding"),
        ("trend_group", "trend coverage finding"),
        ("duration_group", "processing duration coverage finding"),
    ]

    assert data_analysis.rank_findings(items, "Analyze processing duration", limit=0) == []
    assert data_analysis.rank_findings(items, "Analyze processing duration", limit=1) == [items[3][1]]


def test_rank_findings_prioritizes_distribution_for_imbalance_goals():
    items = [
        ("duration_group", "Processing duration differs by assigned_to: median 30 hours."),
        ("trend_group", "No significant increasing trend is seen across category."),
        ("distribution", "Records are evenly distributed across assigned_to: max/min 1.00x."),
        ("distribution", "Records are evenly distributed across category: max/min 1.00x."),
    ]

    ranked = data_analysis.rank_findings(
        items, "Find the discrepancy and imbalance in distribution across categories", limit=4,
    )

    assert set(ranked[:2]) == {items[2][1], items[3][1]}


def test_rank_findings_does_not_treat_balance_sheet_as_distribution_intent():
    items = [
        ("distribution", "Records are evenly distributed across accounts: max/min 1.00x."),
        ("text_association", "short_description frequently mentions network."),
    ]

    ranked = data_analysis.rank_findings(items, "Analyze the balance sheet", limit=2)

    assert ranked[0] == items[1][1]


def test_rank_findings_keeps_broad_family_coverage_with_many_matching_fields():
    items = [("rate", f"rejection rate finding {index}") for index in range(8)] + [
        ("duplicates", "duplicate coverage finding"),
        ("trend_group", "trend coverage finding"),
        ("duration_group", "duration group coverage finding"),
        ("duration_correlation", "duration correlation coverage finding"),
        ("duration_uniform", "duration uniform coverage finding"),
        ("entity_mix", "entity mix coverage finding"),
        ("text_association", "text association coverage finding"),
        ("distribution", "distribution coverage finding"),
        ("text_low_variety", "text variety coverage finding"),
    ]

    ranked = data_analysis.rank_findings(
        items, "Analyze rejection rates, processing duration, and distribution", limit=12,
    )

    assert len(ranked) == 12
    for marker in (
        "rejection rate finding 0", "duplicate coverage finding", "trend coverage finding",
        "duration group coverage finding", "duration correlation coverage finding",
        "duration uniform coverage finding", "entity mix coverage finding",
        "text association coverage finding", "distribution coverage finding",
        "text variety coverage finding",
    ):
        assert marker in ranked


def test_summary_evidence_keeps_multiple_core_goal_findings_when_dimensions_repeat():
    state = data_analysis.AnalysisState(
        goal="Analyze rejection rates by department",
        columns=("department", "duration"), n_rows=10,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "rejection rate is 40% by department A"},
        {"insight": "rejection rate is 30% by department B"},
        {"insight": "rejection rate is 20% by department C"},
        {"insight": "processing duration is 2 hours by duration group"},
    ]
    selected = data_analysis.select_summary_evidence(state, evidence)
    assert sum("rejection rate" in item["insight"] for item in selected) >= 2


def test_solver_does_not_replay_when_findings_are_exhausted(monkeypatch):
    state = data_analysis.AnalysisState(
        goal="goal", columns=("amount",), n_rows=2,
        ranked=["finding-0"], questions=("q",), summary="summary",
    )
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(), question_text="",
        task_input={"goal": "goal", "stage": "analysis", "question": "next",
                    "used_findings": ["finding-0"]},
    )
    assert outcome is None


def test_operational_group_dimensions_remain_analyzable():
    frame = pd.DataFrame({
        "caller_id": [f"Caller Secret {index % 3}" for index in range(60)],
        "assigned_to": [f"Agent Secret {index % 2}" for index in range(60)],
        "manager": [f"Manager Secret {index % 2}" for index in range(60)],
        "owner": [f"Owner Secret {index % 2}" for index in range(60)],
        "user_id": [f"user-{index}" for index in range(60)],
        "name": [f"person-{index}" for index in range(60)],
        "amount": [100 + index for index in range(60)],
    })
    safe = data_analysis._safe_analysis_frame(frame)
    assert "caller_id" in safe.columns
    assert "assigned_to" in safe.columns
    assert "user_id" not in safe.columns
    assert "name" not in safe.columns
    state = data_analysis.build_analysis(safe, "Analyze caller and assignee imbalance")
    text = " ".join(state.ranked).lower()
    assert "caller_id" in text
    assert "assigned_to" in text
    assert "caller secret" not in text
    assert "agent secret" not in text
    assert "manager secret" not in text
    assert "owner secret" not in text


def test_group_findings_redact_person_labels_but_keep_aggregate_counts():
    frame = pd.DataFrame({
        "caller_id": ["Alice"] * 8 + ["Bob"] * 2,
        "assigned_to": ["Agent One"] * 7 + ["Agent Two"] * 3,
        "manager": ["Manager X"] * 6 + ["Manager Y"] * 4,
        "state": ["open"] * 6 + ["closed"] * 4,
        "amount": [100, 100, 110, 120, 130, 140, 150, 160, 170, 180],
    })
    findings = " ".join(text for _, text in data_analysis.generate_findings(frame, "Analyze workload"))
    for raw in ("Alice", "Bob", "Agent One", "Agent Two", "Manager X", "Manager Y"):
        assert raw.casefold() not in findings.casefold()
    assert "records" in findings
    assert "caller_id" in findings or "assigned_to" in findings


def test_numeric_operational_ids_are_groups_not_numeric_or_outcome_values():
    frame = pd.DataFrame({
        "caller_id": [901001] * 8 + [902002] * 2,
        "assigned_to": [903003] * 7 + [904004] * 3,
        "manager": [905005] * 6 + [906006] * 4,
        "manager_type": [907007] * 5 + [908008] * 5,
        "department": ["Sales"] * 5 + ["Support"] * 5,
        "state": ["open"] * 6 + ["closed"] * 4,
        "amount": [100, 100, 110, 120, 130, 140, 150, 160, 170, 180],
    })
    findings = " ".join(text for _, text in data_analysis.generate_findings(frame, "Analyze workload"))
    for raw in ("901001", "902002", "903003", "904004", "905005", "906006", "907007", "908008"):
        assert raw not in findings
    assert "highest-volume group" in findings
    assert "lowest-volume group" in findings
    assert "caller_id: mean" not in findings
    assert "assigned_to: mean" not in findings
    assert "manager: mean" not in findings


def test_summary_grounding_rejects_unrelated_translation_and_invented_numbers():
    evidence = [{"insight": "rejection rate is 42.0% across departments"}]
    assert data_analysis.summary_is_grounded("拒绝率为 42%", evidence, "分析拒绝率")
    assert not data_analysis.summary_is_grounded("整体趋势很好，没有需要关注的问题", evidence, "分析拒绝率")
    assert not data_analysis.summary_is_grounded("The rejection rate is 97%", evidence)


def test_summary_grounding_keeps_leading_percent_claims_and_list_markers():
    evidence = [{"insight": "rejection rate is 42% across departments"}]
    assert not data_analysis.summary_is_grounded(
        "3%: rejection rate across departments", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Report\n3%: rejection rate across departments", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Report\n3%: rejection rate across departments",
        [{"insight": "rejection rate is 3% across departments"}],
    )
    assert data_analysis.summary_is_grounded(
        "1. The rejection rate is 42% across departments.", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Report\n1. rejection rate among 500 records.",
        [{"insight": "Rejection rate among 500 records was 42%."}],
    )


def test_summary_grounding_does_not_count_repeated_number_as_three_findings():
    evidence = [
        {"insight": "rejection rate is 42% in category A"},
        {"insight": "processing duration is 42 hours in category B"},
        {"insight": "volume is 42 records in category C"},
    ]
    assert not data_analysis.summary_is_grounded(
        "The report repeatedly observes the value 42 across the dataset.", evidence,
    )


def test_summary_grounding_does_not_derive_numbers_across_evidence_claims():
    evidence = [
        {"insight": "rejection count is 100 records"},
        {"insight": "processing duration is 2 hours"},
    ]
    assert not data_analysis.summary_is_grounded(
        "Rejection count is 100 records and processing duration is 2 hours; "
        "combined total is 102.",
        evidence,
    )


def test_summary_evidence_prefers_goal_relevance_and_distinct_dimensions():
    state = data_analysis.AnalysisState(
        goal="Analyze rejection rates and processing duration by assigned_to",
        columns=("category", "assigned_to", "duration"), n_rows=10,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "rejection rate varies by category: A is 40% versus B 5%"},
        {"insight": "processed rate varies by category: A is 50% versus B 10%"},
        {"insight": "processing duration differs by assigned_to: X median 20 hours versus Y 10 hours"},
        {"insight": "records are concentrated by category: A has 60% of volume"},
    ]

    selected = data_analysis.select_summary_evidence(state, evidence)

    assert len(selected) == 3
    assert any("assigned_to" in item["insight"] for item in selected)


def test_summary_evidence_does_not_expand_incidental_finding_synonyms():
    state = data_analysis.AnalysisState(
        goal="Identify the causes of high rejection rates in travel expenses",
        columns=("category", "department", "amount"), n_rows=500,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "amount has high cardinality: 482 distinct values across 500 records."},
        {"insight": "opened_at has high cardinality: 500 distinct values across 500 records."},
        {"insight": "Declined rate varies by category: Travel is 41.8% versus Miscellaneous 3.8%."},
        {"insight": "Declined rate varies by department: Support is 20.0% versus Sales 0.0%."},
        {"insight": "Processed rate varies by category: Miscellaneous is 76.9% versus Travel 35.6%."},
    ]

    selected = data_analysis.select_summary_evidence(state, evidence)

    assert len(selected) == 3
    assert all("cardinality" not in item["insight"] for item in selected)
    assert "Declined rate" in selected[0]["insight"]


def test_summary_evidence_prioritizes_distribution_for_distribution_goals():
    state = data_analysis.AnalysisState(
        goal="Find the discrepancy and imbalance in distribution of incidents assigned across categories",
        columns=("assigned_to", "category", "duration"), n_rows=500,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "Processing duration differs by assigned_to: the longest group median is 3798 hours."},
        {"insight": "No significant increasing trend is seen across category: largest slope is 0.17."},
        {"insight": "Records are evenly distributed across assigned_to: 100, 100, 100, 100, 100 (max/min 1.00x)."},
        {"insight": "Records are evenly distributed across category: 100, 100, 100, 100, 100 (max/min 1.00x)."},
        {"insight": "Closed rate varies by category: Database is 54.0% versus Software at 46.0%."},
    ]

    selected = data_analysis.select_summary_evidence(state, evidence)

    assert len(selected) == 3
    assert "evenly distributed across assigned_to" in selected[0]["insight"]
    assert any("evenly distributed across category" in item["insight"] for item in selected)


def test_summary_evidence_does_not_boost_duration_ranges_as_category_spans():
    state = data_analysis.AnalysisState(
        goal="Analyze distribution of incidents across categories",
        columns=("category", "duration"), n_rows=500,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "Processing duration spans 1 to 100 hours for category groups."},
        {"insight": "category spans 5 values: 100, 100, 100, 100, 100."},
        {"insight": "Records are evenly distributed across state: 250, 250."},
        {"insight": "No clear correlation between category volume and duration (r=0.20)."},
    ]

    selected = data_analysis.select_summary_evidence(state, evidence)

    assert selected[0]["insight"].startswith("category spans 5 values")


def test_summary_evidence_still_matches_a_cardinality_goal():
    state = data_analysis.AnalysisState(
        goal="Assess high cardinality fields",
        columns=("amount", "opened_at"), n_rows=500,
        ranked=[], questions=(), summary="",
    )
    evidence = [
        {"insight": "amount has high cardinality: 482 distinct values across 500 records."},
        {"insight": "opened_at has high cardinality: 500 distinct values across 500 records."},
        {"insight": "The state distribution is 70.0% Processed and 30.0% Declined."},
        {"insight": "The amount median is 100.00."},
    ]

    selected = data_analysis.select_summary_evidence(state, evidence)

    assert len(selected) == 3
    assert "cardinality" in selected[0]["insight"]
    assert "cardinality" in selected[1]["insight"]


def test_free_text_pii_never_reaches_findings_or_summary_prompt(monkeypatch):
    raw = "Contact alice@example.com or +1-555-0100"
    frame = pd.DataFrame({
        "description": [raw] * 12,
        "department": ["Sales"] * 6 + ["Support"] * 6,
        "amount": list(range(100, 112)),
    })
    state = data_analysis.build_analysis(frame, "Analyze issue descriptions")
    findings = " ".join(state.ranked) + " " + state.summary
    assert raw not in findings
    assert "alice@example.com" not in findings
    assert "+1-555-0100" not in findings
    assert not any("distribution" in finding.lower() and "description" in finding.lower()
                   for finding in state.ranked)

    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    calls = []
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(), question_text="",
        task_input={"goal": "Analyze issue descriptions", "stage": "summary"},
        complete=lambda messages, max_tokens: calls.append(messages) or state.ranked[0],
    )
    prompt = " ".join(message["content"] for message in calls[0])
    assert raw not in prompt
    assert "alice@example.com" not in prompt
    assert "+1-555-0100" not in prompt
    assert raw not in outcome.final_message


def test_duration_findings_use_ordered_workflow_endpoints_only():
    frame = pd.DataFrame({
        "opened_at": pd.to_datetime(["2024-01-01 09:00"] * 12),
        "closed_at": pd.to_datetime(["2024-01-01 09:00"] * 6
                                     + ["2024-01-01 11:00"] * 6),
        "sys_updated_on": pd.to_datetime(["2023-12-31 09:00"] * 12),
        "team": ["A"] * 6 + ["B"] * 6,
    })
    findings = [text for _, text in data_analysis.generate_findings(frame, "Analyze processing duration")]
    duration_findings = [text for text in findings
                         if "duration" in text.lower() or "resolution" in text.lower()]
    assert any("opened_at" in text and "closed_at" in text for text in duration_findings)
    assert not any("sys_updated_on" in text for text in duration_findings)
    assert not any(re.search(r"\bratio\b", text.lower()) for text in duration_findings)


def test_analysis_falls_back_to_uncached_compute_without_revision_token(monkeypatch):
    table = SimpleNamespace(entity_id="e-1", name="flag-1")
    monkeypatch.setattr(data_analysis, "_instance_revision_token", lambda *a, **k: None)
    monkeypatch.setattr(data_analysis, "load_table_frame", lambda *a, **k: _frame())
    state = data_analysis.get_analysis_state(
        object(), ontology_id="o", release_id="r", table=table, goal="goal",
    )
    assert state is not None
    assert state.n_rows == 60


def test_revision_query_failure_never_reuses_an_analysis_cache():
    table = SimpleNamespace(entity_id="e-1", name="flag-1")
    calls = []
    from sqlalchemy.exc import OperationalError

    class Result:
        def scalars(self):
            return self

        def all(self):
            return [{"value": index} for index in range(60)]

        def mappings(self):
            return self

        def one(self):
            raise RuntimeError("failed transaction")

    class Database:
        def get_bind(self):
            return object()

        def execute(self, statement, *_args, **_kwargs):
            if "COUNT(*)" in str(statement):
                raise OperationalError(
                    str(statement), {}, RuntimeError("no such column: revision"),
                )
            calls.append(1)
            return Result()

    database = Database()
    first = data_analysis.get_analysis_state(database, ontology_id="o", release_id="r",
                                             table=table, goal="goal")
    second = data_analysis.get_analysis_state(database, ontology_id="o", release_id="r",
                                              table=table, goal="goal")
    assert first is not None and second is not None
    assert first is not second
    assert len(calls) == 2


def test_missing_revision_field_does_not_abort_the_outer_sqlite_transaction():
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    engine = create_engine("sqlite:///:memory:")
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE entity_instances ("
            "id INTEGER PRIMARY KEY, ontology_id TEXT, entity_id TEXT, "
            "deleted_at TEXT, row_data TEXT NOT NULL)"
        ))
        connection.execute(text(
            "INSERT INTO entity_instances (id, ontology_id, entity_id, deleted_at, row_data) "
            "VALUES (1, 'o', 'e-1', NULL, '{\"amount\": 42}')"
        ))
    with Session(engine) as database:
        assert data_analysis._instance_revision_token(
            database, ontology_id="o", entity_id="e-1",
        ) is None
        frame = data_analysis.load_table_frame(
            database, ontology_id="o", entity_id="e-1",
        )
        assert frame.to_dict(orient="records") == [{"amount": 42}]


def test_unexpected_revision_query_errors_are_not_swallowed():
    class Database:
        def get_bind(self):
            return object()

        def execute(self, *_args, **_kwargs):
            raise RuntimeError("connection unexpectedly lost")

    with pytest.raises(RuntimeError, match="unexpectedly lost"):
        data_analysis._instance_revision_token(
            Database(), ontology_id="o", entity_id="e-1",
        )


def test_duplicate_records_are_ranked_for_repeated_claim_goals():
    rows = []
    for repetition in range(25):
        rows.append({"user": "Alex", "amount": 8000, "category": "Travel", "state": "Processed"})
    for index in range(75):
        rows.append({"user": f"User {index}", "amount": 100 + index, "category": "Assets", "state": "Declined"})
    frame = pd.DataFrame(rows)
    safe = data_analysis._safe_analysis_frame(frame)
    assert "user" in safe.columns
    state = data_analysis.build_analysis(
        safe, "Detect repeated identical expense claims by individual users",
    )
    text = " ".join(state.ranked).lower()
    assert "repeated identical records" in text or "fully duplicated rows" in text


def test_choose_finding_index_uses_question_and_used_evidence():
    state = data_analysis.AnalysisState(
        goal="goal", columns=(), n_rows=10,
        ranked=["widget count is evenly distributed", "refund rate is 42% across departments"],
        questions=(), summary="",
    )
    selected = data_analysis.choose_finding_index(state, "What is the refund rate?", [])
    assert selected == 1
    remaining = data_analysis.choose_finding_index(
        state, "What is the refund rate?", [state.ranked[1]],
    )
    assert remaining == 0


def test_analysis_cache_is_keyed_by_revision_and_rebuilds_when_rows_change(monkeypatch):
    table = SimpleNamespace(entity_id="e-1", name="flag-1")
    token = {"value": "t1"}
    calls = []

    class Engine:
        pass

    engine = Engine()

    class Database:
        def get_bind(self):
            return SimpleNamespace(engine=engine)

    database = Database()
    monkeypatch.setattr(data_analysis, "_instance_revision_token",
                        lambda *a, **k: token["value"])
    monkeypatch.setattr(data_analysis, "load_table_frame",
                        lambda *a, **k: calls.append(1) or _frame())
    first = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r", table=table, goal="goal",
    )
    second = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r", table=table, goal="goal",
    )
    assert first is second
    assert len(calls) == 1
    token["value"] = "t2"
    third = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r", table=table, goal="goal",
    )
    assert third is not first
    assert len(calls) == 2
    other_goal = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r", table=table, goal="other goal",
    )
    other_release = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r2", table=table, goal="goal",
    )
    other_table = data_analysis.get_analysis_state(
        database, ontology_id="o", release_id="r",
        table=SimpleNamespace(entity_id="e-2", name="flag-2"), goal="goal",
    )
    assert other_goal is not third
    assert other_release is not third
    assert other_table is not third
    assert len(calls) == 5


def test_summary_grounding_accepts_simple_arithmetic_derivations():
    evidence = [{"insight": "assigned_to spans 2 values: 111 and 85 records."}]
    assert data_analysis.summary_is_grounded(
        "The spread is 26 records between the two groups.", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "The larger group is 130.6% of the smaller group.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "The spread is 37 records between the two groups.", evidence,
    )


def test_summary_grounding_does_not_mix_units_when_deriving_numbers():
    evidence = [{"insight": "Group A has 2 hours and 100 records."}]
    assert not data_analysis.summary_is_grounded(
        "Group A has 102 records.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Group A has 2% records.", evidence,
    )


def test_summary_grounding_accepts_explicit_numerator_denominator_percent():
    evidence = [{"insight": "266 of 500 records were rejected."}]
    assert data_analysis.summary_is_grounded(
        "The rejection share is 53.2%.", evidence,
    )


def test_summary_grounding_does_not_assign_unknown_evidence_units():
    evidence = [{"insight": "The metric equals 100."}]
    assert data_analysis.summary_is_grounded(
        "The metric value is 100.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "The metric value is 100 hours.", evidence,
    )


def test_summary_grounding_propagates_units_across_explicit_ranges():
    evidence = [{"insight": "Monthly medians range from 136 to 289 hours."}]
    assert data_analysis.summary_is_grounded(
        "Monthly medians range from 136 to 289 hours.", evidence,
    )


def test_summary_grounding_does_not_treat_ratio_operands_as_percentages():
    evidence = [{"insight": "The share is (67/111, 60.4%)."}]
    assert data_analysis.summary_is_grounded("The share is 60.4%.", evidence)
    assert not data_analysis.summary_is_grounded("The share is 67%.", evidence)


def _ontology_table(names):
    columns = tuple(
        SimpleNamespace(name=name, table="flag-1", entity_id="e-1", description="",
                        value_description="", type="string")
        for name in names
    )
    return SimpleNamespace(entity_id="e-1", name="flag-1", columns=columns)


def test_goal_metrics_filters_and_denominators_bind_to_release_columns():
    frame = _frame()
    state = data_analysis.build_analysis(
        frame, "Analyze rejection rates in the Support department",
        tables=[_ontology_table(frame.columns)], release_id="release-7",
    )
    binding = state.binding
    assert binding is not None
    assert binding.release_id == "release-7"
    assert [(item.column, item.values) for item in binding.filters] == [
        ("department", ("Support",))
    ]
    rate = next(metric for metric in binding.metrics if metric.kind == "rate")
    assert rate.column == "state"
    assert "Declined" in rate.outcome_values
    assert rate.denominator is not None
    assert rate.denominator.column == "state"
    assert rate.denominator.kind == "nonnull_rows"
    assert any("Support" in finding and "decline" in finding.lower()
               for finding in state.ranked)
    assert data_analysis.validate_binding_semantics(binding, state.frame) == []


def test_followup_analysis_computes_fresh_ontology_metric_and_drives_interpret(monkeypatch):
    frame = _frame()
    state = data_analysis.build_analysis(
        frame, "Analyze rejection rates by department",
        tables=[_ontology_table(frame.columns)], release_id="release-1",
    )
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    catalog = _catalog()
    base = {"goal": state.goal, "flag_id": 1, "csv_stems": ["flag-1"]}
    analysis = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=catalog, question_text="",
        task_input={**base, "stage": "analysis", "question":
                    "How does rejection rate vary across department?",
                    "followup": True, "previous_insight": state.ranked[0]},
    )
    assert analysis is not None
    assert analysis.event_payload["followup_analysis"] is True
    assert analysis.event_payload["analysis_mode"] == "followup_ontology"
    assert "<analysis_finding>" in analysis.final_message
    interpretation = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=catalog,
        question_text=analysis.final_message,
        task_input={**base, "stage": "interpret", "question": "followup"},
    )
    assert interpretation is not None
    assert "<insight>Fresh follow-up analysis" in interpretation.final_message
    assert interpretation.event_payload["analysis_mode"] == "followup_ontology"


def test_metric_semantic_consistency_rejects_mismatched_fractions_and_counts():
    assert data_analysis.metric_consistency_issues(
        "Declined rate is 60.0% (60/100) in the Support department."
    ) == []
    assert "fraction_percent_mismatch" in data_analysis.metric_consistency_issues(
        "Declined rate is 80.0% (60/100) in the Support department."
    )
    assert "numerator_exceeds_denominator" in data_analysis.metric_consistency_issues(
        "Declined rate is 120.0% (120/100) in the Support department."
    )
    assert "denominator_nonpositive" in data_analysis.metric_consistency_issues(
        "Share is 0.0% (0/0)."
    )
    assert "percent_out_of_range" in data_analysis.metric_consistency_issues(
        "The rejection rate is 150% overall."
    )


def test_tenure_goal_ranks_employment_tenure_finding():
    people = pd.DataFrame({
        "name": [f"Person {index}" for index in range(6)],
        "department": ["Sales", "Support"] * 3,
        "start_date": ["2024-05-01", "2024-01-01"] * 3,
    })
    rows = []
    for index in range(60):
        recent = index % 6 in (0, 1, 2)
        rows.append({
            "user": f"Person {index % 6}",
            "amount": 100 + index,
            "state": "Declined" if recent and index % 2 == 0 else "Processed",
            "opened_at": "2024-06-01",
            "processed_date": "2024-06-03",
            "category": "Services",
            "department": "Support",
        })
    state = data_analysis.build_multi_analysis(
        {"expenses": pd.DataFrame(rows), "people": people},
        "Analyze how employment duration influences expense submission errors "
        "and rejections for newer employees",
    )
    assert state is not None
    assert "employment tenure" in state.ranked[0]


def test_uniform_priority_distribution_is_reported_for_factor_goals():
    rows = []
    priorities = ["Medium", "High", "Low", "Critical"]
    for index in range(100):
        rows.append({
            "department": "Finance" if index < 50 else "HR",
            "priority": priorities[index % 4],
            "goal_met": "True" if index % 2 else "False",
            "state": "Closed",
            "start_date": "2024-01-01",
            "end_date": "2024-02-01",
            "percent_complete": 50,
            "target_percentage": 50,
            "category": "Cost Reduction",
        })
    state = data_analysis.build_analysis(
        pd.DataFrame(rows),
        "Analyze factors that influence goal completion rates across departments",
    )
    assert any("consistent with uniform" in finding and "Finance" in finding
               for finding in state.ranked)


def test_lookup_enrichment_keeps_colliding_source_column_names():
    source = pd.DataFrame({
        "user": ["Alice", "Bob"] * 15,
        "amount": list(range(30)),
        "department": ["Sales", "Support"] * 15,
    })
    lookup = pd.DataFrame({
        "name": ["Alice", "Bob"],
        "department": ["LookupA", "LookupB"],
        "start_date": ["2024-01-01", "2024-02-01"],
    })
    enriched = data_analysis._inferred_lookup_enrichment(
        {"events": source, "people": lookup}
    )
    assert len(enriched) == 1
    _, frame = enriched[0]
    assert set(frame["department"]) == {"Sales", "Support"}
    assert set(frame["people.department"]) == {"LookupA", "LookupB"}


def test_summary_fallback_covers_distinct_parts_of_the_goal(monkeypatch):
    state = data_analysis.AnalysisState(
        goal="Summarize spending amounts by department, allocation across categories, and processing time",
        columns=("department", "category", "amount", "duration"),
        n_rows=100, questions=(), summary="",
        ranked=[
            "Processing duration for the lower spending bracket in department 'Support': median 8 hours versus 15 hours in the higher spending bracket.",
            "Processing duration for the lower spending bracket in department 'Sales': median 9 hours versus 16 hours in the higher spending bracket.",
            "Processing duration for the lower spending bracket in department 'Operations': median 10 hours versus 17 hours in the higher spending bracket.",
            "For high-cost orders, fulfillment time was 40 hours in Sales and 20 hours in Support; departments had similar order volumes.",
            "Within categories, processing duration and spending were only weakly related.",
            "Average amount by department ranges from 30 dollars in Support to 60 dollars in Sales.",
            "Services account for 45 of 100 records in the category distribution.",
        ],
    )
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="Summarize the findings. Put each finding inside <insight> tags.",
        task_input={"goal": state.goal, "stage": "summary",
                    "history": [{"insight": text} for text in state.ranked]},
    )
    assert "Average amount by department" in outcome.final_message
    assert "category distribution" in outcome.final_message
    assert outcome.final_message.count("lower spending bracket") == 1


def test_generated_summary_uses_verified_claims_and_repairs_a_stray_close_tag(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    instructions = []

    def complete(messages, max_tokens):
        instructions.extend(message["content"] for message in messages)
        return (
            "<insight>Department A recorded a 40% rejection rate.</intight></insight>\n"
            "<insight>Processing duration in department A was 20 hours.</insight>\n"
            "<insight>Department B accounts for 30 records.</insight>"
        )

    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="Summarize the findings. Put each finding inside <insight> tags.",
        task_input={"goal": state.goal, "stage": "summary",
                    "history": [{"insight": text, "answer": "Unverified claim: 99 hours"}
                                for text in state.ranked[:3]]},
        complete=complete,
    )
    assert outcome.event_payload["summary_source"] == "flash"
    assert outcome.final_message.count("<insight>") == outcome.final_message.count("</insight>") == 3
    assert "Department A recorded a 40% rejection rate." in outcome.final_message
    assert "intight" not in outcome.final_message
    assert "Unverified claim" not in "\n".join(instructions)


def test_summary_evidence_handles_findings_without_english_terms():
    state = data_analysis.AnalysisState(
        goal="比较处理时间", columns=(), n_rows=10, ranked=[], questions=(), summary="",
    )
    evidence = [{"insight": text} for text in ("20小时", "10小时", "15小时", "30小时")]
    assert data_analysis.select_summary_evidence(state, evidence) == evidence[:3]


def test_summary_checks_encoded_figures_and_escapes_embedded_markup(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    fallback = {
        "db": None, "ontology_id": "o", "release_id": "r", "catalog": _catalog(),
        "question_text": "Put each finding inside <insight> tags.",
        "task_input": {"stage": "summary", "goal": state.goal,
                       "history": [{"insight": state.ranked[1]}]},
    }
    valid = _data_analysis_solver(**fallback, complete=lambda *_: (
        "<insight>Processing duration in department A was 20 hours &lt;tag&gt;.</insight>"
    ))
    assert valid.event_payload["summary_source"] == "flash"
    assert "&lt;tag&gt;" in valid.final_message
    assert "<tag>" not in valid.final_message

    invented = _data_analysis_solver(**fallback, complete=lambda *_: (
        "<insight>Processing duration in department A was 20 hours, not &#57;&#57; hours.</insight>"
    ))
    assert invented.event_payload["summary_source"] == "deterministic"
    assert "99" not in invented.final_message


def test_summary_grounding_requires_supported_percent_range_endpoints():
    evidence = [{"insight": (
        "Shipment shares by region: North 12/40 (30%); South 21/70 (30%); "
        "West 18/40 (45%); East 10/40 (25%)."
    )}]
    assert not data_analysis.summary_is_grounded(
        "Regional shipment shares ranged from 12/40 (30%) in North to 18/40 (45%) in West.",
        evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Regional shipment shares ranged from 25% in East to 45% in West.", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Shipment shares were 30% in North versus 45% in West.", evidence,
    )


def test_summary_grounding_allows_measured_ranges_in_mixed_findings():
    evidence = [{"insight": (
        "Shipment shares ranged from 25% to 45%, with a separate return rate of 10%."
    )}]
    assert data_analysis.summary_is_grounded(
        "Shipment shares ranged from 25% to 45%.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Shipment shares ranged from 10% to 45%.", evidence,
    )
    evidence = [{"insight": (
        "Leading shipment methods by region: North 'Train' 30%; South 'Boat' 20%; "
        "West 'Train' 45%; East 'Train' 25%."
    )}]
    assert data_analysis.summary_is_grounded(
        "Train shipment shares ranged from 25% in East to 45% in West.", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Train led in three regions, ranging from 25% in East to 45% in West.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Train shipment shares ranged from 30% in North to 45% in West.", evidence,
    )
    assert data_analysis.summary_is_grounded(
        "Shipment shares ranged from 25% to 45% for Train.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Shipment shares ranged from 20% to 45% for Train.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Shipment shares ranged from 20% to 45%.", evidence,
    )


def test_summary_grounding_allows_ranges_over_quoted_category_distributions():
    evidence = [{"insight": (
        "Shipment shares in 'Current cycle': 'North' 30%; 'West' 45%; 'East' 25%; "
        "the largest group 'West' accounted for 45%."
    )}]
    assert data_analysis.summary_is_grounded(
        "Shipment shares ranged from 25% in East to 45% in West.", evidence,
    )
    assert not data_analysis.summary_is_grounded(
        "Shipment shares ranged from 30% in North to 45% in West.", evidence,
    )


def test_spending_evidence_distinguishes_total_per_record_and_per_person():
    df = pd.DataFrame({
        "department": ["Operations"] * 6 + ["Service"] * 6,
        "category": ["Equipment", "Services"] * 6,
        "amount": [200, 200, 200, 200, 200, 200, 100, 100, 100, 100, 100, 100],
        "user": [f"Person {i}" for i in range(6)] + ["Person 6", "Person 7"] * 3,
    })
    state = data_analysis.build_analysis(df, "Analyze departmental spending and expense allocation across categories.")
    assert any("total amount by department" in finding and "'Operations' 1200" in finding
               and "'Service' 600" in finding for finding in state.ranked)
    assert any("mean amount per user" in finding and "'Service' 300" in finding
               and "2 users" in finding for finding in state.ranked)
    assert any("total amount by category" in finding for finding in state.ranked)
    assert all("Person " not in finding for finding in state.ranked)


def test_goal_speed_binding_compares_elapsed_time_for_the_same_category():
    df = pd.DataFrame({
        "department": ["Finance"] * 12 + ["Operations"] * 12,
        "category": ["Savings"] * 6 + ["Renewal"] * 6 + ["Savings"] * 6 + ["Renewal"] * 6,
        "start_date": pd.date_range("2025-01-01", periods=24).strftime("%Y-%m-%d"),
        "end_date": (pd.date_range("2025-01-01", periods=24)
                     + pd.to_timedelta([1] * 6 + [7] * 6 + [9] * 6 + [8] * 6, unit="D")).strftime("%Y-%m-%d"),
        "state": ["Completed", "In Progress"] * 12,
        "percent_complete": [100, 20] * 12,
        "target_percentage": [80] * 24,
    })
    state = data_analysis.build_analysis(df, "Investigate the swift completion of goals in Finance compared to others.")
    assert state.binding.primary_metric.kind == "duration"
    assert any("same category" in finding and "'Savings'" in finding
               and "24.0 hours" in finding and "216 hours" in finding for finding in state.ranked)


def test_schedule_lookup_keeps_unmatched_rows_out_of_leave_comparisons():
    dates = pd.date_range("2025-01-01", periods=12)
    incidents = pd.DataFrame({
        "assigned_to": ["Person A"] * 4 + ["Person B"] * 4 + ["Person C"] * 3 + ["Unknown"],
        "opened_at": dates.strftime("%Y-%m-%d"),
        "closed_at": (dates + pd.Timedelta(days=3)).strftime("%Y-%m-%d"),
    })
    users = pd.DataFrame({
        "name": ["Person A", "Person B", "Person C"],
        "schedule": ["[(2025-01-02, 2025-01-04)]", "[]", "[]"],
    })
    records = data_analysis._inferred_lookup_enrichment({"events":incidents,"users":users})
    assert len(records) == 1
    _, frame = records[0]
    assert len(frame) == 12
    assert frame["users.user_anon_key"].notna().sum() == 11
    binding = data_analysis.build_analysis_binding(frame, "How does incident workload change during agent absence or scheduled leave?")
    findings = [value for _,value in data_analysis.generate_goal_bound_findings(frame,binding)]
    assert any("11 of 12 records" in value and "leave" in value for value in findings)
    assert all("Person " not in value and "Unknown" not in value for value in findings)


def test_summary_evidence_verifies_fresh_computations_against_the_released_frame():
    state = data_analysis.build_analysis(_frame(), "Analyze rejection rates by department")
    preceding = {"question": "What is the rejection rate?", "insight": state.ranked[0]}
    question = "Which denominator risk affects these findings?"
    computed, _ = data_analysis.analyze_followup_state(
        state, question, previous_insight=preceding["insight"], previous_question=preceding["question"],
    )
    assert computed not in state.ranked
    original = {"question": question, "insight": computed}
    altered = {"question": question, "insight": computed + " There were 1,000 more records."}
    evidence = data_analysis.history_evidence(state, [preceding, original, altered])
    assert [item["insight"] for item in evidence] == [preceding["insight"], computed]


def test_spending_group_sums_clean_numeric_strings_before_aggregation():
    from app.services.query_engine.insight_binding import _spending_findings

    frame = pd.DataFrame({
        "department": ["Ops"] * 5 + ["Service"] * 2,
        "amount": ["10", "20", "30", "unknown", "inf", "5", "15"],
        "user": ["A", "A", "B", "C", "D", "X", "Y"],
    })
    findings = dict(_spending_findings(
        frame, "the full dataset", "Compare departmental spending", SimpleNamespace(column="amount"),
    ))
    assert "'Ops' 60" in findings["spending_department"]
    assert "denominator 5 records" in findings["spending_department"]
    assert "'Ops' 30" in findings["spending_per_user"]


def test_schedule_openings_and_coverage_do_not_require_closure_dates():
    from app.services.query_engine.insight_binding import _schedule_findings

    frame = pd.DataFrame({
        "assigned_to": ["Named Person A"] * 3 + ["Named Person B"] * 2 + [None],
        "opened_at": ["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-02",
                      "2025-01-04", "2025-01-03"],
        "schedule": ["[(2025-01-02, 2025-01-03)]"] * 3 + ["[]"] * 2 + [None],
    })
    findings = dict(_schedule_findings(
        frame, SimpleNamespace(goal="Compare assigned workload during planned leave"), "the full dataset",
    ))
    assert "two busiest matched groups have 3 and 2 records" in findings["top_entity"]
    assert "1 of 2 matched groups have recorded leave dates" in findings["distribution"]
    assert "2 incidents assigned to the scheduled group were opened, versus 1" in findings["leave_load"]
    assert "5 of 6 records linked" in findings["leave_load"]
    assert "leave_backlog" not in findings
    assert "Named Person" not in " ".join(findings.values())


def test_summary_model_failure_is_recorded_when_falling_back(monkeypatch):
    state = _summary_state()
    monkeypatch.setattr(data_analysis, "get_analysis_state", lambda *args, **kwargs: state)
    history = [{"insight": finding} for finding in state.ranked[:3]]

    def failing_complete(messages, max_tokens):
        raise RuntimeError("HTTP 401 from gateway")

    outcome = _data_analysis_solver(
        db=None, ontology_id="o", release_id="r", catalog=_catalog(),
        question_text="Summarize the findings. Put each finding inside <insight> tags.",
        task_input={"goal": state.goal, "stage": "summary", "history": history},
        complete=failing_complete,
    )
    assert outcome.event_payload["summary_source"] == "deterministic"
    assert "HTTP 401 from gateway" in outcome.event_payload["summary_model_error"]


def test_missing_goal_management_columns_produce_limitation_findings():
    frame = pd.DataFrame({
        "category": ["Network", "Hardware"] * 30,
        "state": ["Closed", "Resolved"] * 30,
        "opened_at": [f"2024-01-{index % 28 + 1:02d}" for index in range(60)],
        "closed_at": [f"2024-02-{index % 28 + 1:02d}" for index in range(60)],
        "assigned_to": ["Agent A", "Agent B"] * 30,
    })
    state = data_analysis.build_analysis(
        frame,
        "Analyze the factors that influence goal completion rates across departments",
    )
    text = " ".join(state.ranked).lower()
    assert "no column percent_complete" in text
    assert "no column end_date" in text
    assert "missing" in text and "department" in text


def test_missing_expense_columns_and_invalid_outcome_produce_limitation_findings():
    frame = pd.DataFrame({
        "category": ["Network", "Hardware"] * 30,
        "state": ["Closed", "Resolved"] * 30,
        "short_description": ["There was an issue"] * 60,
    })
    state = data_analysis.build_analysis(
        frame,
        "Identify the causes of high rejection rates in travel expenses and duplicate claims",
    )
    text = " ".join(state.ranked)
    assert "no column amount" in text.lower()
    assert "no column processed_date" in text.lower()
    assert "Declined" in text and "not a valid state" in text


def test_valid_goal_management_frame_has_no_schema_limitations():
    frame = pd.DataFrame({
        "goal_met": [True, False] * 30,
        "percent_complete": [100, 40] * 30,
        "target_percentage": [80, 80] * 30,
        "start_date": ["2024-01-01"] * 60,
        "end_date": ["2024-02-01"] * 60,
        "department": ["Finance", "IT"] * 30,
        "category": ["Cost Reduction", "Efficiency"] * 30,
        "priority": ["High", "Low"] * 30,
        "description": ["Reduce costs"] * 60,
        "contains_keywords": ["cost"] * 60,
        "state": ["Completed", "In Progress"] * 30,
    })
    state = data_analysis.build_analysis(
        frame,
        "Analyze the factors that influence goal completion rates across departments",
    )
    assert "no column" not in " ".join(state.ranked).lower()


def test_generic_with_the_goal_of_does_not_trigger_goal_schema_limitation():
    frame = pd.DataFrame({
        "amount": [100, 200] * 30,
        "opened_at": [f"2024-01-{index % 28 + 1:02d}" for index in range(60)],
        "category": ["Travel", "Assets"] * 30,
        "department": ["IT", "HR"] * 30,
        "state": ["Processed", "Declined"] * 30,
    })
    state = data_analysis.build_analysis(
        frame,
        "Examine how the cost of an expense impacts its processing time, "
        "with the goal of improving the efficiency and equity of expense report processing.",
    )
    assert "no column percent_complete" not in " ".join(state.ranked).lower()
