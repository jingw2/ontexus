"""SourceAccessGrant：连接 / 数据源的显式授权（设计 §4.1 v2.1 决定）

一条 grant 恰好指向一个 Connection 或一个 Dataset，授权对象是单个用户或一个
角色（viewer|editor|admin，只对同安全域的用户生效）。能力取 `read|manage`；
有效能力按命中 grant 取并集后再受角色上限约束，每次访问时由
`app.services.source_access` 计算。`slot_key` 保证每个 (目标, 对象) 只有一行，
撤销后可重新激活。
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class SourceAccessGrant(Base):
    __tablename__ = "source_access_grants"
    __table_args__ = (
        CheckConstraint("(connection_id IS NULL) <> (dataset_id IS NULL)", name="ck_source_access_grants_target"),
        CheckConstraint("(subject_user_id IS NULL) <> (subject_role IS NULL)", name="ck_source_access_grants_subject"),
        CheckConstraint(
            "subject_role IS NULL OR subject_role IN ('viewer', 'editor', 'admin')",
            name="ck_source_access_grants_role",
        ),
        CheckConstraint("status IN ('active', 'revoked')", name="ck_source_access_grants_status"),
        CheckConstraint("revision > 0", name="ck_source_access_grants_revision"),
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_from < valid_until",
            name="ck_source_access_grants_validity",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    connection_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("v2_connections.id", ondelete="CASCADE"), nullable=True)
    dataset_id: Mapped[str | None] = mapped_column(
        String, ForeignKey("v2_datasets.id", ondelete="CASCADE"), nullable=True)
    subject_user_id: Mapped[str | None] = mapped_column(String, ForeignKey("users.id"), nullable=True)
    subject_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    security_domain_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("security_domains.id", ondelete="RESTRICT"), nullable=False)
    capabilities: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    revision: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str] = mapped_column(String(36), nullable=False)
    revoked_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    slot_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
