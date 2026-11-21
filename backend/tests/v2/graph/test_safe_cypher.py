"""用户 / 模型 Cypher 的隔离编译（设计 §4.7，绕过测试集 B1–B11 的编译期部分）"""
import re

import pytest

from app.services.v2.graph.safe_cypher import (
    MAX_LIMIT, OID_PARAM, CypherRejected, compile_user_cypher, verified_rows,
)


def compile_(query, params=None, row_restricted=False):
    return compile_user_cypher(query, params or {}, "ont-1", row_restricted=row_restricted)


def node_vars(text):
    """生成查询里每个节点模式的变量名"""
    return re.findall(r"\(`([^`]+)`", text)


def assert_every_node_scoped(text):
    for var in node_vars(text):
        assert f"`{var}`.ontology_id = ${OID_PARAM}" in text, var


def test_scope_parameter_is_always_the_route_ontology():
    compiled = compile_("MATCH (n) RETURN n", {"__oid": "other", "ontology_id": "other"})
    assert compiled.params[OID_PARAM] == "ont-1"


@pytest.mark.parametrize("query", [
    "MATCH (n) WHERE n.ontology_id = $ontology_id OR true RETURN n",           # B1
    "MATCH (n) // ontology_id\nRETURN n",                                     # B2
    "MATCH (n) WHERE n.ontology_id = $ontology_id MATCH (m) RETURN m",       # B3
    "MATCH (a)-->()-->(b) RETURN a, b",                                       # B7 匿名中间节点
    "MATCH (a)-[r]->(b), (c) RETURN a, b, c",
    "OPTIONAL MATCH (a {name: 'x'}) RETURN a",
])
def test_every_node_and_relationship_is_scoped(query):
    compiled = compile_(query, {"ontology_id": "ont-1"})
    assert_every_node_scoped(compiled.text)
    for var in re.findall(r"\[`([^`]+)`", compiled.text):
        if not var.startswith("__x") and not var.startswith("__y"):
            assert f"`{var}`.ontology_id = ${OID_PARAM}" in compiled.text


def test_variable_length_paths_scope_every_node_and_relationship():
    compiled = compile_("MATCH (a)-[:KNOWS*1..3]->(b) RETURN b")
    assert f"all(`__x` IN nodes(" in compiled.text
    assert f"all(`__y` IN relationships(" in compiled.text


@pytest.mark.parametrize("query", [
    "CALL db.labels()",                                                       # B4
    "MATCH (n) CALL { MATCH (m) RETURN m } RETURN n",
    "MATCH (n) RETURN apoc.meta.data()",
    "MATCH (n) RETURN db.info()",
    "MATCH (n) RETURN keys(n)",
    "MATCH (n) RETURN properties(n)",
    "MATCH (n) SET n.x = 1 RETURN n",
    "MATCH (n) DETACH DELETE n",
    "CREATE (n:X) RETURN n",
    "MERGE (n:X {id: 1}) RETURN n",
    "LOAD CSV FROM 'file:///x' AS row RETURN row",
    "MATCH (n) RETURN n UNION MATCH (m) RETURN m",
    "MATCH (n) WHERE (n)-->(:Other) RETURN n",                                # 模式谓词可越界探测
    "MATCH (n) RETURN [(n)-->(m) | m.name]",
    "MATCH (n) WHERE EXISTS { MATCH (n)-->(m) } RETURN n",
    "MATCH (n) RETURN [x IN [1, 2] | x]",
    "MATCH (n) RETURN any(x IN [1] WHERE x > 0)",
    "MATCH (n) RETURN *",
    "UNWIND [1, 2] AS x RETURN x",
    "MATCH (`__n1`) RETURN `__n1`",
    "MATCH (n) RETURN n AS __w1",
    "MATCH (n) WHERE n.x = $__oid RETURN n",                                  # B9
    "MATCH (n) WHERE n.x = $missing RETURN n",
    "MATCH (n)-[*]-(m) RETURN m",                                             # B10
    "MATCH (n)-[*2..]-(m) RETURN m",
    "MATCH (n)-[*1..4]-(m) RETURN m",
    "MATCH (n)-[r*1..2]-(m) RETURN r",
    "MATCH (n) RETURN n LIMIT n.x",
])
def test_rejected(query):
    with pytest.raises(CypherRejected):
        compile_(query)


def test_literals_never_reach_the_query_text():
    payload = "x' RETURN 1 // `"
    compiled = compile_(f'MATCH (n) WHERE n.name = "{payload}" AND n.size > 12.5 RETURN n')
    assert payload not in compiled.text
    assert "12.5" not in compiled.text
    assert payload in compiled.params.values()
    assert 12.5 in compiled.params.values()


def test_identifiers_are_backtick_quoted():
    compiled = compile_("MATCH (n:`My Label`:供应商) RETURN n.`odd key` AS v")
    assert "(`n`:`My Label`:`供应商`)" in compiled.text
    assert "`n`.`odd key`" in compiled.text
    with pytest.raises(CypherRejected):  # 语法不支持标识符内的 `` 转义
        compile_("MATCH (n:`Weird`` Label`) RETURN n")


def test_return_limit_is_clamped():
    assert compile_("MATCH (n) RETURN n LIMIT 100000").params[
        re.search(r"LIMIT \$`([^`]+)`", compile_("MATCH (n) RETURN n LIMIT 100000").text).group(1)] == MAX_LIMIT
    compiled = compile_("MATCH (n) RETURN n LIMIT $k", {"k": 7})
    assert compiled.params[re.search(r"LIMIT \$`([^`]+)`", compiled.text).group(1)] == 7
    compiled = compile_("MATCH (n) RETURN n")
    assert compiled.params[re.search(r"LIMIT \$`([^`]+)`", compiled.text).group(1)] == MAX_LIMIT


@pytest.mark.parametrize("query", [
    "MATCH (n) RETURN count(n) AS c",                                         # B8
    "MATCH (n) RETURN collect(n.name) AS names",
    "MATCH (n) RETURN DISTINCT n.type AS t",
    "MATCH (n) WITH n.type AS t, count(*) AS c RETURN t, c",
])
def test_aggregation_is_rejected_under_a_row_policy(query):
    with pytest.raises(CypherRejected):
        compile_(query, row_restricted=True)
    assert compile_(query).fully_witnessed is False


def test_witness_columns_cover_nodes_across_with():
    compiled = compile_("MATCH (a)-->(b) WITH b MATCH (b)-->(c) RETURN c")
    assert compiled.fully_witnessed is True
    assert len(compiled.witness_columns) == 4  # a, b（WITH 前）+ b, c（WITH 后）
    final = compiled.text.split(" RETURN ", 1)[1]
    for column in compiled.witness_columns:
        assert f"`{column}`" in final


def test_verified_rows_drop_rows_with_unknown_or_missing_ids():
    compiled = compile_("MATCH p = (a)-[:R*1..2]->(b) RETURN a")
    [w] = compiled.witness_columns
    rows = [
        {"a": 1, w: ["e1", "e2"]},
        {"a": 2, w: ["e1", "other-ontology"]},
        {"a": 3, w: ["e1", ""]},          # 节点没有 id
        {"a": 4, w: None},                 # OPTIONAL 未匹配
    ]
    kept = verified_rows(rows, compiled, lambda ids: {"e1", "e2"} & ids)
    assert kept == [{"a": 1}, {"a": 4}]
