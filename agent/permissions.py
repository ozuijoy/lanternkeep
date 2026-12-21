"""Tool permissions: Allow / Ask / Off per tool (plus "auto" for tools with a safe and a risky
use), set globally (Settings > Tools & permissions) and overridden per project.

Shape of a permission map (the global `tool_permissions` setting and `projects.tool_permissions`):
    {"tools": {"<builtin>": mode}, "mcp_servers": {"<server id>": mode}, "mcp_tools": {"<server id>": {"<tool>": mode}}}
A missing entry (or "inherit") means: use the next level. Resolution for a built-in tool:
project tool -> global tool -> the tool's default. For an MCP tool: project tool -> project server ->
global tool -> global server -> "ask".
"""
from __future__ import annotations

from typing import Any

from .errors import AppError

MODES = ("allow", "auto", "ask", "off")
OVERRIDE = ("inherit",) + MODES
UNATTENDED = ("allow", "wait", "deny")  # scheduled runs: run Ask tools / wait for approval / deny them
TASK_POLICIES = ("inherit",) + UNATTENDED
MCP_DEFAULT = "ask"


def _clean_mode(v: Any, allowed: tuple[str, ...] | list[str]) -> str:
    if v not in allowed:
        raise AppError("permissions.invalid", 400)
    return v


def clean_map(data: Any, builtin_modes: dict[str, list[str]], allow_inherit: bool) -> dict[str, Any]:
    """Validate a permission map. `inherit` entries are dropped (that is what a missing entry means)."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise AppError("permissions.invalid", 400)
    out: dict[str, Any] = {"tools": {}, "mcp_servers": {}, "mcp_tools": {}}
    extra = ("inherit",) if allow_inherit else ()
    for name, mode in (data.get("tools") or {}).items():
        if name not in builtin_modes:
            raise AppError("permissions.unknown_tool", 400, name=name)
        mode = _clean_mode(mode, (*extra, *builtin_modes[name]))
        if mode != "inherit":
            out["tools"][name] = mode
    std = (*extra, "allow", "ask", "off")
    for sid, mode in (data.get("mcp_servers") or {}).items():
        if not isinstance(sid, str) or len(sid) > 64:
            raise AppError("permissions.invalid", 400)
        mode = _clean_mode(mode, std)
        if mode != "inherit":
            out["mcp_servers"][sid] = mode
    for sid, tools in (data.get("mcp_tools") or {}).items():
        if not isinstance(sid, str) or len(sid) > 64 or not isinstance(tools, dict) or len(tools) > 1000:
            raise AppError("permissions.invalid", 400)
        sub = {}
        for tname, mode in tools.items():
            if not isinstance(tname, str) or len(tname) > 200:
                raise AppError("permissions.invalid", 400)
            mode = _clean_mode(mode, ("inherit", "allow", "ask", "off"))
            if mode != "inherit":
                sub[tname] = mode
        if sub:
            out["mcp_tools"][sid] = sub
    return out


def builtin_mode(name: str, default: str, glob: dict[str, Any], project: dict[str, Any] | None) -> str:
    p = ((project or {}).get("tools") or {}).get(name)
    if p and p != "inherit":
        return p
    g = (glob.get("tools") or {}).get(name)
    if g and g != "inherit":
        return g
    return default


def mcp_mode(server_id: str, tool: str, glob: dict[str, Any], project: dict[str, Any] | None) -> str:
    project = project or {}
    for m in (
        ((project.get("mcp_tools") or {}).get(server_id) or {}).get(tool),
        (project.get("mcp_servers") or {}).get(server_id),
        ((glob.get("mcp_tools") or {}).get(server_id) or {}).get(tool),
        (glob.get("mcp_servers") or {}).get(server_id),
    ):
        if m and m != "inherit":
            return m
    return MCP_DEFAULT
