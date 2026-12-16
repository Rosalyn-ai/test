"""出站地址检查。

默认允许公网地址。回环、链路本地、元数据地址和私网必须出现在显式允许名单里才放行。
演示服务使用 127.0.0.1，靠 ZHITEST_TARGET_ALLOWLIST 放行，不是关闭检查。
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.core.errors import AppError

_METADATA_HOSTS = {"metadata.google.internal"}


def _allowlist() -> set[str]:
    raw = get_settings().target_allowlist
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def _blocked_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return _blocked_ip(str(ip.ipv4_mapped))
    return not ip.is_global or any(
        (
            ip.is_private,
            ip.is_loopback,
            ip.is_link_local,
            ip.is_multicast,
            ip.is_reserved,
            ip.is_unspecified,
        )
    )


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AppError(403, "SSRF_BLOCKED", f"无法解析目标主机 {host}") from exc
    addresses = []
    for info in infos:
        ip = info[4][0]
        addresses.append(ip.split("%")[0])
    if not addresses:
        raise AppError(403, "SSRF_BLOCKED", f"目标主机 {host} 没有解析结果")
    return addresses


def assert_target_allowed(url: str, *, resolve_allowlisted: bool = False) -> list[str]:
    try:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise AppError(403, "SSRF_BLOCKED", "目标地址格式无效") from exc
    if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None:
        raise AppError(403, "SSRF_BLOCKED", "只允许 http 或 https 目标")
    host = parts.hostname.lower()
    if host.rstrip(".") in _METADATA_HOSTS:
        raise AppError(403, "SSRF_BLOCKED", "拒绝访问元数据地址")
    allowed = host in _allowlist()
    if allowed and not resolve_allowlisted:
        return []
    literal = None
    try:
        literal = str(ipaddress.ip_address(host))
    except ValueError:
        literal = None
    addresses = [literal] if literal else _resolve(host, port)
    for address in addresses:
        ip = ipaddress.ip_address(address)
        normalized = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip
        if str(normalized) == "169.254.169.254" or (not allowed and _blocked_ip(address)):
            raise AppError(403, "SSRF_BLOCKED", "目标解析到私网、回环、链路本地或元数据地址，已拒绝")
    return addresses


def assert_base_url_allowed(base_url: str) -> None:
    assert_target_allowed(base_url)


def pinned_request(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Request:
    request = client.build_request(method, url, **kwargs)
    logical_url = request.url
    addresses = assert_target_allowed(str(logical_url), resolve_allowlisted=True)
    request.url = logical_url.copy_with(host=addresses[0])
    request.headers["Host"] = logical_url.netloc.decode("ascii")
    request.headers["Connection"] = "close"
    request.extensions["sni_hostname"] = logical_url.raw_host.decode("ascii")
    return request


def send_checked(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    logical_url = httpx.URL(url).copy_merge_params(kwargs.get("params") or {})
    response = client.send(pinned_request(client, method, url, **kwargs), follow_redirects=False)
    response.request.url = logical_url
    return response
