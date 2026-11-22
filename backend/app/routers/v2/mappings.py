"""v2 Ontology Mapping API — 含 Link Mapping 手动配置"""
from __future__ import annotations
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional
from app.database import SessionLocal
from app.deps import get_current_user, require_editor
from app.models.user import User
from app.routers.v2.source_access import source_http_error
from app.services.ontology_access import GrantDenied, require_project_grant
from app.services.publication.working_copy import OntologyWorkingCopyService
from app.services.source_access import SourceAccessDenied, require_dataset

router = APIRouter(dependencies=[Depends(get_current_user)])


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _project(capability: str, role_dependency=get_current_user):
    """项目授权：没有对应能力一律 404（不泄露本体是否存在）"""
    def dependency(ontology_id: str, db: Session = Depends(get_db), user: User = Depends(role_dependency)) -> User:
        try:
            require_project_grant(db, user, ontology_id, capability)
        except GrantDenied as exc:
            raise HTTPException(status_code=404, detail="ONTOLOGY_NOT_FOUND") from exc
        return user
    return dependency


_read_project = _project("read")
_edit_project = _project("edit", require_editor)


def _readable_datasets(db: Session, user: User, *dataset_ids: str) -> None:
    """映射引用的 Dataset 都要可读（来源授权），否则 404"""
    try:
        for dataset_id in dataset_ids:
            require_dataset(db, user, dataset_id, "read")
    except SourceAccessDenied as exc:
        raise source_http_error(exc) from exc


class SuggestRequest(BaseModel):
    dataset_name: str
    columns: list[str]
    sample_rows: list[dict] = []
    ontology_domain: str = ""


class CreateMappingRequest(BaseModel):
    curated_dataset_id: str
    entity_class: str
    entity_class_cn: Optional[str] = None
    field_mapping: dict
    primary_key_column: Optional[str] = None
    property_mappings: Optional[list[dict]] = None
    confidence: float = 1.0


@router.post("/{ontology_id}/mappings/suggest")
def suggest_mapping(ontology_id: str, body: SuggestRequest, db: Session = Depends(get_db), _=Depends(_edit_project)):
    from app.services.v2.mapping.auto_mapper import AutoMapper
    mapper = AutoMapper(db)
    suggestion = mapper.suggest_field_mapping(
        body.dataset_name, body.columns, body.sample_rows, body.ontology_domain
    )
    return {
        "entity_class": suggestion.entity_class,
        "entity_class_cn": suggestion.entity_class_cn,
        "description": suggestion.description,
        "primary_key_column": suggestion.primary_key_column,
        "field_mappings": [
            {
                "column_name": fm.column_name,
                "property_name": fm.property_name,
                "property_type": fm.property_type,
                "confidence": fm.confidence,
                "reason": fm.reason,
            }
            for fm in suggestion.field_mappings
        ],
    }


@router.post("/{ontology_id}/mappings")
def create_mapping(ontology_id: str, body: CreateMappingRequest, db: Session = Depends(get_db), current_user: User = Depends(_edit_project)):
    from app.services.v2.mapping.mapping_service import MappingService
    _readable_datasets(db, current_user, body.curated_dataset_id)
    def _write():
        svc = MappingService(db)
        field_mapping = dict(body.field_mapping or {})
        if body.property_mappings:
            field_mapping["__properties__"] = body.property_mappings
        mapping = svc.create_mapping(
            ontology_id=ontology_id,
            curated_dataset_id=body.curated_dataset_id,
            entity_class=body.entity_class,
            entity_class_cn=body.entity_class_cn,
            field_mapping=field_mapping,
            primary_key_column=body.primary_key_column,
            confidence=body.confidence,
        )
        return {"mapping_id": mapping.id, "status": mapping.status}
    return OntologyWorkingCopyService.mutate(db, ontology_id=ontology_id, actor_id=current_user.id, operation="mapping.create", callback=_write)


@router.get("/{ontology_id}/mappings")
def list_mappings(ontology_id: str, db: Session = Depends(get_db), _=Depends(_read_project)):
    from app.services.v2.mapping.mapping_service import MappingService
    from app.models.v2.dataset import Dataset
    from app.models.v2.curated import CuratedDataset
    svc = MappingService(db)
    mappings = svc.get_mappings(ontology_id)
    result = []
    for m in mappings:
        dataset_name = None
        row_count = None
        if m.curated_dataset_id:
            ds = db.query(Dataset).filter(Dataset.id == m.curated_dataset_id).first()
            if ds:
                dataset_name = ds.name
            else:
                cd = db.query(CuratedDataset).filter(CuratedDataset.id == m.curated_dataset_id).first()
                if cd:
                    dataset_name = cd.name
            from app.models.v2.dataset import DatasetVersion
            ver = db.query(DatasetVersion).filter(
                DatasetVersion.dataset_id == m.curated_dataset_id
            ).order_by(DatasetVersion.version_no.desc()).first()
            if ver:
                row_count = ver.rowcount
        result.append({
            "id": m.id,
            "curated_dataset_id": m.curated_dataset_id,
            "dataset_name": dataset_name,
            "row_count": row_count,
            "entity_class": m.entity_class,
            "field_mapping": m.field_mapping,
            "property_mappings": (m.field_mapping or {}).get("__properties__", []),
            "status": m.status,
            "confidence": m.confidence,
            "created_at": m.created_at.isoformat() if m.created_at else None,
        })
    return result


@router.post("/{ontology_id}/mappings/{mapping_id}/apply")
def apply_mapping(ontology_id: str, mapping_id: str, data: list[dict], db: Session = Depends(get_db), current_user: User = Depends(_edit_project)):
    from app.models.v2.mapping import OntologyMapping
    from app.services.v2.mapping.mapping_service import MappingService
    # 只能应用本体自己的映射：apply_mapping 按 id 查映射并写入映射所属的本体
    if db.query(OntologyMapping).filter(OntologyMapping.id == mapping_id,
                                        OntologyMapping.ontology_id == ontology_id).first() is None:
        raise HTTPException(404, "Mapping not found")
    def _write():
        svc = MappingService(db)
        return svc.apply_mapping(mapping_id, data)
    return OntologyWorkingCopyService.mutate(db, ontology_id=ontology_id, actor_id=current_user.id, operation="mapping.apply", callback=_write)


@router.post("/{ontology_id}/mappings/{mapping_id}/apply-from-dataset")
def apply_mapping_from_dataset(ontology_id: str, mapping_id: str, db: Session = Depends(get_db), current_user: User = Depends(_edit_project)):
    from app.models.v2.mapping import OntologyMapping
    from app.services.v2.mapping.mapping_service import MappingService
    from app.services.v2.dataset_service import DatasetService

    mapping = db.query(OntologyMapping).filter(
        OntologyMapping.id == mapping_id,
        OntologyMapping.ontology_id == ontology_id,
    ).first()
    if not mapping:
        raise HTTPException(404, "Mapping not found")
    if not mapping.curated_dataset_id:
        raise HTTPException(400, "Mapping has no curated_dataset_id")
    _readable_datasets(db, current_user, mapping.curated_dataset_id)

    try:
        ds_svc = DatasetService(db)
        data = ds_svc.preview(mapping.curated_dataset_id, 1, limit=10000)
    except Exception as e:
        raise HTTPException(500, f"Failed to read curated dataset: {e}")

    def _write():
        svc = MappingService(db)
        return svc.apply_mapping(mapping_id, data)
    return OntologyWorkingCopyService.mutate(db, ontology_id=ontology_id, actor_id=current_user.id, operation="mapping.apply-from-dataset", callback=_write)


@router.post("/{ontology_id}/mappings/build-all")
def build_all_mappings(ontology_id: str, db: Session = Depends(get_db), current_user: User = Depends(_edit_project)):
    from app.services.v2.mapping.mapping_service import MappingService
    from app.models.v2.mapping import OntologyLinkMapping
    def _write():
        svc = MappingService(db)
        result = svc.build_all(ontology_id)
        active_links = db.query(OntologyLinkMapping).filter(
            OntologyLinkMapping.ontology_id == ontology_id,
            OntologyLinkMapping.status == "active",
        ).count()
        inferred_links = db.query(OntologyLinkMapping).filter(
            OntologyLinkMapping.ontology_id == ontology_id,
            OntologyLinkMapping.status == "inferred",
        ).count()
        result["link_mappings_configured"] = active_links
        result["link_mappings_inferred"] = inferred_links
        return result
    return OntologyWorkingCopyService.mutate(db, ontology_id=ontology_id, actor_id=current_user.id, operation="mapping.build-all", callback=_write)


class LinkMappingCreate(BaseModel):
    src_dataset_id: str
    tgt_dataset_id: str
    relation_type: str
    src_key: str
    tgt_key: str


@router.post("/{ontology_id}/link-mappings")
def create_link_mapping(ontology_id: str, body: LinkMappingCreate, db: Session = Depends(get_db), current_user: User = Depends(_edit_project)):
    from app.models.v2.mapping import OntologyLinkMapping
    from app.services.v2.dataset_service import DatasetService
    _readable_datasets(db, current_user, body.src_dataset_id, body.tgt_dataset_id)

    svc = DatasetService(db)
    try:
        src_rows = svc.preview(body.src_dataset_id, 1, limit=10000)
        tgt_rows = svc.preview(body.tgt_dataset_id, 1, limit=10000)
    except Exception as e:
        raise HTTPException(400, f"Failed to preview datasets for link mapping: {e}")
    if not src_rows:
        raise HTTPException(400, "Source dataset has no rows")
    if not tgt_rows:
        raise HTTPException(400, "Target dataset has no rows")
    if body.src_key not in src_rows[0]:
        raise HTTPException(400, f"Source key '{body.src_key}' not found in source dataset")
    if body.tgt_key not in tgt_rows[0]:
        raise HTTPException(400, f"Target key '{body.tgt_key}' not found in target dataset")

    tgt_values = {str(row.get(body.tgt_key, "")).strip() for row in tgt_rows if row.get(body.tgt_key)}
    match_count = sum(1 for row in src_rows if str(row.get(body.src_key, "")).strip() in tgt_values)
    if match_count == 0:
        raise HTTPException(400, "Link mapping produced 0 matches; choose different source/target keys")

    def _write():
        lm = OntologyLinkMapping(
            ontology_id=ontology_id,
            src_dataset_id=body.src_dataset_id,
            tgt_dataset_id=body.tgt_dataset_id,
            relation_type=body.relation_type,
            src_key=body.src_key,
            tgt_key=body.tgt_key,
            status="active",
        )
        db.add(lm); db.flush()
        return {"link_mapping_id": lm.id, "relation_type": lm.relation_type, "match_count": match_count}
    return OntologyWorkingCopyService.mutate(db, ontology_id=ontology_id, actor_id=current_user.id, operation="mapping.link-create", callback=_write)


@router.get("/{ontology_id}/link-mappings")
def list_link_mappings(ontology_id: str, db: Session = Depends(get_db), _=Depends(_read_project)):
    from app.models.v2.mapping import OntologyLinkMapping
    links = db.query(OntologyLinkMapping).filter(
        OntologyLinkMapping.ontology_id == ontology_id
    ).all()
    return [{
        "id": l.id, "src_dataset_id": l.src_dataset_id, "tgt_dataset_id": l.tgt_dataset_id,
        "relation_type": l.relation_type, "src_key": l.src_key, "tgt_key": l.tgt_key,
        "status": l.status,
    } for l in links]
