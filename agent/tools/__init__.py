"""Built-in tools, their permissions and dispatch, plus MCP tools exposed with a server prefix.

Every tool has a permission mode (see agent/permissions.py):
  * allow - runs immediately
  * auto  - (file_write, http_request) safe uses run immediately, risky ones ask first
  * ask   - the loop pauses until the user approves or denies in the UI (or, in an unattended
            run, is denied automatically / waits, per the project's setting)
  * off   - not offered to the model; a call to it anyway is rejected
memory_save / memory_delete are proposals: they never write anything until the user confirms in
the UI, whatever the mode (only allow/off apply to them).
"""
from __future__ import annotations

import datetime as dt
import json
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .. import permissions as perms
from ..errors import AppError
from ..mcp import TOOL_PREFIX
from . import kb, web

if TYPE_CHECKING:
    from ..services import Services

STD = ["allow", "ask", "off"]
AUTO = ["allow", "auto", "ask", "off"]
PROPOSE = ["allow", "off"]


def _obj(props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or []}


FILE_REF = {"type": "string", "description": "File id, or its path from the root such as notes/2026/plan.md (see file_list)."}
ORGANIZE = (
    " Keep the files organized: put new files in sensible folders (for example reports/, notes/2026/, data/, "
    "drafts/) instead of the root, and reuse the existing structure; call file_list first to see it.")

# name -> (group, modes, default mode, spec). Names, descriptions and parameter descriptions are
# never localized, whatever the UI language.
TOOLS: dict[str, dict[str, Any]] = {
    "knowledge_search": {"group": "files", "modes": STD, "default": "allow", "spec": {
        "description": "Search the user's uploaded files (knowledge base). Returns the most relevant text chunks.",
        "parameters": _obj({
            "query": {"type": "string", "description": "What to look for."},
            "limit": {"type": "integer", "description": "Max results (1-10).", "default": 6},
        }, ["query"])}},
    "file_list": {"group": "files", "modes": STD, "default": "allow", "needs_storage": True, "spec": {
        "description": (
            "List the knowledge-base folders and files visible in this conversation (the project's files, plus "
            "global files if the project includes them; outside a project: global files). Returns a text tree "
            "and each file's id, path, size, type, updated time and text status. Call it before writing files "
            "so new files fit the existing folder structure."),
        "parameters": _obj({
            "folder": {"type": "string", "description": "Optional folder to list, e.g. notes/2026 (default: the root)."},
            "recursive": {"type": "boolean", "default": True,
                          "description": "Include sub-folders (default true); false lists only the folder's own entries."},
            "name_filter": {"type": "string", "description": "Optional case-insensitive substring of the file path."},
        })}},
    "file_read": {"group": "files", "modes": STD, "default": "allow", "needs_storage": True, "spec": {
        "description": (
            "Read a file's extracted text by id or path, in pages. Returns total_chars and next_offset; "
            "call again with offset=next_offset to continue."),
        "parameters": _obj({
            "file": FILE_REF,
            "offset": {"type": "integer", "description": "Character offset to start at (default 0).", "default": 0},
            "limit": {"type": "integer", "description": f"Characters to return (default {kb.READ_DEFAULT}, max {kb.READ_MAX}).",
                      "default": kb.READ_DEFAULT},
        }, ["file"])}},
    "file_search": {"group": "files", "modes": STD, "default": "allow", "needs_storage": True, "spec": {
        "description": (
            "Grep-style search of the text of files in this conversation's scope. Returns matching lines with "
            "file paths, line numbers and surrounding lines. Use knowledge_search for meaning-based search."),
        "parameters": _obj({
            "pattern": {"type": "string", "description": "Text to find (or a Python regular expression if regex is true)."},
            "regex": {"type": "boolean", "description": "Treat pattern as a regular expression.", "default": False},
            "case_sensitive": {"type": "boolean", "default": False, "description": "Match case exactly."},
            "file": {"type": "string", "description": "Optional: only search this file (id or path)."},
            "folder": {"type": "string", "description": "Optional: only search files inside this folder (recursively)."},
            "context": {"type": "integer", "description": "Lines of context before and after (0-5).", "default": 1},
            "max_results": {"type": "integer", "description": "Max matching lines (1-100).", "default": 30},
        }, ["pattern"])}},
    "file_write": {"group": "files", "modes": AUTO, "default": "auto", "needs_storage": True, "spec": {
        "description": (
            "Create a text file in the knowledge base (stored and indexed like an upload) in this conversation's "
            "scope: the project if the chat is in one, otherwise global. The name is a path such as "
            "reports/2026/q1-summary.md; missing folders are created. mode=create fails if the path exists; "
            "overwrite replaces it; append adds to its end. Changing an existing file may need the user's "
            "approval. Text formats only (.md, .txt, .json, .csv, .py, ...); .md is added if there is no extension."
            + ORGANIZE),
        "parameters": _obj({
            "name": {"type": "string", "description": "File path, e.g. notes/meeting-2026-03-01.md (folders are created)."},
            "content": {"type": "string", "description": "The full text to write (or to append)."},
            "mode": {"type": "string", "enum": ["create", "overwrite", "append"], "default": "create",
                     "description": "create (default), overwrite or append."},
        }, ["name", "content"])}},
    "file_edit": {"group": "files", "modes": STD, "default": "ask", "needs_storage": True, "spec": {
        "description": (
            "Edit a text file by exact string replacement. old_string must match exactly once unless "
            "replace_all is true. Read the file first so old_string matches exactly."),
        "parameters": _obj({
            "file": FILE_REF,
            "old_string": {"type": "string", "description": "Exact text to replace."},
            "new_string": {"type": "string", "description": "Replacement text."},
            "replace_all": {"type": "boolean", "default": False, "description": "Replace every occurrence."},
        }, ["file", "old_string", "new_string"])}},
    "file_delete": {"group": "files", "modes": STD, "default": "ask", "needs_storage": True, "spec": {
        "description": (
            "Delete a knowledge-base file (its stored object and its index), or a whole folder with everything "
            "inside it: give the folder path ending in '/', e.g. drafts/old/."),
        "parameters": _obj({"file": {"type": "string",
                                     "description": "File id or path, or a folder path ending in '/'."}}, ["file"])}},
    "file_move": {"group": "files", "modes": STD, "default": "ask", "needs_storage": True, "spec": {
        "description": (
            "Move or rename a file or a folder. 'to' is the new path (archive/2025/plan.md), or an existing "
            "folder (or a path ending in '/') to move it into, or '/' for the root. Missing folders are created. "
            "A file can also move between this chat's project and the global files with 'scope'; folders move "
            "within their scope." + ORGANIZE),
        "parameters": _obj({
            "file": {"type": "string", "description": "File id or path, or a folder path ending in '/'."},
            "to": {"type": "string", "description": "New path, or a destination folder ending in '/' (optional)."},
            "new_name": {"type": "string", "description": "New name only, keeping the folder (optional)."},
            "scope": {"type": "string", "enum": ["project", "global"], "description": "Move a file to the project or to global files (optional)."},
        }, ["file"])}},
    "folder_create": {"group": "files", "modes": STD, "default": "allow", "needs_storage": True, "spec": {
        "description": (
            "Create a folder (and any missing parent folders) in this conversation's scope, e.g. reports/2026. "
            "Creating a folder that exists is not an error. file_write creates folders by itself; use this "
            "for an empty folder or to set up a structure first." + ORGANIZE),
        "parameters": _obj({"path": {"type": "string", "description": "Folder path, e.g. research/sources."}}, ["path"])}},
    "web_search": {"group": "web", "modes": STD, "default": "allow", "spec": {
        "description": "Search the web. Returns titles, URLs and snippets.",
        "parameters": _obj({"query": {"type": "string", "description": "Search query."},
                            "limit": {"type": "integer", "default": 5, "description": "Max results (1-10)."}}, ["query"])}},
    "web_fetch": {"group": "web", "modes": STD, "default": "allow", "spec": {
        "description": "Fetch a public web page by URL and return its text content (truncated).",
        "parameters": _obj({"url": {"type": "string", "description": "http(s) URL."}}, ["url"])}},
    "http_request": {"group": "web", "modes": AUTO, "default": "auto", "spec": {
        "description": (
            "Send an HTTP request (GET, HEAD, POST, PUT, PATCH, DELETE) to a public URL and return status, headers "
            "and body (size-capped). Private and internal addresses are blocked. Requests that change data "
            "(anything but GET/HEAD) may need the user's approval."),
        "parameters": _obj({
            "method": {"type": "string", "enum": ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"], "default": "GET",
                       "description": "HTTP method."},
            "url": {"type": "string", "description": "http(s) URL."},
            "headers": {"type": "object", "description": "Request headers.", "additionalProperties": {"type": "string"}},
            "body": {"type": "string", "description": "Raw request body (ignored if json is given)."},
            "json": {"description": "JSON request body (sets Content-Type: application/json)."},
            "timeout": {"type": "number", "description": "Seconds (1-60, default 20).", "default": 20},
        }, ["url"])}},
    "run_python": {"group": "code", "modes": STD, "default": "ask", "spec": {
        "description": (
            "Run Python 3 code in a separate process with a time limit and memory limit, in an empty temporary "
            "working directory that is deleted afterwards. Returns stdout, stderr and the exit code. Print what you "
            "need. input_files copies knowledge-base files into the working directory at their paths "
            "(notes/a.csv -> ./notes/a.csv); output_files saves files the code wrote back to the knowledge base at "
            "the same relative path (out/chart.png -> folder out/), as new files in this conversation's scope."),
        "parameters": _obj({
            "code": {"type": "string", "description": "Python source to run."},
            "input_files": {"type": "array", "items": {"type": "string"}, "description": "File ids or paths to copy in (optional)."},
            "output_files": {"type": "array", "items": {"type": "string"},
                             "description": "Relative paths in the working directory to save to the knowledge base, e.g. reports/chart.png (optional)."},
        }, ["code"])}},
    "calculator": {"group": "code", "modes": STD, "default": "allow", "spec": {
        "description": (
            "Evaluate an arithmetic expression exactly: + - * / // % ** (or ^), parentheses, and functions like "
            "sqrt, log, sin, factorial, round, min, max; constants pi, e."),
        "parameters": _obj({"expression": {"type": "string", "description": "Expression, e.g. (2+3)*sqrt(16)."}}, ["expression"])}},
    "current_time": {"group": "utility", "modes": STD, "default": "allow", "spec": {
        "description": "Get the current date and time in UTC and, if a timezone is given, in that timezone.",
        "parameters": _obj({"timezone": {"type": "string", "description": "Optional IANA timezone, e.g. Asia/Taipei."}})}},
    "conversation_search": {"group": "utility", "modes": STD, "default": "allow", "spec": {
        "description": (
            "Search the user's past conversations (titles and messages) in this chat's scope: the project's chats, "
            "or chats outside projects. Returns snippets with conversation ids and titles."),
        "parameters": _obj({"query": {"type": "string", "description": "Words to look for."},
                            "limit": {"type": "integer", "default": 10, "description": "Max results (1-30)."}}, ["query"])}},
    "todo_write": {"group": "utility", "modes": STD, "default": "allow", "spec": {
        "description": (
            "Set this conversation's task list (replaces it). Use it to plan multi-step work and update item "
            "statuses as you go; the user sees the list."),
        "parameters": _obj({"items": {"type": "array", "description": "The whole list, in order.", "items": _obj({
            "content": {"type": "string", "description": "The task."},
            "status": {"type": "string", "enum": ["pending", "in_progress", "done"], "description": "Its status."},
        }, ["content", "status"])}}, ["items"])}},
    "todo_read": {"group": "utility", "modes": STD, "default": "allow", "spec": {
        "description": "Read this conversation's task list.", "parameters": _obj({})}},
    "memory_save": {"group": "memory", "modes": PROPOSE, "default": "allow", "spec": {
        "description": (
            "Propose a long-term memory about the user (a durable fact or preference). "
            "The user must confirm it before it is saved. Keep it short and self-contained."),
        "parameters": _obj({"content": {"type": "string", "description": "The memory."}}, ["content"])}},
    "memory_list": {"group": "memory", "modes": STD, "default": "allow", "spec": {
        "description": "List saved long-term memories with their ids.", "parameters": _obj({})}},
    "memory_delete": {"group": "memory", "modes": PROPOSE, "default": "allow", "spec": {
        "description": "Propose deleting a saved memory by id. The user must confirm.",
        "parameters": _obj({"id": {"type": "integer", "description": "Memory id."}}, ["id"])}},
    "artifact": {"group": "utility", "modes": STD, "default": "allow", "spec": {
        "description": (
            "Publish an artifact: standalone content the user sees in a side pane next to the chat, where they can "
            "preview it, switch versions, copy it, download it or save it to their files. Use it for substantial, "
            "self-contained output (an HTML page or small app, an SVG image, a Markdown document, a Mermaid diagram, "
            "or a code file), not for short snippets or ordinary answers. HTML must be one complete page with inline "
            "CSS and JavaScript; it runs in a sandbox without network access. To change an artifact, call this again "
            "with the same id and the complete new content: it becomes the next version. Mention the artifact briefly "
            "in your reply instead of repeating its content."),
        "parameters": _obj({
            "id": {"type": "string", "description": "Short identifier such as pricing-page; reuse it to publish a new version."},
            "type": {"type": "string", "enum": ["html", "svg", "markdown", "mermaid", "code"], "description": "Kind of content."},
            "title": {"type": "string", "description": "Title shown to the user."},
            "content": {"type": "string", "description": "The complete content of this version."},
            "language": {"type": "string", "description": "For type=code: the language, e.g. python."},
        }, ["id", "type", "title", "content"])}},
    "load_skill": {"group": "skills", "modes": STD, "default": "allow", "spec": {
        "description": (
            "Load the full instructions of a skill listed under 'Available skills' in the system prompt. "
            "Call it before doing a task the skill covers, then follow the returned instructions."),
        "parameters": _obj({"name": {"type": "string", "description": "Exact skill name from the list."}}, ["name"])}},
}
BUILTIN_SPECS = {k: v["spec"] for k, v in TOOLS.items()}  # kept for callers of the old name
BUILTIN_MODES = {k: v["modes"] for k, v in TOOLS.items()}
PROPOSE_TOOLS = {"memory_save", "memory_delete"}
FILE_CHANGING = {"file_write", "file_edit", "file_delete", "file_move", "folder_create", "run_python"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# Plan mode (read-only): only these tools are offered; http_request only for GET/HEAD; no MCP tools.
PLAN_TOOLS = {"knowledge_search", "file_list", "file_read", "file_search", "web_search", "web_fetch", "http_request",
              "calculator", "current_time", "conversation_search", "todo_write", "todo_read", "memory_list", "load_skill",
              "artifact"}
DISABLED_RESULT = "This tool is turned off in the user's tool permissions."


@dataclass
class ToolBox:
    specs: list[dict[str, Any]]
    mcp_map: dict[str, tuple[str, str]] = field(default_factory=dict)
    modes: dict[str, str] = field(default_factory=dict)  # offered tool -> effective mode

    def kind(self, name: str) -> str:
        """auto (run now), propose, approve (always ask), maybe (auto: depends on the call), off."""
        mode = self.modes.get(name)
        if mode is None or mode == "off":
            return "off"
        if name in PROPOSE_TOOLS:
            return "propose"
        if mode == "ask":
            return "approve"
        if mode == "auto":
            return "maybe"
        return "auto"


async def search_config(svc: "Services") -> tuple[str, str, str]:
    """(provider, api key, base url) of the configured web search provider."""
    provider = await svc.settings.get("web_search_provider") or ""
    need = web.SEARCH_NEEDS.get(provider)
    key = await svc.settings.secret(f"{provider}_api_key") if need == "key" else ""
    url = (await svc.settings.get("searxng_url") or "") if need == "url" else ""
    return provider, key, url


async def global_permissions(svc: "Services") -> dict[str, Any]:
    return await svc.settings.get("tool_permissions") or {}


async def build_toolbox(svc: "Services", ctx: dict[str, Any] | None = None) -> ToolBox:
    ctx = ctx or {}
    glob = await global_permissions(svc)
    proj = (ctx.get("project") or {}).get("tool_permissions") or {}
    profile = ctx.get("profile") or None
    if profile:  # an agent profile: its own toolset, and its permission overrides above the project's
        from ..extras import layer_permissions

        proj = layer_permissions(proj, profile.get("tool_permissions"))
    allowed = set(profile["tools"]) if profile and profile.get("tools") is not None else None
    search_ok = web.search_ready(*await search_config(svc))
    plan = ctx.get("mode") == "plan"
    specs: list[dict[str, Any]] = []
    modes: dict[str, str] = {}
    for name, meta in TOOLS.items():
        if plan and name not in PLAN_TOOLS:
            continue
        if allowed is not None and name not in allowed:
            continue
        if name == "web_search" and not search_ok:
            continue
        if name == "load_skill" and not ctx.get("skills"):
            continue
        if meta.get("needs_storage") and not svc.storage.enabled:
            continue
        mode = perms.builtin_mode(name, meta["default"], glob, proj)
        if mode not in meta["modes"]:
            mode = meta["default"]
        if mode == "off":
            continue
        modes[name] = mode
        specs.append({"type": "function", "function": {"name": name, **meta["spec"]}})
    if plan or (profile and not profile.get("mcp", True)):
        return ToolBox(specs, {}, modes)
    mcp_specs, mapping = await svc.mcp.tool_specs()
    kept: dict[str, tuple[str, str]] = {}
    for spec in mcp_specs:
        name = spec["function"]["name"]
        sid, tool = mapping[name]
        mode = perms.mcp_mode(sid, tool, glob, proj)
        if mode == "off":
            continue
        modes[name] = mode
        kept[name] = (sid, tool)
        specs.append(spec)
    return ToolBox(specs, kept, modes)


async def approval_reason(svc: "Services", name: str, args: dict[str, Any], ctx: dict[str, Any]) -> str | None:
    """For a tool in "auto" mode: why this call needs approval, or None when it can run now."""
    if name == "file_write":
        return await kb.write_needs_approval(svc, args, ctx)
    if name == "http_request":
        method = str(args.get("method") or "GET").upper()
        return None if method in SAFE_METHODS else "http_method"
    return None


def parse_args(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {"value": v}
    except ValueError:
        return {"_raw": raw[:2000]}


def _dump(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)


async def run_auto_tool(
    svc: "Services", name: str, args: dict[str, Any], conversation_id: str, ctx: dict[str, Any] | None = None,
) -> str:
    ctx = {**(ctx or {}), "conversation_id": conversation_id}
    try:
        if name in TOOLS and TOOLS[name].get("needs_storage") and not svc.storage.enabled:
            return _dump({"error": "storage_not_configured",
                          "message": "Object storage (S3) is not configured, so file tools are unavailable."})
        if name == "knowledge_search":
            limit = max(1, min(int(args.get("limit") or 6), 10))
            hits = await svc.files.search(str(args.get("query", "")), k=limit, scope=kb.scope_of(ctx))
            return _dump({"results": hits})
        if name == "web_search":
            provider, key, url = await search_config(svc)
            return await web.web_search(svc.http, provider, key, str(args.get("query", "")), int(args.get("limit") or 5), url)
        if name == "load_skill":
            wanted = str(args.get("name", "")).strip()
            skill = next((s for s in ctx.get("skills") or [] if s["name"] == wanted), None)
            if not skill:
                names = [s["name"] for s in ctx.get("skills") or []]
                return _dump({"error": f"unknown or disabled skill {wanted!r}", "available": names})
            return _dump({"name": skill["name"], "description": skill["description"], "instructions": skill["body"]})
        if name == "web_fetch":
            via = bool(await svc.settings.get("web_fetch_via_jina"))
            jkey = await svc.settings.secret("jina_api_key") if via else ""
            return await web.web_fetch(svc.http, str(args.get("url", "")), jkey, via)
        if name == "http_request":
            return _dump(await web.http_request(svc.http, args))
        if name == "memory_list":
            rows = await svc.memories.list()
            return _dump({"memories": [{"id": r["id"], "content": r["content"]} for r in rows]})
        if name == "calculator":
            from .calc import CalcError, calculate

            try:
                return _dump({"expression": str(args.get("expression", "")), "result": calculate(args.get("expression", ""))})
            except CalcError as exc:
                return _dump({"error": str(exc)})
        if name == "current_time":
            return _dump(current_time(args.get("timezone")))
        if name == "conversation_search":
            return _dump(await conversation_search(svc, args, ctx))
        if name == "todo_write":
            return _dump(await svc.conversations.set_todos(conversation_id, args.get("items")))
        if name == "todo_read":
            return _dump({"items": (await svc.conversations.get_meta(conversation_id)).get("todos") or []})
        if name == "run_python":
            return _dump(await run_python(svc, args, ctx))
        if name == "artifact":
            a = await svc.artifacts.publish(conversation_id, args, ctx.get("tool_call_id"))
            return _dump({"ok": True, "artifact_id": a["id"], "id": a["key"], "version": a["version"], "type": a["type"],
                          "title": a["title"], "message": "Shown to the user in the artifact pane."})
        fn = {"file_list": kb.file_list, "file_read": kb.file_read, "file_search": kb.file_search,
              "file_write": kb.file_write, "file_edit": kb.file_edit, "file_delete": kb.file_delete,
              "file_move": kb.file_move, "folder_create": kb.folder_create}.get(name)
        if fn:
            return _dump(await fn(svc, args, ctx))
    except kb.ToolError as exc:
        return _dump({"error": str(exc), **exc.extra})
    except AppError as exc:
        return _dump({"error": exc.code, **{k: str(v) for k, v in exc.params.items()}})
    except (TypeError, ValueError) as exc:
        return _dump({"error": f"bad arguments: {exc}"})
    return _dump({"error": f"unknown tool {name}"})


def current_time(tz: Any) -> dict[str, Any]:
    now = dt.datetime.now(dt.timezone.utc)
    out: dict[str, Any] = {"utc": now.isoformat(timespec="seconds"), "unix": int(now.timestamp()),
                           "weekday_utc": now.strftime("%A")}
    if tz:
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

        try:
            local = now.astimezone(ZoneInfo(str(tz)))
        except (ZoneInfoNotFoundError, ValueError):
            out["error"] = f"unknown timezone {tz!r}"
            return out
        off = local.utcoffset() or dt.timedelta()
        mins = int(off.total_seconds() // 60)
        out.update({"timezone": str(tz), "local": local.isoformat(timespec="seconds"),
                    "weekday": local.strftime("%A"),
                    "utc_offset": f"{'+' if mins >= 0 else '-'}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"})
    return out


async def conversation_search(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from ..files import _like_pattern, query_terms

    q = str(args.get("query") or "").strip()[:300]
    if not q:
        raise kb.ToolError("query is required")
    limit = max(1, min(int(args.get("limit") or 10), 30))
    terms = query_terms(q)[:8] or [q.lower()]
    pats = [_like_pattern(t) for t in terms]
    project = ctx.get("project")
    scope_sql = "c.project_id = %s" if project else "c.project_id IS NULL"
    scope_params: list[Any] = [project["id"]] if project else []
    rows = await svc.db.fetch(
        f"""SELECT m.id AS message_id, m.role, m.content, m.created_at, c.id AS conversation_id, c.title,
                   (SELECT count(*) FROM unnest(%s::text[]) p WHERE m.content ILIKE p OR c.title ILIKE p) AS hits
            FROM messages m JOIN conversations c ON c.id = m.conversation_id
            WHERE {scope_sql} AND c.id <> %s AND m.role IN ('user','assistant')
              AND (m.content ILIKE ANY(%s::text[]) OR c.title ILIKE ANY(%s::text[]))
            ORDER BY hits DESC, m.created_at DESC LIMIT %s""",
        [pats, *scope_params, ctx.get("conversation_id") or "", pats, pats, limit],
    )
    out = []
    for r in rows:
        text = r["content"] or ""
        low = text.lower()
        pos = min((p for p in (low.find(t) for t in terms) if p >= 0), default=0)
        start = max(0, pos - 120)
        out.append({"conversation_id": r["conversation_id"], "title": r["title"], "message_id": r["message_id"],
                    "role": r["role"], "created_at": str(r["created_at"]),
                    "snippet": ("..." if start else "") + text[start:start + 400]})
    return {"results": out}


async def run_python(svc: "Services", args: dict[str, Any], ctx: dict[str, Any]) -> dict[str, Any]:
    from . import pyexec

    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        raise kb.ToolError("code is required")
    if len(code) > 200_000:
        raise kb.ToolError("code is too long")
    inputs = args.get("input_files") or []
    outputs = args.get("output_files") or []
    if not isinstance(inputs, list) or not isinstance(outputs, list):
        raise kb.ToolError("input_files and output_files must be lists")
    if (inputs or outputs) and not svc.storage.enabled:
        raise kb.ToolError("object storage (S3) is not configured, so input_files/output_files are unavailable")
    timeout = float(await svc.settings.get("run_python_timeout"))
    mem = int(await svc.settings.get("run_python_memory_mb"))

    async def prepare(workdir: str) -> list[str]:
        return await kb.read_inputs(svc, inputs, ctx, workdir) if inputs else []

    async def collect(workdir: str) -> dict[str, Any]:
        saved, errors = [], []
        for rel in outputs[:20]:
            p = pyexec.safe_rel(workdir, str(rel))
            if p is None or not p.is_file():
                errors.append({"path": str(rel), "error": "not found in the working directory"})
                continue
            size = p.stat().st_size
            if size == 0 or size > svc.files.max_bytes:
                errors.append({"path": str(rel), "error": "empty or larger than the upload limit"})
                continue
            try:
                folder, base = kb.clean_path(str(rel) or p.name, default_ext="", text_only=False)
            except kb.ToolError as exc:
                errors.append({"path": str(rel), "error": str(exc)})
                continue
            pid = kb.own_project(ctx)
            ctype = kb.content_type_for(base) if os.path.splitext(base)[1].lower() in kb.WRITE_EXTS else _guess(base)
            row = await svc.files.save_bytes(base, ctype, p.read_bytes(), pid, folder, on_conflict="rename")
            await svc.changes.created(ctx, row)
            saved.append({"id": row["id"], "path": kb.full_path(row), "name": row["filename"], "size": row["size"]})
        out: dict[str, Any] = {}
        if saved:
            out["saved_files"] = saved
        if errors:
            out["output_errors"] = errors
        return out

    return await pyexec.run(code, timeout, mem, svc.files.max_bytes, prepare, collect if outputs else None)


def _guess(name: str) -> str:
    import mimetypes

    return mimetypes.guess_type(name)[0] or "application/octet-stream"


async def run_mcp_tool(svc: "Services", box: ToolBox, name: str, args: dict[str, Any]) -> str:
    target = box.mcp_map.get(name)
    if not target:
        return json.dumps({"error": f"unknown or disabled MCP tool {name}"})
    try:
        return await svc.mcp.call_tool(target[0], target[1], args)
    except AppError as exc:
        return json.dumps({"error": exc.code})


def is_mcp(name: str) -> bool:
    return name.startswith(TOOL_PREFIX)
