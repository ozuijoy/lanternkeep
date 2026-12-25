"""Postgres access (psycopg 3 async pool) and the startup migration runner."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from .errors import AppError

log = logging.getLogger("agent.db")

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
_MIG_RE = re.compile(r"^(\d+)_([\w-]+)\.sql$")
_LOCK_ID = 7_210_442_019  # advisory lock key for migrations

__all__ = ["Database", "Jsonb"]


class Database:
    def __init__(self, url: str, max_size: int = 5) -> None:
        self.url = url
        self.pool: AsyncConnectionPool | None = None
        self.max_size = max_size
        self.has_trgm = False

    async def open(self) -> None:
        # prepare_threshold=None: safe behind PgBouncer / Neon pooler (transaction mode).
        self.pool = AsyncConnectionPool(
            self.url,
            min_size=1,
            max_size=self.max_size,
            open=False,
            kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": None, "connect_timeout": 10},
            check=AsyncConnectionPool.check_connection,
            timeout=15,
        )
        await self.pool.open(wait=True, timeout=30)

    def where(self) -> str:
        """host:port/dbname of the URL, without user or password (for logs)."""
        from urllib.parse import urlsplit

        try:
            u = urlsplit(self.url)
            return f"{u.hostname or 'localhost'}:{u.port or 5432}{u.path or ''}"
        except ValueError:
            return "(unparsable DATABASE_URL)"

    async def close(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    def _require(self) -> AsyncConnectionPool:
        if self.pool is None:
            raise AppError("db.unavailable", 503)
        return self.pool

    def connection(self):  # async context manager
        return self._require().connection()

    async def fetch(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        async with self.connection() as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchall() if cur.description else []

    async def fetchrow(self, sql: str, params: Any = None) -> dict[str, Any] | None:
        async with self.connection() as conn:
            cur = await conn.execute(sql, params)
            return await cur.fetchone() if cur.description else None

    async def fetchval(self, sql: str, params: Any = None) -> Any:
        row = await self.fetchrow(sql, params)
        return next(iter(row.values())) if row else None

    async def execute(self, sql: str, params: Any = None) -> int:
        async with self.connection() as conn:
            cur = await conn.execute(sql, params)
            return cur.rowcount

    async def ping(self) -> bool:
        try:
            return (await self.fetchval("SELECT 1")) == 1
        except Exception:
            return False

    # ------------------------------------------------------------ migrations
    async def migrate(self) -> list[int]:
        """Apply pending numbered SQL migrations. Safe to run repeatedly and concurrently."""
        files: list[tuple[int, str, Path]] = []
        for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
            m = _MIG_RE.match(p.name)
            if m:
                files.append((int(m.group(1)), m.group(2), p))
        files.sort()
        applied_now: list[int] = []
        async with self.connection() as conn:
            conn: AsyncConnection
            await conn.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
            try:
                await conn.execute(
                    """CREATE TABLE IF NOT EXISTS schema_migrations (
                        version integer PRIMARY KEY,
                        name text NOT NULL,
                        applied_at timestamptz NOT NULL DEFAULT now())"""
                )
                cur = await conn.execute("SELECT version FROM schema_migrations")
                done = {r["version"] for r in await cur.fetchall()}
                for version, name, path in files:
                    if version in done:
                        continue
                    sql = path.read_text(encoding="utf-8")
                    async with conn.transaction():
                        await conn.execute(sql)
                        await conn.execute(
                            "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)", (version, name)
                        )
                    log.info("applied migration %03d_%s", version, name)
                    applied_now.append(version)
            finally:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))
            cur = await conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
            self.has_trgm = (await cur.fetchone()) is not None
        return applied_now
