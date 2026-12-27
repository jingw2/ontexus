"""统一的 ontology data grant 判定（spec §4.5，S0 读取边界第一步）

Agent / MCP / 工具网关 / runtime 读取实例前都从这里取“此刻有效的 grant 分支”：
status active、在有效期内、用户在职且与本体同域、能力在角色上限内。
多条 grant 按完整分支 OR；分支内的实体、属性、关系白名单和行策略 AND，不跨分支拼接。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ontology import OntologyProject
from app.models.ontology_data_grant import OntologyDataGrant
from app.models.user import User
from app.services.agent.policy import (
    DATA_CAPABILITIES, PolicyDslInvalid, PolicyEvaluationError, compile_row_policy, evaluate_row_policy,
    role_data_capability_ceiling,
)


@dataclass(frozen=True)
class DataBranch:
    grant_id: str
    entity_allowlist: frozenset | None
    property_allowlist: frozenset | None
    relation_allowlist: frozenset | None
    row_policy: Any


def _utc(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _optional_set(values) -> frozenset | None:
    return None if values is None else frozenset(values)


def effective_data_branches(db: Session, *, user_id: str, ontology_id: str, capability: str,
                            now: datetime | None = None) -> list[DataBranch]:
    now = now or datetime.now(timezone.utc)
    user = db.get(User, user_id) if user_id else None
    project = db.get(OntologyProject, ontology_id) if ontology_id else None
    if user is None or project is None or not user.is_active:
        return []
    if user.security_domain_id != project.security_domain_id:
        return []
    # 角色上限只定义在 data 能力词表上；runtime 的 investigate / propose_action 等不在其中，
    # 不套用上限，但在职、同域、有效期照样检查
    if capability in DATA_CAPABILITIES and capability not in role_data_capability_ceiling(user.role):
        return []
    grants = db.execute(select(OntologyDataGrant).where(
        OntologyDataGrant.ontology_id == ontology_id,
        OntologyDataGrant.user_id == user_id,
        OntologyDataGrant.status == "active",
    )).scalars().all()
    branches = []
    for grant in grants:
        valid_from, valid_until = _utc(grant.valid_from), _utc(grant.valid_until)
        if capability not in (grant.capabilities or []):
            continue
        if (valid_from is not None and now < valid_from) or (valid_until is not None and now >= valid_until):
            continue
        try:
            row_policy = compile_row_policy(grant.row_policy)
        except PolicyDslInvalid:
            continue
        branches.append(DataBranch(
            grant_id=grant.id,
            entity_allowlist=_optional_set(grant.entity_allowlist),
            property_allowlist=_optional_set(grant.property_allowlist),
            relation_allowlist=_optional_set(grant.relation_allowlist),
            row_policy=row_policy,
        ))
    return branches


def has_data_capability(db: Session, *, user_id: str, ontology_id: str, capability: str,
                        now: datetime | None = None) -> bool:
    return bool(effective_data_branches(db, user_id=user_id, ontology_id=ontology_id,
                                        capability=capability, now=now))


def actor_claims(db: Session, user_id: str) -> dict:
    """行策略可引用的调用者声明；拿不到的声明不出现，引用它的行策略即拒绝"""
    user = db.get(User, user_id) if user_id else None
    if user is None:
        return {}
    return {"actor.user_id": user.id, "actor.security_domain_id": user.security_domain_id, "actor.role": user.role}


def _branch_allows(branch: DataBranch, entity_id: str, row_data: dict, actor: dict) -> bool:
    if branch.entity_allowlist is not None and entity_id not in branch.entity_allowlist:
        return False
    try:
        return evaluate_row_policy(branch.row_policy, row_data, actor)
    except (PolicyDslInvalid, PolicyEvaluationError, TypeError, ValueError):
        return False


def visible_row(branches: list[DataBranch], entity_id: str, row_data: dict, actor: dict) -> dict | None:
    """允许该行的分支各自投影，再取并集；没有分支允许时返回 None"""
    row_data = row_data or {}
    fields: set = set()
    allowed = False
    for branch in branches:
        if not _branch_allows(branch, entity_id, row_data, actor):
            continue
        allowed = True
        if branch.property_allowlist is None:
            return dict(row_data)
        fields |= branch.property_allowlist
    if not allowed:
        return None
    return {key: value for key, value in row_data.items() if key in fields}


def take_visible_page(rows, branches: list[DataBranch], actor: dict, limit: int,
                      query: str | None = None, terms: list[str] | None = None,
                      offset: int = 0) -> tuple[list[dict], int, bool]:
    """Return a visible page, its visible count, and iterator exhaustion.

    逐行判定并投影 row_data，凑满 limit 即停：过滤发生在截断之前。
    query 只匹配投影后的行，隐藏字段不能被用来探测（SQL 里的全文匹配只是预过滤）。
    terms 是模糊检索的令牌：命中任意一个才保留，同样只看投影后的行。
    offset 跳过投影后可见的前 N 行，用于集合类问题逐页枚举。

    The count is exact only when the input iterator is exhausted.  When a
    page fills, the caller receives ``exhausted=False`` and must treat the
    count as a lower bound.
    """
    visible = []
    visible_count = 0
    for row in rows:
        projected = visible_row(branches, row["entity_id"], row["row_data"], actor)
        if projected is None:
            continue
        if query or terms:
            haystack = json.dumps(projected, ensure_ascii=False).lower()
            if query and query.lower() not in haystack:
                continue
            if terms and not any(term in haystack for term in terms):
                continue
        visible_count += 1
        if visible_count <= offset:
            continue
        visible.append({**row, "row_data": projected})
        if len(visible) >= limit:
            return visible, visible_count, False
    return visible, visible_count, True


def take_visible(rows, branches: list[DataBranch], actor: dict, limit: int,
                 query: str | None = None, terms: list[str] | None = None,
                 offset: int = 0) -> list[dict]:
    """Backward-compatible visible page helper for callers that need rows."""
    return take_visible_page(rows, branches, actor, limit, query=query, terms=terms, offset=offset)[0]


def entity_prefilter(branches: list[DataBranch]) -> set | None:
    """SQL 预过滤用的实体集合；任一分支不限实体时返回 None"""
    if any(branch.entity_allowlist is None for branch in branches):
        return None
    return set().union(*(branch.entity_allowlist for branch in branches))


def sort_field_allowed(branches: list[DataBranch], field: str) -> bool:
    """按字段排序会泄漏它的值，所以每个分支都必须允许读这个字段"""
    return all(branch.property_allowlist is None or field in branch.property_allowlist for branch in branches)


def edge_visible(branches: list[DataBranch], relation_definition_id: str, source: dict | None,
                 target: dict | None, actor: dict) -> bool:
    """同一个分支同时允许关系类型和两端实例（source / target 为 {"entity_id", "row_data"}），不跨分支拼接"""
    if source is None or target is None:
        return False
    return any(
        (branch.relation_allowlist is None or relation_definition_id in branch.relation_allowlist)
        and _branch_allows(branch, source["entity_id"], source["row_data"] or {}, actor)
        and _branch_allows(branch, target["entity_id"], target["row_data"] or {}, actor)
        for branch in branches
    )


def relation_allowed(branches: list[DataBranch], relation_definition_id: str) -> bool:
    return any(branch.relation_allowlist is None or relation_definition_id in branch.relation_allowlist
               for branch in branches)
