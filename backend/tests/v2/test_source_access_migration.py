"""Packet 4：来源显式授权的表结构与存量迁移（设计 §4.1）

存量连接 / 文件数据集一律隔离，不按创建者自动发放 grant；由 Pipeline 产出的
数据集回填 produced_by_pipeline_id，按派生规则访问。PostgreSQL-only，
用 TEST_DATABASE_URL；SQLite 不替代。
"""
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

BACKEND_DIR = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
DEFAULT_DOMAIN = "00000000-0000-0000-0000-000000000001"
PREVIOUS_HEAD = "0052_agent_max_tool_rounds"
REVISION = "0053_source_access_grants"

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL required")


def _scoped_url(schema):
    return f"{TEST_DATABASE_URL}?options={quote(f'-csearch_path={schema},public', safe='-=,')}"


def _alembic(schema, *args):
    result = subprocess.run(
        [sys.executable, "scripts/run_migrations.py", *args],
        cwd=BACKEND_DIR, env=dict(os.environ, DATABASE_URL=_scoped_url(schema)),
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


@pytest.fixture
def schema_db():
    schema = "pk4_" + uuid.uuid4().hex
    admin = create_engine(TEST_DATABASE_URL)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    _alembic(schema, "upgrade", PREVIOUS_HEAD)
    engine = create_engine(_scoped_url(schema))
    yield schema, engine
    engine.dispose()
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
    admin.dispose()


def _seed_legacy(engine):
    ids = {k: str(uuid.uuid4()) for k in (
        "user", "conn_owned", "conn_orphan", "ds_conn", "ds_file", "ds_out", "pipeline", "version", "run",
        "ds_in", "in_version", "ds_out2", "ds_pinned", "pinned_version", "failed_run")}
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO users (id, username, email, password_hash, role, is_active, created_at, updated_at, security_domain_id) "
            "VALUES (:id, 'legacy-owner', 'lo@example.com', 'x', 'editor', true, now(), now(), :d)"
        ), {"id": ids["user"], "d": DEFAULT_DOMAIN})
        conn.execute(text(
            "INSERT INTO v2_connections (id, name, kind, config, status, created_by, created_at, updated_at) VALUES "
            "(:a, 'owned', 'postgres', '{}', 'active', :u, now(), now()), "
            "(:b, 'orphan', 'postgres', '{}', 'active', NULL, now(), now())"
        ), {"a": ids["conn_owned"], "b": ids["conn_orphan"], "u": ids["user"]})
        conn.execute(text(
            "INSERT INTO v2_datasets (id, name, source_connection_id, kind, created_at, updated_at) VALUES "
            "(:c, 'from-conn', :conn, 'structured', now(), now()), "
            "(:f, 'upload.csv', NULL, 'structured', now(), now()), "
            "(:o, 'curated-out', NULL, 'curated', now(), now()), "
            "(:i, 'input.csv', NULL, 'structured', now(), now()), "
            "(:o2, 'curated-out-2', NULL, 'curated', now(), now()), "
            "(:pin, 'pinned.csv', NULL, 'structured', now(), now())"
        ), {"c": ids["ds_conn"], "f": ids["ds_file"], "o": ids["ds_out"], "conn": ids["conn_owned"],
            "i": ids["ds_in"], "o2": ids["ds_out2"], "pin": ids["ds_pinned"]})
        conn.execute(text(
            "INSERT INTO v2_dataset_versions (id, dataset_id, version_no, created_at) VALUES "
            "(:v, :o, 1, now()), (:iv, :i, 1, now()), (:pv, :pin, 1, now())"
        ), {"v": ids["version"], "o": ids["ds_out"], "iv": ids["in_version"], "i": ids["ds_in"],
            "pv": ids["pinned_version"], "pin": ids["ds_pinned"]})
        conn.execute(text(
            "INSERT INTO v2_pipelines (id, name, spec, status, version, created_at, updated_at) "
            "VALUES (:p, 'p', '{}', 'published', 1, now(), now())"
        ), {"p": ids["pipeline"]})
        conn.execute(text(
            "INSERT INTO v2_pipeline_runs (id, pipeline_id, status, dataset_version_id, stats, finished_at, created_at) "
            "VALUES (:r, :p, 'success', :v, CAST(:stats AS json), now(), now()), "
            "(:fr, :p, 'failed', :pv, NULL, now(), now())"
        ), {"r": ids["run"], "p": ids["pipeline"], "v": ids["version"], "fr": ids["failed_run"],
            "pv": ids["pinned_version"],
            "stats": json.dumps({"curated_dataset_id": ids["ds_out"],
                                 "curated_dataset_ids": [ids["ds_out"], ids["ds_out2"]]})})
        conn.execute(text(
            "INSERT INTO pipeline_run_inputs (id, pipeline_run_id, dataset_version_id, provenance, input_ordinal, "
            "created_at) VALUES (:a, :r, :iv, NULL, 0, now()), "
            "(:b, :r, :v, CAST('{\"pipeline_output\": true}' AS json), 1, now()), "
            "(:c, :fr, :pv, NULL, 0, now())"
        ), {"a": str(uuid.uuid4()), "b": str(uuid.uuid4()), "c": str(uuid.uuid4()), "r": ids["run"],
            "fr": ids["failed_run"], "iv": ids["in_version"], "v": ids["version"], "pv": ids["pinned_version"]})
    return ids


def test_upgrade_quarantines_legacy_sources(schema_db):
    schema, engine = schema_db
    ids = _seed_legacy(engine)
    _alembic(schema, "upgrade", REVISION)
    with engine.connect() as conn:
        conns = {r.id: r for r in conn.execute(text(
            "SELECT id, lifecycle_state, security_domain_id FROM v2_connections"))}
        dsets = {r.id: r for r in conn.execute(text(
            "SELECT id, lifecycle_state, access_mode, security_domain_id, produced_by_pipeline_id, produced_from "
            "FROM v2_datasets"))}
        grants = conn.execute(text("SELECT count(*) FROM source_access_grants")).scalar_one()
    assert conns[ids["conn_owned"]].lifecycle_state == "quarantined"
    assert conns[ids["conn_owned"]].security_domain_id == DEFAULT_DOMAIN
    assert conns[ids["conn_orphan"]].lifecycle_state == "quarantined"
    assert conns[ids["conn_orphan"]].security_domain_id == DEFAULT_DOMAIN
    assert (dsets[ids["ds_conn"]].access_mode, dsets[ids["ds_conn"]].lifecycle_state) == ("inherit", "active")
    assert dsets[ids["ds_conn"]].security_domain_id == DEFAULT_DOMAIN
    assert (dsets[ids["ds_file"]].access_mode, dsets[ids["ds_file"]].lifecycle_state) == ("restricted", "quarantined")
    assert dsets[ids["ds_file"]].security_domain_id == DEFAULT_DOMAIN
    for out in ("ds_out", "ds_out2"):
        assert dsets[ids[out]].produced_by_pipeline_id == ids["pipeline"]
        assert dsets[ids[out]].produced_from == [ids["ds_in"]]
        assert dsets[ids[out]].lifecycle_state == "active"
    # 失败运行里被钉住的输入不是产出：仍按文件数据集隔离
    assert dsets[ids["ds_pinned"]].produced_by_pipeline_id is None
    assert dsets[ids["ds_pinned"]].lifecycle_state == "quarantined"
    assert grants == 0


def _grant(conn, **overrides):
    values = {
        "id": str(uuid.uuid4()), "connection_id": None, "dataset_id": None,
        "subject_user_id": None, "subject_role": "editor", "domain": DEFAULT_DOMAIN,
        "caps": '["read"]', "slot": uuid.uuid4().hex, "by": "u",
    }
    values.update(overrides)
    conn.execute(text(
        "INSERT INTO source_access_grants (id, connection_id, dataset_id, subject_user_id, subject_role, "
        "security_domain_id, capabilities, revision, status, created_by, slot_key, created_at, updated_at) "
        "VALUES (:id, :connection_id, :dataset_id, :subject_user_id, :subject_role, :domain, "
        "CAST(:caps AS jsonb), 1, 'active', :by, :slot, now(), now())"
    ), values)


def test_grant_constraints(schema_db):
    schema, engine = schema_db
    ids = _seed_legacy(engine)
    _alembic(schema, "upgrade", REVISION)
    with engine.begin() as conn:
        _grant(conn, connection_id=ids["conn_owned"], slot="ok")
    for overrides in (
        {},                                                                   # 没有目标
        {"connection_id": ids["conn_owned"], "dataset_id": ids["ds_file"]},   # 两个目标
        {"connection_id": ids["conn_owned"], "subject_user_id": ids["user"]},  # 两个对象
        {"connection_id": ids["conn_owned"], "subject_role": None},            # 没有对象
        {"connection_id": ids["conn_owned"], "subject_role": "root"},
        {"connection_id": ids["conn_owned"], "subject_role": "viewer", "caps": '["read", "manage"]'},
        {"connection_id": ids["conn_owned"], "caps": '[]'},
        {"connection_id": ids["conn_owned"], "caps": '["read", "delete"]'},
        {"connection_id": ids["conn_owned"], "slot": "ok"},                   # 槽位重复
    ):
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                _grant(conn, **overrides)


def test_downgrade_roundtrip(schema_db):
    schema, engine = schema_db
    _seed_legacy(engine)
    _alembic(schema, "upgrade", REVISION)
    _alembic(schema, "downgrade", PREVIOUS_HEAD)
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT to_regclass(:relation)"),
            {"relation": f"{schema}.source_access_grants"},
        ).scalar_one() is None
    _alembic(schema, "upgrade", REVISION)
