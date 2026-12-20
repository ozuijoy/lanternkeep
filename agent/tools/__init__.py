"""Built-in tools and dispatch, plus MCP tools exposed with a server prefix.

Tool kinds:
  * auto      - executed immediately (knowledge_search, web_search, web_fetch, memory_list, load_skill)
  * propose   - recorded as a pending proposal; the user confirms in the UI; the loop does not wait
                (memory_save, memory_delete)
  * approve   - the loop pauses until the user approves or denies in the UI (every MCP tool)
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ..errors import AppError
from ..mcp import TOOL_PREFIX
from . import web

if TYPE_CHECKING:
    from ..services import Services

BUILTIN_SPECS: dict[str, dict[str, Any]] = {
    "knowledge_search": {
        "description": "Search the user's uploaded files (knowledge base). Returns the most relevant text chunks.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for."},
                "limit": {"type": "integer", "description": "Max results (1-10).", "default": 6},
            },
            "required": ["query"],
        },
    },
    "web_search": {
        "description": "Search the web. Returns titles, URLs and snippets.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "default": 5}},
            "required": ["query"],
        },
    },
    "web_fetch": {
        "description": "Fetch a public web page by URL and return its text content (truncated).",
        "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
    },
    "memory_save": {
        "description": (
            "Propose a long-term memory about the user (a durable fact or preference). "
            "The user must confirm it before it is saved. Keep it short and self-contained."
        ),
        "parameters": {"type": "object", "properties": {"content": {"type": "string"}}, "required": ["content"]},
    },
    "memory_list": {
        "description": "List saved long-term memories with their ids.",
        "parameters": {"type": "object", "properties": {}},
    },
    "memory_delete": {
        "description": "Propose deleting a saved memory by id. The user must confirm.",
        "parameters": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]},
    },
    "load_skill": {
        "description": (
            "Load the full instructions of a skill listed under 'Available skills' in the system prompt. "
            "Call it before doing a task the skill covers, then follow the returned instructions."
        ),
        "parameters": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Exact skill name from the list."}},
            "required": ["name"],
        },
    },
}

PROPOSE_TOOLS = {"memory_save", "memory_delete"}


@dataclass
class ToolBox:
    specs: list[dict[str, Any]]
    mcp_map: dict[str, tuple[str, str]] = field(default_factory=dict)

    def kind(self, name: str) -> str:
        if name.startswith(TOOL_PREFIX):
            return "approve"
        if name in PROPOSE_TOOLS:
            return "propose"
        return "auto"


async def search_config(svc: "Services") -> tuple[str, str, str]:
    """(provider, api key, base url) of the configured web search provider."""
    provider = await svc.settings.get("web_search_provider") or ""
    need = web.SEARCH_NEEDS.get(provider)
    key = await svc.settings.secret(f"{provider}_api_key") if need == "key" else ""
    url = (await svc.settings.get("searxng_url") or "") if need == "url" else ""
    return provider, key, url


async def build_toolbox(svc: "Services", ctx: dict[str, Any] | None = None) -> ToolBox:
    names = ["knowledge_search", "web_fetch", "memory_save", "memory_list", "memory_delete"]
    if web.search_ready(*await search_config(svc)):
        names.insert(1, "web_search")
    if ctx and ctx.get("skills"):
        names.append("load_skill")
    specs = [{"type": "function", "function": {"name": n, **BUILTIN_SPECS[n]}} for n in names]
    mcp_specs, mapping = await svc.mcp.tool_specs()
    return ToolBox(specs + mcp_specs, mapping)


def parse_args(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {"value": v}
    except ValueError:
        return {"_raw": raw[:2000]}


async def run_auto_tool(
    svc: "Services", name: str, args: dict[str, Any], conversation_id: str, ctx: dict[str, Any] | None = None,
) -> str:
    ctx = ctx or {}
    try:
        if name == "knowledge_search":
            limit = max(1, min(int(args.get("limit") or 6), 10))
            project = ctx.get("project")
            scope = {"project_id": project["id"], "include_global": project["use_global_files"]} if project else {}
            hits = await svc.files.search(str(args.get("query", "")), k=limit, scope=scope)
            return json.dumps({"results": hits}, ensure_ascii=False, default=str)
        if name == "web_search":
            provider, key, url = await search_config(svc)
            return await web.web_search(svc.http, provider, key, str(args.get("query", "")), int(args.get("limit") or 5), url)
        if name == "load_skill":
            wanted = str(args.get("name", "")).strip()
            skill = next((s for s in ctx.get("skills") or [] if s["name"] == wanted), None)
            if not skill:
                names = [s["name"] for s in ctx.get("skills") or []]
                return json.dumps({"error": f"unknown or disabled skill {wanted!r}", "available": names}, ensure_ascii=False)
            return json.dumps({"name": skill["name"], "description": skill["description"], "instructions": skill["body"]},
                              ensure_ascii=False)
        if name == "web_fetch":
            via = bool(await svc.settings.get("web_fetch_via_jina"))
            jkey = await svc.settings.secret("jina_api_key") if via else ""
            return await web.web_fetch(svc.http, str(args.get("url", "")), jkey, via)
        if name == "memory_list":
            rows = await svc.memories.list()
            return json.dumps({"memories": [{"id": r["id"], "content": r["content"]} for r in rows]}, ensure_ascii=False)
    except AppError as exc:
        return json.dumps({"error": exc.code, **{k: str(v) for k, v in exc.params.items()}})
    except (TypeError, ValueError) as exc:
        return json.dumps({"error": f"bad arguments: {exc}"})
    return json.dumps({"error": f"unknown tool {name}"})


async def run_mcp_tool(svc: "Services", box: ToolBox, name: str, args: dict[str, Any]) -> str:
    target = box.mcp_map.get(name)
    if not target:
        return json.dumps({"error": f"unknown or disabled MCP tool {name}"})
    try:
        return await svc.mcp.call_tool(target[0], target[1], args)
    except AppError as exc:
        return json.dumps({"error": exc.code})
