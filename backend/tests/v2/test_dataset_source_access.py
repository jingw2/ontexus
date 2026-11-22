"""Packet 4：Dataset 接口按显式授权校验（设计 §4.1 v2.1）"""
import io
import uuid

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset
from app.models.v2.source_access import SourceAccessGrant
from app.routers.v2 import datasets as datasets_router
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator

DOMAIN = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _datasets_use_test_db(client, db):
    client.app.dependency_overrides[datasets_router.get_db] = lambda: db
    yield
    client.app.dependency_overrides.pop(datasets_router.get_db, None)


def _user(db, role="editor"):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=DOMAIN)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _file_dataset(db, owner):
    ds = Dataset(name="f", kind="structured", access_mode="restricted", security_domain_id=DOMAIN, created_by=owner.id)
    db.add(ds)
    db.flush()
    grant_creator(db, owner, dataset_id=ds.id)
    db.commit()
    return ds


def test_upload_is_restricted_with_creator_grant(client, db):
    owner = _user(db)
    r = client.post("/api/v2/datasets/upload", files={"file": ("ok.csv", io.BytesIO(b"a,b\n1,2\n"), "text/csv")},
                    headers=_h(owner))
    assert r.status_code == 201, r.text
    ds = db.get(Dataset, r.json()["data"]["id"])
    assert (ds.access_mode, ds.created_by, ds.security_domain_id) == ("restricted", owner.id, DOMAIN)
    [grant] = db.query(SourceAccessGrant).filter_by(dataset_id=ds.id).all()
    assert (grant.subject_user_id, sorted(grant.capabilities)) == (owner.id, ["manage", "read"])
    assert client.get(f"/api/v2/datasets/{ds.id}", headers=_h(_user(db))).status_code == 404


@pytest.mark.parametrize("path", ["", "/versions", "/versions/1/preview", "/schema", "/stats"])
def test_preview_schema_stats_versions_require_read(client, db, monkeypatch, path):
    owner = _user(db)
    ds = _file_dataset(db, owner)
    monkeypatch.setattr(datasets_router.DatasetService, "preview", lambda self, *a, **k: [])
    assert client.get(f"/api/v2/datasets/{ds.id}{path}", headers=_h(_user(db))).status_code == 404
    assert client.get(f"/api/v2/datasets/{ds.id}{path}", headers=_h(owner)).status_code == 200


def test_list_filters_unreadable(client, db):
    owner = _user(db)
    mine = _file_dataset(db, owner)
    _file_dataset(db, _user(db))
    listed = client.get("/api/v2/datasets", headers=_h(owner)).json()
    assert [(d["id"], d["access_mode"]) for d in listed] == [(mine.id, "restricted")]


def test_inherit_dataset_visible_through_connection_role_grant(client, db):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=DOMAIN)
    db.add(conn)
    db.flush()
    db.add(SourceAccessGrant(connection_id=conn.id, subject_role="viewer", security_domain_id=DOMAIN,
                             capabilities=["read"], created_by="seed", slot_key=f"c:{conn.id}:r:viewer"))
    ds = Dataset(name="t", kind="structured", source_connection_id=conn.id, security_domain_id=DOMAIN)
    db.add(ds)
    db.commit()
    viewer = _user(db, role="viewer")
    assert client.get(f"/api/v2/datasets/{ds.id}", headers=_h(viewer)).status_code == 200
    assert client.get(f"/api/v2/datasets/{ds.id}", headers=_h(_user(db))).status_code == 404
