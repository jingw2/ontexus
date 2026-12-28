"""P1C-COMPILER: locked publication compiler and lifecycle transitions.

`compile_ontology_release` runs a locked preflight/compile/insert/pointer/audit
transaction: preflight findings block publication, identical bytes against the
locked latest release return NO_SCHEMA_CHANGE, and a concurrent publish
serializes on the project lock with exactly one release.  `mark_created`
drives draft -> created; arbitrary transitions fail closed.
"""
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import uuid
from urllib.parse import quote

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker


BACKEND_DIR = Path(__file__).resolve().parents[2]
COMPILER = BACKEND_DIR / "app" / "services" / "publication" / "compiler.py"
LIFECYCLE = BACKEND_DIR / "app" / "services" / "publication" / "lifecycle.py"
TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
DEFAULT_DOMAIN = "00000000-0000-0000-0000-000000000001"


def test_p1c_compiler_red_contract():
    missing = [path for path in (COMPILER, LIFECYCLE) if not path.exists()]
    if missing:
        pytest.fail(
            "RED_P1C_COMPILER: publication compiler foundation missing: "
            + ", ".join(str(path.relative_to(BACKEND_DIR)) for path in missing)
        )
    compiler_source = COMPILER.read_text()
    for marker in ("compile_ontology_release", "preflight_ontology", "NoSchemaChange"):
        if marker not in compiler_source:
            pytest.fail(f"RED_P1C_COMPILER: compiler missing {marker}")


def _scoped_url(schema):
    return f"{TEST_DATABASE_URL}?options={quote(f'-csearch_path={schema},public', safe='-=,')}"


def _alembic(schema, *args, check=True):
    return subprocess.run(
        [sys.executable, "scripts/run_migrations.py", *args],
        cwd=BACKEND_DIR,
        env=dict(os.environ, DATABASE_URL=_scoped_url(schema)),
        capture_output=True,
        text=True,
        check=check,
    )


def _fresh_schema():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL required")
    schema = "p1c_compiler_" + uuid.uuid4().hex
    engine = create_engine(TEST_DATABASE_URL)
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    result = _alembic(schema, "upgrade", "0003_publication_governance")
    assert result.returncode == 0, result.stderr
    session_engine = create_engine(_scoped_url(schema))
    Session = sessionmaker(bind=session_engine)
    return Session, session_engine, engine, schema


def _seed(Session):
    from app.services.auth_service import hash_password

    with Session() as session:
        session.execute(text(
            "INSERT INTO users (id, username, email, password_hash, role, is_active, created_at, updated_at, security_domain_id) "
            "VALUES (:id, :username, :email, :password_hash, 'editor', true, now(), now(), :domain)"
        ), {"id": str(uuid.uuid4()), "username": "compiler-" + uuid.uuid4().hex[:8],
            "email": "compiler@example.com", "password_hash": hash_password("pass123"), "domain": DEFAULT_DOMAIN})
        actor_id = session.execute(text("SELECT id FROM users WHERE username LIKE 'compiler-%' ORDER BY created_at DESC LIMIT 1")).scalar_one()
        session.execute(text(
            "INSERT INTO ontology_projects (id, name, domain, version, status, created_by, created_at, updated_at, security_domain_id, working_revision) "
            "VALUES (:id, :name, 'test', 'v0.1', 'created', :creator, now(), now(), :domain, 1)"
        ), {"id": str(uuid.uuid4()), "name": "Compiler " + uuid.uuid4().hex[:8], "creator": actor_id, "domain": DEFAULT_DOMAIN})
        ontology_id = session.execute(text("SELECT id FROM ontology_projects WHERE created_by=:c ORDER BY created_at DESC LIMIT 1"), {"c": actor_id}).scalar_one()
        entity_id = str(uuid.uuid4())
        session.execute(text(
            "INSERT INTO entities (id, ontology_id, name_cn, type, properties, confidence, version, created_at, updated_at) "
            "VALUES (:id, :o, '供应商', 'Supplier', '{}'::jsonb, 1.0, 'v0.1', now(), now())"
        ), {"id": entity_id, "o": ontology_id})
        session.execute(text(
            "INSERT INTO entity_property_definitions "
            "(id, ontology_id, entity_id, key, normalized_key, value_type, required, constraints, sensitivity, ordinal, created_by) "
            "VALUES (:id, :o, :e, 'code', 'code', 'string', true, '{}'::jsonb, 'internal', 0, :creator)"
        ), {"id": str(uuid.uuid4()), "o": ontology_id, "e": entity_id, "creator": actor_id})
        session.commit()
        return actor_id, ontology_id, entity_id


def test_zz_compiler_publishes_immutable_release_and_updates_pointer():
    from app.services.publication.compiler import compile_ontology_release

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        actor_id, ontology_id, _ = _seed(Session)
        with Session() as session:
            receipt = compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert receipt["version_no"] == 1
        with Session() as session:
            row = session.execute(text(
                "SELECT o.latest_published_release_id, o.status, o.is_dirty, r.version_no, r.schema_hash "
                "FROM ontology_projects o JOIN ontology_releases r ON r.id = o.latest_published_release_id "
                "WHERE o.id = :o"
            ), {"o": ontology_id}).mappings().one()
            assert row["status"] == "published" and row["is_dirty"] is False
            assert row["version_no"] == 1
            assert len(row["schema_hash"]) == 32
        with Session() as session:
            # no-change publication is rejected against the locked latest release
            from app.services.publication.compiler import NoSchemaChange

            with pytest.raises(NoSchemaChange):
                compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert session.execute(text(
                "SELECT count(*) FROM ontology_releases WHERE ontology_id=:o"
            ), {"o": ontology_id}).scalar_one() == 1
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_zz_preflight_findings_block_and_working_edit_publishes_next():
    from app.services.publication.compiler import CompilerFinding, compile_ontology_release

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        actor_id, ontology_id, entity_id = _seed(Session)
        with Session() as session:
            # a duplicate display label blocks publication (preflight finding)
            session.execute(text(
                "INSERT INTO entities (id, ontology_id, name_cn, type, properties, confidence, version, created_at, updated_at) "
                "VALUES (:id, :o, '供应商', 'Supplier', '{}'::jsonb, 1.0, 'v0.1', now(), now())"
            ), {"id": str(uuid.uuid4()), "o": ontology_id})
            session.commit()
            with pytest.raises(CompilerFinding, match="LABEL_COLLISION"):
                compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert session.execute(text(
                "SELECT count(*) FROM ontology_releases WHERE ontology_id=:o"
            ), {"o": ontology_id}).scalar_one() == 0
            # resolve the finding by removing the duplicate, then publish
            session.execute(text(
                "DELETE FROM entities WHERE ontology_id=:o AND id <> :keep"
            ), {"o": ontology_id, "keep": entity_id})
            session.commit()
            first = compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert first["version_no"] == 1
        # a working edit (content change) then publishes N+1
        with Session() as session:
            session.execute(text(
                "UPDATE entities SET name_cn = '供应商（更新）', updated_at = now() WHERE id = :e"
            ), {"e": entity_id})
            session.execute(text(
                "UPDATE ontology_projects SET working_revision = working_revision + 1, is_dirty = true "
                "WHERE id = :o"
            ), {"o": ontology_id})
            session.commit()
        with Session() as session:
            second = compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert second["version_no"] == 2
        with Session() as session:
            assert session.execute(text(
                "SELECT is_dirty FROM ontology_projects WHERE id=:o"
            ), {"o": ontology_id}).scalar_one() is False
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_zz_mark_created_and_invalid_transition_fail_closed():
    from app.services.publication.lifecycle import LifecycleError, mark_created

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        with Session() as session:
            session.execute(text(
                "INSERT INTO users (id, username, email, password_hash, role, is_active, created_at, updated_at, security_domain_id) "
                "VALUES (:id, 'lc-user', 'lc@example.com', 'hash', 'editor', true, now(), now(), :domain)"
            ), {"id": str(uuid.uuid4()), "domain": DEFAULT_DOMAIN})
            actor_id = session.execute(text("SELECT id FROM users WHERE username='lc-user'")).scalar_one()
            session.execute(text(
                "INSERT INTO ontology_projects (id, name, domain, version, status, created_by, created_at, updated_at, security_domain_id, working_revision) "
                "VALUES (:id, 'LC', 'test', 'v0.1', 'draft', :creator, now(), now(), :domain, 1)"
            ), {"id": str(uuid.uuid4()), "creator": actor_id, "domain": DEFAULT_DOMAIN})
            ontology_id = session.execute(text("SELECT id FROM ontology_projects WHERE name='LC'")).scalar_one()
            session.commit()
            receipt = mark_created(session, ontology_id=ontology_id, actor_id=actor_id)
            assert receipt["status"] == "created"
            with pytest.raises(LifecycleError, match="INVALID_LIFECYCLE_TRANSITION"):
                mark_created(session, ontology_id=ontology_id, actor_id=actor_id)
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_zz_compiler_manifests_real_logic_and_actions_with_float_normalization():
    """P2B-TOOLS: the release manifest carries the ontology's executable Logic
    rules + Actions + tool descriptors; JSONB-decoded float numbers (22.0) are
    normalized to int so real-data ontologies publish (closed JsonValue domain
    rejects float)."""
    from app.services.publication.compiler import compile_ontology_release

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        actor_id, ontology_id, _ = _seed(Session)
        with Session() as session:
            session.execute(text(
                "INSERT INTO v2_ontology_logic_rules (id, ontology_id, name, logic_type, description, target_entity_type, expression, severity, enabled, status, version, created_at, updated_at) "
                "VALUES ('l-1', :o, 'Rule: completeness', 'validation', 'd', 'Order', CAST(:expr AS json), 'warning', true, 'draft', 1, now(), now())"
            ), {"o": ontology_id, "expr": '{"column": "table_index", "missing_count": 22.0, "row_count": 30}'})
            session.execute(text(
                "INSERT INTO v2_ontology_action_types (id, ontology_id, name, description, target_entity_type, action_category, parameters, effects, enabled, status, version, created_at, updated_at) "
                "VALUES ('a-1', :o, 'Create Order', 'create', 'Order', 'crud', CAST(:params AS json), CAST(:effects AS json), true, 'draft', 1, now(), now())"
            ), {"o": ontology_id,
                "params": '[{"name": "data", "type": "object", "required": true}]',
                "effects": '[{"action": "create_object", "entity_type": "Order"}]'})
            session.commit()
            receipt = compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            assert receipt["version_no"] == 1
        with Session() as session:
            projection = session.execute(text(
                "SELECT manifest_projection FROM ontology_releases WHERE ontology_id = :o"
            ), {"o": ontology_id}).scalar_one()
            assert projection["logic_rules"][0]["id"] == "l-1"
            assert projection["logic_rules"][0]["expression"]["missing_count"] == 22  # float -> int
            assert projection["actions"][0]["id"] == "a-1"
            kinds = {t["source_kind"] for t in projection["tool_descriptors"]}
            assert kinds == {"builtin", "logic", "action"}
            ids = {t["descriptor_id"] for t in projection["tool_descriptors"]}
            assert "logic:l-1" in ids and "action:a-1" in ids
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_zz_compiler_preserves_relation_shape_in_published_manifest():
    """Consumers receive inferred relation shape from the immutable release."""
    from app.services.publication.compiler import compile_ontology_release

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        actor_id, ontology_id, source_entity_id = _seed(Session)
        target_entity_id = str(uuid.uuid4())
        relation_id = str(uuid.uuid4())
        with Session() as session:
            session.execute(text(
                "INSERT INTO entities (id, ontology_id, name_cn, type, properties, confidence, version, created_at, updated_at) "
                "VALUES (:id, :o, '订单', 'Order', '{}'::jsonb, 1.0, 'v0.1', now(), now())"
            ), {"id": target_entity_id, "o": ontology_id})
            session.execute(text(
                "INSERT INTO relations (id, ontology_id, type, source_entity, target_entity, properties, confidence, created_at) "
                "VALUES (:id, :o, 'contains', :source, :target, CAST(:props AS jsonb), 1.0, now())"
            ), {"id": relation_id, "o": ontology_id, "source": source_entity_id,
                "target": target_entity_id,
                "props": '{"cardinality":"one_to_many","direction":"undirected"}'})
            session.commit()
            compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            projection = session.execute(text(
                "SELECT manifest_projection FROM ontology_releases WHERE ontology_id = :o"
            ), {"o": ontology_id}).scalar_one()

        relation = next(item for item in projection["relations"] if item["id"] == relation_id)
        assert relation["source_entity_id"] == source_entity_id
        assert relation["target_entity_id"] == target_entity_id
        assert relation["cardinality"] == "one_to_many"
        assert relation["direction"] == "undirected"
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_zz_compiler_preserves_only_verified_relation_property_pair():
    """Relation role metadata survives publication only when both endpoints
    resolve to declared source/target properties."""
    from app.services.publication.compiler import NoSchemaChange, compile_ontology_release

    Session, session_engine, engine, schema = _fresh_schema()
    try:
        actor_id, ontology_id, source_entity_id = _seed(Session)
        target_entity_id = str(uuid.uuid4())
        valid_relation_id = str(uuid.uuid4())
        invalid_relation_id = str(uuid.uuid4())
        with Session() as session:
            session.execute(text(
                "INSERT INTO entities (id, ontology_id, name_cn, type, properties, confidence, version, created_at, updated_at) "
                "VALUES (:id, :o, '订单', 'Order', '{}'::jsonb, 1.0, 'v0.1', now(), now())"
            ), {"id": target_entity_id, "o": ontology_id})
            session.execute(text(
                "INSERT INTO entity_property_definitions "
                "(id, ontology_id, entity_id, key, normalized_key, value_type, required, constraints, sensitivity, ordinal, created_by) "
                "VALUES (:id, :o, :e, 'id', 'id', 'string', true, '{}'::jsonb, 'internal', 0, :creator)"
            ), {"id": str(uuid.uuid4()), "o": ontology_id, "e": target_entity_id, "creator": actor_id})
            session.execute(text(
                "INSERT INTO relations (id, ontology_id, type, source_entity, target_entity, properties, confidence, created_at) "
                "VALUES (:id, :o, 'contains', :source, :target, CAST(:props AS jsonb), 1.0, now()), "
                "(:invalid, :o, 'also-contains', :source, :target, CAST(:invalid_props AS jsonb), 1.0, now())"
            ), {"id": valid_relation_id, "invalid": invalid_relation_id, "o": ontology_id,
                "source": source_entity_id, "target": target_entity_id,
                "props": '{"source_column":"code","target_column":"id"}',
                "invalid_props": '{"source_column":"not_declared","target_column":"id","secret":"drop"}'})
            session.commit()
            first = compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)
            projection = session.execute(text(
                "SELECT manifest_projection FROM ontology_releases WHERE id = :r"
            ), {"r": first["release_id"]}).scalar_one()
            with pytest.raises(NoSchemaChange):
                compile_ontology_release(session, ontology_id=ontology_id, actor_id=actor_id)

        relations = {item["id"]: item for item in projection["relations"]}
        assert relations[valid_relation_id]["properties"] == [
            {"source_column": "code", "target_column": "id"}
        ]
        assert relations[invalid_relation_id]["properties"] == []
        assert "secret" not in relations[invalid_relation_id]
    finally:
        session_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        engine.dispose()


def test_verified_relation_property_helper_rejects_unknown_and_ambiguous_columns():
    from app.services.publication.compiler import _verified_relation_properties

    properties = {
        "source": [
            {"name": "home_player_1", "constraints": {"source_column": "home_player_1"}},
            {"name": "shared", "constraints": {"source_column": "home_player_2"}},
            {"name": "shared", "constraints": {"source_column": "home_player_3"}},
        ],
        "target": [{"name": "player_api_id", "constraints": {"source_column": "player_api_id"}}],
    }
    assert _verified_relation_properties(
        {"source_entity": "source", "target_entity": "target",
         "properties": {"source_column": "home_player_1", "target_column": "player_api_id"}},
        properties,
    ) == [{"source_column": "home_player_1", "target_column": "player_api_id"}]
    assert _verified_relation_properties(
        {"source_entity": "source", "target_entity": "target",
         "properties": {"source_column": "missing", "target_column": "player_api_id"}},
        properties,
    ) == []
    assert _verified_relation_properties(
        {"source_entity": "source", "target_entity": "target",
         "properties": {"source_column": "shared", "target_column": "player_api_id"}},
        properties,
    ) == []
