"""SSRF guard for model-driven outbound fetches (web_fetch)."""
from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

import httpx

from .errors import AppError

MAX_REDIRECTS = 5


def ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_global
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_private
    )


async def assert_public_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise AppError("netguard.bad_url", 400)
    host = parts.hostname
    if host.lower() in ("localhost",) or host.lower().endswith((".localhost", ".local", ".internal")):
        raise AppError("netguard.blocked", 400)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise AppError("netguard.bad_url", 400) from exc
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise AppError("netguard.dns_failed", 400) from exc
    ips = {i[4][0] for i in infos}
    if not ips or not all(ip_is_public(ip) for ip in ips):
        raise AppError("netguard.blocked", 400)


async def guarded_get(
    http: httpx.AsyncClient, url: str, max_bytes: int = 2_000_000, headers: dict[str, str] | None = None,
    timeout: float = 20,
) -> tuple[httpx.Response, bytes, str]:
    """GET with every redirect hop re-validated; body capped at max_bytes. Returns (resp, body, final_url)."""
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        await assert_public_url(current)
        async with http.stream("GET", current, headers=headers, timeout=timeout, follow_redirects=False) as resp:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                current = urljoin(current, resp.headers["location"])
                continue
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body.extend(chunk)
                if len(body) >= max_bytes:
                    break
            return resp, bytes(body[:max_bytes]), current
    raise AppError("netguard.too_many_redirects", 400)
