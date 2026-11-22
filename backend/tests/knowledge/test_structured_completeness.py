"""S1 T03（第一步）：全量执行读取完整记录、保留类型、每行带来源位置，并留下可复用的 records 产物"""
import csv
import importlib.util
import io
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset, DatasetVersion
from app.models.v2.pipeline import Pipeline, PipelineRun
from app.services.ingestion.records import encode_records, iter_dataset_records
from app.services.v2.dataset_service import DatasetService

KNOWLEDGE = Path(__file__).resolve().parents[3] / "test_data" / "knowledge"


class MemoryStorage:
    def __init__(self):
        self.objects = {}

    def put_bytes(self, bucket, key, data, content_type="application/octet-stream"):
        uri = f"s3://{bucket}/{key}"
        self.objects[uri] = data
        return uri

    def get_object(self, uri):
        return self.objects[uri]


@pytest.fixture
def knowledge_files(tmp_path):
    spec = importlib.util.spec_from_file_location("knowledge_generate", KNOWLEDGE / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate(tmp_path)
    return tmp_path


@pytest.fixture
def storage(monkeypatch):
    storage = MemoryStorage()
    monkeypatch.setattr("app.services.v2.dataset_service.get_storage_service", lambda: storage)
    return storage


def _version(db, storage, data: bytes, **kwargs) -> DatasetVersion:
    svc = DatasetService(db, storage=storage)
    ds = svc.create_dataset("orders", "structured")
    return svc.create_version(ds.id, data, **kwargs)


def test_all_records_are_consumed(db, storage, knowledge_files):
    version = _version(db, storage, (knowledge_files / "orders.csv").read_bytes(), format="csv")
    batches = list(iter_dataset_records(version, storage, batch_size=1000))
    assert sum(len(b.rows) for b in batches) == 10001
    assert all(len(b.rows) == len(b.provenance) for b in batches)
    assert batches[-1].rows[-1]["order_id"] == "10001"
    assert batches[-1].provenance[-1] == {"dataset_version_id": version.id, "row_number": 10001}
    assert all("row_number" not in row and "dataset_version_id" not in row for b in batches for row in b.rows)


def test_typed_records_round_trip():
    rows = [
        {"id": 1, "active": True, "note": None, "attrs": {"tier": "a", "tags": [1, 2]},
         "amount": Decimal("12.30"), "seen_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc),
         "due": date(2026, 2, 1)},
        {"id": 2, "active": False, "note": "x", "attrs": None, "amount": None, "seen_at": None, "due": None},
    ]
    data, schema = encode_records(rows)
    assert schema["columns"] == ["id", "active", "note", "attrs", "amount", "seen_at", "due"]
    version = DatasetVersion(id="v-typed", dataset_id="d", version_no=1, storage_uri="s3://b/k",
                             format="jsonl", schema_json=schema)
    storage = MemoryStorage()
    storage.objects["s3://b/k"] = data
    (batch,) = iter_dataset_records(version, storage)
    assert batch.rows == rows
    assert isinstance(batch.rows[0]["amount"], Decimal)


def test_json_array_records_point_at_their_element(db, storage):
    version = _version(db, storage, json.dumps([{"a": 1}, {"a": 2}]).encode(), format="json")
    (batch,) = iter_dataset_records(version, storage)
    assert batch.rows == [{"a": 1}, {"a": 2}]
    assert [p["json_pointer"] for p in batch.provenance] == ["/0", "/1"]


def test_empty_typed_version_keeps_its_schema(db, storage):
    data, schema = encode_records([], columns=["id", "name"])
    version = _version(db, storage, data, format="jsonl", schema_json=schema)
    batches = list(iter_dataset_records(version, storage))
    assert sum(len(b.rows) for b in batches) == 0
    assert batches[0].schema["columns"] == ["id", "name"]


def test_preview_reads_typed_versions_and_still_limits(db, storage):
    data, schema = encode_records([{"id": n, "amount": Decimal("1.5")} for n in range(5)])
    version = _version(db, storage, data, format="jsonl", schema_json=schema)
    rows = DatasetService(db, storage=storage).preview(version.dataset_id, version.version_no, limit=2)
    assert rows == [{"id": 0, "amount": "1.5"}, {"id": 1, "amount": "1.5"}]


def test_sql_connector_streams_batches_and_reports_columns_of_an_empty_table(tmp_path):
    from app.services.connection.sql_connector import SQLConnector

    url = f"sqlite:///{tmp_path / 'src.db'}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders (id INTEGER, flag BOOLEAN)"))
        conn.execute(text("CREATE TABLE empty_t (id INTEGER, name TEXT)"))
        conn.execute(text("INSERT INTO orders VALUES " + ",".join(f"({n}, {n % 2})" for n in range(2500))))
    engine.dispose()
    connector = SQLConnector({"connection_string": url})
    connector._engine = create_engine(url)  # sqlite 不接受 connect_timeout
    assert [len(b.rows) for b in connector.iter_full("orders", batch_size=1000)] == [1000, 1000, 500]
    (empty,) = connector.iter_full("empty_t", batch_size=1000)
    assert empty.rows == [] and empty.schema["columns"] == ["id", "name"]


# ── 管道执行 ──────────────────────────────────────────────────────────────

def _run_pipeline(db, monkeypatch, pipeline, run, connector=None):
    from app.tasks.v2 import pipeline_run as pipeline_module

    captured = []
    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(pipeline_module, "_execute_route",
                        lambda route, context, data: (captured.append(data) or (data, context)))
    if connector is not None:
        monkeypatch.setattr(pipeline_module, "get_connector", lambda kind, config: connector)
    pipeline_module.pipeline_run_task.run(pipeline.id, run.id)
    db.expire_all()
    return captured


def _file_pipeline(db, storage, data: bytes, fmt="csv"):
    svc = DatasetService(db, storage=storage)
    ds = svc.create_dataset("orders", "structured")
    version = svc.create_version(ds.id, data, format=fmt)
    pipeline = Pipeline(id="pl-file", name="file pipeline", route="A", spec={}, status="active",
                        source_dataset_id=ds.id)
    db.add(pipeline)
    db.commit()
    return ds, version, pipeline


def _new_run(db, pipeline_id, run_id):
    run = PipelineRun(id=run_id, pipeline_id=pipeline_id, status="pending")
    db.add(run)
    db.commit()
    return run


def test_file_source_over_the_preview_cap_is_read_completely(db, storage, monkeypatch, knowledge_files):
    _, _, pipeline = _file_pipeline(db, storage, (knowledge_files / "orders.csv").read_bytes())
    run = _new_run(db, pipeline.id, "run-1")
    batches = _run_pipeline(db, monkeypatch, pipeline, run)
    persisted = db.get(PipelineRun, run.id)
    assert persisted.status == "success", persisted.error_log
    loaded = [row for batch in batches for row in batch]  # A 路线按 1000 行一批执行
    assert [len(b) for b in batches] == [1000] * 10 + [1]
    assert len(loaded) == 10001 and loaded[-1]["order_id"] == "10001"
    assert persisted.stats["rows_in"] == 10001


def test_records_artifact_has_provenance_sidecar_and_full_coverage(db, storage, monkeypatch):
    from app.models.processing_artifact import ProcessingArtifact

    rows = [{"id": str(n), "name": f"n{n}"} for n in range(1, 4)]
    data = ("id,name\n" + "".join(f"{r['id']},{r['name']}\n" for r in rows)).encode()
    _, version, pipeline = _file_pipeline(db, storage, data)
    run = _new_run(db, pipeline.id, "run-1")
    _run_pipeline(db, monkeypatch, pipeline, run)

    artifact = db.query(ProcessingArtifact).filter_by(dataset_version_id=version.id).one()
    assert (artifact.output_kind, artifact.status, artifact.pipeline_run_id) == ("records", "complete", run.id)
    assert artifact.coverage == {"unit": "record", "total": 3, "processed": 3, "failed": 0, "skipped": 0}
    records = [json.loads(line) for line in storage.objects[artifact.storage_uri].splitlines()]
    provenance = [json.loads(line) for line in storage.objects[artifact.provenance_uri].splitlines()]
    assert records == rows
    assert provenance == [{"ordinal": i, "dataset_version_id": version.id, "row_number": i + 1} for i in range(3)]
    assert db.get(PipelineRun, run.id).stats["artifact_ids"] == [artifact.id]


def test_rerun_on_the_same_version_reuses_the_complete_artifact(db, storage, monkeypatch):
    from app.models.processing_artifact import ProcessingArtifact

    _, version, pipeline = _file_pipeline(db, storage, b"id\n1\n2\n")
    first = _new_run(db, pipeline.id, "run-1")
    _run_pipeline(db, monkeypatch, pipeline, first)
    original = db.query(ProcessingArtifact).one()
    object_count = len(storage.objects)

    second = _new_run(db, pipeline.id, "run-2")
    (loaded,) = _run_pipeline(db, monkeypatch, pipeline, second)
    assert db.query(ProcessingArtifact).count() == 1
    assert db.get(ProcessingArtifact, original.id).pipeline_run_id == first.id
    assert db.get(PipelineRun, second.id).stats["artifact_ids"] == [original.id]
    assert loaded == [{"id": "1"}, {"id": "2"}]
    assert len(storage.objects) == object_count + 1  # 只多了这次的 curated 输出


def _sql_pipeline(db):
    from app.services import encryption_service

    connection = Connection(
        id="db-1", name="erp", kind="postgres", status="active",
        config={"_encrypted": encryption_service.encrypt(
            '{"host":"127.0.0.1","port":"5432","database":"d","user":"u","password":"p"}')},
    )
    pipeline = Pipeline(id="pl-sql", name="sql pipeline", route="A", spec={}, status="draft", definition={
        "nodes": [{"id": "s", "type": "connector", "config": {
            "source_type": "postgresql", "connection_id": connection.id, "resource": "orders"}}],
        "edges": [],
    })
    db.add_all([connection, pipeline])
    db.commit()
    return pipeline


def _batches(*batches, columns=None):
    from app.services.ingestion.records import RecordBatch

    out = []
    for rows in batches:
        cols = columns or (list(rows[0]) if rows else [])
        out.append(RecordBatch(rows=rows, provenance=[{"row_number": None}] * len(rows), schema={"columns": cols}))
    return out


def test_sql_snapshot_keeps_value_types(db, storage, monkeypatch):
    rows = [{"id": 1, "active": True, "note": None, "attrs": {"k": [1, 2]}, "amount": Decimal("9.99"),
             "seen_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}]
    connector = MagicMock()
    connector.iter_full.return_value = iter(_batches(rows))
    pipeline = _sql_pipeline(db)
    run = _new_run(db, pipeline.id, "run-1")
    (loaded,) = _run_pipeline(db, monkeypatch, pipeline, run, connector=connector)
    assert db.get(PipelineRun, run.id).status == "success", db.get(PipelineRun, run.id).error_log
    assert loaded == rows
    connector.pull_full.assert_not_called()
    snapshot = db.query(DatasetVersion).join(Dataset, Dataset.id == DatasetVersion.dataset_id).filter(
        Dataset.resource_key == "orders").one()
    assert snapshot.format == "jsonl" and snapshot.rowcount == 1


def test_empty_sql_table_produces_a_complete_zero_row_artifact(db, storage, monkeypatch):
    from app.models.processing_artifact import ProcessingArtifact

    connector = MagicMock()
    connector.iter_full.return_value = iter(_batches([], columns=["id", "name"]))
    pipeline = _sql_pipeline(db)
    run = _new_run(db, pipeline.id, "run-1")
    _run_pipeline(db, monkeypatch, pipeline, run, connector=connector)
    assert db.get(PipelineRun, run.id).status == "success", db.get(PipelineRun, run.id).error_log
    snapshot = db.query(DatasetVersion).join(Dataset, Dataset.id == DatasetVersion.dataset_id).filter(
        Dataset.resource_key == "orders").one()
    assert (snapshot.rowcount, snapshot.schema_json["columns"]) == (0, ["id", "name"])
    artifact = db.query(ProcessingArtifact).filter_by(dataset_version_id=snapshot.id).one()
    assert artifact.status == "complete"
    assert artifact.coverage == {"unit": "record", "total": 0, "processed": 0, "failed": 0, "skipped": 0}


# ── 评审修复 ──────────────────────────────────────────────────────────────

def test_memoryview_values_round_trip_as_bytes():
    data, schema = encode_records([{"blob": memoryview(b"\x00\xffab")}, {"blob": bytearray(b"z")}])
    assert schema["types"] == {"blob": "bytes"}
    version = DatasetVersion(id="v", dataset_id="d", version_no=1, storage_uri="s3://b/k",
                             format="jsonl", schema_json=schema)
    storage = MemoryStorage()
    storage.objects["s3://b/k"] = data
    (batch,) = iter_dataset_records(version, storage)
    assert batch.rows == [{"blob": b"\x00\xffab"}, {"blob": b"z"}]


def test_mixed_type_columns_are_not_coerced():
    from app.services.ingestion.records import decode_jsonl

    rows = [{"v": Decimal("1.5")}, {"v": "abc"}, {"d": datetime(2026, 1, 1, 9, 0)}, {"d": date(2026, 1, 2)}]
    data, schema = encode_records(rows)
    assert "types" not in schema
    assert decode_jsonl(data, {"v": "decimal"}) [1] == {"v": "abc"}  # 解码失败时保留原字符串


def test_preview_returns_json_safe_values(db, storage):
    data, schema = encode_records([{"amount": Decimal("1.50"), "at": datetime(2026, 1, 1, tzinfo=timezone.utc),
                                    "blob": b"\xff\x00", "attrs": {"k": 1}}])
    version = _version(db, storage, data, format="jsonl", schema_json=schema)
    rows = DatasetService(db, storage=storage).preview(version.dataset_id, version.version_no)
    assert rows == [{"amount": "1.50", "at": "2026-01-01T00:00:00+00:00", "blob": "<2 bytes>", "attrs": {"k": 1}}]
    from fastapi.encoders import jsonable_encoder
    jsonable_encoder(rows)


def test_reused_artifact_gives_the_same_rows_as_the_first_run(db, storage, monkeypatch):
    import openpyxl

    book = openpyxl.Workbook()
    book.active.append(["id", "at"])
    book.active.append([1, datetime(2024, 1, 1, 10, 0)])
    raw = io.BytesIO()
    book.save(raw)
    _, _, pipeline = _file_pipeline(db, storage, raw.getvalue(), fmt="xlsx")
    (first,) = _run_pipeline(db, monkeypatch, pipeline, _new_run(db, pipeline.id, "run-1"))
    (second,) = _run_pipeline(db, monkeypatch, pipeline, _new_run(db, pipeline.id, "run-2"))
    assert first == second == [{"id": 1, "at": datetime(2024, 1, 1, 10, 0)}]


def test_typed_rows_in_split_tables_do_not_break_the_run(db, storage, monkeypatch):
    from app.tasks.v2 import pipeline_run as pipeline_module

    rows = [{"id": 1, "amount": Decimal("9.99"), "seen_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}]
    connector = MagicMock()
    connector.iter_full.return_value = iter(_batches(rows))
    pipeline = _sql_pipeline(db)
    run = _new_run(db, pipeline.id, "run-1")

    def split(route, context, data):
        context.meta["split_tables"] = {"orders": data}
        return data, context

    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db.get_bind()))
    monkeypatch.setattr(pipeline_module, "_execute_route", split)
    monkeypatch.setattr(pipeline_module, "get_connector", lambda kind, config: connector)
    pipeline_module.pipeline_run_task.run(pipeline.id, run.id)
    db.expire_all()
    persisted = db.get(PipelineRun, run.id)
    assert persisted.status == "success", persisted.error_log
