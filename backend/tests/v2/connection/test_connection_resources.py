"""v2 saved database connection resource and sample API coverage."""
import json
from unittest.mock import MagicMock, patch

from app.models.v2.connection import Connection
from app.models.user import User
from app.routers.v2 import connections as connections_router
from app.services.connection import file_connector
from app.services.auth_service import create_access_token, hash_password
from tests.v2.source_grants import grant_connection_to_role


def _override_connections_db(db):
    def override():
        yield db

    return override


def test_saved_connection_keeps_credentials_encrypted_and_lists_resources(
    client, db, auth_headers, admin_user, monkeypatch,
):
    app = client.app
    previous = app.dependency_overrides.get(connections_router.get_db)
    app.dependency_overrides[connections_router.get_db] = _override_connections_db(db)
    try:
        created = client.post(
            "/api/v2/connections",
            headers=auth_headers,
            json={
                "name": "runtime mysql",
                "kind": "mysql",
                "config": {
                    "host": "127.0.0.1",
                    "port": "53306",
                    "database": "runtime",
                    "user": "runtime",
                    "password": "secret",
                },
            },
        )
        assert created.status_code == 201
        connection = db.get(Connection, created.json()["id"])
        assert connection is not None
        assert "secret" not in json.dumps(connection.config)
        assert "_encrypted" in connection.config
        assert connection.created_by == admin_user.id

        fake = MagicMock()
        fake.list_resources.return_value = ["codex_pipeline_probe"]
        monkeypatch.setattr(connections_router, "get_connector", lambda kind, config: fake)
        listed = client.get(
            f"/api/v2/connections/{connection.id}/resources",
            headers=auth_headers,
        )

        assert listed.status_code == 200
        assert listed.json()["resources"] == ["codex_pipeline_probe"]
        fake.list_resources.assert_called_once_with()
    finally:
        if previous is None:
            app.dependency_overrides.pop(connections_router.get_db, None)
        else:
            app.dependency_overrides[connections_router.get_db] = previous


def test_saved_connection_returns_sample_rows_for_a_table(client, db, auth_headers, monkeypatch):
    app = client.app
    previous = app.dependency_overrides.get(connections_router.get_db)
    app.dependency_overrides[connections_router.get_db] = _override_connections_db(db)
    try:
        connection = Connection(
            id="resource-sample-connection",
            name="runtime postgres",
            kind="postgres",
            config={"_encrypted": "ignored-by-mock"},
            status="inactive",
        )
        db.add(connection)
        grant_connection_to_role(db, connection.id, "admin")
        db.commit()

        fake = MagicMock()
        fake.pull_sample.return_value = [{"id": 1, "customer": "Alice"}]
        monkeypatch.setattr(connections_router, "_load_connection_connector", lambda *args, **kwargs: fake)
        response = client.get(
            f"/api/v2/connections/{connection.id}/resources/codex_pipeline_probe/sample?limit=1",
            headers=auth_headers,
        )

        assert response.status_code == 200
        assert response.json()["rows"] == [{"id": 1, "customer": "Alice"}]
        fake.pull_sample.assert_called_once_with("codex_pipeline_probe", limit=1)
    finally:
        if previous is None:
            app.dependency_overrides.pop(connections_router.get_db, None)
        else:
            app.dependency_overrides[connections_router.get_db] = previous


def test_file_connection_binds_managed_dataset_prefix_to_server_scope(client, auth_headers, monkeypatch):
    storage = MagicMock()
    storage.list_prefix.return_value = []
    monkeypatch.setattr(file_connector, "get_storage_service", lambda: storage)
    created = client.post(
        "/api/v2/connections",
        headers=auth_headers,
        json={"name": "dataset storage", "kind": "file", "config": {"prefix": "datasets/"}},
    )
    assert created.status_code == 201
    connection_id = created.json()["id"]

    response = client.get(
        f"/api/v2/connections/{connection_id}/resources",
        headers=auth_headers,
    )

    assert response.status_code == 200
    assert response.json()["resources"] == []


def test_file_connection_lists_and_previews_its_prefix(client, auth_headers, monkeypatch):
    storage = MagicMock()
    storage.list_prefix.side_effect = lambda _bucket, prefix: [
        f"s3://raw-datasets/{prefix}orders.csv"
    ]
    monkeypatch.setattr(file_connector, "get_storage_service", lambda: storage)

    created = client.post(
        "/api/v2/connections",
        headers=auth_headers,
        json={"name": "owned files", "kind": "file", "config": {"prefix": "uploads/alice/"}},
    )
    assert created.status_code == 201
    connection_id = created.json()["id"]
    resource = f"s3://raw-datasets/uploads/{connection_id}/orders.csv"

    listed = client.get(
        f"/api/v2/connections/{connection_id}/resources",
        headers=auth_headers,
    )
    assert listed.status_code == 200
    assert listed.json()["resources"] == [resource]

    sampled = client.get(
        f"/api/v2/connections/{connection_id}/resources/{resource}/sample",
        headers=auth_headers,
    )
    assert sampled.status_code == 200
    assert sampled.json()["rows"] == [{"uri": resource, "type": "file"}]


def test_file_connections_cannot_share_a_user_selected_prefix(client, auth_headers, monkeypatch):
    shared_resources = [
        "s3://raw-datasets/uploads/connection-one/orders.csv",
        "s3://raw-datasets/uploads/connection-two/orders.csv",
    ]
    storage = MagicMock()

    def list_prefix(_bucket, prefix):
        if prefix == "uploads/":
            return shared_resources
        return [resource for resource in shared_resources if f"/{prefix}" in resource]

    storage.list_prefix.side_effect = list_prefix
    monkeypatch.setattr(file_connector, "get_storage_service", lambda: storage)

    first = client.post(
        "/api/v2/connections",
        headers=auth_headers,
        json={"name": "first files", "kind": "file", "config": {"prefix": "uploads/"}},
    )
    second = client.post(
        "/api/v2/connections",
        headers=auth_headers,
        json={"name": "second files", "kind": "file", "config": {"prefix": "uploads/"}},
    )
    assert first.status_code == 201
    assert second.status_code == 201

    first_id = first.json()["id"]
    second_id = second.json()["id"]
    first_resource = f"s3://raw-datasets/uploads/{first_id}/orders.csv"
    second_resource = f"s3://raw-datasets/uploads/{second_id}/orders.csv"
    shared_resources[:] = [first_resource, second_resource]

    first_listed = client.get(f"/api/v2/connections/{first_id}/resources", headers=auth_headers)
    second_listed = client.get(f"/api/v2/connections/{second_id}/resources", headers=auth_headers)

    assert first_listed.status_code == 200
    assert second_listed.status_code == 200
    assert first_listed.json()["resources"] == [first_resource]
    assert second_listed.json()["resources"] == [second_resource]
    assert [call.args[1] for call in storage.list_prefix.call_args_list] == [
        f"uploads/{first_id}/", f"uploads/{second_id}/",
    ]


def test_viewer_cannot_list_or_sample_saved_connection_resources(client, db):
    app = client.app
    previous = app.dependency_overrides.get(connections_router.get_db)
    app.dependency_overrides[connections_router.get_db] = _override_connections_db(db)
    try:
        db.add(Connection(
            id="viewer-resource-connection",
            name="runtime postgres",
            kind="postgres",
            config={"_encrypted": "ignored-by-authz-test"},
            status="active",
        ))
        viewer = User(
            id="resource-viewer",
            username="resource-viewer",
            email="resource-viewer@test.com",
            password_hash=hash_password("viewer123"),
            role="viewer",
        )
        db.add(viewer)
        db.commit()
        headers = {
            "Authorization": f"Bearer {create_access_token({'sub': viewer.id, 'role': viewer.role})}",
        }

        listed = client.get(
            "/api/v2/connections/viewer-resource-connection/resources",
            headers=headers,
        )
        sampled = client.get(
            "/api/v2/connections/viewer-resource-connection/resources/orders/sample",
            headers=headers,
        )

        assert listed.status_code == 403
        assert sampled.status_code == 403
    finally:
        if previous is None:
            app.dependency_overrides.pop(connections_router.get_db, None)
        else:
            app.dependency_overrides[connections_router.get_db] = previous
