"""S0 门槛：角色感知的权限泄漏矩阵（spec §9 S0 行）

viewer / editor / admin × 授权形态（无授权、已过期、用户被移出本体安全域、用户停用、有效），
覆盖 REST 搜索、REST 导出、工具网关、MCP 读取、runtime 搜索。只有“有效”形态可以读到数据。
PostgreSQL-only，用 TEST_DATABASE_URL。
"""
import pytest
from sqlalchemy import text

from tests.agent.test_read_boundary import _agent, _grant, _id, _instance, _user, _world, s, schema  # noqa: F401

STATES = ("none", "expired", "moved", "inactive", "valid")
ROLES = ("viewer", "editor", "admin")


def _project_grant(s, w, user, **fields):
    s.execute(text(
        "INSERT INTO ontology_project_access_grants (id, ontology_id, user_id, security_domain_id, capabilities, "
        "status, revision, valid_until, created_by, created_at, updated_at) "
        "VALUES (:id, :o, :u, :d, CAST('[\"discover\", \"read\"]' AS jsonb), 'active', 1, :vu, :u, now(), now())"
    ), {"id": _id(), "o": w["o"], "u": user, "d": "00000000-0000-0000-0000-000000000001",
        "vu": fields.get("valid_until")})
    s.commit()


def _arrange(s, role, state):
    from datetime import datetime, timedelta, timezone

    w = _world(s)
    _instance(s, w, w["e1"], {"name": "Alpha"})
    user = _user(s, role=role)
    if state != "none":
        expired = {"valid_until": datetime.now(timezone.utc) - timedelta(minutes=1)} if state == "expired" else {}
        _grant(s, w, user, ["read_instances"], **expired)
        if state != "moved":  # 外键禁止带着项目授权换安全域；data grant 没有这层约束
            _project_grant(s, w, user, **expired)
    if state == "moved":
        domain = _id()
        s.execute(text("INSERT INTO security_domains (id, key, status, created_at) "
                       "VALUES (:d, :k, 'inactive', now())"), {"d": domain, "k": f"moved-{domain[:8]}"})
        s.execute(text("UPDATE users SET security_domain_id = :d WHERE id = :u"), {"d": domain, "u": user})
    if state == "inactive":
        s.execute(text("UPDATE users SET is_active = false WHERE id = :u"), {"u": user})
    s.commit()
    return w, user


@pytest.fixture
def http(schema):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.deps import get_db
    from app.main import app
    from app.routers.v2 import search as search_router
    from tests.agent.test_read_boundary import _scoped_url

    Session = sessionmaker(bind=create_engine(_scoped_url(schema)))

    def override():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override
    app.dependency_overrides[search_router.get_db] = override
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _reads(s, http, w, user, role):
    from app.services.auth_service import create_access_token
    from app.services.ontology_query import query_instances
    from app.services.runtime.context import search_authorized
    from app.services.tool_gateway import GatewayRequest, ToolGateway, ToolGatewayError

    headers = {"Authorization": f"Bearer {create_access_token({'sub': user, 'role': role})}"}
    search = http.get(f"/api/v2/ontologies/{w['o']}/search/keyword", params={"q": "Alpha"}, headers=headers)
    export = http.get(f"/api/v1/ontologies/{w['o']}/export", params={"format": "json"}, headers=headers)
    try:
        gateway = ToolGateway(s).execute(GatewayRequest(
            agent_id=_agent(s, user), user_id=user, descriptor_id="ontology.read_instances",
            operation="instance_read", parameters={"ontology_id": w["o"], "release_id": w["release"]}),
            ontology_id=w["o"]).payload["items"]
    except ToolGatewayError:
        gateway = []
    return {
        "rest_search": search.status_code == 200,
        "rest_export": export.status_code == 200,
        "gateway": bool(gateway),
        "mcp": bool(query_instances(s, ontology_id=w["o"], release_id=w["release"], user_id=user)),
        "runtime_search": bool(search_authorized(s, ontology_id=w["o"], release_id=w["release"], query="Alpha",
                                                 user_id=user)),
    }


@pytest.mark.parametrize("role", ROLES)
@pytest.mark.parametrize("state", STATES)
def test_only_a_currently_valid_grant_reads(s, http, role, state):
    w, user = _arrange(s, role, state)
    reads = _reads(s, http, w, user, role)
    expected = state == "valid"
    assert reads == {entry: expected for entry in reads}
