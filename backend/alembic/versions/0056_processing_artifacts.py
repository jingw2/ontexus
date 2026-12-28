"""Processing artifacts: complete records of an input version plus provenance.

Revision ID: 0056_processing_artifacts
Revises: 0055_dataset_version_integrity
Create Date: 2026-11-22

A pipeline run now reads every record of its input version (no preview cap)
and stores them as a `records` artifact: JSONL records plus a separate
provenance JSONL keyed by ordinal. A complete artifact is unique per
`(dataset_version_id, processor_version, config_hash, output_kind)`, so a later
run on the same version reuses it; partial and failed attempts do not take
that key. New table only; no existing data changes.
"""
from alembic import op
import sqlalchemy as sa

revision = "0056_processing_artifacts"
down_revision = "0055_dataset_version_integrity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "processing_artifacts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("dataset_version_id", sa.String(36),
                  sa.ForeignKey("v2_dataset_versions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pipeline_run_id", sa.String(36),
                  sa.ForeignKey("v2_pipeline_runs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("processor_version", sa.String(100), nullable=False),
        sa.Column("config_hash", sa.String(64), nullable=False),
        sa.Column("output_kind", sa.String(20), nullable=False),
        sa.Column("storage_uri", sa.Text(), nullable=True),
        sa.Column("provenance_uri", sa.Text(), nullable=True),
        sa.Column("record_schema", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("coverage", sa.JSON(), nullable=True),
        sa.Column("quality", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("output_kind IN ('records', 'elements')", name="ck_processing_artifacts_output_kind"),
        sa.CheckConstraint("status IN ('complete', 'partial', 'failed')", name="ck_processing_artifacts_status"),
    )
    op.create_index(
        "uq_processing_artifacts_complete_cache_key", "processing_artifacts",
        ["dataset_version_id", "processor_version", "config_hash", "output_kind"],
        unique=True,
        postgresql_where=sa.text("status = 'complete'"),
        sqlite_where=sa.text("status = 'complete'"),
    )


def downgrade() -> None:
    op.drop_index("uq_processing_artifacts_complete_cache_key", table_name="processing_artifacts")
    op.drop_table("processing_artifacts")
