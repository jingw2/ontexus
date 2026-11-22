"""S0：图固定模板接口的结果经 SQL 回读，不属于本体（或已在 SQL 删除）的节点不返回（spec §4.7 遗留，§12）"""
from unittest.mock import MagicMock

from app.services.v2.graph.graph_analytics import GraphAnalyticsService


def _svc(rows):
    neo4j = MagicMock()
    neo4j.available = True
    neo4j.run_cypher.return_value = rows
    return GraphAnalyticsService(neo4j=neo4j)


def known(*ids):
    return lambda candidates: {i for i in candidates if i in ids}


def test_shortest_path_through_an_unknown_node_is_not_returned():
    path = [{"id": "e1", "node_key": "a"}, {"id": "e2", "node_key": "ghost"}, {"id": "e3", "node_key": "c"}]
    rows = [{"path_nodes": path, "path_length": 2}]
    assert _svc(rows).shortest_path("o", "e1", "e3", known_ids=known("a", "c"))["path"] == []
    assert _svc(rows).shortest_path("o", "e1", "e3", known_ids=known("a", "ghost", "c"))["length"] == 2


def test_node_degree_counts_only_known_neighbors():
    rows = [{"node_key": "a",
             "outs": [{"rel": "r1", "key": "b"}, {"rel": "r2", "key": "ghost"}],
             "ins": [{"rel": "r3", "key": "b"}, {"rel": None, "key": None}]}]
    result = _svc(rows).node_degree("o", "e1", known_ids=known("a", "b"))
    assert (result["out_degree"], result["in_degree"]) == (1, 1)
    assert _svc(rows).node_degree("o", "e1", known_ids=known("b"))["out_degree"] == 0


def test_top_nodes_drop_unknown_nodes_and_neighbors():
    rows = [
        {"node_id": "e1", "labels": [], "name": "A", "node_key": "a", "neighbors": [
            {"rel": "r1", "key": "b"}, {"rel": "r2", "key": "ghost"}, {"rel": "r3", "key": "ghost"}]},
        {"node_id": "e2", "labels": [], "name": "B", "node_key": "b", "neighbors": [
            {"rel": "r1", "key": "a"}, {"rel": "r4", "key": "c"}]},
        {"node_id": "e9", "labels": [], "name": "G", "node_key": "ghost", "neighbors": [
            {"rel": "r2", "key": "a"}, {"rel": "r3", "key": "a"}, {"rel": "r5", "key": "b"}]},
    ]
    result = _svc(rows).top_connected_nodes("o", limit=10, known_ids=known("a", "b", "c"))
    assert [(n["node_id"], n["degree"]) for n in result] == [("e2", 2), ("e1", 1)]
    assert "neighbors" not in result[0] and "node_key" not in result[0]


def test_neighbors_endpoint_drops_rows_through_unknown_nodes(client, editor_user, monkeypatch):
    from app.routers.v2 import graph as graph_router
    from app.services.auth_service import create_access_token

    neo4j = MagicMock()
    neo4j.available = True
    neo4j.run_cypher.return_value = [
        {"n": {"id": "a"}, "r": [], "m": {"id": "b"}, "path_nodes": [{"id": "a"}, {"id": "b"}]},
        {"n": {"id": "a"}, "r": [], "m": {"id": "c"}, "path_nodes": [{"id": "a"}, {"id": "ghost"}, {"id": "c"}]},
    ]
    monkeypatch.setattr(graph_router, "get_neo4j", lambda: neo4j)
    monkeypatch.setattr(graph_router, "_known_node_ids", lambda db, ontology_id: known("a", "b", "c"))
    client.app.dependency_overrides[graph_router._require_read] = lambda: None
    try:
        token = create_access_token({"sub": editor_user.id, "role": "editor"})
        r = client.get("/api/v2/ontologies/o-1/graph/neighbors/x", headers={"Authorization": f"Bearer {token}"})
    finally:
        client.app.dependency_overrides.pop(graph_router._require_read, None)
    assert r.status_code == 200, r.text
    assert r.json()["results"] == [{"n": {"id": "a"}, "r": [], "m": {"id": "b"}}]


def test_top_nodes_reads_back_in_one_lookup():
    calls = []

    def lookup(ids):
        calls.append(set(ids))
        return {"a", "b"} & ids

    rows = [{"node_id": f"e{i}", "labels": [], "name": str(i), "node_key": "a" if i % 2 else "b",
             "neighbors": [{"rel": f"r{i}", "key": "b"}]} for i in range(50)]
    assert len(_svc(rows).top_connected_nodes("o", limit=5, known_ids=lookup)) == 5
    assert len(calls) == 1


def test_known_node_ids_ignores_soft_deleted_instances(db):
    from datetime import datetime, timezone

    from app.models.entity import Entity
    from app.models.entity_instance import EntityInstance
    from app.routers.v2.graph import _known_node_ids

    db.add(Entity(id="ent", ontology_id="o-1", name_cn="e", name_en="e"))
    db.add_all([EntityInstance(id="live", entity_id="ent", ontology_id="o-1", row_identity="1", row_data={}),
                EntityInstance(id="gone", entity_id="ent", ontology_id="o-1", row_identity="2", row_data={},
                               deleted_at=datetime.now(timezone.utc))])
    db.commit()
    assert _known_node_ids(db, "o-1")({"ent", "live", "gone"}) == {"ent", "live"}
