"""Conversations and the server-side generation engine (agent loop with tools).

A generation runs as a background asyncio task that persists everything to the DB, so the
browser can disconnect and reattach. Streaming deltas carry `pos` (UTF-16 offset of the
message before the delta) so a client attaching mid-stream can merge a snapshot with live
deltas without duplicating text.

Tool calls that need approval (MCP) end the task with status `waiting_approval`; the state
lives in `tool_approvals`, so it survives reloads and restarts. Deciding the last pending
approval resumes the loop in a new task.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from . import llm, tokens
from .errors import AppError
from .tools import (
    DISABLED_RESULT, FILE_CHANGING, PLAN_TOOLS, SAFE_METHODS, ToolBox, approval_reason, build_toolbox, is_mcp,
    parse_args, run_auto_tool, run_mcp_tool,
)

if TYPE_CHECKING:
    from .services import Services

log = logging.getLogger("agent.chat")

HISTORY_CHAR_BUDGET = 200_000
FLUSH_EVERY = 0.75
DENIED_RESULT = json.dumps({"error": "denied", "message": "The user denied this tool call."})
CANCELLED_RESULT = json.dumps({"error": "cancelled", "message": "This tool call was cancelled."})
AUTO_DENIED_RESULT = json.dumps({
    "error": "denied", "message": "This tool call needs the user's approval, but this is an unattended (scheduled) "
    "run, so it was denied automatically. Continue without it, or explain what needs approval.",
})
PAUSE_KINDS = ("mcp", "tool")  # approvals that pause the loop until decided
TODO_STATUSES = ("pending", "in_progress", "done")
PROPOSED_RESULT = "Proposal recorded. It is shown to the user, who must confirm it in the UI; it is not saved yet."
PLAN_BLOCKED_RESULT = json.dumps({
    "error": "blocked_in_plan_mode",
    "message": "This chat is in Plan mode: only read-only tools may run. Describe the change as a plan instead; "
    "the user can switch to Build mode to carry it out.",
})
MAX_PARALLEL_TOOLS = 4
MODES = ("build", "plan")
SUMMARY_SYSTEM = (
    "You compress conversations. Summarize the conversation below so that an assistant can continue it "
    "without the original messages: the user's goals and preferences, decisions made, important facts and "
    "numbers, file paths and names, tool results that matter, and open questions or next steps. Be concise "
    "but complete; use bullet points; write in the language the user wrote in. Output only the summary.")
SUMMARY_TOOL_CHARS = 1200

MSG_COLS = "id, conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at"
ACTIVE = ("running", "waiting_approval")
ON_PATH = "branch_id IS NULL"  # messages on the conversation's active path (not an archived version)


def u16len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


@dataclass
class Live:
    gen_id: str
    conversation_id: str
    task: asyncio.Task[Any] | None = None
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    # streamed text per message, kept as a list of pieces (string += in a dict is quadratic)
    parts: dict[int, list[str]] = field(default_factory=dict)
    partial_len: dict[int, int] = field(default_factory=dict)
    unattended: bool = False
    task_id: str | None = None
    policy: str = "deny"
    reasoning: dict[int, list[str]] = field(default_factory=dict)
    reasoning_len: dict[int, int] = field(default_factory=dict)

    def reasoning_text(self, msg_id: int) -> str:
        pieces = self.reasoning.get(msg_id) or []
        return "".join(pieces)

    def text(self, msg_id: int) -> str:
        pieces = self.parts.get(msg_id)
        if not pieces:
            return ""
        if len(pieces) > 1:
            pieces[:] = ["".join(pieces)]
        return pieces[0]

    @property
    def partial(self) -> dict[int, str]:
        return {k: self.text(k) for k in self.parts}

    def publish(self, ev: dict[str, Any]) -> None:
        for q in list(self.subscribers):
            q.put_nowait(ev)


def usage_totals(msgs: list[dict[str, Any]]) -> dict[str, Any]:
    """Token and cost totals of a conversation's replies (and summaries). `estimated` is true when
    any reply's usage was estimated because the provider reported none."""
    t: dict[str, Any] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "cost": None,
                         "estimated": False, "replies": 0}
    for m in msgs:
        meta = m.get("meta") or {}
        u = meta.get("usage")
        if m["role"] not in ("assistant", "summary") or not isinstance(u, dict):
            continue
        t["replies"] += 1
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            t[k] += int(u.get(k) or 0)
        if meta.get("usage_estimated"):
            t["estimated"] = True
        if isinstance(meta.get("cost"), (int, float)):
            t["cost"] = round((t["cost"] or 0) + meta["cost"], 8)
    return t


async def remap_summaries(conn: Any, cid: str, idmap: dict[int, int]) -> None:
    """After a conversation's messages were copied with new ids (branch, import): point each summary's
    covers_until at the copied message."""
    rows = await (await conn.execute(
        "SELECT id, meta FROM messages WHERE conversation_id=%s AND role='summary'", (cid,))).fetchall()
    for r in rows:
        old = (r["meta"] or {}).get("covers_until")
        if isinstance(old, int) and old in idmap:
            await conn.execute("UPDATE messages SET meta = meta || %s WHERE id=%s",
                               (Jsonb({"covers_until": idmap[old]}), r["id"]))


class ConversationStore:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db

    async def list(self, q: str = "", limit: int = 500, project_id: str | None = None) -> list[dict[str, Any]]:
        q = (q or "").strip()
        conds: list[str] = []
        params: list[Any] = []
        if q:
            conds.append("c.title ILIKE %s")
            params.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if project_id == "none":
            conds.append("c.project_id IS NULL")
        elif project_id:
            conds.append("c.project_id = %s")
            params.append(project_id)
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        params.append(limit)
        return await self.db.fetch(
            f"""SELECT c.id, c.title, c.model, c.project_id, c.mode, c.is_branch, c.created_at, c.updated_at,
                       (SELECT g.status FROM generations g WHERE g.conversation_id=c.id AND g.status IN ('running','waiting_approval')
                        ORDER BY g.created_at DESC LIMIT 1) AS active_status,
                       EXISTS (SELECT 1 FROM scheduled_tasks t WHERE t.conversation_id=c.id) AS is_task
                FROM conversations c {where} ORDER BY c.updated_at DESC LIMIT %s""",
            params,
        )

    async def create(self, title: str = "", system_prompt: str = "", model: str = "", project_id: str | None = None,
                     mode: str = "build", profile_id: str | None = None) -> dict[str, Any]:
        cid = uuid.uuid4().hex
        project_id = project_id or None
        if project_id:
            await self.svc.projects.get(project_id)
        profile_id = profile_id or None
        if profile_id:
            await self.svc.profiles.get(profile_id)
        if mode not in MODES:
            raise AppError("request.invalid", 400)
        await self.db.execute(
            "INSERT INTO conversations (id, title, system_prompt, model, project_id, mode, profile_id) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (cid, (title or "")[:200], system_prompt or "", model or "", project_id, mode, profile_id),
        )
        return await self.get_meta(cid)

    async def get_meta(self, cid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            "SELECT id, title, system_prompt, model, project_id, todos, mode, is_branch, branched_from, profile_id, created_at, "
            "updated_at FROM conversations WHERE id=%s",
            (cid,),
        )
        if not row:
            raise AppError("chat.not_found", 404)
        return row

    async def get_full(self, cid: str) -> dict[str, Any]:
        conv = await self.get_meta(cid)
        msgs = await self.db.fetch(f"SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s AND {ON_PATH} ORDER BY id", (cid,))
        gen = await self.db.fetchrow(
            "SELECT id, status, rounds, error FROM generations WHERE conversation_id=%s ORDER BY created_at DESC LIMIT 1",
            (cid,),
        )
        live = self.svc.engine.live.get(gen["id"]) if gen else None
        if live:
            for m in msgs:
                if m["id"] in live.parts:
                    m["content"] = live.text(m["id"])
                if m["id"] in live.reasoning:
                    m["meta"] = {**(m["meta"] or {}), "reasoning": live.reasoning_text(m["id"])}
        approvals = await self.db.fetch(
            "SELECT * FROM tool_approvals WHERE conversation_id=%s ORDER BY created_at", (cid,)
        )
        conv["messages"] = msgs
        conv["generation"] = gen
        conv["approvals"] = approvals
        conv["files"] = await self.svc.files.attached(cid)
        conv["versions"] = await self.versions(cid)
        conv["changes"] = await self.svc.changes.summary(cid)
        conv["usage"] = usage_totals(msgs)
        conv["artifacts"] = await self.svc.artifacts.list(cid)
        return conv

    async def versions(self, cid: str) -> dict[str, dict[str, int]]:
        """{anchor user message id: {"n": number of versions, "i": 1-based position of the shown one}}
        for user messages on the active path that have earlier (archived) versions."""
        rows = await self.db.fetch(
            f"""SELECT b.anchor_id, b.vno, COALESCE((m.meta->>'vno')::int, 1) AS cur
                FROM branches b JOIN messages m ON m.id = b.anchor_id AND m.{ON_PATH}
                WHERE b.conversation_id=%s""", (cid,))
        by: dict[int, set[int]] = {}
        cur: dict[int, int] = {}
        for r in rows:
            by.setdefault(r["anchor_id"], set()).add(r["vno"])
            cur[r["anchor_id"]] = r["cur"]
        out = {}
        for anchor, vnos in by.items():
            allv = sorted(vnos | {cur[anchor]})
            out[str(anchor)] = {"n": len(allv), "i": allv.index(cur[anchor]) + 1}
        return out

    async def _vnos(self, cid: str, anchor: int) -> list[int]:
        """Every version number of the answer to `anchor`: the archived ones and the shown one."""
        rows = await self.db.fetch("SELECT vno FROM branches WHERE conversation_id=%s AND anchor_id=%s", (cid, anchor))
        cur = await self.db.fetchval("SELECT COALESCE((meta->>'vno')::int, 1) FROM messages WHERE id=%s", (anchor,))
        return sorted({r["vno"] for r in rows} | {cur or 1})

    async def search_messages(self, q: str, limit: int = 30) -> list[dict[str, Any]]:
        """Messages (user and assistant, on each chat's active path) whose text contains every word of q.
        ILIKE on a trigram index when pg_trgm is installed (works for CJK); a sequential scan otherwise."""
        from .files import _like_pattern

        terms = [t for t in (q or "").split() if t][:6]
        if not terms or len(q) > 200:
            return []
        conds = " AND ".join(["m.content ILIKE %s"] * len(terms))
        rows = await self.db.fetch(
            f"""SELECT m.id AS message_id, m.role, m.content, m.created_at, c.id AS conversation_id, c.title, c.project_id
                FROM messages m JOIN conversations c ON c.id = m.conversation_id
                WHERE m.role IN ('user','assistant') AND m.{ON_PATH} AND {conds}
                ORDER BY m.created_at DESC LIMIT %s""",
            [*[_like_pattern(t) for t in terms], max(1, min(limit, 100))])
        out = []
        for r in rows:
            text = r.pop("content") or ""
            low = text.lower()
            pos = max(0, low.find(terms[0].lower()))
            start = max(0, pos - 60)
            r["snippet"] = ("\u2026" if start else "") + text[start:start + 200] + ("\u2026" if start + 200 < len(text) else "")
            out.append(r)
        return out

    async def set_todos(self, cid: str, items: Any) -> dict[str, Any]:
        if not isinstance(items, list) or len(items) > 50:
            raise ValueError("items must be a list of at most 50 tasks")
        clean = []
        for it in items:
            if not isinstance(it, dict) or not isinstance(it.get("content"), str) or not it["content"].strip():
                raise ValueError("each item needs a non-empty content string")
            status = it.get("status") if it.get("status") in TODO_STATUSES else "pending"
            clean.append({"content": it["content"].strip()[:500], "status": status})
        await self.db.execute("UPDATE conversations SET todos=%s WHERE id=%s", (Jsonb(clean), cid))
        return {"ok": True, "items": clean}

    async def update(self, cid: str, data: dict[str, Any]) -> dict[str, Any]:
        await self.get_meta(cid)
        sets, params = [], []
        for key, cap in (("title", 200), ("system_prompt", 100_000), ("model", 400)):
            if key in data and data[key] is not None:
                if not isinstance(data[key], str):
                    raise AppError("request.invalid", 400)
                sets.append(f"{key}=%s")
                params.append(data[key][:cap])
        if data.get("mode") is not None:
            if data["mode"] not in MODES:
                raise AppError("request.invalid", 400)
            sets.append("mode=%s")
            params.append(data["mode"])
        if "project_id" in data:  # "" or None = move out of its project
            pid = data["project_id"] or None
            if pid is not None and not isinstance(pid, str):
                raise AppError("request.invalid", 400)
            if pid:
                await self.svc.projects.get(pid)
            sets.append("project_id=%s")
            params.append(pid)
        if "profile_id" in data:  # "" or None = the default agent
            prof = data["profile_id"] or None
            if prof is not None and not isinstance(prof, str):
                raise AppError("request.invalid", 400)
            if prof:
                await self.svc.profiles.get(prof)
            sets.append("profile_id=%s")
            params.append(prof)
        if sets:
            await self.db.execute(
                f"UPDATE conversations SET {', '.join(sets)}, updated_at=now() WHERE id=%s", (*params, cid)
            )
        return await self.get_meta(cid)

    async def fork(self, cid: str, upto_message_id: int) -> dict[str, Any]:
        """A new conversation with this one's messages up to and including `upto_message_id`
        (a branch: the original stays as it is). Attachments and the task list are copied."""
        conv = await self.get_meta(cid)
        if not await self.db.fetchval(f"SELECT 1 FROM messages WHERE id=%s AND conversation_id=%s AND {ON_PATH}",
                                      (upto_message_id, cid)):
            raise AppError("chat.message_not_found", 404)
        new_id = uuid.uuid4().hex
        title = (conv["title"] or "")[:200]
        async with self.db.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO conversations (id, title, system_prompt, model, project_id, todos, mode, is_branch, branched_from,
                                                  profile_id)
                       SELECT %s, %s, system_prompt, model, project_id, todos, mode, true, id, profile_id FROM conversations WHERE id=%s""",
                    (new_id, title, cid))
                old_ids = [r["id"] for r in await (await conn.execute(
                    f"SELECT id FROM messages WHERE conversation_id=%s AND id <= %s AND {ON_PATH} ORDER BY id",
                    (cid, upto_message_id))).fetchall()]
                await conn.execute(
                    f"""INSERT INTO messages (conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at)
                        SELECT %s, role, content, tool_calls, tool_call_id, name,
                               CASE WHEN status='streaming' THEN 'interrupted' ELSE status END, meta - 'vno', created_at
                        FROM messages WHERE conversation_id=%s AND id <= %s AND {ON_PATH} ORDER BY id""",
                    (new_id, cid, upto_message_id))
                new_ids = [r["id"] for r in await (await conn.execute(
                    "SELECT id FROM messages WHERE conversation_id=%s ORDER BY id", (new_id,))).fetchall()]
                await remap_summaries(conn, new_id, dict(zip(old_ids, new_ids)))
                await self.svc.artifacts.copy_for_fork(conn, cid, new_id, upto_message_id)
                await conn.execute(
                    "INSERT INTO conversation_files (conversation_id, file_id) SELECT %s, file_id FROM conversation_files "
                    "WHERE conversation_id=%s", (new_id, cid))
        return await self.get_meta(new_id)

    async def export(self, cid: str, fmt: str, tr: Any = None) -> tuple[str, str]:
        """(body, file name) of a conversation as Markdown or JSON. `tr(key)` gives the
        Markdown's headings in the user's language."""
        tr = tr or (lambda k, **kw: {"export.user": "User", "export.assistant": "Assistant",
                                     "export.tool_call": "Tool call: {name}", "export.tool_result": "Tool result: {name}",
                                     "export.summary": "Summary of earlier messages",
                                     "export.system_prompt": "System prompt", "chat.untitled": "Untitled"}[k].format(**kw))
        conv = await self.get_full(cid)
        safe = "".join(c if c.isalnum() or c in " -_" else "_" for c in (conv["title"] or "conversation")).strip()[:80]
        safe = safe or "conversation"
        if fmt == "json":
            from fastapi.encoders import jsonable_encoder

            keep = {k: conv[k] for k in ("id", "title", "system_prompt", "model", "project_id", "todos", "created_at",
                                          "updated_at", "messages", "approvals", "files")}
            return json.dumps(jsonable_encoder(keep), ensure_ascii=False, indent=2), safe + ".json"
        out = [f"# {conv['title'] or tr('chat.untitled')}", ""]
        if conv.get("system_prompt"):
            out += ["> " + tr("export.system_prompt") + ": " + conv["system_prompt"].replace("\n", "\n> "), ""]
        for m in conv["messages"]:
            ts = str(m["created_at"])[:19]
            if m["role"] == "user":
                out += [f"## {tr('export.user')} · {ts}", "", m["content"] or "", ""]
            elif m["role"] == "assistant":
                model = (m.get("meta") or {}).get("model") or ""
                out += [f"## {tr('export.assistant')}{(' (' + model + ')') if model else ''} · {ts}", ""]
                if m["content"]:
                    out += [m["content"], ""]
                for tc in m.get("tool_calls") or []:
                    args = tc["function"].get("arguments") or ""
                    try:
                        args = json.dumps(json.loads(args), ensure_ascii=False, indent=2)
                    except ValueError:
                        pass
                    out += [f"<details><summary>{tr('export.tool_call', name=tc['function']['name'])}</summary>", "", "```json", args, "```",
                            "", "</details>", ""]
                if m["status"] in ("error", "stopped", "interrupted"):
                    out += [f"_({m['status']})_", ""]
            elif m["role"] == "summary":
                out += [f"<details><summary>{tr('export.summary')}</summary>", "", m["content"] or "", "", "</details>", ""]
            elif m["role"] == "tool":
                body = (m["content"] or "")[:20000]
                out += [f"<details><summary>{tr('export.tool_result', name=m.get('name') or '')}</summary>", "", "```", body, "```", "",
                        "</details>", ""]
        return "\n".join(out).rstrip() + "\n", safe + ".md"

    async def delete(self, cid: str) -> None:
        await self.get_meta(cid)
        for gid, live in list(self.svc.engine.live.items()):
            if live.conversation_id == cid and live.task:
                live.task.cancel()
        await self.svc.changes.delete_snapshots(cid)
        await self.db.execute("DELETE FROM conversations WHERE id=%s", (cid,))


class Engine:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db
        self.live: dict[str, Live] = {}

    # ---------------------------------------------------------------- startup
    async def recover(self) -> None:
        """After a restart nothing is running: mark interrupted work; keep waiting approvals."""
        await self.db.execute(
            "UPDATE generations SET status='error', error='interrupted', updated_at=now() WHERE status='running'"
        )
        await self.db.execute("UPDATE messages SET status='interrupted' WHERE status='streaming'")

    # ---------------------------------------------------------------- entry
    async def _check_model_ref(self, model: str | None) -> str:
        model = (model or "").strip()[:400]
        if model:
            await self.svc.providers.resolve(model)  # unknown provider -> error now, not mid-run
        return model

    async def start(self, cid: str, text: str, unattended: bool = False, task_id: str | None = None,
                    model: str | None = None, images: list[str] | None = None) -> str:
        """Add a user message and answer it. `model` answers this one turn with another model
        (the chat's own model stays as it is). `images` are ids of uploaded images (vision input)."""
        text = (text or "").strip()
        refs = await self.svc.images.refs(images)
        if not text and not refs:
            raise AppError("chat.empty_message", 400)
        if len(text) > 200_000:
            raise AppError("chat.message_too_long", 400)
        conv = await self.svc.conversations.get_meta(cid)
        if await self.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)
        ):
            raise AppError("chat.busy", 409)
        model = await self._check_model_ref(model)
        await self._model_for(conv, gen_model=model)  # fail fast on missing model
        gid = uuid.uuid4().hex
        async with self.db.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "INSERT INTO messages (conversation_id, role, content, meta) VALUES (%s,'user',%s,%s) RETURNING id",
                    (cid, text, Jsonb({"images": refs} if refs else {})))
                umid = (await cur.fetchone())["id"]
                await conn.execute(
                    "INSERT INTO generations (id, conversation_id, status, unattended, task_id, user_message_id, model) "
                    "VALUES (%s,%s,'running',%s,%s,%s,%s)",
                    (gid, cid, unattended, task_id, umid, model),
                )
                title_sql = ", title=%s" if not conv["title"] else ""
                params: tuple[Any, ...] = ((" ".join(text.split()))[:60] or "\u2026", cid) if not conv["title"] else (cid,)
                await conn.execute(f"UPDATE conversations SET updated_at=now(){title_sql} WHERE id=%s", params)
        self._launch(gid, cid, resume=False)
        return gid

    async def rerun(self, cid: str, message_id: int, text: str | None = None, model: str | None = None) -> str:
        """Answer a user message again. With `text`, the message is edited first (edit and resend);
        without, the reply is regenerated. The replaced version (the message's old text and everything
        after it) is kept as an archived branch: switch_version() brings it back, like Claude's
        < 1/2 > switcher."""
        conv = await self.svc.conversations.get_meta(cid)
        m = await self.db.fetchrow(
            f"SELECT id, role, content, meta FROM messages WHERE id=%s AND conversation_id=%s AND {ON_PATH}", (message_id, cid))
        if not m or m["role"] != "user":
            raise AppError("chat.message_not_found", 404)
        if text is not None:
            text = text.strip()
            if not text:
                raise AppError("chat.empty_message", 400)
            if len(text) > 200_000:
                raise AppError("chat.message_too_long", 400)
        if await self.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)
        ):
            raise AppError("chat.busy", 409)
        model = await self._check_model_ref(model)
        await self._model_for(conv, gen_model=model)
        gid = uuid.uuid4().hex
        async with self.db.connection() as conn:
            async with conn.transaction():
                cur_vno = int((m["meta"] or {}).get("vno") or 1)
                has_tail = await (await conn.execute(
                    f"SELECT 1 FROM messages WHERE conversation_id=%s AND id > %s AND {ON_PATH} LIMIT 1",
                    (cid, message_id))).fetchone()
                if has_tail or (text is not None and text != m["content"]):
                    await self._archive(conn, cid, message_id, cur_vno, m["content"])
                    top = (await (await conn.execute(
                        "SELECT COALESCE(max(vno), 0) AS v FROM branches WHERE conversation_id=%s AND anchor_id=%s",
                        (cid, message_id))).fetchone())["v"]
                    await conn.execute("UPDATE messages SET meta = meta || %s WHERE id=%s",
                                       (Jsonb({"vno": max(top, cur_vno) + 1}), message_id))
                if text is not None:
                    await conn.execute("UPDATE messages SET content=%s WHERE id=%s", (text, message_id))
                await conn.execute(
                    "INSERT INTO generations (id, conversation_id, status, user_message_id, model) VALUES (%s,%s,'running',%s,%s)",
                    (gid, cid, message_id, model))
                await conn.execute("UPDATE conversations SET updated_at=now() WHERE id=%s", (cid,))
        self._launch(gid, cid, resume=False)
        return gid

    async def _archive(self, conn: Any, cid: str, anchor: int, vno: int, anchor_content: str) -> int:
        """Move the active path after `anchor` into a new archived branch (version `vno` of that anchor)."""
        b = await (await conn.execute(
            "INSERT INTO branches (conversation_id, anchor_id, vno, anchor_content) VALUES (%s,%s,%s,%s) RETURNING id",
            (cid, anchor, vno, anchor_content))).fetchone()
        await conn.execute(
            f"UPDATE messages SET branch_id=%s WHERE conversation_id=%s AND id > %s AND {ON_PATH}", (b["id"], cid, anchor))
        return b["id"]

    async def switch_version(self, cid: str, anchor: int, index: int) -> dict[str, Any]:
        """Show version `index` (1-based, as in versions()) of the answer to user message `anchor`."""
        await self.svc.conversations.get_meta(cid)
        if await self.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)
        ):
            raise AppError("chat.busy", 409)
        m = await self.db.fetchrow(
            f"SELECT id, role, content, meta FROM messages WHERE id=%s AND conversation_id=%s AND {ON_PATH}", (anchor, cid))
        if not m or m["role"] != "user":
            raise AppError("chat.message_not_found", 404)
        vnos = await self.svc.conversations._vnos(cid, anchor)
        if not 1 <= index <= len(vnos):
            raise AppError("chat.version_not_found", 404)
        want, cur = vnos[index - 1], int((m["meta"] or {}).get("vno") or 1)
        if want != cur:
            async with self.db.connection() as conn:
                async with conn.transaction():
                    target = await (await conn.execute(
                        "SELECT * FROM branches WHERE conversation_id=%s AND anchor_id=%s AND vno=%s",
                        (cid, anchor, want))).fetchone()
                    if not target:
                        raise AppError("chat.version_not_found", 404)
                    await self._archive(conn, cid, anchor, cur, m["content"])
                    await conn.execute("UPDATE messages SET branch_id=NULL WHERE branch_id=%s", (target["id"],))
                    await conn.execute("UPDATE messages SET content=%s, meta = meta || %s WHERE id=%s",
                                       (target["anchor_content"], Jsonb({"vno": want}), anchor))
                    await conn.execute("DELETE FROM branches WHERE id=%s", (target["id"],))
        return await self.svc.conversations.get_full(cid)

    def _launch(self, gid: str, cid: str, resume: bool) -> None:
        live = Live(gid, cid)
        self.live[gid] = live
        live.task = asyncio.create_task(self._run(live, resume))

    async def stop(self, gid: str) -> None:
        live = self.live.get(gid)
        if live and live.task and not live.task.done():
            live.task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(live.task), timeout=5)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
            return
        row = await self.db.fetchrow("SELECT status FROM generations WHERE id=%s", (gid,))
        if not row:
            raise AppError("chat.generation_not_found", 404)
        if row["status"] == "waiting_approval":
            await self.db.execute(
                "UPDATE tool_approvals SET status='cancelled', decided_at=now() WHERE generation_id=%s AND status='pending' "
                "AND kind IN ('mcp','tool')",
                (gid,),
            )
            await self.db.execute(
                "UPDATE generations SET status='stopped', updated_at=now() WHERE id=%s AND status='waiting_approval'", (gid,)
            )
            await self.sync_task_run(gid)

    async def wait(self, gid: str, timeout: float = 30) -> None:
        """Test helper: wait for a generation's current task."""
        live = self.live.get(gid)
        if live and live.task:
            await asyncio.wait_for(asyncio.shield(live.task), timeout=timeout)

    # ---------------------------------------------------------------- approvals
    async def decide(self, approval_id: str, approve: bool, content: str | None = None) -> dict[str, Any]:
        row = await self.db.fetchrow("SELECT * FROM tool_approvals WHERE id=%s", (approval_id,))
        if not row:
            raise AppError("approval.not_found", 404)
        if row["status"] != "pending":
            raise AppError("approval.already_decided", 409)
        status = "approved" if approve else "denied"
        args = row["arguments"] or {}
        if approve and row["kind"] == "memory_save":
            text = content if content is not None else str(args.get("content", ""))
            await self.svc.memories.add(text, row["conversation_id"])
            args = {**args, "content": text}
        elif approve and row["kind"] == "memory_delete":
            try:
                await self.svc.memories.delete(int(args.get("id")))
            except (TypeError, ValueError) as exc:
                raise AppError("memory.not_found", 404) from exc
        n = await self.db.execute(
            "UPDATE tool_approvals SET status=%s, arguments=%s, decided_at=now() WHERE id=%s AND status='pending'",
            (status, Jsonb(args), approval_id),
        )
        if not n:
            raise AppError("approval.already_decided", 409)
        resumed = False
        if row["kind"] in PAUSE_KINDS and row["generation_id"]:
            left = await self.db.fetchval(
                "SELECT count(*) FROM tool_approvals WHERE generation_id=%s AND kind IN ('mcp','tool') AND status='pending'",
                (row["generation_id"],),
            )
            if left == 0:
                g = await self.db.fetchrow(
                    "UPDATE generations SET status='running', updated_at=now() WHERE id=%s AND status='waiting_approval' RETURNING id",
                    (row["generation_id"],),
                )
                if g:
                    self._launch(row["generation_id"], row["conversation_id"], resume=True)
                    resumed = True
        return {"id": approval_id, "status": status, "generation_id": row["generation_id"], "resumed": resumed}

    # ---------------------------------------------------------------- subscribe
    async def events(self, gid: str) -> AsyncIterator[dict[str, Any] | None]:
        """Snapshot first, then live events. Yields None as a heartbeat tick."""
        gen = await self.db.fetchrow("SELECT id, conversation_id, status, error FROM generations WHERE id=%s", (gid,))
        if not gen:
            raise AppError("chat.generation_not_found", 404)
        live = self.live.get(gid)
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        if live:
            live.subscribers.add(q)
        try:
            conv = await self.svc.conversations.get_full(gen["conversation_id"])
            snap_len = {m["id"]: u16len(m["content"]) for m in conv["messages"]}
            yield {"type": "snapshot", "conversation": conv, "lengths": snap_len}
            if not live:
                yield {"type": "done", "status": gen["status"], "error": gen["error"]}
                return
            pending: deque[dict[str, Any] | None] = deque()
            while True:
                if pending:
                    ev = pending.popleft()
                else:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield None
                        continue
                if ev is None:
                    return
                if ev["type"] == "delta":
                    ev = coalesce_deltas(ev, q, pending)
                yield ev
        finally:
            if live:
                live.subscribers.discard(q)

    # ---------------------------------------------------------------- the loop
    async def _context(self, conv: dict[str, Any]) -> dict[str, Any]:
        """Per-chat context: its project (if any) and the skills it may use."""
        project = await self.svc.projects.maybe(conv.get("project_id"))
        return {"project": project, "skills": await self.svc.skills.available(project), "conversation_id": conv["id"],
                "profile": await self.svc.profiles.maybe(conv.get("profile_id"))}

    async def _model_ref(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None, gen_model: str = "") -> str:
        project = (ctx or {}).get("project") if ctx is not None else await self.svc.projects.maybe(conv.get("project_id"))
        profile = (ctx or {}).get("profile") if ctx is not None else await self.svc.profiles.maybe(conv.get("profile_id"))
        ref = gen_model or conv.get("model") or (profile or {}).get("model") or (project or {}).get("model") or \
            await self.svc.settings.get("default_chat_model")
        if not ref:
            raise AppError("model.not_configured", 400)
        return ref

    async def _model_for(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None, gen_model: str = "") -> tuple[Any, str]:
        return await self.svc.providers.resolve(await self._model_ref(conv, ctx, gen_model))

    async def context_window(self, ref: str) -> int:
        info = (await self.svc.settings.get("model_info") or {}).get(ref) or {}
        return int(info.get("context_window") or await self.svc.settings.get("default_context_window"))

    async def _system_prompt(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None) -> str:
        ctx = ctx or {}
        parts: list[str] = []
        g = (await self.svc.settings.get("global_system_prompt") or "").strip()
        if g:
            parts.append(g)
        project = ctx.get("project")
        if project:
            head = f'This chat belongs to the project "{project["name"]}".'
            if project["instructions"].strip():
                head += " Project instructions:\n" + project["instructions"].strip()
            parts.append(head)
        profile = ctx.get("profile")
        if profile and (profile.get("system_prompt") or "").strip():
            parts.append(f'You are acting as the agent profile "{profile["name"]}":\n' + profile["system_prompt"].strip())
        if conv.get("system_prompt", "").strip():
            parts.append(conv["system_prompt"].strip())
        cap = int(await self.svc.settings.get("memory_inject_chars") or 0)
        mem = await self.svc.memories.prompt_block(cap)
        if mem:
            parts.append("Confirmed long-term memories about the user:\n" + mem)
        files_ctx = await self.svc.files.attached_context(conv["id"])
        if files_ctx:
            parts.append("Files the user attached to this conversation:\n" + files_ctx)
        idx = self.svc.skills.prompt_index(ctx.get("skills") or [])
        if idx:
            parts.append(idx)
        scope = (
            "the files of this project" + (" and the user's global files" if project["use_global_files"] else "")
            if project else "the user's global files"
        )
        parts.append(
            f"Tools: knowledge_search and the file_* tools work on {scope}; file_write creates new files there. "
            "Files live in folders and are addressed by path (e.g. notes/2026/plan.md). Before creating files, "
            "look at the existing structure with file_list and put new files in fitting folders (create sensible "
            "ones such as reports/, notes/, data/ when none fit) rather than piling them up in the root. "
            "memory_save only proposes a memory; the user confirms it. Some tool calls need the user's approval "
            "first (their tool permissions decide which); a denied call returns an error result."
        )
        todos = conv.get("todos") or []
        if todos:
            parts.append("Current task list (todo_write updates it):\n" + "\n".join(
                f"- [{t.get('status', 'pending')}] {t.get('content', '')}" for t in todos))
        if conv.get("mode") == "plan":
            parts.append(
                "Mode: PLAN. You may only read and research (read-only tools); you must not change files, run "
                "code or call tools with side effects. Investigate, then answer with a concrete step-by-step plan. "
                "The user switches the chat to Build mode to carry it out.")
        return "\n\n".join(parts)

    async def _path(self, cid: str) -> list[dict[str, Any]]:
        return await self.db.fetch(f"SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s AND {ON_PATH} ORDER BY id", (cid,))

    @staticmethod
    def _after_summary(rows: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """(latest summary, the messages it does not cover), summaries themselves left out."""
        summary = None
        for r in rows:
            if r["role"] == "summary":
                summary = r
        rest = [r for r in rows if r["role"] != "summary"]
        if summary:
            upto = (summary["meta"] or {}).get("covers_until") or 0
            rest = [r for r in rest if r["id"] > upto]
        return summary, rest

    async def _history(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None,
                       token_budget: int | None = None) -> list[dict[str, Any]]:
        rows = await self._path(conv["id"])
        summary, rows = self._after_summary(rows)
        # Fallback trimming (compaction normally keeps the context small): drop the oldest turns by a
        # character budget and, when known, the model's token budget; always start at a user message.
        total_c = total_t = 0
        start = 0
        for i in range(len(rows) - 1, -1, -1):
            body = (rows[i]["content"] or "") + json.dumps(rows[i]["tool_calls"] or "")
            total_c += len(body)
            total_t += tokens.estimate(body) + 4
            if total_c > HISTORY_CHAR_BUDGET or (token_budget and total_t > token_budget):
                start = i + 1
                break
        while start < len(rows) and rows[start]["role"] != "user":
            start += 1
        if start >= len(rows):  # even the last turn is too big: keep it whole (from its user message)
            start = max((i for i, r in enumerate(rows) if r["role"] == "user"), default=0)
        rows = rows[start:]
        answered = {r["tool_call_id"] for r in rows if r["role"] == "tool"}
        system = await self._system_prompt(conv, ctx)
        if summary:
            system += ("\n\nSummary of the earlier part of this conversation (older messages were compacted to save "
                       "context; rely on it):\n" + (summary["content"] or ""))
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        open_ids: set[str] = set()
        vision = bool((ctx or {}).get("vision"))
        for r in rows:
            if r["role"] == "user":
                refs = (r["meta"] or {}).get("images") or []
                if refs and vision:
                    parts: list[dict[str, Any]] = [{"type": "text", "text": r["content"] or ""}] if r["content"] else []
                    parts += [{"type": "image_url", "image_url": {"url": u}} for u in await self.svc.images.data_urls(refs)]
                    out.append({"role": "user", "content": parts})
                elif refs:
                    out.append({"role": "user", "content": (r["content"] or "") + f"\n\n[The user attached {len(refs)} image(s), "
                                "but the current model is not marked as vision-capable, so they are not shown to you.]"})
                else:
                    out.append({"role": "user", "content": r["content"]})
            elif r["role"] == "assistant":
                tcs = r["tool_calls"] or []
                if not r["content"] and not tcs:
                    continue
                m: dict[str, Any] = {"role": "assistant", "content": r["content"] or None}
                if tcs:
                    m["tool_calls"] = tcs
                out.append(m)
                open_ids = {tc["id"] for tc in tcs}
                for tc in tcs:  # unanswered calls (stopped / cancelled) get a synthetic result
                    if tc["id"] not in answered:
                        out.append({"role": "tool", "tool_call_id": tc["id"], "content": CANCELLED_RESULT})
            elif r["role"] == "tool":
                if r["tool_call_id"] in open_ids:
                    out.append({"role": "tool", "tool_call_id": r["tool_call_id"], "content": r["content"]})
        return out

    # ---------------------------------------------------------------- compaction
    async def compact(self, cid: str, auto: bool = False, keep_turns: int = 0, ctx: dict[str, Any] | None = None,
                      gen_model: str = "") -> dict[str, Any] | None:
        """Summarize the conversation's older messages into a summary message (the originals stay in
        the database and in the UI). Later model requests send the summary instead of what it covers.
        keep_turns: how many of the newest user turns stay verbatim (manual compaction: 0 = all).
        Returns the summary message, or None when there is nothing to compact."""
        conv = await self.svc.conversations.get_meta(cid)
        rows = await self._path(cid)
        prev, rest = self._after_summary(rows)
        users = [i for i, r in enumerate(rest) if r["role"] == "user"]
        if keep_turns:
            if len(users) <= keep_turns:
                return None
            cut = users[-keep_turns]
        else:
            cut = len(rest)
        covered = rest[:cut]
        if not any(r["role"] in ("user", "assistant") and (r["content"] or r["tool_calls"]) for r in covered):
            return None
        ref = await self._model_ref(conv, ctx, gen_model)
        provider, model = await self.svc.providers.resolve(ref)
        window = await self.context_window(ref)
        lines: list[str] = []
        if prev:
            lines.append("Summary of what came before:\n" + (prev["content"] or ""))
        for r in covered:
            if r["role"] == "user":
                lines.append("User: " + (r["content"] or ""))
            elif r["role"] == "assistant":
                if r["content"]:
                    lines.append("Assistant: " + r["content"])
                for tc in r["tool_calls"] or []:
                    lines.append(f"[tool call {tc['function']['name']}: {(tc['function'].get('arguments') or '')[:400]}]")
            elif r["role"] == "tool":
                lines.append(f"[tool result {r.get('name') or ''}: {(r['content'] or '')[:SUMMARY_TOOL_CHARS]}]")
        transcript = "\n\n".join(lines)
        cap = max(4000, int(window * 0.6) * 3)  # stay well inside the model's window
        if len(transcript) > cap:
            transcript = transcript[:cap // 3] + "\n\n[...]\n\n" + transcript[-(cap - cap // 3):]
        req = [{"role": "system", "content": SUMMARY_SYSTEM}, {"role": "user", "content": transcript}]
        text, raw_usage = await llm.complete(self.svc.http, provider, model, req,
                                             max_tokens=min(4096, max(256, window // 8)))
        if not text:
            raise AppError("chat.compact_failed", 502)
        usage = tokens.normalize_usage(raw_usage)
        estimated = usage is None
        if estimated:
            usage = {"prompt_tokens": tokens.estimate_messages(req), "completion_tokens": tokens.estimate(text)}
            usage["total_tokens"] = usage["prompt_tokens"] + usage["completion_tokens"]
        info = (await self.svc.settings.get("model_info") or {}).get(ref)
        meta = {"covers_until": covered[-1]["id"], "covered": len(covered), "auto": auto, "model": model,
                "usage": usage, "usage_estimated": estimated, "cost": tokens.cost(usage, info)}
        msg = await self._insert_message(cid, "summary", text, meta=meta)
        await self.db.execute("UPDATE conversations SET updated_at=now() WHERE id=%s", (cid,))
        return msg

    async def compact_now(self, cid: str) -> dict[str, Any]:
        """The Compact button / /compact: summarize everything so far."""
        if await self.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)
        ):
            raise AppError("chat.busy", 409)
        conv = await self.svc.conversations.get_meta(cid)
        msg = await self.compact(cid, auto=False, keep_turns=0, ctx=await self._context(conv))
        if not msg:
            raise AppError("chat.nothing_to_compact", 400)
        return msg

    async def _maybe_compact(self, live: Live, conv: dict[str, Any], ctx: dict[str, Any], ref: str,
                             history: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> bool:
        """Auto-compaction before a model request that would fill most of the context window."""
        if not await self.svc.settings.get("auto_compact"):
            return False
        window = await self.context_window(ref)
        need = tokens.estimate_messages(history) + (tokens.estimate(json.dumps(tools)) if tools else 0)
        if need <= window * float(await self.svc.settings.get("compact_threshold")):
            return False
        msg = None
        for keep in (2, 1):  # keep the newest turns verbatim when possible
            msg = await self.compact(conv["id"], auto=True, keep_turns=keep, ctx=ctx, gen_model=ctx.get("gen_model") or "")
            if msg:
                break
        if not msg:
            return False
        live.publish({"type": "message", "message": msg})
        live.publish({"type": "compacted", "message_id": msg["id"], "tokens_before": need})
        return True

    async def _insert_message(self, cid: str, role: str, content: str = "", status: str = "done", **extra: Any) -> dict[str, Any]:
        row = await self.db.fetchrow(
            f"""INSERT INTO messages (conversation_id, role, content, status, tool_calls, tool_call_id, name, meta)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING {MSG_COLS}""",
            (
                cid, role, content, status,
                Jsonb(extra["tool_calls"]) if extra.get("tool_calls") else None,
                extra.get("tool_call_id"), extra.get("name"), Jsonb(extra.get("meta") or {}),
            ),
        )
        assert row
        return row

    async def _tool_result(self, live: Live, call: dict[str, Any], content: str) -> None:
        msg = await self._insert_message(
            live.conversation_id, "tool", content, tool_call_id=call["id"], name=call["function"]["name"]
        )
        live.publish({"type": "message", "message": msg})

    async def _run(self, live: Live, resume: bool) -> None:
        gid, cid = live.gen_id, live.conversation_id
        msg_id: int | None = None
        try:
            conv = await self.svc.conversations.get_meta(cid)
            ctx = await self._context(conv)
            gen = await self.db.fetchrow(
                "SELECT unattended, task_id, user_message_id, model FROM generations WHERE id=%s", (gid,)) or {}
            live.unattended, live.task_id = bool(gen.get("unattended")), gen.get("task_id")
            project = ctx.get("project")
            live.policy = (project or {}).get("unattended_approval") or await self.svc.settings.get("unattended_approval")
            if live.task_id:
                tp = await self.db.fetchval("SELECT approval_policy FROM scheduled_tasks WHERE id=%s", (live.task_id,))
                if tp and tp != "inherit":
                    live.policy = tp
            ctx.update({"unattended": live.unattended, "generation_id": gid, "user_message_id": gen.get("user_message_id"),
                        "mode": conv.get("mode") or "build", "gen_model": gen.get("model") or ""})
            ref = await self._model_ref(conv, ctx, ctx["gen_model"])
            provider, model = await self.svc.providers.resolve(ref)
            ctx["vision"] = await self.svc.providers.has_tag(ref, "vision")
            box = await build_toolbox(self.svc, ctx)
            temperature = float(await self.svc.settings.get("temperature"))
            max_tokens = int(await self.svc.settings.get("max_tokens") or 0) or None
            max_rounds = int(await self.svc.settings.get("max_tool_rounds"))
            info = (await self.svc.settings.get("model_info") or {}).get(ref)
            window = await self.context_window(ref)
            rounds = int(await self.db.fetchval("SELECT rounds FROM generations WHERE id=%s", (gid,)) or 0)
            live.publish({"type": "status", "status": "running"})
            if resume:
                await self._run_decided_tools(live, box, ctx)
            while True:
                tools = (box.specs or None) if rounds < max_rounds else None
                conv = await self.svc.conversations.get_meta(cid)  # fresh todos for the system prompt
                history = await self._history(conv, ctx)
                if await self._maybe_compact(live, conv, ctx, ref, history, tools):
                    history = await self._history(conv, ctx)
                if tokens.estimate_messages(history) > window * 0.95:  # still too big: trim by tokens
                    history = await self._history(conv, ctx, token_budget=int(window * 0.85))
                msg = await self._insert_message(cid, "assistant", "", status="streaming", meta={"model": model, "provider": provider.name})
                msg_id = msg["id"]
                live.parts[msg_id] = []
                live.partial_len[msg_id] = 0
                live.reasoning[msg_id] = []
                live.reasoning_len[msg_id] = 0
                live.publish({"type": "message", "message": msg})
                last_flush = time.monotonic()
                tool_calls: list[dict[str, Any]] = []
                raw_usage: dict[str, Any] | None = None
                last_args = 0.0
                t_start = time.monotonic()
                t_reason_end: float | None = None

                async def on_retry(attempt: int, wait: float, reason: str) -> None:
                    live.publish({"type": "retrying", "attempt": attempt, "max": llm.MAX_ATTEMPTS - 1,
                                  "wait": round(wait, 1), "reason": reason})

                async for ev in llm.stream_chat(self.svc.http, provider, model, history, tools, temperature, max_tokens,
                                                on_retry=on_retry):
                    if ev["type"] == "tool_args":  # the model is still writing a tool call's arguments
                        now = time.monotonic()
                        if now - last_args > 0.25:
                            last_args = now
                            live.publish({"type": "tool_args", "message_id": msg_id, "index": ev["index"],
                                          "name": ev["name"], "length": ev["length"]})
                        continue
                    if ev["type"] == "reasoning":
                        pos = live.reasoning_len[msg_id]
                        live.reasoning[msg_id].append(ev["text"])
                        live.reasoning_len[msg_id] = pos + u16len(ev["text"])
                        live.publish({"type": "reasoning", "message_id": msg_id, "pos": pos, "text": ev["text"]})
                        continue
                    if ev["type"] == "text":
                        if t_reason_end is None and live.reasoning[msg_id]:
                            t_reason_end = time.monotonic()
                        pos = live.partial_len[msg_id]
                        live.parts[msg_id].append(ev["text"])
                        live.partial_len[msg_id] = pos + u16len(ev["text"])
                        live.publish({"type": "delta", "message_id": msg_id, "pos": pos, "text": ev["text"]})
                        # DB writes are batched: at most one UPDATE per FLUSH_EVERY seconds while streaming
                        if time.monotonic() - last_flush > FLUSH_EVERY:
                            await self.db.execute("UPDATE messages SET content=%s WHERE id=%s", (live.text(msg_id), msg_id))
                            last_flush = time.monotonic()
                    elif ev["type"] == "done":
                        tool_calls = ev["tool_calls"] if tools else []
                        raw_usage = ev.get("usage")
                content = live.text(msg_id)
                reasoning = live.reasoning_text(msg_id)
                if reasoning and t_reason_end is None:
                    t_reason_end = time.monotonic()
                live.parts.pop(msg_id, None)
                live.partial_len.pop(msg_id, None)
                live.reasoning.pop(msg_id, None)
                live.reasoning_len.pop(msg_id, None)
                usage = tokens.normalize_usage(raw_usage)
                estimated = usage is None
                if estimated:  # the provider reported nothing: estimate, and say so
                    p_tok = tokens.estimate_messages(history) + (tokens.estimate(json.dumps(tools)) if tools else 0)
                    c_tok = tokens.estimate(content) + tokens.estimate(reasoning) + \
                        (tokens.estimate(json.dumps(tool_calls)) if tool_calls else 0)
                    usage = {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}
                meta_add: dict[str, Any] = {"usage": usage, "usage_estimated": estimated, "cost": tokens.cost(usage, info),
                                            "context_window": window}
                if ctx["gen_model"]:
                    meta_add["model_override"] = True
                if reasoning:
                    meta_add["reasoning"] = reasoning
                    meta_add["reasoning_ms"] = int(((t_reason_end or time.monotonic()) - t_start) * 1000)
                final = await self.db.fetchrow(
                    f"UPDATE messages SET content=%s, tool_calls=%s, status='done', meta = meta || %s WHERE id=%s RETURNING {MSG_COLS}",
                    (content, Jsonb(tool_calls) if tool_calls else None, Jsonb(meta_add), msg_id),
                )
                msg_id = None
                rounds += 1
                await self.db.execute("UPDATE generations SET rounds=%s, updated_at=now() WHERE id=%s", (rounds, gid))
                live.publish({"type": "message_end", "message": final})
                if not tool_calls:
                    break
                waiting = await self._handle_tool_calls(live, box, final, ctx)
                if waiting:
                    await self.db.execute(
                        "UPDATE generations SET status='waiting_approval', updated_at=now() WHERE id=%s", (gid,)
                    )
                    live.publish({"type": "done", "status": "waiting_approval"})
                    return
            await self.db.execute("UPDATE generations SET status='done', updated_at=now() WHERE id=%s", (gid,))
            await self.db.execute("UPDATE conversations SET updated_at=now() WHERE id=%s", (cid,))
            live.publish({"type": "done", "status": "done"})
        except asyncio.CancelledError:
            await self._finish_abnormal(live, msg_id, "stopped", None)
            live.publish({"type": "done", "status": "stopped"})
        except AppError as exc:
            await self._finish_abnormal(live, msg_id, "error", exc.code, exc.params)
            live.publish({"type": "done", "status": "error", "error": exc.code, "params": {k: str(v) for k, v in exc.params.items()}})
        except Exception:
            log.exception("generation failed")
            await self._finish_abnormal(live, msg_id, "error", "internal")
            live.publish({"type": "done", "status": "error", "error": "internal"})
        finally:
            if live.task_id:
                try:
                    await self.sync_task_run(gid)
                except Exception:
                    log.exception("could not record task run")
            live.publish(None)  # type: ignore[arg-type]
            if self.live.get(gid) is live:
                del self.live[gid]

    async def sync_task_run(self, gid: str) -> None:
        """Copy a scheduled run's generation status to its task_runs row and task."""
        g = await self.db.fetchrow("SELECT status, error, task_id FROM generations WHERE id=%s", (gid,))
        if not g or not g["task_id"]:
            return
        final = g["status"] not in ("running",)
        await self.db.execute(
            "UPDATE task_runs SET status=%s, error=%s, finished_at=CASE WHEN %s THEN now() ELSE NULL END "
            "WHERE generation_id=%s",
            (g["status"], g["error"], final and g["status"] != "waiting_approval", gid),
        )
        await self.db.execute(
            "UPDATE scheduled_tasks SET last_status=%s, last_error=%s WHERE id=%s",
            (g["status"], g["error"], g["task_id"]),
        )

    async def _finish_abnormal(
        self, live: Live, msg_id: int | None, status: str, code: str | None, params: dict[str, Any] | None = None
    ) -> None:
        try:
            if msg_id is not None:
                content = live.text(msg_id)
                live.parts.pop(msg_id, None)
                meta = {"error": code, "params": {k: str(v) for k, v in (params or {}).items()}} if code else {}
                reasoning = live.reasoning_text(msg_id)
                live.reasoning.pop(msg_id, None)
                if reasoning:
                    meta["reasoning"] = reasoning
                await self.db.execute(
                    "UPDATE messages SET content=%s, status=%s, meta=meta || %s WHERE id=%s",
                    (content, status, Jsonb(meta), msg_id),
                )
            await self.db.execute(
                "UPDATE generations SET status=%s, error=%s, updated_at=now() WHERE id=%s", (status, code, live.gen_id)
            )
            if code and msg_id is None:
                await self._insert_message(live.conversation_id, "assistant", "", status="error",
                                           meta={"error": code, "params": {k: str(v) for k, v in (params or {}).items()}})
        except Exception:
            log.exception("could not record generation end")

    @staticmethod
    def _mutating(name: str, args: dict[str, Any]) -> bool:
        """Calls that change something run one at a time, in order; the others may run side by side."""
        if name in FILE_CHANGING or name in ("todo_write", "memory_save", "memory_delete", "artifact") or is_mcp(name):
            return True
        return name == "http_request" and str(args.get("method") or "GET").upper() not in SAFE_METHODS

    @staticmethod
    def _plan_blocked(ctx: dict[str, Any], name: str, args: dict[str, Any]) -> bool:
        if ctx.get("mode") != "plan":
            return False
        if name not in PLAN_TOOLS:
            return True
        return name == "http_request" and str(args.get("method") or "GET").upper() not in SAFE_METHODS

    async def _handle_tool_calls(self, live: Live, box: ToolBox, msg: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
        """Decide every call of one model turn first (approvals are created in order), then run the
        runnable ones: consecutive read-only calls concurrently (at most MAX_PARALLEL_TOOLS at once),
        changing calls one at a time. Results are stored in the calls' original order."""
        ctx = ctx or {}
        waiting = False
        plan: list[tuple[dict[str, Any], str, dict[str, Any], str | None]] = []  # (call, name, args, result or None=run)
        for call in msg["tool_calls"] or []:
            name = call["function"]["name"]
            args = parse_args(call["function"].get("arguments"))
            if self._plan_blocked(ctx, name, args):
                plan.append((call, name, args, PLAN_BLOCKED_RESULT))
                continue
            kind = box.kind(name)
            if kind == "off":  # not offered (turned off, unknown, or unavailable): never run it
                plan.append((call, name, args, json.dumps({"error": "tool_disabled", "message": DISABLED_RESULT})))
                continue
            if kind == "propose":
                ap = await self._create_approval(live, msg["id"], call, name, name, args)
                live.publish({"type": "approval", "approval": ap})
                plan.append((call, name, args, PROPOSED_RESULT))
                continue
            reason = "ask" if kind == "approve" else (await approval_reason(self.svc, name, args, ctx) if kind == "maybe" else None)
            if reason:
                ap_kind = "mcp" if is_mcp(name) else "tool"
                if live.unattended and live.policy == "allow":
                    # full access: run it now, but record and show it as auto-approved
                    ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason, status="auto_approved")
                    live.publish({"type": "approval", "approval": ap})
                    plan.append((call, name, args, None))
                    continue
                if live.unattended and live.policy != "wait":
                    ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason, status="auto_denied")
                    live.publish({"type": "approval", "approval": ap})
                    plan.append((call, name, args, AUTO_DENIED_RESULT))
                    continue
                ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason)
                live.publish({"type": "approval", "approval": ap})
                waiting = True
                continue  # answered after the user decides (resume)
            plan.append((call, name, args, None))
        await self._run_plan(live, box, plan, ctx)
        return waiting

    async def _run_plan(self, live: Live, box: ToolBox, plan: list[tuple[dict[str, Any], str, dict[str, Any], str | None]],
                        ctx: dict[str, Any]) -> None:
        results: list[str | None] = [r for (_, _, _, r) in plan]
        sem = asyncio.Semaphore(MAX_PARALLEL_TOOLS)

        async def one(i: int) -> None:
            call, name, args, _ = plan[i]
            async with sem:
                results[i] = await self._call(live, box, call, name, args, ctx)

        batch: list[int] = []

        async def flush() -> None:
            if batch:
                await asyncio.gather(*(one(i) for i in batch))
                batch.clear()

        for i, (call, name, args, res) in enumerate(plan):
            if res is not None:
                continue
            if self._mutating(name, args):
                await flush()
                await one(i)
            else:
                batch.append(i)
        await flush()
        for i, (call, name, args, _) in enumerate(plan):
            await self._tool_result(live, call, results[i] or CANCELLED_RESULT)
            if results[i] is not None and plan[i][3] is None:
                await self._after_tool(live, name)

    async def _call(self, live: Live, box: ToolBox, call: dict[str, Any], name: str, args: dict[str, Any],
                    ctx: dict[str, Any]) -> str:
        live.publish({"type": "tool_running", "tool_call_id": call["id"], "name": name})
        if is_mcp(name):
            return await run_mcp_tool(self.svc, box, name, args)
        return await run_auto_tool(self.svc, name, args, live.conversation_id, {**ctx, "tool_call_id": call["id"]})

    async def _after_tool(self, live: Live, name: str) -> None:
        if name == "todo_write":
            meta = await self.svc.conversations.get_meta(live.conversation_id)
            live.publish({"type": "todos", "todos": meta.get("todos") or []})
        elif name in FILE_CHANGING:
            live.publish({"type": "files_changed"})

    async def _create_approval(
        self, live: Live, message_id: int, call: dict[str, Any], kind: str, name: str, args: dict[str, Any],
        reason: str | None = None, status: str = "pending",
    ) -> dict[str, Any]:
        row = await self.db.fetchrow(
            """INSERT INTO tool_approvals (id, generation_id, conversation_id, message_id, tool_call_id, kind, tool_name,
                                          arguments, reason, status, decided_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,CASE WHEN %s = 'pending' THEN NULL ELSE now() END) RETURNING *""",
            (uuid.uuid4().hex, live.gen_id, live.conversation_id, message_id, call["id"], kind, name, Jsonb(args),
             reason, status, status),
        )
        assert row
        return row

    async def _run_decided_tools(self, live: Live, box: ToolBox, ctx: dict[str, Any] | None = None) -> None:
        """On resume: execute approved calls of the last assistant message; report denials."""
        ctx = ctx or {}
        msg = await self.db.fetchrow(
            f"""SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s AND role='assistant' AND tool_calls IS NOT NULL
                AND {ON_PATH} ORDER BY id DESC LIMIT 1""",
            (live.conversation_id,),
        )
        if not msg:
            return
        answered = {
            r["tool_call_id"]
            for r in await self.db.fetch(
                f"SELECT tool_call_id FROM messages WHERE conversation_id=%s AND role='tool' AND id > %s AND {ON_PATH}",
                (live.conversation_id, msg["id"]),
            )
        }
        approvals = {
            r["tool_call_id"]: r
            for r in await self.db.fetch(
                "SELECT * FROM tool_approvals WHERE message_id=%s AND kind IN ('mcp','tool')", (msg["id"],)
            )
        }
        plan: list[tuple[dict[str, Any], str, dict[str, Any], str | None]] = []
        for call in msg["tool_calls"]:
            if call["id"] in answered:
                continue
            ap = approvals.get(call["id"])
            name = call["function"]["name"]
            args = (ap or {}).get("arguments") or {}
            if ap and ap["status"] == "approved" and (box.kind(name) == "off" or self._plan_blocked(ctx, name, args)):
                result: str | None = json.dumps({"error": "tool_disabled", "message": DISABLED_RESULT}) \
                    if box.kind(name) == "off" else PLAN_BLOCKED_RESULT  # changed while waiting
            elif ap and ap["status"] == "approved":
                result = None
            elif ap and ap["status"] in ("denied", "auto_denied"):
                result = DENIED_RESULT
            else:
                result = CANCELLED_RESULT
            plan.append((call, name, args, result))
        await self._run_plan(live, box, plan, ctx)


def coalesce_deltas(ev: dict[str, Any], q: "asyncio.Queue[dict[str, Any] | None]",
                    pending: "deque[dict[str, Any] | None]") -> dict[str, Any]:
    """Merge deltas already waiting in a subscriber's queue into one SSE event (same message,
    contiguous positions). Nothing waits for more text, so this adds no latency; it only cuts the
    number of events (and browser renders) when the model streams faster than the client reads."""
    text = [ev["text"]]
    end = ev["pos"] + u16len(ev["text"])
    while not q.empty():
        nxt = q.get_nowait()
        if nxt is not None and nxt["type"] == "delta" and nxt["message_id"] == ev["message_id"] and nxt["pos"] == end:
            text.append(nxt["text"])
            end += u16len(nxt["text"])
            continue
        pending.append(nxt)
        break
    if len(text) == 1:
        return ev
    return {**ev, "text": "".join(text)}
