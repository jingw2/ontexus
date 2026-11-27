"""Agent catalog filters (P2B-POLICY).

Agent catalogs return only what the requesting user's capabilities intersect
with the exact vocabulary and role ceilings.  Blocked/archived model
identities and ontology project grants without `discover|read` are excluded;
the response is always redacted.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.agent.policy import (
    AGENT_CAPABILITIES,
    DATA_CAPABILITIES,
    ceiling_intersection,
)
from app.services.agent.tool_categories import enrich_tool_descriptors


class CatalogEmpty(Exception):
    """No catalog items are visible to the requesting principal."""


def agent_catalog_ontologies(session: Session, user_id: str, agent_capabilities: frozenset[str]) -> list[dict]:
    """Ontologies the user can discover/read through their project grants,
    intersected with the Agent `discover` capability (design plane)."""
    if "discover" not in ceiling_intersection(agent_capabilities, None) and "discover" not in agent_capabilities:
        return []
    rows = session.execute(text(
        "SELECT o.id, o.name, o.status "
        "FROM ontology_projects o "
        "JOIN ontology_project_access_grants g ON g.ontology_id = o.id "
        "WHERE g.user_id = :uid AND g.status = 'active' "
        "AND (g.capabilities::text LIKE '%\"discover\"%' AND g.capabilities::text LIKE '%\"read\"%') "
        "ORDER BY o.name"
    ), {"uid": user_id}).mappings().all()
    return [dict(row) for row in rows]


def agent_catalog_models(session: Session, agent_capabilities: frozenset[str]) -> list[dict]:
    """Redacted active LLM identities with an immutable active version;
    blocked/archived/unversioned identities are excluded.  Never returns
    secrets or credentials.

    Flattened one row per specific model in the active version's contract
    (e.g. a "deepseek" identity configured with both `deepseek-v4-pro` and
    `deepseek-v4-flash` yields two catalog rows) so an Agent can pin the
    exact model string it calls, not just the identity — `id` (the version
    id) is shared across a identity's rows and is what the Agent
    configuration API expects as `default_model_config_version_id`;
    `model_name` is the specific string to send as `default_model_name`."""
    if not ceiling_intersection(agent_capabilities, None) and "discover" not in agent_capabilities:
        return []
    rows = session.execute(text(
        # `id` is the ACTIVE model_config_versions.id — the exact value the Agent
        # configuration API pins as default_model_config_version_id.  Returning the
        # identity (model_configs.id) here made create/save fail with
        # MODEL_VERSION_UNAVAILABLE and would store a non-version id in the
        # immutable version row.
        "SELECT v.id AS id, mc.name, mc.provider, v.version_no, v.behavior_hash, "
        "v.conservative_input_limit, v.model_contract "
        "FROM model_configs mc "
        "JOIN model_config_versions v ON v.id = mc.active_version_id "
        "WHERE mc.config_type = 'llm' AND mc.status = 'active' AND mc.active_version_id IS NOT NULL "
        "ORDER BY mc.name"
    )).mappings().all()
    catalog: list[dict] = []
    for row in rows:
        contract = row["model_contract"] or []
        if isinstance(contract, str):
            import json
            contract = json.loads(contract)
        model_names = [
            entry.get("provider_model_revision") for entry in contract
            if isinstance(entry, dict) and entry.get("provider_model_revision")
        ]
        if not model_names:
            model_names = [row["name"]]  # no per-model contract yet: fall back to the identity name
        for model_name in model_names:
            catalog.append({
                "id": row["id"], "name": row["name"], "model_name": model_name,
                "provider": row["provider"], "version_no": row["version_no"],
                "behavior_hash": row["behavior_hash"],
                "conservative_input_limit": row["conservative_input_limit"],
            })
    return catalog


def validate_agent_tools(capabilities: frozenset[str], operation_capabilities: frozenset[str]) -> bool:
    """Tool configuration is valid only when the requested operation's data
    vocabulary is fully within the principal's effective capabilities (the
    caller passes the principal's own granted capabilities, never a union of
    unrelated vocabularies)."""
    if not operation_capabilities:
        return False
    return operation_capabilities <= frozenset(capabilities)


def unknown_capability_fails_closed(capabilities) -> bool:
    """Any capability outside the closed vocabularies is rejected outright."""
    known = AGENT_CAPABILITIES | DATA_CAPABILITIES
    return not (set(capabilities) - known)


def ontology_tool_catalog(db: Session, ontology_id: str) -> dict:
    """A published Ontology's exposed tools (P2B-TOOLS exposure).

    Reads the immutable latest release manifest's `tool_descriptors` when the
    Ontology is published; otherwise derives the same descriptor set from the
    working copy (enabled Logic rules + Actions + built-in query) so tool
    selection works before the first publish.  Returns a flat descriptor list
    with stable `descriptor_id` values (`query:<id>`, `logic:<id>`,
    `action:<id>`) plus a `published` flag and `release_id` when available.
    """
    release = db.execute(text(
        "SELECT r.id AS release_id, r.manifest_projection FROM ontology_projects p "
        "JOIN ontology_releases r ON r.id = p.latest_published_release_id "
        "WHERE p.id = :o"
    ), {"o": ontology_id}).mappings().one_or_none()
    if release is not None:
        projection = release["manifest_projection"]
        if isinstance(projection, (str, bytes, bytearray)):
            import json
            projection = json.loads(projection)
        return {
            "ontology_id": ontology_id,
            "published": True,
            "release_id": release["release_id"],
            "tools": enrich_tool_descriptors(list(projection.get("tool_descriptors", [])), db),
        }
    return {
        "ontology_id": ontology_id,
        "published": False,
        "release_id": None,
        "tools": _working_copy_tool_descriptors(db, ontology_id),
    }


def _working_copy_tool_descriptors(db: Session, ontology_id: str) -> list[dict]:
    """Mirror of the compiler's `_tool_descriptors` for unpublished Ontologies
    (deterministic ids, same shape as the release manifest descriptors)."""
    import hashlib
    descriptors: list[dict] = [{
        "descriptor_id": f"query:{ontology_id}",
        "version": 1,
        "source_kind": "builtin",
        "source_id": "query",
        "name": "本体查询",
        "input_schema": {
            "query": {"type": "string", "description": "关键词，匹配实例数据（可选）。给定 query 时按相关度排序并带 score，无命中时返回最接近的行；省略 query 时返回全部实例（受 limit 限制）"},
            "entity_type": {"type": "string",
                            "description": "本体中的实体类型名（中文名或英文类名），将搜索范围限定到该类型的实例，"
                                           "避免跨实体类型混合检索（可选，但实体类型数据量较大时强烈建议指定）"},
            "sort_by": {"type": "string",
                        "description": "按此字段排序找最大/最小值时使用（实例数据中的字段名，可选）"},
            "sort_order": {"type": "string", "enum": ["asc", "desc"],
                           "description": "排序方向，配合 sort_by 使用（可选）"},
            "limit": {"type": "integer",
                      "description": "返回条数上限，默认 20，最多 200。语料较小时传 200 并省略 query，可一次读完（可选）"},
            "offset": {"type": "integer",
                       "description": "跳过前 N 条可见结果，配合 limit 逐页枚举（可选，默认 0）"},
        },
        "output_schema": {"results": {"type": "array"}},
        "capability": "read_instances",
        "timeout_ms": 10_000,
        "result_limit": 10,
        "descriptor_hash": hashlib.sha256(f"query:{ontology_id}".encode()).hexdigest(),
    }, {
        "descriptor_id": f"traverse:{ontology_id}",
        "version": 1,
        "source_kind": "builtin",
        "source_id": "traverse",
        "name": "实体关系遍历",
        "input_schema": {
            "instance_id": {"type": "string",
                            "description": "起始实例 ID（通常来自本体查询工具的返回结果）"},
            "depth": {"type": "integer",
                      "description": "遍历深度（跳数）。数值越大搜索范围越广、耗时越长、消耗上下文越多，"
                                     "由管理员配置了上限（可选，默认使用配置的上限）"},
            "limit": {"type": "integer", "description": "返回边数上限，默认 20（可选）"},
        },
        "output_schema": {"edges": {"type": "array"}},
        "capability": "traverse_relations",
        "timeout_ms": 10_000,
        "result_limit": 50,
        "descriptor_hash": hashlib.sha256(f"traverse:{ontology_id}".encode()).hexdigest(),
    }]
    logic = db.execute(text(
        "SELECT id, name, version FROM v2_ontology_logic_rules "
        "WHERE ontology_id = :o AND enabled = true ORDER BY id"
    ), {"o": ontology_id}).mappings().all()
    for rule in logic:
        descriptors.append({
            "descriptor_id": f"logic:{rule['id']}", "version": rule["version"],
            "source_kind": "logic", "source_id": rule["id"], "name": rule["name"],
            "input_schema": {"entity_type": {"type": "string"}, "parameters": {"type": "object"}},
            "output_schema": {"result": {"type": "object"}},
            "capability": "execute_read_logic", "timeout_ms": 10_000, "result_limit": 1,
            "descriptor_hash": hashlib.sha256(f"logic:{rule['id']}".encode()).hexdigest(),
        })
    actions = db.execute(text(
        "SELECT id, name, version FROM v2_ontology_action_types "
        "WHERE ontology_id = :o AND enabled = true ORDER BY id"
    ), {"o": ontology_id}).mappings().all()
    for action in actions:
        descriptors.append({
            "descriptor_id": f"action:{action['id']}", "version": action["version"],
            "source_kind": "action", "source_id": action["id"], "name": action["name"],
            "input_schema": {"parameters": {"type": "object"}},
            "output_schema": {"result": {"type": "object"}},
            "capability": "execute_instance_action", "timeout_ms": 30_000, "result_limit": 1,
            "descriptor_hash": hashlib.sha256(f"action:{action['id']}".encode()).hexdigest(),
        })
    return enrich_tool_descriptors(descriptors, db)


def validate_binding_tools(db: Session, ontology_id: str, selected_tools: list[str]) -> bool:
    """Every selected tool descriptor must be exposed by the Ontology (fail
    closed on unknown ids)."""
    if not selected_tools:
        return True
    available = {t["descriptor_id"] for t in ontology_tool_catalog(db, ontology_id)["tools"]}
    return set(selected_tools) <= available


def agent_external_tool_catalog(db: Session) -> list[dict]:
    """Search/Playwright/External-MCP/Browser-Use connections an Agent may
    bind to: the active version of each active connection, already
    admin-approved via P7-UI — matches bind_external_tool's own approval
    check (configuration.py:379-385) so nothing shown here can fail to
    bind. `provider_name` prefers the connection's own custom name (set via
    rename_connection) over the provider's name — several connections of
    the same kind (e.g. three separate search connections) would otherwise
    be indistinguishable in the binding picker."""
    rows = db.execute(text(
        "SELECT tcv.id AS tool_connection_version_id, tcv.connection_id, tcv.version_no, "
        "tp.id AS provider_id, COALESCE(tc.name, tp.name) AS provider_name, tp.kind AS provider_kind, "
        "tcv.health_status "
        "FROM tool_connections tc "
        "JOIN tool_connection_versions tcv ON tcv.id = tc.active_version_id "
        "JOIN tool_providers tp ON tp.id = tc.provider_id "
        "WHERE tc.status = 'active' AND tcv.approval_status = 'approved' "
        "AND tp.kind IN ('search', 'playwright', 'external_mcp', 'browser_use') "
        "ORDER BY tp.name, tc.id"
    )).mappings().all()
    return [dict(r) for r in rows]


def agent_skill_catalog(db: Session) -> list[dict]:
    """Signed Skills an Agent may bind to: the highest-numbered APPROVED
    version of each active package — matches bind_skill's own approval check
    (configuration.py:427-431) so nothing shown here can fail to bind."""
    rows = db.execute(text(
        "SELECT sv.id AS skill_version_id, sv.package_id, sv.version_no, sp.name AS package_name "
        "FROM skill_versions sv "
        "JOIN skill_packages sp ON sp.id = sv.package_id "
        "WHERE sv.approval_status = 'approved' AND sp.status = 'active' "
        "AND sv.version_no = ("
        "  SELECT MAX(sv2.version_no) FROM skill_versions sv2 "
        "  WHERE sv2.package_id = sv.package_id AND sv2.approval_status = 'approved'"
        ") "
        "ORDER BY sp.name"
    )).mappings().all()
    return [dict(r) for r in rows]
