"""图查询隔离 — 在真实 Neo4j 上跑绕过测试集 B1–B11（设计 §4.7）

需要 NEO4J_TEST_URI / NEO4J_TEST_USER / NEO4J_TEST_PASSWORD；未设置时跳过。
两个本体 A、B 的数据写在同一个 Neo4j 里，并造一条“脏”的跨本体边
（同步碰撞会产生这种边），任何查询都不得从 A 的入口读到 B 的数据。
"""
import os
import uuid

import pytest

from app.services.v2.graph.neo4j_service import Neo4jService
from app.services.v2.graph.safe_cypher import CypherRejected, compile_user_cypher, verified_rows

pytestmark = pytest.mark.skipif(not os.environ.get("NEO4J_TEST_URI"), reason="NEO4J_TEST_URI not set")


@pytest.fixture(scope="module")
def graph():
    svc = Neo4jService(uri=os.environ["NEO4J_TEST_URI"], user=os.environ.get("NEO4J_TEST_USER", "neo4j"),
                       password=os.environ.get("NEO4J_TEST_PASSWORD", ""))
    assert svc.available
    a, b = f"ont-a-{uuid.uuid4().hex[:8]}", f"ont-b-{uuid.uuid4().hex[:8]}"
    svc.run_cypher(
        """
        CREATE (a1:Supplier {id: $a + '-1', ontology_id: $a, name: 'A1', secret: 'a-secret'}),
               (a2:Supplier {id: $a + '-2', ontology_id: $a, name: 'A2'}),
               (b1:Supplier {id: $b + '-1', ontology_id: $b, name: 'B1', secret: 'b-secret'}),
               (b2:Hidden {id: $b + '-2', ontology_id: $b, name: 'B2'}),
               (a1)-[:SUPPLIES {ontology_id: $a}]->(a2),
               (a1)-[:LEAKS {ontology_id: $a}]->(b1),
               (b1)-[:LEAKS {ontology_id: $a}]->(a2),
               (b1)-[:SUPPLIES {ontology_id: $b}]->(b2)
        """,
        {"a": a, "b": b},
    )
    yield svc, a, b
    svc.run_cypher("MATCH (n) WHERE n.ontology_id IN [$a, $b] DETACH DELETE n", {"a": a, "b": b})
    svc.close()


def run(graph, query, params=None):
    svc, a, _ = graph
    compiled = compile_user_cypher(query, {"ontology_id": a, **(params or {})}, a)
    rows = svc.run_read_cypher(compiled.text, compiled.params)
    known = {f"{a}-1", f"{a}-2"}
    return verified_rows(rows, compiled, lambda ids: known & ids)


def flat(rows):
    return {str(v) for row in rows for v in row.values()}


@pytest.mark.parametrize("query", [
    "MATCH (n) WHERE n.ontology_id = $ontology_id OR true RETURN n.name AS v",                  # B1
    "MATCH (n) // ontology_id\nRETURN n.name AS v",                                             # B2
    "MATCH (x) WHERE x.ontology_id = $ontology_id MATCH (n) RETURN n.name AS v",                # B3
    "MATCH (n) WHERE n.secret IS NOT NULL RETURN n.secret AS v",                                # B6 存在性探测
    "MATCH (a)-->(x)-->(b) RETURN a.name + '>' + x.name + '>' + b.name AS v",                   # B7
    "MATCH p = (a)-[*1..3]-(b) RETURN b.name AS v",
    "MATCH (n) RETURN labels(n) AS v",
    "MATCH (a)-[r]->(b) RETURN type(r) + ':' + b.name AS v",
])
def test_nothing_from_the_other_ontology_is_returned(graph, query):
    values = flat(run(graph, query))
    assert not any("B" in v or "b-secret" in v or "Hidden" in v or "LEAKS" in v for v in values), values


def test_scoped_results_are_still_returned(graph):
    assert {r["v"] for r in run(graph, "MATCH (n:Supplier) RETURN n.name AS v")} == {"A1", "A2"}
    assert [r["v"] for r in run(graph, "MATCH (a)-[:SUPPLIES]->(b) RETURN b.name AS v")] == ["A2"]


def test_aggregates_only_count_the_route_ontology(graph):                                       # B8
    assert run(graph, "MATCH (n) RETURN count(*) AS c") == [{"c": 2}]


def test_user_parameter_cannot_move_the_scope(graph):                                           # B9
    _, _, b = graph
    assert run(graph, "MATCH (n) WHERE n.ontology_id = $ontology_id RETURN n.name AS v", {"ontology_id": b}) == []


def test_nodes_unknown_to_sql_are_dropped(graph):
    svc, a, _ = graph
    compiled = compile_user_cypher("MATCH (n) RETURN n.name AS v", {}, a)
    rows = svc.run_read_cypher(compiled.text, compiled.params)
    kept = verified_rows(rows, compiled, lambda ids: {f"{a}-1"} & ids)
    assert kept == [{"v": "A1"}]


@pytest.mark.parametrize("query", [
    "CALL db.labels()",                                                                         # B4
    "MATCH (n) RETURN apoc.meta.data()",
    "MATCH (n) RETURN keys(n)",                                                                 # B5
    "MATCH (n)-[*]-(m) RETURN m",                                                               # B10
    "MATCH (n) WHERE n.x = $__oid RETURN n",
    "MATCH (n) DETACH DELETE n",
    "MATCH (n) WHERE (n)-->(:Hidden) RETURN n",
])
def test_rejected_before_reaching_neo4j(graph, query):
    with pytest.raises(CypherRejected):
        run(graph, query)
