"""Isolated bridge into Ontexus' full ontology path.

Ported from the frozen ``runtime_full.py`` driver so the benchmark replay stays
faithful while importing only the current workspace product code. It creates an
isolated PostgreSQL schema, turns a read-only SQLite/CSV source into Ontexus
entities, property definitions and entity instances, publishes the ontology,
binds an Agent to that release, and invokes the production ``LangGraphRuntime``
without replacing its context assembly or ontology gateway.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, Iterable
from urllib.parse import quote, unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND = REPO_ROOT / "backend"
PYTHON = os.environ.get("ONTEXUS_BENCH_PYTHON", str(BACKEND / ".venv" / "bin" / "python"))
DEFAULT_DATABASE_URL = os.environ.get("ONTEXUS_BENCH_DATABASE_URL")
DEFAULT_MODEL = os.environ.get("ONTEXUS_BENCH_MODEL", "deepseek-flash")
DEFAULT_API_BASE = os.environ.get("ONTEXUS_BENCH_API_BASE", "https://api.deepseek.com")
DEFAULT_WORKDIR = os.environ.get("ONTEXUS_BENCH_WORKDIR", str(Path(tempfile.gettempdir()) / "ontexus-bench"))
DEFAULT_SECURITY_DOMAIN = "00000000-0000-0000-0000-000000000001"
_RAW_TOOLS_MODULE: Any | None = None


def configure(*, model: str | None = None, api_base: str | None = None,
              database_url: str | None = None,
              workdir: str | Path | None = None) -> None:
    """Apply runner CLI flags to the bridge before the harness is created."""
    global DEFAULT_DATABASE_URL, DEFAULT_MODEL, DEFAULT_API_BASE, DEFAULT_WORKDIR, _DEFAULT_HARNESS
    if model:
        DEFAULT_MODEL = model
    if api_base:
        DEFAULT_API_BASE = api_base
    if database_url:
        DEFAULT_DATABASE_URL = database_url
    if workdir:
        DEFAULT_WORKDIR = str(workdir)
    if _DEFAULT_HARNESS is not None:
        raise RuntimeError("configure() must run before the bridge harness is created")

_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_COLUMNS = {
    "integer": "integer", "int": "integer", "bigint": "integer", "smallint": "integer",
    "real": "number", "double": "number", "float": "number", "numeric": "number",
    "decimal": "number", "bool": "boolean", "boolean": "boolean",
    "date": "date", "datetime": "datetime", "timestamp": "datetime",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str, allow_nan=False)


def _safe(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def _sqlite_ascii_fold(value: Any) -> str:
    """Apply SQLite's ASCII-only identifier case folding."""
    text = str(value or "")
    return "".join(
        chr(ord(char) + (ord("a") - ord("A")))
        if "A" <= char <= "Z" else char
        for char in text
    )


def _sqlite_identifier(value: str) -> str:
    """Quote a trusted SQLite identifier without interpolating raw metadata."""
    return '"' + value.replace('"', '""') + '"'


def _context_raw_sources(source: str | Path | Iterable[str | Path] | None) -> list[str]:
    """Return raw source paths exposed to the runtime, unless ontology-only mode is set."""
    if os.environ.get("ONTEXUS_BENCH_ONTOLOGY_ONLY", "0") not in {"0", "", "false", "False"}:
        return []
    if isinstance(source, (str, Path)):
        return [str(source)]
    return [str(p) for p in source]


def _path(value: str | Path) -> Path:
    text = str(value)
    if text.startswith("file:"):
        parsed = urlparse(text)
        if parsed.netloc not in ("", "localhost"):
            raise ValueError("benchmark source URI must refer to a local file")
        return Path(unquote(parsed.path))
    return Path(text)


def _value_type(declared: str | None, value: Any = None) -> str:
    token = (declared or "").lower().replace("unsigned", "").strip()
    for name, result in _COLUMNS.items():
        if name in token:
            return result
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    return "string"


def _source_key(source: str | Path | Iterable[str | Path], filter_key: str = "") -> str:
    paths = [_path(source)] if isinstance(source, (str, Path)) else [_path(p) for p in source]
    h = hashlib.sha256()
    for path in sorted(paths, key=lambda p: str(p)):
        st = path.stat()
        h.update(str(path.resolve()).encode())
        h.update(f"{st.st_size}:{st.st_mtime_ns}".encode())
    h.update(filter_key.encode())
    return h.hexdigest()[:24]


def _scoped_url(database_url: str, schema: str) -> str:
    separator = "&" if "?" in database_url else "?"
    option = quote(f"-csearch_path={schema},public", safe="")
    return f"{database_url}{separator}options={option}"


def _create_schema_and_migrate(database_url: str, schema: str) -> str:
    if not _SCHEMA_RE.match(schema):
        raise ValueError(f"invalid schema {schema!r}")
    from sqlalchemy import create_engine, text

    admin = create_engine(database_url)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    admin.dispose()
    scoped = _scoped_url(database_url, schema)
    env = dict(os.environ, DATABASE_URL=scoped.replace("%", "%%"))
    migration = subprocess.run(
        [PYTHON, "scripts/run_migrations.py", "upgrade", "head"],
        cwd=BACKEND, env=env, check=False, capture_output=True, text=True,
    )
    if migration.returncode:
        raise RuntimeError("benchmark schema migration failed: " + (migration.stderr or migration.stdout)[-4000:])
    return scoped


class FullRuntimeHarness:
    """One isolated database and one cached published ontology per source."""

    def __init__(self, *, database_url: str | None = None,
                 workdir: str | Path | None = None, model: str | None = None,
                 api_base: str | None = None):
        from dotenv import load_dotenv

        load_dotenv(REPO_ROOT / ".env", override=False)
        database_url = database_url or DEFAULT_DATABASE_URL
        workdir = workdir or DEFAULT_WORKDIR
        model = model or DEFAULT_MODEL
        api_base = api_base or DEFAULT_API_BASE
        if not database_url:
            raise RuntimeError("ONTEXUS_BENCH_DATABASE_URL must point at an isolated benchmark database")
        self.database_url = database_url
        self.workdir = Path(workdir)
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.model = model
        self.api_base = api_base
        self.schema = "ot_full_" + uuid.uuid4().hex[:16]
        self.scoped_url = _create_schema_and_migrate(database_url, self.schema)
        os.environ["DATABASE_URL"] = self.scoped_url
        sys.path.insert(0, str(BACKEND))
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker

        self.engine = create_engine(self.scoped_url, pool_pre_ping=True)
        self.Session = sessionmaker(bind=self.engine, expire_on_commit=False)
        self._lock = RLock()
        self._sources: dict[str, dict[str, Any]] = {}
        self._bootstrap_identity()

    def _bootstrap_identity(self) -> None:
        from sqlalchemy import text
        from app.services.model_version import _encrypt_credential

        key = os.environ.get("DEEPSEEK_API_KEY", "")
        if not key:
            raise RuntimeError("DEEPSEEK_API_KEY is required for the full runtime benchmark")
        self.user_id = str(uuid.uuid4())
        self.model_config_id = str(uuid.uuid4())
        self.model_version_id = str(uuid.uuid4())
        self.app_schema_version_id = None
        with self.Session() as db:
            db.execute(text(
                "INSERT INTO users (id, username, email, password_hash, role, is_active, "
                "security_domain_id, created_at, updated_at) VALUES (:id,:name,:email,'bench','admin',true,:domain,now(),now())"
            ), {"id": self.user_id, "name": "ot-full-" + self.user_id[:8],
                "email": self.user_id + "@benchmark.invalid", "domain": DEFAULT_SECURITY_DOMAIN})
            db.execute(text(
                "INSERT INTO model_configs (id,name,config_type,api_base,api_key_encrypted,provider,models,options,created_by,created_at,updated_at,status) "
                "VALUES (:id,'ontexus-full-deepseek','llm',:base,NULL,'compatible',CAST(:models AS json),CAST(:options AS json),:uid,now(),now(),'active')"
            ), {"id": self.model_config_id, "base": self.api_base,
                "models": _json([self.model]), "options": _json({"temperature": 0, "max_tokens": 8192, "thinking": {"type": "disabled"}}), "uid": self.user_id})
            db.execute(text(
                "INSERT INTO model_config_versions (id,model_config_id,version_no,provider,api_base,options,behavior_hash,model_contract,conservative_input_limit,created_by,created_at) "
                "VALUES (:id,:cid,1,'compatible',:base,CAST(:options AS json),:hash,CAST(:contract AS json),:limit,:uid,now())"
            ), {"id": self.model_version_id, "cid": self.model_config_id, "base": self.api_base,
                "options": _json({"temperature": 0, "max_tokens": 8192, "thinking": {"type": "disabled"}}),
                "hash": hashlib.sha256((self.model + self.api_base).encode()).hexdigest(),
                "contract": _json([{"provider_model_revision": self.model}]), "limit": 100000, "uid": self.user_id})
            db.execute(text(
                "INSERT INTO model_credentials (id,model_config_id,secret_encrypted,status,secret_revision,created_at) "
                "VALUES (:id,:cid,:secret,'active',1,now())"
            ), {"id": str(uuid.uuid4()), "cid": self.model_config_id,
                "secret": _encrypt_credential(key)})
            db.execute(text("UPDATE model_configs SET active_version_id=:vid WHERE id=:cid"),
                       {"vid": self.model_version_id, "cid": self.model_config_id})
            self.app_schema_version_id = db.execute(text(
                "SELECT active_version_id FROM application_state_schema_registries WHERE application_key='chat-v1'"
            )).scalar_one_or_none()
            if not self.app_schema_version_id:
                self.app_schema_version_id = db.execute(text(
                    "SELECT id FROM application_state_schema_versions ORDER BY version_no DESC LIMIT 1"
                )).scalar_one()
            db.commit()

    def _sqlite_connect(self, path: Path) -> sqlite3.Connection:
        path = _path(path)
        uri = f"file:{path.resolve()}?mode=ro&immutable=1"
        try:
            return sqlite3.connect(uri, uri=True)
        except sqlite3.Error:
            return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)

    def _sqlite_tables(self, path: Path) -> list[str]:
        connection = self._sqlite_connect(path)
        try:
            return [r[0] for r in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )]
        finally:
            connection.close()

    def _sqlite_rows(self, path: Path, table: str, cik: str | None,
                     row_cap: int | None = None) -> tuple[list[dict], list[dict], list[dict]]:
        connection = self._sqlite_connect(path)
        connection.row_factory = sqlite3.Row
        try:
            table_names = [str(row[0]) for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )]
            table_by_key = {_sqlite_ascii_fold(name): name for name in table_names}
            canonical_table = table_by_key.get(_sqlite_ascii_fold(table))
            if canonical_table is None:
                return [], [], []
            info = [dict(row) for row in connection.execute(
                f"PRAGMA table_info({_sqlite_identifier(canonical_table)})"
            )]
            names = [str(row["name"]) for row in info]
            columns_by_key = {_sqlite_ascii_fold(name): name for name in names}
            types = [str(row["type"] or "") for row in info]
            primary = [str(row["name"]) for row in info if row["pk"]]
            where = " WHERE cik = ?" if cik and "cik" in names else ""
            args = (cik,) if where else ()
            limit = f" LIMIT {int(row_cap)}" if row_cap else ""
            rows = [dict(row) for row in connection.execute(
                f"SELECT * FROM {_sqlite_identifier(canonical_table)}{where}{limit}", args
            )]
            raw_fks = [dict(row) for row in connection.execute(
                f"PRAGMA foreign_key_list({_sqlite_identifier(canonical_table)})"
            )]

            # SQLite returns one row per component of a foreign key.  A
            # multi-column declaration is kept out of the ontology relation
            # projection because its components are not independent joins.
            fk_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for index, row in enumerate(raw_fks):
                raw_id = row.get("id")
                key = ("id", int(raw_id)) if raw_id is not None else ("row", index)
                fk_groups.setdefault(key, []).append(row)

            target_info_cache: dict[str, list[dict[str, Any]]] = {}

            def target_info(target_table: str) -> list[dict[str, Any]]:
                if target_table not in target_info_cache:
                    target_info_cache[target_table] = [dict(item) for item in connection.execute(
                        f"PRAGMA table_info({_sqlite_identifier(target_table)})"
                    )]
                return target_info_cache[target_table]

            fks: list[dict[str, str]] = []
            seen_pairs: set[tuple[str, str, str]] = set()
            for group in fk_groups.values():
                if len(group) != 1:
                    continue
                row = group[0]
                target_table = table_by_key.get(_sqlite_ascii_fold(row.get("table")))
                source_column = columns_by_key.get(_sqlite_ascii_fold(row.get("from")))
                if target_table is None or source_column is None:
                    continue
                target_columns = target_info(target_table)
                target_by_key = {
                    _sqlite_ascii_fold(str(item["name"])): str(item["name"])
                    for item in target_columns
                }
                raw_target_column = str(row.get("to") or "")
                target_column = target_by_key.get(_sqlite_ascii_fold(raw_target_column))
                if not raw_target_column:
                    declared_primary = [
                        str(item["name"])
                        for item in target_columns
                        if int(item.get("pk") or 0) > 0
                    ]
                    if len(declared_primary) != 1:
                        continue
                    target_column = declared_primary[0]
                if target_column is None:
                    continue
                pair = (target_table, source_column, target_column)
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                fks.append({"table": target_table, "from": source_column, "to": target_column})
            for row in rows:
                for key in list(row):
                    row[key] = _safe(row[key])
            return rows, [
                {"name": n, "declared": t, "primary_key": n in primary}
                for n, t in zip(names, types)
            ], fks
        finally:
            connection.close()

    def _csv_rows(self, paths: list[Path]) -> list[tuple[str, list[dict], list[dict], list[dict]]]:
        result = []
        for path in paths:
            path = _path(path)
            with path.open(newline="", encoding="utf-8-sig") as stream:
                reader = csv.DictReader(stream)
                rows = [{k: _safe(v) for k, v in row.items()} for row in reader]
            fields = [{"name": n, "declared": "TEXT", "primary_key": False} for n in (reader.fieldnames or [])]
            result.append((path.stem, rows, fields, []))
        return result

    def _column_descriptions(self, path: Path) -> dict[str, dict[str, str]]:
        """Read BIRD-style database_description CSVs next to a SQLite source."""
        directory = path.parent / "database_description"
        if not directory.is_dir():
            return {}
        result: dict[str, dict[str, str]] = {}
        for csv_path in directory.glob("*.csv"):
            table = csv_path.stem.lower()
            columns: dict[str, dict[str, str]] = {}
            try:
                raw = csv_path.read_bytes()
            except OSError:
                continue
            text = None
            for encoding in ("utf-8-sig", "cp1252", "latin-1"):
                try:
                    text = raw.decode(encoding)
                    break
                except UnicodeDecodeError:
                    continue
            if text is None:
                continue
            for row in csv.DictReader(io.StringIO(text)):
                for key in ("column_name", "original_column_name"):
                    name = str(row.get(key) or "").strip()
                    if name:
                        columns[name.lower()] = {
                            "description": str(row.get("column_description") or "").strip(),
                            "value_description": str(row.get("value_description") or "").strip(),
                            "format": str(row.get("data_format") or "").strip(),
                        }
                        break
            result[table] = columns
        return result

    def _source_tables(self, source: str | Path | Iterable[str | Path], prompt: str) -> tuple[str, list[dict]]:
        paths = [_path(source)] if isinstance(source, (str, Path)) else [_path(p) for p in source]
        cik_match = re.search(r"\bCIK\s*([0-9]{4,10})\b", prompt, re.I)
        cik = cik_match.group(1) if cik_match else None
        key = _source_key(paths, cik or "")
        if len(paths) == 1 and paths[0].suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
            path = paths[0]
            is_bird = "dev_databases" in str(path)
            row_cap = int(os.environ.get("ONTEXUS_ONTOLOGY_BIRD_ROWS_PER_TABLE", "2000")) if is_bird else None
            tables = []
            for name in self._sqlite_tables(path):
                rows, fields, fks = self._sqlite_rows(path, name, cik, row_cap=row_cap)
                tables.append({"table": name, "rows": rows, "fields": fields, "fks": fks})
            descriptions = self._column_descriptions(path)
            for table in tables:
                columns = descriptions.get(table["table"].lower(), {})
                for field in table["fields"]:
                    meta = columns.get(str(field["name"]).lower(), {})
                    field["description"] = meta.get("description", "")
                    field["value_description"] = meta.get("value_description", "")
                    field["format"] = meta.get("format", "")
            return key, tables
        return key, [
            {"table": name, "rows": rows, "fields": fields, "fks": fks}
            for name, rows, fields, fks in self._csv_rows(paths)
        ]

    def _source_cache_key(self, source: str | Path | Iterable[str | Path], prompt: str) -> str:
        paths = [_path(source)] if isinstance(source, (str, Path)) else [_path(p) for p in source]
        cik_match = re.search(r"\bCIK\s*([0-9]{4,10})\b", prompt, re.I)
        return _source_key(paths, cik_match.group(1) if cik_match else "")

    @staticmethod
    def _copy_instances(db, ontology_id: str, rows: list[tuple[str, str, str, str, str]]) -> None:
        stream = io.StringIO()
        writer = csv.writer(stream, lineterminator="\n")
        stamp = datetime.now(timezone.utc).isoformat()
        for instance_id, entity_id, identity, row_json, _table in rows:
            writer.writerow([instance_id, entity_id, ontology_id, identity, row_json, stamp, 1, stamp])
        stream.seek(0)
        raw = db.connection().connection
        with raw.cursor() as cursor:
            cursor.copy_expert(
                "COPY entity_instances (id,entity_id,ontology_id,row_identity,row_data,created_at,revision,updated_at) "
                "FROM STDIN WITH (FORMAT csv)", stream,
            )

    @staticmethod
    def _copy_instance_relations(db, ontology_id: str, rows: list[tuple[str, str, str]]) -> None:
        stream = io.StringIO()
        writer = csv.writer(stream, lineterminator="\n")
        stamp = datetime.now(timezone.utc).isoformat()
        for source_id, target_id, relation_id in rows:
            writer.writerow([str(uuid.uuid4()), ontology_id, source_id, target_id, relation_id, "{}", 1, stamp, stamp])
        stream.seek(0)
        raw = db.connection().connection
        with raw.cursor() as cursor:
            cursor.copy_expert(
                "COPY entity_instance_relations (id,ontology_id,source_instance_id,target_instance_id,"
                "relation_definition_id,properties,revision,created_at,updated_at) FROM STDIN WITH (FORMAT csv)",
                stream,
            )

    @staticmethod
    def _identity_key(fields: list[dict], row: dict) -> str:
        primary = [str(field["name"]) for field in fields if field.get("primary_key")]
        columns = primary or ["id", "ID", "cik", "accession_number"]
        parts = [str(row.get(column)) for column in columns if row.get(column) is not None]
        return "|".join(parts) if parts else ""

    def _build_source(self, source: str | Path | Iterable[str | Path], prompt: str) -> dict[str, Any]:
        from sqlalchemy import text
        from app.models.user import User
        from app.services.ontology_access import creator_grant
        from app.services.ontology_data_grant import create_data_grant
        from app.services.publication.lifecycle import mark_created, publish
        from app.services.agent.configuration import create_agent

        key, tables = self._source_tables(source, prompt)
        ontology_id = str(uuid.uuid4())
        agent_name = "ot-full-agent-" + key
        table_names = {str(item["table"]) for item in tables}
        with self.Session() as db:
            db.execute(text(
                "INSERT INTO ontology_projects (id,name,domain,description,version,status,build_mode,created_by,security_domain_id,working_revision,is_dirty,created_at,updated_at) "
                "VALUES (:id,:name,'benchmark',:desc,'v0.1','draft','benchmark',:uid,:domain,1,false,now(),now())"
            ), {"id": ontology_id, "name": "benchmark-" + key, "desc": "isolated full-runtime benchmark ontology", "uid": self.user_id, "domain": DEFAULT_SECURITY_DOMAIN})
            entity_by_table: dict[str, str] = {}
            instance_rows: list[tuple[str, str, str, str, str]] = []
            table_instance_ids: dict[str, list[str]] = {}
            for table_info in tables:
                table = str(table_info["table"])
                rows = table_info["rows"]
                fields = table_info["fields"]
                fks = [fk for fk in table_info["fks"] if str(fk.get("table")) in table_names]
                entity_id = str(uuid.uuid4())
                entity_by_table[table] = entity_id
                db.execute(text(
                    "INSERT INTO entities (id,ontology_id,name_cn,name_en,type,description,properties,confidence,version,created_at,updated_at) "
                    "VALUES (:id,:oid,:name,:name,:type,:desc,CAST(:props AS json),1.0,'v0.1',now(),now())"
                ), {"id": entity_id, "oid": ontology_id, "name": table, "type": "table:" + table,
                    "desc": f"Rows from source table {table}", "props": _json({"source_table": table})})
                refs_by_column: dict[str, list[dict]] = {}
                for fk in fks:
                    source_column = str(fk.get("from") or "")
                    target_column = str(fk.get("to") or "")
                    if not source_column or not target_column:
                        continue
                    values = [row.get(source_column) for row in rows
                              if row.get(source_column) not in (None, "")]
                    cardinality = ("one_to_one" if values and len({str(v) for v in values}) == len(values)
                                   else "many_to_one")
                    refs_by_column.setdefault(source_column, []).append({
                        "table": fk["table"], "column": target_column,
                        "cardinality": cardinality, "direction": "directed",
                        "source": "declared_foreign_key",
                    })
                for ordinal, field in enumerate(fields):
                    column = str(field["name"])
                    prop_id = str(uuid.uuid4())
                    constraints: dict[str, Any] = {
                        "source_table": table, "source_column": column,
                        "declared_type": str(field.get("declared") or ""),
                    }
                    if field.get("primary_key"):
                        constraints["primary_key"] = True
                    if field.get("description"):
                        constraints["description"] = field["description"]
                    if field.get("value_description"):
                        constraints["value_description"] = field["value_description"]
                    if field.get("format"):
                        constraints["format"] = field["format"]
                    if column in refs_by_column:
                        constraints["references"] = refs_by_column[column]
                    description = field.get("description") or f"Source column {column}"
                    db.execute(text(
                        "INSERT INTO entity_property_definitions (id,ontology_id,entity_id,key,normalized_key,display_label,description,default_value,value_type,required,constraints,sensitivity,ordinal,created_by,created_at,updated_at) "
                        "VALUES (:id,:oid,:eid,:key,:norm,:label,:desc,NULL,:typ,false,CAST(:constraints AS jsonb),'internal',:ord,:uid,now(),now())"
                    ), {"id": prop_id, "oid": ontology_id, "eid": entity_id, "key": column,
                        "norm": column.lower(), "label": column, "desc": description,
                        "typ": _value_type(field.get("declared")), "constraints": _json(constraints),
                        "ord": ordinal, "uid": self.user_id})
                instance_ids: list[str] = []
                for index, row in enumerate(rows):
                    row = {str(k): _safe(v) for k, v in row.items()}
                    instance_id = str(uuid.uuid4())
                    identity_value = self._identity_key(fields, row) or str(index)
                    identity = f"{table}:{identity_value[:150]}:{index}"
                    instance_rows.append((instance_id, entity_id, identity, _json(row), table))
                    instance_ids.append(instance_id)
                    if len(instance_rows) >= 1000:
                        self._copy_instances(db, ontology_id, instance_rows)
                        instance_rows.clear()
                table_instance_ids[table] = instance_ids
            if instance_rows:
                self._copy_instances(db, ontology_id, instance_rows)
            needed_columns = {
                (str(fk.get("table")), str(fk.get("to")))
                for table_info in tables for fk in table_info["fks"] if fk.get("to")
            }
            column_index: dict[tuple[str, str], dict[str, str]] = {}
            for table_info in tables:
                table = str(table_info["table"])
                ids = table_instance_ids.get(table) or []
                for target, column in needed_columns:
                    if target != table:
                        continue
                    column_index[(table, column)] = {
                        str(row.get(column)): instance_id
                        for row, instance_id in zip(table_info["rows"], ids)
                        if row.get(column) not in (None, "")
                    }
            edge_rows: list[tuple[str, str, str]] = []
            for table_info in tables:
                table = str(table_info["table"])
                for fk in table_info["fks"]:
                    target_table = str(fk.get("table"))
                    source_column = str(fk.get("from") or "")
                    target_column = str(fk.get("to") or "")
                    if target_table not in entity_by_table or not source_column or not target_column:
                        continue
                    values = [row.get(source_column) for row in table_info["rows"]
                              if row.get(source_column) not in (None, "")]
                    cardinality = ("one_to_one" if values and len({str(v) for v in values}) == len(values)
                                   else "many_to_one")
                    relation_id = str(uuid.uuid4())
                    db.execute(text(
                        "INSERT INTO relations (id,ontology_id,source_entity,target_entity,type,properties,confidence,created_at) "
                        "VALUES (:id,:oid,:src,:dst,:type,CAST(:props AS json),1.0,now())"
                    ), {"id": relation_id, "oid": ontology_id, "src": entity_by_table[table],
                        "dst": entity_by_table[target_table],
                        "type": f"REFERENCES:{source_column}",
                        "props": _json({"source_column": source_column, "target_column": target_column,
                                        "cardinality": cardinality, "direction": "directed",
                                        "source": "declared_foreign_key"})})
                    target_lookup = column_index.get((target_table, target_column)) or {}
                    if not target_lookup:
                        continue
                    ids = table_instance_ids.get(table) or []
                    for row, source_id in zip(table_info["rows"], ids):
                        value = row.get(source_column)
                        if value in (None, ""):
                            continue
                        target_id = target_lookup.get(str(value))
                        if target_id:
                            edge_rows.append((source_id, target_id, relation_id))
                            if len(edge_rows) >= 2000:
                                self._copy_instance_relations(db, ontology_id, edge_rows)
                                edge_rows.clear()
            if edge_rows:
                self._copy_instance_relations(db, ontology_id, edge_rows)
            user = db.get(User, self.user_id)
            creator_grant(db, ontology_id, user)
            create_data_grant(db, actor_id=self.user_id, user_id=self.user_id, ontology_id=ontology_id,
                              capabilities=["discover", "read_schema", "read_instances", "traverse_relations"],
                              entity_allowlist=None, property_allowlist=None, relation_allowlist=None,
                              action_allowlist=None)
            mark_created(db, ontology_id=ontology_id, actor_id=self.user_id)
            release = publish(db, ontology_id=ontology_id, actor_id=self.user_id,
                              changelog="benchmark full runtime", base_working_revision=None)
            binding = {"ontology_id": ontology_id, "capabilities": ["read_instances", "traverse_relations"],
                       "allowlists": {}, "selected_tools": [f"query:{ontology_id}", f"traverse:{ontology_id}"],
                       "enabled_categories": ["query"], "tool_catalog_limit": 2}
            agent = create_agent(
                db, actor_id=self.user_id, name=agent_name, description="full-runtime benchmark agent",
                default_model_config_version_id=self.model_version_id, default_model_name=self.model,
                system_prompt=(
                    "You are running a benchmark over the bound Ontexus ontology. "
                    "The ontology release describes the source tables and columns. "
                    "Use the provided ontology query tool for every factual claim that requires data. "
                    "Prefer a broad query with limit 200 for set questions, use entity_type to select a table, "
                    "and explain when the bound ontology has insufficient evidence. Never invent rows."
                ), memory_settings={}, max_tool_rounds=20,
                application_state_schema_version_id=self.app_schema_version_id,
                ontology_bindings=[binding],
            )
            db.commit()
        return {"key": key, "ontology_id": ontology_id, "release_id": release["release_id"],
                "agent_id": agent["agent_id"], "agent_version_id": agent["version_id"],
                "binding": binding, "row_count": sum(len(t["rows"]) for t in tables),
                "table_count": len(tables)}

    def _ensure_source(self, source: str | Path | Iterable[str | Path], prompt: str) -> dict[str, Any]:
        key = self._source_cache_key(source, prompt)
        with self._lock:
            if key not in self._sources:
                self._sources[key] = self._build_source(source, prompt)
            return self._sources[key]

    def run_case(self, source: str | Path | Iterable[str | Path], prompt: str,
                 max_rounds: int = 20, output_dir: str | Path | None = None,
                 metadata: dict[str, Any] | None = None,
                 trace_id: str | None = None) -> dict[str, Any]:
        from sqlalchemy import text
        import httpx
        global _RAW_TOOLS_MODULE
        if _RAW_TOOLS_MODULE is None:
            ensure_ready()
        FullRuntimeWithRawTools = _RAW_TOOLS_MODULE.FullRuntimeWithRawTools
        from app.runtime.protocol import TurnRuntimeContext

        trace_id = trace_id or str(uuid.uuid4())
        caller_metadata = dict(metadata or {})
        metadata = self._ensure_source(source, prompt)
        turn_id, session_id, artifact_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        with self.Session() as db:
            db.execute(text(
                "INSERT INTO agent_sessions (id,agent_id,owner_user_id,status,created_at,updated_at) VALUES (:id,:aid,:uid,'active',now(),now())"
            ), {"id": session_id, "aid": metadata["agent_id"], "uid": self.user_id})
            db.execute(text(
                "INSERT INTO agent_turns (id,session_id,status,worker_artifact_id,created_at,updated_at) VALUES (:id,:sid,'running',:artifact,now(),now())"
            ), {"id": turn_id, "sid": session_id, "artifact": artifact_id})
            db.commit()
        db = self.Session()
        try:
            task_kind = {
                "bird": "sql_query",
                "insightbench": "data_analysis",
                "ddr_10k": "financial_research",
            }.get(str(caller_metadata.get("benchmark") or ""))
            task_input = caller_metadata.get("task_input")
            context = TurnRuntimeContext(
                turn_id=turn_id, session_id=session_id, agent_id=metadata["agent_id"],
                agent_version_id=metadata["agent_version_id"], release_id=metadata["release_id"],
                model_config_version_id=self.model_version_id, model_name=self.model,
                max_tool_rounds=max_rounds, runtime_artifact_id=artifact_id, user_message=prompt,
                extra={"user_id": self.user_id, "ontology_tool_selection": [metadata["binding"]],
                       "raw_sources": _context_raw_sources(source),
                       "raw_workdir": str(output_dir or self.workdir),
                       # Structured-source turns carry read-only raw SQL/Python
                       # tools; document facet prefetch/classification is not the
                       # retrieval path for them unless explicitly enabled for an
                       # ablation.
                       "facet_prefetch": os.environ.get("ONTEXUS_BENCH_FACET_PREFETCH", "0") != "0",
                       "include_entity_fields": os.environ.get("ONTEXUS_BENCH_ENTITY_FIELDS", "1") != "0",
                       "include_relation_joins": os.environ.get("ONTEXUS_BENCH_RELATION_JOINS", "1") != "0",
                       "sql_schema_hint": os.environ.get("ONTEXUS_BENCH_SQL_HINT", "0") != "0",
                       "sql_plan_guidance": os.environ.get("ONTEXUS_BENCH_SQL_PLAN", "0") != "0",
                       **({"task_kind": task_kind} if task_kind else {}),
                       **({"task_input": task_input} if isinstance(task_input, dict) else {})},
            )
            trace_message_count = 0

            returned_models: set[str] = set()

            def deepseek_caller(_info: dict, messages: list[dict], tools: list[dict],
                                max_tokens: int | None = None) -> dict[str, Any]:
                nonlocal trace_message_count
                request_snapshot = json.loads(_json(messages))
                payload: dict[str, Any] = {
                    "model": self.model, "messages": messages, "temperature": 0,
                    "max_tokens": int(max_tokens or 8192), "thinking": {"type": "disabled"},
                }
                if tools:
                    payload["tools"] = tools
                with httpx.Client(timeout=180.0) as client:
                    response = client.post(
                        self.api_base + "/chat/completions",
                        headers={"Authorization": "Bearer " + os.environ["DEEPSEEK_API_KEY"]},
                        json=payload,
                    )
                    response.raise_for_status()
                    body = response.json()
                if isinstance(body.get("model"), str):
                    returned_models.add(body["model"])
                message = ((body.get("choices") or [{}])[0].get("message") or {})
                calls = []
                for call in message.get("tool_calls") or []:
                    function = call.get("function") or {}
                    calls.append({"id": call.get("id", ""), "name": function.get("name", ""),
                                  "arguments_json": function.get("arguments") or "{}"})
                # Return the provider's observed model/usage to the runtime as
                # well as recording them in the benchmark trace.  Fast-path
                # accounting must not infer the model solely from the request.
                answer = {
                    "content": message.get("content") or "", "tool_calls": calls,
                    # Preserve the provider response exactly.  Falling back to
                    # the requested alias would make a missing provider model
                    # field look like a verified DeepSeek Flash response.
                    "model": body.get("model") if isinstance(body.get("model"), str) else None,
                }
                if isinstance(body.get("usage"), dict):
                    answer["usage"] = body["usage"]
                # Auxiliary evidence-summary calls (DDR) are not part of the
                # loop's growing message list; record them in full without
                # moving the main cursor.
                is_auxiliary = len(request_snapshot) < trace_message_count
                request_delta = (request_snapshot if is_auxiliary
                                 else request_snapshot[trace_message_count:])
                if not is_auxiliary:
                    trace_message_count = len(request_snapshot)
                trace_response = dict(answer)
                if isinstance(body.get("usage"), dict):
                    trace_response["usage"] = body["usage"]
                model_trace.append({"request_messages_delta": request_delta,
                                    "request_kind": "auxiliary" if is_auxiliary else "runtime",
                                    "response": trace_response})
                return answer

            model_trace: list[dict[str, Any]] = []
            runtime = FullRuntimeWithRawTools(db, caller=deepseek_caller,
                                              max_tool_rounds=max_rounds, timeout_seconds=180.0)
            events = asyncio.run(runtime.start_turn(context))
            final = next((event.payload.get("message") for event in reversed(events) if event.event_type == "final_response"), None)
            failed = next((event.payload for event in reversed(events) if event.event_type == "turn_failed"), None)
            db.execute(text("UPDATE agent_turns SET status=:status,response_message_id=:msg,updated_at=now() WHERE id=:id"),
                       {"status": "failed" if failed else "succeeded", "msg": None, "id": turn_id})
            db.commit()
        finally:
            db.close()

        all_tool_events = [self._event_dict(event) for event in events if event.event_type == "tool_executed"]
        ontology_tool_events = [event for event in all_tool_events
                                if str(event.get("payload", {}).get("descriptor_id", "")).startswith(("query:", "traverse:", "logic:", "action:"))]
        raw_tool_events = [event for event in all_tool_events
                           if str(event.get("payload", {}).get("descriptor_id", "")).startswith("raw_")]

        def _tool_usage(events_subset: list[dict[str, Any]]) -> dict[str, Any]:
            outcomes = [str(event.get("payload", {}).get("outcome", "")) for event in events_subset]
            return {
                "calls": len(outcomes),
                "read": sum(value == "read" for value in outcomes),
                "success": sum(value == "success" for value in outcomes),
                "errors": sum(value not in {"read", "success"} for value in outcomes),
                "outcomes": {value: outcomes.count(value) for value in sorted(set(outcomes))},
            }

        result = {
            "trace_id": trace_id,
            "source_key": metadata["key"], "ontology_id": metadata["ontology_id"],
            "release_id": metadata["release_id"], "agent_id": metadata["agent_id"],
            "agent_version_id": metadata["agent_version_id"], "turn_id": turn_id,
            "session_id": session_id, "model": self.model,
            "models_returned": sorted(returned_models), "max_tool_rounds": max_rounds,
            "row_count": metadata["row_count"], "table_count": metadata["table_count"],
            "final_message": final, "failed": failed,
            "model_trace": model_trace, "trajectory": model_trace,
            "events": [self._event_dict(event) for event in events],
            "ontology_used": any(event.event_type == "assemble_context" and event.payload.get("ontologies") for event in events),
            "ontology_tool_events": ontology_tool_events,
            "raw_tool_events": raw_tool_events,
            "tool_events": all_tool_events,
            "gateway_usage": {
                "ontology": _tool_usage(ontology_tool_events),
                "raw": _tool_usage(raw_tool_events),
                "all": _tool_usage(all_tool_events),
            },
        }
        if output_dir:
            path = Path(output_dir)
            path.mkdir(parents=True, exist_ok=True)
            (path / f"{turn_id}.json").write_text(_json(result), encoding="utf-8")
        return result

    @staticmethod
    def _event_dict(event) -> dict[str, Any]:
        value = asdict(event)
        occurred = value.get("occurred_at")
        if occurred is not None:
            value["occurred_at"] = occurred.isoformat()
        return value


_DEFAULT_HARNESS: FullRuntimeHarness | None = None
_HARNESS_LOCK = RLock()


def _harness_options() -> dict[str, Any]:
    return {
        "database_url": DEFAULT_DATABASE_URL,
        "workdir": DEFAULT_WORKDIR,
        "model": DEFAULT_MODEL,
        "api_base": DEFAULT_API_BASE,
    }


def _harness() -> FullRuntimeHarness:
    global _DEFAULT_HARNESS
    if _DEFAULT_HARNESS is None:
        with _HARNESS_LOCK:
            if _DEFAULT_HARNESS is None:
                _DEFAULT_HARNESS = FullRuntimeHarness(**_harness_options())
    return _DEFAULT_HARNESS


def prepare_source(source: str | Path | Iterable[str | Path],
                   prompt: str = "") -> dict[str, Any]:
    """Publish the isolated ontology before timed requests (warm steady state)."""
    return _harness()._ensure_source(source, prompt)


def ensure_ready() -> None:
    """Create the harness and cache worker modules before threads start."""
    global _RAW_TOOLS_MODULE
    _harness()
    if _RAW_TOOLS_MODULE is None:
        import importlib
        _RAW_TOOLS_MODULE = importlib.import_module("benchmarks.runner.raw_tools")


def run_case(source: str | Path | Iterable[str | Path], prompt: str,
             max_rounds: int = 20, output_dir: str | Path | None = None,
             metadata: dict[str, Any] | None = None,
             trace_id: str | None = None) -> dict[str, Any]:
    """Process-local harness reused so a source is ingested once per run."""
    return _harness().run_case(source, prompt, max_rounds=max_rounds,
                               output_dir=output_dir, metadata=metadata, trace_id=trace_id)
