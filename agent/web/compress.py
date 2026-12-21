"""gzip for JSON API responses only. Streams (SSE), downloads and ZIP archives pass through
untouched, so nothing is buffered or compressed twice."""
from __future__ import annotations

import gzip
from typing import Any

MIN_SIZE = 1024


class JSONGzipMiddleware:
    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        accept = dict(scope.get("headers") or []).get(b"accept-encoding", b"")
        if b"gzip" not in accept:
            await self.app(scope, receive, send)
            return
        start: dict[str, Any] | None = None
        chunks: list[bytes] = []
        passthrough = False

        async def wrapped(message: dict[str, Any]) -> None:
            nonlocal start, passthrough
            if message["type"] == "http.response.start":
                headers = dict(message.get("headers") or [])
                ctype = headers.get(b"content-type", b"")
                if not ctype.startswith(b"application/json") or b"content-encoding" in headers:
                    passthrough = True
                    await send(message)
                    return
                start = message
                return
            if passthrough or start is None:
                await send(message)
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            body = b"".join(chunks)
            headers = [(k, v) for k, v in start.get("headers") or [] if k not in (b"content-length",)]
            if len(body) >= MIN_SIZE:
                body = gzip.compress(body, 5)
                headers.append((b"content-encoding", b"gzip"))
            headers.append((b"vary", b"Accept-Encoding"))
            headers.append((b"content-length", str(len(body)).encode()))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body})

        await self.app(scope, receive, wrapped)
