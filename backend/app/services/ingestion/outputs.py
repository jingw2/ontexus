"""一次管道运行的一份输出（S1 T03 第二步）

逐批执行时输出按批写入本地 JSONL，内存里只留计数；整份数据一次处理时直接包住行列表。
两种情况都提供行迭代、填充统计和 CSV 导出，curated 数据集的生成走同一条路径。
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Iterator

from app.services.ingestion.records import RecordWriter, iter_jsonl_file


def safe_cell(value) -> str:
    """curated CSV 的单元格文本：None 为空，bytes 只给长度，嵌套值用 JSON"""
    if value is None:
        return ""
    if isinstance(value, bytes):
        return f"<{len(value)} bytes>"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


class RunOutput:
    def __init__(self, path: Path | None = None):
        self.path = Path(path) if path is not None else None
        self._file = open(self.path, "wb") if self.path is not None else None
        self._writer = RecordWriter(self._file) if self._file is not None else None
        self.rows: list[dict] | None = None if self.path is not None else []
        self.count = 0
        self.first_row: dict | None = None
        self.total_cells = 0
        self.filled_cells = 0

    @classmethod
    def from_rows(cls, rows: list[dict]) -> "RunOutput":
        output = cls()
        output.write(rows)
        return output

    def write(self, rows: list[dict]) -> None:
        for row in rows:
            if self.first_row is None:
                self.first_row = dict(row)
            self.count += 1
            self.total_cells += len(row)
            self.filled_cells += sum(1 for v in row.values() if v is not None and str(v).strip() != "")
            if self._writer is not None:
                # 落盘的输出只用来写 CSV：先转成单元格文本，读回时不依赖列类型，
                # 和整份内存处理写出的 CSV 一致（bytes 只给长度，不写出内容）
                self._writer.write({k: safe_cell(v) for k, v in row.items()})
            else:
                self.rows.append(row)

    def iter_rows(self) -> Iterator[dict]:
        if self.rows is not None:
            yield from self.rows
            return
        self._close()
        for batch in iter_jsonl_file(self.path, self._writer.schema.get("types") or {}):
            yield from batch

    def columns(self) -> list[str]:
        """所有行出现过的列（按首次出现顺序），不含原始文件内容列 content"""
        if self._writer is not None:
            keys = self._writer.columns
        else:
            keys, seen = [], set()
            for row in self.rows:
                for key in row:
                    if key not in seen:
                        seen.add(key)
                        keys.append(key)
        return [k for k in keys if k != "content"]

    def write_csv(self, path: Path) -> None:
        columns = self.columns()
        with open(path, "w", encoding="utf-8", newline="") as f:
            if not self.count:
                return
            writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore", restval="")
            writer.writeheader()
            for row in self.iter_rows():
                writer.writerow({k: safe_cell(row.get(k)) for k in columns})

    def _close(self) -> None:
        if self._file is not None and not self._file.closed:
            self._file.close()

    def discard(self) -> None:
        self._close()
        if self.path is not None:
            self.path.unlink(missing_ok=True)
