"""S1 T03（PostgreSQL）：真实 SQL 表的全量读取完整且保留类型；complete 产物的缓存键在库里唯一

PostgreSQL-only，用 TEST_DATABASE_URL。
"""
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from tests.knowledge.integration.test_version_concurrency import TEST_DATABASE_URL, _alembic, _scoped_url, schema  # noqa: F401

pytestmark = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL required")


def test_sql_source_over_the_preview_cap_streams_every_row_with_types(schema):
    from app.services.connection.sql_connector import SQLConnector
    from app.services.ingestion.records import encode_records

    url = _scoped_url(schema)
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders (id int, amount numeric(10,2), paid boolean, attrs jsonb, note text, blob bytea)"))
        conn.execute(text(
            "INSERT INTO orders SELECT n, n / 100.0, n % 2 = 0, jsonb_build_object('n', n), "
            "CASE WHEN n % 3 = 0 THEN NULL ELSE 'x' END, decode('00ff', 'hex') FROM generate_series(1, 10001) AS n"))
        conn.execute(text("CREATE TABLE empty_t (id int, name text)"))
    engine.dispose()

    connector = SQLConnector({"connection_string": url})
    batches = list(connector.iter_full("orders", batch_size=1000))
    rows = [row for batch in batches for row in batch.rows]
    assert len(batches) == 11 and len(rows) == 10001
    data, schema_json = encode_records(rows, columns=batches[0].schema["columns"])
    assert schema_json["types"] == {"amount": "decimal", "blob": "bytes"}
    from app.services.ingestion.records import decode_jsonl

    decoded = decode_jsonl(data, schema_json["types"])
    last = max(decoded, key=lambda r: r["id"])
    assert last == {"id": 10001, "amount": Decimal("100.01"), "paid": False, "attrs": {"n": 10001}, "note": "x",
                    "blob": b"\x00\xff"}
    assert any(r["note"] is None for r in decoded)

    (empty,) = connector.iter_full("empty_t")
    assert empty.rows == [] and empty.schema["columns"] == ["id", "name"]
    connector._get_engine().dispose()


def test_only_one_complete_artifact_per_cache_key(schema):
    _alembic(schema, "upgrade", "head")
    engine = create_engine(_scoped_url(schema))
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO v2_datasets (id, name, kind, lifecycle_state, access_mode, created_at, "
                          "updated_at) VALUES ('d-1', 'orders', 'structured', 'active', 'inherit', now(), now())"))
        conn.execute(text("INSERT INTO v2_dataset_versions (id, dataset_id, version_no, digest_status, created_at) "
                          "VALUES ('v-1', 'd-1', 1, 'verified', now())"))

    def insert(conn, status):
        conn.execute(text(
            "INSERT INTO processing_artifacts (id, dataset_version_id, processor_version, config_hash, "
            "output_kind, status, created_at) VALUES (:id, 'v-1', 'records-v1', 'h', 'records', :s, now())"
        ), {"id": str(uuid.uuid4()), "s": status})

    with engine.begin() as conn:
        insert(conn, "complete")
        insert(conn, "failed")
        insert(conn, "partial")
    with pytest.raises(IntegrityError, match="uq_processing_artifacts_complete_cache_key"):
        with engine.begin() as conn:
            insert(conn, "complete")
    engine.dispose()
    _alembic(schema, "downgrade", "0055_dataset_version_integrity")
