"""Opt-in PostgreSQL database clones for expensive migration-backed fixtures.

The default test fixtures continue to use schema isolation in TEST_DATABASE_URL.
CI can opt in with ONTEXUS_TEST_DB_TEMPLATE=1 and TEST_DATABASE_ADMIN_URL.  The
opt-in creates one migrated template database per pytest process, then gives
each test a fresh database clone.  Clones are never made from or dropped in a
user database.
"""

from __future__ import annotations

import atexit
import os
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url


BACKEND_DIR = Path(__file__).resolve().parents[2]
TEMPLATE_SCHEMA = "ontexus_test_template"
_LOCK = threading.Lock()
_TEMPLATE_DATABASE: str | None = None
_OWNED_DATABASES: set[str] = set()
_PREFIX = f"ontexus_ci_{os.getpid()}_{uuid.uuid4().hex[:10]}_"


def enabled() -> bool:
    return os.environ.get("ONTEXUS_TEST_DB_TEMPLATE") == "1"


def _require_config() -> tuple[str, str]:
    target = os.environ.get("TEST_DATABASE_URL")
    admin = os.environ.get("TEST_DATABASE_ADMIN_URL")
    if not target:
        raise RuntimeError("TEST_DATABASE_URL required for PostgreSQL template fixtures")
    if not admin:
        raise RuntimeError("TEST_DATABASE_ADMIN_URL required when ONTEXUS_TEST_DB_TEMPLATE=1")
    target_url = make_url(target)
    admin_url = make_url(admin)
    if (target_url.host, target_url.port) != (admin_url.host, admin_url.port):
        raise RuntimeError("TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL must target the same PostgreSQL host")
    return target, admin


def _database_url(base: str, database: str, schema: str = TEMPLATE_SCHEMA) -> str:
    parsed = make_url(base)
    # Alembic reads DATABASE_URL through ConfigParser.  A percent-encoded
    # query string therefore becomes interpolation syntax before SQLAlchemy
    # ever sees it.  Keep the libpq option unescaped, matching the existing
    # schema-isolated fixtures, while still rendering credentials verbatim.
    base_url = parsed.set(database=database, query={}).render_as_string(hide_password=False)
    separator = "&" if "?" in base_url else "?"
    return f"{base_url}{separator}options=-csearch_path={schema},public"


def scoped_url(base: str, schema: object, *, include_public: bool = True) -> str:
    """Return a test connection URL, recognizing a cloned database handle."""

    url = getattr(schema, "url", None)
    if url:
        return str(url)
    path = f"{schema},public" if include_public else str(schema)
    return f"{base}?options={quote(f'-csearch_path={path}', safe='-=,')}"


def _admin_connection(admin_url: str):
    connection = psycopg2.connect(admin_url)
    connection.autocommit = True
    return connection


def _validate_name(name: str) -> None:
    if not name or len(name) > 63 or not name.replace("_", "").isalnum():
        raise RuntimeError(f"invalid owned PostgreSQL database identifier: {name!r}")


def _create_database(admin_url: str, name: str, template: str | None = None) -> None:
    _validate_name(name)
    if template:
        _validate_name(template)
    connection = _admin_connection(admin_url)
    try:
        with connection.cursor() as cursor:
            statement = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name))
            if template:
                statement += sql.SQL(" TEMPLATE {}").format(sql.Identifier(template))
            cursor.execute(statement)
    finally:
        connection.close()


def _drop_database(admin_url: str, name: str) -> None:
    if not name.startswith(_PREFIX):
        raise RuntimeError(f"refusing to drop database outside owned prefix: {name}")
    connection = _admin_connection(admin_url)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
    finally:
        connection.close()


def _template_database() -> str:
    global _TEMPLATE_DATABASE
    target, admin = _require_config()
    with _LOCK:
        if _TEMPLATE_DATABASE:
            return _TEMPLATE_DATABASE
        name = f"{_PREFIX}template"
        _create_database(admin, name)
        _OWNED_DATABASES.add(name)
        base_url = _database_url(target, name, TEMPLATE_SCHEMA)
        plain_url = make_url(target).set(database=name, query={}).render_as_string(hide_password=False)
        connection = psycopg2.connect(plain_url)
        try:
            connection.autocommit = True
            with connection.cursor() as cursor:
                cursor.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
                cursor.execute(
                    sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(TEMPLATE_SCHEMA))
                )
        finally:
            connection.close()
        environment = dict(os.environ, DATABASE_URL=base_url)
        subprocess.run(
            [sys.executable, "scripts/run_migrations.py", "upgrade", "head"],
            cwd=BACKEND_DIR,
            env=environment,
            check=True,
            capture_output=True,
            text=True,
        )
        _TEMPLATE_DATABASE = name
        return name


class ClonedDatabase:
    def __init__(self, admin_url: str, name: str) -> None:
        self.name = name
        self.schema = TEMPLATE_SCHEMA
        self.url = _database_url(os.environ["TEST_DATABASE_URL"], name, self.schema)
        self._admin_url = admin_url

    def close(self) -> None:
        _drop_database(self._admin_url, self.name)
        _OWNED_DATABASES.discard(self.name)

    def __str__(self) -> str:
        return self.schema


def clone(prefix: str) -> ClonedDatabase:
    if not enabled():
        raise RuntimeError("clone() requires ONTEXUS_TEST_DB_TEMPLATE=1")
    _, admin = _require_config()
    template = _template_database()
    name = f"{_PREFIX}{prefix}_{uuid.uuid4().hex[:10]}"
    _create_database(admin, name, template)
    _OWNED_DATABASES.add(name)
    return ClonedDatabase(admin, name)


@contextmanager
def cloned(prefix: str):
    database = clone(prefix)
    try:
        yield database
    finally:
        database.close()


def _cleanup() -> None:
    admin = os.environ.get("TEST_DATABASE_ADMIN_URL")
    if not admin:
        return
    for name in list(_OWNED_DATABASES):
        try:
            _drop_database(admin, name)
        except Exception:
            pass
        _OWNED_DATABASES.discard(name)


atexit.register(_cleanup)
