"""Knowledge base: file upload/processing, chunk storage, embedding backfill and hybrid search."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import tempfile
import uuid
from collections import OrderedDict
from typing import Any

import httpx

from . import llm
from .db import Database
from .errors import AppError
from .extract import chunk_text, extract_text
from .providers import ProviderStore
from .settings_store import SettingsStore
from .storage import Storage

log = logging.getLogger("agent.files")

_CJK = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af"
_TOKEN_RE = re.compile(rf"[{_CJK}]+|[^\s{_CJK}\W]+|\w+", re.UNICODE)
_CJK_RE = re.compile(rf"^[{_CJK}]+$")


def query_terms(q: str, limit: int = 24) -> list[str]:
    """Keyword terms for substring matching. CJK runs also contribute overlapping bigrams."""
    terms: list[str] = []
    for tok in _TOKEN_RE.findall(q.lower()):
        if _CJK_RE.match(tok):
            if len(tok) <= 2:
                terms.append(tok)
            else:
                terms.append(tok)
                terms.extend(tok[i : i + 2] for i in range(len(tok) - 1))
        elif len(tok) >= 2:
            terms.append(tok)
    seen: list[str] = []
    for t in terms:
        if t not in seen:
            seen.append(t)
    return seen[:limit]


def _like_pattern(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class _BytesReader:
    """Async `read(n)` over bytes, so in-memory content can go through the upload path."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    async def read(self, n: int = -1) -> bytes:
        end = len(self.data) if n < 0 else self.pos + n
        chunk = self.data[self.pos:end]
        self.pos += len(chunk)
        return chunk


def scope_where(scope: dict[str, Any] | None, alias: str = "f") -> tuple[str, list[Any]]:
    """SQL condition for the files a conversation may see. A project sees its own files (plus
    global ones when include_global); no project = global files only."""
    scope = scope or {}
    pid = scope.get("project_id") or None
    if pid and scope.get("include_global", True):
        return f"({alias}.project_id = %s OR {alias}.project_id IS NULL)", [pid]
    if pid:
        return f"{alias}.project_id = %s", [pid]
    return f"{alias}.project_id IS NULL", []


TEXT_CACHE_CHARS = 4_000_000


class FileService:
    def __init__(
        self, db: Database, storage: Storage, settings: SettingsStore, providers: ProviderStore,
        http: httpx.AsyncClient, max_upload_mb: int,
    ) -> None:
        self.db = db
        self.storage = storage
        self.settings = settings
        self.providers = providers
        self.http = http
        self.max_bytes = max_upload_mb * 1024 * 1024
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._embed_lock = asyncio.Lock()
        self._text_cache: OrderedDict[tuple[str, str], str] = OrderedDict()

    # ------------------------------------------------------------------ upload
    async def save_upload(self, filename: str, content_type: str, stream: Any, project_id: str | None = None) -> dict[str, Any]:
        """`stream` is a file-like object with async `read(n)` (Starlette UploadFile)."""
        if not self.storage.enabled:
            raise AppError("storage.not_configured", 503)
        project_id = project_id or None
        if project_id and not await self.db.fetchval("SELECT 1 FROM projects WHERE id=%s", (project_id,)):
            raise AppError("projects.not_found", 404)
        filename = os.path.basename((filename or "file").replace("\\", "/"))[:255] or "file"
        content_type = (content_type or "application/octet-stream")[:200]
        fd, tmp = tempfile.mkstemp(prefix="lanternkeep-up-")
        size = 0
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = await stream.read(1024 * 256)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > self.max_bytes:
                        raise AppError("files.too_large", 413, max_mb=self.max_bytes // (1024 * 1024))
                    out.write(chunk)
            if size == 0:
                raise AppError("files.empty", 400)
            fid = uuid.uuid4().hex
            key = self.storage.key_for(fid)
            with open(tmp, "rb") as f:
                await self.storage.upload_fileobj(f, key, content_type)
            await self.db.execute(
                "INSERT INTO files (id, filename, content_type, size, s3_key, status, project_id) VALUES (%s,%s,%s,%s,%s,'processing',%s)",
                (fid, filename, content_type, size, key, project_id),
            )
        except BaseException:
            os.unlink(tmp)
            raise
        task = asyncio.create_task(self._process(fid, tmp, filename, content_type))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.get(fid)

    async def _process(self, fid: str, tmp: str, filename: str, content_type: str) -> None:
        try:
            ex = await asyncio.to_thread(extract_text, tmp, filename, content_type)
            if ex.status != "ready":
                await self.db.execute(
                    "UPDATE files SET status=%s, error=%s WHERE id=%s", (ex.status, ex.error or None, fid)
                )
                return
            chunks = chunk_text(ex.text)
            async with self.db.connection() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM chunks WHERE file_id=%s", (fid,))
                    async with conn.cursor() as cur:
                        await cur.executemany(
                            "INSERT INTO chunks (file_id, ord, content) VALUES (%s,%s,%s)",
                            [(fid, i, c) for i, c in enumerate(chunks)],
                        )
                    await conn.execute(
                        "UPDATE files SET status='ready', error=NULL, char_count=%s WHERE id=%s",
                        (len(ex.text), fid),
                    )
            self._wake.set()
        except Exception as exc:
            log.exception("processing file failed")
            try:
                await self.db.execute("UPDATE files SET status='error', error=%s WHERE id=%s", (type(exc).__name__, fid))
            except Exception:
                pass
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    async def wait_idle(self) -> None:
        """Test helper: wait for background processing to finish."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ------------------------------------------------------------------ CRUD
    async def list(self, project_id: str | None = None, only_global: bool = False) -> list[dict[str, Any]]:
        where, params = "", None
        if project_id:
            where, params = "WHERE f.project_id = %s", (project_id,)
        elif only_global:
            where = "WHERE f.project_id IS NULL"
        return await self.db.fetch(
            f"""SELECT f.id, f.filename, f.content_type, f.size, f.status, f.error, f.char_count, f.created_at, f.updated_at, f.project_id,
                      (SELECT count(*) FROM chunks c WHERE c.file_id=f.id) AS chunks,
                      (SELECT count(*) FROM chunks c WHERE c.file_id=f.id AND c.embedding IS NOT NULL) AS embedded
               FROM files f {where} ORDER BY f.created_at DESC""",
            params,
        )

    async def get(self, fid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            "SELECT id, filename, content_type, size, status, error, char_count, created_at, updated_at, s3_key, project_id FROM files WHERE id=%s",
            (fid,),
        )
        if not row:
            raise AppError("files.not_found", 404)
        return row

    async def move(self, fid: str, project_id: str | None) -> dict[str, Any]:
        """Move a file into a project's scope, or make it global (project_id None/"")."""
        await self.get(fid)
        project_id = project_id or None
        if project_id and not await self.db.fetchval("SELECT 1 FROM projects WHERE id=%s", (project_id,)):
            raise AppError("projects.not_found", 404)
        await self.db.execute("UPDATE files SET project_id=%s WHERE id=%s", (project_id, fid))
        row = await self.get(fid)
        row.pop("s3_key", None)
        return row

    async def download_url(self, fid: str) -> str:
        f = await self.get(fid)
        return await self.storage.presigned_get(f["s3_key"], f["filename"])

    async def delete(self, fid: str) -> None:
        f = await self.get(fid)
        if self.storage.enabled:
            await self.storage.delete(f["s3_key"])
        await self.db.execute("DELETE FROM files WHERE id=%s", (fid,))

    # ------------------------------------------------------ model file tools
    async def visible(self, scope: dict[str, Any] | None, name_filter: str = "", limit: int = 500) -> list[dict[str, Any]]:
        where, params = scope_where(scope)
        if name_filter:
            where += " AND f.filename ILIKE %s"
            params.append(_like_pattern(name_filter))
        params.append(limit)
        return await self.db.fetch(
            f"""SELECT f.id, f.filename, f.content_type, f.size, f.status, f.char_count, f.created_at, f.updated_at,
                       f.project_id, f.s3_key
                FROM files f WHERE {where} ORDER BY f.updated_at DESC LIMIT %s""",
            params,
        )

    async def resolve(self, ref: str, scope: dict[str, Any] | None) -> dict[str, Any]:
        """A file by id or exact name among the files `scope` can see. A project's own file wins
        over a global file of the same name."""
        ref = str(ref or "").strip()
        if not ref:
            raise AppError("files.not_found", 404)
        where, params = scope_where(scope)
        rows = await self.db.fetch(
            f"""SELECT f.id, f.filename, f.content_type, f.size, f.status, f.char_count, f.created_at, f.updated_at,
                       f.project_id, f.s3_key
                FROM files f WHERE {where} AND (f.id = %s OR f.filename = %s)
                ORDER BY (f.id = %s) DESC, (f.project_id IS NULL), f.updated_at DESC""",
            [*params, ref, ref, ref],
        )
        if not rows:
            raise AppError("files.not_found", 404)
        return rows[0]

    async def find_in(self, name: str, project_id: str | None) -> dict[str, Any] | None:
        """A file with exactly this name in one scope (a project's files, or global files)."""
        if project_id:
            return await self.db.fetchrow(
                "SELECT id, filename, project_id, s3_key, content_type FROM files WHERE filename=%s AND project_id=%s "
                "ORDER BY updated_at DESC LIMIT 1", (name, project_id))
        return await self.db.fetchrow(
            "SELECT id, filename, project_id, s3_key, content_type FROM files WHERE filename=%s AND project_id IS NULL "
            "ORDER BY updated_at DESC LIMIT 1", (name,))

    async def get_text(self, f: dict[str, Any]) -> str:
        """The extracted text of a file (downloaded from S3 and extracted again, then cached)."""
        key = (f["id"], str(f.get("updated_at")))
        hit = self._text_cache.get(key)
        if hit is not None:
            self._text_cache.move_to_end(key)
            return hit
        fd, tmp = tempfile.mkstemp(prefix="lanternkeep-rd-")
        os.close(fd)
        try:
            await self.storage.download_to(f["s3_key"], tmp)
            ex = await asyncio.to_thread(extract_text, tmp, f["filename"], f.get("content_type") or "")
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if ex.status != "ready":
            raise AppError("files.no_text", 422, status=ex.status)
        text = ex.text
        if len(text) <= TEXT_CACHE_CHARS // 2:
            self._text_cache[key] = text
            total = sum(len(v) for v in self._text_cache.values())
            while total > TEXT_CACHE_CHARS and self._text_cache:
                _, old = self._text_cache.popitem(last=False)
                total -= len(old)
        return text

    async def raw_text(self, f: dict[str, Any]) -> str:
        """The stored bytes of a text file, decoded as UTF-8 (for exact edits and appends)."""
        data = await self.storage.get_bytes(f["s3_key"], self.max_bytes)
        return data.decode("utf-8", errors="replace")

    async def save_bytes(self, filename: str, content_type: str, data: bytes, project_id: str | None = None) -> dict[str, Any]:
        return await self.save_upload(filename, content_type, _BytesReader(data), project_id)

    async def replace_content(self, fid: str, data: bytes, content_type: str) -> dict[str, Any]:
        """Overwrite a file's object in S3 and re-index it (chunks, then embeddings in the background)."""
        if not self.storage.enabled:
            raise AppError("storage.not_configured", 503)
        f = await self.get(fid)
        if len(data) > self.max_bytes:
            raise AppError("files.too_large", 413, max_mb=self.max_bytes // (1024 * 1024))
        if not data:
            raise AppError("files.empty", 400)
        await self.storage.put_bytes(f["s3_key"], data, content_type)
        await self.db.execute(
            "UPDATE files SET size=%s, content_type=%s, status='processing', error=NULL, updated_at=now() WHERE id=%s",
            (len(data), content_type, fid),
        )
        fd, tmp = tempfile.mkstemp(prefix="lanternkeep-up-")
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        task = asyncio.create_task(self._process(fid, tmp, f["filename"], content_type))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.get(fid)

    async def rename(self, fid: str, filename: str | None, project_id: Any = ...) -> dict[str, Any]:
        sets, params = ["updated_at=now()"], []
        if filename:
            sets.append("filename=%s")
            params.append(filename)
        if project_id is not ...:
            sets.append("project_id=%s")
            params.append(project_id or None)
        await self.db.execute(f"UPDATE files SET {', '.join(sets)} WHERE id=%s", (*params, fid))
        return await self.get(fid)

    # ------------------------------------------------------------- embeddings
    async def _embedding_target(self) -> tuple[Any, str] | None:
        ref = await self.settings.get("default_embedding_model")
        if not ref:
            return None
        try:
            return await self.providers.resolve(ref)
        except AppError:
            return None

    async def embed_pending(self, batch: int = 16, max_batches: int = 50) -> int:
        target = await self._embedding_target()
        if not target:
            return 0
        provider, model = target
        done = 0
        async with self._embed_lock:
            for _ in range(max_batches):
                rows = await self.db.fetch(
                    """SELECT id, content FROM chunks
                       WHERE embedding IS NULL OR embedding_model IS DISTINCT FROM %s
                       ORDER BY id LIMIT %s""",
                    (model, batch),
                )
                if not rows:
                    break
                vecs = await llm.embed(self.http, provider, model, [r["content"][:8000] for r in rows])
                async with self.db.connection() as conn:
                    async with conn.cursor() as cur:
                        await cur.executemany(
                            "UPDATE chunks SET embedding=%s::real[], embedding_model=%s WHERE id=%s",
                            [(v, model, r["id"]) for v, r in zip(vecs, rows)],
                        )
                done += len(rows)
        return done

    async def backfill_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=60)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                await self.embed_pending()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("embedding backfill failed: %s", type(exc).__name__)

    def wake(self) -> None:
        self._wake.set()

    # ----------------------------------------------------------------- search
    async def _rerank_target(self) -> tuple[Any, str] | None:
        ref = await self.settings.get("default_rerank_model")
        if not ref:
            return None
        try:
            return await self.providers.resolve(ref)
        except AppError:
            return None

    async def search(
        self, query: str, k: int = 6, file_ids: list[str] | None = None, scope: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Hybrid search (full text + substring/trigram, plus vectors when an embedding model is
        set) fused with reciprocal rank fusion, then reranked when a rerank model is set.

        `scope` limits the files: {"project_id": str | None, "include_global": bool}. A project
        sees its own files (plus global ones if include_global); no project = global files only.
        `scope=None` searches every file."""
        query = (query or "").strip()[:500]
        if not query:
            return []
        terms = query_terms(query)
        pats = [_like_pattern(t) for t in terms] or [_like_pattern(query)]
        scope_sql = " AND c.file_id = ANY(%(fids)s)" if file_ids else ""
        pid = None
        include_global = True
        if scope is not None:
            pid = scope.get("project_id") or None
            include_global = bool(scope.get("include_global", True))
            if pid and include_global:
                scope_sql += " AND (f.project_id = %(pid)s OR f.project_id IS NULL)"
            elif pid:
                scope_sql += " AND f.project_id = %(pid)s"
            else:
                scope_sql += " AND f.project_id IS NULL"
        trgm_sel = ", word_similarity(%(q)s, c.content) AS wsim" if self.db.has_trgm else ", 0.0 AS wsim"
        trgm_where = " OR %(q)s <%% c.content" if self.db.has_trgm else ""
        params = {"q": query, "pats": pats, "fids": file_ids or [], "n": len(pats), "pid": pid}
        kw = await self.db.fetch(
            f"""SELECT * FROM (
                  SELECT c.id, c.file_id, f.filename, c.ord, c.content,
                         ts_rank_cd(c.tsv, plainto_tsquery('simple', %(q)s)) AS ts,
                         (SELECT count(*) FROM unnest(%(pats)s::text[]) p WHERE c.content ILIKE p) AS hits
                         {trgm_sel}
                  FROM chunks c JOIN files f ON f.id = c.file_id
                  WHERE (c.tsv @@ plainto_tsquery('simple', %(q)s) OR c.content ILIKE ANY(%(pats)s::text[]){trgm_where})
                  {scope_sql}
                ) s
                ORDER BY (ts + hits::float8 / %(n)s + wsim) DESC LIMIT 30""",
            params,
        )
        ranked: dict[int, dict[str, Any]] = {}
        scores: dict[int, float] = {}
        for rank, r in enumerate(kw):
            ranked[r["id"]] = r
            scores[r["id"]] = scores.get(r["id"], 0) + 1 / (60 + rank)
        target = await self._embedding_target()
        if target:
            provider, model = target
            try:
                qvec = (await llm.embed(self.http, provider, model, [query]))[0]
                vec_rows = await self.db.fetch(
                    f"""SELECT c.id, c.file_id, f.filename, c.ord, c.content,
                               lanternkeep_cosine(c.embedding, %(v)s::real[]) AS sim
                        FROM chunks c JOIN files f ON f.id = c.file_id
                        WHERE c.embedding IS NOT NULL AND c.embedding_model = %(m)s {scope_sql}
                        ORDER BY sim DESC LIMIT 30""",
                    {"v": qvec, "m": model, "fids": file_ids or [], "pid": pid},
                )
                for rank, r in enumerate(vec_rows):
                    ranked.setdefault(r["id"], r)
                    scores[r["id"]] = scores.get(r["id"], 0) + 1 / (60 + rank)
            except AppError as exc:
                log.warning("query embedding failed: %s", exc.code)
        fused = sorted(scores, key=lambda i: scores[i], reverse=True)
        rerank_scores: dict[int, float] = {}
        best = fused[:k]
        rr = await self._rerank_target() if fused else None
        if rr:
            provider, model = rr
            n_cand = int(await self.settings.get("rerank_candidates") or 20)
            cands = fused[:n_cand]
            try:
                order = await llm.rerank(
                    self.http, provider, model, query, [ranked[i]["content"][:4000] for i in cands], top_n=k
                )
                best = [cands[idx] for idx, _ in order]
                rerank_scores = {cands[idx]: sc for idx, sc in order}
            except AppError as exc:  # graceful fallback: keep the hybrid order
                log.warning("rerank failed, using hybrid order: %s", exc.code)
        out = []
        for i in best:
            item = {
                "file_id": ranked[i]["file_id"],
                "filename": ranked[i]["filename"],
                "chunk": ranked[i]["ord"],
                "score": round(scores[i], 5),
                "text": ranked[i]["content"][:1500],
            }
            if i in rerank_scores:
                item["rerank_score"] = round(rerank_scores[i], 5)
            out.append(item)
        return out

    # ----------------------------------------------------------- attachments
    async def attached(self, conversation_id: str) -> list[dict[str, Any]]:
        return await self.db.fetch(
            """SELECT f.id, f.filename, f.status, f.char_count FROM conversation_files cf
               JOIN files f ON f.id = cf.file_id WHERE cf.conversation_id=%s ORDER BY f.filename""",
            (conversation_id,),
        )

    async def attach(self, conversation_id: str, fid: str) -> None:
        await self.get(fid)
        await self.db.execute(
            "INSERT INTO conversation_files (conversation_id, file_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
            (conversation_id, fid),
        )

    async def detach(self, conversation_id: str, fid: str) -> None:
        await self.db.execute(
            "DELETE FROM conversation_files WHERE conversation_id=%s AND file_id=%s", (conversation_id, fid)
        )

    async def attached_context(self, conversation_id: str, max_chars: int = 24000) -> str:
        files = await self.attached(conversation_id)
        if not files:
            return ""
        per = max(1000, max_chars // len(files))
        parts: list[str] = []
        for f in files:
            rows = await self.db.fetch(
                "SELECT content FROM chunks WHERE file_id=%s ORDER BY ord", (f["id"],)
            )
            text = ""
            for r in rows:
                if len(text) >= per:
                    break
                text += r["content"] + "\n"
            truncated = " (truncated)" if f["char_count"] > len(text) else ""
            parts.append(f'<file name="{f["filename"]}" id="{f["id"]}"{truncated}>\n{text[:per]}\n</file>')
        return "\n".join(parts)
