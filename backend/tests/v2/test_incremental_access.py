"""Packet 4：增量回调路由按角色和来源授权校验（独立评审 Important #8）"""
import uuid

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.curated import CuratedDataset, CuratedReview
from app.models.v2.dataset import Dataset
from app.models.v2.pipeline import Pipeline, PipelineRun
from app.models.v2.source_access import SourceAccessGrant
from app.routers.v2 import incremental as incremental_router
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator

DOMAIN = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _router_uses_test_db(client, db):
    client.app.dependency_overrides[incremental_router.get_db] = lambda: db
    yield
    client.app.dependency_overrides.pop(incremental_router.get_db, None)


def _user(db, role="editor"):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=DOMAIN)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _owned_connection(db, owner):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=DOMAIN, created_by=owner.id)
    db.add(conn)
    db.flush()
    grant_creator(db, owner, connection_id=conn.id)
    db.commit()
    return conn


def _file_dataset(db, owner):
    ds = Dataset(name="f", kind="structured", access_mode="restricted", security_domain_id=DOMAIN,
                 created_by=owner.id)
    db.add(ds)
    db.flush()
    grant_creator(db, owner, dataset_id=ds.id)
    db.commit()
    return ds


def test_sync_complete_requires_manage_on_the_connection(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    ds = Dataset(name="t", kind="structured", source_connection_id=conn.id, security_domain_id=DOMAIN)
    db.add(ds)
    db.add(SourceAccessGrant(connection_id=conn.id, subject_role="viewer", security_domain_id=DOMAIN,
                             capabilities=["read"], created_by=owner.id, slot_key=f"c:{conn.id}:r:viewer"))
    db.commit()
    url = f"/api/v2/incremental/connections/{conn.id}/sync-complete"
    assert client.post(url, params={"dataset_id": ds.id}, headers=_h(_user(db, role="viewer"))).status_code == 403
    assert client.post(url, params={"dataset_id": ds.id}, headers=_h(_user(db))).status_code == 404
    assert client.post(url, params={"dataset_id": ds.id}, headers=_h(owner)).status_code == 200


def test_sync_complete_rejects_dataset_of_another_connection(client, db):
    owner = _user(db)
    conn = _owned_connection(db, owner)
    foreign = _file_dataset(db, _user(db))
    r = client.post(f"/api/v2/incremental/connections/{conn.id}/sync-complete", params={"dataset_id": foreign.id},
                    headers=_h(owner))
    assert r.status_code == 404


def test_sync_complete_hides_triggered_pipelines_the_caller_cannot_read(client, db, monkeypatch):
    from app.services.v2.incremental.orchestrator import IncrementalOrchestrator

    owner = _user(db)
    conn = _owned_connection(db, owner)
    ds = Dataset(name="t", kind="structured", source_connection_id=conn.id, security_domain_id=DOMAIN)
    db.add(ds)
    hidden = Pipeline(name="h", route="A", spec={}, definition={"nodes": [{"id": "f", "type": "connector", "config": {
        "files": [{"dataset_id": _file_dataset(db, _user(db)).id}]}}]})
    db.add(hidden)
    db.commit()
    monkeypatch.setattr(IncrementalOrchestrator, "on_connection_sync", lambda self, c, d: {
        "triggered_pipelines": [{"pipeline_id": hidden.id, "run_id": "r"}], "dataset_id": d})
    r = client.post(f"/api/v2/incremental/connections/{conn.id}/sync-complete", params={"dataset_id": ds.id},
                    headers=_h(owner))
    assert r.status_code == 200 and r.json()["triggered_pipelines"] == []


def test_pipeline_complete_requires_readable_pipeline_and_editor(client, db):
    owner = _user(db)
    pl = Pipeline(name="p", route="A", spec={}, definition={"nodes": [{"id": "f", "type": "connector", "config": {
        "files": [{"dataset_id": _file_dataset(db, owner).id}]}}]})
    db.add(pl)
    db.flush()
    run = PipelineRun(pipeline_id=pl.id, status="pending")
    db.add(run)
    db.commit()
    url = f"/api/v2/incremental/pipeline-runs/{run.id}/complete"
    assert client.post(url, headers=_h(_user(db))).status_code == 404
    assert client.post(url, headers=_h(_user(db, role="viewer"))).status_code == 403
    assert client.post(f"/api/v2/incremental/pipeline-runs/{uuid.uuid4()}/complete",
                       headers=_h(owner)).status_code == 404
    assert client.post(url, headers=_h(owner)).status_code == 200


def test_approve_trigger_requires_admin_with_read_on_the_dataset(client, db):
    owner = _user(db)
    curated = _file_dataset(db, owner)
    db.add(CuratedDataset(id=curated.id, name="c", status="approved"))
    review = CuratedReview(curated_dataset_id=curated.id, status="approved")
    db.add(review)
    db.commit()
    url = f"/api/v2/incremental/reviews/{review.id}/approve-trigger"
    assert client.post(url, headers=_h(owner)).status_code == 403
    assert client.post(url, headers=_h(_user(db, role="admin"))).status_code == 404
    admin = _user(db, role="admin")
    db.add(SourceAccessGrant(dataset_id=curated.id, subject_user_id=admin.id, security_domain_id=DOMAIN,
                             capabilities=["read"], created_by=owner.id, slot_key=f"d:{curated.id}:u:{admin.id}"))
    db.commit()
    assert client.post(url, headers=_h(admin)).status_code == 200
