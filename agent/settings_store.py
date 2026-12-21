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
        if key == "web_fetch_via_jina":
            return bool(value)
        if isinstance(DEFAULTS[key], str):
            if not isinstance(value, str) or len(value) > 100_000:
                raise ValueError
            return value
    except (TypeError, ValueError) as exc:
        raise AppError("settings.invalid_value", 400, key=key) from exc
    return value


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
