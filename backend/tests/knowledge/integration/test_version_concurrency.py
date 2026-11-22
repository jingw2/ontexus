"""S1 T01（PostgreSQL）：并发创建版本不撞号、不覆盖；迁移 0055 不改旧摘要、遇到重复版本号先阻断

PostgreSQL-only，用 TEST_DATABASE_URL。
"""
import hashlib
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[3]
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
PREVIOUS_HEAD = "0054_strip_inline_credentials"
REVISION = "0055_dataset_version_integrity"

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL required")


def _scoped_url(schema):
    return f"{TEST_DATABASE_URL}?options={quote(f'-csearch_path={schema},public', safe='-=,')}"


def _alembic(schema, *args, check=True):
    result = subprocess.run(
        [sys.executable, "scripts/run_migrations.py", *args],
        cwd=BACKEND_DIR, env=dict(os.environ, DATABASE_URL=_scoped_url(schema)),
        capture_output=True, text=True,
    )
    if check:
        assert result.returncode == 0, result.stderr[-3000:]
    return result


@pytest.fixture
def schema():
    name = "s1ver_" + uuid.uuid4().hex
    admin = create_engine(TEST_DATABASE_URL)
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{name}"'))
    yield name
    with admin.begin() as conn:
        conn.execute(text(f'DROP SCHEMA IF EXISTS "{name}" CASCADE'))
    admin.dispose()


class MemoryStorage:
    def __init__(self):
        self.objects = {}
        self.lock = threading.Lock()

    def put_bytes(self, bucket, key, data, content_type="application/octet-stream"):
        uri = f"s3://{bucket}/{key}"
        with self.lock:
            assert uri not in self.objects, "storage key reused"
            self.objects[uri] = data
        return uri


def _dataset(conn, connection_id=None, name="orders"):
    dataset_id = str(uuid.uuid4())
    conn.execute(text(
        "INSERT INTO v2_datasets (id, name, kind, source_connection_id, lifecycle_state, access_mode, "
        "created_at, updated_at) VALUES (:id, :name, 'structured', :c, 'active', 'inherit', now(), now())"
    ), {"id": dataset_id, "name": name, "c": connection_id})
    return dataset_id


def test_concurrent_versions_get_distinct_numbers_and_objects(schema):
    from app.services.v2.dataset_service import DatasetService

    _alembic(schema, "upgrade", "head")
    engine = create_engine(_scoped_url(schema), pool_size=10)
    with engine.begin() as conn:
        dataset_id = _dataset(conn)
    Session = sessionmaker(bind=engine)
    storage = MemoryStorage()
    barrier = threading.Barrier(6)
    results, errors = [], []

    def create(n):
        db = Session()
        try:
            barrier.wait()
            payload = b"h" * 4096 + f"tail-{n}".encode()
            version = DatasetService(db, storage=storage).create_version(dataset_id, payload)
            results.append((version.version_no, version.storage_uri, version.content_sha256, payload))
        except Exception as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)
        finally:
            db.close()

    threads = [threading.Thread(target=create, args=(n,)) for n in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    engine.dispose()

    assert errors == []
    assert sorted(r[0] for r in results) == [1, 2, 3, 4, 5, 6]
    assert len({r[1] for r in results}) == 6
    for _, uri, digest, payload in results:
        assert storage.objects[uri] == payload
        assert digest == hashlib.sha256(payload).hexdigest()


def test_migration_keeps_legacy_checksums_and_backfills_resource_key(schema):
    _alembic(schema, "upgrade", PREVIOUS_HEAD)
    engine = create_engine(_scoped_url(schema))
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO v2_connections (id, name, kind, config, status, lifecycle_state, created_at, updated_at) "
                          "VALUES ('c-1', 'erp', 'postgres', '{}', 'active', 'active', now(), now())"))
        sql_ds = _dataset(conn, connection_id="c-1", name="public.orders")
        file_ds = _dataset(conn, name="upload")
        conn.execute(text("INSERT INTO v2_dataset_versions (id, dataset_id, version_no, checksum, created_at) "
                          "VALUES ('v-1', :d, 1, 'abcdef0123456789', now())"), {"d": sql_ds})
    _alembic(schema, "upgrade", REVISION)
    with engine.begin() as conn:
        row = conn.execute(text("SELECT checksum, content_sha256, digest_status FROM v2_dataset_versions "
                                "WHERE id = 'v-1'")).one()
        keys = dict(conn.execute(text("SELECT id, resource_key FROM v2_datasets")).fetchall())
        with pytest.raises(Exception, match="uq_v2_dataset_versions_dataset_version_no"):
            conn.execute(text("INSERT INTO v2_dataset_versions (id, dataset_id, version_no, digest_status, "
                              "created_at) VALUES ('v-2', :d, 1, 'verified', now())"), {"d": sql_ds})
    engine.dispose()
    assert tuple(row) == ("abcdef0123456789", None, "legacy_unknown")
    assert keys == {sql_ds: "public.orders", file_ds: None}
    _alembic(schema, "downgrade", PREVIOUS_HEAD)


def test_migration_stops_on_duplicate_version_numbers(schema):
    _alembic(schema, "upgrade", PREVIOUS_HEAD)
    engine = create_engine(_scoped_url(schema))
    with engine.begin() as conn:
        ds = _dataset(conn)
        for vid in ("v-a", "v-b"):
            conn.execute(text("INSERT INTO v2_dataset_versions (id, dataset_id, version_no, created_at) "
                              "VALUES (:id, :d, 3, now())"), {"id": vid, "d": ds})
    result = _alembic(schema, "upgrade", REVISION, check=False)
    with engine.begin() as conn:
        remaining = conn.execute(text("SELECT COUNT(*) FROM v2_dataset_versions")).scalar()
    engine.dispose()
    assert result.returncode != 0
    assert "DUPLICATE_DATASET_VERSION_NO" in result.stderr and f"dataset {ds} version 3 x2" in result.stderr
    assert remaining == 2
