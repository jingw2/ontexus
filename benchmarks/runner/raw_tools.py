"""Additive raw-data tools for the isolated full Ontexus benchmark harness.

Ported from the frozen ``extra_tools.py`` driver. The production runtime still
assembles ontology context and dispatches ontology descriptors through
``ToolGateway``. The four ``raw_*`` descriptors are local, read-only benchmark
tools used alongside those native tools.
"""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlparse

from app.runtime.langgraph_runtime import LangGraphRuntime, _seq

_RAW_NAMES = {
    "raw_get_database_info",
    "raw_describe_table",
    "raw_execute_query",
    "raw_execute_python",
}
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_WRITE_WORD = re.compile(
    r"\b(?:ATTACH|CREATE|DELETE|DETACH|DROP|INSERT|REINDEX|REPLACE|UPDATE|VACUUM|ALTER|PRAGMA\s+[^\s=]+\s*=)\b",
    re.IGNORECASE,
)


def _source_path(source: str | Path) -> Path:
    value = str(source)
    if value.startswith("file:"):
        parsed = urlparse(value)
        if parsed.netloc not in ("", "localhost"):
            raise ValueError("raw SQLite URI must refer to a local file")
        return Path(unquote(parsed.path))
    return Path(value)


def _sqlite_connect(source: str | Path) -> sqlite3.Connection:
    path = _source_path(source).resolve()
    uri = f"file:{path}?mode=ro&immutable=1"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only=1")
    timeout = float(os.environ.get("ONTEXUS_BENCH_SQLITE_TIMEOUT_S", "30"))
    if timeout > 0:
        deadline = time.monotonic() + timeout
        connection.set_progress_handler(
            lambda: 1 if time.monotonic() > deadline else 0, 10_000,
        )
    return connection


def _sqlite_source(sources: Iterable[str | Path]) -> str:
    paths = [str(s) for s in sources]
    if len(paths) != 1:
        raise ValueError("a SQLite raw tool requires exactly one database source")
    path = _source_path(paths[0])
    if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError("the raw SQLite tool requires a .db or .sqlite source")
    return paths[0]


def _rows(connection: sqlite3.Connection, sql: str, parameters: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    cursor = connection.execute(sql, parameters)
    return [{str(key): _json_safe(value) for key, value in dict(row).items()} for row in cursor.fetchall()]


def _json_safe(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _is_discovery_sql(query: str) -> bool:
    upper = str(query or "").upper().strip()
    return (upper.startswith(("PRAGMA", "DESCRIBE", "SHOW"))
            or "SELECT DISTINCT" in upper
            or "SQLITE_MASTER" in upper
            or "INFORMATION_SCHEMA" in upper)


def _query_key(query: str, limit: Any) -> tuple[str, int]:
    """Track only an exact SQL string and result limit for this turn."""
    return str(query), max(1, min(int(limit or 100), 200))


def _should_summarize_raw_sql(task_kind: str | None, query: str) -> bool:
    """Only DDR's native message-wise protocol creates summary model calls."""
    return task_kind == "financial_research" and not _is_discovery_sql(query)


def get_database_info(source: str | Path) -> dict[str, Any]:
    connection = _sqlite_connect(source)
    try:
        names = [str(row[0]) for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )]
        tables: list[dict[str, Any]] = []
        for name in names:
            if not _IDENTIFIER.fullmatch(name):
                continue
            columns = _rows(connection, f'PRAGMA table_info("{name}")')
            count = int(connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0])
            tables.append({
                "table_name": name,
                "row_count": count,
                "columns": [
                    {"name": str(row.get("name")), "type": str(row.get("type") or ""),
                     "not_null": bool(row.get("notnull")), "primary_key": bool(row.get("pk"))}
                    for row in columns
                ],
                "foreign_keys": _rows(connection, f'PRAGMA foreign_key_list("{name}")'),
            })
        return {"tables": tables, "table_count": len(tables)}
    finally:
        connection.close()


def describe_table(source: str | Path, table_name: str, limit: int = 5) -> dict[str, Any]:
    if not _IDENTIFIER.fullmatch(str(table_name)):
        raise ValueError("invalid table_name")
    limit = max(1, min(int(limit or 5), 20))
    connection = _sqlite_connect(source)
    try:
        exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        if exists is None:
            raise ValueError(f"unknown table: {table_name}")
        return {
            "table_name": table_name,
            "columns": _rows(connection, f'PRAGMA table_info("{table_name}")'),
            "foreign_keys": _rows(connection, f'PRAGMA foreign_key_list("{table_name}")'),
            "sample_rows": _rows(connection, f'SELECT * FROM "{table_name}" LIMIT {limit}'),
        }
    finally:
        connection.close()


def execute_query(source: str | Path, query: str, limit: int = 100) -> dict[str, Any]:
    statement = str(query or "").strip()
    if not statement:
        raise ValueError("query is required")
    if statement.endswith(";"):
        statement = statement[:-1].rstrip()
    if ";" in statement or _WRITE_WORD.search(statement):
        raise ValueError("only one read-only SELECT, WITH, or PRAGMA query is allowed")
    if not re.match(r"^(?:SELECT|WITH|PRAGMA)\b", statement, re.IGNORECASE):
        raise ValueError("only SELECT, WITH, or PRAGMA queries are allowed")
    limit = max(1, min(int(limit or 100), 200))
    connection = _sqlite_connect(source)
    try:
        cursor = connection.execute(statement)
        columns = [str(item[0]) for item in cursor.description or ()]
        rows = [dict(row) for row in cursor.fetchmany(limit)]
        return {"columns": columns, "rows": rows, "row_count": len(rows), "truncated": len(rows) == limit}
    finally:
        connection.close()


def execute_python(code: str, *, data_paths: list[Path], workdir: Path) -> dict[str, Any]:
    """Run Insight code through the harness's macOS sandbox."""
    if not data_paths:
        raise ValueError("at least one CSV data path is required")
    if not isinstance(code, str) or not code.strip():
        raise ValueError("code is required")
    from .sandbox import run_restricted_python

    result = run_restricted_python(code, workdir=Path(workdir), data_paths=[Path(p).resolve() for p in data_paths])
    return {"status": result.get("status"), "stdout": result.get("stdout", ""),
            "stderr": result.get("stderr", "")}


class FullRuntimeWithRawTools(LangGraphRuntime):
    """Production runtime plus isolated benchmark raw-data descriptors."""

    def _prepare(self, context):
        super()._prepare(context)
        raw_sources = context.extra.get("raw_sources") or []
        if isinstance(raw_sources, (str, Path)):
            raw_sources = [raw_sources]
        self._raw_sources = [str(source) for source in raw_sources]
        self._raw_workdir = Path(context.extra.get("raw_workdir") or tempfile.gettempdir())
        self._raw_workdir.mkdir(parents=True, exist_ok=True)
        self._raw_query_seen: set[tuple[str, int]] = set()

    def _build_messages_and_tools(self, context, assembled, events=None):
        messages, tools = super()._build_messages_and_tools(context, assembled, events)
        if not self._raw_sources:
            return messages, tools
        is_sqlite = len(self._raw_sources) == 1 and _source_path(self._raw_sources[0]).suffix.lower() in {".db", ".sqlite", ".sqlite3"}
        if is_sqlite:
            raw_tools = [
                ("raw_get_database_info", "Return read-only SQLite table names, columns, foreign keys, and row counts.", {}),
                ("raw_describe_table", "Describe one SQLite table with columns, keys, and sample rows.", {
                    "table_name": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 20}}),
                ("raw_execute_query", "Execute one read-only SELECT, WITH, or PRAGMA query against the raw SQLite database.", {
                    "query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 200}}),
            ]
        else:
            raw_tools = [("raw_execute_python", "Execute Python for read-only analysis of the supplied CSV files. Print computed values.", {
                "code": {"type": "string"}})]
        for name, description, properties in raw_tools:
            self._name_to_descriptor[name] = {"descriptor_id": name, "capability": "raw_read"}
            tools.append({"type": "function", "function": {"name": name, "description": description,
                         "parameters": {"type": "object", "properties": properties,
                                        "required": list(properties)}}})
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] += (
                "\n\nRaw benchmark tools are available for direct read-only source analysis. "
                "Use ontology tools for ontology-backed evidence and raw tools only for the supplied source."
            )
        return messages, tools

    def _record_model_insight(self, context, events, descriptor_id: str,
                              query_label: str, payload: dict[str, Any]) -> None:
        """Ask the same Flash caller to summarize substantive tool evidence.

        DDR's message-wise view is built from real ``insight_generated``
        events.  Both raw SQL and governed ontology queries can return genuine
        evidence, so both paths emit a model-authored summary rather than
        leaving an ontology-only turn without any message-wise context.
        """
        task_kind = context.extra.get("task_kind") if isinstance(context.extra, dict) else None
        if task_kind != "financial_research" or getattr(self, "caller", None) is None:
            return
        prompt = (
            "Summarize the factual result of this read-only query in one concise "
            "evidence-grounded sentence. Do not invent values.\n"
            f"QUERY: {query_label[:4000]}\n"
            f"RESULT: {json.dumps(payload, ensure_ascii=False, default=str)[:12000]}"
        )
        try:
            answer = self.caller(
                getattr(self, "_caller_info", {}) or {},
                [{"role": "system", "content": "You summarize database evidence."},
                 {"role": "user", "content": prompt}],
                [],
            )
            insight = str((answer or {}).get("content") or "").strip()
            if insight:
                _seq(events, context.turn_id, "insight_generated", {
                    "descriptor_id": descriptor_id, "query": query_label[:4000], "insight": insight,
                })
        except Exception as exc:
            _seq(events, context.turn_id, "insight_generation_failed", {
                "descriptor_id": descriptor_id, "detail": f"{type(exc).__name__}: {exc}"[:300],
            })

    def _execute_tool_call(self, context, events, call):
        name = str(call.get("name") or "")
        descriptor = getattr(self, "_name_to_descriptor", {}).get(name) or {}
        if descriptor.get("descriptor_id") not in _RAW_NAMES:
            result = super()._execute_tool_call(context, events, call)
            descriptor_id = str(result.get("descriptor_id") or descriptor.get("descriptor_id") or "")
            payload = result.get("payload")
            if (descriptor_id.startswith(("query:", "traverse:"))
                    and result.get("outcome") in {"read", "success"}
                    and isinstance(payload, dict)
                    and (payload.get("items") or payload.get("edges"))):
                self._record_model_insight(
                    context, events, descriptor_id,
                    f"{descriptor_id} {str(call.get('arguments_json') or '')[:2000]}",
                    payload,
                )
            return result
        try:
            arguments = json.loads(call.get("arguments_json") or "{}")
            descriptor_id = descriptor["descriptor_id"]
            if descriptor_id == "raw_get_database_info":
                payload = get_database_info(_sqlite_source(self._raw_sources))
            elif descriptor_id == "raw_describe_table":
                payload = describe_table(_sqlite_source(self._raw_sources), str(arguments.get("table_name") or ""), arguments.get("limit", 5))
            elif descriptor_id == "raw_execute_query":
                query = str(arguments.get("query") or "")
                limit = max(1, min(int(arguments.get("limit", 100) or 100), 200))
                cache_key = _query_key(query, limit)
                repeated = cache_key in self._raw_query_seen
                self._raw_query_seen.add(cache_key)
                payload = execute_query(_sqlite_source(self._raw_sources), query, limit)
                if repeated:
                    payload["repeated_query"] = True
                    payload["hint"] = "This exact read-only query was already executed in this turn. Reuse its result and finish or ask a different query."
            else:
                payload = execute_python(str(arguments.get("code") or ""), data_paths=[Path(x) for x in self._raw_sources],
                                         workdir=self._raw_workdir / context.turn_id)
            outcome = "read" if payload.get("status", "ok") != "error" else "error"
            _seq(events, context.turn_id, "tool_executed", {"descriptor_id": descriptor_id,
                 "outcome": outcome, "row_count": payload.get("row_count"), "status": payload.get("status")})
            result = {"descriptor_id": descriptor_id, "outcome": outcome, "payload": payload}
            # DDR's native protocol asks a small model call to turn each
            # non-discovery SQL result into a reusable insight, keeping the
            # evidence chain inside the runtime trajectory.
            if descriptor_id == "raw_execute_query" and outcome == "read":
                query = str(arguments.get("query") or "")
                task_kind = context.extra.get("task_kind") if isinstance(context.extra, dict) else None
                if _should_summarize_raw_sql(task_kind, query) and not payload.get("repeated_query"):
                    self._record_model_insight(
                        context, events, descriptor_id, f"SQL: {query[:4000]}", payload,
                    )
            return result
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"[:500]
            _seq(events, context.turn_id, "tool_executed", {"descriptor_id": descriptor["descriptor_id"],
                 "outcome": "rejected", "detail": detail})
            return {"descriptor_id": descriptor["descriptor_id"], "outcome": "rejected",
                    "payload": {"error": detail}}


__all__ = ["FullRuntimeWithRawTools", "describe_table", "execute_python", "execute_query", "get_database_info"]
