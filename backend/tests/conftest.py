import atexit
import os
import sqlite3
import tempfile
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

# 应用级引擎（lifespan/_seed_db 使用 app.database.SessionLocal）指向独立的临时
# SQLite，与测试会话引擎分开，且不依赖仓库根目录遗留的 ontexus.db（其 schema
# 早于 P1A，缺少 security_domain_id）。环境变量必须在导入 app.main 之前设置。
_app_db_fd, _app_db_path = tempfile.mkstemp(prefix="ontexus_app_", suffix=".db")
os.close(_app_db_fd)
os.environ["DATABASE_URL"] = f"sqlite:///{_app_db_path}"

from app.main import app  # noqa: E402
from app.database import Base, engine as app_engine  # noqa: E402
from app.deps import get_db  # noqa: E402
from app.limiter import limiter  # noqa: E402
from app.services.auth_service import hash_password  # noqa: E402
from app.models.user import User  # noqa: E402
import uuid  # noqa: E402

# 测试环境关闭限流，避免连续登录/注册被 429
limiter.enabled = False

# 每次 pytest 运行使用独立的临时 SQLite, 避免并发运行互相锁库
_db_fd, _db_path = tempfile.mkstemp(prefix="ontexus_test_", suffix=".db")
os.close(_db_fd)

TEST_DB = f"sqlite:///{_db_path}"
engine = create_engine(TEST_DB, connect_args={"check_same_thread": False})
TestSession = sessionmaker(bind=engine)

_SQLITE_TEMPLATE_ENABLED = os.getenv("ONTEXUS_TEST_SQLITE_TEMPLATE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
_sqlite_template_path = None
_sqlite_template_signature = None


@atexit.register
def _cleanup_test_db():
    engine.dispose()
    _remove_sqlite_sidecars(_db_path)
    _unlink_if_present(_db_path)
    _unlink_if_present(_sqlite_template_path)
    _remove_sqlite_sidecars(_sqlite_template_path)
    app_engine.dispose()
    _remove_sqlite_sidecars(_app_db_path)
    _unlink_if_present(_app_db_path)


def _unlink_if_present(path):
    if not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _remove_sqlite_sidecars(path):
    if not path:
        return
    for suffix in ("-wal", "-shm", "-journal"):
        _unlink_if_present(f"{path}{suffix}")


def _backup_sqlite_database(source_path, target_path):
    """Copy a closed SQLite database without sharing any live connections."""
    _remove_sqlite_sidecars(target_path)
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()


def _sqlite_metadata_signature():
    """Return the model shape used to decide whether a template is still safe."""
    return tuple(
        (
            table.fullname,
            tuple(
                (
                    column.name,
                    str(column.type),
                    column.nullable,
                    _server_default_clause(column),
                )
                for column in table.columns
            ),
            tuple(sorted(index.name or "" for index in table.indexes)),
        )
        for table in sorted(Base.metadata.tables.values(), key=lambda item: item.fullname)
    )


def _restore_sqlite_template():
    """Restore the immutable empty schema after all test connections are closed."""
    engine.dispose()
    _backup_sqlite_database(_sqlite_template_path, _db_path)


def _initialize_sqlite_template():
    """Snapshot the final collected model registry, rather than import-time state."""
    global _sqlite_template_path, _sqlite_template_signature
    if not _SQLITE_TEMPLATE_ENABLED or _sqlite_template_path:
        return
    _create_sqlite_compatible_tables(engine)
    engine.dispose()
    template_fd, _sqlite_template_path = tempfile.mkstemp(
        prefix="ontexus_test_template_", suffix=".db"
    )
    os.close(template_fd)
    _backup_sqlite_database(_db_path, _sqlite_template_path)
    _sqlite_template_signature = _sqlite_metadata_signature()


def _empty_test_sqlite_database():
    """Remove all physical tables before the guarded slow-path rebuild."""
    engine.dispose()
    _remove_sqlite_sidecars(_db_path)
    _unlink_if_present(_db_path)
    sqlite3.connect(_db_path).close()


def _reset_test_database():
    """Use a file-level reset only while the SQLAlchemy model shape is unchanged."""
    _initialize_sqlite_template()
    if (
        _SQLITE_TEMPLATE_ENABLED
        and _sqlite_template_path
        and _sqlite_metadata_signature() == _sqlite_template_signature
    ):
        _restore_sqlite_template()
        return None
    if _SQLITE_TEMPLATE_ENABLED:
        _empty_test_sqlite_database()
    return _create_sqlite_compatible_tables(engine)


def _create_sqlite_compatible_tables(bind):
    """Create only the SQLite-compatible tables in the shared metadata.

    The centralized registry (`app.models.load_all_models`) also contains
    PostgreSQL-only tables (JSONB columns, PostgreSQL regex CHECKs, pgcrypto
    integrity checks) whose DDL cannot compile or execute on SQLite.  Those
    tables are verified against real PostgreSQL by the migration suites; the
    unit harness must not attempt to create them here.
    """
    from sqlalchemy.schema import CreateTable

    created = []
    for table in Base.metadata.sorted_tables:
        try:
            CreateTable(table).compile(dialect=bind.dialect)
            table.create(bind=bind, checkfirst=True)
            created.append(table)
        except Exception:
            try:
                _create_columns_only(table, bind)
                created.append(table)
            except Exception:
                continue
    return created


def _create_columns_only(table, bind):
    """Create a table with its columns only (no CHECK/unique/FK constraints).

    PostgreSQL CHECK expressions (regex operators, pgcrypto integrity) cannot
    execute on SQLite even though they compile.  Tables the application writes
    during unit tests (e.g. auth_refresh_families/tokens) still need their
    column shape on the harness database; constraint semantics stay enforced
    only by the real PostgreSQL migration.
    """
    definitions = []
    for column in table.columns:
        column_type = column.type.dialect_impl(bind.dialect)
        nullable = "NULL" if column.nullable else "NOT NULL"
        default_clause = _server_default_clause(column)
        definitions.append(f"{column.name} {column_type.compile(dialect=bind.dialect)} {nullable}{default_clause}")
    with bind.begin() as connection:
        connection.execute(text(f"CREATE TABLE {table.name} ({', '.join(definitions)})"))
    for index in table.indexes:
        try:
            index.create(bind=bind, checkfirst=True)
        except Exception:
            continue


def _server_default_clause(column):
    """Render a column's server_default so NOT NULL inserts keep working on SQLite."""
    server_default = column.server_default
    if server_default is None:
        return ""
    arg = server_default.arg
    if isinstance(arg, str):
        return f" DEFAULT '{arg}'"
    if hasattr(arg, "text"):
        return f" DEFAULT {arg.text}"
    return ""


# 应用引擎的临时库：一次性建立当前里程碑的 SQLite 兼容 schema，使 lifespan 的
# _seed_db 在不依赖任何遗留本地数据库文件的前提下正常工作。
_create_sqlite_compatible_tables(app_engine)


def pytest_collection_finish(session):
    """Create the opt-in template after all test modules have registered models."""
    _initialize_sqlite_template()


@pytest.fixture(autouse=True)
def setup_db():
    # A disposable database and environment are established here, before any
    # app startup code runs; startup never creates tables or stamps versions
    # (E0-DB contract).  PostgreSQL-only tables are exercised through the
    # disposable verified-0003 harness in tests/agent/test_0003_full_migration.py.
    created = _reset_test_database()
    yield
    if created is None:
        engine.dispose()
    else:
        for table in reversed(created):
            table.drop(bind=engine, checkfirst=True)

@pytest.fixture
def db():
    session = TestSession()
    try:
        yield session
    finally:
        session.close()

@pytest.fixture
def client(db):
    def override_get_db():
        yield db
    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()

@pytest.fixture
def admin_user(db):
    user = User(id=str(uuid.uuid4()), username="admin", email="admin@test.com",
                password_hash=hash_password("admin123"), role="admin")
    db.add(user); db.commit(); db.refresh(user)
    return user

@pytest.fixture
def editor_user(db):
    user = User(id=str(uuid.uuid4()), username="editor", email="editor@test.com",
                password_hash=hash_password("editor123"), role="editor")
    db.add(user); db.commit(); db.refresh(user)
    return user

@pytest.fixture
def admin_token(client, admin_user):
    r = client.post("/api/v1/auth/login", json={"username": "admin", "password": "admin123"})
    return r.json()["data"]["access_token"]

@pytest.fixture
def auth_headers(admin_token):
    return {"Authorization": f"Bearer {admin_token}"}

@pytest.fixture
def ontology(client, auth_headers, db):
    r = client.post("/api/v1/ontologies", json={"name": "测试本体", "domain": "供应链"}, headers=auth_headers)
    return r.json()["data"]
