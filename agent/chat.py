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

from . import llm
from .errors import AppError
from .tools import (
    DISABLED_RESULT, FILE_CHANGING, ToolBox, approval_reason, build_toolbox, is_mcp, parse_args, run_auto_tool,
    run_mcp_tool,
)

if TYPE_CHECKING:
    from .services import Services

log = logging.getLogger("agent.chat")

ACTIVE = ("running", "waiting_approval")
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

MSG_COLS = "id, conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at"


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
            f"""SELECT c.id, c.title, c.model, c.project_id, c.created_at, c.updated_at,
                       (SELECT g.status FROM generations g WHERE g.conversation_id=c.id AND g.status IN ('running','waiting_approval')
                        ORDER BY g.created_at DESC LIMIT 1) AS active_status,
                       EXISTS (SELECT 1 FROM scheduled_tasks t WHERE t.conversation_id=c.id) AS is_task
                FROM conversations c {where} ORDER BY c.updated_at DESC LIMIT %s""",
            params,
        )

    async def create(self, title: str = "", system_prompt: str = "", model: str = "", project_id: str | None = None) -> dict[str, Any]:
        cid = uuid.uuid4().hex
        project_id = project_id or None
        if project_id:
            await self.svc.projects.get(project_id)
        await self.db.execute(
            "INSERT INTO conversations (id, title, system_prompt, model, project_id) VALUES (%s,%s,%s,%s,%s)",
            (cid, (title or "")[:200], system_prompt or "", model or "", project_id),
        )
        return await self.get_meta(cid)

    async def get_meta(self, cid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            "SELECT id, title, system_prompt, model, project_id, todos, created_at, updated_at FROM conversations WHERE id=%s",
            (cid,),
        )
        if not row:
            raise AppError("chat.not_found", 404)
        return row

    async def get_full(self, cid: str) -> dict[str, Any]:
        conv = await self.get_meta(cid)
        msgs = await self.db.fetch(f"SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s ORDER BY id", (cid,))
        gen = await self.db.fetchrow(
            "SELECT id, status, rounds, error FROM generations WHERE conversation_id=%s ORDER BY created_at DESC LIMIT 1",
            (cid,),
        )
        live = self.svc.engine.live.get(gen["id"]) if gen else None
        if live:
            for m in msgs:
                if m["id"] in live.parts:
                    m["content"] = live.text(m["id"])
        approvals = await self.db.fetch(
            "SELECT * FROM tool_approvals WHERE conversation_id=%s ORDER BY created_at", (cid,)
        )
        conv["messages"] = msgs
        conv["generation"] = gen
        conv["approvals"] = approvals
        conv["files"] = await self.svc.files.attached(cid)
        return conv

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
        if "project_id" in data:  # "" or None = move out of its project
            pid = data["project_id"] or None
            if pid is not None and not isinstance(pid, str):
                raise AppError("request.invalid", 400)
            if pid:
                await self.svc.projects.get(pid)
            sets.append("project_id=%s")
            params.append(pid)
        if sets:
            await self.db.execute(
                f"UPDATE conversations SET {', '.join(sets)}, updated_at=now() WHERE id=%s", (*params, cid)
            )
        return await self.get_meta(cid)

    async def fork(self, cid: str, upto_message_id: int) -> dict[str, Any]:
        """A new conversation with this one's messages up to and including `upto_message_id`
        (a branch: the original stays as it is). Attachments and the task list are copied."""
        conv = await self.get_meta(cid)
        if not await self.db.fetchval("SELECT 1 FROM messages WHERE id=%s AND conversation_id=%s", (upto_message_id, cid)):
            raise AppError("chat.message_not_found", 404)
        new_id = uuid.uuid4().hex
        title = ("\u2442 " + (conv["title"] or "").removeprefix("\u2442 "))[:200]
        async with self.db.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO conversations (id, title, system_prompt, model, project_id, todos)
                       SELECT %s, %s, system_prompt, model, project_id, todos FROM conversations WHERE id=%s""",
                    (new_id, title, cid))
                await conn.execute(
                    """INSERT INTO messages (conversation_id, role, content, tool_calls, tool_call_id, name, status, meta, created_at)
                        SELECT %s, role, content, tool_calls, tool_call_id, name,
                               CASE WHEN status='streaming' THEN 'interrupted' ELSE status END, meta, created_at
                        FROM messages WHERE conversation_id=%s AND id <= %s ORDER BY id""",
                    (new_id, cid, upto_message_id))
                await conn.execute(
                    "INSERT INTO conversation_files (conversation_id, file_id) SELECT %s, file_id FROM conversation_files "
                    "WHERE conversation_id=%s", (new_id, cid))
        return await self.get_meta(new_id)

    async def export(self, cid: str, fmt: str, tr: Any = None) -> tuple[str, str]:
        """(body, file name) of a conversation as Markdown or JSON. `tr(key)` gives the
        Markdown's headings in the user's language."""
        tr = tr or (lambda k, **kw: {"export.user": "User", "export.assistant": "Assistant",
                                     "export.tool_call": "Tool call: {name}", "export.tool_result": "Tool result: {name}",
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
    async def start(self, cid: str, text: str, unattended: bool = False, task_id: str | None = None) -> str:
        text = (text or "").strip()
        if not text:
            raise AppError("chat.empty_message", 400)
        if len(text) > 200_000:
            raise AppError("chat.message_too_long", 400)
        conv = await self.svc.conversations.get_meta(cid)
        if await self.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)
        ):
            raise AppError("chat.busy", 409)
        await self._model_for(conv)  # fail fast on missing model
        gid = uuid.uuid4().hex
        async with self.db.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "INSERT INTO messages (conversation_id, role, content) VALUES (%s,'user',%s)", (cid, text)
                )
                await conn.execute(
                    "INSERT INTO generations (id, conversation_id, status, unattended, task_id) VALUES (%s,%s,'running',%s,%s)",
                    (gid, cid, unattended, task_id),
                )
                title_sql = ", title=%s" if not conv["title"] else ""
                params: tuple[Any, ...] = ((" ".join(text.split()))[:60], cid) if not conv["title"] else (cid,)
                await conn.execute(f"UPDATE conversations SET updated_at=now(){title_sql} WHERE id=%s", params)
        self._launch(gid, cid, resume=False)
        return gid

    async def rerun(self, cid: str, message_id: int, text: str | None = None) -> str:
        """Answer a user message again: everything after it is removed, and a new generation
        starts. With `text`, the message is edited first (edit and resend); without, the reply is
        regenerated. Use fork() first to keep the old version."""
        conv = await self.svc.conversations.get_meta(cid)
        m = await self.db.fetchrow("SELECT id, role FROM messages WHERE id=%s AND conversation_id=%s", (message_id, cid))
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
        await self._model_for(conv)
        gid = uuid.uuid4().hex
        async with self.db.connection() as conn:
            async with conn.transaction():
                if text is not None:
                    await conn.execute("UPDATE messages SET content=%s WHERE id=%s", (text, message_id))
                await conn.execute("DELETE FROM messages WHERE conversation_id=%s AND id > %s", (cid, message_id))
                await conn.execute(
                    "INSERT INTO generations (id, conversation_id, status) VALUES (%s,%s,'running')", (gid, cid))
                await conn.execute("UPDATE conversations SET updated_at=now() WHERE id=%s", (cid,))
        self._launch(gid, cid, resume=False)
        return gid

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
        return {"project": project, "skills": await self.svc.skills.available(project), "conversation_id": conv["id"]}

    async def _model_for(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None) -> tuple[Any, str]:
        project = (ctx or {}).get("project") if ctx is not None else await self.svc.projects.maybe(conv.get("project_id"))
        ref = conv.get("model") or (project or {}).get("model") or await self.svc.settings.get("default_chat_model")
        if not ref:
            raise AppError("model.not_configured", 400)
        return await self.svc.providers.resolve(ref)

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
        return "\n\n".join(parts)

    async def _history(self, conv: dict[str, Any], ctx: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        rows = await self.db.fetch(f"SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s ORDER BY id", (conv["id"],))
        # Trim from the front by a character budget, starting at a user message.
        total = 0
        start = 0
        for i in range(len(rows) - 1, -1, -1):
            total += len(rows[i]["content"] or "") + len(json.dumps(rows[i]["tool_calls"] or ""))
            if total > HISTORY_CHAR_BUDGET:
                start = i + 1
                break
        while start < len(rows) and rows[start]["role"] != "user":
            start += 1
        rows = rows[start:]
        answered = {r["tool_call_id"] for r in rows if r["role"] == "tool"}
        out: list[dict[str, Any]] = [{"role": "system", "content": await self._system_prompt(conv, ctx)}]
        open_ids: set[str] = set()
        for r in rows:
            if r["role"] == "user":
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
            gen = await self.db.fetchrow("SELECT unattended, task_id FROM generations WHERE id=%s", (gid,)) or {}
            live.unattended, live.task_id = bool(gen.get("unattended")), gen.get("task_id")
            project = ctx.get("project")
            live.policy = (project or {}).get("unattended_approval") or await self.svc.settings.get("unattended_approval")
            if live.task_id:
                tp = await self.db.fetchval("SELECT approval_policy FROM scheduled_tasks WHERE id=%s", (live.task_id,))
                if tp and tp != "inherit":
                    live.policy = tp
            ctx["unattended"] = live.unattended
            provider, model = await self._model_for(conv, ctx)
            box = await build_toolbox(self.svc, ctx)
            temperature = float(await self.svc.settings.get("temperature"))
            max_tokens = int(await self.svc.settings.get("max_tokens") or 0) or None
            max_rounds = int(await self.svc.settings.get("max_tool_rounds"))
            rounds = int(await self.db.fetchval("SELECT rounds FROM generations WHERE id=%s", (gid,)) or 0)
            live.publish({"type": "status", "status": "running"})
            if resume:
                await self._run_decided_tools(live, box, ctx)
            while True:
                tools = (box.specs or None) if rounds < max_rounds else None
                conv = await self.svc.conversations.get_meta(cid)  # fresh todos for the system prompt
                history = await self._history(conv, ctx)
                msg = await self._insert_message(cid, "assistant", "", status="streaming", meta={"model": model, "provider": provider.name})
                msg_id = msg["id"]
                live.parts[msg_id] = []
                live.partial_len[msg_id] = 0
                live.publish({"type": "message", "message": msg})
                last_flush = time.monotonic()
                tool_calls: list[dict[str, Any]] = []
                last_args = 0.0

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
                    if ev["type"] == "text":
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
                content = live.text(msg_id)
                live.parts.pop(msg_id, None)
                live.partial_len.pop(msg_id, None)
                final = await self.db.fetchrow(
                    f"UPDATE messages SET content=%s, tool_calls=%s, status='done' WHERE id=%s RETURNING {MSG_COLS}",
                    (content, Jsonb(tool_calls) if tool_calls else None, msg_id),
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

    async def _handle_tool_calls(self, live: Live, box: ToolBox, msg: dict[str, Any], ctx: dict[str, Any] | None = None) -> bool:
        ctx = ctx or {}
        waiting = False
        for call in msg["tool_calls"] or []:
            name = call["function"]["name"]
            args = parse_args(call["function"].get("arguments"))
            kind = box.kind(name)
            if kind == "off":  # not offered (turned off, unknown, or unavailable): never run it
                await self._tool_result(live, call, json.dumps({"error": "tool_disabled", "message": DISABLED_RESULT}))
                continue
            if kind == "propose":
                ap = await self._create_approval(live, msg["id"], call, name, name, args)
                live.publish({"type": "approval", "approval": ap})
                await self._tool_result(live, call, PROPOSED_RESULT)
                continue
            reason = "ask" if kind == "approve" else (await approval_reason(self.svc, name, args, ctx) if kind == "maybe" else None)
            if reason:
                ap_kind = "mcp" if is_mcp(name) else "tool"
                if live.unattended and live.policy == "allow":
                    # full access: run it now, but record and show it as auto-approved
                    ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason, status="auto_approved")
                    live.publish({"type": "approval", "approval": ap})
                    await self._execute(live, box, call, name, args, ctx)
                    continue
                if live.unattended and live.policy != "wait":
                    ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason, status="auto_denied")
                    live.publish({"type": "approval", "approval": ap})
                    await self._tool_result(live, call, AUTO_DENIED_RESULT)
                    continue
                ap = await self._create_approval(live, msg["id"], call, ap_kind, name, args, reason)
                live.publish({"type": "approval", "approval": ap})
                waiting = True
                continue
            await self._execute(live, box, call, name, args, ctx)
        return waiting

    async def _execute(self, live: Live, box: ToolBox, call: dict[str, Any], name: str, args: dict[str, Any],
                       ctx: dict[str, Any]) -> None:
        live.publish({"type": "tool_running", "tool_call_id": call["id"], "name": name})
        if is_mcp(name):
            result = await run_mcp_tool(self.svc, box, name, args)
        else:
            result = await run_auto_tool(self.svc, name, args, live.conversation_id, ctx)
        await self._tool_result(live, call, result)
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
        msg = await self.db.fetchrow(
            f"""SELECT {MSG_COLS} FROM messages WHERE conversation_id=%s AND role='assistant' AND tool_calls IS NOT NULL
                ORDER BY id DESC LIMIT 1""",
            (live.conversation_id,),
        )
        if not msg:
            return
        answered = {
            r["tool_call_id"]
            for r in await self.db.fetch(
                "SELECT tool_call_id FROM messages WHERE conversation_id=%s AND role='tool' AND id > %s",
                (live.conversation_id, msg["id"]),
            )
        }
        approvals = {
            r["tool_call_id"]: r
            for r in await self.db.fetch(
                "SELECT * FROM tool_approvals WHERE message_id=%s AND kind IN ('mcp','tool')", (msg["id"],)
            )
        }
        for call in msg["tool_calls"]:
            if call["id"] in answered:
                continue
            ap = approvals.get(call["id"])
            name = call["function"]["name"]
            if ap and ap["status"] == "approved" and box.kind(name) == "off":  # turned off while waiting
                result = json.dumps({"error": "tool_disabled", "message": DISABLED_RESULT})
            elif ap and ap["status"] == "approved":
                await self._execute(live, box, call, name, ap["arguments"] or {}, ctx or {})
                continue
            elif ap and ap["status"] in ("denied", "auto_denied"):
                result = DENIED_RESULT
            else:
                result = CANCELLED_RESULT
            await self._tool_result(live, call, result)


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
