"""Token estimates (used only when a provider reports no usage, and for context planning) and
per-reply cost from the optional per-model prices in settings."""
from __future__ import annotations

import json
import re
from typing import Any

# CJK, kana and hangul: about one token per character; other text: about four characters per token.
_CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\u3040-\u30ff]")
IMAGE_TOKENS = 765  # a typical high-detail image tile budget; only an estimate


def estimate(text: str | None) -> int:
    if not text:
        return 0
    cjk = len(_CJK.findall(text))
    return cjk + (len(text) - cjk + 3) // 4


def estimate_messages(messages: list[dict[str, Any]]) -> int:
    """Rough prompt size of an OpenAI-style message list (4 tokens of overhead per message)."""
    total = 0
    for m in messages:
        total += 4
        c = m.get("content")
        if isinstance(c, str):
            total += estimate(c)
        elif isinstance(c, list):
            for part in c:
                if part.get("type") == "text":
                    total += estimate(part.get("text"))
                elif part.get("type") == "image_url":
                    total += IMAGE_TOKENS
        if m.get("tool_calls"):
            total += estimate(json.dumps(m["tool_calls"], ensure_ascii=False))
    return total


def normalize_usage(raw: dict[str, Any] | None) -> dict[str, int] | None:
    """prompt/completion/total tokens (+ cached and reasoning when the provider reports them)."""
    if not isinstance(raw, dict):
        return None
    def num(v: Any) -> int | None:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None
    p = num(raw.get("prompt_tokens", raw.get("input_tokens")))
    c = num(raw.get("completion_tokens", raw.get("output_tokens")))
    if p is None and c is None:
        return None
    out = {"prompt_tokens": p or 0, "completion_tokens": c or 0}
    out["total_tokens"] = num(raw.get("total_tokens")) or out["prompt_tokens"] + out["completion_tokens"]
    cached = num((raw.get("prompt_tokens_details") or {}).get("cached_tokens")) if isinstance(raw.get("prompt_tokens_details"), dict) else None
    if cached:
        out["cached_tokens"] = cached
    reasoning = num((raw.get("completion_tokens_details") or {}).get("reasoning_tokens")) \
        if isinstance(raw.get("completion_tokens_details"), dict) else None
    if reasoning:
        out["reasoning_tokens"] = reasoning
    return out


def cost(usage: dict[str, int] | None, info: dict[str, Any] | None) -> float | None:
    """Cost in the price fields' currency; prices are per 1M tokens. None when no price is set."""
    if not usage or not info:
        return None
    ip, op = info.get("input_price"), info.get("output_price")
    if ip is None and op is None:
        return None
    return round((usage.get("prompt_tokens", 0) * float(ip or 0) + usage.get("completion_tokens", 0) * float(op or 0)) / 1_000_000, 8)
