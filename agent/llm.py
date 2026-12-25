"""Minimal OpenAI-compatible client: streaming chat completions with tools, and embeddings."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx

from .errors import AppError
from .providers import Provider

log = logging.getLogger("agent.llm")

RETRY_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 520, 522, 524, 529}
MAX_ATTEMPTS = 4          # 1 try + 3 retries
BACKOFF_BASE = 1.0        # seconds: 1, 2, 4 (+ jitter); Retry-After is honoured up to MAX_RETRY_AFTER
MAX_RETRY_AFTER = 20.0


def http_error(status: int, detail: str) -> AppError:
    """A provider HTTP error with a code the UI can explain."""
    code = {401: "llm.auth_failed", 403: "llm.auth_failed", 404: "llm.model_not_found",
            429: "llm.rate_limited"}.get(status, "llm.http_error")
    low = detail.lower()
    if status == 400 and ("context" in low and ("length" in low or "window" in low or "too long" in low)
                          or "maximum context" in low or "too many tokens" in low):
        code = "llm.context_too_long"
    return AppError(code, 502, status=status, detail=detail)


def _retry_after(headers: Any, attempt: int) -> float:
    try:
        ra = float(headers.get("retry-after"))
        if ra >= 0:
            return min(ra, MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        pass
    return BACKOFF_BASE * (2 ** attempt) * (0.8 + 0.4 * random.random())


def _headers(p: Provider) -> dict[str, str]:
    h = {"Content-Type": "application/json"}
    if p.api_key:
        h["Authorization"] = f"Bearer {p.api_key}"
    return h


class ThinkSplitter:
    """Splits streamed content into visible text and <think>...</think> reasoning (models such as
    DeepSeek-R1 / QwQ served through some gateways put their reasoning inline). Tags may be split
    across chunks, so a possible tag prefix at the end of a chunk is held back."""

    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self) -> None:
        self.inside = False
        self.buf = ""
        self.seen_text = False

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        s = self.buf + chunk
        self.buf = ""
        while s:
            tag = self.CLOSE if self.inside else self.OPEN
            i = s.find(tag)
            if i >= 0:
                if i:
                    out.append(("reasoning" if self.inside else "text", s[:i]))
                s = s[i + len(tag):]
                self.inside = not self.inside
                continue
            keep = 0  # hold back a partial tag at the end
            for k in range(min(len(tag) - 1, len(s)), 0, -1):
                if tag.startswith(s[-k:]):
                    keep = k
                    break
            body = s[:len(s) - keep] if keep else s
            if body:
                out.append(("reasoning" if self.inside else "text", body))
            self.buf = s[len(s) - keep:] if keep else ""
            break
        return out

    def flush(self) -> list[tuple[str, str]]:
        if not self.buf:
            return []
        b, self.buf = self.buf, ""
        return [("reasoning" if self.inside else "text", b)]


def _rejects_stream_options(status: int, detail: str) -> bool:
    low = detail.lower()
    return status in (400, 422) and ("stream_options" in low or "include_usage" in low)


async def stream_chat(
    http: httpx.AsyncClient,
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    on_retry: Callable[[int, float, str], Awaitable[None]] | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Yield {"type": "text", "text"} and {"type": "reasoning", "text"} chunks, then one
    {"type": "done", "tool_calls", "finish_reason", "usage"}. Usage is requested with
    stream_options.include_usage (dropped again if the provider rejects it). A rate limit (429), a
    server error (5xx) or a connection failure is retried with exponential backoff (Retry-After
    honoured) as long as nothing has been streamed yet."""
    body: dict[str, Any] = {"model": model, "messages": messages, "stream": True,
                            "stream_options": {"include_usage": True}}
    if tools:
        body["tools"] = tools
    if temperature is not None:
        body["temperature"] = temperature
    if max_tokens:
        body["max_tokens"] = max_tokens
    calls: dict[int, dict[str, Any]] = {}
    finish: str | None = None
    usage: dict[str, Any] | None = None
    started = False
    think = ThinkSplitter()
    attempt = 0
    while attempt < MAX_ATTEMPTS:
        wait = None
        reason = ""
        try:
            async with http.stream(
                "POST", f"{provider.base_url}/chat/completions", headers=_headers(provider), json=body,
                timeout=httpx.Timeout(connect=20, read=300, write=60, pool=20),
            ) as resp:
                if resp.status_code >= 400:
                    detail = (await resp.aread())[:500].decode("utf-8", "replace")
                    if "stream_options" in body and _rejects_stream_options(resp.status_code, detail):
                        body.pop("stream_options")  # an older server: ask again without it (not a retry)
                        continue
                    if resp.status_code in RETRY_STATUSES and attempt < MAX_ATTEMPTS - 1:
                        wait, reason = _retry_after(resp.headers, attempt), f"HTTP {resp.status_code}"
                    else:
                        raise http_error(resp.status_code, detail)
                else:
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
                        if obj.get("usage"):
                            usage = obj["usage"]
                        for choice in obj.get("choices") or []:
                            delta = choice.get("delta") or {}
                            rtext = delta.get("reasoning_content") or delta.get("reasoning")
                            if isinstance(rtext, str) and rtext:
                                started = True
                                yield {"type": "reasoning", "text": rtext}
                            text = delta.get("content")
                            if text:
                                started = True
                                for kind, piece in think.feed(text):
                                    yield {"type": kind, "text": piece}
                            for tc in delta.get("tool_calls") or []:
                                started = True
                                idx = tc.get("index", 0)
                                cur = calls.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                                if tc.get("id"):
                                    cur["id"] = tc["id"]
                                fn = tc.get("function") or {}
                                if fn.get("name"):
                                    cur["function"]["name"] += fn["name"]
                                if fn.get("arguments"):
                                    cur["function"]["arguments"] += fn["arguments"]
                                    yield {"type": "tool_args", "index": idx, "name": cur["function"]["name"],
                                           "length": len(cur["function"]["arguments"])}
                            if choice.get("finish_reason"):
                                finish = choice["finish_reason"]
        except httpx.HTTPError as exc:
            if started or attempt >= MAX_ATTEMPTS - 1:
                raise AppError("llm.connection_error", 502, detail=type(exc).__name__) from exc
            wait, reason = _retry_after({}, attempt), type(exc).__name__
        if wait is None:
            break
        log.warning("model request failed (%s); retrying in %.1fs", reason, wait)
        if on_retry:
            await on_retry(attempt + 1, wait, reason)
        await asyncio.sleep(wait)
        attempt += 1
    for kind, piece in think.flush():
        yield {"type": kind, "text": piece}
    tool_calls = []
    for i in sorted(calls):
        c = calls[i]
        if not c["id"]:
            c["id"] = f"call_{i}"
        if c["function"]["name"]:
            tool_calls.append(c)
    yield {"type": "done", "tool_calls": tool_calls, "finish_reason": finish, "usage": usage}


async def complete(http: httpx.AsyncClient, provider: Provider, model: str, messages: list[dict[str, Any]],
                   max_tokens: int | None = None) -> tuple[str, dict[str, Any] | None]:
    """One answer without tools (used for summaries): (text, usage). Reasoning is dropped."""
    parts: list[str] = []
    usage = None
    async for ev in stream_chat(http, provider, model, messages, None, 0.2, max_tokens):
        if ev["type"] == "text":
            parts.append(ev["text"])
        elif ev["type"] == "done":
            usage = ev.get("usage")
    return "".join(parts).strip(), usage


async def embed(http: httpx.AsyncClient, provider: Provider, model: str, texts: list[str]) -> list[list[float]]:
    try:
        r = await http.post(
            f"{provider.base_url}/embeddings", headers=_headers(provider),
            json={"model": model, "input": texts}, timeout=120,
        )
    except httpx.HTTPError as exc:
        raise AppError("llm.connection_error", 502, detail=type(exc).__name__) from exc
    if r.status_code >= 400:
        raise http_error(r.status_code, r.text[:300])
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
