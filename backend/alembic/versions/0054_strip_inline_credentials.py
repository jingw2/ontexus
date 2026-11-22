"""Remove plaintext credentials from legacy inline MongoDB/REST pipeline nodes.

Revision ID: 0054_strip_inline_credentials
Revises: 0053_source_access_grants
Create Date: 2026-11-22

Builder-era MongoDB/REST connector nodes stored their URI and headers inside
the pipeline definition. Those nodes can no longer be saved or run (the API
already masks them on read), but the plaintext stayed in the database. This
migration reduces each such node's config to its source type plus a
`credentials_removed` marker, in both `v2_pipelines` and
`v2_pipeline_versions`. The removed values cannot be restored: downgrade
leaves the stripped definitions in place. Re-create the source as a Connection,
whose config is stored encrypted.
"""
import json

from alembic import op
import sqlalchemy as sa

revision = "0054_strip_inline_credentials"
down_revision = "0053_source_access_grants"
branch_labels = None
depends_on = None

_INLINE_SOURCE_TYPES = {"mongo", "mongodb", "rest", "rest_api"}


def _strip(definition):
    if isinstance(definition, str):
        definition = json.loads(definition)
    if not isinstance(definition, dict) or not isinstance(definition.get("nodes"), list):
        return None
    changed = False
    for node in definition["nodes"]:
        if not isinstance(node, dict) or node.get("type") != "connector":
            continue
        config = node.get("config")
        if not isinstance(config, dict):
            continue
        source_type = config.get("source_type")
        if str(source_type or "").strip().lower() not in _INLINE_SOURCE_TYPES:
            continue
        stripped = {"source_type": source_type, "credentials_removed": True}
        if config != stripped:
            node["config"] = stripped
            changed = True
    return definition if changed else None


def upgrade() -> None:
    bind = op.get_bind()
    for table in ("v2_pipelines", "v2_pipeline_versions"):
        rows = bind.execute(sa.text(f"SELECT id, definition FROM {table} WHERE definition IS NOT NULL")).all()
        for row_id, definition in rows:
            stripped = _strip(definition)
            if stripped is not None:
                bind.execute(
                    sa.text(f"UPDATE {table} SET definition = :d WHERE id = :id").bindparams(
                        sa.bindparam("d", type_=sa.JSON)),
                    {"d": stripped, "id": row_id},
                )


def downgrade() -> None:
    # 删除的凭据无法恢复；保持已清理的定义不变
    pass
