"""
v2 来源授权 API（设计 §4.1 v2.1 显式授权）
GET  /api/v2/source-access/connections/{id}/grants
GET  /api/v2/source-access/datasets/{id}/grants
POST /api/v2/source-access/grants
POST /api/v2/source-access/grants/{grant_id}/revisions
POST /api/v2/source-access/grants/{grant_id}/revoke
PUT  /api/v2/source-access/datasets/{id}/access-mode
GET  /api/v2/source-access/quarantine            (admin)
POST /api/v2/source-access/quarantine/claims     (admin)
"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.deps import get_current_user, get_db, require_admin, require_editor
from app.models.user import User
from app.services.source_access import (
    SourceAccessDenied, SourceGrantConflict, SourceGrantInvalid, claim_source, create_source_grant,
    list_source_grants, quarantined_sources, revise_source_grant, revoke_source_grant, set_dataset_access_mode,
)

router = APIRouter(dependencies=[Depends(get_current_user)])


def source_http_error(exc: Exception) -> HTTPException:
    """来源授权异常 → HTTP：无 read 隐藏为 404，有 read 缺能力 403，冲突 409，内容非法 422"""
    if isinstance(exc, SourceAccessDenied):
        if exc.visible:
            return HTTPException(403, "SOURCE_CAPABILITY_REQUIRED")
        return HTTPException(404, "SOURCE_NOT_FOUND")
    if isinstance(exc, SourceGrantConflict):
        return HTTPException(409, exc.code)
    return HTTPException(422, str(exc))


_ERRORS = (SourceAccessDenied, SourceGrantConflict, SourceGrantInvalid)


class GrantCreate(BaseModel):
    connection_id: Optional[str] = None
    dataset_id: Optional[str] = None
    subject_user_id: Optional[str] = None
    subject_role: Optional[str] = None
    capabilities: list[str]
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None


class GrantRevision(BaseModel):
    capabilities: list[str]
    base_revision: int


class GrantRevoke(BaseModel):
    base_revision: int


class AccessModeUpdate(BaseModel):
    access_mode: Literal["inherit", "restricted"]


class ClaimRequest(BaseModel):
    connection_id: Optional[str] = None
    dataset_id: Optional[str] = None
    owner_user_id: str


@router.get("/connections/{connection_id}/grants")
def list_connection_grants(connection_id: str, db: Session = Depends(get_db),
                           current_user: User = Depends(get_current_user)):
    try:
        return list_source_grants(db, actor=current_user, connection_id=connection_id)
    except _ERRORS as exc:
        raise source_http_error(exc) from exc


@router.get("/datasets/{dataset_id}/grants")
def list_dataset_grants(dataset_id: str, db: Session = Depends(get_db),
                        current_user: User = Depends(get_current_user)):
    try:
        return list_source_grants(db, actor=current_user, dataset_id=dataset_id)
    except _ERRORS as exc:
        raise source_http_error(exc) from exc


@router.post("/grants", status_code=201)
def create_grant(body: GrantCreate, db: Session = Depends(get_db), current_user: User = Depends(require_editor)):
    try:
        return create_source_grant(db, actor=current_user, **body.model_dump())
    except _ERRORS as exc:
        db.rollback()
        raise source_http_error(exc) from exc


@router.post("/grants/{grant_id}/revisions")
def revise_grant(grant_id: str, body: GrantRevision, db: Session = Depends(get_db),
                 current_user: User = Depends(require_editor)):
    try:
        return revise_source_grant(db, actor=current_user, grant_id=grant_id, capabilities=body.capabilities,
                                   base_revision=body.base_revision)
    except _ERRORS as exc:
        db.rollback()
        raise source_http_error(exc) from exc


@router.post("/grants/{grant_id}/revoke")
def revoke_grant(grant_id: str, body: GrantRevoke, db: Session = Depends(get_db),
                 current_user: User = Depends(require_editor)):
    try:
        return revoke_source_grant(db, actor=current_user, grant_id=grant_id, base_revision=body.base_revision)
    except _ERRORS as exc:
        db.rollback()
        raise source_http_error(exc) from exc


@router.put("/datasets/{dataset_id}/access-mode")
def update_access_mode(dataset_id: str, body: AccessModeUpdate, db: Session = Depends(get_db),
                       current_user: User = Depends(require_editor)):
    try:
        return set_dataset_access_mode(db, actor=current_user, dataset_id=dataset_id, access_mode=body.access_mode)
    except _ERRORS as exc:
        db.rollback()
        raise source_http_error(exc) from exc


@router.get("/quarantine")
def list_quarantine(db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    return quarantined_sources(db, admin=current_user)


@router.post("/quarantine/claims")
def claim(body: ClaimRequest, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    try:
        return claim_source(db, admin=current_user, **body.model_dump())
    except _ERRORS as exc:
        db.rollback()
        raise source_http_error(exc) from exc
