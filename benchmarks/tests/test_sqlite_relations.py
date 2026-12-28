from __future__ import annotations

import sqlite3

from benchmarks.runner.bridge import FullRuntimeHarness


def _harness() -> FullRuntimeHarness:
    return FullRuntimeHarness.__new__(FullRuntimeHarness)


def _database(tmp_path, sql: str):
    path = tmp_path / "relations.sqlite"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(sql)
        connection.commit()
    finally:
        connection.close()
    return path


def _foreign_keys(tmp_path, sql: str, table: str):
    path = _database(tmp_path, sql)
    _rows, _fields, fks = _harness()._sqlite_rows(path, table, None)
    return fks


def test_case_variants_and_duplicate_declarations_resolve_to_canonical_names(tmp_path):
    fks = _foreign_keys(tmp_path, """
        CREATE TABLE Parent (ID INTEGER PRIMARY KEY, label TEXT);
        CREATE TABLE Child (
            ParentID INTEGER,
            FOREIGN KEY (parentid) REFERENCES pArEnT(iD),
            FOREIGN KEY (PARENTID) REFERENCES Parent(ID)
        );
    """, "child")

    assert fks == [{"table": "Parent", "from": "ParentID", "to": "ID"}]


def test_omitted_reference_column_uses_single_declared_primary_key(tmp_path):
    fks = _foreign_keys(tmp_path, """
        CREATE TABLE Parent (parent_key TEXT PRIMARY KEY, label TEXT);
        CREATE TABLE Child (parent_value TEXT,
            FOREIGN KEY (PARENT_VALUE) REFERENCES parent);
    """, "Child")

    assert fks == [{"table": "Parent", "from": "parent_value", "to": "parent_key"}]


def test_composite_and_ambiguous_implicit_references_are_not_split_or_guessed(tmp_path):
    sql = """
        CREATE TABLE CompositeParent (
            first_key INTEGER,
            second_key INTEGER,
            PRIMARY KEY (first_key, second_key)
        );
        CREATE TABLE CompositeChild (
            first_value INTEGER,
            second_value INTEGER,
            FOREIGN KEY (first_value, second_value) REFERENCES CompositeParent
        );
        CREATE TABLE AmbiguousChild (parent_value INTEGER,
            FOREIGN KEY (parent_value) REFERENCES MissingParent(id));
        CREATE TABLE WrongColumnParent (id INTEGER PRIMARY KEY);
        CREATE TABLE WrongColumnChild (parent_value INTEGER,
            FOREIGN KEY (parent_value) REFERENCES WrongColumnParent(missing));
    """

    path = _database(tmp_path, sql)
    harness = _harness()
    for table in ("CompositeChild", "AmbiguousChild", "WrongColumnChild"):
        _rows, _fields, fks = harness._sqlite_rows(path, table, None)
        assert fks == []


def test_distinct_source_roles_are_retained(tmp_path):
    fks = _foreign_keys(tmp_path, """
        CREATE TABLE Parent (id INTEGER PRIMARY KEY);
        CREATE TABLE Shipment (
            billing_id INTEGER,
            shipping_id INTEGER,
            FOREIGN KEY (billing_id) REFERENCES Parent(id),
            FOREIGN KEY (shipping_id) REFERENCES Parent(id)
        );
    """, "Shipment")

    assert sorted(fks, key=lambda item: item["from"]) == [
        {"table": "Parent", "from": "billing_id", "to": "id"},
        {"table": "Parent", "from": "shipping_id", "to": "id"},
    ]
