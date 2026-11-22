"""Packet 4：Connection 与刷新接口按显式授权校验（设计 §4.1 v2.1）"""
import uuid
from unittest.mock import MagicMock

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.source_access import SourceAccessGrant
from app.routers.v2 import connections as connections_router
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator

DOMAIN = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _connections_use_test_db(client, db):
    client.app.dependency_overrides[connections_router.get_db] = lambda: db
    yield
    client.app.dependency_overrides.pop(connections_router.get_db, None)


def _user(db, role="editor"):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=DOMAIN)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _owned(db, owner, state="active"):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=DOMAIN, lifecycle_state=state,
                      created_by=owner.id)
    db.add(conn)
    db.flush()
    grant_creator(db, owner, connection_id=conn.id)
    db.commit()
    return conn


def _role_read(db, conn, role="editor"):
    db.add(SourceAccessGrant(connection_id=conn.id, subject_role=role, security_domain_id=DOMAIN,
                             capabilities=["read"], created_by="seed", slot_key=f"c:{conn.id}:r:{role}"))
    db.commit()


def test_creator_gets_initial_grant_and_sees_connection(client, db):
    owner = _user(db)
    r = client.post("/api/v2/connections", json={"name": "n", "kind": "postgres", "config": {}}, headers=_h(owner))
    assert r.status_code == 201
    conn = db.get(Connection, r.json()["id"])
    assert conn.security_domain_id == DOMAIN
    [grant] = db.query(SourceAccessGrant).filter_by(connection_id=conn.id).all()
    assert (grant.subject_user_id, sorted(grant.capabilities)) == (owner.id, ["manage", "read"])
    assert [c["id"] for c in client.get("/api/v2/connections", headers=_h(owner)).json()] == [conn.id]
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(owner)).status_code == 200


def test_other_editor_cannot_list_or_get(client, db):
    conn = _owned(db, _user(db))
    other = _user(db)
    assert client.get("/api/v2/connections", headers=_h(other)).json() == []
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(other)).status_code == 404
    assert client.delete(f"/api/v2/connections/{conn.id}", headers=_h(other)).status_code == 404


def test_role_read_grant_allows_detail_resources_sample_but_not_test_or_delete(client, db, monkeypatch):
    conn = _owned(db, _user(db))
    _role_read(db, conn)
    reader = _user(db)
    fake = MagicMock()
    fake.list_resources.return_value = ["t"]
    fake.pull_sample.return_value = [{"a": 1}]
    monkeypatch.setattr(connections_router, "get_connector", lambda kind, config: fake)
    monkeypatch.setattr(connections_router, "build_connector_config", lambda *a, **k: {})
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(reader)).status_code == 200
    assert client.get(f"/api/v2/connections/{conn.id}/resources", headers=_h(reader)).status_code == 200
    assert client.get(f"/api/v2/connections/{conn.id}/resources/t/sample", headers=_h(reader)).status_code == 200
    assert client.post(f"/api/v2/connections/{conn.id}/test", headers=_h(reader)).status_code == 403
    assert client.post(f"/api/v2/connections/{conn.id}/sync", headers=_h(reader)).status_code == 403
    assert client.post(f"/api/v2/connections/{conn.id}/schedule", json={"cron_expr": "0 * * * *"},
                       headers=_h(reader)).status_code == 403
    assert client.put(f"/api/v2/connections/{conn.id}/refresh-configuration",
                      json={"resource": "t", "cursor_contract": "watermark_primary_key"},
                      headers=_h(reader)).status_code == 403
    assert client.delete(f"/api/v2/connections/{conn.id}", headers=_h(reader)).status_code == 403
    assert db.get(Connection, conn.id) is not None


def test_quarantined_connection_hidden_from_creator(client, db):
    owner = _user(db)
    conn = _owned(db, owner, state="quarantined")
    assert client.get("/api/v2/connections", headers=_h(owner)).json() == []
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(owner)).status_code == 404


def test_admin_has_no_implicit_read(client, db):
    conn = _owned(db, _user(db))
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(_user(db, role="admin"))).status_code == 404


def test_refresh_run_requires_manage(client, db):
    conn = _owned(db, _user(db))
    _role_read(db, conn)
    reader = _user(db)
    stranger_conn = _owned(db, _user(db))
    assert client.post(f"/api/v2/refresh/sources/{conn.id}/run", json={"mode": "incremental"},
                       headers=_h(reader)).status_code == 403
    assert client.put(f"/api/v2/refresh/sources/{conn.id}/schedule", json={"cron_expr": "0 * * * *"},
                      headers=_h(reader)).status_code == 403
    assert client.get(f"/api/v2/refresh/sources/{stranger_conn.id}/status", headers=_h(reader)).status_code == 404
    assert client.get(f"/api/v2/refresh/sources/{stranger_conn.id}/schedule", headers=_h(reader)).status_code == 404


def test_refresh_cancel_by_run_id_requires_manage(client, db):
    from app.models.v2.refresh import RefreshRun

    conn = _owned(db, _user(db))
    _role_read(db, conn)
    reader = _user(db)
    run = RefreshRun(id=str(uuid.uuid4()), source_id=conn.id, resource="t", policy="batch", config_version=1,
                     cursor_contract="watermark_primary_key", idempotency_key=str(uuid.uuid4()), fencing_token=1)
    db.add(run)
    db.commit()
    assert client.post(f"/api/v2/refresh/runs/{run.id}/cancel", json={"reason": "r"},
                       headers=_h(reader)).status_code == 403
    assert client.post(f"/api/v2/refresh/runs/{run.id}/replay", json={},
                       headers=_h(reader)).status_code == 403
    assert client.post(f"/api/v2/refresh/runs/{uuid.uuid4()}/cancel", json={"reason": "r"},
                       headers=_h(reader)).status_code == 404


def test_synced_dataset_inherits_connection(db):
    from app.services.v2.dataset_service import DatasetService

    conn = _owned(db, _user(db))
    ds = DatasetService(db, storage=object()).create_dataset(name="t", kind="structured", connection_id=conn.id)
    assert (ds.security_domain_id, ds.access_mode, ds.lifecycle_state) == (DOMAIN, "inherit", "active")
