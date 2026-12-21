"""Folder paths and file names of knowledge-base files.

A file lives in a scope (a project, or global), in a folder `path` ('' = the root, otherwise
segments joined by '/', e.g. 'notes/2026'), under a `filename`. Paths are stored normalized:
Unicode NFC, '/' separators, no leading or trailing '/', no empty, '.' or '..' segments.
"""
from __future__ import annotations

import os
import re
import unicodedata
from typing import Any

from .errors import AppError

MAX_DEPTH = 8
MAX_SEGMENT = 120
MAX_PATH = 512
MAX_NAME = 200
_BAD = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')


def _segment(seg: str, raw: Any) -> str:
    seg = seg.strip()
    if not seg or seg in (".", "..") or len(seg) > MAX_SEGMENT or _BAD.search(seg):
        raise AppError("files.bad_path", 400, path=str(raw)[:200])
    return seg


def norm_folder(path: Any) -> str:
    """A normalized folder path ('' for the root). Leading/trailing '/' are dropped; '..', '.',
    empty segments, control characters and <>:"|?* are rejected; at most MAX_DEPTH levels."""
    if path is None:
        return ""
    if not isinstance(path, str):
        raise AppError("files.bad_path", 400, path=str(path)[:200])
    raw = path
    p = unicodedata.normalize("NFC", path).replace("\\", "/").strip()
    p = p.strip("/")
    if not p:
        return ""
    parts = p.split("/")
    if len(parts) > MAX_DEPTH:
        raise AppError("files.path_too_deep", 400, max=MAX_DEPTH)
    out = "/".join(_segment(s, raw) for s in parts)
    if len(out) > MAX_PATH:
        raise AppError("files.bad_path", 400, path=raw[:200])
    return out


def norm_name(name: Any) -> str:
    """A normalized file name (one segment)."""
    if not isinstance(name, str):
        raise AppError("files.bad_name", 400, name=str(name)[:200])
    n = unicodedata.normalize("NFC", name).replace("\\", "/").strip()
    if "/" in n or not n or n in (".", "..") or len(n) > MAX_NAME or _BAD.search(n):
        raise AppError("files.bad_name", 400, name=name[:200])
    return n


def split(full: Any) -> tuple[str, str]:
    """'a/b/c.md' -> ('a/b', 'c.md'); 'c.md' -> ('', 'c.md')."""
    if not isinstance(full, str):
        raise AppError("files.bad_name", 400, name=str(full)[:200])
    p = unicodedata.normalize("NFC", full).replace("\\", "/").strip().strip("/")
    if "/" in p:
        folder, name = p.rsplit("/", 1)
    else:
        folder, name = "", p
    return norm_folder(folder), norm_name(name)


def join(folder: str, name: str) -> str:
    return f"{folder}/{name}" if folder else name


def parent(path: str) -> str:
    return path.rsplit("/", 1)[0] if "/" in path else ""


def basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def ancestors(path: str) -> list[str]:
    """'a/b/c' -> ['a', 'a/b', 'a/b/c'] ('' -> [])."""
    if not path:
        return []
    parts = path.split("/")
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def is_within(path: str, folder: str) -> bool:
    """True if `path` is `folder` or inside it."""
    return not folder or path == folder or path.startswith(folder + "/")


def rebase(path: str, old: str, new: str) -> str:
    """Replace the `old` folder prefix of `path` with `new`."""
    if path == old:
        return new
    rest = path[len(old) + 1:]
    return join(new, rest) if new else rest


def variant(name: str, n: int) -> str:
    """'report.md', 2 -> 'report (2).md'."""
    base, ext = os.path.splitext(name)
    if not base:  # ".env"
        base, ext = name, ""
    return f"{base} ({n}){ext}"


def like_prefix(folder: str) -> str:
    """A LIKE pattern matching paths strictly inside `folder`."""
    esc = folder.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return esc + "/%"


def _clean_segment(seg: str, limit: int) -> str:
    seg = _BAD.sub("_", seg).strip()
    if len(seg) > limit:
        base, ext = os.path.splitext(seg)
        ext = ext if len(ext) <= 16 else ""
        seg = base[: limit - len(ext)].rstrip() + ext
    return seg


def sanitize_upload(name: Any) -> tuple[str, str]:
    """(folder, filename) from a name a browser sent, which may hold a relative path
    ("photos/2026/a.jpg" for a dropped folder). Unsafe characters become '_', empty and '.'
    segments are dropped; '..' is rejected."""
    raw = unicodedata.normalize("NFC", str(name or "")).replace("\\", "/")
    parts = [p for p in (_clean_segment(x, MAX_SEGMENT) for x in raw.split("/")) if p and p != "."]
    if any(p == ".." for p in parts):
        raise AppError("files.bad_path", 400, path=raw[:200])
    if not parts:
        return "", "file"
    fname = _clean_segment(parts[-1], MAX_NAME) or "file"
    folder = "/".join(parts[:-1])
    return norm_folder(folder), fname
