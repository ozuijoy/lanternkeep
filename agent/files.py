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
from . import paths as P
from psycopg.errors import UniqueViolation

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
FILE_COLS = ("f.id, f.filename, f.path, f.content_type, f.size, f.status, f.char_count, f.created_at, f.updated_at, "
             "f.project_id, f.s3_key")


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
    async def save_upload(
        self, filename: str, content_type: str, stream: Any, project_id: str | None = None, folder: str = "",
        on_conflict: str = "rename",
    ) -> dict[str, Any]:
        """`stream` is a file-like object with async `read(n)` (Starlette UploadFile).

        `filename` may carry a relative path ("sub/dir/a.txt", as a browser sends for a dropped
        folder); it is placed under `folder`, and missing folders are created. When the name is
        taken, on_conflict="rename" keeps both (" (2)" is added), "error" raises files.name_taken."""
        if not self.storage.enabled:
            raise AppError("storage.not_configured", 503)
        project_id = project_id or None
        if project_id and not await self.db.fetchval("SELECT 1 FROM projects WHERE id=%s", (project_id,)):
            raise AppError("projects.not_found", 404)
        rel_folder, name = P.sanitize_upload(filename or "file")
        folder = P.norm_folder(P.join(P.norm_folder(folder), rel_folder) if rel_folder else folder)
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
            await self.ensure_folder(project_id, folder)
            if on_conflict != "rename" and not await self.name_free(project_id, folder, name):
                raise AppError("files.name_taken", 409, name=P.join(folder, name))
            fid = uuid.uuid4().hex
            key = self.storage.key_for(fid)
            with open(tmp, "rb") as f:
                await self.storage.upload_fileobj(f, key, content_type)
            final = await self._insert_file(fid, project_id, folder, name, content_type, size, key, on_conflict)
        except BaseException:
            os.unlink(tmp)
            raise
        task = asyncio.create_task(self._process(fid, tmp, final, content_type))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.get(fid)

    async def _insert_file(self, fid: str, project_id: str | None, folder: str, name: str, content_type: str,
                           size: int, key: str, on_conflict: str) -> str:
        """Insert the row under the first free name (or raise files.name_taken)."""
        cand = name
        for n in range(2, 1000):
            if await self.name_free(project_id, folder, cand):
                try:
                    await self.db.execute(
                        "INSERT INTO files (id, filename, path, content_type, size, s3_key, status, project_id) "
                        "VALUES (%s,%s,%s,%s,%s,%s,'processing',%s)",
                        (fid, cand, folder, content_type, size, key, project_id),
                    )
                    return cand
                except UniqueViolation:
                    pass  # raced with another insert: try the next name
            if on_conflict != "rename":
                break
            cand = P.variant(name, n)
        try:
            await self.storage.delete(key)
        except AppError:
            pass
        raise AppError("files.name_taken", 409, name=P.join(folder, name))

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

    # ------------------------------------------------------------------ folders
    async def name_free(self, project_id: str | None, folder: str, name: str, exclude_id: str | None = None) -> bool:
        """No file and no folder named `name` in `folder` of this scope."""
        row = await self.db.fetchrow(
            """SELECT
                 EXISTS (SELECT 1 FROM files WHERE COALESCE(project_id,'')=%s AND path=%s AND filename=%s AND id <> %s) AS f,
                 EXISTS (SELECT 1 FROM folders WHERE COALESCE(project_id,'')=%s AND path=%s) AS d""",
            (project_id or "", folder, name, exclude_id or "", project_id or "", P.join(folder, name)),
        )
        return not (row and (row["f"] or row["d"]))

    async def free_name(self, project_id: str | None, folder: str, name: str) -> str:
        cand, n = name, 2
        while not await self.name_free(project_id, folder, cand):
            cand = P.variant(name, n)
            n += 1
        return cand

    async def folder_exists(self, project_id: str | None, path: str) -> bool:
        if not path:
            return True
        return bool(await self.db.fetchval(
            "SELECT 1 FROM folders WHERE COALESCE(project_id,'')=%s AND path=%s", (project_id or "", path)))

    async def ensure_folder(self, project_id: str | None, path: str) -> list[str]:
        """Create `path` and its missing ancestors (like mkdir -p). Returns the folders created.
        A file with the same name as one of the folders is an error (files.name_taken)."""
        created: list[str] = []
        for anc in P.ancestors(path):
            if await self.folder_exists(project_id, anc):
                continue
            if await self.db.fetchval(
                "SELECT 1 FROM files WHERE COALESCE(project_id,'')=%s AND path=%s AND filename=%s",
                (project_id or "", P.parent(anc), P.basename(anc)),
            ):
                raise AppError("files.name_taken", 409, name=anc)
            n = await self.db.execute(
                "INSERT INTO folders (project_id, path) VALUES (%s,%s) ON CONFLICT DO NOTHING", (project_id, anc))
            if n:
                created.append(anc)
        return created

    async def create_folder(self, project_id: str | None, path: Any) -> dict[str, Any]:
        project_id = project_id or None
        await self._check_project(project_id)
        path = P.norm_folder(path)
        if not path:
            raise AppError("files.bad_path", 400, path="")
        created = await self.ensure_folder(project_id, path)
        return {"path": path, "project_id": project_id, "created": bool(created)}

    async def folders(self, project_id: str | None) -> list[dict[str, Any]]:
        return await self.db.fetch(
            "SELECT path, project_id, created_at FROM folders WHERE COALESCE(project_id,'')=%s ORDER BY path",
            (project_id or "",),
        )

    async def move_folder(self, project_id: str | None, path: Any, new_path: Any) -> dict[str, Any]:
        """Rename or move a folder (with everything inside) within its scope."""
        project_id = project_id or None
        path, new_path = P.norm_folder(path), P.norm_folder(new_path)
        if not path or not new_path:
            raise AppError("files.bad_path", 400, path=new_path)
        if not await self.folder_exists(project_id, path):
            raise AppError("files.folder_not_found", 404, path=path)
        if new_path == path:
            return {"path": path, "project_id": project_id}
        if P.is_within(new_path, path):
            raise AppError("files.move_into_itself", 400, path=path)
        deepest = await self.db.fetchval(
            "SELECT max(array_length(string_to_array(path, '/'), 1)) FROM folders "
            "WHERE COALESCE(project_id,'')=%s AND (path=%s OR path LIKE %s)",
            (project_id or "", path, P.like_prefix(path)),
        ) or 1
        if deepest - len(path.split("/")) + len(new_path.split("/")) > P.MAX_DEPTH:
            raise AppError("files.path_too_deep", 400, max=P.MAX_DEPTH)
        if not await self.name_free(project_id, P.parent(new_path), P.basename(new_path)):
            raise AppError("files.name_taken", 409, name=new_path)
        await self.ensure_folder(project_id, P.parent(new_path))
        scope = project_id or ""
        like = P.like_prefix(path)
        n = len(path) + 1
        async with self.db.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    """UPDATE folders SET path = CASE WHEN path=%s THEN %s ELSE %s || '/' || substr(path, %s) END
                       WHERE COALESCE(project_id,'')=%s AND (path=%s OR path LIKE %s)""",
                    (path, new_path, new_path, n + 1, scope, path, like),
                )
                await conn.execute(
                    """UPDATE files SET path = CASE WHEN path=%s THEN %s ELSE %s || '/' || substr(path, %s) END,
                              updated_at=now()
                       WHERE COALESCE(project_id,'')=%s AND (path=%s OR path LIKE %s)""",
                    (path, new_path, new_path, n + 1, scope, path, like),
                )
        return {"path": new_path, "project_id": project_id}

    async def delete_folder(self, project_id: str | None, path: Any) -> dict[str, int]:
        """Delete a folder, its sub-folders and every file inside (objects and index)."""
        project_id = project_id or None
        path = P.norm_folder(path)
        if not path:
            raise AppError("files.bad_path", 400, path="")
        if not await self.folder_exists(project_id, path):
            raise AppError("files.folder_not_found", 404, path=path)
        rows = await self.files_within(project_id, path)
        for f in rows:
            if self.storage.enabled:
                try:
                    await self.storage.delete(f["s3_key"])
                except AppError:
                    log.warning("could not delete object of file %s", f["id"])
            await self.db.execute("DELETE FROM files WHERE id=%s", (f["id"],))
        n = await self.db.execute(
            "DELETE FROM folders WHERE COALESCE(project_id,'')=%s AND (path=%s OR path LIKE %s)",
            (project_id or "", path, P.like_prefix(path)),
        )
        return {"deleted_files": len(rows), "deleted_folders": n}

    async def files_within(self, project_id: str | None, folder: str) -> list[dict[str, Any]]:
        """Every file in `folder` (recursively; '' = the whole scope), ordered by path."""
        if folder:
            return await self.db.fetch(
                f"SELECT {FILE_COLS} FROM files f WHERE COALESCE(f.project_id,'')=%s AND (f.path=%s OR f.path LIKE %s) "
                "ORDER BY f.path, f.filename", (project_id or "", folder, P.like_prefix(folder)))
        return await self.db.fetch(
            f"SELECT {FILE_COLS} FROM files f WHERE COALESCE(f.project_id,'')=%s ORDER BY f.path, f.filename",
            (project_id or "",))

    async def folders_within(self, project_id: str | None, folder: str) -> list[str]:
        if folder:
            rows = await self.db.fetch(
                "SELECT path FROM folders WHERE COALESCE(project_id,'')=%s AND (path=%s OR path LIKE %s) ORDER BY path",
                (project_id or "", folder, P.like_prefix(folder)))
        else:
            rows = await self.db.fetch(
                "SELECT path FROM folders WHERE COALESCE(project_id,'')=%s ORDER BY path", (project_id or "",))
        return [r["path"] for r in rows]

    async def _check_project(self, project_id: str | None) -> None:
        if project_id and not await self.db.fetchval("SELECT 1 FROM projects WHERE id=%s", (project_id,)):
            raise AppError("projects.not_found", 404)

    # ------------------------------------------------------------------ CRUD
    async def list(self, project_id: str | None = None, only_global: bool = False) -> list[dict[str, Any]]:
        where, params = "", None
        if project_id:
            where, params = "WHERE f.project_id = %s", (project_id,)
        elif only_global:
            where = "WHERE f.project_id IS NULL"
        return await self.db.fetch(
            f"""SELECT f.id, f.filename, f.path, f.content_type, f.size, f.status, f.error, f.char_count, f.created_at,
                       f.updated_at, f.project_id, coalesce(c.n, 0) AS chunks, coalesce(c.e, 0) AS embedded
               FROM files f
               LEFT JOIN LATERAL (SELECT count(*) AS n, count(ch.embedding) AS e FROM chunks ch WHERE ch.file_id = f.id) c
                 ON true
               {where} ORDER BY f.path, f.filename""",
            params,
        )

    async def tree(self, project_id: str | None) -> dict[str, Any]:
        """One scope's folders (empty ones included) and files, for the file browser."""
        files = await self.list(project_id=project_id, only_global=not project_id)
        return {"project_id": project_id or None, "folders": [r["path"] for r in await self.folders(project_id)],
                "files": files}

    async def get(self, fid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(
            "SELECT id, filename, path, content_type, size, status, error, char_count, created_at, updated_at, s3_key, "
            "project_id FROM files WHERE id=%s",
            (fid,),
        )
        if not row:
            raise AppError("files.not_found", 404)
        return row

    async def relocate(self, fid: str, project_id: Any = ..., folder: Any = ..., filename: Any = ...,
                       on_conflict: str = "error") -> dict[str, Any]:
        """Move a file to another scope and/or folder, and/or rename it. Missing folders are
        created. A taken name raises files.name_taken (or, with on_conflict="rename", gets " (2)")."""
        f = await self.get(fid)
        pid = f["project_id"] if project_id is ... else (project_id or None)
        if pid != f["project_id"]:
            await self._check_project(pid)
        dest = f["path"] if folder is ... else P.norm_folder(folder)
        name = f["filename"] if filename is ... or not filename else P.norm_name(filename)
        if (pid, dest, name) == (f["project_id"], f["path"], f["filename"]):
            return f
        await self.ensure_folder(pid, dest)
        if not await self.name_free(pid, dest, name, exclude_id=fid):
            if on_conflict != "rename":
                raise AppError("files.name_taken", 409, name=P.join(dest, name))
            name = await self.free_name(pid, dest, name)
        try:
            await self.db.execute(
                "UPDATE files SET project_id=%s, path=%s, filename=%s, updated_at=now() WHERE id=%s",
                (pid, dest, name, fid),
            )
        except UniqueViolation as exc:
            raise AppError("files.name_taken", 409, name=P.join(dest, name)) from exc
        return await self.get(fid)

    async def move(self, fid: str, project_id: str | None) -> dict[str, Any]:
        """Move a file into a project's scope, or make it global (project_id None/""), keeping its folder."""
        row = await self.relocate(fid, project_id=project_id or None)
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

    async def adopt_into_global(self, project_id: str) -> int:
        """Before a project is deleted with "keep files": make its folders and files global,
        renaming a file whose path is already taken among the global files."""
        moved = 0
        for d in await self.folders(project_id):
            await self.ensure_folder(None, d["path"])
        for f in await self.files_within(project_id, ""):
            await self.relocate(f["id"], project_id=None, on_conflict="rename")
            moved += 1
        return moved

    # ------------------------------------------------------ model file tools
    async def visible(self, scope: dict[str, Any] | None, name_filter: str = "", limit: int = 500,
                      folder: str | None = None, recursive: bool = True) -> list[dict[str, Any]]:
        """Files a conversation may see, optionally only inside `folder` (recursively or not)."""
        where, params = scope_where(scope)
        if name_filter:
            where += " AND (f.filename ILIKE %s OR f.path ILIKE %s)"
            params += [_like_pattern(name_filter), _like_pattern(name_filter)]
        if folder:
            if recursive:
                where += " AND (f.path = %s OR f.path LIKE %s)"
                params += [folder, P.like_prefix(folder)]
            else:
                where += " AND f.path = %s"
                params.append(folder)
        elif folder == "" and not recursive:
            where += " AND f.path = ''"
        params.append(limit)
        return await self.db.fetch(
            f"""SELECT {FILE_COLS} FROM files f WHERE {where}
                ORDER BY (f.project_id IS NULL), f.path, f.filename LIMIT %s""",
            params,
        )

    async def visible_folders(self, scope: dict[str, Any] | None) -> list[dict[str, Any]]:
        where, params = scope_where(scope, alias="d")
        return await self.db.fetch(
            f"SELECT d.path, d.project_id FROM folders d WHERE {where} ORDER BY (d.project_id IS NULL), d.path", params)

    async def resolve(self, ref: str, scope: dict[str, Any] | None) -> dict[str, Any]:
        """A file by id or path ("notes/2026/a.md", or a bare name) among the files `scope` can see.
        A project's own file wins over a global file with the same path. A bare name that is not
        in the root matches when exactly one visible file has that name (files.ambiguous otherwise)."""
        ref = str(ref or "").strip()
        if not ref:
            raise AppError("files.not_found", 404)
        where, params = scope_where(scope)
        row = await self.db.fetchrow(f"SELECT {FILE_COLS} FROM files f WHERE {where} AND f.id = %s", [*params, ref])
        if row:
            return row
        try:
            folder, name = P.split(ref)
        except AppError as exc:
            raise AppError("files.not_found", 404) from exc
        rows = await self.db.fetch(
            f"""SELECT {FILE_COLS} FROM files f WHERE {where} AND f.path = %s AND f.filename = %s
                ORDER BY (f.project_id IS NULL) LIMIT 1""",
            [*params, folder, name],
        )
        if rows:
            return rows[0]
        if not folder:
            rows = await self.db.fetch(
                f"SELECT {FILE_COLS} FROM files f WHERE {where} AND f.filename = %s ORDER BY (f.project_id IS NULL), f.path LIMIT 6",
                [*params, name],
            )
            if len(rows) == 1:
                return rows[0]
            if rows:
                raise AppError("files.ambiguous", 409, name=name,
                               candidates=", ".join(P.join(r["path"], r["filename"]) for r in rows))
        raise AppError("files.not_found", 404)

    async def find_in(self, name: str, project_id: str | None, folder: str = "") -> dict[str, Any] | None:
        """The file at exactly this folder + name in one scope (a project's files, or global files)."""
        return await self.db.fetchrow(
            f"SELECT {FILE_COLS} FROM files f WHERE COALESCE(f.project_id,'')=%s AND f.path=%s AND f.filename=%s",
            (project_id or "", folder, name),
        )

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

    async def save_bytes(self, filename: str, content_type: str, data: bytes, project_id: str | None = None,
                         folder: str = "", on_conflict: str = "rename") -> dict[str, Any]:
        return await self.save_upload(filename, content_type, _BytesReader(data), project_id, folder, on_conflict)

    async def restore_file(self, fid: str, project_id: str | None, folder: str, name: str, content_type: str,
                           data: bytes) -> dict[str, Any]:
        """Re-create a deleted file under its old id (undo). Its scope or name may have to change:
        a deleted project's file becomes global, a taken name gets " (2)"."""
        if project_id and not await self.db.fetchval("SELECT 1 FROM projects WHERE id=%s", (project_id,)):
            project_id = None
        folder = P.norm_folder(folder)
        await self.ensure_folder(project_id, folder)
        key = self.storage.key_for(fid)
        content_type = content_type or "application/octet-stream"
        await self.storage.put_bytes(key, data, content_type)
        final = await self._insert_file(fid, project_id, folder, name, content_type, len(data), key, "rename")
        fd, tmp = tempfile.mkstemp(prefix="lanternkeep-up-")
        with os.fdopen(fd, "wb") as out:
            out.write(data)
        task = asyncio.create_task(self._process(fid, tmp, final, content_type))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await self.get(fid)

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
                  SELECT c.id, c.file_id, f.filename, f.path, c.ord, c.content,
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
                    f"""SELECT c.id, c.file_id, f.filename, f.path, c.ord, c.content,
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
                "path": P.join(ranked[i]["path"], ranked[i]["filename"]),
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
            """SELECT f.id, f.filename, f.path, f.status, f.char_count, f.project_id FROM conversation_files cf
               JOIN files f ON f.id = cf.file_id WHERE cf.conversation_id=%s ORDER BY f.path, f.filename""",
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
            parts.append(f'<file path="{P.join(f["path"], f["filename"])}" id="{f["id"]}"{truncated}>\n{text[:per]}\n</file>')
        return "\n".join(parts)
