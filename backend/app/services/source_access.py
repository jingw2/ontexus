"""来源（Connection / Dataset）的显式授权判定与 grant 管理（设计 §4.1 v2.1、§4.5）

唯一的判定入口。有效能力 = 命中的 active、在有效期内、同安全域的 grant
（对象是该用户，或该用户当前的角色）能力并集，再与角色上限取交集；每次访问
都重新计算。quarantined 的来源对所有人为空，只能走管理员认领入口。

Dataset：inherit 用连接的能力；restricted 取连接能力与自身 grant 的交集（无
连接时只看自身）。Pipeline 产出的数据集、Pipeline 本身没有 grant，访问条件
是对全部输入来源都有 read。
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.models.v2.connection import Connection
from app.models.v2.dataset import Dataset
from app.models.v2.pipeline import Pipeline
from app.models.v2.source_access import SourceAccessGrant
from app.services.governance_audit import enqueue_audit

SOURCE_CAPABILITIES = ("read", "manage")
SOURCE_ROLE_CEILINGS = {"viewer": {"read"}, "editor": {"read", "manage"}, "admin": {"read", "manage"}}


class SourceGrantConflict(Exception):
    """409：code 为 GRANT_SLOT_ACTIVE / GRANT_NOT_ACTIVE / REVISION_CONFLICT / LAST_MANAGER / NOT_QUARANTINED"""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class SourceGrantInvalid(ValueError):
    """422：grant 内容本身不合法（能力、对象、跨域、角色上限）"""


class SourceAccessDenied(Exception):
    """visible=True：调用方能读到来源但缺少所需能力（403）；否则隐藏存在性（404）。"""

    def __init__(self, message: str = "source not found", *, visible: bool = False):
        super().__init__(message)
        self.visible = visible


def _as_utc(value):
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def _ceiling(actor) -> set[str]:
    return SOURCE_ROLE_CEILINGS.get(actor.normalized_role, SOURCE_ROLE_CEILINGS["viewer"])


def _actor_ok(actor, domain: str | None, lifecycle_state: str) -> bool:
    return (
        actor is not None and getattr(actor, "is_active", False)
        and domain is not None and actor.security_domain_id == domain
        and lifecycle_state == "active"
    )


def _active_grants(db: Session, actor, domain: str):
    """该用户在该域内当前生效的 grant 查询（调用方再按目标过滤）"""
    return db.query(SourceAccessGrant).filter(
        SourceAccessGrant.status == "active",
        SourceAccessGrant.security_domain_id == domain,
        or_(SourceAccessGrant.subject_user_id == actor.id,
            SourceAccessGrant.subject_role == actor.normalized_role),
    )


def _grant_caps(grants) -> set[str]:
    now = datetime.now(timezone.utc)
    caps: set[str] = set()
    for grant in grants:
        valid_from, valid_until = _as_utc(grant.valid_from), _as_utc(grant.valid_until)
        if (valid_from is None or valid_from <= now) and (valid_until is None or now < valid_until):
            caps.update(grant.capabilities or [])
    return caps


def connection_capabilities(db: Session, actor, connection: Connection) -> set[str]:
    if not _actor_ok(actor, connection.security_domain_id, connection.lifecycle_state):
        return set()
    grants = _active_grants(db, actor, connection.security_domain_id).filter(
        SourceAccessGrant.connection_id == connection.id)
    return _grant_caps(grants) & _ceiling(actor)


def dataset_capabilities(db: Session, actor, dataset: Dataset, _visiting: frozenset = frozenset()) -> set[str]:
    if dataset.produced_by_pipeline_id:
        # 产出数据集按产出时实际读取的输入判定；Pipeline 之后怎么改都不影响已产出的数据
        if not dataset.produced_from or dataset.id in _visiting:  # 输入未知或成环一律拒绝
            return set()
        for input_id in dataset.produced_from:
            source = db.get(Dataset, input_id)
            if source is None or "read" not in dataset_capabilities(db, actor, source, _visiting | {dataset.id}):
                return set()
        return {"read"}
    if dataset.lifecycle_state != "active":
        return set()
    connection = db.get(Connection, dataset.source_connection_id) if dataset.source_connection_id else None
    if connection is not None:
        caps = connection_capabilities(db, actor, connection)
        if dataset.access_mode == "inherit" or not caps:
            return caps
    elif dataset.access_mode == "inherit":
        return set()  # 无连接的数据集只能是 restricted；数据异常时按拒绝处理
    if not _actor_ok(actor, dataset.security_domain_id, dataset.lifecycle_state):
        return set()
    own = _grant_caps(_active_grants(db, actor, dataset.security_domain_id).filter(
        SourceAccessGrant.dataset_id == dataset.id)) & _ceiling(actor)
    return own if connection is None else caps & own


def _unselected_db_node(node) -> bool:
    if not isinstance(node, dict) or node.get("type") != "connector":
        return False
    config = node.get("config") or {}
    if str(config.get("source_type") or "").lower() not in {"mysql", "postgres", "postgresql"}:
        return False
    return not (config.get("connection_id") and (config.get("resource") or config.get("table")))


def pipeline_source_refs(db: Session, pipeline: Pipeline) -> tuple[set[str], set[str]]:
    """Pipeline 实际会读取的 (connection_ids, dataset_ids)，与运行时解析同源。"""
    from app.tasks.v2.pipeline_run import _collect_sources

    # 草稿里还没选连接或表的数据库节点不读取任何数据，不参与判定（否则草稿无法保存且会从列表消失）
    definition = dict(pipeline.definition or {})
    definition["nodes"] = [node for node in definition.get("nodes") or [] if not _unselected_db_node(node)]
    target = SimpleNamespace(definition=definition, source_dataset_id=pipeline.source_dataset_id, route=pipeline.route)
    try:
        sources = _collect_sources(db, target)
    except ValueError as exc:
        raise SourceAccessDenied(str(exc)) from exc
    connection_ids = {s["connection_id"] for s in sources if s.get("connection_id")}
    dataset_ids = {s["dataset_id"] for s in sources if s.get("dataset_id")}
    return connection_ids, dataset_ids


def pipeline_readable(db: Session, actor, pipeline: Pipeline, _visiting: frozenset = frozenset()) -> bool:
    try:
        connection_ids, dataset_ids = pipeline_source_refs(db, pipeline)
    except SourceAccessDenied:
        return False
    if not connection_ids and not dataset_ids:
        # 还没有任何来源（草稿，或来源已被删除）：只有创建者本人可见；改动前创建、没有记录创建者的，
        # 只有管理员可见（它不读取任何来源数据，留给管理员清理）
        if actor is None or not getattr(actor, "is_active", False):
            return False
        creator_id = getattr(pipeline, "created_by", None)
        return actor.id == creator_id if creator_id else actor.normalized_role == "admin"
    for connection_id in connection_ids:
        connection = db.get(Connection, connection_id)
        if connection is None or "read" not in connection_capabilities(db, actor, connection):
            return False
    for dataset_id in dataset_ids:
        dataset = db.get(Dataset, dataset_id)
        if dataset is None or "read" not in dataset_capabilities(db, actor, dataset, _visiting | {pipeline.id}):
            return False
    return True


def _require(caps: set[str], capability: str) -> None:
    if "read" not in caps:
        raise SourceAccessDenied()
    if capability not in caps:
        raise SourceAccessDenied(f"{capability} required", visible=True)


def require_connection(db: Session, actor, connection_id: str, capability: str) -> Connection:
    connection = db.get(Connection, connection_id)
    if connection is None:
        raise SourceAccessDenied()
    _require(connection_capabilities(db, actor, connection), capability)
    return connection


def require_dataset(db: Session, actor, dataset_id: str, capability: str) -> Dataset:
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        raise SourceAccessDenied()
    _require(dataset_capabilities(db, actor, dataset), capability)
    return dataset


def require_pipeline(db: Session, actor, pipeline_id: str) -> Pipeline:
    pipeline = db.get(Pipeline, pipeline_id)
    if pipeline is None or not pipeline_readable(db, actor, pipeline):
        raise SourceAccessDenied()
    return pipeline


def readable_connection_ids(db: Session, actor) -> set[str]:
    return {c.id for c in db.query(Connection).all() if "read" in connection_capabilities(db, actor, c)}


def readable_dataset_ids(db: Session, actor) -> set[str]:
    return {d.id for d in db.query(Dataset).all() if "read" in dataset_capabilities(db, actor, d)}


# ── grant 管理 ────────────────────────────────────────────────────────────────

def _audit(db: Session, *, domain: str, correlation_id: str, operation: str, actor_id: str) -> None:
    enqueue_audit(
        db.connection(), security_domain_id=domain, correlation_id=correlation_id, operation=operation,
        decision="allow", outcome="succeeded", actor_user_id=actor_id, retention_class="standard",
    )


def _slot_key(connection_id, dataset_id, subject_user_id, subject_role) -> str:
    target = f"c:{connection_id}" if connection_id else f"d:{dataset_id}"
    subject = f"u:{subject_user_id}" if subject_user_id else f"r:{subject_role}"
    return f"{target}:{subject}"


def _grant_dict(grant: SourceAccessGrant) -> dict:
    return {
        "id": grant.id, "connection_id": grant.connection_id, "dataset_id": grant.dataset_id,
        "subject_user_id": grant.subject_user_id, "subject_role": grant.subject_role,
        "capabilities": sorted(grant.capabilities or []), "revision": grant.revision, "status": grant.status,
        "valid_from": grant.valid_from, "valid_until": grant.valid_until, "created_by": grant.created_by,
        "revoked_by": grant.revoked_by, "created_at": grant.created_at, "updated_at": grant.updated_at,
        "revoked_at": grant.revoked_at,
    }


def _target(db: Session, connection_id, dataset_id):
    if (connection_id is None) == (dataset_id is None):
        raise SourceGrantInvalid("exactly one of connection_id / dataset_id is required")
    target = db.get(Connection, connection_id) if connection_id else db.get(Dataset, dataset_id)
    if target is None:
        raise SourceAccessDenied()
    if isinstance(target, Dataset) and (target.produced_by_pipeline_id or target.access_mode == "inherit"):
        raise SourceGrantInvalid("dataset grants apply only to restricted source datasets")
    return target


def _target_caps(db: Session, actor, target) -> set[str]:
    if isinstance(target, Connection):
        return connection_capabilities(db, actor, target)
    return dataset_capabilities(db, actor, target)


def _require_manager(db: Session, actor, target) -> set[str]:
    caps = _target_caps(db, actor, target)
    _require(caps, "manage")
    return caps


def _validate_capabilities(capabilities) -> list[str]:
    values = list(capabilities or [])
    if not values or len(set(values)) != len(values) or not set(values) <= set(SOURCE_CAPABILITIES):
        raise SourceGrantInvalid(f"capabilities must be a non-empty subset of {list(SOURCE_CAPABILITIES)}")
    return sorted(values)


def _check_subject(db: Session, domain: str, subject_user_id, subject_role, capabilities: list[str]) -> None:
    from app.models.user import User

    if (subject_user_id is None) == (subject_role is None):
        raise SourceGrantInvalid("exactly one of subject_user_id / subject_role is required")
    if subject_role is not None:
        if subject_role not in SOURCE_ROLE_CEILINGS:
            raise SourceGrantInvalid("subject_role must be viewer, editor or admin")
        ceiling = SOURCE_ROLE_CEILINGS[subject_role]
    else:
        user = db.get(User, subject_user_id)
        if user is None or not user.is_active or user.security_domain_id != domain:
            raise SourceGrantInvalid("subject user must be an active user in the source's security domain")
        ceiling = SOURCE_ROLE_CEILINGS.get(user.normalized_role, SOURCE_ROLE_CEILINGS["viewer"])
    if not set(capabilities) <= ceiling:
        raise SourceGrantInvalid("capabilities exceed the subject's role ceiling")


def _target_grants(db: Session, grant_or_target):
    if isinstance(grant_or_target, SourceAccessGrant):
        connection_id, dataset_id = grant_or_target.connection_id, grant_or_target.dataset_id
    else:
        connection_id = grant_or_target.id if isinstance(grant_or_target, Connection) else None
        dataset_id = grant_or_target.id if isinstance(grant_or_target, Dataset) else None
    query = db.query(SourceAccessGrant).filter(SourceAccessGrant.status == "active")
    if connection_id:
        return query.filter(SourceAccessGrant.connection_id == connection_id)
    return query.filter(SourceAccessGrant.dataset_id == dataset_id)


def _confers_manage_now(db: Session, grant: SourceAccessGrant) -> bool:
    """这条 grant 此刻是否真的让某个在职、同域、角色上限允许的用户拥有 manage"""
    from app.models.user import User

    if "manage" not in (grant.capabilities or []) or not _grant_caps([grant]):
        return False
    holders = db.query(User).filter(User.is_active.is_(True), User.security_domain_id == grant.security_domain_id)
    holders = holders.filter(User.id == grant.subject_user_id) if grant.subject_user_id else holders
    return any(
        "manage" in SOURCE_ROLE_CEILINGS.get(user.normalized_role, set())
        and (grant.subject_user_id or user.normalized_role == grant.subject_role)
        for user in holders.all()
    )


def _ensure_a_manager_remains(db: Session, grant: SourceAccessGrant, new_caps: list[str] | None) -> None:
    """撤销 / 降级后如果来源不再有任何实际可用的 manage，拒绝（LAST_MANAGER）。
    先锁住该来源的全部 active grant，避免两个管理员同时互相撤销。"""
    if new_caps is not None and "manage" in new_caps:
        return
    others = _target_grants(db, grant).filter(SourceAccessGrant.id != grant.id).with_for_update().all()
    if not any(_confers_manage_now(db, g) for g in others):
        raise SourceGrantConflict("LAST_MANAGER")


def grant_creator(db: Session, actor, *, connection_id: str | None = None,
                  dataset_id: str | None = None) -> SourceAccessGrant:
    """创建来源时给创建者的初始 grant；只 flush，由调用方的事务提交。"""
    grant = SourceAccessGrant(
        connection_id=connection_id, dataset_id=dataset_id, subject_user_id=actor.id,
        security_domain_id=actor.security_domain_id, capabilities=sorted(_ceiling(actor) & {"read", "manage"}),
        revision=1, status="active", created_by=actor.id,
        slot_key=_slot_key(connection_id, dataset_id, actor.id, None),
    )
    db.add(grant)
    db.flush()
    _audit(db, domain=actor.security_domain_id, correlation_id=f"source-grant:{grant.id}:create",
           operation="source.access-grant.creator", actor_id=actor.id)
    return grant


def create_source_grant(db: Session, *, actor, connection_id: str | None = None, dataset_id: str | None = None,
                        subject_user_id: str | None = None, subject_role: str | None = None,
                        capabilities, valid_from=None, valid_until=None) -> dict:
    target = _target(db, connection_id, dataset_id)
    actor_caps = _require_manager(db, actor, target)
    caps = _validate_capabilities(capabilities)
    if not set(caps) <= actor_caps:
        raise SourceAccessDenied("cannot grant capabilities beyond your own", visible=True)
    _check_subject(db, target.security_domain_id, subject_user_id, subject_role, caps)
    if valid_from is not None and valid_until is not None and valid_from >= valid_until:
        raise SourceGrantInvalid("valid_from must be earlier than valid_until")
    slot = _slot_key(connection_id, dataset_id, subject_user_id, subject_role)
    grant = db.query(SourceAccessGrant).filter(SourceAccessGrant.slot_key == slot).with_for_update().one_or_none()
    if grant is None:
        grant = SourceAccessGrant(
            connection_id=connection_id, dataset_id=dataset_id, subject_user_id=subject_user_id,
            subject_role=subject_role, security_domain_id=target.security_domain_id, capabilities=caps,
            revision=1, status="active", valid_from=valid_from, valid_until=valid_until,
            created_by=actor.id, slot_key=slot,
        )
        db.add(grant)
    elif grant.status == "active":
        raise SourceGrantConflict("GRANT_SLOT_ACTIVE")
    else:
        grant.capabilities, grant.status = caps, "active"
        grant.valid_from, grant.valid_until = valid_from, valid_until
        grant.revoked_by = grant.revoked_at = None
        grant.revision += 1
    db.flush()
    _audit(db, domain=target.security_domain_id, correlation_id=f"source-grant:{grant.id}:{grant.revision}",
           operation="source.access-grant.create", actor_id=actor.id)
    db.commit()
    return _grant_dict(grant)


def _grant_target(db: Session, grant: SourceAccessGrant):
    return db.get(Connection, grant.connection_id) if grant.connection_id else db.get(Dataset, grant.dataset_id)


def _locked_grant(db: Session, actor, grant_id: str, base_revision: int) -> SourceAccessGrant:
    grant = db.query(SourceAccessGrant).filter(SourceAccessGrant.id == grant_id).with_for_update().one_or_none()
    if grant is None:
        raise SourceAccessDenied()
    _require_manager(db, actor, _grant_target(db, grant))
    if grant.status != "active":
        raise SourceGrantConflict("GRANT_NOT_ACTIVE")
    if grant.revision != base_revision:
        raise SourceGrantConflict("REVISION_CONFLICT")
    return grant


def revise_source_grant(db: Session, *, actor, grant_id: str, capabilities, base_revision: int) -> dict:
    grant = _locked_grant(db, actor, grant_id, base_revision)
    caps = _validate_capabilities(capabilities)
    actor_caps = _target_caps(db, actor, _grant_target(db, grant))
    if not set(caps) <= actor_caps:
        raise SourceAccessDenied("cannot grant capabilities beyond your own", visible=True)
    _check_subject(db, grant.security_domain_id, grant.subject_user_id, grant.subject_role, caps)
    _ensure_a_manager_remains(db, grant, caps)
    grant.capabilities = caps
    grant.revision += 1
    db.flush()
    _audit(db, domain=grant.security_domain_id, correlation_id=f"source-grant:{grant.id}:{grant.revision}",
           operation="source.access-grant.revise", actor_id=actor.id)
    db.commit()
    return _grant_dict(grant)


def revoke_source_grant(db: Session, *, actor, grant_id: str, base_revision: int) -> dict:
    grant = _locked_grant(db, actor, grant_id, base_revision)
    _ensure_a_manager_remains(db, grant, None)
    grant.status, grant.revoked_by, grant.revoked_at = "revoked", actor.id, datetime.now(timezone.utc)
    grant.revision += 1
    db.flush()
    _audit(db, domain=grant.security_domain_id, correlation_id=f"source-grant:{grant.id}:{grant.revision}",
           operation="source.access-grant.revoke", actor_id=actor.id)
    db.commit()
    return _grant_dict(grant)


def list_source_grants(db: Session, *, actor, connection_id: str | None = None,
                       dataset_id: str | None = None) -> list[dict]:
    target = db.get(Connection, connection_id) if connection_id else db.get(Dataset, dataset_id)
    if target is None:
        raise SourceAccessDenied()
    _require_manager(db, actor, target)
    query = db.query(SourceAccessGrant)
    query = query.filter(SourceAccessGrant.connection_id == connection_id) if connection_id \
        else query.filter(SourceAccessGrant.dataset_id == dataset_id)
    return [_grant_dict(g) for g in query.order_by(SourceAccessGrant.created_at).all()]


def set_dataset_access_mode(db: Session, *, actor, dataset_id: str, access_mode: str) -> dict:
    dataset = db.get(Dataset, dataset_id)
    if dataset is None:
        raise SourceAccessDenied()
    _require_manager(db, actor, dataset)
    if access_mode not in ("inherit", "restricted"):
        raise SourceGrantInvalid("access_mode must be inherit or restricted")
    if dataset.produced_by_pipeline_id or (access_mode == "inherit" and not dataset.source_connection_id):
        raise SourceGrantInvalid("only datasets under a connection can inherit its access")
    if access_mode == "restricted" and dataset.access_mode == "inherit":
        # 收紧前先把操作者自己的 manage 落到数据集上，否则切换后无人可管理
        slot = _slot_key(None, dataset.id, actor.id, None)
        if db.query(SourceAccessGrant).filter(SourceAccessGrant.slot_key == slot).one_or_none() is None:
            grant_creator(db, actor, dataset_id=dataset.id)
    dataset.access_mode = access_mode
    db.commit()
    return {"id": dataset.id, "access_mode": dataset.access_mode}


# ── 存量隔离与认领 ────────────────────────────────────────────────────────────

def quarantined_sources(db: Session, *, admin=None) -> list[dict]:
    """管理员可认领的隔离来源；admin=None（dry-run 脚本）时不按域过滤。"""
    from app.models.user import User

    rows = list(db.query(Connection).filter(Connection.lifecycle_state == "quarantined").all())
    rows += db.query(Dataset).filter(Dataset.lifecycle_state == "quarantined").all()
    pipelines = db.query(Pipeline).all()
    refs = {}
    for pipeline in pipelines:
        try:
            refs[pipeline.id] = pipeline_source_refs(db, pipeline)
        except SourceAccessDenied:
            refs[pipeline.id] = (set(), set())
    inventory = []
    for row in rows:
        if admin is not None and row.security_domain_id != admin.security_domain_id:
            continue
        is_connection = isinstance(row, Connection)
        creator = db.get(User, row.created_by) if row.created_by else None
        suggested = creator if creator is not None and creator.is_active and creator.normalized_role in (
            "editor", "admin") else None
        inventory.append({
            "kind": "connection" if is_connection else "dataset",
            "id": row.id, "name": row.name, "security_domain_id": row.security_domain_id,
            "created_by": row.created_by,
            "created_by_active": creator.is_active if creator else None,
            "created_by_role": creator.normalized_role if creator else None,
            "suggested_owner_id": suggested.id if suggested else None,
            "dependent_dataset_count": db.query(Dataset).filter(
                Dataset.source_connection_id == row.id).count() if is_connection else 0,
            "referencing_pipeline_ids": sorted(
                pid for pid, (conn_ids, ds_ids) in refs.items() if row.id in (conn_ids if is_connection else ds_ids)),
        })
    return inventory


def claim_source(db: Session, *, admin, connection_id: str | None = None, dataset_id: str | None = None,
                 owner_user_id: str) -> dict:
    from app.models.user import User

    if (connection_id is None) == (dataset_id is None):
        raise SourceGrantInvalid("exactly one of connection_id / dataset_id is required")
    model = Connection if connection_id else Dataset
    target = db.query(model).filter(model.id == (connection_id or dataset_id)).with_for_update().one_or_none()
    domain = admin.security_domain_id
    if target is None or target.security_domain_id != domain:
        raise SourceAccessDenied()
    if target.lifecycle_state != "quarantined":
        raise SourceGrantConflict("NOT_QUARANTINED")
    owner = db.get(User, owner_user_id)
    if owner is None or not owner.is_active or owner.security_domain_id != domain \
            or owner.normalized_role not in ("editor", "admin"):
        raise SourceGrantInvalid("owner must be an active editor/admin in your security domain")
    target.security_domain_id = domain
    target.lifecycle_state = "active"
    slot = _slot_key(connection_id, dataset_id, owner.id, None)
    grant = db.query(SourceAccessGrant).filter(SourceAccessGrant.slot_key == slot).one_or_none()
    caps = sorted(SOURCE_ROLE_CEILINGS[owner.normalized_role])
    if grant is None:
        db.add(SourceAccessGrant(
            connection_id=connection_id, dataset_id=dataset_id, subject_user_id=owner.id,
            security_domain_id=domain, capabilities=caps, revision=1, status="active",
            created_by=admin.id, slot_key=slot,
        ))
    else:
        grant.capabilities, grant.status, grant.revoked_by, grant.revoked_at = caps, "active", None, None
        grant.revision += 1
    db.flush()
    _audit(db, domain=domain, correlation_id=f"source-claim:{target.id}", operation="source.claim", actor_id=admin.id)
    db.commit()
    return {"kind": "connection" if connection_id else "dataset", "id": target.id,
            "lifecycle_state": target.lifecycle_state, "owner_user_id": owner.id}
