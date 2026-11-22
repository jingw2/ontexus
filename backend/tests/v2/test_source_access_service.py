"""Packet 4：来源有效能力的判定（设计 §4.1 v2.1 显式授权、§4.5 角色上限）"""
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.user import User
from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset
from app.models.v2.pipeline import Pipeline
from app.models.v2.source_access import SourceAccessGrant
from app.services.source_access import (
    SourceAccessDenied, connection_capabilities, dataset_capabilities, pipeline_readable,
    readable_connection_ids, readable_dataset_ids, require_connection,
)

DOMAIN = "00000000-0000-0000-0000-000000000001"
OTHER_DOMAIN = "00000000-0000-0000-0000-0000000000b2"


def _user(db, role="editor", domain=DOMAIN, active=True):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=active, security_domain_id=domain)
    db.add(user)
    db.commit()
    return user


def _connection(db, domain=DOMAIN, state="active"):
    conn = Connection(name="c", kind="postgres", config={}, security_domain_id=domain, lifecycle_state=state)
    db.add(conn)
    db.commit()
    return conn


def _dataset(db, connection=None, mode="inherit", domain=DOMAIN, produced_by=None, state="active",
             produced_from=None):
    ds = Dataset(name="d", kind="structured", source_connection_id=connection.id if connection else None,
                 access_mode=mode, security_domain_id=domain, produced_by_pipeline_id=produced_by,
                 produced_from=produced_from, lifecycle_state=state)
    db.add(ds)
    db.commit()
    return ds


def _grant(db, *, connection=None, dataset=None, user=None, role=None, caps=("read",), domain=DOMAIN,
           status="active", valid_until=None):
    target = f"c:{connection.id}" if connection else f"d:{dataset.id}"
    subject = f"u:{user.id}" if user else f"r:{role}"
    grant = SourceAccessGrant(
        connection_id=connection.id if connection else None, dataset_id=dataset.id if dataset else None,
        subject_user_id=user.id if user else None, subject_role=role, security_domain_id=domain,
        capabilities=list(caps), status=status, valid_until=valid_until, created_by="seed",
        slot_key=f"{target}:{subject}",
    )
    db.add(grant)
    db.commit()
    return grant


def test_user_grant_and_role_grant_union(db):
    user = _user(db)
    conn = _connection(db)
    _grant(db, connection=conn, role="editor", caps=["read"])
    assert connection_capabilities(db, user, conn) == {"read"}
    _grant(db, connection=conn, user=user, caps=["manage"])
    assert connection_capabilities(db, user, conn) == {"read", "manage"}


def test_role_downgrade_drops_manage_immediately(db):
    user = _user(db)
    conn = _connection(db)
    _grant(db, connection=conn, user=user, caps=["read", "manage"])
    user.role = "viewer"
    db.commit()
    assert connection_capabilities(db, user, conn) == {"read"}


def test_expired_grant_grants_nothing(db):
    user = _user(db)
    conn = _connection(db)
    _grant(db, connection=conn, user=user, valid_until=datetime.now(timezone.utc) - timedelta(seconds=1))
    assert connection_capabilities(db, user, conn) == set()


def test_revoked_grant_grants_nothing(db):
    user = _user(db)
    conn = _connection(db)
    _grant(db, connection=conn, user=user, status="revoked")
    assert connection_capabilities(db, user, conn) == set()


def test_role_grant_ignores_other_domain_users(db):
    outsider = _user(db, domain=OTHER_DOMAIN)
    conn = _connection(db)
    _grant(db, connection=conn, role="editor", caps=["read", "manage"])
    assert connection_capabilities(db, outsider, conn) == set()
    assert conn.id not in readable_connection_ids(db, outsider)


def test_quarantined_source_has_no_capabilities(db):
    user = _user(db)
    conn = _connection(db, state="quarantined")
    _grant(db, connection=conn, user=user, caps=["read", "manage"])
    assert connection_capabilities(db, user, conn) == set()
    file_ds = _dataset(db, mode="restricted", state="quarantined")
    _grant(db, dataset=file_ds, user=user)
    assert dataset_capabilities(db, user, file_ds) == set()


def test_inactive_user_has_no_capabilities(db):
    user = _user(db, active=False)
    conn = _connection(db)
    _grant(db, connection=conn, user=user)
    assert connection_capabilities(db, user, conn) == set()


def test_inherit_dataset_uses_connection_caps(db):
    user = _user(db)
    conn = _connection(db)
    ds = _dataset(db, connection=conn)
    _grant(db, connection=conn, user=user, caps=["read", "manage"])
    assert dataset_capabilities(db, user, ds) == {"read", "manage"}
    assert ds.id in readable_dataset_ids(db, user)


def test_restricted_dataset_intersects_connection_and_dataset_caps(db):
    user = _user(db)
    conn = _connection(db)
    ds = _dataset(db, connection=conn, mode="restricted")
    _grant(db, connection=conn, user=user, caps=["read", "manage"])
    assert dataset_capabilities(db, user, ds) == set()
    _grant(db, dataset=ds, user=user, caps=["read"])
    assert dataset_capabilities(db, user, ds) == {"read"}


def test_file_dataset_uses_only_its_own_grants(db):
    user = _user(db)
    ds = _dataset(db, mode="restricted")
    assert dataset_capabilities(db, user, ds) == set()
    _grant(db, dataset=ds, role="editor", caps=["read", "manage"])
    assert dataset_capabilities(db, user, ds) == {"read", "manage"}


def _pipeline(db, *, connection_ids=(), dataset_ids=(), created_by=None):
    nodes = [{"id": f"c{i}", "type": "connector",
              "config": {"source_type": "postgres", "connection_id": cid, "resource": "public.t"}}
             for i, cid in enumerate(connection_ids)]
    nodes += [{"id": f"f{i}", "type": "connector", "config": {"files": [{"dataset_id": did, "name": "x.csv"}]}}
              for i, did in enumerate(dataset_ids)]
    pl = Pipeline(name="p", spec={}, definition={"nodes": nodes, "edges": []}, created_by=created_by)
    db.add(pl)
    db.commit()
    return pl


def test_pipeline_readable_requires_every_source(db):
    user = _user(db)
    conn = _connection(db)
    ds = _dataset(db, mode="restricted")
    pl = _pipeline(db, connection_ids=[conn.id], dataset_ids=[ds.id])
    _grant(db, connection=conn, user=user)
    assert pipeline_readable(db, user, pl) is False
    _grant(db, dataset=ds, user=user)
    assert pipeline_readable(db, user, pl) is True


def test_sourceless_pipeline_readable_only_by_its_creator(db):
    creator = _user(db)
    pl = _pipeline(db, created_by=creator.id)
    assert pipeline_readable(db, creator, pl) is True
    assert pipeline_readable(db, _user(db), pl) is False
    assert pipeline_readable(db, _user(db, domain=OTHER_DOMAIN), pl) is False
    legacy = _pipeline(db)  # 改动前创建的 Pipeline 没有记录创建者：只有管理员能看到，以便清理
    assert pipeline_readable(db, creator, legacy) is False
    assert pipeline_readable(db, _user(db, role="admin"), legacy) is True


def test_produced_dataset_follows_its_recorded_inputs(db):
    user = _user(db)
    conn = _connection(db)
    src = _dataset(db, connection=conn)
    pl = _pipeline(db, connection_ids=[conn.id])
    out = _dataset(db, produced_by=pl.id, produced_from=[src.id])
    assert dataset_capabilities(db, user, out) == set()
    _grant(db, connection=conn, user=user, caps=["read", "manage"])
    assert dataset_capabilities(db, user, out) == {"read"}


def test_editing_the_pipeline_does_not_relabel_its_outputs(db):
    owner, other = _user(db), _user(db, domain=OTHER_DOMAIN)
    secret = _dataset(db, mode="restricted")
    _grant(db, dataset=secret, user=owner, caps=["read", "manage"])
    pl = _pipeline(db, dataset_ids=[secret.id], created_by=owner.id)
    out = _dataset(db, produced_by=pl.id, produced_from=[secret.id])
    public = _dataset(db, mode="restricted")
    _grant(db, dataset=public, role="editor")
    pl.definition = {"nodes": [{"id": "f", "type": "connector", "config": {"files": [{"dataset_id": public.id}]}}]}
    db.commit()
    assert dataset_capabilities(db, _user(db), out) == set()
    pl.definition = {"nodes": [], "edges": []}
    db.commit()
    assert dataset_capabilities(db, other, out) == set()
    assert dataset_capabilities(db, owner, out) == {"read"}


def test_produced_dataset_without_recorded_inputs_is_denied(db):
    creator = _user(db)
    pl = _pipeline(db, created_by=creator.id)
    assert dataset_capabilities(db, creator, _dataset(db, produced_by=pl.id)) == set()
    assert dataset_capabilities(db, creator, _dataset(db, produced_by=pl.id, produced_from=[])) == set()


def test_denied_visibility_flag(db):
    user = _user(db)
    conn = _connection(db)
    with pytest.raises(SourceAccessDenied) as hidden:
        require_connection(db, user, conn.id, "read")
    assert hidden.value.visible is False
    _grant(db, connection=conn, user=user, caps=["read"])
    assert require_connection(db, user, conn.id, "read").id == conn.id
    with pytest.raises(SourceAccessDenied) as visible:
        require_connection(db, user, conn.id, "manage")
    assert visible.value.visible is True
    with pytest.raises(SourceAccessDenied) as missing:
        require_connection(db, user, "no-such-id", "read")
    assert missing.value.visible is False


def test_pipelines_reading_each_others_outputs_are_denied_not_recursing(db):
    user = _user(db)
    a = _pipeline(db)
    b = _pipeline(db)
    out_a, out_b = _dataset(db, produced_by=a.id), _dataset(db, produced_by=b.id)
    out_a.produced_from, out_b.produced_from = [out_b.id], [out_a.id]
    a.definition = {"nodes": [{"id": "f", "type": "connector", "config": {"files": [{"dataset_id": out_b.id}]}}]}
    b.definition = {"nodes": [{"id": "f", "type": "connector", "config": {"files": [{"dataset_id": out_a.id}]}}]}
    db.commit()
    assert dataset_capabilities(db, user, out_a) == set()
    assert pipeline_readable(db, user, a) is False
