"""映射读取 Curated 数据集时读全部行，不在 10000 行处截断"""
from unittest.mock import patch

import pytest

from tests.v2.test_curated_mapping_access import _curated, _file_dataset, _h, _ontology, _routers_use_test_db, _user  # noqa: F401

ROWS = 10_001


def _limited_preview(rows_by_dataset):
    """与真实 preview 一样遵守 limit；limit=None 返回全部"""
    def preview(self, dataset_id, version_no, limit=100, **kwargs):
        rows = rows_by_dataset[dataset_id]
        return rows if limit is None else rows[:limit]
    return preview


def test_link_mapping_matches_keys_beyond_ten_thousand_rows(client, db):
    user = _user(db)
    project = _ontology(db, user)
    src = _curated(db, _file_dataset(db, user))
    tgt = _curated(db, _file_dataset(db, user))
    rows = {
        src.id: [{"order_id": str(i), "supplier": "S-0" if i < ROWS else "S-LAST"} for i in range(1, ROWS + 1)],
        tgt.id: [{"supplier_no": "S-LAST"}],
    }
    with patch("app.services.v2.dataset_service.DatasetService.preview", _limited_preview(rows)):
        r = client.post(f"/api/v2/ontologies/{project.id}/link-mappings",
                        json={"src_dataset_id": src.id, "tgt_dataset_id": tgt.id, "relation_type": "SUPPLIED_BY",
                              "src_key": "supplier", "tgt_key": "supplier_no"},
                        headers=_h(user))
    assert r.status_code in (200, 201), r.text


def test_apply_from_dataset_applies_every_row(client, db):
    from app.models.v2.mapping import OntologyMapping

    user = _user(db)
    project = _ontology(db, user)
    curated = _curated(db, _file_dataset(db, user))
    mapping = OntologyMapping(ontology_id=project.id, curated_dataset_id=curated.id, entity_class="Order",
                              field_mapping={})
    db.add(mapping)
    db.commit()
    rows = {curated.id: [{"order_id": str(i)} for i in range(ROWS)]}
    applied = []
    with patch("app.services.v2.dataset_service.DatasetService.preview", _limited_preview(rows)), \
            patch("app.services.v2.mapping.mapping_service.MappingService.apply_mapping",
                  lambda self, mapping_id, data: applied.append(len(data)) or {"applied": len(data)}):
        r = client.post(f"/api/v2/ontologies/{project.id}/mappings/{mapping.id}/apply-from-dataset",
                        headers=_h(user))
    assert r.status_code == 200, r.text
    assert applied == [ROWS]


def test_build_all_reads_every_curated_row(db, admin_user):
    from app.models.ontology import OntologyProject
    from app.models.v2.curated import CuratedDataset
    from app.models.v2.mapping import OntologyMapping
    from app.services.v2.mapping.mapping_service import MappingService

    onto = OntologyProject(name="all rows", domain="d", build_mode="pipeline_mapping", created_by=admin_user.id)
    ds = CuratedDataset(name="orders", status="approved", quality_score=0.9)
    db.add_all([onto, ds])
    db.commit()
    db.add(OntologyMapping(ontology_id=onto.id, curated_dataset_id=ds.id, entity_class="Order",
                           field_mapping={"__primary_key__": "order_id"}, status="draft", confidence=0.9))
    db.commit()
    rows = {ds.id: [{"order_id": str(i)} for i in range(ROWS)]}
    seen = []
    original = MappingService._rows_to_instances

    def count_rows(self, mapping, concept_id, data):
        seen.append(len(data))
        return original(self, mapping, concept_id, data[:3])  # 只物化少量实例，检查的是读到的行数

    with patch("app.services.v2.dataset_service.DatasetService.preview", _limited_preview(rows)), \
            patch.object(MappingService, "_rows_to_instances", count_rows), \
            patch.object(MappingService, "_write_neo4j", side_effect=lambda _s, _c, ents: len(ents), autospec=True), \
            patch.object(MappingService, "_write_neo4j_relations", return_value=None), \
            patch("app.services.v2.vector.chroma_service.ChromaService.upsert_entities", return_value=None):
        MappingService(db).build_all(onto.id)
    assert seen == [ROWS]
