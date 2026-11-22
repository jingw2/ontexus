"""S1 验收用的确定性合成输入（供应链场景），不含任何真实业务数据。

    python test_data/knowledge/generate.py <output_dir>

同一 seed 两次生成的字节完全相同；manifest.json 记录每个文件的 SHA256 和每个验收 case 的期望。
改动生成逻辑后用 `--write-manifest` 重新生成 manifest，并在评审中说明期望为何变化。
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import random
import sys
import zipfile
from datetime import datetime
from pathlib import Path

SEED = 20260923
SUPPLIER_NAME = "Northwind Components"
PDF_FACT = "Late delivery penalty: 2.5% per week"
TEXT_FACT = "Supplier S-0042 suspended shipments on 2026-08-14"
XML_NS = "urn:ontexus:test:delivery"
FIXED_TIME = datetime(2026, 1, 1)


def _csv(rows: list[dict]) -> bytes:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue().encode()


def _orders(rng: random.Random) -> list[dict]:
    return [{
        "order_id": str(i),
        "supplier_ref": f"S-{rng.randint(1, 200):04d}",
        "quantity": str(rng.randint(1, 500)),
        "unit_price": f"{rng.uniform(1, 999):.2f}",
        "due_date": f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}",
    } for i in range(1, 10002)]


def _orders_with_duplicate(orders: list[dict]) -> list[dict]:
    rows = [dict(r) for r in orders[:2000]]
    rows.insert(1500, dict(rows[500]))  # 第 501 行在下一个 1000 行批次里再次出现
    return rows


def _same_head(rng: random.Random) -> tuple[bytes, bytes]:
    head = bytes(rng.getrandbits(8) for _ in range(4096))
    return head + b"tail-A", head + b"tail-B"


def _delivery_json(rng: random.Random) -> dict:
    return {
        "source": "carrier-feed",
        "shipments": [{"shipment_id": f"SH-{i}", "order_id": str(rng.randint(1, 10001)),
                       "legs": [{"seq": n, "port": rng.choice(["SHA", "RTM", "LAX"])} for n in range(1, 3)]}
                      for i in range(1, 26)],
        "exceptions": [{"shipment_id": f"SH-{i}", "reason": rng.choice(["customs", "weather", "capacity"])}
                       for i in range(1, 8)],
    }


def _delivery_xml(rng: random.Random) -> bytes:
    lines = ['<?xml version="1.0" encoding="UTF-8"?>', f'<feed xmlns="{XML_NS}">']
    for i in range(1, 31):
        lines.append(f'  <event id="EV-{i}"><order>{rng.randint(1, 10001)}</order>'
                     f'<status>{rng.choice(["picked", "shipped", "delayed"])}</status></event>')
    lines.append("</feed>")
    return ("\n".join(lines) + "\n").encode()


def _pdf(pages: list[list[str]]) -> bytes:
    """最小 PDF（Helvetica、纯 ASCII），不依赖 PDF 库，也不写入时间元数据"""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None,
               "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        text = "BT /F1 11 Tf 72 760 Td 14 TL " + " ".join(
            "(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") '" for line in lines
        ) + " ET"
        objects.append(f"<< /Length {len(text)} >>\nstream\n{text}\nendstream")
        content = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                       f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content} 0 R >>")
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n{body}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{offset:010d} 00000 n \n" for offset in offsets).encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _contract_pdf() -> bytes:
    pages = [[f"Supply Agreement - {SUPPLIER_NAME}", f"Page {n} of 12", f"Clause {n}.1 General terms continue."]
             for n in range(1, 12)]
    pages.append([f"Supply Agreement - {SUPPLIER_NAME}", "Page 12 of 12", f"Clause 12.4 {PDF_FACT}."])
    return _pdf(pages)


def _memo() -> tuple[bytes, int]:
    filler = "".join(f"Routine status line {n:04d} with no supplier facts.\n" for n in range(1, 120))
    text = filler + TEXT_FACT + ".\n"
    return text.encode(), len(filler)


def _docx() -> bytes:
    from docx import Document

    doc = Document()
    doc.add_paragraph("Supplier payment terms")
    table = doc.add_table(rows=1, cols=3)
    for cell, title in zip(table.rows[0].cells, ("supplier_no", "name", "payment_days")):
        cell.text = title
    for no, name, days in (("S-0042", SUPPLIER_NAME, "30"), ("S-0107", SUPPLIER_NAME, "45"),
                           ("S-0150", "Contoso Metals", "60")):
        for cell, value in zip(table.add_row().cells, (no, name, days)):
            cell.text = value
    props = doc.core_properties
    props.created = props.modified = props.last_printed = FIXED_TIME
    raw = io.BytesIO()
    doc.save(raw)
    # zip 条目时间戳会随生成时刻变化，统一改成固定时间；不压缩，避免字节随 zlib 版本变化
    out = io.BytesIO()
    with zipfile.ZipFile(raw) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_STORED) as dst:
        for item in src.infolist():
            info = zipfile.ZipInfo(item.filename, date_time=FIXED_TIME.timetuple()[:6])
            info.create_system = 3  # Windows 上默认为 0，会让字节随平台变化
            dst.writestr(info, src.read(item.filename))
    return out.getvalue()


def _contracts() -> list[dict]:
    return [
        {"contract_id": "C-2026-001", "supplier_name": SUPPLIER_NAME, "supplier_no": "S-0042",
         "payment_days": 30, "valid_from": "2026-01-01", "valid_until": "2026-12-31"},
        {"contract_id": "C-2026-017", "supplier_name": SUPPLIER_NAME, "supplier_no": "S-0042",
         "payment_days": 60, "valid_from": "2026-06-01", "valid_until": "2027-05-31"},
    ]


def _suppliers() -> list[dict]:
    return [
        {"supplier_no": "S-0042", "name": SUPPLIER_NAME, "country": "DE"},
        {"supplier_no": "S-0107", "name": SUPPLIER_NAME, "country": "US"},
        {"supplier_no": "S-0150", "name": "Contoso Metals", "country": "CN"},
    ]


def generate(output_dir: Path) -> dict:
    """写出全部输入，返回 manifest（文件 SHA256 + 验收 case）"""
    rng = random.Random(SEED)
    orders = _orders(rng)
    head_a, head_b = _same_head(rng)
    memo, fact_offset = _memo()
    events = _delivery_json(rng)
    files = {
        "orders.csv": _csv(orders),
        "orders_duplicates.csv": _csv(_orders_with_duplicate(orders)),
        "same-head-a.bin": head_a,
        "same-head-b.bin": head_b,
        "delivery_events.json": json.dumps(events, indent=2).encode(),
        "delivery_events.xml": _delivery_xml(rng),
        "contract.pdf": _contract_pdf(),
        "memo.txt": memo,
        "supplier_terms.docx": _docx(),
        "contracts.json": json.dumps(_contracts(), indent=2).encode(),
        "suppliers.csv": _csv(_suppliers()),
    }
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    for name, data in files.items():
        (output_dir / name).write_bytes(data)
    cases = [
        {"id": "structured-over-preview", "files": ["orders.csv"], "expected_records": 10001,
         "expected_last_key": "10001"},
        {"id": "structured-cross-batch-duplicate", "files": ["orders_duplicates.csv"], "expected_records": 2001,
         "expected_unique_records": 2000, "expected_duplicate_key": "501", "batch_size": 1000},
        {"id": "same-head-different-tail", "files": ["same-head-a.bin", "same-head-b.bin"],
         "expected_shared_prefix_bytes": 4096, "expected_digests_differ": True},
        {"id": "json-multiple-arrays", "files": ["delivery_events.json"],
         "expected_records": {"shipments": 25, "exceptions": 7}},
        {"id": "xml-namespace", "files": ["delivery_events.xml"], "expected_records": 30,
         "expected_namespace": XML_NS},
        {"id": "pdf-tail-evidence", "files": ["contract.pdf"], "expected_last_page": 12,
         "expected_fact": PDF_FACT},
        {"id": "text-tail-evidence", "files": ["memo.txt"], "fact_offset": fact_offset,
         "expected_fact": TEXT_FACT},
        {"id": "docx-table", "files": ["supplier_terms.docx"], "expected_rows": 3},
        {"id": "contract-conflict", "files": ["contracts.json"], "expected_conflict_field": "payment_days",
         "expected_values": [30, 60]},
        {"id": "supplier-same-name", "files": ["suppliers.csv"], "expected_name": SUPPLIER_NAME,
         "expected_distinct_objects": 2},
    ]
    return {
        "seed": SEED,
        "files": {name: {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                  for name, data in files.items()},
        "cases": cases,
    }


def validate_manifest(root: Path, manifest: dict) -> None:
    """root 下的文件必须与 manifest 的 SHA256 和字节数完全一致"""
    for name, expected in manifest["files"].items():
        path = Path(root) / name
        if not path.exists():
            raise ValueError(f"{name}: missing")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != expected["sha256"] or len(data) != expected["bytes"]:
            raise ValueError(f"{name}: content does not match manifest")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 and not sys.argv[1].startswith("--") else None
    if "--write-manifest" in sys.argv:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            result = generate(Path(tmp))
        (Path(__file__).parent / "manifest.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    elif target is not None:
        generate(target)
    else:
        sys.exit("usage: generate.py <output_dir> | --write-manifest")
