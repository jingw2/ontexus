import uuid
from datetime import datetime, timezone
from sqlalchemy import String, DateTime, JSON, Integer, BigInteger, ForeignKey, Index, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base

class Dataset(Base):
    __tablename__ = "v2_datasets"
    __table_args__ = (Index("ix_v2_datasets_connection_resource_key", "source_connection_id", "resource_key"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    source_connection_id: Mapped[str | None] = mapped_column(String, ForeignKey("v2_connections.id"), nullable=True)
    kind: Mapped[str] = mapped_column(String(30), nullable=False)  # structured|semi|unstructured
    # 连接来源的规范资源标识（SQL 为 schema.table）；按它而不是展示名查找来源数据集
    resource_key: Mapped[str | None] = mapped_column(String(500), nullable=True)
    schema_json: Mapped[dict] = mapped_column(JSON, nullable=True)
    latest_version_id: Mapped[str | None] = mapped_column(String, nullable=True)
    # Resource-level refresh mode/cursor contract override (Task 6); falls
    # back to the owning Connection's default when unset. Not enforced by a
    # DB constraint — see Connection.refresh_policy for rationale.
    refresh_policy: Mapped[str | None] = mapped_column(String(20), nullable=True)
    cursor_contract: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # 访问控制见 app.services.source_access：inherit 用连接的能力，restricted
    # 取连接与本数据集 grant 的交集；Pipeline 产出的数据集按其 Pipeline 的输入派生。
    security_domain_id: Mapped[str | None] = mapped_column(String(36), ForeignKey("security_domains.id"), nullable=True)
    lifecycle_state: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    access_mode: Mapped[str] = mapped_column(String(20), nullable=False, default="inherit")
    created_by: Mapped[str | None] = mapped_column(String, ForeignKey("users.id"), nullable=True)
    produced_by_pipeline_id: Mapped[str | None] = mapped_column(String, ForeignKey("v2_pipelines.id"), nullable=True)
    # 产出这份数据时实际读取的输入 Dataset id；访问判定只看它，不看 Pipeline 之后被改成什么
    produced_from: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

class DatasetVersion(Base):
    __tablename__ = "v2_dataset_versions"
    __table_args__ = (UniqueConstraint("dataset_id", "version_no", name="uq_v2_dataset_versions_dataset_version_no"),)

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    dataset_id: Mapped[str] = mapped_column(String, ForeignKey("v2_datasets.id", ondelete="CASCADE"), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    rowcount: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    storage_uri: Mapped[str | None] = mapped_column(Text, nullable=True)  # MinIO s3://bucket/key
    checksum: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 完整内容的 SHA256 与字节数；迁移前的版本只有前 1024 字节的旧 checksum，标记为 legacy_unknown
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    byte_size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    digest_status: Mapped[str] = mapped_column(String(20), nullable=False, default="legacy_unknown")
    format: Mapped[str | None] = mapped_column(String(30), nullable=True)
    # 这个版本自己的结构；Dataset.schema_json 只是最新状态的投影
    schema_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_by: Mapped[str | None] = mapped_column(String, ForeignKey("users.id"), nullable=True)
    refresh_run_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    source_cursor: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    observed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))

class MediaItem(Base):
    __tablename__ = "v2_media_items"

    id: Mapped[str] = mapped_column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    dataset_version_id: Mapped[str] = mapped_column(String, ForeignKey("v2_dataset_versions.id", ondelete="CASCADE"), nullable=False)
    media_type: Mapped[str] = mapped_column(String(20), nullable=False)  # pdf|docx|image|audio
    storage_uri: Mapped[str] = mapped_column(Text, nullable=False)
    ocr_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending|processing|done|failed
    ocr_result_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
