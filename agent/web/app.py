"""FastAPI application factory: middleware (security headers, CSRF, auth) and error handling."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from ..auth import SESSION_COOKIE, UNSAFE_METHODS, origin_ok
from ..config import STATIC_DIR, Config
from ..errors import AppError
from ..services import Services
from .routes import router
from .routes_v5 import router as router_v5
from .compress import JSONGzipMiddleware
from .static import StaticAssets

log = logging.getLogger("agent.web")

LOCALE_COOKIE = "lang"
PUBLIC_PATHS = {"/healthz", "/login", "/api/login", "/api/logout", "/api/session", "/api/locale"}
PUBLIC_PREFIXES = ("/static/", "/api/i18n/", "/s/", "/api/share/")  # share links are public and read-only

CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)


async def request_locale(request: Request) -> str:
    svc: Services = request.app.state.svc
    loc = svc.locales
    code = loc.resolve(request.cookies.get(LOCALE_COOKIE))
    if code:
        return code
    if svc.db_ready:
        try:
            code = loc.resolve(await svc.settings.get("ui_locale"))
            if code:
                return code
        except Exception:
            pass
    return loc.negotiate(request.headers.get("accept-language"))


async def error_body(request: Request, code: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    svc: Services = request.app.state.svc
    locale = await request_locale(request)
    params = {k: str(v) for k, v in (params or {}).items()}
    return {"error": {"code": code, "message": svc.locales.t(locale, f"err.{code}", **params), "params": params}}


def create_app(cfg: Config) -> FastAPI:
    svc = Services(cfg)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await svc.start()
        yield
        await svc.stop()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.svc = svc

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        is_public = path in PUBLIC_PATHS or path.startswith(PUBLIC_PREFIXES)
        if request.method in UNSAFE_METHODS and not origin_ok(request, cfg):
            return JSONResponse(await error_body(request, "auth.bad_origin"), status_code=403)
        authed = svc.signer.verify(request.cookies.get(SESSION_COOKIE))
        request.state.authed = authed
        if not is_public and not authed:
            if path.startswith("/api/"):
                return JSONResponse(await error_body(request, "auth.required"), status_code=401)
            if path == "/":
                return RedirectResponse("/login", status_code=303)
        if path.startswith("/api/") and path not in ("/api/session",) and not path.startswith("/api/i18n/") \
                and path not in ("/api/login", "/api/logout", "/api/locale") and not svc.db_ready:
            return JSONResponse(await error_body(request, "db.unavailable"), status_code=503)
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault("X-Frame-Options", "DENY")
        if path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(AppError)
    async def app_error(request: Request, exc: AppError):
        return JSONResponse(await error_body(request, exc.code, exc.params), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return JSONResponse(await error_body(request, "request.invalid"), status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException):
        code = {404: "not_found", 405: "request.method_not_allowed"}.get(exc.status_code, "request.invalid")
        return JSONResponse(await error_body(request, code), status_code=exc.status_code)

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s", request.url.path)
        return JSONResponse(await error_body(request, "internal"), status_code=500)

    app.include_router(router)
    app.include_router(router_v5)
    app.add_middleware(JSONGzipMiddleware)
    app.state.assets = StaticAssets(STATIC_DIR)
    app.state.vendor = StaticAssets(STATIC_DIR / "vendor")

    @app.get("/static/vendor/{name}")
    async def vendor_file(name: str, request: Request):
        """Third-party bundles loaded only inside artifact previews (Mermaid)."""
        resp = app.state.vendor.response(request, name)
        if resp is None:
            raise StarletteHTTPException(404)
        resp.headers["Access-Control-Allow-Origin"] = "*"  # sandboxed previews have an opaque origin
        return resp

    @app.get("/static/{name:path}")
    async def static_file(name: str, request: Request):
        resp = app.state.assets.response(request, name)
        if resp is None:
            raise StarletteHTTPException(404)
        return resp

    return app
