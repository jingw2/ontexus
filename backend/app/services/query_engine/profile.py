"""Lazy per-release column value profiles for deterministic query planning."""
from __future__ import annotations

import json
import re
import threading
import weakref
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class ValueProfile:
    values: tuple[str, ...]
    truncated: bool = False


@dataclass(frozen=True)
class ValueGrounding:
    matches: tuple[dict[str, str], ...]
    candidate_columns: int
    profiled_columns: int
    ambiguous_matches: int = 0
    truncated: bool = False


_GROUNDING_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_GROUNDING_NUMERIC = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)$")
_GROUNDING_DATE = re.compile(
    r"^(?:\d{4}[-/]\d{1,2}(?:[-/]\d{1,2})?|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})$"
)
_GROUNDING_COMMON_WORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "date", "each", "every",
    "for", "from", "has", "have", "how", "in", "is", "it", "many", "name", "of",
    "on", "or", "record", "records", "row", "rows", "status", "the", "this", "to",
    "total", "type", "value", "what", "which", "with", "year", "true", "false",
})
_GROUNDING_UNSAFE_VALUE = re.compile(
    r"(?:ignore\s+(?:all|any|the|previous)\s+instructions?|system\s+message|developer\s+message|"
    r"assistant\s*[:>]|(?:select|insert|update|delete|drop|eval)\s*\(?|```|</?[A-Za-z])",
    re.IGNORECASE,
)
_GROUNDING_MAX_COLUMNS = 48
_GROUNDING_MAX_ROWS = 2000
_GROUNDING_MAX_VALUES_PER_COLUMN = 128
_GROUNDING_MAX_MATCHES = 24


def _query_values(db: Session, ontology_id: str, entity_id: str, column: str, limit: int) -> ValueProfile:
    if db.get_bind().dialect.name == "postgresql":
        statement = text(
            "SELECT DISTINCT row_data->>:column AS value FROM entity_instances "
            "WHERE ontology_id = :o AND entity_id = :e AND deleted_at IS NULL "
            "AND row_data->>:column IS NOT NULL ORDER BY value LIMIT :limit"
        )
        params = {"o": ontology_id, "e": entity_id, "column": column, "limit": limit + 1}
    else:
        path = '$."' + column.replace('"', '\\"') + '"'
        statement = text(
            "SELECT DISTINCT json_extract(row_data, :path) AS value FROM entity_instances "
            "WHERE ontology_id = :o AND entity_id = :e AND deleted_at IS NULL "
            "AND json_extract(row_data, :path) IS NOT NULL ORDER BY value LIMIT :limit"
        )
        params = {"o": ontology_id, "e": entity_id, "path": path, "limit": limit + 1}
    rows = db.execute(statement, params).scalars().all()
    truncated = len(rows) > limit
    values = tuple(sorted({str(value) for value in rows[:limit]}))
    return ValueProfile(values=values, truncated=truncated)


def _grounding_column_allowed(column: dict[str, Any]) -> bool:
    table = str(column.get("table") or "").strip()
    physical = str(column.get("column") or "").strip()
    logical = str(column.get("logical") or physical).strip()
    if not (_GROUNDING_IDENTIFIER.fullmatch(table)
            and _GROUNDING_IDENTIFIER.fullmatch(physical)):
        return False
    sensitivity = str(column.get("sensitivity") or "internal").casefold()
    if sensitivity not in {"public", "internal"}:
        return False
    constraints = column.get("constraints")
    if isinstance(constraints, dict):
        if constraints.get("sensitive") is True:
            return False
        constraint_sensitivity = str(constraints.get("sensitivity") or sensitivity).casefold()
        if constraint_sensitivity not in {"public", "internal"}:
            return False
    name = f"{logical} {physical}".casefold()
    if re.search(r"(?:^|[_\W])(?:id|uuid|key|identifier)(?:$|[_\W])", name):
        return False
    if re.search(r"(?:date|time|year|month|day)", name):
        return False
    value_type = str(column.get("type") or "").casefold()
    if any(token in value_type for token in ("int", "number", "numeric", "decimal", "float", "real")):
        return False
    if any(token in value_type for token in ("date", "time")):
        return False
    return True


def _grounding_value_allowed(value: str) -> bool:
    value = str(value or "").strip()
    if len(value) < 2 or len(value) > 120:
        return False
    if _GROUNDING_NUMERIC.fullmatch(value) or _GROUNDING_DATE.fullmatch(value):
        return False
    if "@" in value or re.match(r"(?:https?|ftp)://", value, re.IGNORECASE):
        return False
    if any(ord(char) < 32 for char in value):
        return False
    if _GROUNDING_UNSAFE_VALUE.search(value):
        return False
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]*", value.casefold())
    if tokens and all(token in _GROUNDING_COMMON_WORDS for token in tokens):
        return False
    return any(char.isalpha() for char in value)


def _literal_in_text(value: str, text_value: str) -> bool:
    value = " ".join(value.split())
    text_value = " ".join(str(text_value or "").split())
    if not value or not text_value:
        return False
    escaped = re.escape(value)
    return bool(re.search(
        rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])",
        text_value,
        re.IGNORECASE,
    ))


def ground_literal_values(
    db: Session,
    *,
    ontology_id: str,
    release_id: str,
    question_text: str,
    evidence_text: str = "",
    columns: list[dict[str, Any]],
    max_columns: int = _GROUNDING_MAX_COLUMNS,
    max_rows: int = _GROUNDING_MAX_ROWS,
    max_values_per_column: int = _GROUNDING_MAX_VALUES_PER_COLUMN,
    max_matches: int = _GROUNDING_MAX_MATCHES,
) -> ValueGrounding:
    """Find exact question/evidence phrases among bounded authorized values.

    The caller performs the release and data-grant checks.  This helper reads a
    bounded row sample once for all selected entities, never treats an absent
    value as evidence, and returns only positive matches from safe columns.
    ``release_id`` remains part of the API so callers cannot accidentally use
    an unpinned cache/query contract when this helper is reused.
    """
    if db is None or not ontology_id or not release_id or not isinstance(columns, list):
        return ValueGrounding((), 0, 0)
    raw_text = f"{question_text or ''} {evidence_text or ''}"
    text_value = " ".join(raw_text.split())[:12_000]
    normalized_text = text_value.casefold()
    if not text_value:
        return ValueGrounding((), 0, 0)

    candidates = [column for column in columns if isinstance(column, dict) and _grounding_column_allowed(column)]
    candidate_columns = len(candidates)
    candidates = candidates[:max(0, int(max_columns))]
    if not candidates:
        return ValueGrounding((), candidate_columns, 0)
    entity_ids = sorted({str(column.get("entity_id") or "") for column in candidates if column.get("entity_id")})
    if not entity_ids:
        return ValueGrounding((), candidate_columns, 0)

    statement = text(
        "SELECT entity_id, row_data FROM entity_instances "
        "WHERE ontology_id = :o AND entity_id = :e AND deleted_at IS NULL "
        "ORDER BY id LIMIT :limit"
    )
    rows = []
    truncated = False
    row_limit = max(1, int(max_rows)) + 1
    for entity_id in entity_ids:
        entity_rows = db.execute(statement, {
            "o": ontology_id,
            "e": entity_id,
            "limit": row_limit,
        }).mappings().all()
        if len(entity_rows) > max(0, int(max_rows)):
            truncated = True
        rows.extend(entity_rows[:max(0, int(max_rows))])

    by_entity: dict[str, list[dict[str, Any]]] = {}
    for column in candidates:
        by_entity.setdefault(str(column.get("entity_id") or ""), []).append(column)
    values_by_column: dict[tuple[str, str, str], set[str]] = {}
    for row in rows:
        row_data = row.get("row_data")
        if isinstance(row_data, (str, bytes, bytearray)):
            try:
                row_data = json.loads(row_data)
            except (TypeError, ValueError):
                continue
        if not isinstance(row_data, dict):
            continue
        entity_id = str(row.get("entity_id") or "")
        for column in by_entity.get(entity_id, []):
            physical = str(column.get("column") or "")
            value = row_data.get(physical)
            if value is None or isinstance(value, (dict, list, tuple, set)):
                continue
            value_text = str(value).strip()
            if not _grounding_value_allowed(value_text):
                continue
            key = (entity_id, str(column.get("table") or ""), physical)
            values = values_by_column.setdefault(key, set())
            if len(values) < max(1, int(max_values_per_column)):
                values.add(value_text)
            else:
                truncated = True

    found: dict[str, list[tuple[tuple[str, str, str], str]]] = {}
    for column in candidates:
        key = (str(column.get("entity_id") or ""), str(column.get("table") or ""), str(column.get("column") or ""))
        for value in values_by_column.get(key, ()):
            if " ".join(value.split()).casefold() not in normalized_text:
                continue
            if _literal_in_text(value, text_value):
                normalized = " ".join(value.casefold().split())
                found.setdefault(normalized, []).append((key, value))

    matches: list[dict[str, str]] = []
    ambiguous = 0
    for normalized, items in found.items():
        sources = {item[0] for item in items}
        raw_values = {item[1] for item in items}
        if len(sources) != 1 or len(raw_values) != 1:
            ambiguous += 1
            continue
        entity_id, table, column = next(iter(sources))
        value = sorted(item[1] for item in items)[0]
        matches.append({"entity_id": entity_id, "table": table, "column": column, "value": value})
    matches.sort(key=lambda item: (-len(item["value"]), item["table"], item["column"], item["value"]))
    return ValueGrounding(
        tuple(matches[:max(0, int(max_matches))]),
        candidate_columns,
        len(candidates),
        ambiguous,
        truncated or len(matches) > max(0, int(max_matches)),
    )


class ValueProfileCache:
    """Process-local cache keyed by release, entity and column."""

    def __init__(self, max_values: int = 300) -> None:
        self._max_values = max_values
        self._lock = threading.Lock()
        self._cache: dict[tuple[str, str, str, str], ValueProfile] = {}

    def profile(self, db: Session, *, ontology_id: str, release_id: str,
                entity_id: str, column: str) -> ValueProfile:
        key = (ontology_id, release_id, entity_id, column)
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None:
            return cached
        profile = _query_values(db, ontology_id, entity_id, column, self._max_values)
        with self._lock:
            if len(self._cache) > 4096:
                self._cache.clear()
            self._cache[key] = profile
        return profile


_ENGINE_CACHES: "weakref.WeakKeyDictionary[Any, ValueProfileCache]" = weakref.WeakKeyDictionary()
_ENGINE_LOCK = threading.Lock()


def profile_cache_for(db: Session) -> ValueProfileCache:
    """One profile cache per SQLAlchemy engine (sessions are short-lived)."""
    bind = db.get_bind()
    engine = getattr(bind, "engine", bind)
    with _ENGINE_LOCK:
        cache = _ENGINE_CACHES.get(engine)
        if cache is None:
            cache = ValueProfileCache()
            _ENGINE_CACHES[engine] = cache
    return cache
