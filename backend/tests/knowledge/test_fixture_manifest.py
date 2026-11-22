"""S1 T00：三类输入的合成验收集——确定性生成、manifest 与文件一致、每个 case 有验收期望"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3] / "test_data" / "knowledge"


def _generator():
    spec = importlib.util.spec_from_file_location("knowledge_generate", ROOT / "generate.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_manifest_requires_tail_facts():
    manifest = json.loads((ROOT / "manifest.json").read_text())
    cases = {c["id"]: c for c in manifest["cases"]}
    assert cases["structured-over-preview"]["expected_records"] == 10001
    assert cases["pdf-tail-evidence"]["expected_last_page"] == 12
    assert cases["text-tail-evidence"]["fact_offset"] > 4000


def test_generation_is_deterministic(tmp_path):
    gen = _generator()
    first = gen.generate(tmp_path / "a")
    second = gen.generate(tmp_path / "b")
    assert first == second
    for name in first["files"]:
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_generated_files_match_the_committed_manifest(tmp_path):
    gen = _generator()
    gen.generate(tmp_path)
    gen.validate_manifest(tmp_path, json.loads((ROOT / "manifest.json").read_text()))


def test_validate_manifest_rejects_a_changed_file(tmp_path):
    gen = _generator()
    manifest = gen.generate(tmp_path)
    (tmp_path / "orders.csv").write_bytes((tmp_path / "orders.csv").read_bytes() + b"\n")
    with pytest.raises(ValueError, match="orders.csv"):
        gen.validate_manifest(tmp_path, manifest)


def test_every_case_points_at_generated_files_and_has_an_expectation(tmp_path):
    gen = _generator()
    manifest = gen.generate(tmp_path)
    for case in manifest["cases"]:
        assert case["files"] and set(case["files"]) <= set(manifest["files"]), case["id"]
        assert any(key.startswith("expected_") or key == "fact_offset" for key in case), case["id"]


def test_inputs_carry_the_facts_the_cases_promise(tmp_path):
    import csv
    import io
    import xml.etree.ElementTree as ET

    from docx import Document
    from pypdf import PdfReader

    gen = _generator()
    manifest = gen.generate(tmp_path)
    cases = {c["id"]: c for c in manifest["cases"]}

    rows = list(csv.DictReader(io.StringIO((tmp_path / "orders.csv").read_text())))
    assert len(rows) == 10001 and rows[-1]["order_id"] == "10001"
    assert len({r["order_id"] for r in rows}) == 10001
    dup_case = cases["structured-cross-batch-duplicate"]
    dup_rows = list(csv.DictReader(io.StringIO((tmp_path / "orders_duplicates.csv").read_text())))
    assert len(dup_rows) == dup_case["expected_records"]
    assert len({tuple(r.values()) for r in dup_rows}) == dup_case["expected_unique_records"]
    first, second = (i for i, r in enumerate(dup_rows) if r["order_id"] == dup_case["expected_duplicate_key"])
    assert first // 1000 != second // 1000

    a, b = (tmp_path / "same-head-a.bin").read_bytes(), (tmp_path / "same-head-b.bin").read_bytes()
    assert a[:1024] == b[:1024] and a != b

    events = json.loads((tmp_path / "delivery_events.json").read_text())
    assert len(events["shipments"]) == cases["json-multiple-arrays"]["expected_records"]["shipments"]
    assert len(events["exceptions"]) == cases["json-multiple-arrays"]["expected_records"]["exceptions"]

    tree = ET.parse(tmp_path / "delivery_events.xml")
    ns = cases["xml-namespace"]["expected_namespace"]
    assert len(tree.getroot().findall(f"{{{ns}}}event")) == cases["xml-namespace"]["expected_records"]

    reader = PdfReader(str(tmp_path / "contract.pdf"))
    assert len(reader.pages) == 12
    assert cases["pdf-tail-evidence"]["expected_fact"] in reader.pages[11].extract_text()
    assert cases["pdf-tail-evidence"]["expected_fact"] not in reader.pages[0].extract_text()

    text = (tmp_path / "memo.txt").read_text()
    assert text.index(cases["text-tail-evidence"]["expected_fact"]) == cases["text-tail-evidence"]["fact_offset"]

    table = Document(str(tmp_path / "supplier_terms.docx")).tables[0]
    assert len(table.rows) - 1 == cases["docx-table"]["expected_rows"]

    contracts = json.loads((tmp_path / "contracts.json").read_text())
    assert sorted(c["payment_days"] for c in contracts) == [30, 60]
    assert len({c["supplier_name"] for c in contracts}) == 1

    suppliers = list(csv.DictReader(io.StringIO((tmp_path / "suppliers.csv").read_text())))
    same_name = [s for s in suppliers if s["name"] == cases["supplier-same-name"]["expected_name"]]
    assert len(same_name) == 2 and same_name[0]["supplier_no"] != same_name[1]["supplier_no"]


def test_docx_zip_entries_do_not_record_the_host_platform(tmp_path, monkeypatch):
    """zipfile 在 Windows 上把 create_system 记为 0，其他平台为 3；固定下来，manifest 才能跨平台一致"""
    import zipfile

    gen = _generator()
    monkeypatch.setattr(sys, "platform", "win32")
    gen.generate(tmp_path)
    with zipfile.ZipFile(tmp_path / "supplier_terms.docx") as docx:
        assert {info.create_system for info in docx.infolist()} == {3}
