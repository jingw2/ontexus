import sqlite3
import uuid
from pathlib import Path

from sqlalchemy import Column, Integer, Table

from tests import conftest as test_harness


def test_backend_ci_enables_only_the_opt_in_sqlite_template():
    workflow = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "agent-mvp.yml"
    source = workflow.read_text()
    assert 'ONTEXUS_TEST_SQLITE_TEMPLATE: "1"' in source


def test_sqlite_backup_replaces_data_without_sharing_connections(tmp_path):
    template = tmp_path / "template.db"
    target = tmp_path / "target.db"
    with sqlite3.connect(template) as connection:
        connection.execute("CREATE TABLE records (id INTEGER PRIMARY KEY, value TEXT)")
        connection.execute("INSERT INTO records (value) VALUES ('pristine')")
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE stale (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO stale (id) VALUES (1)")

    test_harness._backup_sqlite_database(str(template), str(target))

    with sqlite3.connect(target) as connection:
        assert connection.execute("SELECT value FROM records").fetchone() == ("pristine",)
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'stale'"
        ).fetchone() is None


def test_sqlite_template_signature_detects_metadata_changes_and_can_restore():
    before = test_harness._sqlite_metadata_signature()
    table = Table(
        f"ci_template_guard_{uuid.uuid4().hex}",
        test_harness.Base.metadata,
        Column("id", Integer, primary_key=True),
    )
    try:
        assert test_harness._sqlite_metadata_signature() != before
    finally:
        test_harness.Base.metadata.remove(table)
    assert test_harness._sqlite_metadata_signature() == before
