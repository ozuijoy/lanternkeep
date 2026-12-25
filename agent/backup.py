"""JSON export / merge-import of all user data. Secrets are never exported in decrypted form
(they are omitted entirely; re-enter API keys after importing on another instance)."""
from __future__ import annotations

import base64
import datetime as dt
from typing import Any

from psycopg.types.json import Jsonb

from . import paths as P
from .db import Database
from .errors import AppError
from .permissions import TASK_POLICIES, UNATTENDED, clean_map
from .scheduler import clean_schedule, next_run, tzinfo
from .settings_store import DEFAULTS
from .chat import remap_summaries
from .extras import ARTIFACT_TYPES, IMAGE_MAX, artifact_key, sniff_image
from .tools import BUILTIN_MODES

FORMAT = "lanternkeep-backup"
VERSION = 6  # 2: skills, projects, project_skills, model_tags, project_id on chats/files
# 3: project tool permissions + unattended policy, conversation todos, scheduled tasks
# 4: folders (files.path and the folders table, empty folders included), task approval_policy
# 5: conversation mode (build/plan), branch flag; messages are each chat's active path (archived reply
#    versions and per-turn undo snapshots stay on the instance); compaction summaries keep their place
# 6: agent profiles (+ conversations.profile_id), artifacts, images (base64) referenced by messages;
#    share links are not exported (they belong to the instance that signed them)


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
                "SELECT id, name, instructions, model, use_global_files, skill_mode, tool_permissions, unattended_approval, "
                "created_at, updated_at FROM projects"
            )
        ],
        "project_skills": await db.fetch("SELECT project_id, skill_id FROM project_skills"),
        "model_tags": await db.fetch("SELECT provider_id, model, tags FROM model_tags"),
        "agent_profiles": [
            _row(r) for r in await db.fetch(
                "SELECT id, name, description, system_prompt, model, tools, mcp, tool_permissions, created_at, updated_at "
                "FROM agent_profiles ORDER BY name")
        ],
        "conversations": [
            _row(r) for r in await db.fetch(
                "SELECT id, title, system_prompt, model, project_id, todos, mode, is_branch, branched_from, profile_id, "
                "created_at, updated_at FROM conversations"
            )
        ],
        "artifacts": [
            _row(r) for r in await db.fetch(
                "SELECT conversation_id, key, version, type, title, language, content, tool_call_id, created_at "
                "FROM artifacts ORDER BY id")
        ],
        "images": [
            _row(r) for r in await db.fetch(
                """SELECT i.id, i.mime, i.name, i.size, encode(i.data, 'base64') AS data_b64, i.created_at FROM images i
                   WHERE EXISTS (SELECT 1 FROM messages m WHERE m.branch_id IS NULL
                                 AND m.meta->'images' @> jsonb_build_array(jsonb_build_object('id', i.id)))""")
        ],
        "messages": [
            _row(r) for r in await db.fetch(
                "SELECT id, conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at FROM messages "
                "WHERE branch_id IS NULL ORDER BY id"
            )
        ],
        "memories": [_row(r) for r in await db.fetch("SELECT id, content, source_conversation_id, created_at FROM memories ORDER BY id")],
        "files": [
            _row(r) for r in await db.fetch(
                "SELECT id, filename, path, content_type, size, s3_key, status, error, char_count, project_id, created_at, "
                "updated_at FROM files ORDER BY path, filename"
            )
        ],
        "folders": [_row(r) for r in await db.fetch("SELECT project_id, path, created_at FROM folders ORDER BY path")],
        "chunks": [
            _row(r) for r in await db.fetch(f"SELECT file_id, ord, content{emb} FROM chunks ORDER BY file_id, ord")
        ],
        "conversation_files": await db.fetch("SELECT conversation_id, file_id FROM conversation_files"),
        "scheduled_tasks": [
            _row(r) for r in await db.fetch(
                "SELECT id, project_id, name, prompt, schedule, timezone, enabled, model, conversation_id, approval_policy, created_at "
                "FROM scheduled_tasks"
            )
        ],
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
                    if key == "tool_permissions":
                        try:
                            value = clean_map(value, BUILTIN_MODES, allow_inherit=True)
                        except AppError:
                            continue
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
                    try:
                        tperm = clean_map(pr.get("tool_permissions") or {}, BUILTIN_MODES, allow_inherit=True)
                    except AppError:
                        tperm = {}
                    unatt = pr.get("unattended_approval") if pr.get("unattended_approval") in UNATTENDED else "allow"
                    cur = await conn.execute(
                        """INSERT INTO projects (id, name, instructions, model, use_global_files, skill_mode,
                                                tool_permissions, unattended_approval, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now()),COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (pr["id"], str(pr["name"])[:100], pr.get("instructions") or "", pr.get("model") or "",
                         bool(pr.get("use_global_files", True)), mode, Jsonb(tperm), unatt,
                         pr.get("created_at"), pr.get("updated_at")),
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
                for a in data.get("agent_profiles") or []:  # v6
                    tools = a.get("tools")
                    if tools is not None and not (isinstance(tools, list) and all(t in BUILTIN_MODES for t in tools)):
                        tools = None
                    try:
                        perms = clean_map(a.get("tool_permissions") or {}, BUILTIN_MODES, allow_inherit=True)
                    except AppError:
                        perms = {}
                    cur = await conn.execute(
                        """INSERT INTO agent_profiles (id, name, description, system_prompt, model, tools, mcp, tool_permissions)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (a["id"], str(a.get("name") or "Agent")[:100], str(a.get("description") or "")[:500],
                         a.get("system_prompt") or "", a.get("model") or "", Jsonb(tools) if tools is not None else None,
                         bool(a.get("mcp", True)), Jsonb(perms)))
                    bump("agent_profiles", cur.rowcount)
                new_convs: set[str] = set()
                for c in data.get("conversations") or []:
                    title = str(c.get("title", ""))
                    is_branch = bool(c.get("is_branch"))
                    if title.startswith("\u2442 "):  # v4 marked branches with a title prefix
                        title, is_branch = title[2:], True
                    cur = await conn.execute(
                        """INSERT INTO conversations (id, title, system_prompt, model, project_id, todos, mode, is_branch,
                                                     branched_from, profile_id, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,(SELECT id FROM projects WHERE id=%s),%s,%s,%s,%s,
                                   (SELECT id FROM agent_profiles WHERE id=%s),
                                   COALESCE(%s::timestamptz, now()),COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (c["id"], title, c.get("system_prompt", ""), c.get("model", ""), c.get("project_id"),
                         Jsonb(c.get("todos") if isinstance(c.get("todos"), list) else []),
                         c.get("mode") if c.get("mode") in ("build", "plan") else "build", is_branch, c.get("branched_from"),
                         c.get("profile_id"), c.get("created_at"), c.get("updated_at")),
                    )
                    if cur.rowcount:
                        new_convs.add(c["id"])
                    bump("conversations", cur.rowcount)
                idmaps: dict[str, dict[int, int]] = {}
                # Messages are imported only for conversations created by this import, so merging
                # the same backup twice never duplicates a conversation's messages.
                for m in data.get("messages") or []:
                    if m.get("conversation_id") not in new_convs:
                        continue
                    status = m.get("status") or "done"
                    if status == "streaming":
                        status = "interrupted"
                    meta = {k: v for k, v in (m.get("meta") or {}).items() if k != "vno"}
                    cur = await conn.execute(
                        """INSERT INTO messages (conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now())) RETURNING id""",
                        (m["conversation_id"], m["role"], m.get("content") or "",
                         Jsonb(m["tool_calls"]) if m.get("tool_calls") else None,
                         m.get("tool_call_id"), m.get("name"), status, Jsonb(meta), m.get("created_at")),
                    )
                    if isinstance(m.get("id"), int):
                        idmaps.setdefault(m["conversation_id"], {})[m["id"]] = (await cur.fetchone())["id"]
                    bump("messages", 1)
                for conv_id, idmap in idmaps.items():  # summaries point at the imported messages
                    await remap_summaries(conn, conv_id, idmap)
                for a in data.get("artifacts") or []:  # v6, for the conversations this import created
                    if a.get("conversation_id") not in new_convs or a.get("type") not in ARTIFACT_TYPES:
                        continue
                    cur = await conn.execute(
                        """INSERT INTO artifacts (conversation_id, key, version, type, title, language, content, tool_call_id, created_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now())) ON CONFLICT DO NOTHING""",
                        (a["conversation_id"], artifact_key(a.get("key")), int(a.get("version") or 1), a["type"],
                         str(a.get("title") or "")[:200], str(a.get("language") or "")[:40], str(a.get("content") or ""),
                         a.get("tool_call_id"), a.get("created_at")))
                    bump("artifacts", cur.rowcount)
                for im in data.get("images") or []:  # v6
                    try:
                        raw = base64.b64decode(im.get("data_b64") or "", validate=False)
                    except (ValueError, TypeError):
                        continue
                    mime = sniff_image(raw)
                    if not mime or len(raw) > IMAGE_MAX:
                        continue
                    cur = await conn.execute(
                        "INSERT INTO images (id, mime, name, size, data) VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                        (str(im["id"])[:64], mime, str(im.get("name") or "")[:200], len(raw), raw))
                    bump("images", cur.rowcount)
                existing_mem = {r["content"] for r in await (await conn.execute("SELECT content FROM memories")).fetchall()}
                for mem in data.get("memories") or []:
                    if mem.get("content") and mem["content"] not in existing_mem:
                        await conn.execute(
                            "INSERT INTO memories (content, source_conversation_id) VALUES (%s,%s)",
                            (mem["content"], mem.get("source_conversation_id")),
                        )
                        existing_mem.add(mem["content"])
                        bump("memories", 1)
                for d in data.get("folders") or []:  # v4; folders of older backups are implied by file paths
                    try:
                        path = P.norm_folder(d.get("path"))
                    except AppError:
                        continue
                    for anc in P.ancestors(path):
                        cur = await conn.execute(
                            "INSERT INTO folders (project_id, path) VALUES ((SELECT id FROM projects WHERE id=%s), %s) "
                            "ON CONFLICT DO NOTHING", (d.get("project_id"), anc))
                        bump("folders", cur.rowcount)
                new_files: set[str] = set()
                for f in data.get("files") or []:
                    if (await (await conn.execute("SELECT 1 FROM files WHERE id=%s", (f["id"],))).fetchone()):
                        continue  # already here (merging the same backup twice)
                    try:
                        folder = P.norm_folder(f.get("path") or "")  # v1-v3: no path -> the root
                    except AppError:
                        folder = ""
                    pid = (await (await conn.execute("SELECT id FROM projects WHERE id=%s", (f.get("project_id"),))).fetchone()
                           or {}).get("id") if f.get("project_id") else None
                    name = str(f["filename"])[:255] or "file"
                    cand, n = name, 2
                    while True:  # a different file already has this path here: keep both
                        taken = await (await conn.execute(
                            """SELECT EXISTS (SELECT 1 FROM files WHERE COALESCE(project_id,'')=%s AND path=%s AND filename=%s)
                                   OR EXISTS (SELECT 1 FROM folders WHERE COALESCE(project_id,'')=%s AND path=%s) AS t""",
                            (pid or "", folder, cand, pid or "", P.join(folder, cand)))).fetchone()
                        if not taken["t"]:
                            break
                        cand = P.variant(name, n)
                        n += 1
                    for anc in P.ancestors(folder):
                        cur = await conn.execute(
                            "INSERT INTO folders (project_id, path) VALUES (%s, %s) ON CONFLICT DO NOTHING", (pid, anc))
                        bump("folders", cur.rowcount)
                    cur = await conn.execute(
                        """INSERT INTO files (id, filename, path, content_type, size, s3_key, status, error, char_count,
                                              project_id, created_at, updated_at)
                           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamptz, now()),
                                   COALESCE(%s::timestamptz, %s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (f["id"], cand, folder, f.get("content_type") or "application/octet-stream", int(f.get("size") or 0),
                         f["s3_key"], f.get("status") or "ready", f.get("error"), int(f.get("char_count") or 0),
                         pid, f.get("created_at"), f.get("updated_at"), f.get("created_at")),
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
                now = dt.datetime.now(dt.timezone.utc)
                for t in data.get("scheduled_tasks") or []:
                    try:
                        sched = clean_schedule(t.get("schedule"))
                        tzinfo(t.get("timezone") or "UTC")
                    except AppError:
                        continue
                    enabled = bool(t.get("enabled", True))
                    nxt = next_run(sched, t.get("timezone") or "UTC", now) if enabled else None
                    cur = await conn.execute(
                        """INSERT INTO scheduled_tasks (id, project_id, name, prompt, schedule, timezone, enabled, model,
                                                       conversation_id, next_run_at, approval_policy, created_at)
                           VALUES (%s,(SELECT id FROM projects WHERE id=%s),%s,%s,%s,%s,%s,%s,
                                   (SELECT id FROM conversations WHERE id=%s),%s,%s,COALESCE(%s::timestamptz, now()))
                           ON CONFLICT DO NOTHING""",
                        (t["id"], t.get("project_id"), str(t["name"])[:100], str(t["prompt"]), Jsonb(sched),
                         t.get("timezone") or "UTC", enabled, t.get("model") or "", t.get("conversation_id"), nxt,
                         t.get("approval_policy") if t.get("approval_policy") in TASK_POLICIES else "inherit",
                         t.get("created_at")),
                    )
                    bump("scheduled_tasks", cur.rowcount)
    except (KeyError, TypeError, ValueError) as exc:
        raise AppError("backup.invalid_format", 400) from exc
    return counts
