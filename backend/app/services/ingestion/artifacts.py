"""records 产物：一个输入版本的完整记录 + 独立的 provenance（设计 §4.2，S1 T03）"""
from __future__ import annotations

import hashlib
import json
import uuid
from pathlib import Path
from typing import Iterator

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.processing_artifact import ProcessingArtifact
from app.services.ingestion.records import RecordWriter, iter_dataset_records, iter_jsonl_file
from app.services.ingestion.storage_io import download_file, put_file

RECORDS_PROCESSOR = "records-v1"
# 读取记录目前没有可配置项；有了以后把它们放进这里，缓存键随之变化
RECORDS_CONFIG_HASH = hashlib.sha256(json.dumps({"reader": RECORDS_PROCESSOR}).encode()).hexdigest()


def _complete_records(db: Session, version_id: str) -> ProcessingArtifact | None:
    return db.query(ProcessingArtifact).filter_by(
        dataset_version_id=version_id, processor_version=RECORDS_PROCESSOR,
        config_hash=RECORDS_CONFIG_HASH, output_kind="records", status="complete",
    ).one_or_none()


def open_records(db: Session, storage, version, *, pipeline_run_id: str | None,
                 workdir: Path) -> tuple[ProcessingArtifact, Iterator[list[dict]]]:
    """返回该版本的 complete records 产物，以及逐批读取其记录的迭代器。
    已有则复用，不重新解析也不重写；没有就逐批读取版本，写出记录和 provenance 两个文件后上传。
    记录文件留在 workdir 里供迭代读取，内存里只有当前批次"""
    workdir = Path(workdir)
    records_path = workdir / f"records-{uuid.uuid4().hex}.jsonl"
    existing = _complete_records(db, version.id)
    if existing is not None:
        download_file(storage, existing.storage_uri, records_path)
        return existing, _batches(records_path, existing)

    provenance_path = workdir / f"provenance-{uuid.uuid4().hex}.jsonl"
    with open(records_path, "wb") as records_out, open(provenance_path, "wb") as provenance_out:
        writer: RecordWriter | None = None
        for batch in iter_dataset_records(version, storage, workdir=workdir):
            writer = writer or RecordWriter(records_out, list(batch.schema.get("columns") or []))
            for row, origin in zip(batch.rows, batch.provenance):
                provenance_out.write((json.dumps({"ordinal": writer.count, **origin}, ensure_ascii=False)
                                      + "\n").encode())
                writer.write(row)
        writer = writer or RecordWriter(records_out)
    total = writer.count

    artifact_id = str(uuid.uuid4())
    artifact = ProcessingArtifact(
        id=artifact_id, dataset_version_id=version.id, pipeline_run_id=pipeline_run_id,
        processor_version=RECORDS_PROCESSOR, config_hash=RECORDS_CONFIG_HASH, output_kind="records",
        storage_uri=put_file(storage, "raw-datasets", f"artifacts/{artifact_id}/records.jsonl", records_path),
        provenance_uri=put_file(storage, "raw-datasets", f"artifacts/{artifact_id}/provenance.jsonl", provenance_path),
        record_schema=writer.schema,
        status="complete",
        coverage={"unit": "record", "total": total, "processed": total, "failed": 0, "skipped": 0},
    )
    provenance_path.unlink()
    try:
        with db.begin_nested():
            db.add(artifact)
    except IntegrityError:
        # 另一个运行刚为同一版本写完：用它的产物，这次写出的对象不被引用
        existing = _complete_records(db, version.id)
        download_file(storage, existing.storage_uri, records_path)
        return existing, _batches(records_path, existing)
    # 首次运行也从写出的文件读回，和复用时得到的值完全一致
    return artifact, _batches(records_path, artifact)


def _batches(path: Path, artifact: ProcessingArtifact) -> Iterator[list[dict]]:
    yield from iter_jsonl_file(path, (artifact.record_schema or {}).get("types") or {})
    path.unlink(missing_ok=True)
