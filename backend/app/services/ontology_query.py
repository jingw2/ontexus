"""Authorized Ontology queries for context assembly (P4A-CONTEXT).

Bounded, policy-checked, SQL-refetched reads of authoritative instances and
relations through the release-aware candidate interface.  Never executes
writes or Actions.
"""
from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services.data_access import (
    actor_claims, edge_visible, effective_data_branches, entity_prefilter, relation_allowed, take_visible,
)


class OntologyQueryError(Exception):
    """The query could not be authorized or completed (fail closed)."""


def query_instances(
    db: Session, *, ontology_id: str, release_id: str, entity_id: str | None = None,
    query: str | None = None, user_id: str | None = None, limit: int = 20,
) -> list[dict]:
    """Instance rows for an entity (optionally filtered), release-checked and
    authorized by read_instances data grant branches (app.services.data_access),
    filtered and projected before the limit.  Every hit is SQL-refetched by revision."""
    branches = effective_data_branches(db, user_id=user_id or "", ontology_id=ontology_id,
                                       capability="read_instances")
    if not branches:
        return []
    params: dict = {"o": ontology_id, "rid": release_id}
    filters = [
        "ei.ontology_id = :o",
        "ei.deleted_at IS NULL",
        "EXISTS (SELECT 1 FROM ontology_releases rel WHERE rel.id = :rid "
        "AND rel.ontology_id = ei.ontology_id "
        "AND rel.manifest_projection @> jsonb_build_object('entities', "
        "jsonb_build_array(jsonb_build_object('id', ei.entity_id))))",
    ]
    if entity_id:
        filters.append("ei.entity_id = :eid")
        params["eid"] = entity_id
    if query:
        filters.append("ei.row_data::text ILIKE :q")
        params["q"] = f"%{query}%"
    allowed_entities = entity_prefilter(branches)
    if allowed_entities is not None:
        filters.append("ei.entity_id = ANY(:allowed_entities)")
        params["allowed_entities"] = sorted(allowed_entities)
    result = db.execute(text(
        "SELECT ei.id AS instance_id, ei.entity_id, ei.revision, ei.row_data "
        "FROM entity_instances ei WHERE " + " AND ".join(filters) + " "
        "ORDER BY ei.updated_at DESC, ei.id ASC"
    ).execution_options(yield_per=200), params).mappings()
    try:
        rows = take_visible(result, branches, actor_claims(db, user_id or ""), limit, query=query)
    finally:
        result.close()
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
    return results


def query_relations(
    db: Session, *, ontology_id: str, release_id: str, instance_id: str,
    user_id: str | None = None, limit: int = 20,
) -> list[dict]:
    """One-hop relations from an instance, authorized by traverse_relations data
    grant branches: the relation type must be allowed and both endpoints visible."""
    branches = effective_data_branches(db, user_id=user_id or "", ontology_id=ontology_id,
                                       capability="traverse_relations")
    if not branches:
        return []
    rows = db.execute(text(
        "SELECT eir.id AS edge_id, eir.source_instance_id, eir.target_instance_id, "
        "eir.relation_definition_id, eir.properties "
        "FROM entity_instance_relations eir "
        "WHERE eir.ontology_id = :o AND eir.deleted_at IS NULL "
        "AND (eir.source_instance_id = :iid OR eir.target_instance_id = :iid) "
        "AND EXISTS (SELECT 1 FROM ontology_releases rel WHERE rel.id = :rid "
        "AND rel.ontology_id = eir.ontology_id "
        "AND rel.manifest_projection @> jsonb_build_object('relations', "
        "jsonb_build_array(jsonb_build_object('id', eir.relation_definition_id)))) "
        "ORDER BY eir.id"
    ), {"o": ontology_id, "rid": release_id, "iid": instance_id}).mappings().all()
    rows = [dict(r) for r in rows if relation_allowed(branches, r["relation_definition_id"])]
    ids = {r["source_instance_id"] for r in rows} | {r["target_instance_id"] for r in rows}
    actor = actor_claims(db, user_id or "")
    endpoints = {e["id"]: dict(e) for e in db.execute(text(
        "SELECT id, entity_id, row_data FROM entity_instances "
        "WHERE ontology_id = :o AND deleted_at IS NULL AND id = ANY(:ids)"
    ), {"o": ontology_id, "ids": sorted(ids)}).mappings().all()} if ids else {}
    return [r for r in rows if edge_visible(branches, r["relation_definition_id"], endpoints.get(r["source_instance_id"]),
                                            endpoints.get(r["target_instance_id"]), actor)][:limit]
