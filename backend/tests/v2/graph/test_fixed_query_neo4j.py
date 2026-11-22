"""图固定模板接口在真实 Neo4j 上的回读（S0）

需要 NEO4J_TEST_URI / NEO4J_TEST_USER / NEO4J_TEST_PASSWORD；未设置时跳过。
本体 A 里有一个 SQL 已删除的“幽灵”节点，它不能出现在路径、度数和排行里。
"""
import os
import uuid

import pytest

from app.services.v2.graph.graph_analytics import GraphAnalyticsService
from app.services.v2.graph.neo4j_service import Neo4jService

pytestmark = pytest.mark.skipif(not os.environ.get("NEO4J_TEST_URI"), reason="NEO4J_TEST_URI not set")


@pytest.fixture(scope="module")
def graph():
    svc = Neo4jService(uri=os.environ["NEO4J_TEST_URI"], user=os.environ.get("NEO4J_TEST_USER", "neo4j"),
                       password=os.environ.get("NEO4J_TEST_PASSWORD", ""))
    assert svc.available
    a = f"ont-a-{uuid.uuid4().hex[:8]}"
    svc.run_cypher(
        """
        CREATE (x:N {id: $a + '-x', ontology_id: $a, name_cn: 'X'}),
               (y:N {id: $a + '-y', ontology_id: $a, name_cn: 'Y'}),
               (g:N {id: $a + '-ghost', ontology_id: $a, name_cn: 'G'}),
               (z:N {id: $a + '-z', ontology_id: $a, name_cn: 'Z'}),
               (x)-[:R]->(y), (x)-[:R]->(g), (g)-[:R]->(z), (g)-[:R]->(y)
        """,
        {"a": a},
    )
    ids = {name: svc.run_cypher("MATCH (n {id: $id}) RETURN elementId(n) AS e", {"id": f"{a}-{name}"})[0]["e"]
           for name in ("x", "y", "z")}
    known_keys = {f"{a}-x", f"{a}-y", f"{a}-z"}
    yield GraphAnalyticsService(neo4j=svc), a, ids, (lambda keys: known_keys & keys)
    svc.run_cypher("MATCH (n) WHERE n.ontology_id = $a DETACH DELETE n", {"a": a})
    svc.close()


def test_path_through_ghost_is_not_returned(graph):
    svc, a, ids, known = graph
    assert svc.shortest_path(a, ids["x"], ids["z"])["length"] == 2
    assert svc.shortest_path(a, ids["x"], ids["z"], known_ids=known)["path"] == []
    assert svc.shortest_path(a, ids["x"], ids["y"], known_ids=known)["length"] == 1


def test_degree_and_top_nodes_ignore_ghost(graph):
    svc, a, ids, known = graph
    assert svc.node_degree(a, ids["x"], known_ids=known) == {"in_degree": 0, "out_degree": 1,
                                                             "neo4j_available": True}
    assert svc.node_degree(a, ids["x"])["out_degree"] == 2
    top = svc.top_connected_nodes(a, limit=5, known_ids=known)
    assert {(n["name"], n["degree"]) for n in top} == {("X", 1), ("Y", 1)}
