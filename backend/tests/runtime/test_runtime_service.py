"""Task 15: snapshot-pinned investigation and immutable action plans.

`RuntimeService` is the single entry point every Runtime transport uses for
the two non-writing operations a delegated credential may perform:
`investigate` (a policy-checked, snapshot-pinned read) and
`create_action_plan` (an immutable, non-writing proposal). Both resolve a
real materialized snapshot before anything else — a request that cannot
resolve one (e.g. a caller asserting a bare release id where a snapshot id
belongs) is rejected as a credential-layer denial, never as a data result.
"""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from app.models.action import Action
from app.models.entity import Entity
from app.models.entity_instance import EntityInstance
from app.models.oauth import OAuthClient
from app.models.ontology import OntologyProject
from app.models.ontology_data_grant import OntologyDataGrant
from app.models.ontology_release import OntologyRelease
from app.models.runtime_plan import ImmutablePlanError, RuntimePlan
from app.models.semantic_snapshot import SemanticSnapshot
from app.models.user import User
from app.schemas.runtime import InvestigationRequest
from app.services.runtime.credentials import RuntimeAccessError, RuntimeContext, RuntimePrincipal
from app.services.runtime.service import ActionPlanRequest, RuntimeService

DOMAIN = "00000000-0000-0000-0000-0000000000aa"
CAPABILITIES = ["investigate", "propose_action"]
ONTOLOGY_ID = "ontology-supply-001"
RELEASE_ID = "release-valid-001"
SNAPSHOT_ID = "snap-valid-001"
AGENT_ID = "agent-svc-001"
USER_ID = "user-svc-001"
ACTION_ID = "action-svc-001"


def _seed_user(db, *, user_id=USER_ID):
    user = User(
        id=user_id, username=user_id, email=f"{user_id}@example.invalid",
        password_hash="not-a-real-password-hash", role="editor", security_domain_id=DOMAIN,
    )
    db.add(user)
    return user


def _seed_agent(db, *, agent_id=AGENT_ID, capability_names=CAPABILITIES, is_active=True):
    client = OAuthClient(
        id=agent_id, client_name="Runtime Service Agent", redirect_uris=[], allowed_scopes=[],
        is_active=is_active, created_by=USER_ID, security_domain_id=DOMAIN,
        allowed_audiences=[], capability_names=list(capability_names),
    )
    db.add(client)
    return client


def _seed_grant(db, *, ontology_id=ONTOLOGY_ID, user_id=USER_ID, capabilities=CAPABILITIES):
    grant = OntologyDataGrant(
        id=str(uuid.uuid4()), ontology_id=ontology_id, user_id=user_id,
        capabilities=list(capabilities), status="active", created_by=user_id,
    )
    db.add(grant)
    return grant


DEFAULT_MANIFEST_PROJECTION = '{"entities":[{"id":"entity-supplier-001"}]}'


def _seed_release(
    db, user, *, ontology_id=ONTOLOGY_ID, release_id=RELEASE_ID, version_no=1,
    manifest_projection=DEFAULT_MANIFEST_PROJECTION,
):
    """Seed one published `OntologyRelease`. Reuses an existing project row
    for `ontology_id` (a second release under the same ontology, as the
    divergent-manifest tests below need) rather than assuming this is the
    project's first release."""
    project = db.get(OntologyProject, ontology_id)
    if project is None:
        project = OntologyProject(
            id=ontology_id, name="supply chain ontology", domain="supply-chain",
            created_by=user.id, security_domain_id=user.security_domain_id,
        )
        db.add(project)
        db.flush()
    # OntologyRelease.manifest_projection uses Task 11's PostgreSQL-only
    # CanonicalJSONB type; seed with a plain SQL insert like
    # tests/runtime/conftest.py's `_release` helper does. Unlike that
    # fixture, `manifest_projection` here is real manifest JSON (not '{}')
    # declaring the entity ids this suite seeds, so release-manifest
    # membership scoping (Task 15 Finding 1) has something real to check.
    db.execute(
        text(
            "INSERT INTO ontology_releases "
            "(id, ontology_id, version_no, version, manifest_bytes, "
            "manifest_projection, schema_hash, status, created_by, created_at) "
            "VALUES (:id, :ontology_id, :version_no, :version, :manifest, "
            ":manifest_projection, :schema_hash, 'published', :created_by, CURRENT_TIMESTAMP)"
        ),
        {
            "id": release_id, "ontology_id": ontology_id, "version_no": version_no,
            "version": f"v{version_no}", "manifest": b"snapshot-manifest",
            "manifest_projection": manifest_projection,
            "schema_hash": hashlib.sha256(release_id.encode()).digest(),
            "created_by": user.id,
        },
    )
    project.latest_published_release_id = release_id
    db.commit()
    return db.get(OntologyRelease, release_id)


def _seed_snapshot(db, release, user, *, snapshot_id=SNAPSHOT_ID):
    snapshot = SemanticSnapshot(
        id=snapshot_id, ontology_release_id=release.id,
        quality_summary={"row_count": 2, "quality_score": 0.98},
        evidence_summary={"citations": [
            {
                "source_id": "source-supplier-001", "source_type": "csv",
                "locator": "fixture://source-supplier-001", "content_hash": "1" * 64,
            },
        ]},
        materialization_hash="a" * 64, status="materialized", created_by=user.id,
        # Task 20: this suite exercises the ALLOW path throughout, so every
        # hand-built snapshot needs real (fresh) freshness pins — a snapshot
        # with no governed refresh context defaults to "unknown" and is
        # denied outright by the Runtime freshness gate.
        freshness_state="fresh", freshness_lag_seconds=60,
        source_cursor={
            "source_id": "source-supplier-001", "resource": "default",
            "contract": "watermark_primary_key", "watermark": None, "primary_key": "1",
            "opaque_value": None, "observed_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    db.add(snapshot)
    db.commit()
    return snapshot


def _seed_action(db, *, ontology_id=ONTOLOGY_ID, action_id=ACTION_ID, enabled=True):
    action = Action(id=action_id, ontology_id=ontology_id, name_cn="确认供应商状态", enabled=enabled)
    db.add(action)
    db.commit()
    return action


def _seed_entity_instance(db, *, ontology_id=ONTOLOGY_ID, entity_type="Supplier", instance_id="inst-sup001"):
    entity = Entity(id="entity-supplier-001", ontology_id=ontology_id, name_cn="供应商", name_en=entity_type)
    db.add(entity)
    db.flush()
    instance = EntityInstance(
        id=instance_id, entity_id=entity.id, ontology_id=ontology_id,
        row_identity="SUP001", row_data={"supplier_id": "SUP001", "status": "pending"}, revision=1,
    )
    db.add(instance)
    db.commit()
    return instance


@pytest.fixture
def governed_snapshot(db):
    """A fully governed snapshot: published release, active Agent with the
    required capabilities, an active data grant for the delegated user, and
    one eligible governed Action."""
    user = _seed_user(db)
    db.commit()
    _seed_agent(db)
    _seed_grant(db)
    db.commit()
    release = _seed_release(db, user)
    snapshot = _seed_snapshot(db, release, user)
    _seed_action(db)
    return snapshot


@pytest.fixture
def runtime_context():
    principal = RuntimePrincipal(
        agent_id=AGENT_ID, user_id=USER_ID, security_domain_id=DOMAIN,
        audience="ontexus-runtime", scope=frozenset({"ontology:read"}), token_id="tok-svc-001",
    )
    return RuntimeContext(principal=principal, correlation_id="corr-svc-001")


@pytest.fixture
def production_spy(db, monkeypatch):
    """A load-bearing regression guard, not a passive canary.

    `RuntimeService` takes no connector argument, so there is no existing
    production-write function in this domain to patch and observe directly.
    Instead this wraps `db.commit()` on THIS session and inspects
    `db.new`/`db.dirty` right before every commit: any ORM object pending
    insert or update that is not the one immutable `RuntimePlan` row
    `create_action_plan` is allowed to write is recorded in `.calls`. This
    catches a stray write regardless of whether it rides along in the same
    commit as the plan insert (e.g. mutating an already-loaded `Action` or
    `EntityInstance`) or opens its own separate commit."""

    class _Spy:
        def __init__(self):
            self.calls: list[Any] = []

    spy = _Spy()
    original_commit = db.commit

    def guarded_commit(*args, **kwargs):
        pending = list(db.new) + list(db.dirty)
        spy.calls.extend(obj for obj in pending if not isinstance(obj, RuntimePlan))
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(db, "commit", guarded_commit)
    return spy


def valid_plan_request(**overrides):
    defaults = dict(
        semantic_snapshot_id=SNAPSHOT_ID, action_id=ACTION_ID,
        parameters={"status": "confirmed"}, target_selector=None, idempotency_key="idem-001",
    )
    defaults.update(overrides)
    return ActionPlanRequest(**defaults)


def request_without_snapshot():
    """A request that names a real *release* id where a *snapshot* id
    belongs — the "release-only" case: no materialized snapshot governs it,
    so it must be rejected before any policy evaluation, not answered with
    a query result."""
    return InvestigationRequest(
        semantic_snapshot_id=RELEASE_ID, query=None, ontology_id=ONTOLOGY_ID,
        entity_type=None, filters={}, limit=20,
    )


def update_action_plan(db, plan_id, updates):
    plan = db.get(RuntimePlan, plan_id)
    for key, value in updates.items():
        setattr(plan, key, value)
    db.commit()


def test_investigate_returns_snapshot_release_evidence_and_rules(db, governed_snapshot, runtime_context):
    result = RuntimeService().investigate(
        InvestigationRequest(
            semantic_snapshot_id=SNAPSHOT_ID, query="supplier SUP001",
            ontology_id=ONTOLOGY_ID, entity_type="Supplier", filters={}, limit=20,
        ),
        runtime_context, db,
    )
    assert result.decision == "ALLOW"
    assert result.semantic_snapshot_id == SNAPSHOT_ID
    assert result.ontology_release_id == RELEASE_ID
    assert result.evidence_citations


def test_investigate_returns_matching_instance_from_snapshot_scoped_query(db, governed_snapshot, runtime_context):
    _seed_entity_instance(db)
    result = RuntimeService().investigate(
        InvestigationRequest(
            semantic_snapshot_id=SNAPSHOT_ID, query="SUP001",
            ontology_id=ONTOLOGY_ID, entity_type="Supplier", filters={}, limit=20,
        ),
        runtime_context, db,
    )
    assert result.decision == "ALLOW"
    assert result.result == [{
        "instance_id": "inst-sup001", "entity_id": "entity-supplier-001",
        "revision": 1, "row_data": {"supplier_id": "SUP001", "status": "pending"},
    }]


@pytest.fixture
def divergent_manifest_snapshot(db):
    """Two published releases of the SAME ontology with DIVERGENT manifests:
    release A declares both Supplier and Warehouse; release B (the
    ontology's current `latest_published_release_id`, so it passes
    `evaluate_access`'s freshness check) declares only Supplier. A live
    Warehouse entity/instance exists under the shared `ontology_id` — e.g.
    left over from when release A governed the ontology, or added to the
    live schema after release B was cut. A snapshot pinned to release B must
    not see it: query scoping is bound to the PINNED release's manifest, not
    merely to `ontology_id`."""
    user = _seed_user(db)
    db.commit()
    _seed_agent(db)
    _seed_grant(db)
    db.commit()
    _seed_release(
        db, user, release_id="release-a-with-warehouse", version_no=1,
        manifest_projection='{"entities":[{"id":"entity-supplier-001"},{"id":"entity-warehouse-001"}]}',
    )
    release_b = _seed_release(
        db, user, release_id="release-b-without-warehouse", version_no=2,
        manifest_projection='{"entities":[{"id":"entity-supplier-001"}]}',
    )
    snapshot = _seed_snapshot(db, release_b, user, snapshot_id="snap-release-b")
    _seed_action(db)

    warehouse = Entity(id="entity-warehouse-001", ontology_id=ONTOLOGY_ID, name_cn="仓库", name_en="Warehouse")
    db.add(warehouse)
    db.flush()
    db.add(EntityInstance(
        id="inst-wh001", entity_id="entity-warehouse-001", ontology_id=ONTOLOGY_ID,
        row_identity="WH001", row_data={"warehouse_id": "WH001"}, revision=1,
    ))
    db.commit()
    return snapshot


def test_investigate_excludes_instances_not_declared_in_pinned_release_manifest(
    db, divergent_manifest_snapshot, runtime_context,
):
    result = RuntimeService().investigate(
        InvestigationRequest(
            semantic_snapshot_id="snap-release-b", query=None,
            ontology_id=ONTOLOGY_ID, entity_type="Warehouse", filters={}, limit=20,
        ),
        runtime_context, db,
    )
    assert result.decision == "ALLOW"
    assert result.result == []


def test_investigate_unfiltered_query_still_excludes_manifest_undeclared_entities(
    db, divergent_manifest_snapshot, runtime_context,
):
    # Even without an explicit entity_type filter, an unscoped query must not
    # surface instances of an entity type the pinned release never declared.
    _seed_entity_instance(db)
    result = RuntimeService().investigate(
        InvestigationRequest(
            semantic_snapshot_id="snap-release-b", query=None,
            ontology_id=ONTOLOGY_ID, entity_type=None, filters={}, limit=20,
        ),
        runtime_context, db,
    )
    assert result.decision == "ALLOW"
    assert [row["entity_id"] for row in result.result] == ["entity-supplier-001"]


def test_create_action_plan_target_resolution_excludes_instances_not_in_pinned_release_manifest(
    db, divergent_manifest_snapshot, runtime_context,
):
    plan = RuntimeService().create_action_plan(
        valid_plan_request(
            semantic_snapshot_id="snap-release-b",
            target_selector={"entity_type": "Warehouse", "instance_id": "inst-wh001"},
        ),
        runtime_context, db,
    )
    assert plan.predicted_diff["before"] is None
    assert plan.impact_scope["instance_count"] == 0
    assert plan.risk_classification == "unscoped_proposal"


def test_investigate_denies_when_agent_lacks_capability(db, governed_snapshot):
    # An Agent registered without "investigate" cannot read even a fully
    # governed snapshot; DENY carries no result and no evidence.
    principal = RuntimePrincipal(
        agent_id=AGENT_ID, user_id=USER_ID, security_domain_id=DOMAIN,
        audience="ontexus-runtime", scope=frozenset({"ontology:read"}), token_id="tok-svc-002",
    )
    context = RuntimeContext(principal=principal, correlation_id="corr-svc-002")
    db.query(OAuthClient).filter(OAuthClient.id == AGENT_ID).one().capability_names = ["propose_action"]
    db.commit()

    result = RuntimeService().investigate(
        InvestigationRequest(
            semantic_snapshot_id=SNAPSHOT_ID, ontology_id=ONTOLOGY_ID, filters={}, limit=20,
        ),
        context, db,
    )
    assert result.decision == "DENY"
    assert result.reason_code == "AGENT_CAPABILITY_DENIED"
    assert result.result is None
    assert result.evidence_citations == []


def test_release_only_request_is_rejected(db, governed_snapshot, runtime_context):
    with pytest.raises(RuntimeAccessError) as exc:
        RuntimeService().investigate(request_without_snapshot(), runtime_context, db)
    assert exc.value.reason_code == "SNAPSHOT_NOT_GOVERNED"


def test_create_action_plan_is_immutable_and_non_writing(db, governed_snapshot, runtime_context, production_spy):
    plan = RuntimeService().create_action_plan(valid_plan_request(), runtime_context, db)

    assert plan.plan_hash
    assert plan.semantic_snapshot_id == SNAPSHOT_ID
    assert plan.ontology_release_id == RELEASE_ID
    assert plan.agent_id == AGENT_ID
    assert plan.user_id == USER_ID
    assert plan.parameters == {"status": "confirmed"}
    assert production_spy.calls == []

    with pytest.raises(ImmutablePlanError):
        update_action_plan(db, plan.id, {"parameters": {"status": "changed"}})


def test_create_action_plan_resolves_target_and_computes_before_image_hash(db, governed_snapshot, runtime_context):
    _seed_entity_instance(db)
    plan = RuntimeService().create_action_plan(
        valid_plan_request(target_selector={"entity_type": "Supplier", "instance_id": "inst-sup001"}),
        runtime_context, db,
    )

    assert plan.target_key == (("entity_type", "Supplier"), ("instance_id", "inst-sup001"))
    assert plan.risk_classification == "single_instance_write"
    assert plan.predicted_diff["before"] == {"supplier_id": "SUP001", "status": "pending"}
    assert plan.impact_scope["instance_count"] == 1
    # Distinct plans over the same target must not collide on before_image_hash
    # unless the resolved target state is genuinely identical.
    unscoped = RuntimeService().create_action_plan(
        valid_plan_request(idempotency_key="idem-002"), runtime_context, db,
    )
    assert unscoped.before_image_hash != plan.before_image_hash
    assert unscoped.plan_hash != plan.plan_hash


def test_plan_hash_changes_when_only_freshness_driven_policy_decision_differs(
    db, governed_snapshot, runtime_context, monkeypatch,
):
    """The persisted `plan_hash` (`service.py`'s `create_action_plan`) must
    cover `policy_decision`/`risk_classification`/`evidence_citations`/
    `rule_outcomes`/`expiry`, not just the original 13 identity/target/
    precondition fields — otherwise two plans differing only in, say, a
    freshness-driven HITL requirement could hash identically, weakening the
    "exact plan hash" approval model's ability to prove exactly what a
    human/system approved.

    `SemanticSnapshot` is immutable (mutating a persisted row's
    `source_cursor` raises `SEMANTIC_SNAPSHOT_IMMUTABLE`), so freshness is
    varied by monkeypatching `compute_snapshot_freshness` between two
    otherwise-IDENTICAL `create_action_plan` calls (same snapshot id,
    release, agent, user, action, target selector, parameters, and
    idempotency_key): the first reads fresh, the second soft-stale (still
    ALLOWED, `stale_action="human_approved"`) — `requires_hitl` flips from
    False to True. Every one of the 13 originally-covered fields is
    identical between the two plans (unscoped target keeps
    `risk_classification` constant too; `before_image_hash`/`version_hash`/
    `precondition_hashes` never depend on freshness) — before this fix, both
    plans hashed identically despite genuinely different policy state.

    `create_action_plan` also folds `expiry` (`datetime.now(timezone.utc) +
    TTL`) into the hash, and that is wall-clock-dependent — two real calls a
    moment apart get different `expiry` values regardless of policy state.
    Left unpinned, that alone would make `stale_plan.plan_hash !=
    fresh_plan.plan_hash` trivially true even if `policy_decision` (this
    test's actual target) were dropped from the hash entirely, so this test
    freezes `datetime.now` (via `service_module.datetime`, the name
    `create_action_plan` calls through) to an identical instant across both
    calls, isolating `policy_decision` as the only remaining variable.
    """
    from app.services.runtime import service as service_module
    from app.services.runtime.policy import FreshnessView

    fresh_view = FreshnessView(state="fresh", lag_seconds=60, cursor=None, sla_status="within_sla")
    stale_view = FreshnessView(state="stale", lag_seconds=7200, cursor=None, sla_status="breached")
    views = iter([fresh_view, stale_view])
    monkeypatch.setattr(service_module, "compute_snapshot_freshness", lambda *a, **k: next(views))

    frozen_now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen_now

    monkeypatch.setattr(service_module, "datetime", _FrozenDatetime)

    request = valid_plan_request()
    fresh_plan = RuntimeService().create_action_plan(request, runtime_context, db)
    assert fresh_plan.policy_decision["requires_hitl"] is False

    stale_plan = RuntimeService().create_action_plan(request, runtime_context, db)
    assert stale_plan.policy_decision["requires_hitl"] is True

    # Every previously-covered field is identical between the two plans.
    assert stale_plan.semantic_snapshot_id == fresh_plan.semantic_snapshot_id
    assert stale_plan.ontology_release_id == fresh_plan.ontology_release_id
    assert stale_plan.target_key == fresh_plan.target_key
    assert stale_plan.parameters == fresh_plan.parameters
    assert stale_plan.before_image_hash == fresh_plan.before_image_hash
    assert stale_plan.version_hash == fresh_plan.version_hash
    assert stale_plan.precondition_hashes == fresh_plan.precondition_hashes
    assert stale_plan.risk_classification == fresh_plan.risk_classification
    assert stale_plan.idempotency_key == fresh_plan.idempotency_key
    # expiry is frozen identically across both calls (see docstring), so it
    # cannot be the reason the hashes below differ.
    assert stale_plan.expiry == fresh_plan.expiry

    assert stale_plan.plan_hash != fresh_plan.plan_hash


@pytest.mark.parametrize("varied_field", [
    "evidence_citations", "rule_outcomes", "risk_classification", "policy_decision", "expiry",
])
def test_canonical_plan_hash_input_covers_every_added_field_independently(varied_field):
    """The end-to-end test above only drives `policy_decision` through a
    real `create_action_plan` call — it holds `evidence_citations`,
    `rule_outcomes`, `risk_classification`, and `expiry` identical between
    its two plans by construction, so it cannot prove any of those four are
    actually part of the hash input. This test isolates `_canonical_hash`
    itself (the exact function `create_action_plan` calls to compute the
    persisted `plan_hash`) and proves each of the five newly-added fields,
    varied one at a time with every other field held byte-identical,
    changes the resulting hash — closing the coverage gap the end-to-end
    test leaves for the other four."""
    from app.services.runtime.service import _canonical_hash

    base_fields = {
        "semantic_snapshot_id": "snap-1", "ontology_release_id": "rel-1",
        "agent_id": "agent-1", "user_id": "user-1", "action_id": "action-1",
        "managed_action_binding_id": None, "binding_version": None,
        "parameters": {"status": "approved"}, "target_key": [["id", "row-1"]],
        "before_image_hash": "b" * 64, "version_hash": "v" * 64,
        "precondition_hashes": ["h1"], "idempotency_key": "idem-1",
        "evidence_citations": [{"source_id": "s1", "content_hash": "c" * 64}],
        "rule_outcomes": [{"rule_id": "r1", "result": "pass"}],
        "risk_classification": "single_instance_write",
        "policy_decision": {"allowed": True, "reason_code": "ALLOW"},
        "expiry": "2026-01-01T00:00:00+00:00",
    }
    varied_value_by_field = {
        "evidence_citations": [{"source_id": "s2", "content_hash": "d" * 64}],
        "rule_outcomes": [{"rule_id": "r2", "result": "fail"}],
        "risk_classification": "unscoped_proposal",
        "policy_decision": {"allowed": True, "reason_code": "ALLOW", "requires_hitl": True},
        "expiry": "2026-01-01T00:05:00+00:00",
    }

    baseline_hash = _canonical_hash(base_fields)
    varied_fields = dict(base_fields)
    varied_fields[varied_field] = varied_value_by_field[varied_field]
    varied_hash = _canonical_hash(varied_fields)

    assert varied_hash != baseline_hash, (
        f"changing only {varied_field!r} must change the persisted plan_hash"
    )


def test_create_action_plan_passes_every_added_field_to_the_hash_input(
    db, governed_snapshot, runtime_context, monkeypatch,
):
    """The previous two tests prove `_canonical_hash` is sensitive to each
    added field in isolation, and that the real call site wires at least
    `policy_decision` through end-to-end — neither proves `create_action_plan`
    itself still passes `evidence_citations`/`rule_outcomes`/
    `risk_classification`/`expiry` into the hash input dict (a future edit
    could silently drop one of these from that dict without either other
    test noticing). Captures the real dict `create_action_plan` builds for
    exactly one real call and asserts all five keys are present."""
    from app.services.runtime import service as service_module

    captured: dict = {}
    real_canonical_hash = service_module._canonical_hash

    def _capturing_hash(value):
        if isinstance(value, dict) and "idempotency_key" in value:
            captured.update(value)
        return real_canonical_hash(value)

    monkeypatch.setattr(service_module, "_canonical_hash", _capturing_hash)

    RuntimeService().create_action_plan(valid_plan_request(), runtime_context, db)

    for field in ("evidence_citations", "rule_outcomes", "risk_classification", "policy_decision", "expiry"):
        assert field in captured, f"create_action_plan's plan_hash input dict is missing {field!r}"


def test_create_action_plan_rejects_ineligible_action(db, governed_snapshot, runtime_context):
    db.query(Action).filter(Action.id == ACTION_ID).one().enabled = False
    db.commit()

    with pytest.raises(RuntimeAccessError) as exc:
        RuntimeService().create_action_plan(valid_plan_request(), runtime_context, db)
    assert exc.value.reason_code == "ACTION_NOT_ELIGIBLE"


def test_get_action_plan_returns_only_visible_plans(db, governed_snapshot, runtime_context):
    plan = RuntimeService().create_action_plan(valid_plan_request(), runtime_context, db)

    fetched = RuntimeService().get_action_plan(plan.id, runtime_context, db)
    assert fetched.id == plan.id
    assert fetched.plan_hash == plan.plan_hash

    other_principal = RuntimePrincipal(
        agent_id=AGENT_ID, user_id="user-other-001", security_domain_id=DOMAIN,
        audience="ontexus-runtime", scope=frozenset({"ontology:read"}), token_id="tok-svc-003",
    )
    other_context = RuntimeContext(principal=other_principal, correlation_id="corr-svc-003")
    with pytest.raises(RuntimeAccessError) as exc:
        RuntimeService().get_action_plan(plan.id, other_context, db)
    assert exc.value.reason_code == "POLICY_DENIED"


# ── S0 读取边界：investigate / action plan 也执行 data grant 的白名单和行策略 ──


def _restrict_grant(db, **fields):
    grant = db.query(OntologyDataGrant).filter_by(user_id=USER_ID).one()
    for key, value in fields.items():
        setattr(grant, key, value)
    db.commit()


def test_investigate_projects_and_filters_by_the_data_grant(db, governed_snapshot, runtime_context):
    _seed_entity_instance(db)
    _restrict_grant(db, property_allowlist=["supplier_id"])

    def investigate(query):
        return RuntimeService().investigate(
            InvestigationRequest(semantic_snapshot_id=SNAPSHOT_ID, query=query, ontology_id=ONTOLOGY_ID,
                                 entity_type="Supplier", filters={}, limit=20),
            runtime_context, db,
        ).result

    assert [r["row_data"] for r in investigate("SUP001")] == [{"supplier_id": "SUP001"}]
    assert investigate("pending") == []  # 不能用被隐藏的字段做匹配
    _restrict_grant(db, row_policy={"property": "status", "op": "eq", "value": "confirmed"})
    assert investigate("SUP001") == []


def test_action_plan_refuses_a_target_the_grant_cannot_see(db, governed_snapshot, runtime_context):
    _seed_entity_instance(db)
    _restrict_grant(db, entity_allowlist=["some-other-entity"])
    with pytest.raises(RuntimeAccessError, match="POLICY_DENIED"):
        RuntimeService().create_action_plan(
            valid_plan_request(target_selector={"instance_id": "inst-sup001"}), runtime_context, db)
