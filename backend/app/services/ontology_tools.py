"""Ontology read tool wrappers (P4A-GATEWAY).

Trusted local read implementations invoked only through the ToolGateway:
SQL instance query/projection and bounded relation traversal, both
release-filtered and SQL-refetched.  Every call returns an audit-able
outcome payload; no writes or Actions execute here.
"""
from __future__ import annotations

import json
import logging
import re

from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

_CJK = re.compile(r"[㐀-鿿]")
# A translated query is cached per (source, target) for the life of the
# worker; corpus language is cached per ontology. Both are cheap to recompute
# but the LLM call is not.
_TRANSLATIONS: dict[tuple[str, str], str] = {}
_CORPUS_CJK: dict[str, bool] = {}


def _corpus_is_cjk(db: Session, ontology_id: str) -> bool:
    if ontology_id in _CORPUS_CJK:
        return _CORPUS_CJK[ontology_id]
    sample = db.execute(text(
        "SELECT row_data::text FROM entity_instances "
        "WHERE ontology_id = :o AND deleted_at IS NULL LIMIT 20"
    ), {"o": ontology_id}).scalars().all()
    text_sample = " ".join(sample)[:20_000]
    ratio = len(_CJK.findall(text_sample)) / max(len(text_sample), 1)
    _CORPUS_CJK[ontology_id] = ratio > 0.1
    return _CORPUS_CJK[ontology_id]


def _translate(db: Session, query: str, target: str) -> str:
    key = (query, target)
    if key in _TRANSLATIONS:
        return _TRANSLATIONS[key]
    try:
        from app.services.llm_service import chat_completion
        from app.services.model_callers.extraction import resolve_llm_caller
        from app.services.model_config_selector import select_llm_model_config

        config = select_llm_model_config(db)
        if config is None:
            return query
        caller = resolve_llm_caller(db, config.id)
        response = chat_completion(
            caller["provider"], caller["api_key"], caller["api_base"], caller["model"],
            [
                {"role": "system", "content": (
                    f"Translate the user's question into {target} search keywords. "
                    "Return only the translation, no quotes or commentary."
                )},
                {"role": "user", "content": query},
            ],
            options={"temperature": 0, "max_tokens": 200},
            timeout=30,
        )
        translated = (response.get("content") or "").strip()
        if translated:
            if len(_TRANSLATIONS) > 512:
                _TRANSLATIONS.clear()
            _TRANSLATIONS[key] = translated
            return translated
    except Exception:
        logger.warning("query translation failed; searching the original query", exc_info=True)
    return query


def _search_query(db: Session, ontology_id: str, query: str) -> str:
    """A Chinese question over an English corpus (and the reverse) has zero
    lexical overlap. Translate at the tool boundary, not by asking the model
    to keep guessing keywords."""
    if not query:
        return query
    query_is_cjk = bool(_CJK.search(query))
    corpus_is_cjk = _corpus_is_cjk(db, ontology_id)
    if query_is_cjk and not corpus_is_cjk:
        return _translate(db, query, "English")
    if not query_is_cjk and corpus_is_cjk:
        return _translate(db, query, "Chinese")
    return query

from app.services.data_access import (
    actor_claims, edge_visible, effective_data_branches, entity_prefilter, relation_allowed, sort_field_allowed,
    take_visible_page, visible_row,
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


MAX_READ_INSTANCES_LIMIT = 200
# A small corpus should be read in one call. Cap the returned text so a large
# ontology cannot blow the model's context budget in a single tool result.
MAX_READ_INSTANCES_CHARS = 200_000


def _read_instances(db: Session, parameters: dict, correlation_id: str, user_id: str) -> tuple[str, dict]:
    ontology_id = parameters.get("ontology_id")
    release_id = parameters.get("release_id")
    query = parameters.get("query") or ""
    entity_type = parameters.get("entity_type") or ""
    # clamp both ends: a missing/zero/negative limit must not silently become
    # "unbounded", and a runaway model-supplied value must not blow the
    # context budget in one call.
    limit = max(1, min(int(parameters.get("limit") or 20), MAX_READ_INSTANCES_LIMIT))
    offset = max(0, int(parameters.get("offset") or 0))
    if not ontology_id or not release_id:
        raise OntologyToolError("READ_PARAMETERS_REQUIRED")
    sort_by = parameters.get("sort_by")
    sort_order = parameters.get("sort_order")
    pg = db.get_bind().dialect.name == "postgresql"
    row_text = "ei.row_data::text" if pg else "ei.row_data"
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
            f"END) {direction} NULLS LAST, ei.updated_at DESC, ei.id ASC"
        )
    else:
        order_clause = "ORDER BY ei.updated_at DESC, ei.id ASC"
    # A Chinese question over an English corpus has no lexical overlap; the
    # boundary translates it once, then the ranked search runs on that text.
    search_query = _search_query(db, ontology_id, query) if (query and pg) else query
    params = {"o": ontology_id, "rid": release_id, "q": f"%{search_query}%"}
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
    # Ranking currently scores the serialized row.  If any grant narrows the
    # projected properties, that would let hidden fields affect score and
    # recall. Fall back to projected-row matching for the mixed/restricted
    # case so the ranking signal never crosses the authorization boundary.
    ranked = bool(query) and pg and not sort_by and all(
        branch.property_allowlist is None for branch in branches
    )
    params["qraw"] = search_query
    if ranked:
        # Lexical hybrid: trigram word similarity (handles partial words and
        # typos) plus full-text rank (handles multi-word questions). Both are
        # indexed by migration 0057; ILIKE stays as the exact-substring channel.
        score_sql = (
            "GREATEST(word_similarity(:qraw, ei.row_data::text), "
            "ts_rank_cd(to_tsvector('simple', ei.row_data::text), "
            "plainto_tsquery('simple', :qraw)))"
        )
        match_sql = (
            f"({row_text} ILIKE :q OR word_similarity(:qraw, ei.row_data::text) >= 0.15 "
            "OR to_tsvector('simple', ei.row_data::text) @@ plainto_tsquery('simple', :qraw))"
        )
    else:
        score_sql = None
        match_sql = f"{row_text} ILIKE :q"
    terms = [term for term in re.split(r"[\W_]+", search_query.lower()) if len(term) >= 2] if ranked else []
    base_where = (
        "WHERE ei.ontology_id = :o AND ei.deleted_at IS NULL "
        f"{entity_filter} "
        "AND EXISTS (SELECT 1 FROM ontology_releases rel WHERE rel.id = :rid "
        "AND rel.ontology_id = ei.ontology_id "
        "AND rel.manifest_projection @> jsonb_build_object('entities', "
        "jsonb_build_array(jsonb_build_object('id', ei.entity_id)))) "
    )
    select_score = f", {score_sql} AS search_score" if score_sql else ""

    def run(match: str | None, order: str, sql_limit: int | None = None,
            apply_terms: bool = True):
        where = base_where + (f" AND {match}" if match else "")
        tail = f" LIMIT {sql_limit}" if sql_limit else ""
        result = db.execute(text(
            "SELECT ei.id AS instance_id, ei.entity_id, ei.revision, ei.row_data"
            f"{select_score} FROM entity_instances ei {where} {order}{tail}"
        ).execution_options(yield_per=200), params).mappings()
        try:
            # The helper reports iterator exhaustion after authorization, so
            # pagination is based on the visible projection rather than the
            # raw SQL candidate count.
            return take_visible_page(
                result, branches, actor_claims(db, user_id), limit + 1,
                query=None if ranked else search_query,
                terms=terms if (ranked and apply_terms) else None,
                offset=offset,
            )
        finally:
            result.close()

    if ranked:
        rows, visible_count, exhausted = run(
            match_sql, f"ORDER BY {score_sql} DESC, ei.updated_at DESC, ei.id ASC"
        )
        if not rows:
            # No lexical hit is a signal, not an empty answer: return the
            # nearest rows by word similarity so the model can still read them.
            # Keep the term check here too: the SQL score reads every field,
            # and the fallback must not turn a hidden-field match into a hit.
            rows, visible_count, exhausted = run(
                None, f"ORDER BY {score_sql} DESC, ei.updated_at DESC, ei.id ASC",
                sql_limit=max(limit * 4, 200),
            )
    else:
        rows, visible_count, exhausted = run(match_sql, order_clause)
    # SQL refetch + revision check on every hit
    results = []
    stale_count = 0
    for hit in rows:
        fresh = db.execute(text(
            "SELECT id, revision FROM entity_instances WHERE id = :id AND deleted_at IS NULL "
            "AND revision = :rev"
        ), {"id": hit["instance_id"], "rev": hit["revision"]}).mappings().one_or_none()
        if not fresh:
            stale_count += 1
            continue
        item = {
            "instance_id": hit["instance_id"], "entity_id": hit["entity_id"],
            "revision": hit["revision"], "row_data": hit["row_data"],
        }
        if score_sql:
            item["score"] = round(float(hit["search_score"]), 3)
        results.append(item)
    page_has_more = len(results) > limit or not exhausted
    if stale_count:
        visible_count = max(0, visible_count - stale_count)
    # A small corpus should be read whole. Stop before the text budget, not
    # before the row limit, so a 124-row transcript fits in one tool result.
    kept: list[dict] = []
    used = 0
    truncated = False
    results = results[:limit]
    page = results
    for row in page:
        size = len(json.dumps(row["row_data"], ensure_ascii=False))
        if kept and used + size > MAX_READ_INSTANCES_CHARS:
            truncated = True
            break
        kept.append(row)
        used += size
    results = kept
    payload = {
        "items": results,
        # Raw SQL counts include rows rejected by row policies and therefore
        # must never be exposed as a user's visible total.  An exact total is
        # emitted only after the authorized iterator is exhausted.
        "offset": offset,
        "has_more": page_has_more or truncated,
        "correlation_id": correlation_id,
    }
    if payload["has_more"]:
        # Do not expose an apparently exact total when authorization or the
        # character budget prevented a complete visible scan.
        payload["total_lower_bound"] = visible_count
    else:
        payload["total"] = visible_count
    if search_query != query:
        payload["query_used"] = search_query
    if payload["has_more"]:
        payload["next_offset"] = offset + len(results)
        payload["total_is_lower_bound"] = True
    if truncated:
        payload["note"] = (
            f"返回的正文已达到 {MAX_READ_INSTANCES_CHARS} 字符上限，还有数据未显示。"
            "请加上 entity_type 或 query 缩小范围。"
        )
    elif not sort_by and len(results) >= limit:
        # A full page without sort_by must state whether it is complete.  The
        # bounded empty-query path uses this note as an explicit completeness
        # signal, while a truncated page must warn callers not to infer a
        # minimum or maximum from an arbitrary prefix.
        if payload["has_more"]:
            payload["note"] = (
                f"结果已达到本次返回上限（{limit} 条），至少还有第 {payload['next_offset']} 条可见数据，"
                "不能当作全部数据。如需查找某字段的最大值/最小值，请改用 sort_by + "
                "sort_order 参数重新查询；如只需某一类实体的数据，加上 entity_type "
                f"参数缩小范围；也可以提高 limit（最多 {MAX_READ_INSTANCES_LIMIT}）。"
            )
        else:
            payload["note"] = f"已返回当前授权范围内的全部 {len(results)} 条数据。"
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
