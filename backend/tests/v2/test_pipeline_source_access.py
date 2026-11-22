"""Packet 4：Pipeline 与产出数据集按来源授权派生（设计 §4.1 v2.1）"""
import uuid
from types import SimpleNamespace

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset, DatasetVersion
from app.models.v2.pipeline import Pipeline
from app.models.v2.source_access import SourceAccessGrant
from app.routers.v2 import datasets as datasets_router
from app.routers.v2 import pipelines as pipelines_router
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator, revoke_source_grant

DOMAIN = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _routers_use_test_db(client, db):
    client.app.dependency_overrides[pipelines_router.get_db] = lambda: db
    client.app.dependency_overrides[datasets_router.get_db] = lambda: db
    yield
    client.app.dependency_overrides.pop(pipelines_router.get_db, None)
    client.app.dependency_overrides.pop(datasets_router.get_db, None)


def _user(db, role="editor"):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=DOMAIN)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _connection(db, owner):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=DOMAIN, created_by=owner.id)
    db.add(conn)
    db.flush()
    grant_creator(db, owner, connection_id=conn.id)
    db.commit()
    return conn


def _file_dataset(db, owner, name="f"):
    ds = Dataset(name=name, kind="structured", access_mode="restricted", security_domain_id=DOMAIN,
                 created_by=owner.id)
    db.add(ds)
    db.flush()
    db.add(DatasetVersion(dataset_id=ds.id, version_no=1, rowcount=1, storage_uri="s3://x"))
    grant_creator(db, owner, dataset_id=ds.id)
    db.commit()
    return ds


def _sql_definition(connection_id):
    return {"nodes": [{"id": "s", "type": "connector",
                       "config": {"source_type": "postgres", "connection_id": connection_id, "resource": "t"}}],
            "edges": []}


def _file_definition(*files):
    return {"nodes": [{"id": "f", "type": "connector", "config": {"source_type": "file", "files": list(files)}}],
            "edges": []}


def _pipeline(db, definition):
    pl = Pipeline(name=f"p-{uuid.uuid4().hex[:6]}", route="A", spec={}, definition=definition)
    db.add(pl)
    db.commit()
    return pl


def test_create_pipeline_with_unreadable_connection_rejected(client, db):
    conn = _connection(db, _user(db))
    r = client.post("/api/v2/pipelines", json={"name": "x", "definition": _sql_definition(conn.id)},
                    headers=_h(_user(db)))
    assert (r.status_code, r.json()["detail"]) == (404, "SOURCE_NOT_FOUND")
    assert db.query(Pipeline).filter_by(name="x").count() == 0


def test_update_pipeline_to_unreadable_source_rejected(client, db):
    editor = _user(db)
    pl = _pipeline(db, _sql_definition(_connection(db, editor).id))
    foreign = _connection(db, _user(db))
    r = client.put(f"/api/v2/pipelines/{pl.id}", json={"definition": _sql_definition(foreign.id)},
                   headers=_h(editor))
    assert r.status_code == 404
    db.refresh(pl)
    assert pl.definition["nodes"][0]["config"]["connection_id"] != foreign.id


def test_draft_with_unselected_connection_saves_and_stays_visible(client, db):
    editor = _user(db)
    draft = {"nodes": [{"id": "s", "type": "connector", "config": {"source_type": "postgres"}}], "edges": []}
    r = client.post("/api/v2/pipelines", json={"name": f"d-{uuid.uuid4().hex[:6]}", "definition": draft},
                    headers=_h(editor))
    assert r.status_code == 201, r.text
    assert client.get(f"/api/v2/pipelines/{r.json()['id']}", headers=_h(editor)).status_code == 200


def test_pipeline_hidden_when_any_source_unreadable(client, db):
    editor = _user(db)
    mine = _file_dataset(db, editor, name="mine")
    other = _file_dataset(db, _user(db), name="other")
    pl = _pipeline(db, _file_definition({"dataset_id": mine.id}, {"dataset_id": other.id}))
    assert client.get(f"/api/v2/pipelines/{pl.id}", headers=_h(editor)).status_code == 404
    assert pl.id not in [p["id"] for p in client.get("/api/v2/pipelines", headers=_h(editor)).json()]
    assert client.get(f"/api/v2/pipelines/{pl.id}/runs", headers=_h(editor)).status_code == 404


def test_run_denied_when_filename_fallback_resolves_unreadable_dataset(client, db):
    editor = _user(db)
    secret = _file_dataset(db, _user(db), name=f"secret-{uuid.uuid4().hex[:6]}")
    pl = _pipeline(db, _file_definition({"name": f"{secret.name}.csv"}))
    assert client.post(f"/api/v2/pipelines/{pl.id}/run-sync", headers=_h(editor)).status_code == 404
    assert client.post(f"/api/v2/pipelines/{pl.id}/run", headers=_h(editor)).status_code == 404


def test_run_allowed_with_all_sources_readable(client, db, monkeypatch):
    import app.tasks.v2.pipeline_run as pipeline_run

    editor = _user(db)
    pl = _pipeline(db, _file_definition({"dataset_id": _file_dataset(db, editor).id}))
    monkeypatch.setattr(pipeline_run, "pipeline_run_task", lambda *a, **k: None)
    r = client.post(f"/api/v2/pipelines/{pl.id}/run-sync", headers=_h(editor))
    assert r.status_code == 200, r.text


def test_get_run_hidden_when_pipeline_unreadable(client, db):
    from app.models.v2.pipeline import PipelineRun

    pl = _pipeline(db, _file_definition({"dataset_id": _file_dataset(db, _user(db)).id}))
    run = PipelineRun(pipeline_id=pl.id, status="pending")
    db.add(run)
    db.commit()
    assert client.get(f"/api/v2/pipelines/runs/{run.id}", headers=_h(_user(db))).status_code == 404


def _produce(db, pl, source_ds):
    from app.tasks.v2.pipeline_run import _save_curated_dataset

    svc = SimpleNamespace(
        create_dataset=lambda name, kind: _add(db, Dataset(name=name, kind=kind)),
        create_version_from_file=lambda dataset_id, path, rowcount=None: _add(
            db, DatasetVersion(dataset_id=dataset_id, version_no=1, rowcount=rowcount)),
    )
    source = {"dataset_id": source_ds.id, "filename": "f.csv", "route": "A"}
    ctx = SimpleNamespace(meta={}, rows_in=0)
    out = _save_curated_dataset(db, svc, pl, source, [], ctx, multi_source=False)
    return db.get(Dataset, out["curated_dataset_id"])


def _add(db, obj):
    db.add(obj)
    db.commit()
    return obj


def test_produced_dataset_has_pipeline_link(db):
    owner = _user(db)
    source_ds = _file_dataset(db, owner)
    pl = _pipeline(db, _file_definition({"dataset_id": source_ds.id}))
    produced = _produce(db, pl, source_ds)
    assert (produced.produced_by_pipeline_id, produced.security_domain_id) == (pl.id, DOMAIN)
    assert produced.produced_from == [source_ds.id]


def test_editing_pipeline_after_run_keeps_output_bound_to_real_input(client, db):
    owner = _user(db)
    secret = _file_dataset(db, owner)
    pl = _pipeline(db, _file_definition({"dataset_id": secret.id}))
    produced = _produce(db, pl, secret)
    shared = _file_dataset(db, owner, name="shared")
    db.add(SourceAccessGrant(dataset_id=shared.id, subject_role="editor", security_domain_id=DOMAIN,
                             capabilities=["read"], created_by=owner.id, slot_key=f"d:{shared.id}:r:editor"))
    db.commit()
    r = client.put(f"/api/v2/pipelines/{pl.id}", json={"definition": _file_definition({"dataset_id": shared.id})},
                   headers=_h(owner))
    assert r.status_code == 200, r.text
    assert client.get(f"/api/v2/datasets/{produced.id}", headers=_h(_user(db))).status_code == 404


def test_file_node_name_is_pinned_to_the_resolved_dataset_on_save(client, db):
    owner = _user(db)
    mine = _file_dataset(db, owner, name=f"orders-{uuid.uuid4().hex[:6]}")
    r = client.post("/api/v2/pipelines", json={"name": f"n-{uuid.uuid4().hex[:6]}",
                                                "definition": _file_definition({"name": f"{mine.name}.csv"})},
                    headers=_h(owner))
    assert r.status_code == 201, r.text
    stored = db.get(Pipeline, r.json()["id"])
    assert stored.definition["nodes"][0]["config"]["files"][0]["dataset_id"] == mine.id
    assert stored.created_by == owner.id


def test_list_filters_before_applying_the_limit(client, db):
    from datetime import datetime, timedelta, timezone

    editor = _user(db)
    mine = _pipeline(db, _file_definition({"dataset_id": _file_dataset(db, editor).id}))
    mine.updated_at = datetime.now(timezone.utc) - timedelta(days=1)
    hidden = _file_dataset(db, _user(db)).id
    db.add_all([Pipeline(name=f"h-{i}", route="A", spec={}, definition=_file_definition({"dataset_id": hidden}))
                for i in range(101)])
    db.commit()
    assert mine.id in [p["id"] for p in client.get("/api/v2/pipelines", headers=_h(editor)).json()]


def test_produced_dataset_hidden_after_source_grant_revoked(client, db):
    owner = _user(db)
    reader = _user(db)
    source_ds = _file_dataset(db, owner)
    grant = SourceAccessGrant(dataset_id=source_ds.id, subject_user_id=reader.id, security_domain_id=DOMAIN,
                              capabilities=["read"], created_by=owner.id,
                              slot_key=f"d:{source_ds.id}:u:{reader.id}")
    db.add(grant)
    db.commit()
    pl = _pipeline(db, _file_definition({"dataset_id": source_ds.id}))
    produced = _produce(db, pl, source_ds)
    assert client.get(f"/api/v2/datasets/{produced.id}", headers=_h(reader)).status_code == 200
    revoke_source_grant(db, actor=owner, grant_id=grant.id, base_revision=grant.revision)
    db.commit()
    assert client.get(f"/api/v2/datasets/{produced.id}", headers=_h(reader)).status_code == 404
