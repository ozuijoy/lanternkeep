"""Knowledge-base file tools the model can call: file_list, file_read, file_search, file_write,
file_edit, file_delete, file_move. Every tool works inside the conversation's file scope: a project
chat sees its project's files (plus global files when the project includes them); other chats see
global files. New files are written to the chat's own scope (the project, or global)."""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from ..errors import AppError

if TYPE_CHECKING:
    from ..services import Services

READ_DEFAULT = 8_000
READ_MAX = 20_000
WRITE_EXTS = {
    ".md", ".markdown", ".txt", ".rst", ".json", ".jsonl", ".csv", ".tsv", ".yaml", ".yml", ".toml", ".ini",
    ".cfg", ".conf", ".log", ".xml", ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py",
    ".rb", ".go", ".rs", ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".sh", ".bash", ".sql",
    ".swift", ".lua", ".r", ".scala", ".vue", ".svelte", ".tex", ".svg",
}
_CTYPES = {
    ".md": "text/markdown", ".markdown": "text/markdown", ".json": "application/json", ".jsonl": "application/jsonl",
    ".csv": "text/csv", ".tsv": "text/tab-separated-values", ".html": "text/html", ".htm": "text/html",
    ".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript", ".xml": "application/xml",
    ".yaml": "application/yaml", ".yml": "application/yaml", ".py": "text/x-python", ".svg": "image/svg+xml",
}
_BAD_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"|?*]')


class ToolError(Exception):
    """An error reported back to the model as the tool result (not an HTTP error)."""

    def __init__(self, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.extra = extra


def scope_of(ctx: dict[str, Any]) -> dict[str, Any]:
    p = ctx.get("project")
    return {"project_id": p["id"], "include_global": p["use_global_files"]} if p else {}


def own_project(ctx: dict[str, Any]) -> str | None:
    p = ctx.get("project")
    return p["id"] if p else None


def clean_name(name: Any, default_ext: str = ".md", text_only: bool = True) -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1]
    base = _BAD_CHARS.sub("_", raw).strip()
    if not base or base in (".", "..") or len(base) > 200:
        raise ToolError("invalid file name", name=str(name)[:200])
    ext = os.path.splitext(base)[1].lower()
    if not ext and default_ext:
        base += default_ext
        ext = default_ext
    if text_only and ext not in WRITE_EXTS:
        raise ToolError(f"only text files can be written; allowed extensions: {', '.join(sorted(WRITE_EXTS))}")
    return base


def content_type_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return _CTYPES.get(ext, "text/plain") + "; charset=utf-8" if ext in WRITE_EXTS else "application/octet-stream"


def is_text_file(f: dict[str, Any]) -> bool:
    return os.path.splitext(f["filename"])[1].lower() in WRITE_EXTS


def public(f: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f["id"], "name": f["filename"], "size": f["size"], "type": f.get("content_type"),
        "updated_at": str(f.get("updated_at") or f.get("created_at")), "text_status": f["status"],
        "chars": f.get("char_count"), "scope": "project" if f.get("project_id") else "global",
    }


async def _resolve(svc: "Services", ref: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    try:
        return await svc.files.resolve(str(ref or ""), scope_of(ctx))
    except AppError as exc:
        raise ToolError(f"file not found in this conversation's scope: {ref!r}; call file_list to see the files") from exc


# ---------------------------------------------------------------------------- approval checks
async def write_needs_approval(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> str | None:
    """For file_write in "auto" mode: a reason code when the call changes an existing file."""
    mode = str(args.get("mode") or "create")
    if mode not in ("overwrite", "append"):
        return None
    try:
        name = clean_name(args.get("name"))
    except ToolError:
        return None
    existing = await svc.files.find_in(name, own_project(ctx))
    if not existing:
        return None
    return "overwrite_existing" if mode == "overwrite" else "append_existing"


# ---------------------------------------------------------------------------- tools
async def file_list(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    rows = await svc.files.visible(scope_of(ctx), str(args.get("name_filter") or "")[:200])
    return {"files": [public(r, ctx) for r in rows], "count": len(rows),
            "scope": "project" + (" + global" if (ctx.get("project") or {}).get("use_global_files") else "")
            if ctx.get("project") else "global"}


async def file_read(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    f = await _resolve(svc, args.get("file"), ctx)
    offset = max(0, int(args.get("offset") or 0))
    limit = max(1, min(int(args.get("limit") or READ_DEFAULT), READ_MAX))
    try:
        text = await svc.files.get_text(f)
    except AppError as exc:
        if exc.code == "files.no_text":
            raise ToolError(f"this file has no extractable text ({exc.params.get('status')})") from exc
        raise
    part = text[offset: offset + limit]
    end = offset + len(part)
    return {"id": f["id"], "name": f["filename"], "offset": offset, "length": len(part), "total_chars": len(text),
            "next_offset": end if end < len(text) else None, "content": part}


async def file_search(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    pattern = str(args.get("pattern") or "")
    if not pattern or len(pattern) > 300:
        raise ToolError("pattern must be 1-300 characters")
    use_regex = bool(args.get("regex"))
    flags = 0 if args.get("case_sensitive") else re.IGNORECASE
    try:
        rx = re.compile(pattern if use_regex else re.escape(pattern), flags)
    except re.error as exc:
        raise ToolError(f"invalid regular expression: {exc}") from exc
    context = max(0, min(int(args.get("context") or 1), 5))
    max_results = max(1, min(int(args.get("max_results") or 30), 100))
    if args.get("file"):
        files = [await _resolve(svc, args.get("file"), ctx)]
    else:
        files = [f for f in await svc.files.visible(scope_of(ctx)) if f["status"] == "ready"]
        if not use_regex and files:  # cheap prefilter on the indexed chunks
            from ..files import _like_pattern

            hit = {r["file_id"] for r in await svc.db.fetch(
                "SELECT DISTINCT file_id FROM chunks WHERE file_id = ANY(%s) AND content ILIKE %s",
                ([f["id"] for f in files], _like_pattern(pattern)),
            )}
            files = [f for f in files if f["id"] in hit]
    results: list[dict[str, Any]] = []
    searched = 0
    truncated = False
    for f in files[:100]:
        try:
            text = await svc.files.get_text(f)
        except AppError:
            continue
        searched += 1
        lines = text.splitlines()
        for i, line in enumerate(lines):
            if rx.search(line):
                results.append({
                    "file_id": f["id"], "name": f["filename"], "line": i + 1, "text": line[:300],
                    "before": [x[:300] for x in lines[max(0, i - context): i]],
                    "after": [x[:300] for x in lines[i + 1: i + 1 + context]],
                })
                if len(results) >= max_results:
                    truncated = True
                    break
        if truncated:
            break
    return {"results": results, "files_searched": searched, "truncated": truncated or len(files) > 100}


async def file_write(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    name = clean_name(args.get("name"))
    mode = str(args.get("mode") or "create")
    if mode not in ("create", "overwrite", "append"):
        raise ToolError("mode must be create, overwrite or append")
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolError("content must be a string")
    pid = own_project(ctx)
    existing = await svc.files.find_in(name, pid)
    if existing and mode == "create":
        raise ToolError(
            f"a file named {name!r} already exists here; call file_write with mode 'overwrite' or 'append' "
            "(changing an existing file may need the user's approval)", id=existing["id"])
    ctype = content_type_for(name)
    if existing:
        if mode == "append":
            if not is_text_file(existing):
                raise ToolError("only text files can be appended to")
            content = await svc.files.raw_text(existing) + content
        data = content.encode("utf-8")
        _check_size(svc, data)
        row = await svc.files.replace_content(existing["id"], data, ctype)
        action = "overwritten" if mode == "overwrite" else "appended"
    else:
        data = content.encode("utf-8")
        _check_size(svc, data)
        if not data:
            raise ToolError("content is empty")
        row = await svc.files.save_bytes(name, ctype, data, pid)
        action = "created"
    return {"ok": True, "action": action, "id": row["id"], "name": row["filename"], "size": row["size"],
            "scope": "project" if row.get("project_id") else "global"}


def _check_size(svc: "Services", data: bytes) -> None:
    if len(data) > svc.files.max_bytes:
        raise ToolError(f"content is larger than the {svc.files.max_bytes // (1024 * 1024)} MB limit")


async def file_edit(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    f = await _resolve(svc, args.get("file"), ctx)
    if not is_text_file(f):
        raise ToolError("only text files can be edited")
    old, new = args.get("old_string"), args.get("new_string")
    if not isinstance(old, str) or not old or not isinstance(new, str):
        raise ToolError("old_string (non-empty) and new_string are required strings")
    text = await svc.files.raw_text(f)
    n = text.count(old)
    if n == 0:
        raise ToolError("old_string was not found in the file")
    if n > 1 and not args.get("replace_all"):
        raise ToolError(f"old_string matches {n} times; make it unique or set replace_all", matches=n)
    text = text.replace(old, new) if args.get("replace_all") else text.replace(old, new, 1)
    data = text.encode("utf-8")
    _check_size(svc, data)
    if not data:
        raise ToolError("the edit would leave the file empty")
    row = await svc.files.replace_content(f["id"], data, f.get("content_type") or content_type_for(f["filename"]))
    return {"ok": True, "id": row["id"], "name": row["filename"], "replacements": n if args.get("replace_all") else 1,
            "size": row["size"]}


async def file_delete(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    f = await _resolve(svc, args.get("file"), ctx)
    await svc.files.delete(f["id"])
    return {"ok": True, "deleted": {"id": f["id"], "name": f["filename"]}}


async def file_move(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    f = await _resolve(svc, args.get("file"), ctx)
    new_name = f["filename"]
    if args.get("new_name"):
        ext = os.path.splitext(f["filename"])[1]
        new_name = clean_name(args.get("new_name"), default_ext=ext, text_only=False)
    target: Any = ...
    scope = args.get("scope")
    if scope == "project":
        if not ctx.get("project"):
            raise ToolError("this conversation is not in a project")
        target = ctx["project"]["id"]
    elif scope == "global":
        target = None
    elif scope not in (None, ""):
        raise ToolError("scope must be 'project' or 'global'")
    dest_pid = f["project_id"] if target is ... else target
    if new_name == f["filename"] and dest_pid == f["project_id"]:
        raise ToolError("nothing to change: give new_name and/or scope")
    clash = await svc.files.find_in(new_name, dest_pid)
    if clash and clash["id"] != f["id"]:
        raise ToolError(f"a file named {new_name!r} already exists there", id=clash["id"])
    row = await svc.files.rename(f["id"], new_name if new_name != f["filename"] else None, target)
    return {"ok": True, "id": row["id"], "name": row["filename"], "scope": "project" if row.get("project_id") else "global"}


async def read_inputs(svc: "Services", refs: list[Any], ctx: dict[str, Any], workdir: str) -> list[str]:
    """Copy knowledge-base files into a run_python working directory."""
    out: list[str] = []
    for ref in refs[:20]:
        f = await _resolve(svc, ref, ctx)
        name = clean_name(f["filename"], default_ext="", text_only=False)
        await svc.storage.download_to(f["s3_key"], os.path.join(workdir, name))
        out.append(name)
    return out
