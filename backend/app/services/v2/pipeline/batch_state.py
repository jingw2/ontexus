"""A 路线逐批执行时跨批次共享的状态（S1 T03 第二步）

一次运行里 _execute_route 会按批调用多次：schema 只用第一批推断，列基准取第一行，
去重在整个运行范围内成立（已见过的行摘要存在磁盘上的 SQLite，不随行数占内存），
清洗计数逐批累加。
"""
from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path


class SeenRows:
    """行摘要集合，存在本地 SQLite 文件里"""

    def __init__(self, path: Path):
        self._conn = sqlite3.connect(str(path))
        self._conn.execute("CREATE TABLE seen (digest BLOB PRIMARY KEY) WITHOUT ROWID")

    def add_new(self, key: str) -> bool:
        """第一次见到时记录并返回 True"""
        cursor = self._conn.execute("INSERT OR IGNORE INTO seen VALUES (?)",
                                    (hashlib.sha256(key.encode()).digest(),))
        return cursor.rowcount == 1

    def close(self) -> None:
        self._conn.close()


@dataclass
class RouteABatchState:
    seen: SeenRows
    inferred_schema: dict | None = None
    expected_cols: set | None = None
    cleansing: dict = field(default_factory=dict)

    @classmethod
    def create(cls, workdir: Path) -> "RouteABatchState":
        Path(workdir).mkdir(parents=True, exist_ok=True)
        return cls(seen=SeenRows(Path(workdir) / "seen-rows.sqlite"))

    def close(self) -> None:
        self.seen.close()
