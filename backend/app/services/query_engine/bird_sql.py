"""Small, release-scoped SQL planner used by the structured-data fast path.

The planner deliberately emits SQL only when the question can be mapped to the
published catalog without guessing a table or a join.  Ambiguous questions
return ``None`` and continue through the normal model/tool loop.  It never
reads benchmark answers or opens a source database.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from itertools import combinations
import json
import re
from typing import Any, Callable

from .catalog import JoinEdge, SchemaCatalog, TableSpec, ColumnSpec


@dataclass(frozen=True)
class CompiledSQL:
    sql: str
    confidence: float
    rationale: str
    tables: tuple[str, ...]


@dataclass(frozen=True)
class _Predicate:
    table: str
    column: str
    operator: str
    value: str | None


_STOPWORDS = {
    "name", "id", "date", "year", "time", "text", "number", "code", "type",
    "value", "count", "status", "format", "language", "artist", "title",
    "score", "points", "position", "age", "size", "price", "amount", "cost",
}
_NUMERIC = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)$")
_COMPARISON = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b\s*(=|<>|!=|>=|<=|>|<)\s*(?:'([^']*)'|\"([^\"]*)\"|(-?(?:\d+(?:\.\d*)?|\.\d+)))",
    re.I,
)


def _quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _literal(value: str) -> str:
    return value if _NUMERIC.fullmatch(value) else "'" + value.replace("'", "''") + "'"


def _fold(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _tokens(value: str) -> set[str]:
    return {token for token in re.findall(r"[A-Za-z][A-Za-z0-9_]*", value.casefold())
            if len(token) > 2 and token not in _STOPWORDS}


def _column_candidates(catalog: SchemaCatalog, name: str) -> list[tuple[TableSpec, ColumnSpec]]:
    folded = _fold(name)
    result = []
    for table in catalog.tables.values():
        for column in table.columns:
            if _fold(column.name) == folded:
                result.append((table, column))
    return result


def _table_named(catalog: SchemaCatalog, name: str) -> TableSpec | None:
    folded = name.casefold()
    return next((table for table in catalog.tables.values() if table.name.casefold() == folded), None)


def _resolve_column(catalog: SchemaCatalog, name: str, text: str) -> tuple[TableSpec, ColumnSpec] | None:
    candidates = _column_candidates(catalog, name)
    if len(candidates) == 1:
        return candidates[0]
    mentioned = [pair for pair in candidates if _fold(pair[0].name) in _fold(text)]
    if len(mentioned) == 1:
        return mentioned[0]
    return None


def _explicit_predicates(catalog: SchemaCatalog, text: str) -> list[_Predicate]:
    result: list[_Predicate] = []
    seen: set[tuple[str, str, str, str | None]] = set()
    for match in _COMPARISON.finditer(text):
        table_name, name, operator = match.group(1), match.group(2), match.group(3)
        value = next((part for part in match.groups()[3:] if part is not None), None)
        table = _table_named(catalog, table_name)
        resolved = (table, table.column(name)) if table is not None else None
        if resolved is None or resolved[1] is None:
            continue
        table, column = resolved
        item = _Predicate(table.name, column.name, operator, value)
        key = (item.table, item.column, item.operator, item.value)
        if key not in seen:
            seen.add(key)
            result.append(item)
    for match in re.finditer(
        r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b\s+between\s+(-?(?:\d+(?:\.\d*)?|\.\d+))\s+and\s+(-?(?:\d+(?:\.\d*)?|\.\d+))",
        text, re.I,
    ):
        table_name, column_name = match.group(1), match.group(2)
        table = _table_named(catalog, table_name)
        resolved = (table, table.column(column_name)) if table is not None else None
        if resolved is None or resolved[1] is None:
            continue
        table, column = resolved
        item = _Predicate(table.name, column.name, "BETWEEN", f"{match.group(3)} AND {match.group(4)}")
        key = (item.table, item.column, item.operator, item.value)
        if key not in seen:
            seen.add(key)
            result.append(item)
    return result


def _find_path(catalog: SchemaCatalog, start: set[str], target: set[str]) -> list[JoinEdge] | None:
    needed = start | target
    if len(needed) <= 1:
        return []
    adjacency: dict[str, list[tuple[str, JoinEdge]]] = {}
    for edge in catalog.joins:
        adjacency.setdefault(edge.source_table, []).append((edge.target_table, edge))
        adjacency.setdefault(edge.target_table, []).append((edge.source_table, edge))
    roots = list(start or target)
    parent: dict[str, tuple[str, JoinEdge] | None] = {root: None for root in roots}
    queue = deque(roots)
    while queue:
        node = queue.popleft()
        for neighbour, edge in adjacency.get(node, []):
            if neighbour not in parent:
                parent[neighbour] = (node, edge)
                queue.append(neighbour)
    if not target.issubset(parent):
        return None
    edges: list[JoinEdge] = []
    seen: set[tuple[str, str, str, str]] = set()
    for target_name in target:
        node = target_name
        while parent.get(node) is not None:
            previous, edge = parent[node]  # type: ignore[misc]
            key = (edge.source_table, edge.source_column, edge.target_table, edge.target_column)
            if key not in seen:
                seen.add(key)
                edges.append(edge)
            node = previous
    return edges


def _join_condition(edge: JoinEdge, tables: set[str]) -> str:
    left = f"{_quote(edge.source_table)}.{_quote(edge.source_column)}"
    right = f"{_quote(edge.target_table)}.{_quote(edge.target_column)}"
    return f"{left} = {right}"


def _metric_column(catalog: SchemaCatalog, text: str, candidates: list[tuple[TableSpec, ColumnSpec]]) -> tuple[TableSpec, ColumnSpec] | None:
    functions = re.findall(r"(?:MAX|MIN|AVG|SUM)\s*\(\s*([A-Za-z_][A-Za-z0-9_]*)", text, re.I)
    for name in functions:
        resolved = _resolve_column(catalog, name, text)
        if resolved is not None:
            return resolved
    numeric = [pair for pair in candidates if pair[1].type.casefold() in {"integer", "number", "float", "decimal", "real"}]
    return numeric[0] if len(numeric) == 1 else None


def _select_columns(catalog: SchemaCatalog, text: str, predicates: list[_Predicate]) -> list[tuple[TableSpec, ColumnSpec]]:
    pred_keys = {(p.table, p.column) for p in predicates}
    found: list[tuple[TableSpec, ColumnSpec]] = []
    for table in catalog.tables.values():
        for column in table.columns:
            if (table.name, column.name) in pred_keys:
                continue
            if re.search(r"\b" + re.escape(column.name.casefold()) + r"\b", text.casefold()):
                found.append((table, column))
    return found


def _qualified_columns(catalog: SchemaCatalog, text: str) -> list[tuple[TableSpec, ColumnSpec]]:
    """Return only fields written as an explicit ``table.column`` pair."""
    found: list[tuple[TableSpec, ColumnSpec]] = []
    seen: set[tuple[str, str]] = set()
    for match in re.finditer(r"\b([A-Za-z_][A-Za-z0-9_]*)\.([A-Za-z_][A-Za-z0-9_]*)\b", text):
        table = _table_named(catalog, match.group(1))
        column = table.column(match.group(2)) if table is not None else None
        if table is None or column is None or (table.name, column.name) in seen:
            continue
        seen.add((table.name, column.name))
        found.append((table, column))
    return found


def _where(predicates: list[_Predicate], joins: list[JoinEdge], tables: set[str]) -> str:
    parts = [_join_condition(edge, tables) for edge in joins]
    for predicate in predicates:
        field = f"{_quote(predicate.table)}.{_quote(predicate.column)}"
        if predicate.operator in {"IS NULL", "IS NOT NULL"}:
            parts.append(f"{field} {predicate.operator}")
        elif predicate.operator == "BETWEEN":
            parts.append(f"{field} BETWEEN {predicate.value}")
        elif predicate.operator == "LIKE":
            parts.append(f"{field} LIKE {_literal(predicate.value or '')}")
        else:
            parts.append(f"{field} {predicate.operator} {_literal(predicate.value or '')}")
    return " WHERE " + " AND ".join(parts) if parts else ""


def compile_sql_question(*, catalog: SchemaCatalog, question_text: str,
                         values_for: Callable[[str, str], tuple[str, ...]] | None = None,
                         task_input: dict[str, Any] | None = None) -> CompiledSQL | None:
    """Compile a high-confidence structured question into read-only SQLite SQL.

    ``task_input`` is supplied by the benchmark adapter or a normal API caller
    and may contain an evidence string.  It is context, never an answer source.
    """
    question = str(question_text or "").strip()
    evidence = str((task_input or {}).get("evidence") or "").strip()
    text = f"{question} {evidence}".strip()
    if not question:
        return None
    explicit_columns = _qualified_columns(catalog, text)
    if not explicit_columns:
        return None
    predicates = _explicit_predicates(catalog, text)
    pred_keys = {(p.table, p.column) for p in predicates}
    selected = [pair for pair in explicit_columns if (pair[0].name, pair[1].name) not in pred_keys]
    mentioned_tables = {table.name for table, _ in selected} | {p.table for p in predicates}
    if not mentioned_tables:
        # A question that names a table but no field can still be a count only
        # when the catalog has exactly one table.  Otherwise model planning is
        # safer than guessing.
        return None

    path = _find_path(catalog, {p.table for p in predicates}, mentioned_tables)
    if path is None:
        return None
    tables = set(mentioned_tables)
    for edge in path:
        tables.update((edge.source_table, edge.target_table))
    from_sql = " FROM " + ", ".join(_quote(table) for table in sorted(tables))
    where = _where(predicates, path, tables)
    lower = question.casefold()
    metric = _metric_column(catalog, text, selected)
    if re.search(r"\b(how many|number of|count of)\b", lower):
        if not predicates and not re.search(r"\b(all|total)\b", lower):
            return None
        return CompiledSQL(f"SELECT COUNT(*){from_sql}{where}", .91, "explicit count with catalog joins", tuple(sorted(tables)))
    if re.search(r"\b(ratio|percentage|percent)\b", lower):
        return None
    if re.search(r"\b(average|mean|avg)\b", lower) and metric is not None:
        field = f"{_quote(metric[0].name)}.{_quote(metric[1].name)}"
        return CompiledSQL(f"SELECT AVG({field}){from_sql}{where}", .86, "explicit average metric", tuple(sorted(tables)))
    if re.search(r"\b(highest|largest|maximum|most|top|best|lowest|smallest|minimum|least|fewest|worst)\b", lower):
        return None
    if not selected or not predicates:
        return None
    projection = ", ".join(f"{_quote(table.name)}.{_quote(column.name)}" for table, column in selected[:4])
    return CompiledSQL(f"SELECT {projection}{from_sql}{where}", .72, "explicit predicates and catalog path", tuple(sorted(tables)))


def structured_schema_hint(*, catalog: SchemaCatalog, question_text: str,
                           task_input: dict[str, Any] | None = None) -> str | None:
    """Render a compact authorized schema hint for the normal Flash path.

    The hint contains only release-projected tables, fields and verified join
    keys that are explicitly named by the caller.  It never invents a mapping
    and returns ``None`` when a concise, unambiguous hint cannot be formed.
    """
    evidence = str((task_input or {}).get("evidence") or "")
    text = f"{question_text} {evidence}"
    columns = _qualified_columns(catalog, text)
    if not columns:
        return None
    tables = {table.name for table, _ in columns}
    edges = [edge for edge in catalog.joins
             if edge.source_table in tables and edge.target_table in tables]
    lines = ["Use only this authorized published schema for the SQL plan."]
    for table in sorted(tables):
        names = [column.name for owner, column in columns if owner.name == table]
        if names:
            lines.append(f"- {table}: " + ", ".join(names))
    for edge in edges:
        if edge.source_table in tables and edge.target_table in tables:
            lines.append(
                f"- join: {edge.source_table}.{edge.source_column} = "
                f"{edge.target_table}.{edge.target_column} ({edge.cardinality})"
            )
    return "\n".join(lines)


def sql_planning_guidance() -> str:
    """Return generic planning guidance for an explicitly opted-in SQL turn.

    The text does not choose tables, fields, joins, values, or examples.  The
    normal governed tool loop remains responsible for schema discovery and
    execution while the model is reminded to validate semantics that commonly
    change execution results.
    """
    return (
        "For this SQL request, first use the authorized release schema already "
        "included in the prompt. Do not repeat metadata discovery when that "
        "schema is sufficient. If a table, join, column meaning, or categorical "
        "value remains ambiguous, verify it with the read-only tools before "
        "writing the query. Look up one concrete value at a time in the relevant "
        "entity. Use observed values to verify spelling and encoding, and treat "
        "an empty or partial preview as inconclusive. Avoid paging through matches "
        "when the SQL can apply the required predicate itself. Build the query around "
        "the question's predicates instead of IDs copied from example rows. "
        "Preserve the row grain asked for by the question. "
        "Distinguish a distinct entity from repeated observations and add "
        "DISTINCT or grouping only when the question requires it. Use explicit, "
        "schema-verified joins. Choose the relationship role that matches the "
        "question when two columns reference the same table. Keep every requested predicate, date range, "
        "ordering, grouping, limit, and comparison in the query. Before "
        "executing, check that no predicate from the question or supplied "
        "evidence was dropped and that selected fields come from the correct "
        "table. Project exactly the fields requested by the question, in the "
        "order requested. Keep helper values for joins, filters, ranking, or "
        "calculations out of the projection unless the question requests them. "
        "For aggregates, define the population and grain before choosing filters "
        "and joins. Determine which predicates constrain the comparison baseline "
        "and which constrain only the reported rows. For ratios and percentages, "
        "verify both numerator and denominator and their intended grain, and avoid "
        "unintended integer division. Return exactly one read-only SQL "
        "statement in the format requested by the caller. Preserve any explicit "
        "output marker required by that caller, and avoid exploratory calls that "
        "do not add evidence."
    )


_HINT_COMMON_WORDS = {
    "all", "amount", "average", "best", "between", "by", "cost", "count",
    "date", "each", "fewest", "for", "from", "highest", "how", "in", "least",
    "largest", "maximum", "mean", "minimum", "most", "number", "of", "on", "or",
    "percentage", "percent", "price", "record", "records", "row", "rows", "smallest",
    "sum", "the", "then", "there", "these", "those", "to", "total", "under", "what",
    "which", "with", "year",
}
_SQL_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_VALUE_ENVELOPE_UNSAFE = re.compile(
    r"(?:ignore\s+(?:all|any|the|previous)\s+instructions?|system\s+message|developer\s+message|"
    r"assistant\s*[:>]|\b(?:select|insert|update|delete|drop|eval)\b|```|</?[A-Za-z])",
    re.IGNORECASE,
)


def render_value_grounding_message(matches: list[dict[str, Any]]) -> str | None:
    """Render exact ontology value matches as a separate JSON data message.

    This intentionally contains no SQL, source path, evaluation reference, or
    instruction text.  Values are data only and are bounded before rendering.
    """
    if not isinstance(matches, list):
        return None
    clean: list[dict[str, str]] = []
    for match in matches[:24]:
        if not isinstance(match, dict):
            continue
        table = str(match.get("table") or "").strip()
        column = str(match.get("column") or "").strip()
        value = str(match.get("value") or "")
        if (not _SQL_IDENTIFIER.fullmatch(table)
                or not _SQL_IDENTIFIER.fullmatch(column)
                or not value.strip() or len(value) > 120 or any(ord(char) < 32 for char in value)
                or _VALUE_ENVELOPE_UNSAFE.search(value)):
            continue
        clean.append({"table": table, "column": column, "value": value})
    if not clean:
        return None
    return json.dumps(
        {"type": "authorized_ontology_value_matches", "matches": clean},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def render_sql_ontology_preview(payload: dict[str, Any], collection: str) -> str:
    """Bound model-facing ontology matches while retaining exact values and paging metadata."""
    def dump(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))

    results = payload[collection]
    serialized = dump(payload)
    if len(results) <= 6 and len(serialized.encode("utf-8")) <= 4096:
        return serialized

    preview = {key: payload[key] for key in (
        "offset", "next_offset", "has_more", "total", "total_lower_bound", "total_is_lower_bound",
    ) if isinstance(payload.get(key), (bool, int))}
    preview.update(partial_preview=True, result_count=len(results))
    preview[collection] = []
    for row in results[:6]:
        if not isinstance(row, dict):
            continue
        item = {key: row[key] for key in (
            "instance_id", "entity_id", "revision", "edge_id",
            "source_instance_id", "target_instance_id", "relation_definition_id",
        ) if key in row and len(dump(row[key]).encode("utf-8")) <= 100}
        if isinstance(row.get("row_data"), dict):
            fields: dict[str, Any] = {}
            item["row_data"] = fields
            for key, value in row["row_data"].items():
                entry = {key: value}
                if len(dump(entry).encode("utf-8")) <= 256 and len(dump({**fields, **entry}).encode("utf-8")) <= 480:
                    fields[key] = value
        preview[collection].append(item)
        if len(dump(preview).encode("utf-8")) > 4096:
            preview[collection].pop()
            break
    return dump(preview)


def _schema_words(value: str) -> set[str]:
    """Match whole identifiers and words in camel case or underscored names."""
    words: set[str] = set()
    for token in re.findall(r"[A-Za-z][A-Za-z0-9_]*", value):
        parts = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", token).split("_")
        for word in (token, *parts):
            folded = _fold(word)
            if len(folded) < 3:
                continue
            words.add(folded)
            if folded.endswith("s") and len(folded) > 4:
                words.add(folded[:-1])
    return words


def structured_schema_hint_from_context(*, ontologies: list[dict[str, Any]],
                                        question_text: str,
                                        task_input: dict[str, Any] | None = None,
                                        max_chars: int = 2400) -> str | None:
    """Build a bounded hint from the already-authorized runtime schema summary.

    ``_assemble_context`` has already selected the pinned release and binding.
    This helper deliberately consumes only that projection: no instance rows,
    profile values, descriptions, or raw source paths are copied into a model
    prompt.  Ambiguous or over-sized schemas abstain instead of truncating a
    table definition and misleading the SQL planner.
    """
    if not isinstance(ontologies, list) or len(ontologies) != 1:
        return None
    summary = ontologies[0]
    if not isinstance(summary, dict):
        return None
    fields_by_table = summary.get("entity_fields")
    if not isinstance(fields_by_table, dict) or not fields_by_table:
        return None
    relations = summary.get("relations")
    if not isinstance(relations, list):
        relations = []
    evidence = str((task_input or {}).get("evidence") or "")[:6000]
    query_words = _schema_words(f"{question_text} {evidence}")
    if not query_words:
        return None

    candidates: list[tuple[int, str, list[str], list[str]]] = []
    authorized_fields: dict[str, list[str]] = {}
    explicit_table_match = False
    for raw_table, raw_fields in fields_by_table.items():
        table = str(raw_table or "")
        if not _SQL_IDENTIFIER.fullmatch(table):
            continue
        field_names = [str(field) for field in (raw_fields or [])
                       if isinstance(field, str) and _SQL_IDENTIFIER.fullmatch(field)]
        if not field_names:
            continue
        authorized_fields[table] = field_names
        table_words = _schema_words(table) - _HINT_COMMON_WORDS
        table_hits = table_words & query_words
        if table_hits:
            explicit_table_match = True
        field_hits = [field for field in field_names
                      if (_schema_words(field) - _HINT_COMMON_WORDS) & query_words]
        if not table_hits and not field_hits:
            continue
        score = 4 * len(table_hits) + len(field_hits)
        candidates.append((score, table, field_names, field_hits))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    if not explicit_table_match:
        # A lone semantic field can identify a table.  Multiple equally
        # plausible field-only matches are unsafe to present as a join plan.
        top_score = candidates[0][0]
        if len(candidates) != 1 or candidates[0][0] != top_score:
            return None
    selected = candidates[:4]
    if len(candidates) > 4 and candidates[4][0] == selected[-1][0]:
        return None

    # Keep distinct roles separate and retain every key of a composite join.
    edges: list[tuple[str, str, list[tuple[str, str]], str]] = []
    neighbors: dict[str, set[str]] = {table: set() for table in authorized_fields}
    for relation in relations:
        if not isinstance(relation, dict):
            continue
        source = str(relation.get("source") or "")
        target = str(relation.get("target") or "")
        if source not in authorized_fields or target not in authorized_fields:
            continue
        joins = relation.get("joins")
        if not isinstance(joins, list) or not joins:
            continue
        keys = [(str(join.get("source_column") or ""), str(join.get("target_column") or ""))
                for join in joins if isinstance(join, dict)]
        if len(keys) != len(joins) or any(
            left not in authorized_fields[source] or right not in authorized_fields[target]
            for left, right in keys
        ):
            continue
        cardinality = str(relation.get("cardinality") or "")
        edges.append((source, target, keys, cardinality))
        neighbors[source].add(target)
        neighbors[target].add(source)

    selected_names = {table for _, table, _, _ in selected}
    for first, second in combinations(sorted(selected_names), 2):
        if len(selected_names) >= 4:
            break
        common = (neighbors[first] & neighbors[second]) - {first, second}
        if second not in neighbors[first] and len(common) == 1:
            bridge, = common
            if bridge not in selected_names:
                selected.append((0, bridge, authorized_fields[bridge], []))
                selected_names.add(bridge)
    selected_rows = sorted(selected, key=lambda item: item[1])
    join_columns: dict[str, set[str]] = {table: set() for table in selected_names}
    join_lines: list[str] = []
    for source, target, keys, cardinality in edges:
        if source not in selected_names or target not in selected_names:
            continue
        join_columns[source].update(left for left, _ in keys)
        join_columns[target].update(right for _, right in keys)
        condition = " AND ".join(f"{source}.{left} = {target}.{right}" for left, right in keys)
        if cardinality in {"one_to_one", "one_to_many", "many_to_one", "many_to_many"}:
            condition += f" ({cardinality})"
        join_lines.append(f"- join: {condition}")

    def _render(rows: list[tuple[int, str, list[str], list[str]]], compact: bool = False) -> list[str]:
        lines = ["Likely relevant published tables and relationships. Consult the full authorized schema for omitted fields."]
        for _, table, fields, field_hits in rows:
            names = list(fields)
            if compact:
                names = [field for field in fields
                         if field in field_hits or field in join_columns.get(table, set())]
            if not names:
                return []
            lines.append(f"- {table}: " + ", ".join(names))
        lines.extend(dict.fromkeys(join_lines))
        return lines

    lines = _render(selected_rows)
    rendered = "\n".join(lines) if lines else ""
    if len(rendered) > max_chars:
        lines = _render(selected_rows, compact=True)
        rendered = "\n".join(lines) if lines else ""
    if not rendered or len(rendered) > max_chars:
        return None
    return rendered
