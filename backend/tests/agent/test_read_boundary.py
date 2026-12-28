"""S0 统一读取边界第一步：Agent / MCP / 工具网关 / runtime 读取都走 app.services.data_access（spec §4.5）"""
import json
import os
import subprocess
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
DOMAIN = "00000000-0000-0000-0000-000000000001"


def _scoped_url(schema):
    return f"{TEST_DATABASE_URL}?options={quote(f'-csearch_path={schema},public', safe='-=,')}"


@pytest.fixture(scope="module")
def schema():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL required")
    name = "read_boundary_" + uuid.uuid4().hex
    engine = create_engine(TEST_DATABASE_URL)
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{name}"'))
    result = subprocess.run([sys.executable, "scripts/run_migrations.py", "upgrade", "head"], cwd=BACKEND_DIR,
                            env=dict(os.environ, DATABASE_URL=_scoped_url(name)), capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    yield name
    with engine.begin() as connection:
        connection.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
    engine.dispose()


@pytest.fixture
def s(schema):
    session = sessionmaker(bind=create_engine(_scoped_url(schema)))()
    yield session
    session.close()


def _id():
    return str(uuid.uuid4())


def _user(s, role="editor", active=True):
    uid = _id()
    s.execute(text(
        "INSERT INTO users (id,username,email,password_hash,role,is_active,security_domain_id,created_at,updated_at) "
        "VALUES (:u,:n,:e,'h',:r,:a,:d,now(),now())"
    ), {"u": uid, "n": f"u-{uid[:8]}", "e": f"{uid[:8]}@t.com", "r": role, "a": active, "d": DOMAIN})
    s.commit()
    return uid


def _world(s):
    """本体 + 两个实体（E1/E2）+ 一条关系定义 + 已发布 release"""
    from app.services.publication.compiler import compile_ontology_release

    owner = _user(s)
    o, e1, e2, r = _id(), _id(), _id(), _id()
    s.execute(text(
        "INSERT INTO ontology_projects (id,name,domain,version,status,created_by,created_at,updated_at,"
        "security_domain_id,working_revision) VALUES (:o,'O','test','v1','published',:u,now(),now(),:d,1)"
    ), {"o": o, "u": owner, "d": DOMAIN})
    for eid, name in ((e1, "E1"), (e2, "E2")):
        s.execute(text(
            "INSERT INTO entities (id,ontology_id,name_cn,name_en,properties,confidence,version,created_at,updated_at) "
            "VALUES (:e,:o,:n,:n,'{}'::json,0.9,'v1',now(),now())"
        ), {"e": eid, "o": o, "n": name})
    s.execute(text(
        "INSERT INTO relations (id, ontology_id, type, source_entity, target_entity, properties, confidence, created_at) "
        "VALUES (:r, :o, 'related', :e1, :e2, '{}'::json, 0.9, now())"
    ), {"r": r, "o": o, "e1": e1, "e2": e2})
    s.commit()
    release = compile_ontology_release(s, ontology_id=o, actor_id=owner)["release_id"]
    s.commit()
    return {"o": o, "e1": e1, "e2": e2, "r": r, "release": release, "owner": owner}


def _instance(s, w, entity, row, minutes_ago=0):
    iid = _id()
    s.execute(text(
        "INSERT INTO entity_instances (id, entity_id, ontology_id, row_identity, row_data, created_at, updated_at) "
        "VALUES (:i, :e, :o, :i, CAST(:row AS json), now(), now() - make_interval(mins => :m))"
    ), {"i": iid, "e": entity, "o": w["o"], "row": json.dumps(row), "m": minutes_ago})
    s.commit()
    return iid


def _edge(s, w, src, tgt):
    eid = _id()
    s.execute(text(
        "INSERT INTO entity_instance_relations (id, ontology_id, source_instance_id, target_instance_id, "
        "relation_definition_id, properties, revision, created_at, updated_at) "
        "VALUES (:id, :o, :s, :t, :r, '{}'::json, 1, now(), now())"
    ), {"id": eid, "o": w["o"], "s": src, "t": tgt, "r": w["r"]})
    s.commit()
    return eid


def _grant(s, w, user, capabilities, **fields):
    columns = {"entity_allowlist": None, "property_allowlist": None, "relation_allowlist": None,
               "row_policy": None, "valid_until": None, **fields}
    s.execute(text(
        "INSERT INTO ontology_data_grants (id, ontology_id, user_id, capabilities, entity_allowlist, "
        "property_allowlist, relation_allowlist, row_policy, valid_until, status, revision, created_by) "
        "VALUES (:id, :o, :u, CAST(:caps AS json), CAST(:ea AS json), CAST(:pa AS json), CAST(:ra AS json), "
        "CAST(:rp AS json), :vu, 'active', 1, :u)"
    ), {"id": _id(), "o": w["o"], "u": user, "caps": json.dumps(list(capabilities)),
        "ea": json.dumps(columns["entity_allowlist"]), "pa": json.dumps(columns["property_allowlist"]),
        "ra": json.dumps(columns["relation_allowlist"]), "rp": json.dumps(columns["row_policy"]),
        "vu": columns["valid_until"]})
    s.commit()


def _agent(s, user):
    agent = _id()
    s.execute(text(
        "INSERT INTO agents (id,visibility,status,owner_id,created_at,updated_at) "
        "VALUES (:id,'private','active',:u,now(),now())"
    ), {"id": agent, "u": user})
    s.execute(text(
        "INSERT INTO agent_access_grants (id, agent_id, user_id, capabilities, revision, status, created_by, "
        "created_at, updated_at) VALUES (:id, :a, :u, CAST('[\"run\"]' AS json), 1, 'active', :u, now(), now())"
    ), {"id": _id(), "a": agent, "u": user})
    s.commit()
    return agent


def _gateway_read(s, w, user, **parameters):
    from app.services.tool_gateway import GatewayRequest, ToolGateway

    agent = _agent(s, user)
    params = {"ontology_id": w["o"], "release_id": w["release"], **parameters}
    return ToolGateway(s).execute(GatewayRequest(
        agent_id=agent, user_id=user, descriptor_id="ontology.read_instances", operation="instance_read",
        parameters=params), ontology_id=w["o"])


# ── Task 2：每个入口对失效 grant 一致拒绝 ─────────────────────────────


def test_gateway_rejects_expired_data_grant(s):
    from app.services.tool_gateway import ToolGatewayError

    w = _world(s)
    user = _user(s)
    _grant(s, w, user, ["read_instances"], valid_until=datetime.now(timezone.utc) - timedelta(minutes=1))
    with pytest.raises(ToolGatewayError, match="DATA_GRANT_REVOKED"):
        _gateway_read(s, w, user)


def test_gateway_trusted_read_always_checks_the_parameter_ontology(s):
    from app.services.tool_gateway import GatewayRequest, ToolGateway, ToolGatewayError

    w = _world(s)
    user = _user(s)
    agent = _agent(s, user)
    request = GatewayRequest(agent_id=agent, user_id=user, descriptor_id="ontology.read_instances",
                             operation="instance_read",
                             parameters={"ontology_id": w["o"], "release_id": w["release"]})
    with pytest.raises(ToolGatewayError, match="DATA_GRANT_REVOKED"):
        ToolGateway(s).execute(request)
    other = _world(s)
    _grant(s, other, user, ["read_instances"])
    with pytest.raises(ToolGatewayError, match="ONTOLOGY_MISMATCH"):
        ToolGateway(s).execute(request, ontology_id=other["o"])


def test_mcp_and_runtime_search_ignore_cross_domain_grant(s):
    from app.services.ontology_query import query_instances
    from app.services.runtime.context import search_authorized

    other_domain = _id()
    s.execute(text("INSERT INTO security_domains (id, key, status, created_at) VALUES (:d, :k, 'inactive', now())"),
              {"d": other_domain, "k": f"other-{other_domain[:8]}"})
    s.commit()
    w = _world(s)
    _instance(s, w, w["e1"], {"name": "Alpha"})
    outsider = _user(s)
    _grant(s, w, outsider, ["read_instances"])
    # 数据库触发器禁止直接建跨域 grant；现实里是用户之后被移到了别的安全域
    s.execute(text("UPDATE users SET security_domain_id = :d WHERE id = :u"), {"d": other_domain, "u": outsider})
    s.commit()
    assert query_instances(s, ontology_id=w["o"], release_id=w["release"], user_id=outsider) == []
    assert search_authorized(s, ontology_id=w["o"], release_id=w["release"], query="Alpha", user_id=outsider) == []


def test_mcp_write_proposal_rejects_viewer_over_ceiling(s):
    from app.services.mcp_write_requests import McpWriteRequestError, create_write_request

    w = _world(s)
    viewer = _user(s, role="viewer")
    _grant(s, w, viewer, ["execute_instance_action"])
    with pytest.raises(McpWriteRequestError, match="DATA_GRANT_DENIED"):
        create_write_request(s, oauth_client_id="c", user_id=viewer, ontology_id=w["o"], release_id=w["release"],
                             descriptor_id="d", parameters={})


def test_agent_binding_capabilities_exclude_expired_grants(s):
    from app.routers.agents import _ontology_data_capabilities

    w = _world(s)
    user = _user(s)
    _grant(s, w, user, ["read_instances"], valid_until=datetime.now(timezone.utc) - timedelta(minutes=1))
    _grant(s, w, user, ["discover"])
    assert _ontology_data_capabilities(s, user, w["o"]) == frozenset({"discover"})


# ── Task 3：读取器执行分支，过滤先于截断 ──────────────────────────────


def test_read_instances_filters_before_the_limit(s):
    w = _world(s)
    user = _user(s)
    for i in range(3):
        _instance(s, w, w["e1"], {"name": f"hidden-{i}", "region": "west"}, minutes_ago=0)
    visible = _instance(s, w, w["e1"], {"name": "shown", "region": "east"}, minutes_ago=10)
    _grant(s, w, user, ["read_instances"], row_policy={"property": "region", "op": "eq", "value": "east"})
    payload = _gateway_read(s, w, user, limit=1).payload
    items = payload["items"]
    assert [i["instance_id"] for i in items] == [visible]
    # Hidden SQL candidates must not manufacture another page or a cursor
    # that repeats after the visible set has ended.
    assert payload["has_more"] is False
    assert payload["total"] == 1
    assert "next_offset" not in payload


def test_read_instances_offset_beyond_end_reports_visible_total(s):
    w = _world(s)
    user = _user(s)
    _instance(s, w, w["e1"], {"name": "first"})
    _instance(s, w, w["e1"], {"name": "second"})
    _grant(s, w, user, ["read_instances"])
    payload = _gateway_read(s, w, user, limit=1, offset=999).payload
    assert payload["items"] == []
    assert payload["has_more"] is False
    assert payload["total"] == 2
    assert "next_offset" not in payload


def test_read_instances_does_not_splice_branches(s):
    from app.services.ontology_query import query_instances

    w = _world(s)
    user = _user(s)
    east = _instance(s, w, w["e1"], {"name": "a", "region": "east", "secret": 1})
    west = _instance(s, w, w["e1"], {"name": "b", "region": "west", "secret": 2})
    other_entity = _instance(s, w, w["e2"], {"name": "c", "secret": 3})
    _grant(s, w, user, ["read_instances"], row_policy={"property": "region", "op": "eq", "value": "east"})
    _grant(s, w, user, ["read_instances"], entity_allowlist=[w["e1"]], property_allowlist=["name"])
    for rows in (
        _gateway_read(s, w, user, limit=50).payload["items"],
        query_instances(s, ontology_id=w["o"], release_id=w["release"], user_id=user, limit=50),
    ):
        by_id = {r["instance_id"]: r["row_data"] for r in rows}
        assert by_id[east] == {"name": "a", "region": "east", "secret": 1}
        assert by_id[west] == {"name": "b"}
        assert other_entity not in by_id


def test_runtime_search_projects_allowed_properties(s):
    from app.services.runtime.context import search_authorized

    w = _world(s)
    user = _user(s)
    iid = _instance(s, w, w["e1"], {"name": "Alpha", "secret": "x"})
    _grant(s, w, user, ["read_instances"], property_allowlist=["name"])
    hits = search_authorized(s, ontology_id=w["o"], release_id=w["release"], query="Alpha", user_id=user)
    assert [(h["instance_id"], h["row_data"]) for h in hits] == [(iid, {"name": "Alpha"})]


def test_relations_require_both_endpoints_visible(s):
    from app.services.ontology_query import query_relations
    from app.services.tool_gateway import GatewayRequest, ToolGateway

    w = _world(s)
    user = _user(s)
    a = _instance(s, w, w["e1"], {"name": "a"})
    hidden = _instance(s, w, w["e2"], {"name": "h"})
    beyond = _instance(s, w, w["e1"], {"name": "b"})
    _edge(s, w, a, hidden)
    _edge(s, w, hidden, beyond)
    _grant(s, w, user, ["read_instances", "traverse_relations"], entity_allowlist=[w["e1"]])
    assert query_relations(s, ontology_id=w["o"], release_id=w["release"], instance_id=a, user_id=user) == []
    agent = _agent(s, user)
    result = ToolGateway(s).execute(GatewayRequest(
        agent_id=agent, user_id=user, descriptor_id="ontology.traverse_relations", operation="traverse",
        parameters={"ontology_id": w["o"], "release_id": w["release"], "instance_id": a, "depth": 3}),
        ontology_id=w["o"])
    assert result.payload["edges"] == []


def test_traverse_respects_relation_allowlist_and_walks_visible_nodes(s):
    from app.services.tool_gateway import GatewayRequest, ToolGateway

    w = _world(s)
    user = _user(s)
    a = _instance(s, w, w["e1"], {"name": "a"})
    b = _instance(s, w, w["e2"], {"name": "b"})
    c = _instance(s, w, w["e1"], {"name": "c"})
    first, second = _edge(s, w, a, b), _edge(s, w, b, c)
    _grant(s, w, user, ["read_instances", "traverse_relations"])
    agent = _agent(s, user)

    def walk(depth):
        return ToolGateway(s).execute(GatewayRequest(
            agent_id=agent, user_id=user, descriptor_id="ontology.traverse_relations", operation="traverse",
            parameters={"ontology_id": w["o"], "release_id": w["release"], "instance_id": a, "depth": depth}),
            ontology_id=w["o"]).payload["edges"]

    assert {e["edge_id"] for e in walk(1)} == {first}
    assert {e["edge_id"] for e in walk(2)} == {first, second}
    s.execute(text("UPDATE ontology_data_grants SET status = 'revoked' WHERE user_id = :u"), {"u": user})
    s.commit()
    _grant(s, w, user, ["read_instances", "traverse_relations"], relation_allowlist=["none"])
    assert walk(2) == []


# ── 最终评审 I1 / I2 ──────────────────────────────────────────────


def test_hidden_fields_cannot_be_searched_or_sorted(s):
    from app.services.ontology_query import query_instances
    from app.services.ontology_tools import OntologyToolError
    from app.services.runtime.context import search_authorized

    w = _world(s)
    user = _user(s)
    _instance(s, w, w["e1"], {"name": "alice", "salary": 250000})
    _grant(s, w, user, ["read_instances"], property_allowlist=["name"])
    assert _gateway_read(s, w, user, query="250000").payload["items"] == []
    assert len(_gateway_read(s, w, user, query="alice").payload["items"]) == 1
    assert query_instances(s, ontology_id=w["o"], release_id=w["release"], user_id=user, query="250000") == []
    assert search_authorized(s, ontology_id=w["o"], release_id=w["release"], query="250000", user_id=user) == []
    with pytest.raises(OntologyToolError, match="SORT_FIELD_NOT_ALLOWED"):
        _gateway_read(s, w, user, sort_by="salary", sort_order="desc")
    assert len(_gateway_read(s, w, user, sort_by="name").payload["items"]) == 1


def test_builtin_and_mcp_reads_share_rights_and_scoped_totals(s):
    """G06/G07: the internal gateway and MCP query use the same projected
    grant view, while a broader user's rows and count remain separate."""
    from app.deps.oauth import OAuthContext
    from app.services.mcp_tools import call_tool
    from app.services.tool_gateway import ToolGatewayError

    w = _world(s)
    restricted = _user(s)
    broad = _user(s)
    restricted_row = _instance(s, w, w["e1"], {"name": "visible", "secret": "hidden"})
    second_row = _instance(s, w, w["e1"], {"name": "second", "secret": "hidden-2"})
    _instance(s, w, w["e2"], {"name": "other-entity", "secret": "hidden-3"})
    _grant(s, w, restricted, ["read_instances"], entity_allowlist=[w["e1"]],
           property_allowlist=["name"])
    _grant(s, w, broad, ["read_instances"])

    builtin = _gateway_read(s, w, restricted, limit=50).payload
    mcp = call_tool(
        s,
        OAuthContext(user_id=restricted, client_id="f2-mcp", scope={"ontology:read"}),
        "ontology_read_instances",
        {"ontology_id": w["o"], "release_id": w["release"], "limit": 50},
    )["items"]
    assert mcp == builtin["items"]
    assert {item["instance_id"] for item in mcp} == {restricted_row, second_row}
    assert builtin["total"] == 2
    assert all("secret" not in item["row_data"] for item in mcp)

    broad_payload = _gateway_read(s, w, broad, limit=50).payload
    assert broad_payload["total"] == 3
    assert len(broad_payload["items"]) == 3
    assert any("secret" in item["row_data"] for item in broad_payload["items"])

    s.execute(text(
        "UPDATE ontology_data_grants SET status = 'revoked' WHERE user_id = :u AND ontology_id = :o"
    ), {"u": restricted, "o": w["o"]})
    s.commit()
    with pytest.raises(ToolGatewayError, match="DATA_GRANT_REVOKED"):
        _gateway_read(s, w, restricted, limit=50)
    assert call_tool(
        s,
        OAuthContext(user_id=restricted, client_id="f2-mcp", scope={"ontology:read"}),
        "ontology_read_instances",
        {"ontology_id": w["o"], "release_id": w["release"], "limit": 50},
    )["items"] == []


def test_edge_needs_one_branch_allowing_relation_and_both_endpoints(s):
    from app.services.ontology_query import query_relations
    from app.services.tool_gateway import GatewayRequest, ToolGateway

    w = _world(s)
    user = _user(s)
    a = _instance(s, w, w["e2"], {"name": "a"})
    b = _instance(s, w, w["e2"], {"name": "b"})
    _edge(s, w, a, b)
    _grant(s, w, user, ["read_instances", "traverse_relations"], entity_allowlist=[w["e1"]],
           relation_allowlist=[w["r"]])
    _grant(s, w, user, ["read_instances", "traverse_relations"], entity_allowlist=[w["e2"]],
           relation_allowlist=["other"])
    assert query_relations(s, ontology_id=w["o"], release_id=w["release"], instance_id=a, user_id=user) == []
    result = ToolGateway(s).execute(GatewayRequest(
        agent_id=_agent(s, user), user_id=user, descriptor_id="ontology.traverse_relations", operation="traverse",
        parameters={"ontology_id": w["o"], "release_id": w["release"], "instance_id": a}), ontology_id=w["o"])
    assert result.payload["edges"] == []


def test_take_visible_terms_match_any_token_in_projected_row():
    from app.services.data_access import DataBranch, take_visible

    branch = DataBranch("g", None, None, None, None)
    rows = [
        {"entity_id": "e1", "row_data": {"section_text": "the polyp score was discussed"}},
        {"entity_id": "e2", "row_data": {"section_text": "unrelated text"}},
    ]
    got = take_visible(rows, [branch], {}, 10, terms=["polyp", "smell"])
    assert [r["entity_id"] for r in got] == ["e1"]


def test_take_visible_terms_ignore_hidden_fields():
    from app.services.data_access import DataBranch, take_visible

    branch = DataBranch("g", None, frozenset({"visible"}), None, None)
    rows = [{"entity_id": "e1", "row_data": {"visible": "unrelated", "secret": "polyp"}}]
    assert take_visible(rows, [branch], {}, 10, terms=["polyp"]) == []
