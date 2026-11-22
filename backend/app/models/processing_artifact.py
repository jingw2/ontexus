"""ProcessingArtifact：一个输入版本经某个处理器得到的产物（设计 §4.2）

records 产物是 JSONL 记录 + 独立的 provenance JSONL（按 ordinal 对应输入位置）。
complete 产物按 (dataset_version_id, processor_version, config_hash, output_kind) 唯一、
不原地重写；之后的运行直接复用并在 PipelineRun.stats.artifact_ids 里引用，
不改变产物最初的 pipeline_run_id。partial / failed 不占用这个缓存键。
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Index, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ProcessingArtifact(Base):
    __tablename__ = "processing_artifacts"
    __table_args__ = (
        CheckConstraint("output_kind IN ('records', 'elements')", name="ck_processing_artifacts_output_kind"),
        CheckConstraint("status IN ('complete', 'partial', 'failed')", name="ck_processing_artifacts_status"),
        Index(
            "uq_processing_artifacts_complete_cache_key",
            "dataset_version_id", "processor_version", "config_hash", "output_kind",
            unique=True,
            postgresql_where=text("status = 'complete'"),
            sqlite_where=text("status = 'complete'"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    dataset_version_id: Mapped[str] = mapped_column(
        String, ForeignKey("v2_dataset_versions.id", ondelete="CASCADE"), nullable=False)
    pipeline_run_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("v2_pipeline_runs.id", ondelete="SET NULL"), nullable=True)
    processor_version: Mapped[str] = mapped_column(String(100), nullable=False)
    config_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    output_kind: Mapped[str] = mapped_column(String(20), nullable=False)
    storage_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    provenance_uri: Mapped[str | None] = mapped_column(Text, nullable=True)
    # records 产物的列顺序与需要还原的列类型；复用时按它解码，和首次运行得到同样的值
    record_schema: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    # {"unit", "total", "processed", "failed", "skipped"}；总量未知时 total 为 null，不能写成 100%
    coverage: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    quality: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
