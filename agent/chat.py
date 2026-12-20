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
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from . import llm
from .errors import AppError
from .tools import ToolBox, build_toolbox, parse_args, run_auto_tool, run_mcp_tool

if TYPE_CHECKING:
    from .services import Services

log = logging.getLogger("agent.chat")

ACTIVE = ("running", "waiting_approval")
HISTORY_CHAR_BUDGET = 200_000
FLUSH_EVERY = 0.75
DENIED_RESULT = json.dumps({"error": "denied", "message": "The user denied this tool call."})
CANCELLED_RESULT = json.dumps({"error": "cancelled", "message": "This tool call was cancelled."})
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
    partial: dict[int, str] = field(default_factory=dict)
    partial_len: dict[int, int] = field(default_factory=dict)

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
                        ORDER BY g.created_at DESC LIMIT 1) AS active_status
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
            "SELECT id, title, system_prompt, model, project_id, created_at, updated_at FROM conversations WHERE id=%s", (cid,)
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
                if m["id"] in live.partial:
                    m["content"] = live.partial[m["id"]]
        approvals = await self.db.fetch(
            "SELECT * FROM tool_approvals WHERE conversation_id=%s ORDER BY created_at", (cid,)
        )
        conv["messages"] = msgs
        conv["generation"] = gen
        conv["approvals"] = approvals
        conv["files"] = await self.svc.files.attached(cid)
        return conv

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
    async def start(self, cid: str, text: str) -> str:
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
                    "INSERT INTO generations (id, conversation_id, status) VALUES (%s,%s,'running')", (gid, cid)
                )
                title_sql = ", title=%s" if not conv["title"] else ""
                params: tuple[Any, ...] = ((" ".join(text.split()))[:60], cid) if not conv["title"] else (cid,)
                await conn.execute(f"UPDATE conversations SET updated_at=now(){title_sql} WHERE id=%s", params)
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
                "UPDATE tool_approvals SET status='cancelled', decided_at=now() WHERE generation_id=%s AND status='pending' AND kind='mcp'",
                (gid,),
            )
            await self.db.execute(
                "UPDATE generations SET status='stopped', updated_at=now() WHERE id=%s AND status='waiting_approval'", (gid,)
            )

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
        if row["kind"] == "mcp" and row["generation_id"]:
            left = await self.db.fetchval(
                "SELECT count(*) FROM tool_approvals WHERE generation_id=%s AND kind='mcp' AND status='pending'",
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
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield None
                    continue
                if ev is None:
                    return
                yield ev
        finally:
            if live:
                live.subscribers.discard(q)

    # ---------------------------------------------------------------- the loop
    async def _context(self, conv: dict[str, Any]) -> dict[str, Any]:
        """Per-chat context: its project (if any) and the skills it may use."""
        project = await self.svc.projects.maybe(conv.get("project_id"))
        return {"project": project, "skills": await self.svc.skills.available(project)}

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
            f"Tools: knowledge_search searches {scope}. memory_save only proposes a memory; "
            "the user confirms it. MCP tools run only after the user approves each call."
        )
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
            provider, model = await self._model_for(conv, ctx)
            box = await build_toolbox(self.svc, ctx)
            temperature = float(await self.svc.settings.get("temperature"))
            max_tokens = int(await self.svc.settings.get("max_tokens") or 0) or None
            max_rounds = int(await self.svc.settings.get("max_tool_rounds"))
            rounds = int(await self.db.fetchval("SELECT rounds FROM generations WHERE id=%s", (gid,)) or 0)
            live.publish({"type": "status", "status": "running"})
            if resume:
                await self._run_decided_tools(live, box)
            while True:
                tools = box.specs if rounds < max_rounds else None
                history = await self._history(conv, ctx)
                msg = await self._insert_message(cid, "assistant", "", status="streaming", meta={"model": model, "provider": provider.name})
                msg_id = msg["id"]
                live.partial[msg_id] = ""
                live.partial_len[msg_id] = 0
                live.publish({"type": "message", "message": msg})
                last_flush = time.monotonic()
                tool_calls: list[dict[str, Any]] = []
                async for ev in llm.stream_chat(self.svc.http, provider, model, history, tools, temperature, max_tokens):
                    if ev["type"] == "text":
                        pos = live.partial_len[msg_id]
                        live.partial[msg_id] += ev["text"]
                        live.partial_len[msg_id] = pos + u16len(ev["text"])
                        live.publish({"type": "delta", "message_id": msg_id, "pos": pos, "text": ev["text"]})
                        if time.monotonic() - last_flush > FLUSH_EVERY:
                            await self.db.execute("UPDATE messages SET content=%s WHERE id=%s", (live.partial[msg_id], msg_id))
                            last_flush = time.monotonic()
                    elif ev["type"] == "done":
                        tool_calls = ev["tool_calls"] if tools else []
                content = live.partial.pop(msg_id, "")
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
            live.publish(None)  # type: ignore[arg-type]
            if self.live.get(gid) is live:
                del self.live[gid]

    async def _finish_abnormal(
        self, live: Live, msg_id: int | None, status: str, code: str | None, params: dict[str, Any] | None = None
    ) -> None:
        try:
            if msg_id is not None:
                content = live.partial.pop(msg_id, "")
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
        waiting = False
        for call in msg["tool_calls"] or []:
            name = call["function"]["name"]
            args = parse_args(call["function"].get("arguments"))
            kind = box.kind(name)
            if kind == "approve":
                ap = await self._create_approval(live, msg["id"], call, "mcp", name, args)
                live.publish({"type": "approval", "approval": ap})
                waiting = True
            elif kind == "propose":
                ap = await self._create_approval(live, msg["id"], call, name, name, args)
                live.publish({"type": "approval", "approval": ap})
                await self._tool_result(live, call, PROPOSED_RESULT)
            else:
                live.publish({"type": "tool_running", "tool_call_id": call["id"], "name": name})
                result = await run_auto_tool(self.svc, name, args, live.conversation_id, ctx)
                await self._tool_result(live, call, result)
        return waiting

    async def _create_approval(
        self, live: Live, message_id: int, call: dict[str, Any], kind: str, name: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        row = await self.db.fetchrow(
            """INSERT INTO tool_approvals (id, generation_id, conversation_id, message_id, tool_call_id, kind, tool_name, arguments)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *""",
            (uuid.uuid4().hex, live.gen_id, live.conversation_id, message_id, call["id"], kind, name, Jsonb(args)),
        )
        assert row
        return row

    async def _run_decided_tools(self, live: Live, box: ToolBox) -> None:
        """On resume: execute approved MCP calls of the last assistant message; report denials."""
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
                "SELECT * FROM tool_approvals WHERE message_id=%s AND kind='mcp'", (msg["id"],)
            )
        }
        for call in msg["tool_calls"]:
            if call["id"] in answered:
                continue
            ap = approvals.get(call["id"])
            if ap and ap["status"] == "approved":
                live.publish({"type": "tool_running", "tool_call_id": call["id"], "name": call["function"]["name"]})
                result = await run_mcp_tool(self.svc, box, call["function"]["name"], ap["arguments"] or {})
            elif ap and ap["status"] == "denied":
                result = DENIED_RESULT
            else:
                result = CANCELLED_RESULT
            await self._tool_result(live, call, result)
