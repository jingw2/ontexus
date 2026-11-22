"""Dataset CRUD + 版本管理服务 (含 DuckDB 预览)"""
from __future__ import annotations
import io
import json
import uuid
from datetime import datetime, timezone
from sqlalchemy.orm import Session

from app.models.v2.dataset import Dataset, DatasetVersion
from app.schemas.refresh import SourceCursor
from app.services.ingestion.versioning import hash_content
from app.services.storage_service import StorageService, get_storage_service


def _source_cursor_to_json(cursor: SourceCursor | None) -> dict | None:
    if cursor is None:
        return None
    return {
        "source_id": cursor.source_id,
        "resource": cursor.resource,
        "contract": cursor.contract,
        "watermark": cursor.watermark,
        "primary_key": cursor.primary_key,
        "opaque_value": cursor.opaque_value,
        "observed_at": cursor.observed_at.isoformat() if cursor.observed_at else None,
    }


class DatasetService:
    def __init__(self, db: Session, storage: StorageService | None = None):
        self._db = db
        self._storage = storage or get_storage_service()

    def create_dataset(self, name: str, kind: str, connection_id: str | None = None,
                       resource_key: str | None = None) -> Dataset:
        ds = Dataset(name=name, kind=kind, source_connection_id=connection_id, resource_key=resource_key)
        if connection_id:  # 连接下的数据集继承连接的安全域与访问（access_mode=inherit）
            from app.models.v2.connection import Connection
            connection = self._db.get(Connection, connection_id)
            ds.security_domain_id = connection.security_domain_id if connection else None
        self._db.add(ds)
        self._db.commit()
        self._db.refresh(ds)
        return ds

    def create_version(
        self,
        dataset_id: str,
        data: bytes,
        rowcount: int | None = None,
        *,
        refresh_run_id: str | None = None,
        source_cursor: SourceCursor | None = None,
        observed_at: datetime | None = None,
        format: str | None = None,
        schema_json: dict | None = None,
        created_by: str | None = None,
        commit: bool = True,
    ) -> DatasetVersion:
        """将数据存入 MinIO 并创建 DatasetVersion。

        Refresh polling uses ``commit=False`` so the DatasetVersion and its
        PipelineRun stay tentative until the fenced refresh outcome commits.
        The provenance values are attached to the returned version and are
        also passed through the refresh lineage record by the polling service.
        """
        if self._db.get(Dataset, dataset_id) is None:
            raise ValueError(f"Dataset {dataset_id} not found")

        # 存入 MinIO；键用版本 UUID，不依赖版本号，所以上传可以放在行锁之外。
        # 写入失败时直接抛出，不会生成版本；写入成功而事务回滚时会留下未被引用的对象
        content_sha256, byte_size = hash_content(io.BytesIO(data))
        version_id = str(uuid.uuid4())
        key = f"datasets/{dataset_id}/{version_id}/data.bin"
        uri = self._storage.put_bytes("raw-datasets", key, data)

        # 锁住 Dataset 行再分配版本号，并发创建不会拿到同一个编号
        ds = self._db.query(Dataset).filter(Dataset.id == dataset_id).with_for_update().first()
        if not ds:
            raise ValueError(f"Dataset {dataset_id} not found")

        # 确定版本号
        last_ver = self._db.query(DatasetVersion).filter(
            DatasetVersion.dataset_id == dataset_id
        ).order_by(DatasetVersion.version_no.desc()).first()
        version_no = (last_ver.version_no + 1) if last_ver else 1

        ver = DatasetVersion(
            id=version_id,
            dataset_id=dataset_id,
            version_no=version_no,
            rowcount=rowcount,
            storage_uri=uri,
            checksum=content_sha256,
            content_sha256=content_sha256,
            byte_size=byte_size,
            digest_status="verified",
            format=format,
            schema_json=schema_json,
            created_by=created_by,
        )
        # Keep source provenance on the immutable version as well as the
        # refresh lineage rows, so a reloaded DatasetVersion remains
        # self-describing.
        ver.refresh_run_id = refresh_run_id
        ver.source_cursor = _source_cursor_to_json(source_cursor)
        ver.observed_at = observed_at
        self._db.add(ver)
        ds.latest_version_id = ver.id
        self._db.flush()
        if commit:
            self._db.commit()
        self._db.refresh(ver)
        return ver

    def get_dataset(self, dataset_id: str) -> Dataset | None:
        return self._db.query(Dataset).filter(Dataset.id == dataset_id).first()

    def list_datasets(self, kind: str | None = None) -> list[Dataset]:
        q = self._db.query(Dataset)
        if kind:
            q = q.filter(Dataset.kind == kind)
        return q.all()

    def list_versions(self, dataset_id: str) -> list[DatasetVersion]:
        return self._db.query(DatasetVersion).filter(
            DatasetVersion.dataset_id == dataset_id
        ).order_by(DatasetVersion.version_no).all()

    def preview(
        self,
        dataset_id: str,
        version_no: int,
        limit: int | None = 100,
        *,
        version_id: str | None = None,
    ) -> list[dict]:
        """CSV/JSON 数据预览。``limit=None`` 返回完整版本。"""
        query = self._db.query(DatasetVersion).filter(DatasetVersion.dataset_id == dataset_id)
        if version_id is not None:
            query = query.filter(DatasetVersion.id == version_id)
        else:
            query = query.filter(DatasetVersion.version_no == version_no)
        ver = query.first()
        if not ver or not ver.storage_uri:
            return []

        try:
            raw = self._storage.get_object(ver.storage_uri)
            text = raw.decode("utf-8", errors="replace").lstrip("﻿")

            # 检测是否 JSON
            stripped = text.lstrip()
            if stripped.startswith("[") or stripped.startswith("{"):
                import json
                data = json.loads(text)
                if isinstance(data, list):
                    return data[:limit]
                elif isinstance(data, dict):
                    return [data]
                return []

            # 检测是否 Excel (xlsx) 二进制格式
            if raw[:2] == b"PK":
                try:
                    import openpyxl, io
                    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
                    ws = wb.active
                    rows_list = []
                    headers = []
                    for ri, row in enumerate(ws.iter_rows(values_only=True)):
                        if ri == 0:
                            headers = [str(c) if c is not None else f"col_{i}" for i, c in enumerate(row)]
                        else:
                            row_dict = {}
                            for i, val in enumerate(row):
                                if i < len(headers):
                                    row_dict[headers[i]] = val if val is not None else ""
                            rows_list.append(row_dict)
                            if limit is not None and len(rows_list) >= limit:
                                break
                    wb.close()
                    return rows_list
                except Exception:
                    pass

            # 默认 CSV
            import csv, io
            reader = csv.DictReader(io.StringIO(text))
            rows = []
            for i, row in enumerate(reader):
                if limit is not None and i >= limit:
                    break
                rows.append(dict(row))
            return rows
        except Exception:
            return []
