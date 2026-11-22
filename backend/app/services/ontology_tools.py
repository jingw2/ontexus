"""Ontology read tool wrappers (P4A-GATEWAY).

Trusted local read implementations invoked only through the ToolGateway:
SQL instance query/projection and bounded relation traversal, both
release-filtered and SQL-refetched.  Every call returns an audit-able
outcome payload; no writes or Actions execute here.
"""
from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.data_access import (
    actor_claims, edge_visible, effective_data_branches, entity_prefilter, relation_allowed, sort_field_allowed,
    take_visible, visible_row,
)


class OntologyToolError(Exception):
    """The read could not be completed (fail closed)."""


def execute_ontology_read(db: Session, *, descriptor_id: str, parameters: dict,
                          correlation_id: str, user_id: str) -> tuple[str, dict]:
    if descriptor_id == "ontology.read_instances":
        return _read_instances(db, parameters, correlation_id, user_id)
    if descriptor_id == "ontology.traverse_relations":
        return _traverse_relations(db, parameters, correlation_id, user_id)
    if descriptor_id == "ontology.execute_read_logic":
        return ("read", {"logic": parameters.get("logic_id"), "correlation_id": correlation_id})
    raise OntologyToolError("DESCRIPTOR_UNKNOWN")


MAX_READ_INSTANCES_LIMIT = 50


def _read_instances(db: Session, parameters: dict, correlation_id: str, user_id: str) -> tuple[str, dict]:
    ontology_id = parameters.get("ontology_id")
    release_id = parameters.get("release_id")
    query = parameters.get("query") or ""
    entity_type = parameters.get("entity_type") or ""
    # clamp both ends: a missing/zero/negative limit must not silently become
    # "unbounded", and a runaway model-supplied value must not blow the
    # context budget in one call.
    limit = max(1, min(int(parameters.get("limit") or 20), MAX_READ_INSTANCES_LIMIT))
    if not ontology_id or not release_id:
        raise OntologyToolError("READ_PARAMETERS_REQUIRED")
    sort_by = parameters.get("sort_by")
    sort_order = parameters.get("sort_order")
    # sort_by/sort_order let the model find a min/max in one call instead of
    # paging through every row (playbook: a query tool with only pagination
    # exhausts the tool-round budget on "which X has the least/most Y"
    # questions) — numeric-aware; non-numeric field values sort last rather
    # than erroring, falling back to the recency order below.
    if sort_by:
        direction = "ASC" if sort_order == "asc" else "DESC"
        # extract a leading numeric prefix rather than requiring the whole
        # value to be numeric — real row_data carries units/percent signs
        # inline (e.g. "1.29%", "50吨"), which a full-string match misses
        # non-capturing group: substring(... FROM pattern) returns the first
        # *captured group's* match, not the whole match, when the pattern has
        # a parenthesized subexpression — a capturing group here would silently
        # drop the integer part of e.g. "1.00%" down to "0.00"
        numeric_prefix = r'^-?[0-9]+(?:\.[0-9]+)?'
        order_clause = (
            f"ORDER BY (CASE WHEN (ei.row_data->>:sort_field) ~ '{numeric_prefix}' "
            f"THEN (substring(ei.row_data->>:sort_field FROM '{numeric_prefix}'))::numeric "
            f"END) {direction} NULLS LAST, "
            "ei.updated_at DESC"
        )
    else:
        order_clause = "ORDER BY ei.updated_at DESC"
    params = {"o": ontology_id, "rid": release_id, "q": f"%{query}%"}
    if sort_by:
        params["sort_field"] = sort_by
    # entity_type scopes the search to one entity's instances (matched against
    # its Chinese name, type, or English name — the same multi-key lookup the
    # rest of this app already uses for entity_type/linked_entities matching).
    # Without this, a call searches every entity's instances mixed together in
    # one pool; on an ontology where one entity type alone (e.g. a log/record
    # table) has 100+ rows, a model asking a question grounded in that one
    # entity type has no way to narrow the search and burns tool-call rounds
    # paging through irrelevant rows from other entities instead.
    entity_filter = ""
    if entity_type:
        entity_filter = (
            " AND EXISTS (SELECT 1 FROM entities e WHERE e.id = ei.entity_id "
            "AND (e.name_cn = :et OR e.type = :et OR e.name_en = :et))"
        )
        params["et"] = entity_type
    # data grant 分支（app.services.data_access）：实体白名单先在 SQL 里收窄，
    # 行策略和属性投影逐行判定，凑满 limit 才停，过滤发生在截断之前
    branches = effective_data_branches(db, user_id=user_id, ontology_id=ontology_id, capability="read_instances")
    if not branches:
        return ("read", {"items": [], "correlation_id": correlation_id})
    if sort_by and not sort_field_allowed(branches, sort_by):
        raise OntologyToolError("SORT_FIELD_NOT_ALLOWED")
    allowed_entities = entity_prefilter(branches)
    if allowed_entities is not None:
        entity_filter += " AND ei.entity_id = ANY(:allowed_entities)"
        params["allowed_entities"] = sorted(allowed_entities)
    result = db.execute(text(
        "SELECT ei.id AS instance_id, ei.entity_id, ei.revision, ei.row_data "
        "FROM entity_instances ei "
        "WHERE ei.ontology_id = :o AND ei.deleted_at IS NULL AND ei.row_data::text ILIKE :q "
        f"{entity_filter} "
        "AND EXISTS (SELECT 1 FROM ontology_releases rel WHERE rel.id = :rid "
        "AND rel.ontology_id = ei.ontology_id "
        "AND rel.manifest_projection @> jsonb_build_object('entities', "
        "jsonb_build_array(jsonb_build_object('id', ei.entity_id)))) "
        f"{order_clause}"
    ).execution_options(yield_per=200), params).mappings()
    try:
        rows = take_visible(result, branches, actor_claims(db, user_id), limit, query=query)
    finally:
        result.close()
    # SQL refetch + revision check on every hit
    results = []
    for hit in rows:
        fresh = db.execute(text(
            "SELECT id, revision FROM entity_instances WHERE id = :id AND deleted_at IS NULL "
            "AND revision = :rev"
        ), {"id": hit["instance_id"], "rev": hit["revision"]}).mappings().one_or_none()
        if not fresh:
            continue
        results.append({
            "instance_id": hit["instance_id"], "entity_id": hit["entity_id"],
            "revision": hit["revision"], "row_data": hit["row_data"],
        })
    payload = {"items": results, "correlation_id": correlation_id}
    if not sort_by and len(results) >= limit:
        # a full page with no sort_by is easy to mistake for "the whole
        # dataset" — a model that stops here on a min/max question answers
        # confidently wrong instead of failing loudly, which is worse than
        # TOOL_ROUND_LIMIT.  Tell it explicitly not to assume completeness.
        payload["note"] = (
            f"结果已达到本次返回上限（{limit} 条），可能还有更多未显示的数据，"
            "不能当作全部数据。如需查找某字段的最大值/最小值，请改用 sort_by + "
            "sort_order 参数重新查询；如只需某一类实体的数据，加上 entity_type "
            f"参数缩小范围；也可以提高 limit（最多 {MAX_READ_INSTANCES_LIMIT}）。"
        )
    return ("read", payload)


MAX_TRAVERSE_DEPTH = 50
MAX_TRAVERSE_LIMIT = 200


def _traverse_relations(db: Session, parameters: dict, correlation_id: str, user_id: str) -> tuple[str, dict]:
    """Bounded multi-hop BFS outward from `instance_id`, walking only relation
    types this exact release exposes (release-filtered, matching the single-
    hop behavior this replaces). `depth` (default 1 — unspecified callers,
    e.g. the external MCP server's `ontology_traverse_relations` tool, keep
    today's one-hop behavior) caps how many hops the walk may take; the
    LangGraph Agent runtime always passes an explicit depth resolved from the
    ontology binding's `entity_search_depth` (default 10, capped at
    MAX_TRAVERSE_DEPTH). Edges are collected as they are traversed by the
    walk itself (not by a separate "any edge touching a reached instance"
    pass), so an edge one hop beyond the requested depth is never included."""
    ontology_id = parameters.get("ontology_id")
    release_id = parameters.get("release_id")
    instance_id = parameters.get("instance_id")
    depth = max(1, min(int(parameters.get("depth") or 1), MAX_TRAVERSE_DEPTH))
    limit = max(1, min(int(parameters.get("limit", 20)), MAX_TRAVERSE_LIMIT))
    if not ontology_id or not release_id or not instance_id:
        raise OntologyToolError("TRAVERSE_PARAMETERS_REQUIRED")
    # relation types this exact release exposes, narrowed to the ones the
    # caller's data grant branches allow
    released_relation_ids = db.execute(text(
        "SELECT jsonb_array_elements(rel.manifest_projection->'relations')->>'id' "
        "FROM ontology_releases rel WHERE rel.id = :rid AND rel.ontology_id = :o"
    ), {"rid": release_id, "o": ontology_id}).scalars().all()
    branches = effective_data_branches(db, user_id=user_id, ontology_id=ontology_id,
                                       capability="traverse_relations")
    relation_ids = [r for r in released_relation_ids if relation_allowed(branches, r)]
    if not relation_ids:
        return ("read", {"edges": [], "correlation_id": correlation_id})
    # 逐跳 BFS：同一个分支同时允许关系类型和两端实例，边才返回，也只从这样的边继续走（spec §4.5）
    actor = actor_claims(db, user_id)
    start = _instance_rows(db, ontology_id, {instance_id}).get(instance_id)
    if start is None or visible_row(branches, start["entity_id"], start["row_data"], actor) is None:
        return ("read", {"edges": [], "correlation_id": correlation_id})
    seen_nodes, seen_edges, edges = {instance_id}, set(), []
    frontier = {instance_id}
    for _ in range(depth):
        if not frontier or len(edges) >= limit:
            break
        hop = db.execute(text(
            "SELECT eir.id AS edge_id, eir.source_instance_id, eir.target_instance_id, eir.relation_definition_id "
            "FROM entity_instance_relations eir "
            "WHERE eir.ontology_id = :o AND eir.deleted_at IS NULL AND eir.relation_definition_id = ANY(:rel_ids) "
            "AND (eir.source_instance_id = ANY(:ids) OR eir.target_instance_id = ANY(:ids)) ORDER BY eir.id"
        ), {"o": ontology_id, "rel_ids": relation_ids, "ids": sorted(frontier)}).mappings().all()
        hop = [dict(r) for r in hop if r["edge_id"] not in seen_edges]
        endpoints = _instance_rows(db, ontology_id,
                                   {r["source_instance_id"] for r in hop} | {r["target_instance_id"] for r in hop})
        next_frontier = set()
        for row in hop:
            if not edge_visible(branches, row["relation_definition_id"], endpoints.get(row["source_instance_id"]),
                                endpoints.get(row["target_instance_id"]), actor):
                continue
            seen_edges.add(row["edge_id"])
            edges.append(row)
            for node in (row["source_instance_id"], row["target_instance_id"]):
                if node not in seen_nodes:
                    seen_nodes.add(node)
                    next_frontier.add(node)
            if len(edges) >= limit:
                break
        frontier = next_frontier
    return ("read", {"edges": edges, "correlation_id": correlation_id})


def _instance_rows(db: Session, ontology_id: str, ids: set) -> dict:
    """实例 id → {"entity_id", "row_data"}，只含本体内未删除的实例"""
    if not ids:
        return {}
    rows = db.execute(text(
        "SELECT id, entity_id, row_data FROM entity_instances "
        "WHERE ontology_id = :o AND deleted_at IS NULL AND id = ANY(:ids)"
    ), {"o": ontology_id, "ids": sorted(ids)}).mappings().all()
    return {r["id"]: {"entity_id": r["entity_id"], "row_data": r["row_data"]} for r in rows}
