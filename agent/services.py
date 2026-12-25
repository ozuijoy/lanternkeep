"""Wires every service together; one instance per process (single uvicorn worker)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from .auth import LoginRateLimiter, SessionSigner
from .config import Config
from .crypto import Crypto
from .db import Database
from .files import FileService
from .i18n import Locales
from .mcp import MCPManager
from .memories import MemoryStore
from .projects import ProjectStore
from .scheduler import Scheduler
from .providers import ProviderStore
from .settings_store import SettingsStore
from .skills import SkillStore
from .storage import Storage

log = logging.getLogger("agent")


class Services:
    def __init__(self, cfg: Config) -> None:
        from .chat import ConversationStore, Engine

        self.cfg = cfg
        self.locales = Locales(cfg.locales_dir, cfg.default_locale)
        self.crypto = Crypto(cfg.encryption_key)
        self.db = Database(cfg.database_url, cfg.db_pool_max)
        self.http = httpx.AsyncClient(
            timeout=httpx.Timeout(30), limits=httpx.Limits(max_connections=20, max_keepalive_connections=5),
            headers={"User-Agent": "lanternkeep/2.0"},
        )
        self.settings = SettingsStore(self.db, self.crypto)
        self.providers = ProviderStore(cfg, self.db, self.crypto, self.http)
        self.storage = Storage(cfg)
        self.files = FileService(self.db, self.storage, self.settings, self.providers, self.http, cfg.max_upload_mb)
        self.memories = MemoryStore(self.db)
        self.skills = SkillStore(self.db)
        self.mcp = MCPManager(self.db, self.crypto, self.http)
        self.signer = SessionSigner(cfg.session_secret, cfg.session_ttl_hours)
        self.limiter = LoginRateLimiter()
        self.conversations = ConversationStore(self)
        self.projects = ProjectStore(self)
        self.engine = Engine(self)
        from .changes import ChangeLog

        self.changes = ChangeLog(self)
        self.scheduler = Scheduler(self)
        from .extras import ArtifactStore, ImageStore, ProfileStore, ShareStore

        self.artifacts = ArtifactStore(self)
        self.images = ImageStore(self)
        self.profiles = ProfileStore(self)
        self.shares = ShareStore(self)
        self.db_ready = False
        self._bg: list[asyncio.Task[Any]] = []

    async def start(self) -> None:
        for err in self.cfg.config_errors:
            log.error("config: %s", err)
        log.info("object storage (S3): %s", "configured" if self.storage.enabled else "not configured (file features off)")
        if self.cfg.database_url:
            log.info("connecting to the database at %s in the background", self.db.where())
            self._bg.append(asyncio.create_task(self._connect_db()))
        else:
            log.error("DATABASE_URL missing: running without a database")

    async def _connect_db(self) -> None:
        delay = 2.0
        while True:
            try:
                await self.db.open()
                await self.db.migrate()
                await self.skills.sync_builtins()
                await self.engine.recover()
                self.db_ready = True
                log.info("database ready")
                self._bg.append(asyncio.create_task(self.files.backfill_loop()))
                self._bg.append(asyncio.create_task(self.scheduler.loop()))
                self.files.wake()
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                msg = " ".join(str(exc).split())[:300]
                log.error("database at %s not ready: %s: %s; the web server keeps running (/healthz shows "
                          "db=connecting); retrying in %.0fs", self.db.where(), type(exc).__name__, msg, delay)
                await self.db.close()
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)

    async def wait_ready(self, timeout: float = 30) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not self.db_ready:
            if loop.time() > end:
                raise TimeoutError("database not ready")
            await asyncio.sleep(0.05)

    async def stop(self) -> None:
        for live in list(self.engine.live.values()):
            if live.task:
                live.task.cancel()
        for t in self._bg:
            t.cancel()
        await asyncio.gather(*self._bg, *(l.task for l in self.engine.live.values() if l.task), return_exceptions=True)
        await self.http.aclose()
        await self.db.close()
