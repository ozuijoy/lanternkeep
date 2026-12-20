"""Minimal OpenAI-compatible client: streaming chat completions with tools, and embeddings."""
from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import httpx

from .errors import AppError
from .providers import Provider


def _headers(p: Provider) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if p.api_key:
        h["Authorization"] = f"Bearer {p.api_key}"
    return h


async def stream_chat(
    http: httpx.AsyncClient,
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield {"type": "text", "text"} chunks, then one {"type": "done", "tool_calls", "finish_reason"}."""
    body: dict[str, Any] = {"model": model, "messages": messages, "stream": True}
    if tools:
        body["tools"] = tools
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens:
        body["max_tokens"] = max_tokens
    calls: dict[int, dict[str, Any]] = {}
    finish: str | None = None
    try:
        async with http.stream(
            "POST", f"{provider.base_url}/chat/completions", headers=_headers(provider), json=body,
            timeout=httpx.Timeout(connect=20, read=300, write=60, pool=20),
        ) as resp:
            if resp.status_code >= 400:
                detail = (await resp.aread())[:500].decode("utf-8", "replace")
                raise AppError("llm.http_error", 502, status=resp.status_code, detail=detail)
            async for line in resp.aiter_lines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    obj = json.loads(data)
                except ValueError:
                    continue
                if obj.get("error"):
                    raise AppError("llm.http_error", 502, status=0, detail=str(obj["error"])[:500])
                for choice in obj.get("choices") or []:
                    delta = choice.get("delta") or {}
                    text = delta.get("content")
                    if text:
                        yield {"type": "text", "text": text}
                    for tc in delta.get("tool_calls") or []:
                        idx = tc.get("index", 0)
                        cur = calls.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            cur["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            cur["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            cur["function"]["arguments"] += fn["arguments"]
                    if choice.get("finish_reason"):
                        finish = choice["finish_reason"]
    except httpx.HTTPError as exc:
        raise AppError("llm.connection_error", 502, detail=type(exc).__name__) from exc
    tool_calls = []
    for i in sorted(calls):
        c = calls[i]
        if not c["id"]:
            c["id"] = f"call_{i}"
        if c["function"]["name"]:
            tool_calls.append(c)
    yield {"type": "done", "tool_calls": tool_calls, "finish_reason": finish}


async def embed(http: httpx.AsyncClient, provider: Provider, model: str, texts: list[str]) -> list[list[float]]:
    try:
        r = await http.post(
            f"{provider.base_url}/embeddings", headers=_headers(provider),
            json={"model": model, "input": texts}, timeout=120,
        )
    except httpx.HTTPError as exc:
        raise AppError("llm.connection_error", 502, detail=type(exc).__name__) from exc
    if r.status_code >= 400:
        raise AppError("llm.http_error", 502, status=r.status_code, detail=r.text[:300])
    data = r.json().get("data") or []
    data.sort(key=lambda d: d.get("index", 0))
    vecs = [d["embedding"] for d in data]
    if len(vecs) != len(texts):
        raise AppError("llm.bad_embedding_response", 502)
    return vecs


def parse_rerank(data: Any, n_docs: int) -> list[tuple[int, float]]:
    """Accept the common /rerank response shapes:
    {"results": [{"index", "relevance_score"}]} (Jina, Cohere, SiliconFlow),
    {"data": [{"index", "relevance_score"}]} (Voyage), or a bare list with "score" (TEI)."""
    items: Any = None
    if isinstance(data, dict):
        items = data.get("results")
        if items is None:
            items = data.get("data")
        if isinstance(items, dict):  # some proxies nest once more
            items = items.get("results") or items.get("data")
    elif isinstance(data, list):
        items = data
    if not isinstance(items, list):
        raise AppError("llm.bad_rerank_response", 502)
    out: list[tuple[int, float]] = []
    for it in items:
        if not isinstance(it, dict):
            raise AppError("llm.bad_rerank_response", 502)
        idx = it.get("index")
        score = it.get("relevance_score", it.get("score"))
        if not isinstance(idx, int) or isinstance(idx, bool) or not 0 <= idx < n_docs or not isinstance(score, (int, float)):
            raise AppError("llm.bad_rerank_response", 502)
        out.append((idx, float(score)))
    out.sort(key=lambda x: x[1], reverse=True)
    return out


async def rerank(
    http: httpx.AsyncClient, provider: Provider, model: str, query: str, documents: list[str], top_n: int | None = None,
    timeout: float = 30,
) -> list[tuple[int, float]]:
    """POST {base_url}/rerank in the common Jina/Cohere/Voyage/SiliconFlow format.
    Returns (document index, relevance score) pairs, best first."""
    if not documents:
        return []
    top_n = min(top_n or len(documents), len(documents))
    body: dict[str, Any] = {"model": model, "query": query, "documents": documents}
    # Voyage names the limit top_k; everyone else uses top_n.
    body["top_k" if "voyageai.com" in provider.base_url else "top_n"] = top_n
    try:
        r = await http.post(f"{provider.base_url}/rerank", headers=_headers(provider), json=body, timeout=timeout)
    except httpx.HTTPError as exc:
        raise AppError("llm.connection_error", 502, detail=type(exc).__name__) from exc
    if r.status_code >= 400:
        raise AppError("llm.http_error", 502, status=r.status_code, detail=r.text[:300])
    try:
        data = r.json()
    except ValueError as exc:
        raise AppError("llm.bad_rerank_response", 502) from exc
    return parse_rerank(data, len(documents))[:top_n]
