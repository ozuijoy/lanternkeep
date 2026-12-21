"""HTTP API routes."""
from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field

from .. import backup
from ..auth import SESSION_COOKIE, check_password, client_ip, cookie_secure
from ..config import STATIC_DIR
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
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})


@router.get("/login")
async def login_page(request: Request) -> Response:
    if request.state.authed:
        return RedirectResponse("/", status_code=303)
    return FileResponse(STATIC_DIR / "login.html", headers={"Cache-Control": "no-cache"})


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
async def locale_strings(code: str, request: Request) -> JSONResponse:
    svc = S(request)
    real = svc.locales.resolve(code) or svc.locales.fallback
    return JSONResponse(
        {"code": real, "dir": svc.locales.dir_of(real), "strings": svc.locales.strings(real)},
        headers={"Cache-Control": "no-cache"},
    )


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


@router.get("/api/conversations")
async def list_conversations(request: Request, q: str = "", project: str = "") -> list[dict[str, Any]]:
    return await S(request).conversations.list(q[:200], project_id=project[:64] or None)


@router.post("/api/conversations")
async def create_conversation(body: ConversationBody, request: Request) -> dict[str, Any]:
    return await S(request).conversations.create(body.title or "", body.system_prompt or "", body.model or "", body.project_id)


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
    content: str = Field(max_length=200_000)


@router.post("/api/conversations/{cid}/messages")
async def send_message(cid: str, body: MessageBody, request: Request) -> dict[str, Any]:
    gid = await S(request).engine.start(cid, body.content)
    return {"generation_id": gid}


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
@router.get("/api/files")
async def list_files(request: Request, project: str = "") -> list[dict[str, Any]]:
    project = project[:64]
    return await S(request).files.list(project_id=project if project not in ("", "global") else None,
                                       only_global=project == "global")


class FileMoveBody(BaseModel):
    project_id: str | None = Field(default=None, max_length=64)


@router.patch("/api/files/{fid}")
async def move_file(fid: str, body: FileMoveBody, request: Request) -> dict[str, Any]:
    return await S(request).files.move(fid, body.project_id)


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
    form = await request.form(max_files=1, max_fields=5)
    try:
        up = form.get("file")
        if up is None or isinstance(up, str):
            raise AppError("files.missing", 400)
        pid = form.get("project_id")
        row = await svc.files.save_upload(up.filename or "file", up.content_type or "", up,
                                          pid[:64] if isinstance(pid, str) else None)
    finally:
        await form.close()
    row.pop("s3_key", None)
    return row


@router.get("/api/files/{fid}/download")
async def download_file(fid: str, request: Request) -> dict[str, Any]:
    return {"url": await S(request).files.download_url(fid)}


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
