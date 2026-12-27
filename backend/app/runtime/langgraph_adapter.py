"""LangGraph runtime adapter (P4A-WORKER).

Executes the fixed single-Agent graph for a claimed Turn through the
framework-neutral `AgentRuntime` contract: resolve_snapshot ->
assemble_context -> call_model -> inspect_tool_calls (no tools -> finalize;
ambiguity -> clarification interrupt).  Only the pinned worker holding the
live PostgreSQL lease invokes this; it never falls back to API execution and
never writes Actions.

Task 18: the built-in reference Agent's Runtime investigation/action-plan
calls route through `ReferenceAgentRuntime` (`app.services.runtime.
reference_agent`), the same non-writing entry point onto `RuntimeService`
that MCP (`app.services.mcp_tools.call_runtime_tool`) and REST
(`app.routers.v2.runtime`) use — no separate policy or query logic lives
here, only a pass-through.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy.orm import Session

from app.runtime.fake import FakeAgentRuntime
from app.runtime.protocol import (
    AgentRuntime,
    ResumeSignal,
    RuntimeEvent,
    TurnRuntimeContext,
)
from app.schemas.runtime import InvestigationRequest, InvestigationResult
from app.services.runtime.credentials import RuntimeContext
from app.services.runtime.reference_agent import ReferenceAgentRuntime
from app.services.runtime.service import ActionPlan, ActionPlanRequest


class WorkerFenceError(Exception):
    """The worker no longer holds the live claim."""


class LangGraphRuntimeAdapter:
    """Pins the runtime contract to the fixed read-only graph transcript."""

    def __init__(self, runtime: AgentRuntime | None = None, reference_agent: ReferenceAgentRuntime | None = None):
        self._runtime = runtime or FakeAgentRuntime()
        self._reference_agent = reference_agent or ReferenceAgentRuntime()

    async def start(self, context: TurnRuntimeContext) -> list[RuntimeEvent]:
        events = await self._runtime.start_turn(context)
        # fixed graph: after model_call we inspect tool calls; read-only MVP
        # has no tool calls, so the transcript ends at final_response.
        return events

    async def resume(self, turn_id: str, signal: ResumeSignal) -> list[RuntimeEvent]:
        return await self._runtime.resume_turn(turn_id, signal)

    def investigate(self, request: InvestigationRequest, context: RuntimeContext, db: Session) -> InvestigationResult:
        """The built-in Agent's Runtime investigation call — routed through
        `ReferenceAgentRuntime` onto the shared `RuntimeService`."""
        return self._reference_agent.investigate(request, context, db)

    def create_action_plan(self, request: ActionPlanRequest, context: RuntimeContext, db: Session) -> ActionPlan:
        """The built-in Agent's Runtime action-plan proposal — routed
        through `ReferenceAgentRuntime` onto the shared `RuntimeService`."""
        return self._reference_agent.create_action_plan(request, context, db)


def assemble_turn_context(*, turn_id: str, session_id: str, agent_id: str,
                          agent_version_id: str, user_message: str,
                          release_id: str | None = None,
                          model_config_version_id: str | None = None,
                          model_name: str | None = None,
                          max_tool_rounds: int | None = None,
                          runtime_artifact_id: str | None = None,
                          ontology_bindings: list[dict] | None = None,
                          external_tool_bindings: list[dict] | None = None,
                          skill_bindings: list[dict] | None = None,
                          citations: list[dict] | None = None,
                          business_journey: dict | None = None,
                          sql_plan_guidance: bool = False,
                          task_kind: str | None = None,
                          task_input: dict[str, Any] | None = None) -> TurnRuntimeContext:
    """Assemble the pinned Turn context.  `ontology_bindings` (when given)
    carries the Agent's enabled tool selection per bound Ontology;
    `external_tool_bindings` (when given) carries the Agent version's bound
    external tool connections; `skill_bindings` (when given) carries the
    Agent version's bound signed Skills; `citations` carries the grounded
    release/lineage identifiers for the Turn.  All are exposed on `extra` so
    the Tool Gateway only exposes the selected tools for this Agent and the
    runtime persists the citations as observable events
    (P2B-TOOLS runtime filtering + grounded-citation surface).

    `business_journey` (Task 3/4, business-journey acceptance) — when given,
    `{"run_id", "journey_id"}` at minimum — routes the Turn through
    `LangGraphRuntime`'s dedicated `DeepSeekVisionCaller` two-completion
    protocol (`LangGraphRuntime._run_business_journey_turn`) instead of the
    generic provider-agnostic tool-calling loop. The real production caller
    is `app.tasks.agent_turn.agent_turn_execute`, which resolves it from
    the turn's pinned model configuration
    (`agent_turn._resolve_business_journey`) — itself gated behind
    `settings.business_journey_acceptance_enabled` (default `False`), so a
    real deployment never routes a turn through this protocol regardless of
    what a caller passes here).

    `task_kind` and `task_input` are optional, server-derived hints for a
    published deterministic query solver. They are copied into the pinned turn
    context only for an allowlisted task kind. The SQL planning checklist is a
    separate trusted boolean and is accepted only for an explicit `sql_query`
    task. Missing or malformed hints follow the regular model/tool path."""
    extra: dict[str, Any] = {}
    if business_journey:
        extra["business_journey"] = dict(business_journey)
    if ontology_bindings:
        extra["ontology_tool_selection"] = []
        for b in ontology_bindings:
            entry = {
                "ontology_id": b["ontology_id"],
                "capabilities": list(b.get("capabilities") or []),
                "selected_tools": list(b.get("selected_tools") or []),
            }
            if "allowlists" in b:
                entry["allowlists"] = dict(b["allowlists"]) if isinstance(b["allowlists"], dict) else b["allowlists"]
            if b.get("enabled_categories") is not None:
                entry["enabled_categories"] = list(b["enabled_categories"])
            if b.get("tool_catalog_limit") is not None:
                entry["tool_catalog_limit"] = b["tool_catalog_limit"]
            if b.get("entity_search_depth") is not None:
                entry["entity_search_depth"] = b["entity_search_depth"]
            extra["ontology_tool_selection"].append(entry)
    if external_tool_bindings:
        extra["external_tool_bindings"] = [dict(b) for b in external_tool_bindings]
    if skill_bindings:
        extra["skill_bindings"] = [dict(b) for b in skill_bindings]
    if citations:
        extra["citations"] = list(citations)
    if task_kind == "sql_query" and sql_plan_guidance is True:
        extra["sql_plan_guidance"] = True
    if task_kind in {"sql_query", "data_analysis", "financial_research"}:
        extra["task_kind"] = task_kind
        if isinstance(task_input, dict):
            extra["task_input"] = dict(task_input)
    return TurnRuntimeContext(
        turn_id=turn_id, session_id=session_id, agent_id=agent_id,
        agent_version_id=agent_version_id, release_id=release_id,
        model_config_version_id=model_config_version_id, model_name=model_name,
        max_tool_rounds=max_tool_rounds,
        runtime_artifact_id=runtime_artifact_id, user_message=user_message,
        extra=extra,
    )


def check_worker_fence(db, *, turn_id: str, claim_token: str) -> None:
    """The worker holds the claim only while the lease is live and the token
    matches; otherwise raise (zero affected rows = TURN_FENCE_LOST)."""
    from sqlalchemy import text

    ok = db.execute(text(
        "SELECT 1 FROM agent_turns WHERE id = :id AND claim_token = :token "
        "AND lease_expires_at > now()"
    ), {"id": turn_id, "token": claim_token}).scalar_one_or_none()
    if not ok:
        raise WorkerFenceError("TURN_FENCE_LOST")
