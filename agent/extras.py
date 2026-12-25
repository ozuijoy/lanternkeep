"""v5 additions: artifacts (versioned content shown in a side pane), images for vision models,
custom agent profiles, prompt templates and read-only share links."""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import re
import uuid
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from .errors import AppError

if TYPE_CHECKING:
    from .services import Services

# ----------------------------------------------------------------------------- artifacts
ARTIFACT_TYPES = ("html", "svg", "markdown", "mermaid", "code")
ARTIFACT_MAX = 500_000  # characters
_KEY_RE = re.compile(r"[^a-z0-9_-]+")
EXT = {"html": ".html", "svg": ".svg", "markdown": ".md", "mermaid": ".mmd"}
CODE_EXT = {"python": ".py", "py": ".py", "javascript": ".js", "js": ".js", "typescript": ".ts", "ts": ".ts",
            "json": ".json", "css": ".css", "sql": ".sql", "bash": ".sh", "sh": ".sh", "shell": ".sh", "yaml": ".yaml",
            "yml": ".yaml", "go": ".go", "rust": ".rs", "java": ".java", "c": ".c", "cpp": ".cpp", "csharp": ".cs",
            "ruby": ".rb", "php": ".php", "html": ".html", "xml": ".xml", "toml": ".toml", "csv": ".csv", "text": ".txt"}
ARTIFACT_COLS = "id, conversation_id, key, version, type, title, language, tool_call_id, created_at"


def artifact_key(v: Any) -> str:
    key = _KEY_RE.sub("-", str(v or "").strip().lower()).strip("-")[:64]
    return key or "artifact"


def artifact_filename(a: dict[str, Any]) -> str:
    ext = EXT.get(a["type"]) or CODE_EXT.get((a.get("language") or "").lower(), ".txt")
    return f"{a['key']}-v{a['version']}{ext}"


class ArtifactStore:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db

    async def publish(self, cid: str, args: dict[str, Any], tool_call_id: str | None = None) -> dict[str, Any]:
        """The `artifact` tool: store a new version of artifact `id` in this chat."""
        typ = str(args.get("type") or "").strip().lower()
        if typ not in ARTIFACT_TYPES:
            raise ValueError(f"type must be one of {', '.join(ARTIFACT_TYPES)}")
        content = args.get("content")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("content must be a non-empty string")
        if len(content) > ARTIFACT_MAX:
            raise ValueError(f"content is longer than {ARTIFACT_MAX} characters")
        if typ == "svg" and "<svg" not in content.lower():
            raise ValueError("an svg artifact must contain an <svg> element")
        key = artifact_key(args.get("id") or args.get("title"))
        title = str(args.get("title") or key).strip()[:200]
        language = str(args.get("language") or "").strip().lower()[:40]
        for _ in range(3):  # two calls in one turn may race for the next version number
            row = await self.db.fetchrow(
                f"""INSERT INTO artifacts (conversation_id, key, version, type, title, language, content, tool_call_id)
                    SELECT %s, %s, COALESCE(max(version), 0) + 1, %s, %s, %s, %s, %s
                    FROM artifacts WHERE conversation_id=%s AND key=%s
                    ON CONFLICT (conversation_id, key, version) DO NOTHING RETURNING {ARTIFACT_COLS}""",
                (cid, key, typ, title, language, content, tool_call_id, cid, key))
            if row:
                return row
        raise ValueError("could not store the artifact, try again")

    async def list(self, cid: str) -> list[dict[str, Any]]:
        return await self.db.fetch(f"SELECT {ARTIFACT_COLS} FROM artifacts WHERE conversation_id=%s ORDER BY id", (cid,))

    async def get(self, aid: int, cid: str | None = None) -> dict[str, Any]:
        row = await self.db.fetchrow(f"SELECT {ARTIFACT_COLS}, content FROM artifacts WHERE id=%s", (aid,))
        if not row or (cid is not None and row["conversation_id"] != cid):
            raise AppError("artifact.not_found", 404)
        return row

    async def versions(self, aid: int) -> list[dict[str, Any]]:
        a = await self.get(aid)
        return await self.db.fetch(
            "SELECT id, version, created_at FROM artifacts WHERE conversation_id=%s AND key=%s ORDER BY version",
            (a["conversation_id"], a["key"]))

    async def save_to_files(self, aid: int, folder: str = "artifacts") -> dict[str, Any]:
        """Store a version as a file in the chat's scope (its project, or the global files)."""
        from . import paths as P

        a = await self.get(aid)
        conv = await self.svc.conversations.get_meta(a["conversation_id"])
        try:
            folder = P.norm_folder(folder or "")
        except AppError:
            raise
        ctype = {"html": "text/html", "svg": "image/svg+xml", "markdown": "text/markdown"}.get(a["type"], "text/plain")
        return await self.svc.files.save_bytes(artifact_filename(a), ctype, a["content"].encode("utf-8"),
                                               conv.get("project_id"), folder, on_conflict="rename")

    async def copy_for_fork(self, conn: Any, src: str, dst: str, upto_message_id: int) -> None:
        """A branch keeps the artifacts its copied messages produced."""
        await conn.execute(
            """INSERT INTO artifacts (conversation_id, key, version, type, title, language, content, tool_call_id, created_at)
               SELECT %s, a.key, a.version, a.type, a.title, a.language, a.content, a.tool_call_id, a.created_at
               FROM artifacts a WHERE a.conversation_id=%s AND EXISTS (
                 SELECT 1 FROM messages m WHERE m.conversation_id=%s AND m.id <= %s AND m.role='tool'
                 AND m.tool_call_id = a.tool_call_id AND m.branch_id IS NULL)""",
            (dst, src, src, upto_message_id))


def render_artifact(a: dict[str, Any]) -> tuple[bytes, str]:
    """(body, content type) of an artifact for its sandboxed preview frame."""
    if a["type"] == "html":
        body = a["content"]
        if "<meta charset" not in body[:1024].lower():
            body = '<meta charset="utf-8">\n' + body
        return body.encode("utf-8"), "text/html; charset=utf-8"
    if a["type"] == "svg":
        return a["content"].encode("utf-8"), "image/svg+xml"
    if a["type"] == "mermaid":
        from html import escape

        page = ('<!doctype html><html><head><meta charset="utf-8"><style>body{margin:0;padding:16px;font-family:'
                'system-ui,sans-serif;background:#fff}pre.mermaid{margin:0}</style></head><body>'
                f'<pre class="mermaid">{escape(a["content"])}</pre>'
                '<script src="/static/vendor/mermaid.min.js"></script>'
                '<script>mermaid.initialize({startOnLoad:true,securityLevel:"strict"});</script></body></html>')
        return page.encode("utf-8"), "text/html; charset=utf-8"
    return a["content"].encode("utf-8"), "text/plain; charset=utf-8"


def artifact_csp(origin: str = "") -> str:
    """The preview runs in an opaque origin (sandbox without allow-same-origin) and may not talk to
    the network: no cookies, no API, no exfiltration. Only this app's bundled Mermaid may load."""
    script = "'unsafe-inline'" + (f" {origin}/static/vendor/" if origin else "") + " 'self'"
    return ("sandbox allow-scripts; default-src 'none'; script-src " + script + "; style-src 'unsafe-inline'; "
            "img-src data: blob:; font-src data:; media-src data: blob:; connect-src 'none'; form-action 'none'; "
            "base-uri 'none'; frame-ancestors 'self'")


# ----------------------------------------------------------------------------- images
IMAGE_MAX = 5 * 1024 * 1024
IMAGES_PER_MESSAGE = 8


def sniff_image(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


class ImageStore:
    def __init__(self, svc: "Services") -> None:
        self.db = svc.db

    async def save(self, name: str, data: bytes) -> dict[str, Any]:
        if not data:
            raise AppError("images.empty", 400)
        if len(data) > IMAGE_MAX:
            raise AppError("images.too_large", 413, mb=IMAGE_MAX // (1024 * 1024))
        mime = sniff_image(data)
        if not mime:
            raise AppError("images.unsupported", 415)
        # images pasted but never sent are dropped after a day
        await self.db.execute(
            """DELETE FROM images i WHERE i.created_at < now() - interval '1 day' AND NOT EXISTS (
                 SELECT 1 FROM messages m WHERE m.meta->'images' @> jsonb_build_array(jsonb_build_object('id', i.id)))""")
        iid = uuid.uuid4().hex
        name = (name or "image").replace("/", "_").replace("\\", "_")[:200]
        await self.db.execute("INSERT INTO images (id, mime, name, size, data) VALUES (%s,%s,%s,%s,%s)",
                              (iid, mime, name, len(data), data))
        return {"id": iid, "mime": mime, "name": name, "size": len(data)}

    async def get(self, iid: str) -> dict[str, Any]:
        row = await self.db.fetchrow("SELECT id, mime, name, size, data FROM images WHERE id=%s", (str(iid)[:64],))
        if not row:
            raise AppError("images.not_found", 404)
        return row

    async def refs(self, ids: Any) -> list[dict[str, Any]]:
        """Validate the ids a message refers to; returns what goes into the message's meta."""
        if ids is None:
            return []
        if not isinstance(ids, list) or len(ids) > IMAGES_PER_MESSAGE:
            raise AppError("images.too_many", 400, n=IMAGES_PER_MESSAGE)
        clean = [str(i)[:64] for i in ids if isinstance(i, str)]
        if not clean:
            return []
        rows = await self.db.fetch("SELECT id, mime, name, size FROM images WHERE id = ANY(%s)", (clean,))
        by = {r["id"]: r for r in rows}
        if len(by) != len(set(clean)):
            raise AppError("images.not_found", 404)
        return [dict(by[i]) for i in dict.fromkeys(clean)]

    async def data_urls(self, refs: list[dict[str, Any]]) -> list[str]:
        if not refs:
            return []
        rows = await self.db.fetch("SELECT id, mime, data FROM images WHERE id = ANY(%s)", ([r["id"] for r in refs],))
        by = {r["id"]: r for r in rows}
        out = []
        for r in refs:
            row = by.get(r["id"])
            if row:
                out.append(f"data:{row['mime']};base64," + base64.b64encode(bytes(row["data"])).decode())
        return out


# ----------------------------------------------------------------------------- agent profiles
PROFILE_COLS = "id, name, description, system_prompt, model, tools, mcp, tool_permissions, created_at, updated_at"


class ProfileStore:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db

    async def list(self) -> list[dict[str, Any]]:
        return await self.db.fetch(f"SELECT {PROFILE_COLS} FROM agent_profiles ORDER BY lower(name)")

    async def get(self, pid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(f"SELECT {PROFILE_COLS} FROM agent_profiles WHERE id=%s", (str(pid)[:64],))
        if not row:
            raise AppError("agents.not_found", 404)
        return row

    async def maybe(self, pid: str | None) -> dict[str, Any] | None:
        if not pid:
            return None
        try:
            return await self.get(pid)
        except AppError:
            return None

    def _clean(self, body: dict[str, Any], partial: bool) -> dict[str, Any]:
        from .permissions import clean_map
        from .tools import BUILTIN_MODES

        out: dict[str, Any] = {}
        if "name" in body or not partial:
            name = body.get("name")
            if not isinstance(name, str) or not name.strip() or len(name) > 100:
                raise AppError("agents.invalid_name", 400)
            out["name"] = name.strip()
        for key, cap in (("description", 500), ("system_prompt", 100_000), ("model", 400)):
            if key in body:
                v = body[key] if body[key] is not None else ""
                if not isinstance(v, str) or len(v) > cap:
                    raise AppError("request.invalid", 400)
                out[key] = v.strip() if key != "system_prompt" else v
        if "tools" in body:
            tools = body["tools"]
            if tools is not None:
                if not isinstance(tools, list) or not all(isinstance(t, str) and t in BUILTIN_MODES for t in tools):
                    raise AppError("agents.invalid_tools", 400)
                tools = list(dict.fromkeys(tools))
            out["tools"] = Jsonb(tools) if tools is not None else None
        if "mcp" in body:
            out["mcp"] = bool(body["mcp"])
        if "tool_permissions" in body:
            out["tool_permissions"] = Jsonb(clean_map(body["tool_permissions"], BUILTIN_MODES, allow_inherit=True))
        return out

    async def create(self, body: dict[str, Any]) -> dict[str, Any]:
        data = self._clean(body, partial=False)
        pid = uuid.uuid4().hex
        cols = ["id"] + list(data)
        await self.db.execute(
            f"INSERT INTO agent_profiles ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
            [pid, *data.values()])
        return await self.get(pid)

    async def update(self, pid: str, body: dict[str, Any]) -> dict[str, Any]:
        await self.get(pid)
        data = self._clean(body, partial=True)
        if data:
            sets = ", ".join(f"{k}=%s" for k in data)
            await self.db.execute(f"UPDATE agent_profiles SET {sets}, updated_at=now() WHERE id=%s", [*data.values(), pid])
        return await self.get(pid)

    async def delete(self, pid: str) -> None:
        await self.get(pid)
        await self.db.execute("DELETE FROM agent_profiles WHERE id=%s", (pid,))


def layer_permissions(lower: dict[str, Any] | None, upper: dict[str, Any] | None) -> dict[str, Any]:
    """Permission overrides of `upper` (an agent profile) over `lower` (the project's)."""
    lower, upper = lower or {}, upper or {}
    out = {"tools": {**(lower.get("tools") or {}), **(upper.get("tools") or {})},
           "mcp_servers": {**(lower.get("mcp_servers") or {}), **(upper.get("mcp_servers") or {})},
           "mcp_tools": {}}
    for src in (lower, upper):
        for sid, tools in (src.get("mcp_tools") or {}).items():
            out["mcp_tools"].setdefault(sid, {}).update(tools or {})
    return out


# ----------------------------------------------------------------------------- prompt templates
TEMPLATE_RESERVED = {"compact", "plan", "build", "new", "export", "model"}
_TPL_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def clean_templates(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > 100:
        raise ValueError
    out, seen = [], set()
    for t in value:
        if not isinstance(t, dict):
            raise ValueError
        name = str(t.get("name") or "").strip().lstrip("/").lower()
        body = t.get("body")
        desc = str(t.get("description") or "").strip()
        if not _TPL_NAME.match(name) or name in TEMPLATE_RESERVED or name in seen:
            raise ValueError
        if not isinstance(body, str) or not body.strip() or len(body) > 20_000 or len(desc) > 200:
            raise ValueError
        seen.add(name)
        out.append({"name": name, "description": desc, "body": body})
    return out


# ----------------------------------------------------------------------------- share links
def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


class ShareStore:
    """Read-only links to one conversation: /s/<id>.<signature>. The signature is an HMAC of the
    share id with the session secret, so a token cannot be guessed or forged; revoking (or the
    optional expiry) turns the link off."""

    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db
        self.secret = svc.cfg.session_secret

    def token(self, sid: str) -> str:
        sig = hmac.new(self.secret, b"share:" + sid.encode(), hashlib.sha256).digest()[:18]
        return f"{sid}.{_b64(sig)}"

    def _public(self, r: dict[str, Any]) -> dict[str, Any]:
        now = dt.datetime.now(dt.timezone.utc)
        active = r["revoked_at"] is None and (r["expires_at"] is None or r["expires_at"] > now)
        return {**r, "token": self.token(r["id"]), "url": "/s/" + self.token(r["id"]), "active": active}

    async def create(self, cid: str, expires_days: Any = None) -> dict[str, Any]:
        await self.svc.conversations.get_meta(cid)
        expires = None
        if expires_days not in (None, "", 0):
            try:
                days = int(expires_days)
            except (TypeError, ValueError) as exc:
                raise AppError("request.invalid", 400) from exc
            if not 1 <= days <= 365:
                raise AppError("request.invalid", 400)
            expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)
        sid = uuid.uuid4().hex[:16]
        row = await self.db.fetchrow(
            "INSERT INTO shares (id, conversation_id, expires_at) VALUES (%s,%s,%s) RETURNING *", (sid, cid, expires))
        return self._public(row)

    async def list(self, cid: str) -> list[dict[str, Any]]:
        rows = await self.db.fetch("SELECT * FROM shares WHERE conversation_id=%s ORDER BY created_at DESC", (cid,))
        return [self._public(r) for r in rows]

    async def revoke(self, sid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            "UPDATE shares SET revoked_at = COALESCE(revoked_at, now()) WHERE id=%s RETURNING *", (str(sid)[:64],))
        if not row:
            raise AppError("share.not_found", 404)
        return self._public(row)

    async def resolve(self, token: str) -> dict[str, Any]:
        """The share a public token names, if it is valid, not revoked and not expired."""
        token = str(token or "")[:200]
        sid, _, _sig = token.partition(".")
        if not sid or not hmac.compare_digest(self.token(sid), token):
            raise AppError("share.not_found", 404)
        row = await self.db.fetchrow(
            "SELECT * FROM shares WHERE id=%s AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > now())", (sid,))
        if not row:
            raise AppError("share.not_found", 404)
        return row

    async def view(self, token: str) -> dict[str, Any]:
        """What a share link shows: the chat's active path (your messages and the replies; no tool
        results, system prompt, files or settings) and the artifacts in it."""
        share = await self.resolve(token)
        conv = await self.svc.conversations.get_meta(share["conversation_id"])
        msgs = await self.db.fetch(
            """SELECT id, role, content, tool_calls, meta, created_at FROM messages
               WHERE conversation_id=%s AND branch_id IS NULL AND role IN ('user','assistant') ORDER BY id""", (conv["id"],))
        arts = await self.db.fetch(
            f"""SELECT {ARTIFACT_COLS}, content FROM artifacts a WHERE conversation_id=%s AND EXISTS (
                  SELECT 1 FROM messages m WHERE m.conversation_id=a.conversation_id AND m.branch_id IS NULL
                  AND m.role='tool' AND m.tool_call_id=a.tool_call_id) ORDER BY id""", (conv["id"],))
        out = []
        for m in msgs:
            meta = m["meta"] or {}
            calls = [{"id": tc.get("id"), "name": (tc.get("function") or {}).get("name")} for tc in (m["tool_calls"] or [])]
            if m["role"] == "assistant" and not (m["content"] or "").strip() and not any(c["name"] == "artifact" for c in calls):
                continue
            out.append({"id": m["id"], "role": m["role"], "content": m["content"], "created_at": m["created_at"],
                        "model": meta.get("model") if m["role"] == "assistant" else None,
                        "images": [{"id": i["id"], "name": i.get("name", "")} for i in meta.get("images") or []],
                        "artifacts": [c["id"] for c in calls if c["name"] == "artifact"]})
        return {"title": conv["title"], "shared_at": share["created_at"], "expires_at": share["expires_at"],
                "messages": out, "artifacts": arts}

    async def artifact(self, token: str, aid: int) -> dict[str, Any]:
        """An artifact a share link may show: produced by a message on the shared chat's active path."""
        share = await self.resolve(token)
        a = await self.svc.artifacts.get(aid, share["conversation_id"])
        if not await self.db.fetchval(
                "SELECT 1 FROM messages WHERE conversation_id=%s AND branch_id IS NULL AND role='tool' AND tool_call_id=%s LIMIT 1",
                (share["conversation_id"], a["tool_call_id"])):
            raise AppError("artifact.not_found", 404)
        return a

    async def image_allowed(self, token: str, iid: str) -> bool:
        share = await self.resolve(token)
        return bool(await self.db.fetchval(
            """SELECT 1 FROM messages WHERE conversation_id=%s AND branch_id IS NULL
               AND meta->'images' @> jsonb_build_array(jsonb_build_object('id', %s::text)) LIMIT 1""",
            (share["conversation_id"], iid)))
