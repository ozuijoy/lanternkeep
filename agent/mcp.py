"""Minimal MCP client over httpx: Streamable HTTP transport with legacy HTTP+SSE fallback.

Implements initialize -> notifications/initialized -> tools/list | tools/call.
Each operation opens a short-lived session (servers are remote and calls are rare).
"""
from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from .crypto import Crypto
from .db import Database, Jsonb
from .errors import AppError

PROTOCOL_VERSION = "2025-03-26"
CLIENT_INFO = {"name": "lanternkeep", "version": "1.0"}
TOOL_PREFIX = "mcp__"
_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


class MCPError(Exception):
    pass


def safe_name(s: str) -> str:
    return _NAME_RE.sub("_", s).strip("_")[:24] or "server"


def exposed_tool_name(server: str, tool: str) -> str:
    return f"{TOOL_PREFIX}{safe_name(server)}__{_NAME_RE.sub('_', tool)}"[:64]


async def _sse_events(resp: httpx.Response) -> AsyncIterator[tuple[str, str]]:
    event, data = "message", []
    async for line in resp.aiter_lines():
        if line == "":
            if data:
                yield event, "\n".join(data)
            event, data = "message", []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


class StreamableHTTPSession:
    def __init__(self, http: httpx.AsyncClient, url: str, headers: dict[str, str], timeout: float = 60) -> None:
        self.http = http
        self.url = url
        self.headers = headers
        self.timeout = timeout
        self.session_id: str | None = None
        self.protocol: str = PROTOCOL_VERSION

    def _h(self) -> dict[str, str]:
        h = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            **self.headers,
        }
        if self.session_id:
            h["Mcp-Session-Id"] = self.session_id
            h["MCP-Protocol-Version"] = self.protocol
        return h

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        rid = uuid.uuid4().hex
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        async with self.http.stream("POST", self.url, headers=self._h(), json=msg, timeout=self.timeout) as resp:
            if resp.status_code >= 400:
                raise MCPError(f"HTTP {resp.status_code}")
            sid = resp.headers.get("mcp-session-id")
            if sid:
                self.session_id = sid
            ctype = resp.headers.get("content-type", "")
            if "text/event-stream" in ctype:
                async for _event, data in _sse_events(resp):
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == rid:
                        return _result(obj)
                raise MCPError("stream ended without response")
            body = await resp.aread()
        obj = json.loads(body or b"{}")
        if isinstance(obj, list):
            obj = next((o for o in obj if isinstance(o, dict) and o.get("id") == rid), {})
        return _result(obj)

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        msg = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        r = await self.http.post(self.url, headers=self._h(), json=msg, timeout=self.timeout)
        if r.status_code >= 400 and r.status_code != 405:
            raise MCPError(f"HTTP {r.status_code}")

    async def initialize(self) -> None:
        res = await self.request(
            "initialize",
            {"protocolVersion": PROTOCOL_VERSION, "capabilities": {}, "clientInfo": CLIENT_INFO},
        )
        if isinstance(res, dict) and res.get("protocolVersion"):
            self.protocol = str(res["protocolVersion"])
        await self.notify("notifications/initialized")

    async def close(self) -> None:
        if self.session_id:
            try:
                await self.http.delete(self.url, headers=self._h(), timeout=5)
            except httpx.HTTPError:
                pass


class LegacySSESession:
    """Deprecated HTTP+SSE transport: GET opens an event stream; first `endpoint` event gives the POST URL."""

    def __init__(self, http: httpx.AsyncClient, url: str, headers: dict[str, str], timeout: float = 60) -> None:
        self.http = http
        self.url = url
        self.headers = headers
        self.timeout = timeout
        self.endpoint: str | None = None
        self._pending: dict[str, asyncio.Future[Any]] = {}
        self._reader: asyncio.Task[None] | None = None
        self._ready = asyncio.Event()
        self._cm: Any = None

    async def _read(self) -> None:
        try:
            async with self.http.stream(
                "GET", self.url, headers={"Accept": "text/event-stream", **self.headers},
                timeout=httpx.Timeout(self.timeout, read=None),
            ) as resp:
                if resp.status_code >= 400:
                    raise MCPError(f"HTTP {resp.status_code}")
                async for event, data in _sse_events(resp):
                    if event == "endpoint":
                        ep = urljoin(self.url, data.strip())
                        if urlsplit(ep).netloc != urlsplit(self.url).netloc:
                            raise MCPError("endpoint on a different origin")
                        self.endpoint = ep
                        self._ready.set()
                        continue
                    try:
                        obj = json.loads(data)
                    except ValueError:
                        continue
                    fut = self._pending.pop(str(obj.get("id")), None) if isinstance(obj, dict) else None
                    if fut and not fut.done():
                        fut.set_result(obj)
        except Exception as exc:  # propagate to waiters
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(MCPError(str(exc)))
            self._ready.set()

    async def _start(self) -> None:
        self._reader = asyncio.create_task(self._read())
        await asyncio.wait_for(self._ready.wait(), timeout=self.timeout)
        if not self.endpoint:
            raise MCPError("no endpoint event")

    async def request(self, method: str, params: dict[str, Any] | None = None) -> Any:
        rid = uuid.uuid4().hex
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        msg = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}
        assert self.endpoint
        r = await self.http.post(self.endpoint, headers={"Content-Type": "application/json", **self.headers}, json=msg, timeout=self.timeout)
        if r.status_code >= 400:
            raise MCPError(f"HTTP {r.status_code}")
        return _result(await asyncio.wait_for(fut, timeout=self.timeout))

    async def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.endpoint
        msg: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params:
            msg["params"] = params
        await self.http.post(self.endpoint, headers={"Content-Type": "application/json", **self.headers}, json=msg, timeout=self.timeout)

    async def initialize(self) -> None:
        await self._start()
        await self.request(
            "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": CLIENT_INFO}
        )
        await self.notify("notifications/initialized")

    async def close(self) -> None:
        if self._reader:
            self._reader.cancel()
            try:
                await self._reader
            except (asyncio.CancelledError, Exception):
                pass


def _result(obj: dict[str, Any]) -> Any:
    if obj.get("error"):
        err = obj["error"]
        raise MCPError(str(err.get("message") if isinstance(err, dict) else err)[:500])
    return obj.get("result")


class MCPManager:
    def __init__(self, db: Database, crypto: Crypto, http: httpx.AsyncClient) -> None:
        self.db = db
        self.crypto = crypto
        self.http = http

    # --------------------------------------------------------------- storage
    async def list(self) -> list[dict[str, Any]]:
        rows = await self.db.fetch("SELECT * FROM mcp_servers ORDER BY created_at")
        return [self._public(r) for r in rows]

    def _public(self, r: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": r["id"], "name": r["name"], "url": r["url"], "transport": r["transport"],
            "enabled": r["enabled"], "has_auth": bool(r["headers_enc"]), "last_error": r["last_error"],
            "tools": [{"name": t.get("name"), "description": t.get("description", "")} for t in (r["tools"] or [])],
        }

    async def _row(self, sid: str) -> dict[str, Any]:
        r = await self.db.fetchrow("SELECT * FROM mcp_servers WHERE id=%s", (sid,))
        if not r:
            raise AppError("mcp.not_found", 404)
        return r

    def _validate(self, name: str, url: str, transport: str) -> tuple[str, str, str]:
        name = (name or "").strip()
        if not name or len(name) > 40 or not re.match(r"^[A-Za-z0-9_-]+$", name):
            raise AppError("mcp.invalid_name", 400)
        url = (url or "").strip()
        p = urlsplit(url)
        if p.scheme not in ("http", "https") or not p.netloc:
            raise AppError("mcp.invalid_url", 400)
        if transport not in ("http", "sse"):
            raise AppError("mcp.invalid_transport", 400)
        return name, url, transport

    async def create(self, name: str, url: str, transport: str = "http", bearer: str = "") -> dict[str, Any]:
        name, url, transport = self._validate(name, url, transport)
        if await self.db.fetchrow("SELECT 1 FROM mcp_servers WHERE name=%s", (name,)):
            raise AppError("mcp.duplicate_name", 409)
        enc = self.crypto.encrypt(json.dumps({"Authorization": f"Bearer {bearer}"})) if bearer else None
        sid = "m" + uuid.uuid4().hex[:12]
        await self.db.execute(
            "INSERT INTO mcp_servers (id, name, url, transport, headers_enc) VALUES (%s,%s,%s,%s,%s)",
            (sid, name, url, transport, enc),
        )
        try:
            await self.refresh_tools(sid)
        except AppError:
            pass
        return self._public(await self._row(sid))

    async def update(self, sid: str, data: dict[str, Any]) -> dict[str, Any]:
        r = await self._row(sid)
        name, url, transport = self._validate(
            data.get("name", r["name"]), data.get("url", r["url"]), data.get("transport", r["transport"])
        )
        enc = r["headers_enc"]
        if data.get("bearer") is not None:
            enc = self.crypto.encrypt(json.dumps({"Authorization": f"Bearer {data['bearer']}"})) if data["bearer"] else None
        enabled = bool(data.get("enabled", r["enabled"]))
        await self.db.execute(
            "UPDATE mcp_servers SET name=%s, url=%s, transport=%s, headers_enc=%s, enabled=%s, updated_at=now() WHERE id=%s",
            (name, url, transport, enc, enabled, sid),
        )
        return self._public(await self._row(sid))

    async def delete(self, sid: str) -> None:
        await self._row(sid)
        await self.db.execute("DELETE FROM mcp_servers WHERE id=%s", (sid,))

    # --------------------------------------------------------------- protocol
    def _session(self, r: dict[str, Any]) -> StreamableHTTPSession | LegacySSESession:
        headers: dict[str, str] = {}
        if r["headers_enc"]:
            headers = json.loads(self.crypto.decrypt(r["headers_enc"]))
        cls = LegacySSESession if r["transport"] == "sse" else StreamableHTTPSession
        return cls(self.http, r["url"], headers)

    async def refresh_tools(self, sid: str) -> list[dict[str, Any]]:
        r = await self._row(sid)
        sess = self._session(r)
        try:
            await sess.initialize()
            tools: list[dict[str, Any]] = []
            cursor = None
            for _ in range(20):
                res = await sess.request("tools/list", {"cursor": cursor} if cursor else {})
                tools.extend((res or {}).get("tools") or [])
                cursor = (res or {}).get("nextCursor")
                if not cursor:
                    break
        except (MCPError, httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
            await self.db.execute(
                "UPDATE mcp_servers SET last_error=%s, updated_at=now() WHERE id=%s", (str(exc)[:300] or type(exc).__name__, sid)
            )
            raise AppError("mcp.connect_failed", 502, detail=str(exc)[:200]) from exc
        finally:
            await sess.close()
        await self.db.execute(
            "UPDATE mcp_servers SET tools=%s, last_error=NULL, updated_at=now() WHERE id=%s", (Jsonb(tools), sid)
        )
        return tools

    async def tool_specs(self) -> tuple[list[dict[str, Any]], dict[str, tuple[str, str]]]:
        """OpenAI tool specs for every enabled server's cached tools + exposed-name -> (server_id, tool) map."""
        rows = await self.db.fetch("SELECT id, name, tools FROM mcp_servers WHERE enabled ORDER BY created_at")
        specs: list[dict[str, Any]] = []
        mapping: dict[str, tuple[str, str]] = {}
        for r in rows:
            for t in r["tools"] or []:
                tname = t.get("name")
                if not tname:
                    continue
                exposed = exposed_tool_name(r["name"], tname)
                if exposed in mapping:
                    continue
                mapping[exposed] = (r["id"], tname)
                schema = t.get("inputSchema") or {"type": "object", "properties": {}}
                specs.append({
                    "type": "function",
                    "function": {
                        "name": exposed,
                        "description": f"[MCP {r['name']}] {t.get('description') or ''}"[:1000],
                        "parameters": schema,
                    },
                })
        return specs, mapping

    async def call_tool(self, sid: str, tool: str, arguments: dict[str, Any]) -> str:
        r = await self._row(sid)
        sess = self._session(r)
        try:
            await sess.initialize()
            res = await sess.request("tools/call", {"name": tool, "arguments": arguments})
        except (MCPError, httpx.HTTPError, asyncio.TimeoutError, ValueError) as exc:
            return json.dumps({"error": f"MCP call failed: {str(exc)[:300] or type(exc).__name__}"})
        finally:
            await sess.close()
        return format_tool_result(res)


def format_tool_result(res: Any) -> str:
    if not isinstance(res, dict):
        return json.dumps(res, ensure_ascii=False)[:50_000]
    parts: list[str] = []
    for c in res.get("content") or []:
        if c.get("type") == "text":
            parts.append(str(c.get("text", "")))
        elif c.get("type") == "resource" and isinstance(c.get("resource"), dict):
            parts.append(str(c["resource"].get("text") or c["resource"].get("uri", "")))
        else:
            parts.append(f"[{c.get('type')} content omitted]")
    if not parts and res.get("structuredContent") is not None:
        parts.append(json.dumps(res["structuredContent"], ensure_ascii=False))
    text = "\n".join(parts)
    if res.get("isError"):
        text = "ERROR: " + text
    return text[:50_000]
