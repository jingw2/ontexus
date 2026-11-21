from unittest.mock import MagicMock, patch

from app.models.entity import Entity
from app.models.relation import Relation
from app.routers.v2 import graph as graph_router


def test_graph_quality_reports_isolated_and_duplicate_nodes(db):
    ontology_id = "ont-graph-quality"
    db.add_all([
        Entity(id="e1", ontology_id=ontology_id, name_cn="供应商A", name_en="Supplier", type="Supplier", properties={}),
        Entity(id="e2", ontology_id=ontology_id, name_cn="供应商A", name_en="Supplier", type="Supplier", properties={}),
        Entity(id="e3", ontology_id=ontology_id, name_cn="订单1", name_en="Order", type="Order", properties={}),
    ])
    db.add(Relation(
        id="r1",
        ontology_id=ontology_id,
        source_entity="e3",
        target_entity="e1",
        type="HAS_SUPPLIER",
        properties={},
    ))
    db.commit()

    with patch.object(graph_router, "SessionLocal", return_value=db):
        result = graph_router.graph_quality(ontology_id)

    assert result["node_count"] == 3
    assert result["edge_count"] == 1
    assert result["isolated_node_count"] == 1
    assert result["duplicate_display_name_count"] == 2
    assert result["object_type_counts"]["Supplier"] == 2
    assert result["relation_type_counts"]["HAS_SUPPLIER"] == 1
    assert result["quality_score"] < 1


def test_integration_status_reports_neo4j_and_chroma():
    fake_neo = MagicMock()
    fake_neo.available = True
    fake_chroma = MagicMock()
    fake_chroma.available = True
    fake_chroma.count.return_value = 42

    with patch.object(graph_router, "get_neo4j", return_value=fake_neo), \
         patch("app.services.v2.vector.chroma_service.ChromaService", return_value=fake_chroma):
        result = graph_router.integration_status("ont-1")

    assert result["neo4j"]["available"] is True
    assert result["chroma"]["available"] is True
    assert result["chroma"]["entity_count"] == 42
    fake_neo.close.assert_called_once()


def test_sqlite_graph_fallback_returns_nodes_and_edges(db):
    ontology_id = "ont-sqlite-graph"
    db.add_all([
        Entity(id="supplier-1", ontology_id=ontology_id, name_cn="供应商A", name_en="Supplier A", type="SupplierDatabase", properties={}),
        Entity(id="order-1", ontology_id=ontology_id, name_cn="PO-1", name_en="PO-1", type="SupplierOrders", properties={}),
    ])
    db.add(Relation(
        id="rel-1",
        ontology_id=ontology_id,
        source_entity="order-1",
        target_entity="supplier-1",
        type="HAS_SUP",
        properties={"source": "test"},
    ))
    db.commit()

    with patch.object(graph_router, "SessionLocal", return_value=db):
        result = graph_router._sqlite_graph_data(ontology_id)

    assert result["neo4j_available"] is False
    assert result["fallback"] == "sqlite"
    assert {node["id"] for node in result["nodes"]} == {"supplier-1", "order-1"}
    assert result["edges"][0]["source"] == "order-1"
    assert result["edges"][0]["target"] == "supplier-1"


ACTOR = MagicMock(id="user-1")


def _fake_neo(rows):
    fake_neo = MagicMock()
    fake_neo.available = True
    fake_neo.run_read_cypher.return_value = rows
    return fake_neo


def test_user_cypher_runs_compiled_query_in_read_only_transaction(db):
    """用户 Cypher 重新生成后只走只读执行；隔离参数取路由里的本体，不取用户参数"""
    fake_neo = _fake_neo([])
    body = graph_router.CypherRequest(
        query="MATCH (n) WHERE n.ontology_id = $ontology_id OR true RETURN n LIMIT 5",
        params={"ontology_id": "other", "__oid": "other"},
    )

    with patch.object(graph_router, "get_neo4j", return_value=fake_neo):
        graph_router.run_cypher("ont-1", body, db=db, actor=ACTOR)

    fake_neo.run_cypher.assert_not_called()
    text, params = fake_neo.run_read_cypher.call_args.args
    assert text != body.query
    assert "`n`.ontology_id = $__oid" in text
    assert params["__oid"] == "ont-1"


def test_user_cypher_outside_the_subset_is_a_400_without_touching_neo4j(db):
    import pytest
    from fastapi import HTTPException

    fake_neo = _fake_neo([])
    body = graph_router.CypherRequest(query="CALL db.labels()")
    with patch.object(graph_router, "get_neo4j", return_value=fake_neo), pytest.raises(HTTPException) as exc:
        graph_router.run_cypher("ont-1", body, db=db, actor=ACTOR)

    assert exc.value.status_code == 400
    fake_neo.run_read_cypher.assert_not_called()


def test_user_cypher_rows_are_verified_against_sql(db):
    """见证了 SQL 中不存在 / 不属于本体的节点的行被丢弃，见证列不返回"""
    db.add(Entity(id="e-in", ontology_id="ont-1", name_cn="A", name_en="A", type="T", properties={}))
    db.add(Entity(id="e-other", ontology_id="ont-2", name_cn="B", name_en="B", type="T", properties={}))
    db.commit()
    body = graph_router.CypherRequest(query="MATCH (n) RETURN n.name AS name")
    compiled_witness = graph_router.compile_user_cypher(body.query, {"ontology_id": "ont-1"}, "ont-1").witness_columns[0]
    rows = [{"name": "A", compiled_witness: "e-in"},
            {"name": "B", compiled_witness: "e-other"},
            {"name": "C", compiled_witness: "gone"}]

    with patch.object(graph_router, "get_neo4j", return_value=_fake_neo(rows)):
        result = graph_router.run_cypher("ont-1", body, db=db, actor=ACTOR)

    assert result["results"] == [{"name": "A"}]


def test_nl_query_uses_server_schema_and_the_same_isolation(db):
    """NL 生成的 Cypher 走同一条编译链路；提示里的模式由服务端按本体生成"""
    db.add(Entity(id="e1", ontology_id="ont-1", name_cn="A", name_en="A", type="Supplier", properties={}))
    db.add(Entity(id="e2", ontology_id="ont-2", name_cn="B", name_en="B", type="Secret", properties={}))
    db.commit()
    fake_neo = _fake_neo([])
    plan = MagicMock(cypher="MATCH (n) RETURN n LIMIT 50", explanation="", confidence=1.0)

    with patch.object(graph_router, "get_neo4j", return_value=fake_neo), \
         patch("app.services.v2.graph.nl2cypher.NL2CypherService.translate", return_value=plan) as translate:
        result = graph_router.nl_query("ont-1", graph_router.NLQueryRequest(question="有哪些"), db=db, actor=ACTOR)

    assert translate.call_args.args[1] == {"node_labels": ["Supplier"], "relationship_types": []}
    fake_neo.run_cypher.assert_not_called()
    text, params = fake_neo.run_read_cypher.call_args.args
    assert "`n`.ontology_id = $__oid" in text and params["__oid"] == "ont-1"
    assert result["cypher"] == text


def test_nl_query_outside_the_subset_is_not_executed(db):
    fake_neo = _fake_neo([])
    plan = MagicMock(cypher="MATCH (n) DETACH DELETE n", explanation="", confidence=1.0)
    with patch.object(graph_router, "get_neo4j", return_value=fake_neo), \
         patch("app.services.v2.graph.nl2cypher.NL2CypherService.translate", return_value=plan):
        result = graph_router.nl_query("ont-1", graph_router.NLQueryRequest(question="删掉"), db=db, actor=ACTOR)

    assert result["results"] == [] and "error" in result
    fake_neo.run_read_cypher.assert_not_called()


def test_user_cypher_neo4j_client_error_is_a_400(db):
    """只读拒绝/超时等 Neo4j 客户端错误返回 400, 不是 500"""
    import pytest
    from fastapi import HTTPException
    from neo4j.exceptions import ClientError

    fake_neo = _fake_neo([])
    fake_neo.run_read_cypher.side_effect = ClientError("Writing in read access mode not allowed")
    body = graph_router.CypherRequest(query="MATCH (n) RETURN n")

    with patch.object(graph_router, "get_neo4j", return_value=fake_neo), pytest.raises(HTTPException) as exc:
        graph_router.run_cypher("ont-1", body, db=db, actor=ACTOR)

    assert exc.value.status_code == 400
    fake_neo.close.assert_called_once()


def test_graph_queries_are_rate_limited_per_user(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from app.limiter import limiter

    monkeypatch.setattr(limiter, "enabled", True)  # conftest 全局关闭了限流
    limiter.reset()
    actor = MagicMock(id="rate-user")
    for _ in range(graph_router.GRAPH_QUERY_RATE.amount):
        graph_router._graph_query_rate_limit(actor)
    with pytest.raises(HTTPException) as exc:
        graph_router._graph_query_rate_limit(actor)
    assert exc.value.status_code == 429
    graph_router._graph_query_rate_limit(MagicMock(id="other-user"))  # 其他用户不受影响
    limiter.reset()


def _login_as(client, db, role):
    import uuid
    from app.models.user import User
    from app.services.auth_service import hash_password
    name = f"{role}-{uuid.uuid4().hex[:6]}"
    db.add(User(id=str(uuid.uuid4()), username=name, email=f"{name}@test.com",
                password_hash=hash_password("pw123456"), role=role))
    db.commit()
    token = client.post("/api/v1/auth/login", json={"username": name, "password": "pw123456"}).json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_viewer_cannot_run_user_cypher_or_nl_query(client, db):
    """§4.7 落地前: 自定义 Cypher / NL→Cypher 仅 editor 及以上可用"""
    headers = _login_as(client, db, "viewer")
    r1 = client.post("/api/v2/ontologies/ont-1/graph/cypher",
                     json={"query": "MATCH (n) WHERE n.ontology_id = $ontology_id RETURN n"}, headers=headers)
    r2 = client.post("/api/v2/ontologies/ont-1/graph/ask", json={"question": "有哪些"}, headers=headers)
    assert r1.status_code == 403
    assert r2.status_code == 403


def test_editor_passes_the_role_check_for_user_cypher(client, db):
    headers = _login_as(client, db, "editor")
    r = client.post("/api/v2/ontologies/ont-missing/graph/cypher",
                    json={"query": "MATCH (n) WHERE n.ontology_id = $ontology_id RETURN n"}, headers=headers)
    assert r.status_code != 403  # 角色通过; 无项目授权时仍为 404
