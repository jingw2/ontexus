"""S0 Packet 5：迁移 0054 删除旧 Pipeline 定义里 Mongo/REST 内嵌节点的明文凭据（用户决定 2026-11-22）

PostgreSQL-only，用 TEST_DATABASE_URL。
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

BACKEND_DIR = Path(__file__).resolve().parents[2]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
PREVIOUS_HEAD = "0053_source_access_grants"
REVISION = "0054_strip_inline_credentials"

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
    schema = "s0creds_" + uuid.uuid4().hex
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


LEGACY = {"nodes": [
    {"id": "m", "type": "connector", "config": {"source_type": "mongodb", "uri": "mongodb://u:secret@h/db"}},
    {"id": "r", "type": "connector", "config": {"source_type": "REST", "base_url": "https://api",
                                                 "headers": {"Authorization": "Bearer secret"}}},
    {"id": "s", "type": "connector", "config": {"source_type": "postgres", "connection_id": "c-1", "resource": "t"}},
    {"id": "t", "type": "transform", "config": {"uri": "keep-me"}},
], "edges": [{"source": "m", "target": "t"}]}


def test_inline_mongo_and_rest_credentials_are_removed(schema_db):
    schema, engine = schema_db
    pipeline, version, plain = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO v2_pipelines (id, name, spec, status, version, definition, created_at, updated_at) VALUES "
            "(:p, 'legacy', '{}', 'draft', 1, CAST(:d AS json), now(), now()), "
            "(:q, 'plain', '{}', 'draft', 1, NULL, now(), now())"
        ), {"p": pipeline, "q": plain, "d": json.dumps(LEGACY)})
        conn.execute(text(
            "INSERT INTO v2_pipeline_versions (id, pipeline_id, version, definition, status, created_at) "
            "VALUES (:v, :p, 1, CAST(:d AS json), 'published', now())"
        ), {"v": version, "p": pipeline, "d": json.dumps(LEGACY)})

    _alembic(schema, "upgrade", REVISION)

    with engine.connect() as conn:
        stored = [conn.execute(text("SELECT definition FROM v2_pipelines WHERE id = :p"), {"p": pipeline}).scalar_one(),
                  conn.execute(text("SELECT definition FROM v2_pipeline_versions WHERE id = :v"),
                               {"v": version}).scalar_one()]
        untouched = conn.execute(text("SELECT definition FROM v2_pipelines WHERE id = :q"), {"q": plain}).scalar_one()
    for definition in stored:
        nodes = {n["id"]: n["config"] for n in definition["nodes"]}
        assert nodes["m"] == {"source_type": "mongodb", "credentials_removed": True}
        assert nodes["r"] == {"source_type": "REST", "credentials_removed": True}
        assert nodes["s"] == LEGACY["nodes"][2]["config"]
        assert nodes["t"] == {"uri": "keep-me"}
        assert definition["edges"] == LEGACY["edges"]
        assert "secret" not in json.dumps(definition)
    assert untouched is None
    _alembic(schema, "downgrade", PREVIOUS_HEAD)
