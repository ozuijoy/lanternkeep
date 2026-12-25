"""Per-turn record of the file changes the agent made, and undoing them (opencode-style /undo).

Before a tool changes a file, the state needed to revert it is saved: the bytes of a file about to be
modified or deleted are copied to object storage (snapshots/<id>), a move records where the file
was, a created file or folder records that it is new. Undo walks a turn's records newest first.
Only agent tool calls are recorded (ctx carries the generation and the user message of the turn).
"""
from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from psycopg.types.json import Jsonb

from . import paths as P
from .errors import AppError

if TYPE_CHECKING:
    from .services import Services

log = logging.getLogger("agent.changes")

MAX_FOLDER_SNAPSHOT_FILES = 300


class ChangeLog:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db

    @staticmethod
    def active(ctx: dict[str, Any] | None) -> bool:
        return bool(ctx and ctx.get("generation_id") and ctx.get("conversation_id"))

    async def _add(self, ctx: dict[str, Any], op: str, file_id: str | None, data: dict[str, Any],
                   snapshot_key: str | None = None) -> None:
        await self.db.execute(
            "INSERT INTO file_changes (conversation_id, generation_id, user_message_id, op, file_id, data, snapshot_key) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (ctx["conversation_id"], ctx.get("generation_id"), ctx.get("user_message_id"), op, file_id, Jsonb(data), snapshot_key))

    async def _snapshot(self, f: dict[str, Any]) -> str:
        data = await self.svc.storage.get_bytes(f["s3_key"], self.svc.files.max_bytes)
        key = self.svc.storage.key("snapshots", uuid.uuid4().hex)
        await self.svc.storage.put_bytes(key, data, f.get("content_type") or "application/octet-stream")
        return key

    @staticmethod
    def _where(f: dict[str, Any]) -> dict[str, Any]:
        return {"project_id": f.get("project_id"), "path": f.get("path") or "", "filename": f["filename"],
                "content_type": f.get("content_type") or "application/octet-stream"}

    # ----------------------------------------------------------------- recording
    async def created(self, ctx: dict[str, Any], f: dict[str, Any], folders: list[str] | None = None) -> None:
        if not self.active(ctx):
            return
        if folders:
            await self._add(ctx, "folder_create", None, {"project_id": f.get("project_id"), "paths": folders})
        await self._add(ctx, "create", f["id"], self._where(f))

    async def before_modify(self, ctx: dict[str, Any], f: dict[str, Any]) -> None:
        if not self.active(ctx):
            return
        await self._add(ctx, "modify", f["id"], self._where(f), await self._snapshot(f))

    async def before_move(self, ctx: dict[str, Any], f: dict[str, Any]) -> None:
        if self.active(ctx):
            await self._add(ctx, "move", f["id"], self._where(f))

    async def before_delete(self, ctx: dict[str, Any], f: dict[str, Any]) -> None:
        if self.active(ctx):
            await self._add(ctx, "delete", f["id"], self._where(f), await self._snapshot(f))

    async def folders_created(self, ctx: dict[str, Any], project_id: str | None, paths: list[str]) -> None:
        if self.active(ctx) and paths:
            await self._add(ctx, "folder_create", None, {"project_id": project_id, "paths": paths})

    async def folder_moved(self, ctx: dict[str, Any], project_id: str | None, old: str, new: str) -> None:
        if self.active(ctx):
            await self._add(ctx, "folder_move", None, {"project_id": project_id, "from": old, "to": new})

    async def before_folder_delete(self, ctx: dict[str, Any], project_id: str | None, path: str) -> None:
        if not self.active(ctx):
            return
        files = await self.svc.files.files_within(project_id, path)
        folders = [path] + [d for d in await self.svc.files.folders_within(project_id, path) if d != path]
        saved, partial = [], len(files) > MAX_FOLDER_SNAPSHOT_FILES
        for f in files[:MAX_FOLDER_SNAPSHOT_FILES]:
            try:
                key = await self._snapshot(f)
            except AppError:
                partial = True
                continue
            saved.append({"id": f["id"], "snapshot_key": key, **self._where(f)})
        await self._add(ctx, "folder_delete", None,
                        {"project_id": project_id, "path": path, "folders": folders, "files": saved, "partial": partial})

    # ----------------------------------------------------------------- reading
    async def summary(self, cid: str) -> list[dict[str, Any]]:
        """Per turn (user message id): how many changes, and whether they were undone."""
        return await self.db.fetch(
            """SELECT user_message_id, count(*)::int AS count, bool_and(undone_at IS NOT NULL) AS undone,
                      array_agg(DISTINCT op) AS ops
               FROM file_changes WHERE conversation_id=%s AND user_message_id IS NOT NULL
               GROUP BY user_message_id ORDER BY user_message_id""", (cid,))

    # ----------------------------------------------------------------- undo
    async def undo_turn(self, cid: str, user_message_id: int) -> dict[str, Any]:
        rows = await self.db.fetch(
            "SELECT * FROM file_changes WHERE conversation_id=%s AND user_message_id=%s AND undone_at IS NULL ORDER BY id DESC",
            (cid, user_message_id))
        if not rows:
            raise AppError("changes.nothing_to_undo", 404)
        reverted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for r in rows:
            try:
                what = await self._revert(r)
                reverted.append({"op": r["op"], **what})
            except AppError as exc:
                skipped.append({"op": r["op"], "file_id": r["file_id"], "reason": exc.code})
            except Exception as exc:  # keep going: undo as much as possible
                log.exception("undo of change %s failed", r["id"])
                skipped.append({"op": r["op"], "file_id": r["file_id"], "reason": type(exc).__name__})
            await self.db.execute("UPDATE file_changes SET undone_at=now() WHERE id=%s", (r["id"],))
        return {"reverted": reverted, "skipped": skipped}

    async def _exists(self, fid: str | None) -> dict[str, Any] | None:
        if not fid:
            return None
        try:
            return await self.svc.files.get(fid)
        except AppError:
            return None

    async def _revert(self, r: dict[str, Any]) -> dict[str, Any]:
        files = self.svc.files
        d = r["data"] or {}
        op = r["op"]
        if op == "create":
            f = await self._exists(r["file_id"])
            if f:
                await files.delete(f["id"])
            return {"path": P.join(d.get("path") or "", d.get("filename") or "")}
        if op == "modify":
            data = await self.svc.storage.get_bytes(r["snapshot_key"], files.max_bytes)
            f = await self._exists(r["file_id"])
            if f:
                await files.replace_content(f["id"], data, d.get("content_type") or f["content_type"])
            else:
                await files.restore_file(r["file_id"], d.get("project_id"), d.get("path") or "", d["filename"],
                                         d.get("content_type") or "application/octet-stream", data)
            return {"path": P.join(d.get("path") or "", d["filename"])}
        if op == "move":
            f = await self._exists(r["file_id"])
            if not f:
                raise AppError("files.not_found", 404)
            await files.relocate(f["id"], project_id=d.get("project_id"), folder=d.get("path") or "",
                                 filename=d["filename"], on_conflict="rename")
            return {"path": P.join(d.get("path") or "", d["filename"])}
        if op == "delete":
            data = await self.svc.storage.get_bytes(r["snapshot_key"], files.max_bytes)
            if not await self._exists(r["file_id"]):
                await files.restore_file(r["file_id"], d.get("project_id"), d.get("path") or "", d["filename"],
                                         d.get("content_type") or "application/octet-stream", data)
            return {"path": P.join(d.get("path") or "", d["filename"])}
        if op == "folder_create":
            pid = d.get("project_id")
            removed = []
            for path in sorted(d.get("paths") or [], key=lambda p: -p.count("/")):
                if not await files.folder_exists(pid, path):
                    continue
                if await files.files_within(pid, path):
                    continue  # something else lives there now: keep it
                if any(x != path for x in await files.folders_within(pid, path)):
                    continue
                await files.delete_folder(pid, path)
                removed.append(path)
            return {"folders": removed}
        if op == "folder_move":
            await files.move_folder(d.get("project_id"), d["to"], d["from"])
            return {"path": d["from"]}
        if op == "folder_delete":
            pid = d.get("project_id")
            for path in sorted(d.get("folders") or [], key=lambda p: p.count("/")):
                await files.ensure_folder(pid, path)
            for f in d.get("files") or []:
                if await self._exists(f["id"]):
                    continue
                data = await self.svc.storage.get_bytes(f["snapshot_key"], files.max_bytes)
                await files.restore_file(f["id"], pid, f.get("path") or "", f["filename"], f.get("content_type") or "", data)
            return {"path": d.get("path"), "files": len(d.get("files") or []), "partial": bool(d.get("partial"))}
        raise AppError("changes.unknown_op", 400)

    async def delete_snapshots(self, cid: str) -> None:
        """Before a conversation is deleted: remove its snapshot objects."""
        if not self.svc.storage.enabled:
            return
        rows = await self.db.fetch("SELECT snapshot_key, data FROM file_changes WHERE conversation_id=%s", (cid,))
        keys = [r["snapshot_key"] for r in rows if r["snapshot_key"]]
        for r in rows:
            keys += [f.get("snapshot_key") for f in (r["data"] or {}).get("files") or [] if f.get("snapshot_key")]
        for k in keys:
            try:
                await self.svc.storage.delete(k)
            except AppError:
                pass
