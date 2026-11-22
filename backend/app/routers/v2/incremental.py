"""v2 增量更新触发 API

回调需要 editor（审核触发需要 admin，与审批一致），并按来源授权校验：
同步完成要求对连接有 manage，Pipeline 完成要求 Pipeline 可读，审核触发要求数据集可读。
"""
from __future__ import annotations
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from app.database import SessionLocal
from app.deps import get_current_user, require_admin, require_editor
from app.models.user import User
from app.routers.v2.source_access import source_http_error
from app.services.source_access import (
    SourceAccessDenied, pipeline_readable, require_connection, require_dataset, require_pipeline,
)

router = APIRouter(dependencies=[Depends(get_current_user)])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@router.post("/connections/{connection_id}/sync-complete")
def notify_sync_complete(
    connection_id: str,
    dataset_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_editor),
):
    """
    数据连接同步完成的回调通知，触发下游 Pipeline 增量运行。
    """
    from app.models.v2.dataset import Dataset
    from app.models.v2.pipeline import Pipeline
    from app.services.v2.incremental.orchestrator import IncrementalOrchestrator
    try:
        require_connection(db, current_user, connection_id, "manage")
    except SourceAccessDenied as exc:
        raise source_http_error(exc) from exc
    dataset = db.get(Dataset, dataset_id)
    if dataset is None or dataset.source_connection_id != connection_id:
        raise source_http_error(SourceAccessDenied())
    orch = IncrementalOrchestrator(db)
    result = orch.on_connection_sync(connection_id, dataset_id)
    # 下游 Pipeline 照常触发，但只告诉调用者它能看到的那些
    result["triggered_pipelines"] = [
        item for item in result.get("triggered_pipelines", [])
        if (pl := db.get(Pipeline, item["pipeline_id"])) is not None and pipeline_readable(db, current_user, pl)
    ]
    return result


@router.post("/pipeline-runs/{run_id}/complete")
def notify_pipeline_complete(run_id: str, db: Session = Depends(get_db),
                             current_user: User = Depends(require_editor)):
    """
    Pipeline 运行完成的回调通知，更新 Curated Dataset 状态。
    """
    from app.models.v2.pipeline import PipelineRun
    from app.services.v2.incremental.orchestrator import IncrementalOrchestrator
    run = db.get(PipelineRun, run_id)
    try:
        if run is None:
            raise SourceAccessDenied()
        require_pipeline(db, current_user, run.pipeline_id)
    except SourceAccessDenied as exc:
        raise HTTPException(404, "Run not found") from exc
    orch = IncrementalOrchestrator(db)
    return orch.on_pipeline_success(run_id)


@router.post("/reviews/{review_id}/approve-trigger")
def trigger_on_approve(review_id: str, db: Session = Depends(get_db), current_user: User = Depends(require_admin)):
    """
    审核通过后自动触发 Ontology Mapping 增量写入。
    """
    from app.models.v2.curated import CuratedReview
    from app.services.v2.incremental.orchestrator import IncrementalOrchestrator
    review = db.get(CuratedReview, review_id)
    try:
        if review is None:
            raise SourceAccessDenied()
        require_dataset(db, current_user, review.curated_dataset_id, "read")
    except SourceAccessDenied as exc:
        raise HTTPException(404, "Review not found") from exc
    orch = IncrementalOrchestrator(db)
    return orch.on_review_approved(review_id)
