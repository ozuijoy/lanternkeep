"""OpenAI-compatible providers: configured in the DB (editable) or via env (read-only)."""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Config
from .crypto import Crypto, mask
from .db import Database, Jsonb
from .errors import AppError

MODEL_SEP = "::"
MODEL_TAGS = ("chat", "embedding", "rerank", "vision")  # vision: a chat model that accepts images
_RERANK_RE = re.compile(r"rerank", re.I)
_VISION_RE = re.compile(r"vision|-vl\b|vl-|llava|pixtral|gpt-4o|gpt-4\.1|gpt-5|claude-(3|sonnet|opus|haiku)|gemini|"
                        r"qwen2(\.5)?-vl|internvl|minicpm-v|moondream|glm-4v|gemma-3", re.I)
_EMBED_RE = re.compile(r"embed|^bge-(?!.*rerank)|(^|/)(e5|gte|bge)-|^jina-clip|colbert", re.I)


def infer_tags(model: str) -> list[str]:
    """Guess a model's role from its id. Used until the user tags the model explicitly."""
    if _RERANK_RE.search(model):
        return ["rerank"]
    if _EMBED_RE.search(model):
        return ["embedding"]
    if _VISION_RE.search(model):
        return ["chat", "vision"]
    return ["chat"]


@dataclass
class Provider:
    id: str
    name: str
    base_url: str
    api_key: str
    models: list[str]
    source: str  # "env" | "db"

    def public(self, tags: dict[tuple[str, str], list[str]] | None = None) -> dict[str, Any]:
        tags = tags or {}
        return {
            "id": self.id,
            "name": self.name,
            "base_url": self.base_url,
            "api_key": {"set": bool(self.api_key), "masked": mask(self.api_key)},
            "models": self.models,
            "model_tags": [
                {"model": m, "tags": tags.get((self.id, m), infer_tags(m)), "inferred": (self.id, m) not in tags}
                for m in self.models
            ],
            "source": self.source,
            "readonly": self.source == "env",
        }


def model_ref(provider_id: str, model: str) -> str:
    return f"{provider_id}{MODEL_SEP}{model}"


def split_model_ref(ref: str) -> tuple[str, str]:
    if not ref or MODEL_SEP not in ref:
        raise AppError("model.not_configured", 400)
    pid, _, model = ref.partition(MODEL_SEP)
    if not pid or not model:
        raise AppError("model.not_configured", 400)
    return pid, model


def _validate_base_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise AppError("provider.invalid_url", 400)
    return url


def _clean_models(models: Any) -> list[str]:
    if isinstance(models, str):
        models = models.split(",")
    if not isinstance(models, list):
        return []
    out: list[str] = []
    for m in models:
        s = str(m).strip()
        if s and s not in out and len(s) <= 200:
            out.append(s)
    return out[:500]


class ProviderStore:
    def __init__(self, cfg: Config, db: Database, crypto: Crypto, http: httpx.AsyncClient) -> None:
        self.cfg = cfg
        self.db = db
        self.crypto = crypto
        self.http = http

    def _env(self) -> list[Provider]:
        return [Provider(p.id, p.name, p.base_url, p.api_key, list(p.models), "env") for p in self.cfg.env_providers]

    async def list(self) -> list[Provider]:
        rows = await self.db.fetch("SELECT * FROM providers ORDER BY created_at")
        out = self._env()
        for r in rows:
            key = ""
            if r["api_key_enc"]:
                try:
                    key = self.crypto.decrypt(r["api_key_enc"])
                except AppError:
                    key = ""
            out.append(Provider(r["id"], r["name"], r["base_url"], key, list(r["models"] or []), "db"))
        return out

    async def get(self, pid: str) -> Provider:
        for p in await self.list():
            if p.id == pid:
                return p
        raise AppError("provider.not_found", 404)

    async def create(self, name: str, base_url: str, api_key: str = "", models: Any = None) -> Provider:
        name = (name or "").strip()
        if not name or len(name) > 100:
            raise AppError("provider.invalid_name", 400)
        base = _validate_base_url(base_url)
        enc = self.crypto.encrypt(api_key) if api_key else None
        pid = "p" + uuid.uuid4().hex[:12]
        await self.db.execute(
            "INSERT INTO providers (id, name, base_url, api_key_enc, models) VALUES (%s,%s,%s,%s,%s)",
            (pid, name, base, enc, Jsonb(_clean_models(models or []))),
        )
        return await self.get(pid)

    async def update(self, pid: str, data: dict[str, Any]) -> Provider:
        p = await self.get(pid)
        if p.source == "env":
            raise AppError("provider.readonly", 400)
        sets: list[str] = []
        params: list[Any] = []
        if "name" in data:
            name = str(data["name"] or "").strip()
            if not name or len(name) > 100:
                raise AppError("provider.invalid_name", 400)
            sets.append("name=%s")
            params.append(name)
        if "base_url" in data:
            sets.append("base_url=%s")
            params.append(_validate_base_url(data["base_url"]))
        if data.get("api_key") is not None:
            sets.append("api_key_enc=%s")
            params.append(self.crypto.encrypt(data["api_key"]) if data["api_key"] else None)
        if "models" in data:
            sets.append("models=%s")
            params.append(Jsonb(_clean_models(data["models"])))
        if sets:
            sets.append("updated_at=now()")
            await self.db.execute(f"UPDATE providers SET {', '.join(sets)} WHERE id=%s", (*params, pid))
        return await self.get(pid)

    async def delete(self, pid: str) -> None:
        p = await self.get(pid)
        if p.source == "env":
            raise AppError("provider.readonly", 400)
        await self.db.execute("DELETE FROM providers WHERE id=%s", (pid,))
        await self.db.execute("DELETE FROM model_tags WHERE provider_id=%s", (pid,))

    async def fetch_models(self, pid: str, save: bool = True) -> list[str]:
        p = await self.get(pid)
        headers = {"Authorization": f"Bearer {p.api_key}"} if p.api_key else {}
        try:
            r = await self.http.get(f"{p.base_url}/models", headers=headers, timeout=20)
            r.raise_for_status()
            data = r.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise AppError("provider.models_fetch_failed", 502) from exc
        items = data.get("data", data) if isinstance(data, dict) else data
        models = sorted({str(m.get("id")) for m in items if isinstance(m, dict) and m.get("id")})
        if save and p.source == "db":
            await self.db.execute(
                "UPDATE providers SET models=%s, updated_at=now() WHERE id=%s", (Jsonb(models), pid)
            )
        return models

    async def resolve(self, ref: str) -> tuple[Provider, str]:
        pid, model = split_model_ref(ref)
        return await self.get(pid), model

    # ------------------------------------------------------------ model tags
    async def has_tag(self, ref: str, tag: str) -> bool:
        pid, model = split_model_ref(ref)
        row = await self.db.fetchrow("SELECT tags FROM model_tags WHERE provider_id=%s AND model=%s", (pid, model))
        return tag in (list(row["tags"] or []) if row else infer_tags(model))

    async def tags_map(self) -> dict[tuple[str, str], list[str]]:
        rows = await self.db.fetch("SELECT provider_id, model, tags FROM model_tags")
        return {(r["provider_id"], r["model"]): list(r["tags"] or []) for r in rows}

    async def set_tags(self, pid: str, model: str, tags: Any) -> list[str]:
        """Tag a model (any provider, env ones too). `tags=None` resets to the inferred guess."""
        p = await self.get(pid)
        if model not in p.models:
            raise AppError("provider.unknown_model", 404, model=model)
        if tags is None:
            await self.db.execute("DELETE FROM model_tags WHERE provider_id=%s AND model=%s", (pid, model))
            return infer_tags(model)
        if not isinstance(tags, list) or not all(t in MODEL_TAGS for t in tags):
            raise AppError("provider.invalid_tags", 400)
        clean = [t for t in MODEL_TAGS if t in tags]
        await self.db.execute(
            """INSERT INTO model_tags (provider_id, model, tags) VALUES (%s,%s,%s)
               ON CONFLICT (provider_id, model) DO UPDATE SET tags=EXCLUDED.tags""",
            (pid, model, Jsonb(clean)),
        )
        return clean
