"""Long-term memories. Only the user creates them (directly, or by confirming a model proposal)."""
from __future__ import annotations

from typing import Any

from .db import Database
from .errors import AppError


class MemoryStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def list(self) -> list[dict[str, Any]]:
        return await self.db.fetch("SELECT id, content, source_conversation_id, created_at FROM memories ORDER BY id")

    async def add(self, content: str, source_conversation_id: str | None = None) -> dict[str, Any]:
        content = (content or "").strip()
        if not content or len(content) > 2000:
            raise AppError("memory.invalid", 400)
        row = await self.db.fetchrow(
            "INSERT INTO memories (content, source_conversation_id) VALUES (%s,%s) RETURNING id, content, created_at",
            (content, source_conversation_id),
        )
        assert row
        return row

    async def update(self, mid: int, content: str) -> None:
        content = (content or "").strip()
        if not content or len(content) > 2000:
            raise AppError("memory.invalid", 400)
        if not await self.db.execute("UPDATE memories SET content=%s WHERE id=%s", (content, mid)):
            raise AppError("memory.not_found", 404)

    async def delete(self, mid: int) -> bool:
        return bool(await self.db.execute("DELETE FROM memories WHERE id=%s", (mid,)))

    async def prompt_block(self, cap: int) -> str:
        if cap <= 0:
            return ""
        lines: list[str] = []
        total = 0
        for r in reversed(await self.list()):  # newest first until the cap is reached
            line = f"- {r['content']}"
            if total + len(line) > cap:
                break
            lines.append(line)
            total += len(line) + 1
        return "\n".join(reversed(lines))
