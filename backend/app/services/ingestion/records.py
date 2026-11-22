"""结构化记录的完整读取（设计 §4.2，S1 T03）

全量执行逐批读取一个 DatasetVersion 的全部记录，不经过预览上限。每行的来源位置放在
与 rows 一一对应的 provenance 里，不混进业务字段。带类型的快照存为 JSONL，列类型
记在版本的 schema_json["types"]，读回时还原 Decimal / 日期时间 / bytes。
"""
from __future__ import annotations

import base64
import csv
import io
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Iterable, Iterator

_TYPED = {Decimal: "decimal", datetime: "datetime", date: "date", time: "time", bytes: "bytes"}


@dataclass
class RecordBatch:
    rows: list[dict]
    provenance: list[dict]
    schema: dict = field(default_factory=dict)


def _type_name(value) -> str | None:
    # datetime 是 date 的子类，按精确类型取
    return _TYPED.get(type(value))


def _encode_value(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value)  # Decimal、UUID 等


_DECODERS = {
    "decimal": Decimal,
    "datetime": datetime.fromisoformat,
    "date": date.fromisoformat,
    "time": time.fromisoformat,
    "bytes": base64.b64decode,
}


def encode_records(rows: Iterable[dict], columns: list[str] | None = None) -> tuple[bytes, dict]:
    """把记录编码为 JSONL，返回 (字节, schema)；schema 含列顺序和需要还原的列类型。
    一列里的非空值类型不一致时不记录类型，读回时保持编码后的字符串，不做猜测"""
    columns = list(columns or [])
    seen = set(columns)
    kinds: dict[str, str | None] = {}
    mixed: set[str] = set()
    lines = []
    for row in rows:
        for key, value in row.items():
            if isinstance(value, (memoryview, bytearray)):  # psycopg2 把 bytea 读成 memoryview
                row[key] = value = bytes(value)
            if key not in seen:
                seen.add(key)
                columns.append(key)
            if value is None:
                continue
            kind = _type_name(value)
            if key not in kinds:
                kinds[key] = kind
            elif kinds[key] != kind:
                mixed.add(key)
        lines.append(json.dumps(row, ensure_ascii=False, default=_encode_value))
    types = {key: kind for key, kind in kinds.items() if kind and key not in mixed}
    schema = {"columns": columns}
    if types:
        schema["types"] = types
    return ("".join(line + "\n" for line in lines)).encode(), schema


def _decode_row(row: dict, types: dict) -> dict:
    for key, kind in types.items():
        value = row.get(key)
        if isinstance(value, str):
            try:
                row[key] = _DECODERS[kind](value)
            except (ValueError, ArithmeticError):
                pass  # 解码不了就保留原字符串
    return row


def json_safe_row(row: dict) -> dict:
    """接口返回用：Decimal / 日期时间转成字符串，bytes 只给长度（与 curated CSV 一致）"""
    out = {}
    for key, value in row.items():
        if isinstance(value, bytes):
            value = f"<{len(value)} bytes>"
        elif isinstance(value, (Decimal, datetime, date, time)):
            value = _encode_value(value)
        out[key] = value
    return out


def decode_jsonl(raw: bytes, types: dict) -> list[dict]:
    return [_decode_row(json.loads(line), types) for line in raw.decode("utf-8").splitlines() if line.strip()]


def _detect_format(version, raw: bytes, text: str) -> str:
    if version.format in ("jsonl", "json", "csv", "xlsx"):
        return version.format
    stripped = text.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        return "json"
    if raw[:2] == b"PK":
        return "xlsx"
    return "csv"


def _iter_rows(version, raw: bytes) -> tuple[list[str], Iterator[tuple[dict, dict]]]:
    """返回 (已知列, (row, provenance) 迭代器)"""
    text = raw.decode("utf-8", errors="replace").lstrip("﻿")
    fmt = _detect_format(version, raw, text)
    schema = version.schema_json or {}
    columns = list(schema.get("columns") or [])
    origin = {"dataset_version_id": version.id}

    if fmt == "jsonl":
        types = schema.get("types") or {}
        lines = (line for line in text.splitlines() if line.strip())
        return columns, (
            (_decode_row(json.loads(line), types), {**origin, "row_number": n})
            for n, line in enumerate(lines, start=1)
        )
    if fmt == "json":
        data = json.loads(text)
        if isinstance(data, dict):
            return columns, iter([(data, {**origin, "json_pointer": ""})])
        if isinstance(data, list):
            return columns, ((row, {**origin, "json_pointer": f"/{i}"}) for i, row in enumerate(data))
        return columns, iter([])
    if fmt == "xlsx":
        return columns, _iter_xlsx(raw, origin)
    reader = csv.DictReader(io.StringIO(text))
    return list(reader.fieldnames or columns), (
        (dict(row), {**origin, "row_number": n}) for n, row in enumerate(reader, start=1)
    )


def _iter_xlsx(raw: bytes, origin: dict) -> Iterator[tuple[dict, dict]]:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    try:
        headers: list[str] = []
        for ri, row in enumerate(wb.active.iter_rows(values_only=True)):
            if ri == 0:
                headers = [str(c) if c is not None else f"col_{i}" for i, c in enumerate(row)]
                continue
            values = {headers[i]: (val if val is not None else "") for i, val in enumerate(row) if i < len(headers)}
            yield values, {**origin, "row_number": ri}
    finally:
        wb.close()


def iter_dataset_records(version, storage, *, batch_size: int = 1000) -> Iterator[RecordBatch]:
    """逐批产出版本的全部记录；没有记录时产出一个空批次，带上已知列"""
    if not version.storage_uri:
        return
    columns, pairs = _iter_rows(version, storage.get_object(version.storage_uri))
    schema = {"columns": columns}
    rows: list[dict] = []
    provenance: list[dict] = []
    emitted = False
    for row, origin in pairs:
        rows.append(row)
        provenance.append(origin)
        if len(rows) >= batch_size:
            yield RecordBatch(rows=rows, provenance=provenance, schema=schema)
            emitted = True
            rows, provenance = [], []
    if rows or not emitted:
        yield RecordBatch(rows=rows, provenance=provenance, schema=schema)
