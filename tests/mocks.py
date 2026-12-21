"""Mock servers for tests: an OpenAI-compatible LLM and an MCP server (Streamable HTTP + legacy SSE)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import uuid
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route


# --------------------------------------------------------------------------- LLM
class LLMControl:
    def __init__(self) -> None:
        self.script: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []
        self.embed_calls = 0
        self.rerank_calls: list[dict[str, Any]] = []
        self.searx_calls: list[dict[str, Any]] = []
        self.rerank_mode = "results"  # results | data | list | fail | bad
        self.rerank_favorite = ""  # documents containing this get a big boost

    def push(self, *steps: dict[str, Any]) -> None:
        self.script.extend(steps)

    def reset(self) -> None:
        self.script.clear()
        self.requests.clear()


def fake_embedding(text: str, dim: int = 16) -> list[float]:
    v = [0.0] * dim
    for ch in text.lower():
        h = int(hashlib.md5(ch.encode()).hexdigest(), 16)
        v[h % dim] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def llm_app(ctl: LLMControl) -> Starlette:
    async def models(request: Request) -> Response:
        return JSONResponse({"object": "list", "data": [{"id": "mock-chat"}, {"id": "mock-embed"}, {"id": "mock-rerank"}]})

    async def embeddings(request: Request) -> Response:
        body = await request.json()
        ctl.embed_calls += 1
        inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return JSONResponse({"data": [{"index": i, "embedding": fake_embedding(t)} for i, t in enumerate(inputs)]})

    async def rerank(request: Request) -> Response:
        body = await request.json()
        ctl.rerank_calls.append({**body, "authorization": request.headers.get("authorization")})
        if ctl.rerank_mode == "fail":
            return JSONResponse({"error": "rerank down"}, status_code=503)
        if ctl.rerank_mode == "bad":
            return JSONResponse({"unexpected": True})
        terms = [t for t in str(body["query"]).lower().split() if t]
        scored = []
        for i, doc in enumerate(body["documents"]):
            low = str(doc).lower()
            sc = sum(low.count(t) for t in terms) / 10
            if ctl.rerank_favorite and ctl.rerank_favorite.lower() in low:
                sc += 10
            scored.append({"index": i, "relevance_score": round(sc, 4)})
        scored.sort(key=lambda x: x["relevance_score"], reverse=True)
        top = int(body.get("top_n") or body.get("top_k") or len(scored))
        scored = scored[:top]
        if ctl.rerank_mode == "data":
            return JSONResponse({"object": "list", "data": scored, "model": body["model"]})
        if ctl.rerank_mode == "list":
            return JSONResponse([{"index": x["index"], "score": x["relevance_score"]} for x in scored])
        return JSONResponse({"model": body["model"], "results": scored})

    async def searxng(request: Request) -> Response:
        """A tiny SearXNG stand-in: GET /search?q=...&format=json."""
        ctl.searx_calls.append(dict(request.query_params))
        if request.query_params.get("format") != "json":
            return Response("format not allowed", status_code=403)
        q = request.query_params.get("q", "")
        return JSONResponse({"query": q, "results": [
            {"title": f"Result {i} for {q}", "url": f"https://example.org/{i}", "content": f"Snippet {i} about {q}", "engine": "mock"}
            for i in range(1, 8)
        ]})

    async def chat(request: Request) -> Response:
        body = await request.json()
        ctl.requests.append(body)
        step = ctl.script.pop(0) if ctl.script else None
        if step is None:
            last_user = next((m["content"] for m in reversed(body["messages"]) if m["role"] == "user"), "")
            step = {"text": f"echo: {last_user}"}
        if step.get("status"):
            return JSONResponse({"error": {"message": step.get("message", "boom")}}, status_code=step["status"],
                                headers=step.get("headers"))
        delay = float(step.get("delay", 0))

        async def gen():
            base = {"id": "c1", "object": "chat.completion.chunk", "model": body["model"]}
            if "text" in step:
                text = step["text"]
                size = int(step.get("chunk", 3))
                for i in range(0, len(text), size):
                    if delay:
                        await asyncio.sleep(delay)
                    yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"content": text[i:i + size]}}]}) + "\n\n"
            for idx, tc in enumerate(step.get("tool_calls", [])):
                args = json.dumps(tc.get("arguments", {}))
                first = {"index": idx, "id": tc.get("id", f"call_{uuid.uuid4().hex[:8]}"), "type": "function",
                         "function": {"name": tc["name"], "arguments": args[: len(args) // 2]}}
                yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"tool_calls": [first]}}]}) + "\n\n"
                rest = {"index": idx, "function": {"arguments": args[len(args) // 2:]}}
                yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {"tool_calls": [rest]}}]}) + "\n\n"
            finish = "tool_calls" if step.get("tool_calls") else "stop"
            yield "data: " + json.dumps({**base, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def echo(request: Request) -> Response:
        body = await request.body()
        return JSONResponse({"method": request.method, "body": body.decode("utf-8", "replace"),
                             "content_type": request.headers.get("content-type", ""),
                             "x_test": request.headers.get("x-test", "")})

    return Starlette(routes=[
        Route("/echo", echo, methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"]),
        Route("/v1/models", models),
        Route("/v1/embeddings", embeddings, methods=["POST"]),
        Route("/v1/rerank", rerank, methods=["POST"]),
        Route("/search", searxng),
        Route("/v1/chat/completions", chat, methods=["POST"]),
    ])


# --------------------------------------------------------------------------- MCP
class MCPControl:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.sessions: set[str] = set()
        self.auth_headers: list[str | None] = []
        self.sse_queues: dict[str, asyncio.Queue[str]] = {}


TOOLS = [{
    "name": "echo",
    "description": "Echo the given text back.",
    "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
}]


def _handle_rpc(ctl: MCPControl, msg: dict[str, Any]) -> dict[str, Any] | None:
    method = msg.get("method")
    if "id" not in msg:
        return None  # notification
    if method == "initialize":
        result: Any = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "mock", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        ctl.calls.append(msg["params"])
        text = msg["params"].get("arguments", {}).get("text", "")
        result = {"content": [{"type": "text", "text": f"echoed: {text}"}], "isError": False}
    else:
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": "method not found"}}
    return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


def mcp_app(ctl: MCPControl) -> Starlette:
    async def streamable(request: Request) -> Response:
        ctl.auth_headers.append(request.headers.get("authorization"))
        if request.method == "DELETE":
            ctl.sessions.discard(request.headers.get("mcp-session-id", ""))
            return Response(status_code=204)
        msg = await request.json()
        headers: dict[str, str] = {}
        if msg.get("method") == "initialize":
            sid = uuid.uuid4().hex
            ctl.sessions.add(sid)
            headers["Mcp-Session-Id"] = sid
        else:
            if request.headers.get("mcp-session-id") not in ctl.sessions:
                return JSONResponse({"error": "bad session"}, status_code=404)
        resp = _handle_rpc(ctl, msg)
        if resp is None:
            return Response(status_code=202, headers=headers)
        if msg.get("method") == "tools/call":  # answer this one as an SSE stream
            async def gen():
                yield "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "method": "notifications/progress", "params": {}}) + "\n\n"
                yield "event: message\ndata: " + json.dumps(resp) + "\n\n"
            return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)
        return JSONResponse(resp, headers=headers)

    async def sse(request: Request) -> Response:
        sid = uuid.uuid4().hex
        q: asyncio.Queue[str] = asyncio.Queue()
        ctl.sse_queues[sid] = q

        async def gen():
            yield f"event: endpoint\ndata: /messages?sid={sid}\n\n"
            while True:
                data = await q.get()
                yield f"event: message\ndata: {data}\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    async def messages(request: Request) -> Response:
        sid = request.query_params.get("sid", "")
        q = ctl.sse_queues.get(sid)
        if not q:
            return Response(status_code=404)
        resp = _handle_rpc(ctl, await request.json())
        if resp is not None:
            await q.put(json.dumps(resp))
        return Response(status_code=202)

    return Starlette(routes=[
        Route("/mcp", streamable, methods=["POST", "DELETE"]),
        Route("/sse", sse),
        Route("/messages", messages, methods=["POST"]),
    ])
