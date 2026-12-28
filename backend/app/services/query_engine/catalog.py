"""Release-scoped schema catalog for deterministic query compilation.

The catalog is derived only from the immutable release manifest projection, so
every lookup is pinned to the same release the Agent runtime resolved. Source
ingestion records column metadata inside each property definition's
``constraints`` object; manifests without that metadata still produce a usable
table inventory.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SCALAR_TYPES = frozenset({"string", "integer", "number", "boolean", "date", "datetime"})


@dataclass(frozen=True)
class ColumnSpec:
    entity_id: str
    table: str
    name: str
    type: str
    description: str = ""
    value_description: str = ""
    primary_key: bool = False
    references: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class TableSpec:
    entity_id: str
    name: str
    type: str
    description: str
    columns: tuple[ColumnSpec, ...]

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(column.name for column in self.columns)

    def column(self, name: str) -> ColumnSpec | None:
        folded = name.casefold()
        for column in self.columns:
            if column.name.casefold() == folded:
                return column
        return None


@dataclass(frozen=True)
class JoinEdge:
    source_table: str
    source_column: str
    target_table: str
    target_column: str
    cardinality: str
    direction: str


def _constraints(property_definition: dict[str, Any]) -> dict[str, Any]:
    value = property_definition.get("constraints")
    return value if isinstance(value, dict) else {}


def _as_text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _as_bool(value: Any) -> bool:
    return value is True or value == "true"


@dataclass(frozen=True)
class SchemaCatalog:
    release_id: str
    tables: dict[str, TableSpec]
    joins: tuple[JoinEdge, ...]
    relation_summaries: tuple[dict[str, Any], ...] = ()

    def table_for_entity(self, entity_id: str) -> TableSpec | None:
        for table in self.tables.values():
            if table.entity_id == entity_id:
                return table
        return None

    def neighbors(self, table_name: str) -> list[JoinEdge]:
        edges = []
        for edge in self.joins:
            if edge.source_table == table_name:
                edges.append(edge)
            elif edge.direction == "undirected" and edge.target_table == table_name:
                edges.append(edge)
        return edges

    @classmethod
    def from_manifest(cls, release_id: str, projection: dict[str, Any]) -> "SchemaCatalog":
        entities = projection.get("entities") or []
        by_entity_id: dict[str, TableSpec] = {}
        tables_by_name: dict[str, TableSpec] = {}
        columns: list[ColumnSpec] = []
        for entity in entities:
            if not isinstance(entity, dict):
                continue
            entity_id = str(entity.get("id") or "")
            properties = entity.get("property_definitions") or []
            first_constraints = _constraints(properties[0]) if properties and isinstance(properties[0], dict) else {}
            table_name = str(first_constraints.get("source_table") or entity.get("name") or entity_id)
            column_specs: list[ColumnSpec] = []
            for prop in properties:
                if not isinstance(prop, dict):
                    continue
                constraints = _constraints(prop)
                column = ColumnSpec(
                    entity_id=entity_id,
                    table=table_name,
                    name=str(constraints.get("source_column") or prop.get("name") or ""),
                    type=str(prop.get("type") or constraints.get("declared_type") or "string"),
                    description=_as_text(constraints.get("description")),
                    value_description=_as_text(constraints.get("value_description")),
                    primary_key=_as_bool(constraints.get("primary_key")),
                    references=tuple(
                        ref for ref in (constraints.get("references") or [])
                        if isinstance(ref, dict) and ref.get("table") and ref.get("column")
                    ),
                )
                if column.name:
                    column_specs.append(column)
            table = TableSpec(
                entity_id=entity_id,
                name=table_name,
                type=str(entity.get("type") or ""),
                description=_as_text(entity.get("description")),
                columns=tuple(column_specs),
            )
            by_entity_id[entity_id] = table
            tables_by_name[table_name] = table
            columns.extend(column_specs)
        joins: list[JoinEdge] = []
        for column in columns:
            for ref in column.references:
                target_table = str(ref["table"])
                if target_table not in tables_by_name:
                    continue
                joins.append(JoinEdge(
                    source_table=column.table,
                    source_column=column.name,
                    target_table=target_table,
                    target_column=str(ref["column"]),
                    cardinality=str(ref.get("cardinality") or "many_to_one"),
                    direction=str(ref.get("direction") or "directed"),
                ))
        summaries = []
        for relation in projection.get("relations") or []:
            if not isinstance(relation, dict):
                continue
            summaries.append({
                "id": relation.get("id"),
                "name": relation.get("name") or relation.get("type"),
                "source_entity_id": relation.get("source_entity_id") or relation.get("source"),
                "target_entity_id": relation.get("target_entity_id") or relation.get("target"),
                "cardinality": relation.get("cardinality") or "many_to_one",
                "direction": relation.get("direction") or "directed",
            })
        return cls(release_id=release_id, tables=tables_by_name, joins=tuple(joins),
                   relation_summaries=tuple(summaries))
