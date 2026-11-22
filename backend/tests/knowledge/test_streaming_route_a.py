"""S1 T03（第二步）：A 路线逐批执行，内存不随行数增长；全局去重跨批次成立；宽表拆分超出上限时明确失败"""
import csv
import importlib.util
import os
import shutil
import tracemalloc
from pathlib import Path

import pytest
from sqlalchemy.orm import sessionmaker

from app.models.v2.dataset import DatasetVersion
from app.models.v2.pipeline import Pipeline, PipelineRun
from app.services.v2.dataset_service import DatasetService

KNOWLEDGE = Path(__file__).resolve().parents[3] / "test_data" / "knowledge"


class DiskStorage:
    """落盘的对象存储替身：支持按文件上传/下载，内存里不留对象内容"""

    def __init__(self, root: Path):
        self.root = root

    def _path(self, uri):
        return self.root / uri.removeprefix("s3://")

    def put_file(self, bucket, key, path, content_type="application/octet-stream"):
        uri = f"s3://{bucket}/{key}"
        target = self._path(uri)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, target)
        return uri

    def put_bytes(self, bucket, key, data, content_type="application/octet-stream"):
        uri = f"s3://{bucket}/{key}"
        target = self._path(uri)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return uri

    def download_file(self, uri, path):
        shutil.copyfile(self._path(uri), path)

    def get_object(self, uri):
        return self._path(uri).read_bytes()


@pytest.fixture
def storage(tmp_path, monkeypatch):
    storage = DiskStorage(tmp_path / "objects")
    monkeypatch.setattr("app.services.v2.dataset_service.get_storage_service", lambda: storage)
    monkeypatch.setattr("app.database.SessionLocal", None)
    return storage


def _csv_file(path: Path, n: int, duplicate_every: int = 0) -> Path:
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "customer", "amount", "note"])
        for i in range(1, n + 1):
            row_id = i - 1 if duplicate_every and i % duplicate_every == 0 else i  # 与上一行完全相同
            writer.writerow([row_id, f"Customer {row_id % 997}", f"{row_id * 1.25:.2f}", "x" * 40])
    return path


def _pipeline_from_file(db, storage, path: Path, spec=None):
    svc = DatasetService(db, storage=storage)
    ds = svc.create_dataset("orders", "structured")
    svc.create_version_from_file(ds.id, path, format="csv")
    pipeline = Pipeline(id=f"pl-{ds.id[:8]}", name="orders pipeline", route="A", spec=spec or {}, status="active",
                        source_dataset_id=ds.id)
    run = PipelineRun(id=f"run-{ds.id[:8]}", pipeline_id=pipeline.id, status="pending")
    db.add_all([pipeline, run])
    db.commit()
    return pipeline, run


def _run(db, monkeypatch, pipeline, run):
    from app.tasks.v2 import pipeline_run as pipeline_module

    monkeypatch.setattr("app.database.SessionLocal", sessionmaker(bind=db.get_bind()))
    pipeline_module.pipeline_run_task.run(pipeline.id, run.id)
    db.expire_all()
    return db.get(PipelineRun, run.id)


def _curated_rows(db, storage, run) -> list[dict]:
    version = db.get(DatasetVersion, run.dataset_version_id)
    return list(csv.DictReader(storage.get_object(version.storage_uri).decode().splitlines()))


def _peak_bytes(db, storage, monkeypatch, tmp_path, n):
    path = _csv_file(tmp_path / f"orders-{n}.csv", n, duplicate_every=50)
    pipeline, run = _pipeline_from_file(db, storage, path)
    tracemalloc.start()
    persisted = _run(db, monkeypatch, pipeline, run)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    assert persisted.status == "success", persisted.error_log
    assert persisted.stats["rows_in"] == n
    assert persisted.stats["rows_out"] == n - n // 50
    return peak


def test_route_a_peak_memory_does_not_grow_with_row_count(db, storage, monkeypatch, tmp_path):
    small = _peak_bytes(db, storage, monkeypatch, tmp_path, 20_000)
    large = _peak_bytes(db, storage, monkeypatch, tmp_path, 80_000)
    # 整份数据放在内存里时 4 倍行数约等于 4 倍峰值；逐批执行时峰值基本不变
    assert large < small * 1.5, (small, large)


def test_global_dedup_holds_across_batch_boundaries(db, storage, monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("knowledge_generate", KNOWLEDGE / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.generate(tmp_path / "inputs")
    pipeline, run = _pipeline_from_file(db, storage, tmp_path / "inputs" / "orders_duplicates.csv")
    persisted = _run(db, monkeypatch, pipeline, run)
    assert persisted.status == "success", persisted.error_log
    rows = _curated_rows(db, storage, persisted)
    assert len(rows) == 2000
    assert sum(1 for r in rows if r["order_id"] == "501") == 1
    assert persisted.stats["meta"]["outputs"][0]["meta"]["rows_before"] == 2001


def test_wide_table_split_over_the_in_memory_limit_fails_explicitly(db, storage, monkeypatch, tmp_path):
    from app.tasks.v2 import pipeline_run as pipeline_module

    monkeypatch.setattr(pipeline_module, "IN_MEMORY_ROW_LIMIT", 100)
    path = _csv_file(tmp_path / "wide.csv", 101)
    pipeline, run = _pipeline_from_file(
        db, storage, path, spec={"wide_table_split": {"split_config": {"t": ["id", "customer"]}}})
    persisted = _run(db, monkeypatch, pipeline, run)
    assert persisted.status == "failed"
    assert "ROW_LIMIT_EXCEEDED" in persisted.error_log


def test_temporary_files_are_removed_after_the_run(db, storage, monkeypatch, tmp_path):
    import tempfile

    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    path = _csv_file(tmp_path / "orders.csv", 2500)
    pipeline, run = _pipeline_from_file(db, storage, path)
    assert _run(db, monkeypatch, pipeline, run).status == "success"
    assert os.listdir(work) == []


def test_batched_output_matches_the_in_memory_curated_csv(tmp_path):
    """可空的 bytes / 日期时间列：逐批落盘的输出和整份内存处理写出的 CSV 完全一样（bytes 只给长度）"""
    from datetime import datetime

    from app.services.v2.pipeline.base import PipelineContext
    from app.tasks.v2.pipeline_run import _run_source_route

    rows = [
        {"id": 1, "blob": b"\x00\x01secret", "seen_at": None},
        {"id": 2, "blob": None, "seen_at": datetime(2024, 1, 1, 10, 0)},
        {"id": 3, "blob": b"xyz", "seen_at": datetime(2024, 1, 2, 10, 0)},
    ]

    def curated_csv(route_rows, batched):
        ctx = PipelineContext(dataset_id="d", version_no=1, route="A", spec={})
        if batched:
            output = _run_source_route("A", ctx, iter(route_rows), tmp_path)
        else:
            from app.services.ingestion.outputs import RunOutput
            from app.tasks.v2.pipeline_run import _execute_route

            data, _ = _execute_route("A", ctx, list(route_rows))
            output = RunOutput.from_rows(data)
        path = tmp_path / f"out-{batched}.csv"
        output.write_csv(path)
        return path.read_text()

    batched = curated_csv([dict(r) for r in rows], batched=True)
    assert batched == curated_csv([dict(r) for r in rows], batched=False)
    assert "<8 bytes>" in batched and "c2VjcmV0" not in batched
