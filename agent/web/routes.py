"""HTTP API routes."""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .. import backup
from ..auth import SESSION_COOKIE, check_password, client_ip, cookie_secure
from ..chat import HISTORY_CHAR_BUDGET
from ..errors import AppError
from ..providers import infer_tags, model_ref
from ..tools import search_config
from ..tools import web as webtools
from ..services import Services

router = APIRouter()


def S(request: Request) -> Services:
    return request.app.state.svc


def ok(**extra: Any) -> dict[str, Any]:
    return {"ok": True, **extra}


# ----------------------------------------------------------------- pages / health
@router.get("/healthz")
async def healthz(request: Request) -> JSONResponse:
    svc = S(request)
    db_ok = svc.db_ready and await svc.db.ping()
    return JSONResponse(
        {"ok": True, "db": "ok" if db_ok else ("connecting" if svc.cfg.database_url else "not_configured"),
         "storage": "configured" if svc.storage.enabled else "not_configured"},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/")
async def index(request: Request) -> Response:
    return request.app.state.assets.response(request, "index.html", "no-cache")


@router.get("/login")
async def login_page(request: Request) -> Response:
    if request.state.authed:
        return RedirectResponse("/", status_code=303)
    return request.app.state.assets.response(request, "login.html", "no-cache")


# ----------------------------------------------------------------- i18n
@router.get("/api/i18n/locales")
async def locales(request: Request) -> dict[str, Any]:
    from .app import request_locale

    svc = S(request)
    return {
        "locales": svc.locales.list(),
        "fallback": svc.locales.fallback,
        "current": await request_locale(request),
    }


@router.get("/api/i18n/strings/{code}")
async def locale_strings(code: str, request: Request) -> Response:
    """A locale's strings, with an ETag so a reload revalidates with a 304 instead of re-downloading."""
    import hashlib

    svc = S(request)
    real = svc.locales.resolve(code) or svc.locales.fallback
    body = json.dumps({"code": real, "dir": svc.locales.dir_of(real), "strings": svc.locales.strings(real)},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = '"' + hashlib.sha256(body).hexdigest()[:16] + '"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)


class LocaleBody(BaseModel):
    code: str = Field(max_length=40)


@router.put("/api/locale")
async def set_locale(body: LocaleBody, request: Request) -> JSONResponse:
    svc = S(request)
    code = svc.locales.resolve(body.code)
    if not code:
        raise AppError("i18n.unknown_locale", 400)
    if request.state.authed and svc.db_ready:
        await svc.settings.update({"ui_locale": code})
    resp = JSONResponse(ok(code=code))
    resp.set_cookie("lang", code, max_age=3600 * 24 * 365, samesite="lax", secure=cookie_secure(request, svc.cfg), path="/")
    return resp


# ----------------------------------------------------------------- auth
class LoginBody(BaseModel):
    password: str = Field(max_length=1000)


@router.post("/api/login")
async def login(body: LoginBody, request: Request) -> JSONResponse:
    svc = S(request)
    if not svc.cfg.app_password:
        raise AppError("auth.not_configured", 503)
    ip = client_ip(request, svc.cfg)
    wait = svc.limiter.retry_after(ip)
    if wait:
        raise AppError("auth.rate_limited", 429, seconds=wait)
    if not check_password(svc.cfg, body.password):
        svc.limiter.fail(ip)
        raise AppError("auth.invalid_password", 401)
    svc.limiter.success(ip)
    resp = JSONResponse(ok())
    resp.set_cookie(
        SESSION_COOKIE, svc.signer.issue(), max_age=svc.cfg.session_ttl_hours * 3600, httponly=True,
        secure=cookie_secure(request, svc.cfg), samesite="lax", path="/",
    )
    return resp


@router.post("/api/logout")
async def logout(request: Request) -> JSONResponse:
    resp = JSONResponse(ok())
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


@router.get("/api/session")
async def session(request: Request) -> dict[str, Any]:
    return {"authenticated": bool(request.state.authed)}


@router.get("/api/status")
async def status(request: Request) -> dict[str, Any]:
    svc = S(request)
    return {
        "db": svc.db_ready,
        "storage": svc.storage.enabled,
        "encryption": svc.crypto.enabled,
        "max_upload_mb": svc.cfg.max_upload_mb,
        "has_trgm": svc.db.has_trgm,
        "history_chars": HISTORY_CHAR_BUDGET,
    }


# ----------------------------------------------------------------- settings
@router.get("/api/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    return await S(request).settings.all_public()


@router.patch("/api/settings")
async def patch_settings(request: Request) -> dict[str, Any]:
    svc = S(request)
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    await svc.settings.update(body)
    if "default_embedding_model" in body:
        svc.files.wake()
    return await svc.settings.all_public()


async def _json(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError as exc:
        raise AppError("request.invalid", 400) from exc


# ----------------------------------------------------------------- providers / models
class ProviderBody(BaseModel):
    name: str = Field(max_length=100)
    base_url: str = Field(max_length=500)
    api_key: str = Field(default="", max_length=4000)
    models: list[str] | str | None = None


@router.get("/api/providers")
async def list_providers(request: Request) -> list[dict[str, Any]]:
    store = S(request).providers
    tags = await store.tags_map()
    return [p.public(tags) for p in await store.list()]


@router.post("/api/providers")
async def create_provider(body: ProviderBody, request: Request) -> dict[str, Any]:
    store = S(request).providers
    p = await store.create(body.name, body.base_url, body.api_key, body.models)
    return p.public(await store.tags_map())


@router.patch("/api/providers/{pid}")
async def update_provider(pid: str, request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    store = S(request).providers
    return (await store.update(pid, body)).public(await store.tags_map())


class TagBody(BaseModel):
    model: str = Field(max_length=200)
    tags: list[str] | None = None  # null = reset to the guess from the model name


@router.put("/api/providers/{pid}/tags")
async def set_model_tags(pid: str, body: TagBody, request: Request) -> dict[str, Any]:
    tags = await S(request).providers.set_tags(pid, body.model, body.tags)
    return {"model": body.model, "tags": tags, "inferred": body.tags is None}


@router.delete("/api/providers/{pid}")
async def delete_provider(pid: str, request: Request) -> dict[str, Any]:
    await S(request).providers.delete(pid)
    return ok()


@router.post("/api/providers/{pid}/models/fetch")
async def fetch_models(pid: str, request: Request) -> dict[str, Any]:
    return {"models": await S(request).providers.fetch_models(pid)}


@router.get("/api/models")
async def models(request: Request) -> list[dict[str, Any]]:
    store = S(request).providers
    tags = await store.tags_map()
    out = []
    for p in await store.list():
        for m in p.models:
            out.append({"ref": model_ref(p.id, m), "provider": p.name, "provider_id": p.id, "model": m,
                        "tags": tags.get((p.id, m), infer_tags(m)), "inferred": (p.id, m) not in tags})
    return out


# ----------------------------------------------------------------- conversations
class ConversationBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    system_prompt: str | None = Field(default=None, max_length=100_000)
    model: str | None = Field(default=None, max_length=400)
    project_id: str | None = Field(default=None, max_length=64)
    mode: str | None = Field(default=None, max_length=10)
    profile_id: str | None = Field(default=None, max_length=64)


@router.get("/api/conversations")
async def list_conversations(request: Request, q: str = "", project: str = "") -> list[dict[str, Any]]:
    return await S(request).conversations.list(q[:200], project_id=project[:64] or None)


@router.post("/api/conversations")
async def create_conversation(body: ConversationBody, request: Request) -> dict[str, Any]:
    return await S(request).conversations.create(body.title or "", body.system_prompt or "", body.model or "", body.project_id,
                                                 body.mode or "build", body.profile_id)


@router.get("/api/conversations/{cid}")
async def get_conversation(cid: str, request: Request) -> dict[str, Any]:
    return await S(request).conversations.get_full(cid)


@router.patch("/api/conversations/{cid}")
async def update_conversation(cid: str, body: ConversationBody, request: Request) -> dict[str, Any]:
    return await S(request).conversations.update(cid, body.model_dump(exclude_unset=True))


@router.delete("/api/conversations/{cid}")
async def delete_conversation(cid: str, request: Request) -> dict[str, Any]:
    await S(request).conversations.delete(cid)
    return ok()


class MessageBody(BaseModel):
    content: str = Field(default="", max_length=200_000)
    model: str | None = Field(default=None, max_length=400)  # answer this turn with another model
    images: list[str] | None = Field(default=None, max_length=8)  # ids from POST /api/images


@router.post("/api/conversations/{cid}/messages")
async def send_message(cid: str, body: MessageBody, request: Request) -> dict[str, Any]:
    gid = await S(request).engine.start(cid, body.content, model=body.model, images=body.images)
    return {"generation_id": gid}


class RerunBody(BaseModel):
    content: str | None = Field(default=None, max_length=200_000)
    model: str | None = Field(default=None, max_length=400)


@router.post("/api/conversations/{cid}/messages/{mid}/rerun")
async def rerun_message(cid: str, mid: int, body: RerunBody, request: Request) -> dict[str, Any]:
    """Regenerate the answer to a user message (no content), or edit it and resend (content). The
    replaced version is kept (see /versions)."""
    return {"generation_id": await S(request).engine.rerun(cid, mid, body.content, body.model)}


class VersionBody(BaseModel):
    message_id: int
    index: int


@router.post("/api/conversations/{cid}/versions")
async def switch_version(cid: str, body: VersionBody, request: Request) -> dict[str, Any]:
    """Show another version (1-based) of the answer to a user message; returns the conversation."""
    return await S(request).engine.switch_version(cid, body.message_id, body.index)


@router.post("/api/conversations/{cid}/compact")
async def compact_conversation(cid: str, request: Request) -> dict[str, Any]:
    """Summarize everything so far (the originals stay); later requests send the summary instead."""
    return {"message": await S(request).engine.compact_now(cid)}


@router.post("/api/conversations/{cid}/turns/{mid}/undo")
async def undo_turn(cid: str, mid: int, request: Request) -> dict[str, Any]:
    """Revert every file change the agent made while answering user message `mid`."""
    svc = S(request)
    await svc.conversations.get_meta(cid)
    if await svc.db.fetchrow(
            "SELECT 1 FROM generations WHERE conversation_id=%s AND status IN ('running','waiting_approval')", (cid,)):
        raise AppError("chat.busy", 409)
    if not svc.storage.enabled:
        raise AppError("storage.not_configured", 503)
    return await svc.changes.undo_turn(cid, mid)


@router.get("/api/search/messages")
async def search_messages(request: Request, q: str = "", limit: int = 30) -> list[dict[str, Any]]:
    return await S(request).conversations.search_messages(q[:200], limit)


class ForkBody(BaseModel):
    message_id: int


@router.post("/api/conversations/{cid}/fork")
async def fork_conversation(cid: str, body: ForkBody, request: Request) -> dict[str, Any]:
    return await S(request).conversations.fork(cid, body.message_id)


@router.get("/api/conversations/{cid}/export")
async def export_conversation(cid: str, request: Request, format: str = "md") -> Response:
    if format not in ("md", "json"):
        raise AppError("request.invalid", 400)
    from .app import request_locale

    svc = S(request)
    locale = await request_locale(request)
    text, name = await svc.conversations.export(cid, format, lambda k, **kw: svc.locales.t(locale, k, **kw))
    return Response(text, media_type="application/json" if format == "json" else "text/markdown; charset=utf-8",
                    headers={"Content-Disposition": content_disposition(name)})


@router.get("/api/generations/{gid}/events")
async def generation_events(gid: str, request: Request) -> StreamingResponse:
    svc = S(request)
    stream = svc.engine.events(gid)
    first = await stream.__anext__()  # raises AppError (404) before the response starts

    async def gen():
        yield _sse(first)
        async for ev in stream:
            if await request.is_disconnected():
                break
            yield ": ping\n\n" if ev is None else _sse(ev)

    return StreamingResponse(
        gen(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


def _sse(ev: dict[str, Any]) -> str:
    return f"event: {ev['type']}\ndata: {json.dumps(jsonable_encoder(ev), ensure_ascii=False)}\n\n"


@router.post("/api/generations/{gid}/stop")
async def stop_generation(gid: str, request: Request) -> dict[str, Any]:
    await S(request).engine.stop(gid)
    return ok()


class DecisionBody(BaseModel):
    approve: bool
    content: str | None = Field(default=None, max_length=2000)


@router.post("/api/approvals/{aid}")
async def decide(aid: str, body: DecisionBody, request: Request) -> dict[str, Any]:
    return await S(request).engine.decide(aid, body.approve, body.content)


@router.get("/api/approvals/{aid}/preview")
async def approval_preview(aid: str, request: Request) -> dict[str, Any]:
    """For a pending file_write (overwrite/append) or file_edit approval: the change it would make,
    as a unified diff against the file as stored now."""
    import difflib

    from ..tools import kb

    svc = S(request)
    ap = await svc.db.fetchrow("SELECT * FROM tool_approvals WHERE id=%s", (aid,))
    if not ap:
        raise AppError("approval.not_found", 404)
    args = ap["arguments"] or {}
    if ap["tool_name"] not in ("file_write", "file_edit") or not svc.storage.enabled:
        return {"diff": None}
    conv = await svc.conversations.get_meta(ap["conversation_id"])
    project = await svc.projects.maybe(conv.get("project_id"))
    ctx = {"project": project}
    try:
        if ap["tool_name"] == "file_write":
            folder, name = kb.clean_path(args.get("name"))
            f = await svc.files.find_in(name, kb.own_project(ctx), folder)
        else:
            f = await svc.files.resolve(str(args.get("file") or ""), kb.scope_of(ctx))
    except (kb.ToolError, AppError):
        return {"diff": None}
    if not f or not kb.is_text_file(f):
        return {"diff": None}
    old = await svc.files.raw_text(f)
    if ap["tool_name"] == "file_write":
        content = str(args.get("content") or "")
        new = content if args.get("mode") == "overwrite" else old + content
    else:
        o, n = str(args.get("old_string") or ""), str(args.get("new_string") or "")
        if not o or o not in old:
            return {"diff": None}
        new = old.replace(o, n) if args.get("replace_all") else old.replace(o, n, 1)
    path = kb.full_path(f)
    lines = list(difflib.unified_diff(old.splitlines(), new.splitlines(), "a/" + path, "b/" + path, lineterm="", n=3))
    if len(lines) > 3000:
        lines = lines[:3000] + ["..."]
    return {"diff": "\n".join(lines), "path": path}


@router.get("/api/approvals")
async def pending_approvals(request: Request) -> list[dict[str, Any]]:
    return await S(request).db.fetch(
        "SELECT * FROM tool_approvals WHERE status='pending' ORDER BY created_at"
    )


class AttachBody(BaseModel):
    file_id: str = Field(max_length=64)


@router.post("/api/conversations/{cid}/files")
async def attach_file(cid: str, body: AttachBody, request: Request) -> list[dict[str, Any]]:
    svc = S(request)
    await svc.conversations.get_meta(cid)
    await svc.files.attach(cid, body.file_id)
    return await svc.files.attached(cid)


@router.delete("/api/conversations/{cid}/files/{fid}")
async def detach_file(cid: str, fid: str, request: Request) -> list[dict[str, Any]]:
    svc = S(request)
    await svc.files.detach(cid, fid)
    return await svc.files.attached(cid)


# ----------------------------------------------------------------- memories
class MemoryBody(BaseModel):
    content: str = Field(max_length=2000)


@router.get("/api/memories")
async def list_memories(request: Request) -> list[dict[str, Any]]:
    return await S(request).memories.list()


@router.post("/api/memories")
async def add_memory(body: MemoryBody, request: Request) -> dict[str, Any]:
    return await S(request).memories.add(body.content)


@router.patch("/api/memories/{mid}")
async def update_memory(mid: int, body: MemoryBody, request: Request) -> dict[str, Any]:
    await S(request).memories.update(mid, body.content)
    return ok()


@router.delete("/api/memories/{mid}")
async def delete_memory(mid: int, request: Request) -> dict[str, Any]:
    if not await S(request).memories.delete(mid):
        raise AppError("memory.not_found", 404)
    return ok()


# ----------------------------------------------------------------- MCP
class MCPBody(BaseModel):
    name: str = Field(max_length=40)
    url: str = Field(max_length=1000)
    transport: str = "http"
    bearer: str = Field(default="", max_length=4000)


@router.get("/api/mcp")
async def list_mcp(request: Request) -> list[dict[str, Any]]:
    return await S(request).mcp.list()


@router.post("/api/mcp")
async def create_mcp(body: MCPBody, request: Request) -> dict[str, Any]:
    return await S(request).mcp.create(body.name, body.url, body.transport, body.bearer)


@router.patch("/api/mcp/{sid}")
async def update_mcp(sid: str, request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return await S(request).mcp.update(sid, body)


@router.delete("/api/mcp/{sid}")
async def delete_mcp(sid: str, request: Request) -> dict[str, Any]:
    await S(request).mcp.delete(sid)
    return ok()


@router.post("/api/mcp/{sid}/refresh")
async def refresh_mcp(sid: str, request: Request) -> dict[str, Any]:
    svc = S(request)
    await svc.mcp.refresh_tools(sid)
    return next(s for s in await svc.mcp.list() if s["id"] == sid)


# ----------------------------------------------------------------- files
def content_disposition(name: str) -> str:
    """attachment with an ASCII fallback and the exact UTF-8 name (RFC 6266 / RFC 5987)."""
    from urllib.parse import quote

    fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\;' else "_" for c in name) or "download"
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def _scope_id(request: Request, scope: str | None) -> str | None:
    """'global' / '' -> None (global files); otherwise an existing project id."""
    scope = (scope or "")[:64]
    if scope in ("", "global"):
        return None
    await S(request).projects.get(scope)
    return scope


@router.get("/api/files")
async def list_files(request: Request, project: str = "") -> list[dict[str, Any]]:
    project = project[:64]
    return await S(request).files.list(project_id=project if project not in ("", "global") else None,
                                       only_global=project == "global")


@router.get("/api/files/tree")
async def file_tree(request: Request, scope: str = "global") -> dict[str, Any]:
    return await S(request).files.tree(await _scope_id(request, scope))


class FolderBody(BaseModel):
    scope: str = Field(default="global", max_length=64)
    path: str = Field(max_length=1024)
    new_path: str | None = Field(default=None, max_length=1024)


@router.post("/api/folders")
async def create_folder(body: FolderBody, request: Request) -> dict[str, Any]:
    return await S(request).files.create_folder(await _scope_id(request, body.scope), body.path)


@router.patch("/api/folders")
async def move_folder(body: FolderBody, request: Request) -> dict[str, Any]:
    if body.new_path is None:
        raise AppError("request.invalid", 400)
    return await S(request).files.move_folder(await _scope_id(request, body.scope), body.path, body.new_path)


@router.delete("/api/folders")
async def delete_folder(request: Request, path: str, scope: str = "global") -> dict[str, Any]:
    return ok(**await S(request).files.delete_folder(await _scope_id(request, scope), path[:1024]))


class FileMoveBody(BaseModel):
    project_id: str | None = Field(default=None, max_length=64)
    path: str | None = Field(default=None, max_length=1024)  # destination folder ('' = root)
    filename: str | None = Field(default=None, max_length=255)


@router.patch("/api/files/{fid}")
async def move_file(fid: str, body: FileMoveBody, request: Request) -> dict[str, Any]:
    fields = body.model_fields_set
    row = await S(request).files.relocate(
        fid,
        project_id=body.project_id if "project_id" in fields else ...,
        folder=body.path if "path" in fields and body.path is not None else ...,
        filename=body.filename if "filename" in fields and body.filename else ...,
    )
    row.pop("s3_key", None)
    return row


@router.post("/api/files")
async def upload_file(request: Request) -> dict[str, Any]:
    svc = S(request)
    if not svc.storage.enabled:
        raise AppError("storage.not_configured", 503)
    limit = svc.cfg.max_upload_mb * 1024 * 1024
    try:
        if int(request.headers.get("content-length") or 0) > limit + 1024 * 1024:
            raise AppError("files.too_large", 413, max_mb=svc.cfg.max_upload_mb)
    except ValueError as exc:
        raise AppError("request.invalid", 400) from exc
    form = await request.form(max_files=1, max_fields=8)
    try:
        up = form.get("file")
        if up is None or isinstance(up, str):
            raise AppError("files.missing", 400)
        pid = form.get("project_id")
        folder = form.get("folder")
        rel = form.get("relpath")  # a dropped folder's relative path, e.g. "photos/2026/a.jpg"
        name = rel if isinstance(rel, str) and rel.strip() else (up.filename or "file")
        row = await svc.files.save_upload(name[:1024], up.content_type or "", up,
                                          pid[:64] if isinstance(pid, str) else None,
                                          folder[:1024] if isinstance(folder, str) else "")
    finally:
        await form.close()
    row.pop("s3_key", None)
    return row


@router.get("/api/files/zip")
async def download_zip(request: Request, scope: str = "global", path: str = "") -> Response:
    """The whole scope (or one folder of it) as a streamed ZIP, folder structure kept."""
    from .. import paths as P
    from ..ziputil import stream_zip

    svc = S(request)
    if not svc.storage.enabled:
        raise AppError("storage.not_configured", 503)
    pid = await _scope_id(request, scope)
    folder = P.norm_folder(path[:1024])
    if folder and not await svc.files.folder_exists(pid, folder):
        raise AppError("files.folder_not_found", 404, path=folder)
    if folder:
        top = P.basename(folder)
    elif pid:
        top = P.sanitize_upload((await svc.projects.get(pid))["name"])[1]
    else:
        top = "global-files"
    def arc(p: str) -> str:
        rel = p[len(folder) + 1:] if folder and p != folder else ("" if p == folder else p)
        return P.join(top, rel) if rel else top
    dirs = [top] + [arc(d) for d in await svc.files.folders_within(pid, folder) if d != folder]
    files = [{"arcname": P.join(arc(f["path"]), f["filename"]), "s3_key": f["s3_key"],
              "updated_at": f["updated_at"], "size": f["size"]}
             for f in await svc.files.files_within(pid, folder)]
    return StreamingResponse(
        stream_zip(dirs, files, svc.storage.open_body), media_type="application/zip",
        headers={"Content-Disposition": content_disposition(top + ".zip"), "Cache-Control": "no-store"},
    )


@router.get("/api/files/{fid}/content")
async def file_content(fid: str, request: Request) -> Response:
    """The file's original bytes, streamed from object storage, as a download."""
    svc = S(request)
    f = await svc.files.get(fid)
    body = await svc.storage.open_stream(f["s3_key"])

    def chunks():
        try:
            yield from body.iter_chunks(256 * 1024)
        finally:
            body.close()

    return StreamingResponse(chunks(), media_type=f["content_type"] or "application/octet-stream", headers={
        "Content-Disposition": content_disposition(f["filename"]), "Content-Length": str(f["size"]),
        "Cache-Control": "private, no-store",
    })


@router.get("/api/files/{fid}/download")
async def download_file(fid: str, request: Request) -> dict[str, Any]:
    """A short-lived presigned URL (kept for API clients; the UI uses /content)."""
    return {"url": await S(request).files.download_url(fid), "content_url": f"/api/files/{fid}/content"}


@router.delete("/api/files/{fid}")
async def delete_file(fid: str, request: Request) -> dict[str, Any]:
    await S(request).files.delete(fid)
    return ok()


@router.post("/api/files/reembed")
async def reembed(request: Request) -> dict[str, Any]:
    S(request).files.wake()
    return ok()


@router.post("/api/knowledge/search")
async def knowledge_search(request: Request) -> dict[str, Any]:
    body = await _json(request) or {}
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    q = str(body.get("query", ""))[:500]
    scope = None
    if "project_id" in body:  # search like a chat of that project ("" / null = a chat outside projects)
        svc = S(request)
        p = await svc.projects.get(body["project_id"]) if body["project_id"] else None
        scope = {"project_id": p["id"], "include_global": p["use_global_files"]} if p else {}
    return {"results": await S(request).files.search(q, k=8, scope=scope)}


@router.post("/api/search/test")
async def test_web_search(request: Request) -> dict[str, Any]:
    """Run one web search with the saved settings (the Settings > Web search "Test" button)."""
    body = await _json(request) or {}
    q = str((body if isinstance(body, dict) else {}).get("query", "")).strip()[:300]
    if not q:
        raise AppError("request.invalid", 400)
    svc = S(request)
    provider, key, url = await search_config(svc)
    out = json.loads(await webtools.web_search(svc.http, provider, key, q, 5, url))
    return out


# ----------------------------------------------------------------- skills
class SkillBody(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=2000)
    body: str | None = Field(default=None, max_length=110_000)
    enabled: bool | None = None


@router.get("/api/skills")
async def list_skills(request: Request) -> list[dict[str, Any]]:
    return await S(request).skills.list()


@router.post("/api/skills")
async def create_skill(body: SkillBody, request: Request) -> dict[str, Any]:
    return await S(request).skills.create(body.name or "", body.description or "", body.body or "",
                                          True if body.enabled is None else body.enabled)


@router.post("/api/skills/import")
async def import_skill(request: Request) -> dict[str, Any]:
    svc = S(request)
    if request.headers.get("content-type", "").startswith("multipart/"):
        form = await request.form(max_files=1, max_fields=3)
        try:
            up = form.get("file")
            if up is None or isinstance(up, str):
                raise AppError("files.missing", 400)
            raw = await up.read(250_000)
        finally:
            await form.close()
        text = raw.decode("utf-8", errors="replace")
    else:
        body = await _json(request)
        text = str((body or {}).get("content", "")) if isinstance(body, dict) else ""
    return await svc.skills.import_md(text)


@router.get("/api/skills/{sid}")
async def get_skill(sid: str, request: Request) -> dict[str, Any]:
    return await S(request).skills.get(sid)


@router.patch("/api/skills/{sid}")
async def update_skill(sid: str, body: SkillBody, request: Request) -> dict[str, Any]:
    return await S(request).skills.update(sid, body.model_dump(exclude_none=True))


@router.delete("/api/skills/{sid}")
async def delete_skill(sid: str, request: Request) -> dict[str, Any]:
    await S(request).skills.delete(sid)
    return ok()


@router.get("/api/skills/{sid}/export")
async def export_skill(sid: str, request: Request) -> Response:
    from ..skills import to_skill_md

    sk = await S(request).skills.get(sid)
    return Response(
        to_skill_md(sk), media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{sk["name"]}.SKILL.md"'},
    )


# ----------------------------------------------------------------- projects
@router.get("/api/projects")
async def list_projects(request: Request) -> list[dict[str, Any]]:
    return await S(request).projects.list()


@router.post("/api/projects")
async def create_project(request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return await S(request).projects.create(body)


@router.get("/api/projects/{pid}/capacity")
async def project_capacity(pid: str, request: Request) -> dict[str, Any]:
    return await S(request).projects.capacity(pid)


@router.get("/api/projects/{pid}")
async def get_project(pid: str, request: Request) -> dict[str, Any]:
    return await S(request).projects.get(pid)


@router.patch("/api/projects/{pid}")
async def update_project(pid: str, request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return await S(request).projects.update(pid, body)


@router.delete("/api/projects/{pid}")
async def delete_project(pid: str, request: Request, chats: str = "keep", files: str = "keep") -> dict[str, Any]:
    """chats=keep moves the project's chats to "no project"; chats=delete deletes them.
    files=keep makes the project's files global; files=delete deletes them (and their S3 objects)."""
    if chats not in ("keep", "delete") or files not in ("keep", "delete"):
        raise AppError("request.invalid", 400)
    return ok(**await S(request).projects.delete(pid, chats == "delete", files == "delete"))


# ----------------------------------------------------------------- tools & permissions
@router.get("/api/tools")
async def tool_catalog(request: Request) -> dict[str, Any]:
    """Every built-in tool (with its modes, default and availability) and every MCP server's tools,
    plus the global permission map. Tool names and descriptions are never localized."""
    from ..mcp import exposed_tool_name
    from ..tools import TOOLS

    svc = S(request)
    search_ok = webtools.search_ready(*await search_config(svc))
    builtins = []
    for name, meta in TOOLS.items():
        unavailable = None
        if meta.get("needs_storage") and not svc.storage.enabled:
            unavailable = "storage"
        elif name == "web_search" and not search_ok:
            unavailable = "search"
        builtins.append({"name": name, "group": meta["group"], "description": meta["spec"]["description"],
                         "modes": meta["modes"], "default": meta["default"], "unavailable": unavailable})
    servers = []
    for r in await svc.db.fetch("SELECT id, name, enabled, tools FROM mcp_servers ORDER BY created_at"):
        servers.append({"id": r["id"], "name": r["name"], "enabled": r["enabled"], "tools": [
            {"name": t["name"], "exposed": exposed_tool_name(r["name"], t["name"]),
             "description": t.get("description") or ""} for t in (r["tools"] or []) if t.get("name")]})
    return {"builtin": builtins, "mcp": servers,
            "permissions": await svc.settings.get("tool_permissions") or {},
            "unattended_approval": await svc.settings.get("unattended_approval")}


# ----------------------------------------------------------------- scheduled tasks
@router.get("/api/tasks")
async def list_tasks(request: Request, project: str = "") -> list[dict[str, Any]]:
    return await S(request).scheduler.list(project or None)


@router.post("/api/tasks")
async def create_task(request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return await S(request).scheduler.create(body)


@router.patch("/api/tasks/{tid}")
async def update_task(tid: str, request: Request) -> dict[str, Any]:
    body = await _json(request)
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return await S(request).scheduler.update(tid, body)


@router.delete("/api/tasks/{tid}")
async def delete_task(tid: str, request: Request) -> dict[str, Any]:
    await S(request).scheduler.delete(tid)
    return ok()


@router.post("/api/tasks/{tid}/run")
async def run_task_now(tid: str, request: Request) -> dict[str, Any]:
    return await S(request).scheduler.run_now(tid)


@router.get("/api/tasks/{tid}/runs")
async def task_runs(tid: str, request: Request) -> list[dict[str, Any]]:
    return await S(request).scheduler.runs(tid)


# ----------------------------------------------------------------- backup
@router.get("/api/backup/export")
async def export_backup(request: Request, embeddings: bool = False) -> Response:
    data = await backup.export_all(S(request).db, include_embeddings=embeddings)
    body = json.dumps(jsonable_encoder(data), ensure_ascii=False)
    return Response(
        body, media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="lanternkeep-backup.json"'},
    )


@router.post("/api/backup/import")
async def import_backup(request: Request) -> dict[str, Any]:
    ctype = request.headers.get("content-type", "")
    if ctype.startswith("multipart/"):
        form = await request.form(max_files=1)
        try:
            up = form.get("file")
            if up is None or isinstance(up, str):
                raise AppError("files.missing", 400)
            raw = await up.read()
        finally:
            await form.close()
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise AppError("backup.invalid_format", 400) from exc
    else:
        data = await _json(request)
    counts = await backup.import_merge(S(request).db, data)
    S(request).settings.invalidate()
    return ok(imported=counts)
