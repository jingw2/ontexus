"""v2 Graph API — 基于 Neo4j"""
from __future__ import annotations
import hashlib
import logging
import time
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from app.deps import get_current_user, require_editor
from app.models.user import User
from app.services.publication.working_copy import OntologyWorkingCopyService
from app.services.relation_dedup import dedupe_relation_edges as _dedupe_relation_edges
from app.database import SessionLocal
from sqlalchemy.orm import Session
from app.services.ontology_access import GrantDenied, require_project_grant
from limits import parse as parse_limit
from app.limiter import limiter
from app.services.v2.graph.safe_cypher import CypherRejected, compile_user_cypher, verified_rows

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(get_current_user)])


def get_neo4j():
    from app.services.v2.graph.neo4j_service import Neo4jService
    return Neo4jService()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _require_read(ontology_id: str, db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    try:
        require_project_grant(db, actor, ontology_id, "read")
    except GrantDenied as exc:
        raise HTTPException(status_code=404, detail="ONTOLOGY_NOT_FOUND") from exc


def _require_edit(ontology_id: str, db: Session = Depends(get_db), actor: User = Depends(require_editor)):
    try:
        require_project_grant(db, actor, ontology_id, "edit")
    except GrantDenied as exc:
        raise HTTPException(status_code=404, detail="ONTOLOGY_NOT_FOUND") from exc


GRAPH_QUERY_RATE = parse_limit("30/minute")


def _graph_query_rate_limit(actor: User = Depends(get_current_user)):
    """用户 Cypher / NL 查询按用户限流（与 slowapi 共用存储）"""
    if limiter.enabled and not limiter.limiter.hit(GRAPH_QUERY_RATE, "graph_query", actor.id):
        raise HTTPException(status_code=429, detail="GRAPH_QUERY_RATE_LIMITED")


class CypherRequest(BaseModel):
    query: str
    params: dict = {}


@router.get("/{ontology_id}/graph", dependencies=[Depends(_require_read)])
def get_graph(ontology_id: str, limit: int = 200, label_filter: str | None = None):
    """返回本体图谱数据 (Neovis.js 兼容格式)"""
    svc = get_neo4j()
    if not svc.available:
        return _sqlite_graph_data(ontology_id, limit=limit, label_filter=label_filter)
    try:
        data = svc.get_graph_data(ontology_id, limit=limit, label_filter=label_filter)
    except Exception:
        # 共享 driver 缓存期间 Neo4j 宕机 → 回退 SQLite 而非 500
        svc.close()
        return _sqlite_graph_data(ontology_id, limit=limit, label_filter=label_filter)
    svc.close()
    # Neo4j 可用但该 ontology 无数据（如简易 LLM 路线未同步写入）→ 回退 SQLite
    if not data.get("nodes"):
        return _sqlite_graph_data(ontology_id, limit=limit, label_filter=label_filter)
    data["neo4j_available"] = True
    return data


def _sqlite_graph_data(ontology_id: str, limit: int = 200, label_filter: str | None = None) -> dict:
    from app.models.entity import Entity
    from app.models.relation import Relation

    db = SessionLocal()
    try:
        query = db.query(Entity).filter(Entity.ontology_id == ontology_id)
        if label_filter:
            query = query.filter(Entity.type == label_filter)
        entities = query.limit(limit).all()
        entity_ids = {e.id for e in entities}
        relations = db.query(Relation).filter(Relation.ontology_id == ontology_id).all()
        edges = _dedupe_relation_edges(
            r for r in relations
            if r.source_entity in entity_ids and r.target_entity in entity_ids
        )
        nodes = [
            {
                "id": e.id,
                "labels": [e.type or "OntologyEntity"],
                "properties": {
                    **(e.properties or {}),
                    "id": e.id,
                    "source_id": e.id,
                    "ontology_id": ontology_id,
                    "name_cn": e.name_cn or "",
                    "name_en": e.name_en or "",
                    "name": e.name_cn or e.name_en or e.id,
                    "type": e.type or "",
                    "description": e.description or "",
                    "confidence": e.confidence or 1.0,
                    "version": e.version or "v0.1",
                },
            }
            for e in entities
        ]
        return {
            "nodes": nodes,
            "edges": edges,
            "neo4j_available": False,
            "fallback": "sqlite",
        }
    finally:
        db.close()


@router.get("/{ontology_id}/graph/quality", dependencies=[Depends(_require_read)])
def graph_quality(ontology_id: str):
    from app.models.entity import Entity
    from app.models.relation import Relation
    from collections import Counter

    db = SessionLocal()
    try:
        entities = db.query(Entity).filter(Entity.ontology_id == ontology_id).all()
        relations = db.query(Relation).filter(Relation.ontology_id == ontology_id).all()
        entity_ids = {e.id for e in entities}
        connected_ids = {r.source_entity for r in relations} | {r.target_entity for r in relations}
        orphan_relations = [
            r.id for r in relations
            if r.source_entity not in entity_ids or r.target_entity not in entity_ids
        ]
        isolated = [e.id for e in entities if e.id not in connected_ids]
        names = [e.name_cn for e in entities if e.name_cn]
        duplicate_names = {name: count for name, count in Counter(names).items() if count > 1}
        object_types = Counter(e.type or "Entity" for e in entities)
        relation_types = Counter(r.type or "RELATED" for r in relations)
        node_count = len(entities)
        edge_count = len(relations)
        duplicate_name_instances = sum(duplicate_names.values())
        quality_score = 1.0
        if node_count:
            quality_score -= min(0.4, len(isolated) / node_count * 0.4)
            quality_score -= min(0.25, duplicate_name_instances / node_count * 0.25)
        if edge_count:
            quality_score -= min(0.25, len(orphan_relations) / edge_count * 0.25)
        return {
            "ontology_id": ontology_id,
            "node_count": node_count,
            "edge_count": edge_count,
            "isolated_node_count": len(isolated),
            "orphan_relation_count": len(orphan_relations),
            "duplicate_display_name_count": duplicate_name_instances,
            "object_type_counts": dict(object_types),
            "relation_type_counts": dict(relation_types),
            "relation_density": round(edge_count / node_count, 4) if node_count else 0,
            "quality_score": round(max(0.0, quality_score), 4),
            "samples": {
                "isolated_node_ids": isolated[:10],
                "orphan_relation_ids": orphan_relations[:10],
                "duplicate_display_names": dict(list(duplicate_names.items())[:10]),
            },
        }
    finally:
        db.close()


@router.get("/{ontology_id}/integrations/status", dependencies=[Depends(_require_read)])
def integration_status(ontology_id: str):
    neo = get_neo4j()
    neo_available = neo.available
    if neo_available:
        neo.close()
    from app.services.v2.vector.chroma_service import ChromaService
    chroma = ChromaService()
    return {
        "ontology_id": ontology_id,
        "neo4j": {"available": neo_available},
        "chroma": {"available": chroma.available, "entity_count": chroma.count(ontology_id)},
    }


@router.post("/{ontology_id}/graph/cypher",
             dependencies=[Depends(require_editor), Depends(_require_read), Depends(_graph_query_rate_limit)])
def run_cypher(ontology_id: str, body: CypherRequest,
               db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    """执行用户 Cypher：重新生成为隔离到本体的只读查询，结果经 SQL 回读校验（设计 §4.7）"""
    params = dict(body.params or {})
    params["ontology_id"] = ontology_id  # 兼容查询中的 $ontology_id；隔离不依赖它
    try:
        compiled = compile_user_cypher(body.query, params, ontology_id)
    except CypherRejected as e:
        _audit_graph_query(actor, ontology_id, "cypher", body.query, None, rejected=str(e))
        raise HTTPException(400, str(e)) from e

    svc = get_neo4j()
    if not svc.available:
        return {"results": [], "neo4j_available": False}
    from neo4j.exceptions import ClientError
    started = time.monotonic()
    try:
        rows = svc.run_read_cypher(compiled.text, compiled.params)
    except ClientError as e:  # 只读拒绝、超时、Neo4j 侧语义错误
        raise HTTPException(400, f"{e.code}: {e.message}") from e
    finally:
        svc.close()
    results = verified_rows(rows, compiled, _known_node_ids(db, ontology_id))
    _audit_graph_query(actor, ontology_id, "cypher", body.query, compiled,
                       rows=len(results), elapsed=time.monotonic() - started)
    return {"results": results, "neo4j_available": True}


def _known_node_ids(db: Session, ontology_id: str):
    """见证列回读：返回给定 id 中属于本体的 Entity / EntityInstance id"""
    from app.models.entity import Entity
    from app.models.entity_instance import EntityInstance

    def lookup(ids: set) -> set:
        candidates = sorted(i for i in ids if isinstance(i, str) and i)
        found: set = set()
        for i in range(0, len(candidates), 500):
            chunk = candidates[i:i + 500]
            found.update(row[0] for row in db.query(Entity.id).filter(
                Entity.ontology_id == ontology_id, Entity.id.in_(chunk)))
            found.update(row[0] for row in db.query(EntityInstance.id).filter(
                EntityInstance.ontology_id == ontology_id, EntityInstance.deleted_at.is_(None),
                EntityInstance.id.in_(chunk)))
        return found
    return lookup


def _audit_graph_query(actor: User, ontology_id: str, source: str, original: str,
                       compiled, rows: int = 0, elapsed: float = 0.0, rejected: str | None = None) -> None:
    logger.info(
        "graph_query user=%s ontology=%s source=%s query_sha256=%s rejected=%s rows=%d ms=%d compiled=%s",
        actor.id, ontology_id, source, hashlib.sha256(original.encode()).hexdigest(), rejected,
        rows, int(elapsed * 1000), compiled.text if compiled else None,
    )


@router.get("/{ontology_id}/graph/neighbors/{node_id}", dependencies=[Depends(_require_read)])
def get_neighbors(ontology_id: str, node_id: str, depth: int = 1, db: Session = Depends(get_db)):
    """查询节点邻居；路径上的节点经 SQL 回读，有一个不认识整行丢弃"""
    svc = get_neo4j()
    if not svc.available:
        return {"nodes": [], "edges": [], "neo4j_available": False}
    query = f"""
    MATCH path = (n)-[r*1..{min(depth, 5)}]-(m)
    WHERE elementId(n) = $node_id AND n.ontology_id = $ontology_id
      AND all(node IN nodes(path) WHERE node.ontology_id = $ontology_id)
    RETURN n, r, m, nodes(path) AS path_nodes LIMIT 100
    """
    results = svc.run_cypher(query, {"node_id": node_id, "ontology_id": ontology_id})
    svc.close()
    known = _known_node_ids(db, ontology_id)
    verified = []
    for row in results:
        keys = [node.get("id") for node in row.pop("path_nodes", [])]
        if keys and all(keys) and known(set(keys)) == set(keys):
            verified.append(row)
    return {"results": verified, "neo4j_available": True}


# ── 自然语言查询 ──────────────────────────────────────────────────────

class NLQueryRequest(BaseModel):
    question: str


@router.post("/{ontology_id}/graph/ask",
             dependencies=[Depends(require_editor), Depends(_require_read), Depends(_graph_query_rate_limit)])
def nl_query(ontology_id: str, body: NLQueryRequest,
             db: Session = Depends(get_db), actor: User = Depends(get_current_user)):
    """自然语言 → Cypher → 图数据；生成的 Cypher 与用户 Cypher 走同一条隔离链路"""
    from app.services.v2.graph.nl2cypher import NL2CypherService
    plan = NL2CypherService().translate(body.question, _graph_schema(db, ontology_id))

    try:
        compiled = compile_user_cypher(plan.cypher, {"ontology_id": ontology_id}, ontology_id)
    except CypherRejected as e:
        _audit_graph_query(actor, ontology_id, "nl", plan.cypher, None, rejected=str(e))
        return {"results": [], "cypher": plan.cypher, "error": str(e), "neo4j_available": True}

    svc = get_neo4j()
    if not svc.available:
        return {"results": [], "cypher": compiled.text, "explanation": plan.explanation, "neo4j_available": False}

    started = time.monotonic()
    try:
        rows = svc.run_read_cypher(compiled.text, compiled.params)
    except Exception as e:
        return {"results": [], "cypher": compiled.text, "error": str(e), "neo4j_available": True}
    finally:
        svc.close()
    results = verified_rows(rows, compiled, _known_node_ids(db, ontology_id))
    _audit_graph_query(actor, ontology_id, "nl", plan.cypher, compiled,
                       rows=len(results), elapsed=time.monotonic() - started)
    return {
        "results": results,
        "cypher": compiled.text,
        "explanation": plan.explanation,
        "confidence": plan.confidence,
        "neo4j_available": True,
    }


def _graph_schema(db: Session, ontology_id: str) -> dict:
    """NL→Cypher 提示用的图模式，只取本体自己的类型（不接受客户端传入）"""
    from app.models.entity import Entity
    from app.models.relation import Relation
    labels = sorted({t for (t,) in db.query(Entity.type).filter(Entity.ontology_id == ontology_id) if t})
    rel_types = sorted({
        t.upper().replace(" ", "_").replace("-", "_")
        for (t,) in db.query(Relation.type).filter(Relation.ontology_id == ontology_id) if t
    })
    return {"node_labels": labels, "relationship_types": rel_types}


# ── 高级图分析 ─────────────────────────────────────────────────────────

@router.get("/{ontology_id}/graph/path", dependencies=[Depends(_require_read)])
def graph_path(ontology_id: str, src: str, tgt: str, db: Session = Depends(get_db)):
    """两节点间最短路径"""
    from app.services.v2.graph.graph_analytics import GraphAnalyticsService
    svc = GraphAnalyticsService()
    return svc.shortest_path(ontology_id, src, tgt, known_ids=_known_node_ids(db, ontology_id))


@router.get("/{ontology_id}/graph/degree/{node_id}", dependencies=[Depends(_require_read)])
def node_degree(ontology_id: str, node_id: str, db: Session = Depends(get_db)):
    """查询节点度数（入度 + 出度）"""
    from app.services.v2.graph.graph_analytics import GraphAnalyticsService
    svc = GraphAnalyticsService()
    return svc.node_degree(ontology_id, node_id, known_ids=_known_node_ids(db, ontology_id))


@router.get("/{ontology_id}/graph/top-nodes", dependencies=[Depends(_require_read)])
def top_nodes(ontology_id: str, limit: int = 10, db: Session = Depends(get_db)):
    """返回连接数最多的 Top-N 节点"""
    from app.services.v2.graph.graph_analytics import GraphAnalyticsService
    svc = GraphAnalyticsService()
    return {"nodes": svc.top_connected_nodes(ontology_id, limit, known_ids=_known_node_ids(db, ontology_id))}


@router.post("/{ontology_id}/graph/sync", dependencies=[Depends(_require_edit)])
def sync_graph(ontology_id: str, current_user: User = Depends(require_editor)):
    """将 SQLite 实体/关系全量同步到 Neo4j"""
    from app.database import SessionLocal
    from app.models.entity import Entity
    from app.models.relation import Relation

    neo = get_neo4j()
    if not neo.available:
        return {"synced": False, "reason": "Neo4j unavailable"}

    db = SessionLocal()
    try:
        entities = db.query(Entity).filter(Entity.ontology_id == ontology_id).all()
        relations = db.query(Relation).filter(Relation.ontology_id == ontology_id).all()

        # Build entity id -> neo4j label map (use type as label, fallback Entity)
        entity_label_map: dict[str, str] = {}

        # Batch upsert entities
        batch = []
        for e in entities:
            label = (e.type or "Entity").replace(" ", "_")
            entity_label_map[e.id] = label
            props = {
                **(e.properties or {}),
                "id": e.id,           # SQLite UUID 优先，覆盖 properties 里的 id
                "source_id": e.id,
                "ontology_id": ontology_id,
                "name_cn": e.name_cn or "",
                "name": e.name_cn or "",
                "name_en": e.name_en or "",
                "type": e.type or "",
                "description": e.description or "",
                "confidence": e.confidence or 1.0,
                "version": e.version or "v0.1",
            }
            # Use generic label for batch
            batch.append(props)

        # Upsert all as generic "OntologyEntity" first (fast batch)
        synced_entities = neo.batch_upsert_entities("OntologyEntity", batch, key_field="id")

        # Upsert relations
        synced_relations = 0
        for r in relations:
            src_label = entity_label_map.get(r.source_entity, "OntologyEntity")
            tgt_label = entity_label_map.get(r.target_entity, "OntologyEntity")
            rel_type = (r.type or "RELATED").upper().replace(" ", "_").replace("-", "_")
            ok = neo.upsert_relation(
                "OntologyEntity", r.source_entity,
                "OntologyEntity", r.target_entity,
                rel_type,
                props={"ontology_id": ontology_id, "confidence": r.confidence or 1.0},
            )
            if ok:
                synced_relations += 1

        neo.close()
        return {
            "synced": True,
            "entities": synced_entities,
            "relations": synced_relations,
            "ontology_id": ontology_id,
        }
    finally:
        db.close()
