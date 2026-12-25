"""Projects group conversations and carry shared instructions, a default model, their own
file scope and optionally their own subset of skills."""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from .db import Jsonb
from .errors import AppError
from .permissions import UNATTENDED, clean_map

if TYPE_CHECKING:
    from .services import Services

COLS = "id, name, instructions, model, use_global_files, skill_mode, tool_permissions, unattended_approval, created_at, updated_at"
SKILL_MODES = ("inherit", "custom")


class ProjectStore:
    def __init__(self, svc: "Services") -> None:
        self.svc = svc
        self.db = svc.db

    async def list(self) -> list[dict[str, Any]]:
        rows = await self.db.fetch(
            f"""SELECT {COLS},
                   (SELECT count(*) FROM conversations c WHERE c.project_id=p.id) AS conversation_count,
                   (SELECT count(*) FROM files f WHERE f.project_id=p.id) AS file_count
                FROM projects p ORDER BY lower(name), created_at"""
        )
        skills = await self._skill_map()
        for r in rows:
            r["skill_ids"] = skills.get(r["id"], [])
        return rows

    async def _skill_map(self, pid: str | None = None) -> dict[str, list[str]]:
        sql = "SELECT project_id, skill_id FROM project_skills"
        rows = await self.db.fetch(sql + (" WHERE project_id=%s" if pid else "") + " ORDER BY skill_id", (pid,) if pid else None)
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["project_id"], []).append(r["skill_id"])
        return out

    async def get(self, pid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            f"""SELECT {COLS},
                   (SELECT count(*) FROM conversations c WHERE c.project_id=p.id) AS conversation_count,
                   (SELECT count(*) FROM files f WHERE f.project_id=p.id) AS file_count
                FROM projects p WHERE id=%s""",
            (pid,),
        )
        if not row:
            raise AppError("projects.not_found", 404)
        row["skill_ids"] = (await self._skill_map(pid)).get(pid, [])
        return row

    async def capacity(self, pid: str) -> dict[str, Any]:
        """How much of the project's knowledge (instructions + the text of its files, plus global files
        when it includes them) would fit into its chat model's context window at once (estimated)."""
        from .tokens import estimate

        p = await self.get(pid)
        scope = "f.project_id = %s" + (" OR f.project_id IS NULL" if p["use_global_files"] else "")
        rows = await self.db.fetch(
            f"""SELECT f.id, f.project_id, f.char_count,
                       (SELECT string_agg(c.content, '' ORDER BY c.ord) FROM
                          (SELECT content, ord FROM chunks WHERE file_id=f.id ORDER BY ord LIMIT 3) c) AS sample
                FROM files f WHERE ({scope}) AND f.status='ready'""", (pid,))
        files_tokens = {"project": 0, "global": 0}
        for r in rows:
            sample = r["sample"] or ""
            ratio = (estimate(sample) / len(sample)) if sample else 0.25
            files_tokens["global" if r["project_id"] is None else "project"] += int((r["char_count"] or 0) * ratio)
        instr = estimate(p["instructions"])
        ref = p["model"] or await self.svc.settings.get("default_chat_model") or ""
        window = await self.svc.engine.context_window(ref) if ref else int(await self.svc.settings.get("default_context_window"))
        total = instr + files_tokens["project"] + files_tokens["global"]
        return {"instructions_tokens": instr, "project_files_tokens": files_tokens["project"],
                "global_files_tokens": files_tokens["global"], "files": len(rows), "total_tokens": total,
                "context_window": window, "model": ref, "percent": round(100 * total / window, 1) if window else None,
                "fits": total <= window * 0.8, "estimated": True}

    async def maybe(self, pid: str | None) -> dict[str, Any] | None:
        if not pid:
            return None
        try:
            return await self.get(pid)
        except AppError:
            return None

    @staticmethod
    def _clean(data: dict[str, Any], partial: bool) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if "name" in data or not partial:
            name = data.get("name")
            if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
                raise AppError("projects.invalid_name", 400)
            out["name"] = name.strip()
        for key, cap in (("instructions", 100_000), ("model", 400)):
            if key in data and data[key] is not None:
                if not isinstance(data[key], str):
                    raise AppError("request.invalid", 400)
                out[key] = data[key][:cap]
        if "use_global_files" in data:
            if not isinstance(data["use_global_files"], bool):
                raise AppError("request.invalid", 400)
            out["use_global_files"] = data["use_global_files"]
        if "skill_mode" in data:
            if data["skill_mode"] not in SKILL_MODES:
                raise AppError("request.invalid", 400)
            out["skill_mode"] = data["skill_mode"]
        if "tool_permissions" in data:
            from .tools import BUILTIN_MODES

            out["tool_permissions"] = clean_map(data["tool_permissions"], BUILTIN_MODES, allow_inherit=True)
        if "unattended_approval" in data:
            if data["unattended_approval"] not in UNATTENDED:
                raise AppError("request.invalid", 400)
            out["unattended_approval"] = data["unattended_approval"]
        if "skill_ids" in data:
            ids = data["skill_ids"]
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(ids) > 500:
                raise AppError("request.invalid", 400)
            out["skill_ids"] = list(dict.fromkeys(ids))
        return out

    async def _set_skills(self, conn: Any, pid: str, ids: list[str]) -> None:
        await conn.execute("DELETE FROM project_skills WHERE project_id=%s", (pid,))
        for sid in ids:
            await conn.execute(
                "INSERT INTO project_skills (project_id, skill_id) SELECT %s, id FROM skills WHERE id=%s ON CONFLICT DO NOTHING",
                (pid, sid),
            )

    async def create(self, data: dict[str, Any]) -> dict[str, Any]:
        v = self._clean(data, partial=False)
        pid = "j" + uuid.uuid4().hex[:12]
        async with self.db.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """INSERT INTO projects (id, name, instructions, model, use_global_files, skill_mode,
                                            tool_permissions, unattended_approval)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (pid, v["name"], v.get("instructions", ""), v.get("model", ""),
                     v.get("use_global_files", True), v.get("skill_mode", "inherit"),
                     Jsonb(v.get("tool_permissions") or {}), v.get("unattended_approval", "allow")),
                )
                if "skill_ids" in v:
                    await self._set_skills(conn, pid, v["skill_ids"])
        return await self.get(pid)

    async def update(self, pid: str, data: dict[str, Any]) -> dict[str, Any]:
        await self.get(pid)
        v = self._clean(data, partial=True)
        if "tool_permissions" in v:
            v["tool_permissions"] = Jsonb(v["tool_permissions"])
        cols = [k for k in ("name", "instructions", "model", "use_global_files", "skill_mode",
                            "tool_permissions", "unattended_approval") if k in v]
        async with self.db.connection() as conn:
            async with conn.transaction():
                if cols:
                    await conn.execute(
                        f"UPDATE projects SET {', '.join(c + '=%s' for c in cols)}, updated_at=now() WHERE id=%s",
                        (*[v[c] for c in cols], pid),
                    )
                if "skill_ids" in v:
                    await self._set_skills(conn, pid, v["skill_ids"])
        return await self.get(pid)

    async def delete(self, pid: str, delete_chats: bool = False, delete_files: bool = False) -> dict[str, int]:
        """Delete a project. Its chats move to "no project" (or are deleted); its files become
        global files (or are deleted, including their S3 objects)."""
        p = await self.get(pid)
        chats = files = 0
        if delete_chats:
            for r in await self.db.fetch("SELECT id FROM conversations WHERE project_id=%s", (pid,)):
                await self.svc.conversations.delete(r["id"])
                chats += 1
        if delete_files:
            for r in await self.db.fetch("SELECT id FROM files WHERE project_id=%s", (pid,)):
                await self.svc.files.delete(r["id"])
                files += 1
        else:
            # Folders and files become global; a path already taken there gets " (2)".
            await self.svc.files.adopt_into_global(pid)
        # ON DELETE SET NULL moves the chats that are left to "no project"
        await self.db.execute("DELETE FROM projects WHERE id=%s", (pid,))
        return {
            "deleted_chats": chats, "deleted_files": files,
            "moved_chats": p["conversation_count"] - chats, "moved_files": p["file_count"] - files,
        }
