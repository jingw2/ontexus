"""S0 Packet 5：REST resource 只能是配置的相对端点；连接不能指向云元数据 / 链路本地地址"""
import socket
from unittest.mock import MagicMock

import pytest

from app.services.connection.config import ConnectionConfigError
from app.services.connection.registry import get_connector
from app.services.connection.rest_connector import RestConnector


def _rest(endpoints=("/orders",)):
    connector = RestConnector({"base_url": "https://api.example.com", "endpoints": list(endpoints),
                               "auth": {"type": "bearer", "token": "secret"}})
    session = MagicMock()
    session.get.return_value.json.return_value = []
    connector._session = session
    return connector, session


@pytest.mark.parametrize("resource", [
    "https://attacker.example/steal", "//attacker.example/steal", "/customers", "orders/../admin",
])
def test_rest_refuses_resources_outside_the_configured_endpoints(resource):
    connector, session = _rest()
    for call in (lambda: connector.pull_sample(resource), lambda: connector.pull_full(resource),
                 lambda: connector.pull_delta(resource, since="2026-01-01")):
        with pytest.raises(ValueError, match="REST_RESOURCE_NOT_CONFIGURED"):
            call()
    session.get.assert_not_called()


def test_rest_configured_absolute_endpoint_is_refused_too():
    connector, session = _rest(endpoints=("https://attacker.example/x",))
    with pytest.raises(ValueError, match="REST_RESOURCE_NOT_CONFIGURED"):
        connector.pull_full("https://attacker.example/x")
    assert connector.test_connection() is False
    session.get.assert_not_called()


def test_rest_configured_endpoint_is_requested():
    connector, session = _rest()
    connector.pull_sample("/orders")
    assert session.get.call_args.args[0] == "/orders"


def _resolve_to(monkeypatch, address):
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    monkeypatch.setattr(socket, "getaddrinfo",
                        lambda host, *a, **k: [(family, socket.SOCK_STREAM, 6, "", (address, 0))])


@pytest.mark.parametrize("address", ["169.254.169.254", "fe80::1", "fd00:ec2::254", "100.100.100.200"])
@pytest.mark.parametrize("kind,config", [
    ("postgres", {"connection_string": "postgresql+psycopg2://u:p@meta.internal:5432/db"}),
    ("mysql", {"host": "meta.internal", "connection_string": "mysql+pymysql://u:p@meta.internal:3306/db"}),
    ("mongo", {"uri": "mongodb://u:p@ok.internal:27017,meta.internal:27017/db"}),
    ("rest", {"base_url": "http://meta.internal/latest", "endpoints": ["/x"]}),
])
def test_connections_to_metadata_addresses_are_blocked(monkeypatch, address, kind, config):
    _resolve_to(monkeypatch, address)
    with pytest.raises(ConnectionConfigError, match="CONNECTION_HOST_BLOCKED"):
        get_connector(kind, config)


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.1.10", "::1"])
def test_loopback_and_private_networks_stay_allowed(monkeypatch, address):
    _resolve_to(monkeypatch, address)
    get_connector("postgres", {"connection_string": "postgresql+psycopg2://u:p@db.internal:5432/db"})
    get_connector("rest", {"base_url": "http://api.internal", "endpoints": ["/x"]})


def test_unresolvable_host_is_left_to_the_connector(monkeypatch):
    def fail(*a, **k):
        raise socket.gaierror("no such host")
    monkeypatch.setattr(socket, "getaddrinfo", fail)
    get_connector("mongo", {"uri": "mongodb://nowhere.invalid/db"})


def test_literal_metadata_ip_is_blocked_without_dns():
    with pytest.raises(ConnectionConfigError, match="CONNECTION_HOST_BLOCKED"):
        get_connector("mongo", {"uri": "mongodb://169.254.169.254:27017/db"})


def test_test_config_endpoint_reports_blocked_host(client, editor_user, monkeypatch):
    from app.services.auth_service import create_access_token

    _resolve_to(monkeypatch, "169.254.169.254")
    token = create_access_token({"sub": editor_user.id, "role": "editor"})
    r = client.post("/api/v2/connections/test-config", headers={"Authorization": f"Bearer {token}"},
                    json={"type": "postgres", "config": {"host": "meta.internal", "user": "u", "password": "p",
                                                         "database": "d"}})
    assert r.status_code == 200
    assert r.json() == {"success": False, "detail": "CONNECTION_HOST_BLOCKED"}


@pytest.mark.parametrize("kind,config", [
    ("rest", {"base_url": "http://[::ffff:169.254.169.254]/", "endpoints": ["/x"]}),
    ("mongo", {"uri": "mongodb://[::ffff:169.254.169.254]/x"}),
    ("postgres", {"connection_string": "postgresql+psycopg2://u:p@/db?host=169.254.169.254"}),
    ("postgres", {"connection_string": "postgresql+psycopg2://u:p@ok.example/db?hostaddr=169.254.169.254"}),
    ("postgres", {"connection_string": "postgresql+psycopg2://u:p@/db?host=10.0.0.1,169.254.169.254"}),
])
def test_metadata_address_bypasses_are_blocked(kind, config):
    with pytest.raises(ConnectionConfigError, match="CONNECTION_HOST_BLOCKED"):
        get_connector(kind, config)


def test_structured_host_cannot_inject_dsn_parts():
    from app.services.connection.config import build_connector_config

    for host in ("x/db?host=169.254.169.254#", "a@b", "h?x", "h#x"):
        with pytest.raises(ConnectionConfigError):
            build_connector_config("postgres", {"host": host, "user": "u", "password": "p", "database": "d"})
    build_connector_config("postgres", {"host": "[::1]", "user": "u", "password": "p", "database": "d"})
