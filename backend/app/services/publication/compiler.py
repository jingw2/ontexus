"""Publication compiler (P1C-COMPILER).

Locks the Ontology project, validates stable Entity/property/Relation IDs and
relation endpoints plus collision-free labels, builds the canonical manifest,
computes SHA-256 bytes, rejects only when the locked latest release has the
same hash (NO_SCHEMA_CHANGE), otherwise inserts the immutable N+1 release,
updates the pointer/status/dirty state, and writes the audit outbox in one
transaction.  Failure changes nothing and emits stable `{code, path, message}`
findings.
"""
from datetime import datetime, timezone
import hashlib
from decimal import Decimal
import uuid

import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.services.governance_audit import enqueue_audit
from app.services.publication.canonical import CanonicalizationError, canonical_manifest

SECURITY_DOMAIN_JSON = '{"security_domain_id": "00000000-0000-0000-0000-000000000001"}'


class CompilerFinding(Exception):
    def __init__(self, code: str, path: str, message: str):
        super().__init__(message)
        self.code = code
        self.path = path


class NoSchemaChange(Exception):
    """The locked latest release already has the identical manifest."""


class PublicationBlocked(Exception):
    pass


def preflight_ontology(db: Session, ontology_id: str) -> list[dict]:
    """Validate stable identities, relation endpoints, and label collisions."""
    findings: list[dict] = []
    entities = db.execute(
        sa.text(
            "SELECT id, name_cn, name_en, type, description FROM entities "
            "WHERE ontology_id = :o ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    entity_ids = set()
    for entity in entities:
        if not entity["id"] or not str(entity["id"]).strip():
            findings.append({"code": "INVALID_ENTITY_ID", "path": f"entities/{entity['id']}",
                             "message": "entity id is empty"})
        entity_ids.add(entity["id"])
        duplicates = db.execute(
            sa.text(
                "SELECT count(*) FROM entity_property_definitions "
                "WHERE entity_id = :e GROUP BY normalized_key HAVING count(*) > 1"
            ),
            {"e": entity["id"]},
        ).scalar_one_or_none()
        if duplicates:
            findings.append({"code": "DUPLICATE_NORMALIZED_PROPERTY", "path": f"entities/{entity['id']}",
                             "message": "duplicate normalized property keys"})
    relations = db.execute(
        sa.text(
            "SELECT id, source_entity, target_entity, type FROM relations "
            "WHERE ontology_id = :o ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    for relation in relations:
        if relation["source_entity"] not in entity_ids or relation["target_entity"] not in entity_ids:
            findings.append({"code": "UNRESOLVED_RELATION_ENDPOINT",
                             "path": f"relations/{relation['id']}",
                             "message": "relation endpoint does not resolve to an entity"})
    names: dict[str, str] = {}
    for entity in entities:
        label = entity["name_cn"] or entity["name_en"] or entity["id"]
        if label in names:
            findings.append({"code": "LABEL_COLLISION",
                             "path": f"entities/{entity['id']}",
                             "message": f"display label collides with {names[label]}"})
        names[label] = entity["id"]
    return findings


def _tool_descriptors(db: Session, ontology_id: str) -> list[dict]:
    """Published executable tool descriptors for an Ontology (P2B-TOOLS):
    one deterministic built-in query descriptor plus one descriptor per enabled
    Logic rule and Action (executable read Logic / instance Actions).  The
    descriptors ride the immutable release manifest so the Agent runtime and
    the tool-exposure API read the same pinned snapshot."""
    descriptors: list[dict] = []
    descriptors.append({
        "descriptor_id": f"query:{ontology_id}",
        "version": 1,
        "source_kind": "builtin",
        "source_id": "query",
        "name": "本体查询",
        "input_schema": {
            "query": {"type": "string", "description": "关键词，匹配实例数据（可选）。给定 query 时按相关度排序并带 score，无命中时返回最接近的行；省略 query 时返回全部实例（受 limit 限制）"},
            "entity_type": {"type": "string",
                            "description": "本体中的实体类型名（中文名或英文类名），将搜索范围限定到该类型的实例，"
                                           "避免跨实体类型混合检索（可选，但实体类型数据量较大时强烈建议指定）"},
            "sort_by": {"type": "string",
                        "description": "按此字段排序找最大/最小值时使用（实例数据中的字段名，可选）"},
            "sort_order": {"type": "string", "enum": ["asc", "desc"],
                           "description": "排序方向，配合 sort_by 使用（可选）"},
            "limit": {"type": "integer",
                      "description": "返回条数上限，默认 20，最多 200。语料较小时传 200 并省略 query，可一次读完（可选）"},
            "offset": {"type": "integer",
                       "description": "跳过前 N 条可见结果，配合 limit 逐页枚举（可选，默认 0）"},
        },
        "output_schema": {"results": {"type": "array"}},
        "capability": "read_instances",
        "timeout_ms": 10_000,
        "result_limit": 10,
        "descriptor_hash": hashlib.sha256(f"query:{ontology_id}".encode()).hexdigest(),
    })
    descriptors.append({
        "descriptor_id": f"traverse:{ontology_id}",
        "version": 1,
        "source_kind": "builtin",
        "source_id": "traverse",
        "name": "实体关系遍历",
        "input_schema": {
            "instance_id": {"type": "string",
                            "description": "起始实例 ID（通常来自本体查询工具的返回结果）"},
            "depth": {"type": "integer",
                      "description": "遍历深度（跳数）。数值越大搜索范围越广、耗时越长、消耗上下文越多，"
                                     "由管理员配置了上限（可选，默认使用配置的上限）"},
            "limit": {"type": "integer", "description": "返回边数上限，默认 20（可选）"},
        },
        "output_schema": {"edges": {"type": "array"}},
        "capability": "traverse_relations",
        "timeout_ms": 10_000,
        "result_limit": 50,
        "descriptor_hash": hashlib.sha256(f"traverse:{ontology_id}".encode()).hexdigest(),
    })
    logic = db.execute(
        sa.text(
            "SELECT id, name, description, target_entity_type, expression, enabled, version "
            "FROM v2_ontology_logic_rules WHERE ontology_id = :o AND enabled = true ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    for rule in logic:
        rule_id = rule["id"]
        descriptors.append({
            "descriptor_id": f"logic:{rule_id}",
            "version": rule["version"],
            "source_kind": "logic",
            "source_id": rule_id,
            "name": rule["name"],
            "input_schema": {
                "entity_type": {"type": "string"},
                "parameters": {"type": "object"},
            },
            "output_schema": {"result": {"type": "object"}},
            "capability": "execute_read_logic",
            "timeout_ms": 10_000,
            "result_limit": 1,
            "descriptor_hash": hashlib.sha256(f"logic:{rule_id}".encode()).hexdigest(),
        })
    actions = db.execute(
        sa.text(
            "SELECT id, name, description, target_entity_type, parameters, enabled, version "
            "FROM v2_ontology_action_types WHERE ontology_id = :o AND enabled = true ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    for action in actions:
        action_id = action["id"]
        descriptors.append({
            "descriptor_id": f"action:{action_id}",
            "version": action["version"],
            "source_kind": "action",
            "source_id": action_id,
            "name": action["name"],
            "input_schema": {"parameters": {"type": "object"}},
            "output_schema": {"result": {"type": "object"}},
            "capability": "execute_instance_action",
            "timeout_ms": 30_000,
            "result_limit": 1,
            "descriptor_hash": hashlib.sha256(f"action:{action_id}".encode()).hexdigest(),
        })
    return descriptors


def _manifest_json(value):
    """Normalize DB-decoded JSON for the closed manifest domain: JSONB numbers
    arrive as Python floats (22.0), but the manifest domain accepts int and
    Decimal only — integral floats collapse to int, others become Decimal
    (exact, string-rendered)."""
    if isinstance(value, float):
        return int(value) if value.is_integer() else Decimal(str(value))
    if isinstance(value, dict):
        return {key: _manifest_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_manifest_json(item) for item in value]
    return value


def _property_column_matches(properties: list[dict], requested: object) -> list[str]:
    """Resolve a declared column against one entity's published properties."""
    wanted = str(requested or "").strip().casefold()
    if not wanted:
        return []
    matches: list[str] = []
    for prop in properties:
        if not isinstance(prop, dict):
            continue
        constraints = prop.get("constraints")
        constraints = constraints if isinstance(constraints, dict) else {}
        logical = str(prop.get("name") or "").strip()
        physical = str(constraints.get("source_column") or logical).strip()
        if wanted in {logical.casefold(), physical.casefold()} and physical:
            matches.append(physical)
    return sorted(set(matches))


def _verified_relation_properties(relation: dict, properties_by_entity: dict[str, list[dict]]) -> list[dict]:
    """Keep one relation join only when both endpoint properties are declared."""
    relation_properties = relation.get("properties")
    if not isinstance(relation_properties, dict):
        return []
    source_matches = _property_column_matches(
        properties_by_entity.get(str(relation.get("source_entity") or ""), []),
        relation_properties.get("source_column"),
    )
    target_matches = _property_column_matches(
        properties_by_entity.get(str(relation.get("target_entity") or ""), []),
        relation_properties.get("target_column"),
    )
    if len(source_matches) != 1 or len(target_matches) != 1:
        return []
    return [{"source_column": source_matches[0], "target_column": target_matches[0]}]


def _manifest_payload(db: Session, ontology_id: str, version_no: int) -> dict:
    ontology = db.execute(
        sa.text(
            "SELECT id, name, security_domain_id, description, build_mode FROM ontology_projects "
            "WHERE id = :o"
        ),
        {"o": ontology_id},
    ).mappings().one()
    entities = []
    properties_by_entity: dict[str, list[dict]] = {}
    rows = db.execute(
        sa.text(
            "SELECT id, name_cn, name_en, type, description FROM entities "
            "WHERE ontology_id = :o ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    for entity in rows:
        properties = db.execute(
            sa.text(
                "SELECT id, key, value_type, required, default_value, constraints, sensitivity "
                "FROM entity_property_definitions WHERE entity_id = :e ORDER BY id"
            ),
            {"e": entity["id"]},
        ).mappings().all()
        property_definitions = [
            {
                "id": prop["id"],
                "name": prop["key"],
                "type": prop["value_type"],
                "required": prop["required"],
                "default": prop["default_value"],
                "constraints": prop["constraints"] or {},
                "sensitivity": prop["sensitivity"],
            }
            for prop in properties
        ]
        properties_by_entity[str(entity["id"])] = property_definitions
        entities.append({
            "id": entity["id"],
            "name": entity["name_cn"] or entity["name_en"] or entity["id"],
            "type": entity["type"] or "object",
            "description": entity["description"],
            "property_definitions": property_definitions,
        })
    relations = []
    relation_rows = db.execute(
        sa.text(
            "SELECT id, source_entity, target_entity, type, properties FROM relations "
            "WHERE ontology_id = :o ORDER BY id"
        ),
        {"o": ontology_id},
    ).mappings().all()
    for relation in relation_rows:
        relation_properties = relation["properties"] if isinstance(relation["properties"], dict) else {}
        # Mapping inference records the observed relationship shape in the
        # working-copy properties. Preserve it in the immutable release so
        # consumers do not have to guess from the endpoint order. Hand-created
        # relations keep the historical directed/many-to-one defaults.
        cardinality = relation_properties.get("cardinality", "many_to_one")
        direction = relation_properties.get("direction", "directed")
        if not isinstance(cardinality, str) or not cardinality.strip():
            cardinality = "many_to_one"
        if not isinstance(direction, str) or not direction.strip():
            direction = "directed"
        relations.append({
            "id": relation["id"],
            "name": relation["type"] or relation["id"],
            "source_entity_id": relation["source_entity"],
            "target_entity_id": relation["target_entity"],
            "cardinality": cardinality,
            "direction": direction,
            "properties": _verified_relation_properties(relation, properties_by_entity),
        })
    return _manifest_json({
        "manifest_version": "ontology-manifest-v1",
        "compiler_version": "ontology-compiler-v1",
        "policy_compiler_version": "restricted-policy-dsl-v1",
        "aggregate_tool_schema_hash": "0" * 64,
        "ontology": {
            "id": ontology["id"],
            "name": ontology["name"],
            "security_domain_id": ontology["security_domain_id"],
            "description": ontology["description"],
            "build_mode": ontology["build_mode"] or "simple_llm",
        },
        "release": {"version_no": version_no, "version": f"v{version_no}"},
        "entities": entities,
        "relations": relations,
        "logic_rules": [
            {
                "id": rule["id"],
                "fully_qualified_label": rule["name"],
                "version": rule["version"],
                "input_schema": {"entity_type": {"type": "string"},
                                 "parameters": {"type": "object"}},
                "output_schema": {"result": {"type": "object"}},
                "expression": rule["expression"] or {},
                "effect_classification": rule["logic_type"] or "validation",
                "enabled": bool(rule["enabled"]),
            }
            for rule in db.execute(
                sa.text(
                    "SELECT id, name, logic_type, expression, enabled, version "
                    "FROM v2_ontology_logic_rules WHERE ontology_id = :o ORDER BY id"
                ),
                {"o": ontology_id},
            ).mappings().all()
        ],
        "state_machines": [],
        "actions": [
            {
                "id": action["id"],
                "fully_qualified_label": action["name"],
                "version": action["version"],
                "parameter_schema": {"parameters": {"type": "object"}},
                "result_schema": {"result": {"type": "object"}},
                "declared_instance_effects": action["effects"] or [],
                "risk": (action["side_effects"] or {}).get("risk", "low")
                if isinstance(action["side_effects"], dict) else "low",
                "approval_policy": action["permission_rules"] or {},
                "enabled": bool(action["enabled"]),
            }
            for action in db.execute(
                sa.text(
                    "SELECT id, name, effects, side_effects, permission_rules, enabled, version "
                    "FROM v2_ontology_action_types WHERE ontology_id = :o ORDER BY id"
                ),
                {"o": ontology_id},
            ).mappings().all()
        ],
        "tool_descriptors": _tool_descriptors(db, ontology_id),
    })


def compile_ontology_release(db: Session, *, ontology_id: str, actor_id: str,
                             changelog: str | None = None) -> dict:
    """Locked preflight/compile/insert/pointer/audit transaction."""
    project = db.execute(
        sa.text(
            "SELECT id, security_domain_id, latest_published_release_id, status, working_revision "
            "FROM ontology_projects WHERE id = :id FOR UPDATE"
        ),
        {"id": ontology_id},
    ).mappings().one_or_none()
    if project is None:
        raise PublicationBlocked("ONTOLOGY_NOT_FOUND")
    if project["status"] not in ("created", "published"):
        raise PublicationBlocked("INVALID_LIFECYCLE_TRANSITION")
    findings = preflight_ontology(db, ontology_id)
    if findings:
        raise CompilerFinding("PUBLICATION_BLOCKED", f"ontologies/{ontology_id}",
                              "; ".join(f"{f['code']} {f['path']}" for f in findings))
    latest = db.execute(
        sa.text(
            "SELECT id, version_no, schema_hash FROM ontology_releases "
            "WHERE ontology_id = :o ORDER BY version_no DESC LIMIT 1"
        ),
        {"o": ontology_id},
    ).mappings().one_or_none()
    # no-change compares content at the locked latest version number
    if latest is not None:
        try:
            check = canonical_manifest(_manifest_payload(db, ontology_id, latest["version_no"]))
        except CanonicalizationError as exc:
            raise CompilerFinding("MANIFEST_INVALID", f"ontologies/{ontology_id}", str(exc)) from exc
        if bytes(latest["schema_hash"]) == check.schema_hash:
            raise NoSchemaChange("NO_SCHEMA_CHANGE")
    next_no = (latest["version_no"] + 1) if latest is not None else 1
    payload = _manifest_payload(db, ontology_id, next_no)
    try:
        canonical = canonical_manifest(payload)
    except CanonicalizationError as exc:
        raise CompilerFinding("MANIFEST_INVALID", f"ontologies/{ontology_id}", str(exc)) from exc
    release_id = str(uuid.uuid4())
    db.execute(
        sa.text(
            "INSERT INTO ontology_releases (id, ontology_id, version_no, version, manifest_bytes, "
            "manifest_projection, schema_hash, created_by) "
            "VALUES (:id, :o, :no, :version, :bytes, CAST(:projection AS jsonb), :hash, :creator)"
        ),
        {
            "id": release_id,
            "o": ontology_id,
            "no": next_no,
            "version": f"v{next_no}",
            "bytes": canonical.bytes,
            "projection": canonical.projection,
            "hash": canonical.schema_hash,
            "creator": actor_id,
        },
    )
    db.execute(
        sa.text(
            "UPDATE ontology_projects SET latest_published_release_id = :release, status = 'published', "
            "is_dirty = false, updated_at = CURRENT_TIMESTAMP WHERE id = :o"
        ),
        {"release": release_id, "o": ontology_id},
    )
    enqueue_audit(
        db.connection(),
        security_domain_id=project["security_domain_id"],
        correlation_id=f"release:{ontology_id}:{next_no}",
        operation="ontology.publish",
        decision="allow",
        outcome="succeeded",
        actor_user_id=actor_id,
        release_id=release_id,
        input_payload={"changelog": changelog} if changelog else None,
        retention_class="standard",
    )
    db.commit()
    return {
        "release_id": release_id,
        "version_no": next_no,
        "version": f"v{next_no}",
        "schema_hash": canonical.schema_hash.hex(),
        "manifest_projection": canonical.projection,
    }
