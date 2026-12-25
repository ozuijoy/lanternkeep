"""Knowledge-base file tools the model can call: file_list, file_read, file_search, file_write,
file_edit, file_delete, file_move, folder_create. Every tool works inside the conversation's file
scope: a project chat sees its project's files (plus global files when the project includes them);
other chats see global files. New files and folders are written to the chat's own scope (the
project, or global). Files are addressed by id or by path ("notes/2026/a.md")."""
from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING, Any

from .. import paths as P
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
    """One file name (no folders)."""
    folder, base = clean_path(name, default_ext, text_only)
    return base


def clean_path(name: Any, default_ext: str = ".md", text_only: bool = True) -> tuple[str, str]:
    """(folder, file name) from a path the model gave, e.g. "notes/2026/a.md". Unsafe
    characters become '_'; '..' and too-deep paths are refused."""
    raw = str(name or "").strip()
    if not raw or raw.endswith("/"):
        raise ToolError("invalid file name: give a path ending in a file name, e.g. notes/plan.md", name=raw[:200])
    try:
        folder, base = P.sanitize_upload(raw)
    except AppError as exc:
        raise ToolError("invalid path: '..' is not allowed; paths are relative to the root, e.g. notes/2026/a.md",
                        name=raw[:200]) from exc
    if not base or base in (".", "..") or len(base) > 200:
        raise ToolError("invalid file name", name=raw[:200])
    if len(folder.split("/")) > P.MAX_DEPTH if folder else False:
        raise ToolError(f"the folder is nested too deeply (at most {P.MAX_DEPTH} levels)")
    ext = os.path.splitext(base)[1].lower()
    if not ext and default_ext:
        base += default_ext
        ext = default_ext
    if text_only and ext not in WRITE_EXTS:
        raise ToolError(f"only text files can be written; allowed extensions: {', '.join(sorted(WRITE_EXTS))}")
    return folder, base


def clean_folder(path: Any) -> str:
    try:
        return P.norm_folder(str(path or ""))
    except AppError as exc:
        raise ToolError(f"invalid folder path {str(path)[:200]!r}: use names separated by '/', no '..', "
                        f"at most {P.MAX_DEPTH} levels") from exc


def content_type_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    return _CTYPES.get(ext, "text/plain") + "; charset=utf-8" if ext in WRITE_EXTS else "application/octet-stream"


def is_text_file(f: dict[str, Any]) -> bool:
    return os.path.splitext(f["filename"])[1].lower() in WRITE_EXTS


def full_path(f: dict[str, Any]) -> str:
    return P.join(f.get("path") or "", f["filename"])


def public(f: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f["id"], "path": full_path(f), "name": f["filename"], "folder": f.get("path") or "",
        "size": f["size"], "type": f.get("content_type"),
        "updated_at": str(f.get("updated_at") or f.get("created_at")), "text_status": f["status"],
        "chars": f.get("char_count"), "scope": "project" if f.get("project_id") else "global",
    }


async def _resolve(svc: "Services", ref: Any, ctx: dict[str, Any]) -> dict[str, Any]:
    try:
        return await svc.files.resolve(str(ref or ""), scope_of(ctx))
    except AppError as exc:
        if exc.code == "files.ambiguous":
            raise ToolError(f"{ref!r} matches several files ({exc.params.get('candidates')}); give the full path or the id") from exc
        raise ToolError(f"file not found in this conversation's scope: {ref!r}; call file_list to see the files") from exc


async def _resolve_folder(svc: "Services", ref: Any, ctx: dict[str, Any]) -> tuple[str | None, str] | None:
    """(project id or None, folder path) of an existing folder this chat can see: the project's own
    folder first, then a global one (when the chat sees global files)."""
    try:
        path = P.norm_folder(str(ref or ""))
    except AppError:
        return None
    if not path:
        return None
    p = ctx.get("project")
    candidates: list[str | None] = [p["id"]] if p else []
    if not p or p.get("use_global_files"):
        candidates.append(None)
    for pid in candidates:
        if await svc.files.folder_exists(pid, path):
            return pid, path
    return None


def _size(n: int) -> str:
    return f"{n} B" if n < 1024 else (f"{n / 1024:.1f} KB" if n < 1048576 else f"{n / 1048576:.1f} MB")


def render_tree(folders: list[str], files: list[dict[str, Any]], base: str = "") -> str:
    """A text tree of folders and files below `base`, like the `tree` command."""
    kids: dict[str, list[tuple[str, str, str]]] = {}

    def add(parent: str, kind: str, name: str, label: str) -> None:
        kids.setdefault(parent, []).append((kind, name, label))

    for d in folders:
        if d != base and P.is_within(d, base):
            add(P.parent(d), "d", d, P.basename(d) + "/")
    for f in files:
        add(f.get("path") or "", "f", "", f"{f['filename']} ({_size(int(f['size'] or 0))}, id {f['id'][:8]})")
    lines: list[str] = [(base + "/") if base else "/"]

    def walk(parent: str, prefix: str) -> None:
        items = sorted(kids.get(parent, []), key=lambda x: (x[0] != "d", x[2].lower()))
        for i, (kind, name, label) in enumerate(items):
            last = i == len(items) - 1
            lines.append(prefix + ("└── " if last else "├── ") + label)
            if kind == "d":
                walk(name, prefix + ("    " if last else "│   "))

    walk(base, "")
    return "\n".join(lines)


# ---------------------------------------------------------------------------- approval checks
async def write_needs_approval(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> str | None:
    """For file_write in "auto" mode: a reason code when the call changes an existing file."""
    mode = str(args.get("mode") or "create")
    if mode not in ("overwrite", "append"):
        return None
    try:
        folder, name = clean_path(args.get("name"))
    except ToolError:
        return None
    existing = await svc.files.find_in(name, own_project(ctx), folder)
    if not existing:
        return None
    return "overwrite_existing" if mode == "overwrite" else "append_existing"


# ---------------------------------------------------------------------------- tools
LIST_MAX = 500


async def file_list(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    folder = clean_folder(args.get("folder"))
    recursive = args.get("recursive", True) is not False
    name_filter = str(args.get("name_filter") or "")[:200]
    rows = await svc.files.visible(scope_of(ctx), name_filter, LIST_MAX + 1, folder=folder, recursive=recursive)
    truncated = len(rows) > LIST_MAX
    rows = rows[:LIST_MAX]
    all_dirs = await svc.files.visible_folders(scope_of(ctx))
    out: dict[str, Any] = {"folder": folder, "recursive": recursive}
    if folder and not any(d["path"] == folder for d in all_dirs):
        raise ToolError(f"folder not found: {folder!r}; call file_list without a folder to see the tree")
    trees = []
    for label, pid in (("project", (ctx.get("project") or {}).get("id")), ("global", None)):
        if label == "project" and not ctx.get("project"):
            continue
        if label == "global" and ctx.get("project") and not ctx["project"].get("use_global_files"):
            continue
        dirs = [d["path"] for d in all_dirs if d["project_id"] == pid and P.is_within(d["path"], folder)]
        if not recursive:
            dirs = [d for d in dirs if P.parent(d) == folder]
        fl = [r for r in rows if r["project_id"] == pid]
        if name_filter:  # keep the folders that match, and the folders leading to matching files
            want = {a for r in fl for a in P.ancestors(r["path"])}
            dirs = [d for d in dirs if d in want or name_filter.lower() in P.basename(d).lower()]
        trees.append(f"[{label} files]\n" + render_tree(dirs, fl, folder))
        out.setdefault("folders", []).extend({"path": d, "scope": label} for d in dirs if d != folder)
    out["tree"] = "\n\n".join(trees)
    out["files"] = [public(r, ctx) for r in rows]
    out["count"] = len(rows)
    out["truncated"] = truncated
    out["scope"] = ("project" + (" + global" if (ctx.get("project") or {}).get("use_global_files") else "")
                    if ctx.get("project") else "global")
    return out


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
    return {"id": f["id"], "path": full_path(f), "name": f["filename"], "offset": offset, "length": len(part),
            "total_chars": len(text), "next_offset": end if end < len(text) else None, "content": part}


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
        folder = clean_folder(args.get("folder"))
        files = [f for f in await svc.files.visible(scope_of(ctx), folder=folder or None) if f["status"] == "ready"]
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
                    "file_id": f["id"], "path": full_path(f), "name": f["filename"], "line": i + 1, "text": line[:300],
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
    folder, name = clean_path(args.get("name"))
    mode = str(args.get("mode") or "create")
    if mode not in ("create", "overwrite", "append"):
        raise ToolError("mode must be create, overwrite or append")
    content = args.get("content")
    if not isinstance(content, str):
        raise ToolError("content must be a string")
    pid = own_project(ctx)
    existing = await svc.files.find_in(name, pid, folder)
    path = P.join(folder, name)
    if existing and mode == "create":
        raise ToolError(
            f"a file named {path!r} already exists here; call file_write with mode 'overwrite' or 'append' "
            "(changing an existing file may need the user's approval), or choose another name", id=existing["id"])
    if not existing and await svc.files.folder_exists(pid, path):
        raise ToolError(f"{path!r} is a folder; give a file name inside it, e.g. {path}/notes.md")
    ctype = content_type_for(name)
    created_folders: list[str] = []
    if existing:
        if mode == "append":
            if not is_text_file(existing):
                raise ToolError("only text files can be appended to")
            content = await svc.files.raw_text(existing) + content
        data = content.encode("utf-8")
        _check_size(svc, data)
        await svc.changes.before_modify(ctx, existing)
        row = await svc.files.replace_content(existing["id"], data, ctype)
        action = "overwritten" if mode == "overwrite" else "appended"
    else:
        data = content.encode("utf-8")
        _check_size(svc, data)
        if not data:
            raise ToolError("content is empty")
        try:
            created_folders = await svc.files.ensure_folder(pid, folder)
        except AppError as exc:
            raise ToolError(f"cannot create folder {folder!r}: a file with that name is in the way") from exc
        row = await svc.files.save_bytes(name, ctype, data, pid, folder, on_conflict="error")
        await svc.changes.created(ctx, row, created_folders)
        action = "created"
    out = {"ok": True, "action": action, "id": row["id"], "path": full_path(row), "name": row["filename"],
           "size": row["size"], "scope": "project" if row.get("project_id") else "global"}
    if created_folders:
        out["created_folders"] = created_folders
    return out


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
    await svc.changes.before_modify(ctx, f)
    row = await svc.files.replace_content(f["id"], data, f.get("content_type") or content_type_for(f["filename"]))
    return {"ok": True, "id": row["id"], "path": full_path(row), "name": row["filename"],
            "replacements": n if args.get("replace_all") else 1,
            "size": row["size"]}


async def file_delete(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    ref = str(args.get("file") or "").strip()
    if ref.endswith("/") or not ref:
        target = await _resolve_folder(svc, ref, ctx)
        if not target:
            raise ToolError(f"folder not found: {ref!r}; call file_list to see the tree")
    else:
        try:
            f = await _resolve(svc, ref, ctx)
        except ToolError:
            target = await _resolve_folder(svc, ref, ctx)
            if not target:
                raise
        else:
            await svc.changes.before_delete(ctx, f)
            await svc.files.delete(f["id"])
            return {"ok": True, "deleted": {"id": f["id"], "path": full_path(f), "name": f["filename"]}}
    pid, path = target
    await svc.changes.before_folder_delete(ctx, pid, path)
    res = await svc.files.delete_folder(pid, path)
    return {"ok": True, "deleted_folder": path + "/", "scope": "project" if pid else "global", **res}


async def file_move(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    """Move/rename a file (also across folders and scopes) or a folder (within its scope)."""
    ref = str(args.get("file") or "").strip()
    to = args.get("to")
    to = str(to).strip() if to not in (None, "") else None
    folder_target = None
    f = None
    if ref.endswith("/"):
        folder_target = await _resolve_folder(svc, ref, ctx)
        if not folder_target:
            raise ToolError(f"folder not found: {ref!r}; call file_list to see the tree")
    else:
        try:
            f = await _resolve(svc, ref, ctx)
        except ToolError:
            folder_target = await _resolve_folder(svc, ref, ctx)
            if not folder_target:
                raise
    scope = args.get("scope")
    if scope not in (None, "", "project", "global"):
        raise ToolError("scope must be 'project' or 'global'")
    if scope == "project" and not ctx.get("project"):
        raise ToolError("this conversation is not in a project")

    if folder_target:
        pid, path = folder_target
        if scope and (scope == "global") != (pid is None):
            raise ToolError("folders can only be moved within their scope; move the files one by one instead")
        if args.get("new_name"):
            dest = P.join(P.parent(path), clean_folder(args.get("new_name")))
        elif to is None:
            raise ToolError("give 'to' (the new folder path) or 'new_name'")
        elif to in ("/", ""):
            dest = P.basename(path)
        elif to.endswith("/") or await svc.files.folder_exists(pid, clean_folder(to)):
            dest = P.join(clean_folder(to), P.basename(path))
        else:
            dest = clean_folder(to)
        try:
            res = await svc.files.move_folder(pid, path, dest)
            await svc.changes.folder_moved(ctx, pid, path, res["path"])
        except AppError as exc:
            raise ToolError({"files.name_taken": f"{dest!r} already exists there",
                             "files.move_into_itself": "a folder cannot be moved into itself",
                             "files.path_too_deep": f"the result would be nested more than {P.MAX_DEPTH} levels",
                             }.get(exc.code, exc.code)) from exc
        return {"ok": True, "folder": res["path"] + "/", "moved_from": path + "/", "scope": "project" if pid else "global"}

    assert f is not None
    dest_pid: Any = f["project_id"]
    if scope == "project":
        dest_pid = ctx["project"]["id"]
    elif scope == "global":
        dest_pid = None
    ext = os.path.splitext(f["filename"])[1]
    dest_folder, dest_name = f["path"], f["filename"]
    if to is not None:
        if to in ("/",):
            dest_folder = ""
        elif to.endswith("/") or await svc.files.folder_exists(dest_pid, clean_folder(to)):
            dest_folder = clean_folder(to)
        else:
            dest_folder, dest_name = clean_path(to, default_ext=ext, text_only=False)
    if args.get("new_name"):
        dest_name = clean_name(args.get("new_name"), default_ext=ext, text_only=False)
    if (dest_pid, dest_folder, dest_name) == (f["project_id"], f["path"], f["filename"]):
        raise ToolError("nothing to change: give 'to' (a new path or folder), new_name and/or scope")
    if svc.changes.active(ctx):  # folders the move creates, recorded first so undo removes them last
        missing = [d for d in P.ancestors(dest_folder) if d and not await svc.files.folder_exists(dest_pid, d)]
        await svc.changes.folders_created(ctx, dest_pid, missing)
    await svc.changes.before_move(ctx, f)
    try:
        row = await svc.files.relocate(f["id"], project_id=dest_pid, folder=dest_folder, filename=dest_name)
    except AppError as exc:
        if exc.code == "files.name_taken":
            clash = await svc.files.find_in(dest_name, dest_pid, dest_folder)
            raise ToolError(f"a file named {P.join(dest_folder, dest_name)!r} already exists there",
                            **({"id": clash["id"]} if clash else {})) from exc
        raise
    return {"ok": True, "id": row["id"], "path": full_path(row), "name": row["filename"],
            "moved_from": full_path(f), "scope": "project" if row.get("project_id") else "global"}


async def folder_create(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    path = clean_folder(args.get("path"))
    if not path:
        raise ToolError("path is required, e.g. reports/2026")
    pid = own_project(ctx)
    try:
        created = await svc.files.ensure_folder(pid, path)
    except AppError as exc:
        raise ToolError(f"cannot create {path!r}: a file with that name is in the way") from exc
    await svc.changes.folders_created(ctx, pid, created)
    return {"ok": True, "folder": path + "/", "created": created, "already_existed": not created,
            "scope": "project" if pid else "global"}


async def read_inputs(svc: "Services", refs: list[Any], ctx: dict[str, Any], workdir: str) -> list[str]:
    """Copy knowledge-base files into a run_python working directory, keeping their folders."""
    out: list[str] = []
    for ref in refs[:20]:
        f = await _resolve(svc, ref, ctx)
        rel = full_path(f)
        dest = os.path.join(workdir, *rel.split("/"))
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        await svc.storage.download_to(f["s3_key"], dest)
        out.append(rel)
    return out
