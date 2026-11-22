"""Packet 4：来源 grant 管理、初始 grant、隔离认领（设计 §4.1 v2.1）"""
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset
from app.models.v2.source_access import SourceAccessGrant
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator

DOMAIN = "00000000-0000-0000-0000-000000000001"
OTHER_DOMAIN = "00000000-0000-0000-0000-0000000000b2"
API = "/api/v2/source-access"


@pytest.fixture(autouse=True)
def _connections_use_test_db(db):
    from app.main import app
    from app.routers.v2 import connections

    app.dependency_overrides[connections.get_db] = lambda: db
    yield
    app.dependency_overrides.pop(connections.get_db, None)


def _user(db, role="editor", domain=DOMAIN):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=domain)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _owned_connection(db, owner, state="active"):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=owner.security_domain_id,
                      lifecycle_state=state, created_by=owner.id)
    db.add(conn)
    db.flush()
    grant_creator(db, owner, connection_id=conn.id)
    db.commit()
    return conn


def _create(client, actor, **body):
    return client.post(f"{API}/grants", json=body, headers=_h(actor))


def _grants(db, conn):
    db.expire_all()
    return db.query(SourceAccessGrant).filter_by(connection_id=conn.id).all()


def test_manager_grants_role_read(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    r = _create(client, owner, connection_id=conn.id, subject_role="viewer", capabilities=["read"])
    assert r.status_code == 201, r.text
    assert r.json()["subject_role"] == "viewer"
    listed = client.get(f"{API}/connections/{conn.id}/grants", headers=_h(owner)).json()
    assert {(g["subject_user_id"], g["subject_role"]) for g in listed} == {(owner.id, None), (None, "viewer")}
    viewer = _user(db, role="viewer")
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(viewer)).status_code == 200


def test_cannot_grant_beyond_own_caps(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    reader = _user(db)
    _create(client, owner, connection_id=conn.id, subject_user_id=reader.id, capabilities=["read"])
    other = _user(db)
    r = _create(client, reader, connection_id=conn.id, subject_user_id=other.id, capabilities=["read"])
    assert r.status_code == 403  # 只有 read，不能管理授权


def test_viewer_role_grant_rejects_manage(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    r = _create(client, owner, connection_id=conn.id, subject_role="viewer", capabilities=["read", "manage"])
    assert r.status_code == 422
    viewer = _user(db, role="viewer")
    r = _create(client, owner, connection_id=conn.id, subject_user_id=viewer.id, capabilities=["read", "manage"])
    assert r.status_code == 422


def test_cross_domain_user_subject_rejected(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    outsider = _user(db, domain=OTHER_DOMAIN)
    r = _create(client, owner, connection_id=conn.id, subject_user_id=outsider.id, capabilities=["read"])
    assert r.status_code == 422


def test_duplicate_slot_conflict(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    assert _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read"]).status_code == 201
    r = _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read"])
    assert r.status_code == 409
    assert r.json()["detail"] == "GRANT_SLOT_ACTIVE"


def test_revoke_then_recreate_reactivates(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    created = _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read"]).json()
    r = client.post(f"{API}/grants/{created['id']}/revoke", json={"base_revision": created["revision"]}, headers=_h(owner))
    assert r.status_code == 200 and r.json()["status"] == "revoked"
    again = _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read"])
    assert again.status_code == 201
    assert again.json()["id"] == created["id"]
    assert again.json()["revision"] == created["revision"] + 2


def test_revision_cas(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    created = _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read"]).json()
    ok = client.post(f"{API}/grants/{created['id']}/revisions",
                     json={"capabilities": ["read", "manage"], "base_revision": created["revision"]}, headers=_h(owner))
    assert ok.status_code == 200 and ok.json()["capabilities"] == ["manage", "read"]
    stale = client.post(f"{API}/grants/{created['id']}/revisions",
                        json={"capabilities": ["read"], "base_revision": created["revision"]}, headers=_h(owner))
    assert stale.status_code == 409 and stale.json()["detail"] == "REVISION_CONFLICT"


def test_cannot_remove_last_manager(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    [own] = _grants(db, conn)
    r = client.post(f"{API}/grants/{own.id}/revisions",
                    json={"capabilities": ["read"], "base_revision": own.revision}, headers=_h(owner))
    assert r.status_code == 409 and r.json()["detail"] == "LAST_MANAGER"
    r = client.post(f"{API}/grants/{own.id}/revoke", json={"base_revision": own.revision}, headers=_h(owner))
    assert r.status_code == 409 and r.json()["detail"] == "LAST_MANAGER"
    _create(client, owner, connection_id=conn.id, subject_role="editor", capabilities=["read", "manage"])
    r = client.post(f"{API}/grants/{own.id}/revoke", json={"base_revision": own.revision}, headers=_h(owner))
    assert r.status_code == 200


def test_last_manager_ignores_managers_that_cannot_manage(client, db):
    from datetime import datetime, timedelta, timezone

    owner = _user(db)
    conn = _owned_connection(db, owner)
    [own] = _grants(db, conn)
    expired, demoted = _user(db), _user(db)
    for user, until in ((expired, datetime.now(timezone.utc) - timedelta(days=1)), (demoted, None)):
        db.add(SourceAccessGrant(connection_id=conn.id, subject_user_id=user.id, security_domain_id=DOMAIN,
                                 capabilities=["manage", "read"], created_by=owner.id, valid_until=until,
                                 slot_key=f"c:{conn.id}:u:{user.id}"))
    db.add(SourceAccessGrant(connection_id=conn.id, subject_role="admin", security_domain_id=DOMAIN,
                             capabilities=["manage", "read"], created_by=owner.id, slot_key=f"c:{conn.id}:r:admin"))
    demoted.role = "viewer"
    db.commit()
    assert not db.query(User).filter(User.role == "admin", User.security_domain_id == DOMAIN,
                                     User.is_active.is_(True)).count()
    r = client.post(f"{API}/grants/{own.id}/revoke", json={"base_revision": own.revision}, headers=_h(owner))
    assert (r.status_code, r.json()["detail"]) == (409, "LAST_MANAGER")


def test_non_manager_gets_404_or_403(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    stranger = _user(db)
    assert client.get(f"{API}/connections/{conn.id}/grants", headers=_h(stranger)).status_code == 404
    _create(client, owner, connection_id=conn.id, subject_user_id=stranger.id, capabilities=["read"])
    assert client.get(f"{API}/connections/{conn.id}/grants", headers=_h(stranger)).status_code == 403


def _owned_file_dataset(db, owner):
    ds = Dataset(name="f.csv", kind="structured", access_mode="restricted",
                 security_domain_id=owner.security_domain_id, created_by=owner.id)
    db.add(ds)
    db.flush()
    grant_creator(db, owner, dataset_id=ds.id)
    db.commit()
    return ds


def test_restricted_mode_is_not_reverted_by_revoke(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    ds = Dataset(name="t", kind="structured", source_connection_id=conn.id, security_domain_id=DOMAIN)
    db.add(ds)
    db.commit()
    r = client.put(f"{API}/datasets/{ds.id}/access-mode", json={"access_mode": "restricted"}, headers=_h(owner))
    assert r.status_code == 200 and r.json()["access_mode"] == "restricted"
    created = _create(client, owner, dataset_id=ds.id, subject_role="editor", capabilities=["read", "manage"]).json()
    client.post(f"{API}/grants/{created['id']}/revoke", json={"base_revision": created["revision"]}, headers=_h(owner))
    db.expire_all()
    assert db.get(Dataset, ds.id).access_mode == "restricted"


def test_admin_claim_activates_and_grants_owner(client, db):
    creator = _user(db)
    admin = _user(db, role="admin")
    conn = Connection(name="legacy", kind="postgres", config={}, created_by=creator.id, lifecycle_state="quarantined",
                      security_domain_id=DOMAIN)
    db.add(conn)
    db.commit()
    listed = client.get(f"{API}/quarantine", headers=_h(admin)).json()
    [item] = [i for i in listed if i["id"] == conn.id]
    assert item["kind"] == "connection" and item["suggested_owner_id"] == creator.id
    r = client.post(f"{API}/quarantine/claims", json={"connection_id": conn.id, "owner_user_id": creator.id},
                    headers=_h(admin))
    assert r.status_code == 200, r.text
    db.expire_all()
    claimed = db.get(Connection, conn.id)
    assert (claimed.lifecycle_state, claimed.security_domain_id) == ("active", DOMAIN)
    assert client.get(f"/api/v2/connections/{conn.id}", headers=_h(creator)).status_code == 200
    again = client.post(f"{API}/quarantine/claims", json={"connection_id": conn.id, "owner_user_id": creator.id},
                        headers=_h(admin))
    assert again.status_code == 409 and again.json()["detail"] == "NOT_QUARANTINED"


def test_admin_claim_other_domain_404(client, db):
    admin = _user(db, role="admin", domain=OTHER_DOMAIN)
    owner = _user(db)
    conn = Connection(name="legacy", kind="postgres", config={}, security_domain_id=DOMAIN, lifecycle_state="quarantined")
    db.add(conn)
    db.commit()
    assert conn.id not in {i["id"] for i in client.get(f"{API}/quarantine", headers=_h(admin)).json()}
    r = client.post(f"{API}/quarantine/claims", json={"connection_id": conn.id, "owner_user_id": owner.id},
                    headers=_h(admin))
    assert r.status_code == 404


def test_domainless_source_is_not_claimable_by_any_admin(client, db):
    admin = _user(db, role="admin")
    conn = Connection(name="legacy", kind="postgres", config={}, lifecycle_state="quarantined")
    db.add(conn)
    db.commit()
    assert conn.id not in {i["id"] for i in client.get(f"{API}/quarantine", headers=_h(admin)).json()}
    r = client.post(f"{API}/quarantine/claims", json={"connection_id": conn.id, "owner_user_id": admin.id},
                    headers=_h(admin))
    assert r.status_code == 404


def test_editor_cannot_list_quarantine(client, db):
    assert client.get(f"{API}/quarantine", headers=_h(_user(db))).status_code == 403


def test_grant_ops_are_audited(client, db, monkeypatch):
    operations = []
    monkeypatch.setattr("app.services.source_access.enqueue_audit",
                        lambda connection, **kw: operations.append(kw["operation"]))
    owner = _user(db)
    admin = _user(db, role="admin")
    ds = _owned_file_dataset(db, owner)
    created = _create(client, owner, dataset_id=ds.id, subject_role="editor", capabilities=["read"]).json()
    revised = client.post(f"{API}/grants/{created['id']}/revisions",
                          json={"capabilities": ["read", "manage"], "base_revision": created["revision"]},
                          headers=_h(owner)).json()
    client.post(f"{API}/grants/{created['id']}/revoke", json={"base_revision": revised["revision"]}, headers=_h(owner))
    legacy = Connection(name="l", kind="postgres", config={}, lifecycle_state="quarantined", security_domain_id=DOMAIN)
    db.add(legacy)
    db.commit()
    client.post(f"{API}/quarantine/claims", json={"connection_id": legacy.id, "owner_user_id": owner.id},
                headers=_h(admin))
    assert operations == [
        "source.access-grant.creator", "source.access-grant.create", "source.access-grant.revise",
        "source.access-grant.revoke", "source.claim",
    ]


def test_dry_run_script_outputs_inventory_without_writes(db):
    db.add(Connection(name="legacy", kind="postgres", config={}, lifecycle_state="quarantined"))
    db.commit()
    before = db.query(SourceAccessGrant).count()
    backend = Path(__file__).resolve().parents[2]
    result = subprocess.run(
        [sys.executable, "scripts/source_access_dry_run.py", "--database-url", str(db.get_bind().url)],
        cwd=backend, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    inventory = json.loads(result.stdout)
    assert [i["name"] for i in inventory if i["kind"] == "connection"] == ["legacy"]
    assert db.query(SourceAccessGrant).count() == before
