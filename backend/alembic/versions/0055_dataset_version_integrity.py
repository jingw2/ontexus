"""Full-content digests, per-version schema and unique version numbers.

Revision ID: 0055_dataset_version_integrity
Revises: 0054_strip_inline_credentials
Create Date: 2026-11-22

`v2_dataset_versions` gains `content_sha256`, `byte_size`, `digest_status`,
`format`, `schema_json` and `created_by`. Existing versions only have the old
`checksum` (a 16-character hash of the first 1024 bytes), which is kept as is;
they are marked `digest_status = 'legacy_unknown'`. `(dataset_id, version_no)`
becomes unique. If duplicate version numbers already exist, the upgrade stops
and lists them instead of deleting anything: an operator has to decide which
copy is referenced.

`v2_datasets.resource_key` is the canonical resource of a connection source
(for SQL, the validated `schema.table`). Connection datasets are backfilled
from their name, which was the resource until now.
"""
from alembic import op
import sqlalchemy as sa

revision = "0055_dataset_version_integrity"
down_revision = "0054_strip_inline_credentials"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    duplicates = bind.execute(sa.text(
        "SELECT dataset_id, version_no, COUNT(*) FROM v2_dataset_versions "
        "GROUP BY dataset_id, version_no HAVING COUNT(*) > 1 ORDER BY dataset_id, version_no"
    )).fetchall()
    if duplicates:
        listing = "; ".join(f"dataset {d} version {v} x{n}" for d, v, n in duplicates)
        raise RuntimeError(
            "DUPLICATE_DATASET_VERSION_NO: resolve these before upgrading "
            f"(nothing was changed): {listing}"
        )

    with op.batch_alter_table("v2_dataset_versions") as batch:
        batch.add_column(sa.Column("content_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("byte_size", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("digest_status", sa.String(20), nullable=False,
                                   server_default="legacy_unknown"))
        batch.add_column(sa.Column("format", sa.String(30), nullable=True))
        batch.add_column(sa.Column("schema_json", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("created_by", sa.String(36), nullable=True))
        batch.create_foreign_key("fk_v2_dataset_versions_created_by", "users", ["created_by"], ["id"])
        batch.create_unique_constraint("uq_v2_dataset_versions_dataset_version_no", ["dataset_id", "version_no"])

    with op.batch_alter_table("v2_datasets") as batch:
        batch.add_column(sa.Column("resource_key", sa.String(500), nullable=True))
        batch.create_index("ix_v2_datasets_connection_resource_key", ["source_connection_id", "resource_key"])
    bind.execute(sa.text(
        "UPDATE v2_datasets SET resource_key = name WHERE source_connection_id IS NOT NULL"
    ))


def downgrade() -> None:
    with op.batch_alter_table("v2_datasets") as batch:
        batch.drop_index("ix_v2_datasets_connection_resource_key")
        batch.drop_column("resource_key")
    with op.batch_alter_table("v2_dataset_versions") as batch:
        batch.drop_constraint("uq_v2_dataset_versions_dataset_version_no", type_="unique")
        batch.drop_constraint("fk_v2_dataset_versions_created_by", type_="foreignkey")
        for column in ("created_by", "schema_json", "format", "digest_status", "byte_size", "content_sha256"):
            batch.drop_column(column)
