"""S1 T01：版本摘要覆盖完整内容；存储键不随版本号复用；SQL 来源按连接 + resource_key 识别"""
import io

import pytest

from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset, DatasetVersion
from app.services.ingestion.versioning import hash_content
from app.services.v2.dataset_service import DatasetService


class MemoryStorage:
    def __init__(self, fail=False):
        self.objects = {}
        self.fail = fail

    def put_bytes(self, bucket, key, data, content_type="application/octet-stream"):
        if self.fail:
            raise RuntimeError("storage down")
        uri = f"s3://{bucket}/{key}"
        assert uri not in self.objects, "storage key reused"
        self.objects[uri] = data
        return uri

    def get_object(self, uri):
        return self.objects[uri]


def test_tail_changes_digest():
    a = hash_content(io.BytesIO(b"x" * 1024 + b"A"))
    b = hash_content(io.BytesIO(b"x" * 1024 + b"B"))
    assert a[0] != b[0]
    assert len(a[0]) == 64 and a[1] == 1025


def test_hash_content_reads_past_one_chunk():
    data = bytes(range(256)) * 20000  # 5 MB，跨越多个读取块
    import hashlib
    assert hash_content(io.BytesIO(data)) == (hashlib.sha256(data).hexdigest(), len(data))


def test_version_records_full_digest_size_and_status(db):
    svc = DatasetService(db, storage=MemoryStorage())
    ds = svc.create_dataset("orders", "structured")
    head = b"h" * 4096
    v1 = svc.create_version(ds.id, head + b"tail-A")
    v2 = svc.create_version(ds.id, head + b"tail-B")
    assert v1.content_sha256 != v2.content_sha256
    assert len(v1.content_sha256) == 64
    assert (v1.byte_size, v1.digest_status) == (4102, "verified")
    assert v1.checksum == v1.content_sha256


def test_storage_key_is_the_version_id_not_the_number(db):
    storage = MemoryStorage()
    svc = DatasetService(db, storage=storage)
    ds = svc.create_dataset("orders", "structured")
    v1 = svc.create_version(ds.id, b"a")
    assert v1.storage_uri == f"s3://raw-datasets/datasets/{ds.id}/{v1.id}/data.bin"
    # 版本号回退（例如删掉了最新版本）也不会覆盖已有对象
    db.delete(v1)
    db.commit()
    v_again = svc.create_version(ds.id, b"b")
    assert v_again.version_no == 1 and v_again.storage_uri != v1.storage_uri


def test_storage_failure_creates_no_version(db):
    svc = DatasetService(db, storage=MemoryStorage(fail=True))
    ds = svc.create_dataset("orders", "structured")
    with pytest.raises(RuntimeError):
        svc.create_version(ds.id, b"a")
    db.rollback()
    assert db.query(DatasetVersion).filter_by(dataset_id=ds.id).count() == 0
    assert db.get(Dataset, ds.id).latest_version_id is None


def test_version_keeps_its_own_format_and_schema(db):
    svc = DatasetService(db, storage=MemoryStorage())
    ds = svc.create_dataset("orders", "structured")
    v1 = svc.create_version(ds.id, b"id\n1\n", format="csv", schema_json={"columns": ["id"]})
    v2 = svc.create_version(ds.id, b"id,name\n1,a\n", format="csv", schema_json={"columns": ["id", "name"]})
    db.refresh(v1)
    assert v1.schema_json == {"columns": ["id"]} and v2.schema_json == {"columns": ["id", "name"]}
    assert v1.format == "csv"


def test_sql_dataset_is_found_by_resource_key_not_display_name(db):
    from app.tasks.v2.pipeline_run import _existing_database_dataset

    db.add(Connection(id="conn-1", name="erp", kind="postgres", config={}))
    db.commit()
    svc = DatasetService(db, storage=MemoryStorage())
    ds = svc.create_dataset("public.orders", "structured", connection_id="conn-1", resource_key="public.orders")
    ds.name = "订单（展示名）"
    db.commit()
    assert _existing_database_dataset(db, "conn-1", "public.orders").id == ds.id
    assert _existing_database_dataset(db, "conn-1", "订单（展示名）") is None


def test_refresh_resolves_dataset_by_resource_key(db):
    from app.services.v2.incremental.polling import _resolve_dataset

    db.add(Connection(id="conn-1", name="erp", kind="postgres", config={}))
    db.commit()
    ds = DatasetService(db, storage=MemoryStorage()).create_dataset(
        "renamed", "structured", connection_id="conn-1", resource_key="public.orders")
    assert _resolve_dataset(db, source_id="conn-1", resource="public.orders", connection=None).id == ds.id
    created = _resolve_dataset(db, source_id="conn-1", resource="public.items", connection=None)
    assert created.resource_key == "public.items"


def test_object_is_written_before_the_dataset_row_is_locked(db, monkeypatch):
    """上传不在行锁内进行：并发写入同一数据集时，只有分配版本号和插入需要排队"""
    events = []
    storage = MemoryStorage()
    put = storage.put_bytes
    storage.put_bytes = lambda *a, **k: events.append("upload") or put(*a, **k)
    svc = DatasetService(db, storage=storage)
    ds = svc.create_dataset("orders", "structured")
    from sqlalchemy.orm import Query
    original = Query.with_for_update
    monkeypatch.setattr(Query, "with_for_update",
                        lambda self, *a, **k: events.append("lock") or original(self, *a, **k))
    svc.create_version(ds.id, b"a")
    assert events == ["upload", "lock"]
