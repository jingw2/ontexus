"""Packet 4：Curated 按来源授权派生，v2 映射按项目授权校验（设计 §4.1 v2.1）"""
import uuid

import pytest

import app.models.v2.mapping  # noqa: F401  映射模型只在接口内延迟导入，测试库需要它的表
from app.models.ontology import OntologyProject
from app.models.ontology_access import OntologyProjectAccessGrant
from app.models.user import User
from app.models.v2.curated import CuratedReview
from app.models.v2.dataset import Dataset
from app.models.v2.pipeline import Pipeline
from app.routers.v2 import curated as curated_router
from app.routers.v2 import mappings as mappings_router
from app.services.auth_service import create_access_token
from app.services.source_access import grant_creator

DOMAIN = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def _routers_use_test_db(client, db):
    client.app.dependency_overrides[curated_router.get_db] = lambda: db
    client.app.dependency_overrides[mappings_router.get_db] = lambda: db
    yield
    client.app.dependency_overrides.pop(curated_router.get_db, None)
    client.app.dependency_overrides.pop(mappings_router.get_db, None)


def _user(db, role="editor"):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=True, security_domain_id=DOMAIN)
    db.add(user)
    db.commit()
    return user


def _h(user):
    return {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': user.role})}"}


def _ontology(db, user, capabilities=("discover", "read", "edit", "publish")):
    project = OntologyProject(name=f"o-{uuid.uuid4().hex[:6]}", domain="d", created_by=user.id,
                              security_domain_id=DOMAIN)
    db.add(project)
    db.flush()
    if capabilities:
        db.add(OntologyProjectAccessGrant(ontology_id=project.id, user_id=user.id, security_domain_id=DOMAIN,
                                          capabilities=list(capabilities), created_by=user.id))
    db.commit()
    return project


def _file_dataset(db, owner):
    ds = Dataset(name="f", kind="structured", access_mode="restricted", security_domain_id=DOMAIN,
                 created_by=owner.id)
    db.add(ds)
    db.flush()
    grant_creator(db, owner, dataset_id=ds.id)
    db.commit()
    return ds


def _curated(db, source_ds):
    pl = Pipeline(name=f"p-{uuid.uuid4().hex[:6]}", route="A", spec={},
                  definition={"nodes": [{"id": "f", "type": "connector",
                                         "config": {"source_type": "file", "files": [{"dataset_id": source_ds.id}]}}],
                              "edges": []})
    db.add(pl)
    db.flush()
    ds = Dataset(name="c", kind="curated", produced_by_pipeline_id=pl.id, produced_from=[source_ds.id],
                 security_domain_id=DOMAIN)
    db.add(ds)
    db.commit()
    return ds


def test_mapping_list_requires_project_read(client, db):
    user = _user(db)
    project = _ontology(db, _user(db))
    for path in ("mappings", "link-mappings"):
        r = client.get(f"/api/v2/ontologies/{project.id}/{path}", headers=_h(user))
        assert (r.status_code, r.json()["detail"]) == (404, "ONTOLOGY_NOT_FOUND")
    owner_project = _ontology(db, user, capabilities=("discover", "read"))
    assert client.get(f"/api/v2/ontologies/{owner_project.id}/mappings", headers=_h(user)).status_code == 200


def test_mapping_write_requires_project_edit(client, db):
    user = _user(db)
    project = _ontology(db, user, capabilities=("discover", "read"))
    base = f"/api/v2/ontologies/{project.id}"
    writes = [
        ("post", f"{base}/mappings/suggest", {"dataset_name": "d", "columns": ["a"]}),
        ("post", f"{base}/mappings", {"curated_dataset_id": "x", "entity_class": "E", "field_mapping": {}}),
        ("post", f"{base}/mappings/m/apply", []),
        ("post", f"{base}/mappings/m/apply-from-dataset", None),
        ("post", f"{base}/mappings/build-all", None),
        ("post", f"{base}/link-mappings", {"src_dataset_id": "a", "tgt_dataset_id": "b", "relation_type": "r",
                                           "src_key": "k", "tgt_key": "k"}),
    ]
    for method, url, body in writes:
        r = getattr(client, method)(url, json=body, headers=_h(user))
        assert (r.status_code, r.json()["detail"]) == (404, "ONTOLOGY_NOT_FOUND"), url


def test_mapping_on_unreadable_curated_dataset_rejected(client, db):
    user = _user(db)
    project = _ontology(db, user)
    hidden = _curated(db, _file_dataset(db, _user(db)))
    r = client.post(f"/api/v2/ontologies/{project.id}/mappings",
                    json={"curated_dataset_id": hidden.id, "entity_class": "E", "field_mapping": {}},
                    headers=_h(user))
    assert (r.status_code, r.json()["detail"]) == (404, "SOURCE_NOT_FOUND")
    r = client.post(f"/api/v2/ontologies/{project.id}/link-mappings",
                    json={"src_dataset_id": hidden.id, "tgt_dataset_id": hidden.id, "relation_type": "r",
                          "src_key": "k", "tgt_key": "k"},
                    headers=_h(user))
    assert (r.status_code, r.json()["detail"]) == (404, "SOURCE_NOT_FOUND")


def test_mapping_apply_rejects_mapping_of_another_ontology(client, db):
    from app.models.v2.mapping import OntologyMapping

    user = _user(db)
    mine = _ontology(db, user)
    theirs = _ontology(db, _user(db))
    mapping = OntologyMapping(ontology_id=theirs.id, entity_class="E", field_mapping={})
    db.add(mapping)
    db.commit()
    r = client.post(f"/api/v2/ontologies/{mine.id}/mappings/{mapping.id}/apply", json=[{"a": 1}], headers=_h(user))
    assert r.status_code == 404


def test_curated_preview_requires_derived_read(client, db, monkeypatch):
    owner = _user(db)
    curated = _curated(db, _file_dataset(db, owner))
    monkeypatch.setattr("app.services.v2.dataset_service.DatasetService.preview", lambda self, *a, **k: [])
    for path in ("", "/preview", "/quality"):
        assert client.get(f"/api/v2/curated/{curated.id}{path}", headers=_h(_user(db))).status_code == 404
    assert client.get(f"/api/v2/curated/{curated.id}/preview", headers=_h(owner)).status_code == 200
    assert curated.id not in [d["id"] for d in client.get("/api/v2/curated", headers=_h(_user(db))).json()]
    assert curated.id in [d["id"] for d in client.get("/api/v2/curated", headers=_h(owner)).json()]


def test_curated_review_by_review_id_checks_dataset(client, db):
    curated = _curated(db, _file_dataset(db, _user(db)))
    review = CuratedReview(curated_dataset_id=curated.id, status="pending")
    db.add(review)
    db.commit()
    stranger = _user(db)
    admin = _user(db, role="admin")
    assert client.get(f"/api/v2/curated/reviews/{review.id}", headers=_h(stranger)).status_code == 404
    assert client.post(f"/api/v2/curated/reviews/{review.id}/edits", json={"edits": []},
                       headers=_h(stranger)).status_code == 404
    assert client.post(f"/api/v2/curated/reviews/{review.id}/approve", headers=_h(admin)).status_code == 404
    assert client.post(f"/api/v2/curated/reviews/{review.id}/reject", headers=_h(admin)).status_code == 404
