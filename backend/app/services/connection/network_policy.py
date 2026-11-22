"""连接器出站网络策略（S0 Packet 5，用户决定 2026-11-22）

始终拒绝云元数据和链路本地地址；内网和 localhost 照常允许，因为企业内部数据库通常就在内网。
主机名在连接前解析，解析结果命中拒绝网段即报 CONNECTION_HOST_BLOCKED；解析失败交给连接器自己报错。
已知限制：解析与连接之间的 DNS 重绑定不在本层防护范围内。
"""
from __future__ import annotations

import ipaddress
import socket
from typing import Any, Mapping
from urllib.parse import urlsplit

from app.services.connection.config import ConnectionConfigError

BLOCKED_NETWORKS = tuple(ipaddress.ip_network(n) for n in (
    "169.254.0.0/16",      # 链路本地，含 AWS / GCP / Azure 元数据 169.254.169.254
    "fe80::/10",           # IPv6 链路本地
    "fd00:ec2::254/128",   # AWS IPv6 元数据
    "100.100.100.200/32",  # 阿里云元数据
))


def _hosts(kind: str, config: Mapping[str, Any]) -> list[str]:
    if kind in {"mysql", "postgres", "postgresql"}:
        dsn = config.get("connection_string")
        if dsn:
            from sqlalchemy.engine import make_url
            from sqlalchemy.exc import ArgumentError
            try:
                url = make_url(str(dsn))
            except ArgumentError:
                return []
            # libpq 也认查询参数里的 host / hostaddr（可以是逗号分隔的列表），实际连接的是它们
            hosts = [url.host or ""]
            for key in ("host", "hostaddr"):
                values = url.query.get(key) or ()
                for value in ([values] if isinstance(values, str) else values):
                    hosts.extend(part.strip() for part in value.split(","))
            return hosts
        return [str(config.get("host") or "")]
    if kind in {"mongo", "mongodb"}:
        netloc = urlsplit(str(config.get("uri") or "")).netloc.rsplit("@", 1)[-1]
        return [_strip_port(part) for part in netloc.split(",")]
    if kind in {"rest", "rest_api"}:
        return [urlsplit(str(config.get("base_url") or "")).hostname or ""]
    return []


def _strip_port(hostport: str) -> str:
    if hostport.startswith("["):
        return hostport[1:].split("]", 1)[0]
    return hostport.rsplit(":", 1)[0] if hostport.count(":") == 1 else hostport


def _addresses(host: str) -> list[str]:
    host = host.strip("[]")
    try:
        return [ipaddress.ip_address(host).compressed]
    except ValueError:
        pass
    try:
        return [info[4][0] for info in socket.getaddrinfo(host, None)]
    except (socket.gaierror, UnicodeError):
        return []


def assert_egress_allowed(kind: str, config: Mapping[str, Any]) -> None:
    for host in filter(None, _hosts(kind, config)):
        for address in _addresses(host):
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
                ip = ip.ipv4_mapped  # ::ffff:169.254.169.254 实际连的是 IPv4 地址
            if any(ip in network for network in BLOCKED_NETWORKS):
                raise ConnectionConfigError("CONNECTION_HOST_BLOCKED")
