"""JSON export / merge-import of all user data. Secrets are never exported in decrypted form
(they are omitted entirely; re-enter API keys after importing on another instance)."""
from __future__ import annotations

import datetime as dt
from typing import Any

from psycopg.types.json import Jsonb

from .db import Database
from .errors import AppError
from .settings_store import DEFAULTS

FORMAT = "lanternkeep-backup"
VERSION = 2  # 2: skills, projects, project_skills, model_tags, project_id on chats/files


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


def _row(r: dict[str, Any]) -> dict[str, Any]:
    return {k: _iso(v) for k, v in r.items()}


async def export_all(db: Database, include_embeddings: bool = False) -> dict[str, Any]:
    emb = ", embedding, embedding_model" if include_embeddings else ""
    return {
        "format": FORMAT,
        "version": VERSION,
        "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "settings": {
            r["key"]: r["value"]
            for r in await db.fetch("SELECT key, value FROM settings")
            if r["key"] in DEFAULTS
        },
        "providers": [_row(r) for r in await db.fetch("SELECT id, name, base_url, models, created_at FROM providers")],
        "mcp_servers": [
            _row(r) for r in await db.fetch("SELECT id, name, url, transport, enabled, tools, created_at FROM mcp_servers")
        ],
        "skills": [
            _row(r) for r in await db.fetch(
                "SELECT id, name, description, body, meta, enabled, builtin, created_at FROM skills ORDER BY builtin DESC, name"
            )
        ],
        "projects": [
            _row(r) for r in await db.fetch(
                "SELECT id, name, instructions, model, use_global_files, skill_mode, created_at, updated_at FROM projects"
            )
        ],
        "project_skills": await db.fetch("SELECT project_id, skill_id FROM project_skills"),
        "model_tags": await db.fetch("SELECT provider_id, model, tags FROM model_tags"),
        "conversations": [
            _row(r) for r in await db.fetch(
                "SELECT id, title, system_prompt, model, project_id, created_at, updated_at FROM conversations"
            )
        ],
        "messages": [
            _row(r) for r in await db.fetch(
                "SELECT id, conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at FROM messages ORDER BY id"
            )
        ],
        "memories": [_row(r) for r in await db.fetch("SELECT id, content, source_conversation_id, created_at FROM memories ORDER BY id")],
        "files": [
            _row(r) for r in await db.fetch(
                "SELECT id, filename, content_type, size, s3_key, status, error, char_count, project_id, created_at FROM files"
            )
        ],
        "chunks": [
            _row(r) for r in await db.fetch(f"SELECT file_id, ord, content{emb} FROM chunks ORDER BY file_id, ord")
        ],
        "conversation_files": await db.fetch("SELECT conversation_id, file_id FROM conversation_files"),
    }


async def import_merge(db: Database, data: dict[str, Any]) -> dict[str, int]:
    """Insert records that do not exist yet; never overwrite or delete existing data."""
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise AppError("backup.invalid_format", 400)
    if int(data.get("version", 0)) > VERSION:
        raise AppError("backup.unsupported_version", 400)
    counts: dict[str, int] = {}

    def bump(k: str, n: int) -> None:
        counts[k] = counts.get(k, 0) + max(n, 0)

    try:
        async with db.connection() as conn:
            async with conn.transaction():
                for key, value in (data.get("settings") or {}).items():
                    if key in DEFAULTS:
                        cur = await conn.execute(
                            "INSERT INTO settings (key, value) VALUES (%s,%s) ON CONFLICT DO NOTHING", (key, Jsonb(value))
                        )
                        bump("settings", cur.rowcount)
                for p in data.get("providers") or []:
                    cur = await conn.execute(
                        "INSERT INTO providers (id, name, base_url, models) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (p["id"], p["name"], p["base_url"], Jsonb(p.get("models") or [])),
                    )
                    bump("providers", cur.rowcount)
                for s in data.get("mcp_servers") or []:
                    cur = await conn.execute(
                        """INSERT INTO mcp_servers (id, name, url, transport, enabled, tools) VALUES (%s,%s,%s,%s,%s,%s)
                           ON CONFLICT DO NOTHING""",
                        (s["id"], s["name"], s["url"], s.get("transport", "http"), bool(s.get("enabled", True)), Jsonb(s.get("tools") or [])),
                    )
                    bump("mcp_servers", cur.rowcount)
                for pr in data.get("projects") or []:
                    mode = pr.get("skill_mode") if pr.get("skill_mode") in ("inherit", "custom") else "inherit"
                    cur = await conn.execute(
                        """INSERT INTO projects (id, name, instructions, model, use_global_files, skill_mode, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now()),COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (pr["id"], str(pr["name"])[:100], pr.get("instructions") or "", pr.get("model") or "",
                         bool(pr.get("use_global_files", True)), mode, pr.get("created_at"), pr.get("updated_at")),
                    )
                    bump("projects", cur.rowcount)
                for sk in data.get("skills") or []:
                    if sk.get("builtin"):
                        continue  # shipped with the app; never imported
                    cur = await conn.execute(
                        """INSERT INTO skills (id, name, description, body, meta, enabled, created_at)
                           VALUES (%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now())) ON CONFLICT DO NOTHING""",
                        (sk["id"], sk["name"], sk.get("description") or "", sk.get("body") or "", Jsonb(sk.get("meta") or {}),
                         bool(sk.get("enabled", True)), sk.get("created_at")),
                    )
                    bump("skills", cur.rowcount)
                for ps in data.get("project_skills") or []:
                    cur = await conn.execute(
                        """INSERT INTO project_skills (project_id, skill_id)
                           SELECT %s, %s WHERE EXISTS (SELECT 1 FROM projects WHERE id=%s)
                             AND EXISTS (SELECT 1 FROM skills WHERE id=%s) ON CONFLICT DO NOTHING""",
                        (ps["project_id"], ps["skill_id"], ps["project_id"], ps["skill_id"]),
                    )
                    bump("project_skills", cur.rowcount)
                for mt in data.get("model_tags") or []:
                    tags = [t for t in (mt.get("tags") or []) if t in ("chat", "embedding", "rerank")]
                    cur = await conn.execute(
                        "INSERT INTO model_tags (provider_id, model, tags) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
                        (mt["provider_id"], mt["model"], Jsonb(tags)),
                    )
                    bump("model_tags", cur.rowcount)
                new_convs: set[str] = set()
                for c in data.get("conversations") or []:
                    cur = await conn.execute(
                        """INSERT INTO conversations (id, title, system_prompt, model, project_id, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,(SELECT id FROM projects WHERE id=%s),
                                   COALESCE(%s::timestamptz, now()),COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (c["id"], c.get("title", ""), c.get("system_prompt", ""), c.get("model", ""), c.get("project_id"),
                         c.get("created_at"), c.get("updated_at")),
                    )
                    if cur.rowcount:
                        new_convs.add(c["id"])
                    bump("conversations", cur.rowcount)
                # Messages are imported only for conversations created by this import, so merging
                # the same backup twice never duplicates a conversation's messages.
                for m in data.get("messages") or []:
                    if m.get("conversation_id") not in new_convs:
                        continue
                    status = m.get("status") or "done"
                    if status == "streaming":
                        status = "interrupted"
                    await conn.execute(
                        """INSERT INTO messages (conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now()))""",
                        (m["conversation_id"], m["role"], m.get("content") or "",
                         Jsonb(m["tool_calls"]) if m.get("tool_calls") else None,
                         m.get("tool_call_id"), m.get("name"), status, Jsonb(m.get("meta") or {}), m.get("created_at")),
                    )
                    bump("messages", 1)
                existing_mem = {r["content"] for r in await (await conn.execute("SELECT content FROM memories")).fetchall()}
                for mem in data.get("memories") or []:
                    if mem.get("content") and mem["content"] not in existing_mem:
                        await conn.execute(
                            "INSERT INTO memories (content, source_conversation_id) VALUES (%s,%s)",
                            (mem["content"], mem.get("source_conversation_id")),
                        )
                        existing_mem.add(mem["content"])
                        bump("memories", 1)
                new_files: set[str] = set()
                for f in data.get("files") or []:
                    cur = await conn.execute(
                        """INSERT INTO files (id, filename, content_type, size, s3_key, status, error, char_count, project_id, created_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,(SELECT id FROM projects WHERE id=%s),COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (f["id"], f["filename"], f.get("content_type") or "application/octet-stream", int(f.get("size") or 0),
                         f["s3_key"], f.get("status") or "ready", f.get("error"), int(f.get("char_count") or 0),
                         f.get("project_id"), f.get("created_at")),
                    )
                    if cur.rowcount:
                        new_files.add(f["id"])
                    bump("files", cur.rowcount)
                for ch in data.get("chunks") or []:
                    if ch.get("file_id") not in new_files:
                        continue
                    emb = ch.get("embedding")
                    await conn.execute(
                        "INSERT INTO chunks (file_id, ord, content, embedding, embedding_model) VALUES (%s,%s,%s,%s::real[],%s)",
                        (ch["file_id"], int(ch["ord"]), ch["content"], emb, ch.get("embedding_model") if emb else None),
                    )
                    bump("chunks", 1)
                for cf in data.get("conversation_files") or []:
                    cur = await conn.execute(
                        """INSERT INTO conversation_files (conversation_id, file_id)
                           SELECT %s, %s WHERE EXISTS (SELECT 1 FROM conversations WHERE id=%s)
                             AND EXISTS (SELECT 1 FROM files WHERE id=%s) ON CONFLICT DO NOTHING""",
                        (cf["conversation_id"], cf["file_id"], cf["conversation_id"], cf["file_id"]),
                    )
                    bump("conversation_files", cur.rowcount)
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError("backup.invalid_format", 400) from exc
    return counts
