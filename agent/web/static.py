"""Static assets served from memory: precompressed (gzip, and brotli when the optional `brotli`
package is installed), with strong ETags and 304 responses. HTML pages reference assets as
/static/<file>?v=<hash>, and versioned URLs are cached for a year (immutable); everything else is
revalidated (no-cache). Files are re-read when they change on disk, so editing them needs no restart."""
from __future__ import annotations

import gzip
import hashlib
import mimetypes
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

try:  # optional: smaller than gzip, used only when installed
    import brotli  # type: ignore
except ImportError:  # pragma: no cover - depends on the environment
    brotli = None

_TEXT = {".js", ".css", ".html", ".svg", ".json", ".txt", ".map"}
_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
          ".html": "text/html; charset=utf-8", ".svg": "image/svg+xml", ".json": "application/json"}
_REF = re.compile(r'(/static/([\w.-]+))(["\'])')
IMMUTABLE = "public, max-age=31536000, immutable"


@dataclass
class Asset:
    mtime: float
    raw: bytes
    gz: bytes | None
    br: bytes | None
    etag: str
    ctype: str


class StaticAssets:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.cache: dict[str, Asset] = {}

    def _load(self, name: str) -> Asset | None:
        if not name or "/" in name or "\\" in name or name.startswith("."):
            return None
        path = self.root / name
        try:
            st = path.stat()
        except OSError:
            return None
        if not path.is_file():
            return None
        hit = self.cache.get(name)
        if hit and hit.mtime == st.st_mtime and not name.endswith(".html"):  # pages: refs follow asset changes
            return hit
        raw = path.read_bytes()
        ext = os.path.splitext(name)[1].lower()
        if ext == ".html":
            raw = self._version_refs(raw.decode("utf-8")).encode("utf-8")
        comp = ext in _TEXT and len(raw) > 512
        gz = gzip.compress(raw, 9, mtime=0) if comp else None
        br = brotli.compress(raw, quality=11) if comp and brotli else None
        ctype = _TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
        asset = Asset(st.st_mtime, raw, gz, br, hashlib.sha256(raw).hexdigest()[:16], ctype)
        self.cache[name] = asset
        return asset

    def _version_refs(self, html: str) -> str:
        def rep(m: re.Match[str]) -> str:
            a = self._load(m.group(2)) if not m.group(2).endswith(".html") else None
            return f"{m.group(1)}?v={a.etag[:10]}{m.group(3)}" if a else m.group(0)

        return _REF.sub(rep, html)

    def response(self, request: Request, name: str, cache_control: str | None = None) -> Response | None:
        a = self._load(name)
        if a is None:
            return None
        accept = request.headers.get("accept-encoding", "")
        body, enc = a.raw, None
        if a.br is not None and "br" in accept:
            body, enc = a.br, "br"
        elif a.gz is not None and "gzip" in accept:
            body, enc = a.gz, "gzip"
        etag = f'"{a.etag}{"-" + enc if enc else ""}"'
        headers: dict[str, Any] = {
            "ETag": etag, "Vary": "Accept-Encoding",
            "Cache-Control": cache_control or (IMMUTABLE if request.query_params.get("v") else "no-cache"),
        }
        inm = request.headers.get("if-none-match", "")
        if inm and (etag in [x.strip() for x in inm.split(",")] or inm.strip() == "*"):
            return Response(status_code=304, headers=headers)
        if enc:
            headers["Content-Encoding"] = enc
        return Response(body, media_type=a.ctype, headers=headers)
