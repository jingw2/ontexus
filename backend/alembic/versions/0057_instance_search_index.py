"""Lexical search indexes for EntityInstance retrieval.

Revision ID: 0057_instance_search_index
Revises: 0056_processing_artifacts
Create Date: 2026-11-27

The query tool now ranks instance rows with pg_trgm word similarity plus
full-text rank instead of only an unranked ILIKE scan. Both expressions are
indexed here. PostgreSQL only; SQLite keeps the ILIKE path.
"""
from alembic import op

revision = "0057_instance_search_index"
down_revision = "0056_processing_artifacts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    # Schema-isolated test runs put the ambient search_path on a disposable
    # schema; an unqualified CREATE EXTENSION would install pg_trgm there and
    # every later schema would fail to resolve gin_trgm_ops.
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm SCHEMA public")
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_entity_instances_row_data_trgm "
        "ON entity_instances USING GIN ((row_data::text) gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_entity_instances_row_data_fts "
        "ON entity_instances USING GIN (to_tsvector('simple', row_data::text))"
    )


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP INDEX IF EXISTS ix_entity_instances_row_data_fts")
    op.execute("DROP INDEX IF EXISTS ix_entity_instances_row_data_trgm")
