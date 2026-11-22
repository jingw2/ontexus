"""S0 统一读取边界第一步：data grant 判定（spec §4.5）"""
import uuid
from datetime import datetime, timedelta, timezone

from app.models.ontology import OntologyProject
from app.models.ontology_data_grant import OntologyDataGrant
from app.models.security_domain import SecurityDomain
from app.models.user import User
from app.services.data_access import (
    actor_claims, effective_data_branches, entity_prefilter, has_data_capability, relation_allowed, visible_row,
)

DOMAIN = "00000000-0000-0000-0000-000000000001"
NOW = datetime(2026, 11, 22, 12, tzinfo=timezone.utc)


def _user(db, role="editor", domain=DOMAIN, active=True):
    user = User(id=str(uuid.uuid4()), username=f"u-{uuid.uuid4().hex[:8]}", email=f"{uuid.uuid4().hex[:8]}@t.com",
                password_hash="x", role=role, is_active=active, security_domain_id=domain)
    db.add(user)
    db.commit()
    return user


def _ontology(db, owner, domain=DOMAIN):
    project = OntologyProject(name="o", domain="d", created_by=owner.id, security_domain_id=domain)
    db.add(project)
    db.commit()
    return project


def _grant(db, user, ontology, capabilities=("read_instances",), **fields):
    grant = OntologyDataGrant(ontology_id=ontology.id, user_id=user.id, capabilities=list(capabilities),
                              created_by=user.id, **fields)
    db.add(grant)
    db.commit()
    return grant


def _branches(db, user, ontology, capability="read_instances"):
    return effective_data_branches(db, user_id=user.id, ontology_id=ontology.id, capability=capability, now=NOW)


def test_active_grant_with_capability_yields_one_branch(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology)
    assert len(_branches(db, user, ontology)) == 1
    assert has_data_capability(db, user_id=user.id, ontology_id=ontology.id, capability="read_instances", now=NOW)
    assert not _branches(db, user, ontology, capability="traverse_relations")


def test_grant_outside_its_validity_window_is_ignored(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, valid_until=NOW - timedelta(seconds=1))
    _grant(db, user, ontology, valid_from=NOW + timedelta(hours=1))
    assert _branches(db, user, ontology) == []


def test_revoked_grant_is_ignored(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, status="revoked")
    assert _branches(db, user, ontology) == []


def test_inactive_user_gets_nothing(db):
    user = _user(db, active=False)
    ontology = _ontology(db, user)
    _grant(db, user, ontology)
    assert _branches(db, user, ontology) == []


def test_cross_domain_grant_is_ignored(db):
    db.add(SecurityDomain(id="00000000-0000-0000-0000-0000000000d2", key="other"))
    db.commit()
    user = _user(db, domain="00000000-0000-0000-0000-0000000000d2")
    ontology = _ontology(db, _user(db))
    _grant(db, user, ontology)
    assert _branches(db, user, ontology) == []


def test_role_ceiling_caps_a_stale_grant(db):
    viewer = _user(db, role="viewer")
    ontology = _ontology(db, viewer)
    _grant(db, viewer, ontology, capabilities=("execute_instance_action",))
    assert _branches(db, viewer, ontology, capability="execute_instance_action") == []


def test_unknown_user_gets_nothing(db):
    owner = _user(db)
    ontology = _ontology(db, owner)
    assert effective_data_branches(db, user_id="", ontology_id=ontology.id, capability="read_instances") == []


def test_invalid_row_policy_drops_the_branch(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, row_policy={"property": "x", "op": "regex", "value": ".*"})
    assert _branches(db, user, ontology) == []


def test_branches_are_not_combined_across_grants(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, row_policy={"property": "region", "op": "eq", "value": "east"})
    _grant(db, user, ontology, property_allowlist=["name"])
    branches = _branches(db, user, ontology)
    actor = actor_claims(db, user.id)
    east = {"name": "a", "region": "east", "secret": 1}
    west = {"name": "b", "region": "west", "secret": 2}
    assert visible_row(branches, "E", east, actor) == east
    assert visible_row(branches, "E", west, actor) == {"name": "b"}


def test_row_policy_and_projection_apply_within_one_branch(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, entity_allowlist=["E"], property_allowlist=["name"],
           row_policy={"property": "owner", "op": "eq", "value_from": "actor.user_id"})
    branches = _branches(db, user, ontology)
    actor = actor_claims(db, user.id)
    assert visible_row(branches, "E", {"name": "a", "owner": user.id}, actor) == {"name": "a"}
    assert visible_row(branches, "E", {"name": "a", "owner": "someone"}, actor) is None
    assert visible_row(branches, "F", {"name": "a", "owner": user.id}, actor) is None


def test_missing_actor_claim_denies_the_row(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, row_policy={"property": "t", "op": "eq", "value_from": "actor.token_id"})
    assert visible_row(_branches(db, user, ontology), "E", {"t": "x"}, actor_claims(db, user.id)) is None


def test_prefilter_and_relation_allowlist(db):
    user = _user(db)
    ontology = _ontology(db, user)
    _grant(db, user, ontology, entity_allowlist=["E"], relation_allowlist=["R"])
    restricted = _branches(db, user, ontology)
    assert entity_prefilter(restricted) == {"E"}
    assert relation_allowed(restricted, "R") and not relation_allowed(restricted, "S")
    _grant(db, user, ontology)
    unrestricted = _branches(db, user, ontology)
    assert entity_prefilter(unrestricted) is None
    assert relation_allowed(unrestricted, "S")
