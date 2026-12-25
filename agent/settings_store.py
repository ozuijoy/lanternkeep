"""Key/value app settings in the `settings` table, with encrypted secrets."""
from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .crypto import Crypto, mask
from .db import Database, Jsonb
from .errors import AppError

# Plain settings with their defaults and validators.
DEFAULTS: dict[str, Any] = {
    "global_system_prompt": "",
    "temperature": 0.7,
    "max_tokens": 0,  # 0 = provider default
    "max_tool_rounds": 6,
    "default_chat_model": "",  # "<provider_id>::<model>"
    "default_embedding_model": "",  # "" = embeddings off
    "default_rerank_model": "",  # "" = no reranking (hybrid order)
    "rerank_candidates": 20,  # hybrid candidates sent to the rerank model
    "web_search_provider": "",  # "" | see WEB_SEARCH_PROVIDERS
    "searxng_url": "",  # self-hosted SearXNG base URL (JSON format enabled)
    "web_fetch_via_jina": False,
    "memory_inject_chars": 4000,
    "ui_locale": "",
    "ui_theme": "system",  # system | light | dark
    "tool_permissions": {},  # see agent/permissions.py
    "unattended_approval": "allow",  # scheduled runs outside projects: allow | wait | deny
    "run_python_timeout": 30,  # seconds
    "run_python_memory_mb": 256,
    # v5: context management and usage
    "default_context_window": 32768,  # tokens, for models without their own value in model_info
    "auto_compact": False,  # summarize older turns when the context nears the model's limit
    "compact_threshold": 0.8,  # fraction of the context window that triggers auto-compaction
    "model_info": {},  # {"<provider_id>::<model>": {"context_window": int, "input_price": float, "output_price": float}}
    "price_currency": "USD",  # label for the per-1M-token prices
    "prompt_templates": [],  # [{"name": "review", "description": "...", "body": "... {{input}} ..."}] -> /review
}

SECRET_KEYS = ("jina_api_key", "tavily_api_key", "serper_api_key", "langsearch_api_key")
WEB_SEARCH_PROVIDERS = ("", "jina", "tavily", "searxng", "duckduckgo", "serper", "langsearch")


def _validate(key: str, value: Any) -> Any:
    try:
        if key == "temperature":
            v = float(value)
            if not 0 <= v <= 2:
                raise ValueError
            return v
        if key in ("max_tokens",):
            v = int(value)
            if not 0 <= v <= 1_000_000:
                raise ValueError
            return v
        if key == "max_tool_rounds":
            v = int(value)
            if not 1 <= v <= 50:
                raise ValueError
            return v
        if key == "memory_inject_chars":
            v = int(value)
            if not 0 <= v <= 50_000:
                raise ValueError
            return v
        if key == "rerank_candidates":
            v = int(value)
            if not 5 <= v <= 100:
                raise ValueError
            return v
        if key == "searxng_url":
            v = str(value or "").strip().rstrip("/")
            if v:
                parts = urlsplit(v)
                if parts.scheme not in ("http", "https") or not parts.netloc or len(v) > 500:
                    raise ValueError
            return v
        if key == "web_search_provider":
            if value not in WEB_SEARCH_PROVIDERS:
                raise ValueError
            return value
        if key == "ui_theme":
            if value not in ("system", "light", "dark"):
                raise ValueError
            return value
        if key == "tool_permissions":
            from .permissions import clean_map
            from .tools import BUILTIN_MODES

            return clean_map(value, BUILTIN_MODES, allow_inherit=True)
        if key == "unattended_approval":
            if value not in ("allow", "wait", "deny"):
                raise ValueError
            return value
        if key == "run_python_timeout":
            v = int(value)
            if not 5 <= v <= 300:
                raise ValueError
            return v
        if key == "run_python_memory_mb":
            v = int(value)
            if not 64 <= v <= 4096:
                raise ValueError
            return v
        if key in ("web_fetch_via_jina", "auto_compact"):
            return bool(value)
        if key == "default_context_window":
            v = int(value)
            if not 1000 <= v <= 10_000_000:
                raise ValueError
            return v
        if key == "compact_threshold":
            v = float(value)
            if not 0.3 <= v <= 0.95:
                raise ValueError
            return v
        if key == "price_currency":
            v = str(value or "").strip()[:8]
            if not v or not v.replace("$", "").isalnum():
                raise ValueError
            return v
        if key == "model_info":
            return clean_model_info(value)
        if key == "prompt_templates":
            from .extras import clean_templates

            return clean_templates(value)
        if isinstance(DEFAULTS[key], str):
            if not isinstance(value, str) or len(value) > 100_000:
                raise ValueError
            return value
    except (TypeError, ValueError) as exc:
        raise AppError("settings.invalid_value", 400, key=key) from exc
    return value


def clean_model_info(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or len(value) > 2000:
        raise ValueError
    out: dict[str, Any] = {}
    for ref, info in value.items():
        if not isinstance(ref, str) or "::" not in ref or len(ref) > 400 or not isinstance(info, dict):
            raise ValueError
        clean: dict[str, Any] = {}
        cw = info.get("context_window")
        if cw not in (None, "", 0):
            cw = int(cw)
            if not 1000 <= cw <= 10_000_000:
                raise ValueError
            clean["context_window"] = cw
        for k in ("input_price", "output_price"):
            v = info.get(k)
            if v not in (None, ""):
                v = float(v)
                if not 0 <= v <= 100_000:
                    raise ValueError
                clean[k] = v
        if clean:
            out[ref] = clean
    return out


class SettingsStore:
    def __init__(self, db: Database, crypto: Crypto) -> None:
        self.db = db
        self.crypto = crypto
        self._cache: dict[str, Any] | None = None

    async def _load(self) -> dict[str, Any]:
        if self._cache is None:
            rows = await self.db.fetch("SELECT key, value FROM settings")
            self._cache = {r["key"]: r["value"] for r in rows}
        return self._cache

    def invalidate(self) -> None:
        self._cache = None

    async def get(self, key: str) -> Any:
        data = await self._load()
        if key in data:
            return data[key]
        return DEFAULTS.get(key)

    async def all_public(self) -> dict[str, Any]:
        data = await self._load()
        out = {k: data.get(k, d) for k, d in DEFAULTS.items()}
        for k in SECRET_KEYS:
            enc = data.get(k)
            secret = ""
            if enc:
                try:
                    secret = self.crypto.decrypt(enc)
                except AppError:
                    secret = "????????"
            out[k] = {"set": bool(enc), "masked": mask(secret)}
        out["encryption_available"] = self.crypto.enabled
        return out

    async def update(self, values: dict[str, Any]) -> None:
        to_write: dict[str, Any] = {}
        for key, value in values.items():
            if key in DEFAULTS:
                to_write[key] = _validate(key, value)
            elif key in SECRET_KEYS:
                if value is None:
                    continue  # unchanged
                if value == "":
                    to_write[key] = None  # clear
                else:
                    to_write[key] = self.crypto.encrypt(str(value))
            else:
                raise AppError("settings.unknown_key", 400, key=key)
        async with self.db.connection() as conn:
            async with conn.transaction():
                for key, value in to_write.items():
                    if value is None:
                        await conn.execute("DELETE FROM settings WHERE key = %s", (key,))
                    else:
                        await conn.execute(
                            """INSERT INTO settings (key, value) VALUES (%s, %s)
                               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
                            (key, Jsonb(value)),
                        )
        self.invalidate()

    async def secret(self, key: str) -> str:
        data = await self._load()
        enc = data.get(key)
        return self.crypto.decrypt(enc) if enc else ""
