"""records 产物：一个输入版本的完整记录 + 独立的 provenance（设计 §4.2，S1 T03）"""
from __future__ import annotations

import hashlib
import json
import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.processing_artifact import ProcessingArtifact
from app.services.ingestion.records import decode_jsonl, encode_records, iter_dataset_records

RECORDS_PROCESSOR = "records-v1"
# 读取记录目前没有可配置项；有了以后把它们放进这里，缓存键随之变化
RECORDS_CONFIG_HASH = hashlib.sha256(json.dumps({"reader": RECORDS_PROCESSOR}).encode()).hexdigest()


def _complete_records(db: Session, version_id: str) -> ProcessingArtifact | None:
    return db.query(ProcessingArtifact).filter_by(
        dataset_version_id=version_id, processor_version=RECORDS_PROCESSOR,
        config_hash=RECORDS_CONFIG_HASH, output_kind="records", status="complete",
    ).one_or_none()


def load_records(db: Session, storage, version, *, pipeline_run_id: str | None) -> tuple[ProcessingArtifact, list[dict]]:
    """返回该版本的 complete records 产物及其记录；已有则复用，不重新解析也不重写"""
    existing = _complete_records(db, version.id)
    if existing is not None:
        return existing, _read(storage, existing)

    rows: list[dict] = []
    provenance: list[dict] = []
    columns: list[str] = []
    for batch in iter_dataset_records(version, storage):
        columns = columns or list(batch.schema.get("columns") or [])
        for origin in batch.provenance:
            provenance.append({"ordinal": len(provenance), **origin})
        rows.extend(batch.rows)
    records, record_schema = encode_records(rows, columns=columns)
    sidecar = "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in provenance).encode()

    artifact_id = str(uuid.uuid4())
    artifact = ProcessingArtifact(
        id=artifact_id, dataset_version_id=version.id, pipeline_run_id=pipeline_run_id,
        processor_version=RECORDS_PROCESSOR, config_hash=RECORDS_CONFIG_HASH, output_kind="records",
        storage_uri=storage.put_bytes("raw-datasets", f"artifacts/{artifact_id}/records.jsonl", records),
        provenance_uri=storage.put_bytes("raw-datasets", f"artifacts/{artifact_id}/provenance.jsonl", sidecar),
        record_schema=record_schema,
        status="complete",
        coverage={"unit": "record", "total": len(rows), "processed": len(rows), "failed": 0, "skipped": 0},
    )
    try:
        with db.begin_nested():
            db.add(artifact)
    except IntegrityError:
        # 另一个运行刚为同一版本写完：用它的产物，这次写出的对象不被引用
        existing = _complete_records(db, version.id)
        return existing, _read(storage, existing)
    # 首次运行也走一遍编码再解码，和复用时得到的值完全一致
    return artifact, decode_jsonl(records, record_schema.get("types") or {})


def _read(storage, artifact: ProcessingArtifact) -> list[dict]:
    return decode_jsonl(storage.get_object(artifact.storage_uri), (artifact.record_schema or {}).get("types") or {})
