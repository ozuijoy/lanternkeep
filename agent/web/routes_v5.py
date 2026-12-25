"""v5 routes: artifacts, images, agent profiles, share links (and the public read-only share view)."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..errors import AppError
from ..extras import artifact_csp, artifact_filename, render_artifact
from ..services import Services

router = APIRouter()


def S(request: Request) -> Services:
    return request.app.state.svc


def _frame_headers(request: Request) -> dict[str, str]:
    origin = f"{request.url.scheme}://{request.url.netloc}"
    return {"Content-Security-Policy": artifact_csp(origin), "X-Frame-Options": "SAMEORIGIN",
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
            "Cross-Origin-Resource-Policy": "same-origin"}


# ----------------------------------------------------------------- artifacts
@router.get("/api/conversations/{cid}/artifacts")
async def list_artifacts(cid: str, request: Request) -> list[dict[str, Any]]:
    await S(request).conversations.get_meta(cid)
    return await S(request).artifacts.list(cid)


@router.get("/api/artifacts/{aid}")
async def get_artifact(aid: int, request: Request) -> dict[str, Any]:
    svc = S(request)
    a = await svc.artifacts.get(aid)
    return {**a, "versions": await svc.artifacts.versions(aid), "filename": artifact_filename(a)}


@router.get("/api/artifacts/{aid}/render")
async def render_artifact_route(aid: int, request: Request) -> Response:
    """The artifact as a document for a sandboxed frame (opaque origin, no network)."""
    body, ctype = render_artifact(await S(request).artifacts.get(aid))
    return Response(body, media_type=ctype, headers=_frame_headers(request))


class SaveBody(BaseModel):
    folder: str = Field(default="artifacts", max_length=500)


@router.post("/api/artifacts/{aid}/save")
async def save_artifact(aid: int, body: SaveBody, request: Request) -> dict[str, Any]:
    return await S(request).artifacts.save_to_files(aid, body.folder)


# ----------------------------------------------------------------- images
@router.post("/api/images")
async def upload_image(request: Request) -> dict[str, Any]:
    form = await request.form(max_files=1)
    try:
        up = form.get("file")
        if up is None or isinstance(up, str):
            raise AppError("files.missing", 400)
        data = await up.read(5 * 1024 * 1024 + 1)
        name = up.filename or "image"
    finally:
        await form.close()
    return await S(request).images.save(name, data)


@router.get("/api/images/{iid}")
async def get_image(iid: str, request: Request) -> Response:
    img = await S(request).images.get(iid)
    return Response(bytes(img["data"]), media_type=img["mime"],
                    headers={"Cache-Control": "private, max-age=86400", "Content-Security-Policy": "default-src 'none'; sandbox"})


# ----------------------------------------------------------------- agent profiles
@router.get("/api/agents")
async def list_agents(request: Request) -> list[dict[str, Any]]:
    return await S(request).profiles.list()


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        raise AppError("request.invalid", 400) from exc
    if not isinstance(body, dict):
        raise AppError("request.invalid", 400)
    return body


@router.post("/api/agents")
async def create_agent(request: Request) -> dict[str, Any]:
    return await S(request).profiles.create(await _body(request))


@router.patch("/api/agents/{pid}")
async def update_agent(pid: str, request: Request) -> dict[str, Any]:
    return await S(request).profiles.update(pid, await _body(request))


@router.delete("/api/agents/{pid}")
async def delete_agent(pid: str, request: Request) -> dict[str, Any]:
    await S(request).profiles.delete(pid)
    return {"ok": True}


# ----------------------------------------------------------------- share links (owner side)
class ShareBody(BaseModel):
    expires_days: int | None = Field(default=None, ge=1, le=365)


@router.get("/api/conversations/{cid}/shares")
async def list_shares(cid: str, request: Request) -> list[dict[str, Any]]:
    await S(request).conversations.get_meta(cid)
    return await S(request).shares.list(cid)


@router.post("/api/conversations/{cid}/shares")
async def create_share(cid: str, body: ShareBody, request: Request) -> dict[str, Any]:
    return await S(request).shares.create(cid, body.expires_days)


@router.delete("/api/shares/{sid}")
async def revoke_share(sid: str, request: Request) -> dict[str, Any]:
    return await S(request).shares.revoke(sid)


# ----------------------------------------------------------------- share links (public, read-only)
@router.get("/s/{token}")
async def share_page(token: str, request: Request) -> Response:
    svc = S(request)
    status = 200
    try:
        await svc.shares.resolve(token)
    except AppError:
        status = 404
    resp = request.app.state.assets.response(request, "share.html")
    if resp is None:
        raise AppError("not_found", 404)
    resp.status_code = status
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/api/share/{token}")
async def share_view(token: str, request: Request) -> dict[str, Any]:
    return await S(request).shares.view(token)


@router.get("/api/share/{token}/artifacts/{aid}/render")
async def share_artifact(token: str, aid: int, request: Request) -> Response:
    body, ctype = render_artifact(await S(request).shares.artifact(token, aid))
    return Response(body, media_type=ctype, headers=_frame_headers(request))


@router.get("/api/share/{token}/images/{iid}")
async def share_image(token: str, iid: str, request: Request) -> Response:
    svc = S(request)
    if not await svc.shares.image_allowed(token, iid):
        raise AppError("images.not_found", 404)
    img = await svc.images.get(iid)
    return Response(bytes(img["data"]), media_type=img["mime"],
                    headers={"Cache-Control": "private, max-age=3600", "Content-Security-Policy": "default-src 'none'; sandbox"})

