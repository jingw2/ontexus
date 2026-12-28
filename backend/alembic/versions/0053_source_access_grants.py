"""Explicit source access grants for connections and datasets.

Revision ID: 0053_source_access_grants
Revises: 0052_agent_max_tool_rounds
Create Date: 2026-11-21

Connections and datasets become visible only through an explicit
`source_access_grants` row (a single user, or a role within the source's
security domain). Existing rows cannot have their owner reliably inferred, so
legacy connections and file datasets are quarantined here and nobody sees
them until a same-domain admin claims them (`scripts/source_access_dry_run.py`
lists them first). Datasets under a connection inherit the connection's
access; datasets a successful pipeline run produced are linked to that
pipeline and record the input datasets that run read (`produced_from`), which
is what authorizes them. Sources whose domain cannot be recovered are placed
in the default domain so only that domain's admins can claim them. No grant is
created by this migration.
"""
import json

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0053_source_access_grants"
down_revision = "0052_agent_max_tool_rounds"
branch_labels = None
depends_on = None

DEFAULT_SECURITY_DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


def _lifecycle_columns(table: str) -> None:
    op.add_column(table, sa.Column("security_domain_id", sa.String(36), nullable=True))
    op.create_foreign_key(f"fk_{table}_security_domain", table, "security_domains", ["security_domain_id"], ["id"])
    op.add_column(table, sa.Column("lifecycle_state", sa.String(20), nullable=False, server_default="active"))
    op.create_check_constraint(f"ck_{table}_lifecycle_state", table, "lifecycle_state IN ('active', 'quarantined')")


def upgrade() -> None:
    postgres = op.get_bind().dialect.name == "postgresql"

    _lifecycle_columns("v2_connections")
    _lifecycle_columns("v2_datasets")
    op.add_column("v2_datasets", sa.Column("access_mode", sa.String(20), nullable=False, server_default="inherit"))
    op.create_check_constraint("ck_v2_datasets_access_mode", "v2_datasets", "access_mode IN ('inherit', 'restricted')")
    op.add_column("v2_datasets", sa.Column("created_by", sa.String(36), nullable=True))
    op.create_foreign_key("fk_v2_datasets_created_by", "v2_datasets", "users", ["created_by"], ["id"])
    op.add_column("v2_datasets", sa.Column("produced_by_pipeline_id", sa.String(36), nullable=True))
    op.create_foreign_key(
        "fk_v2_datasets_produced_by_pipeline", "v2_datasets", "v2_pipelines", ["produced_by_pipeline_id"], ["id"])
    op.add_column("v2_datasets", sa.Column("produced_from", sa.JSON(), nullable=True))

    op.create_table(
        "source_access_grants",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("connection_id", sa.String(36), sa.ForeignKey("v2_connections.id", ondelete="CASCADE"), nullable=True),
        sa.Column("dataset_id", sa.String(36), sa.ForeignKey("v2_datasets.id", ondelete="CASCADE"), nullable=True),
        sa.Column("subject_user_id", sa.String(36), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("subject_role", sa.String(20), nullable=True),
        sa.Column("security_domain_id", sa.String(36),
                  sa.ForeignKey("security_domains.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("capabilities", sa.JSON().with_variant(postgresql.JSONB(), "postgresql"), nullable=False),
        sa.Column("revision", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("valid_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(36), nullable=False),
        sa.Column("revoked_by", sa.String(36), nullable=True),
        sa.Column("slot_key", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("slot_key", name="uq_source_access_grants_slot"),
        sa.CheckConstraint("(connection_id IS NULL) <> (dataset_id IS NULL)", name="ck_source_access_grants_target"),
        sa.CheckConstraint("(subject_user_id IS NULL) <> (subject_role IS NULL)", name="ck_source_access_grants_subject"),
        sa.CheckConstraint("subject_role IS NULL OR subject_role IN ('viewer', 'editor', 'admin')",
                           name="ck_source_access_grants_role"),
        sa.CheckConstraint("status IN ('active', 'revoked')", name="ck_source_access_grants_status"),
        sa.CheckConstraint("revision > 0", name="ck_source_access_grants_revision"),
        sa.CheckConstraint("valid_until IS NULL OR valid_from IS NULL OR valid_from < valid_until",
                           name="ck_source_access_grants_validity"),
    )
    op.create_index("ix_source_access_grants_connection", "source_access_grants", ["connection_id"])
    op.create_index("ix_source_access_grants_dataset", "source_access_grants", ["dataset_id"])
    if postgres:
        op.create_check_constraint(
            "ck_source_access_grants_capabilities", "source_access_grants",
            "jsonb_typeof(capabilities) = 'array' AND jsonb_array_length(capabilities) > 0 "
            "AND capabilities <@ '[\"read\", \"manage\"]'::jsonb",
        )
        op.create_check_constraint(
            "ck_source_access_grants_viewer_read_only", "source_access_grants",
            "subject_role IS DISTINCT FROM 'viewer' OR NOT capabilities @> '[\"manage\"]'::jsonb",
        )

    # 存量回填：只根据可靠的事实填写，不发放任何 grant
    op.execute(
        "UPDATE v2_connections SET security_domain_id = COALESCE("
        "(SELECT u.security_domain_id FROM users u WHERE u.id = v2_connections.created_by), "
        f"'{DEFAULT_SECURITY_DOMAIN_ID}'), lifecycle_state = 'quarantined'"
    )
    _backfill_produced_datasets()
    op.execute(
        "UPDATE v2_datasets SET security_domain_id = "
        "(SELECT c.security_domain_id FROM v2_connections c WHERE c.id = v2_datasets.source_connection_id) "
        "WHERE source_connection_id IS NOT NULL"
    )
    op.execute(
        "UPDATE v2_datasets SET access_mode = 'restricted', lifecycle_state = 'quarantined', "
        f"security_domain_id = '{DEFAULT_SECURITY_DOMAIN_ID}' "
        "WHERE source_connection_id IS NULL AND produced_by_pipeline_id IS NULL"
    )


def _json(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _backfill_produced_datasets() -> None:
    """只信成功运行：产出 = stats 里记录的 curated 输出 + 标记为 pipeline_output 的版本；
    输入 = 同一次运行的其余 lineage 版本。找不到输入的产出不标记，按文件数据集隔离待认领。"""
    bind = op.get_bind()
    version_dataset = dict(bind.execute(sa.text("SELECT id, dataset_id FROM v2_dataset_versions")).all())
    lineage: dict[str, list] = {}
    for run_id, version_id, provenance in bind.execute(sa.text(
            "SELECT pipeline_run_id, dataset_version_id, provenance FROM pipeline_run_inputs "
            "ORDER BY pipeline_run_id, input_ordinal")).all():
        lineage.setdefault(run_id, []).append((version_id, _json(provenance) or {}))
    produced: dict[str, tuple[str, list]] = {}
    for run_id, pipeline_id, version_id, stats in bind.execute(sa.text(
            "SELECT id, pipeline_id, dataset_version_id, stats FROM v2_pipeline_runs "
            "WHERE status = 'success' ORDER BY finished_at, created_at")).all():
        stats = _json(stats) or {}
        outputs = set(stats.get("curated_dataset_ids") or []) | {stats.get("curated_dataset_id")}
        outputs |= {version_dataset.get(v) for v, prov in lineage.get(run_id, []) if prov.get("pipeline_output")}
        outputs.discard(None)
        if not outputs and version_id in version_dataset:
            outputs = {version_dataset[version_id]}
        inputs = []
        for v, prov in lineage.get(run_id, []):
            dataset_id = version_dataset.get(v)
            if not prov.get("pipeline_output") and dataset_id and dataset_id not in outputs and dataset_id not in inputs:
                inputs.append(dataset_id)
        if not inputs:
            continue
        for dataset_id in outputs:
            produced[dataset_id] = (pipeline_id, inputs)  # 按完成时间排序，最后一次成功运行为准
    for dataset_id, (pipeline_id, inputs) in produced.items():
        bind.execute(sa.text(
            "UPDATE v2_datasets SET produced_by_pipeline_id = :p, produced_from = :f WHERE id = :d"
        ), {"p": pipeline_id, "f": json.dumps(inputs), "d": dataset_id})


def downgrade() -> None:
    op.drop_table("source_access_grants")
    for name in ("fk_v2_datasets_produced_by_pipeline", "fk_v2_datasets_created_by", "fk_v2_datasets_security_domain"):
        op.drop_constraint(name, "v2_datasets", type_="foreignkey")
    for name in ("ck_v2_datasets_access_mode", "ck_v2_datasets_lifecycle_state"):
        op.drop_constraint(name, "v2_datasets", type_="check")
    for column in ("produced_from", "produced_by_pipeline_id", "created_by", "access_mode", "lifecycle_state",
                   "security_domain_id"):
        op.drop_column("v2_datasets", column)
    op.drop_constraint("fk_v2_connections_security_domain", "v2_connections", type_="foreignkey")
    op.drop_constraint("ck_v2_connections_lifecycle_state", "v2_connections", type_="check")
    op.drop_column("v2_connections", "lifecycle_state")
    op.drop_column("v2_connections", "security_domain_id")
