"""Skills (Agent Skills / SKILL.md style): name + short description + Markdown body.

Only an index (name + description) of the skills available to a chat goes into the system
prompt; the model reads a skill's full body on demand through the built-in `load_skill` tool.

Built-in skills ship as files in `skills_builtin/` (model-facing text, independent of the UI
language). They are synced into the `skills` table at startup: their text is read-only and
follows the shipped file; only their enabled flag is user state.
"""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from .db import Database, Jsonb
from .errors import AppError

BUILTIN_DIR = Path(__file__).resolve().parent / "skills_builtin"
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_NAME = 64
MAX_DESCRIPTION = 1024
MAX_BODY = 100_000
MAX_FILE = 200_000
COLS = "id, name, description, body, meta, enabled, builtin, created_at, updated_at"


# ------------------------------------------------------------------ SKILL.md parsing
def _unquote(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        inner = v[1:-1]
        if v[0] == '"':
            try:
                return json.loads(v)
            except ValueError:
                return inner
        return inner.replace("''", "'")
    return v


def parse_skill_md(text: str) -> dict[str, Any]:
    """Parse a SKILL.md: optional `---` front matter (simple `key: value` YAML subset,
    including `>` / `|` block scalars), then the Markdown body.
    Returns {"name", "description", "body", "meta"} (meta = other scalar keys)."""
    text = (text or "").replace("\r\n", "\n").lstrip("\ufeff")
    fm: dict[str, str] = {}
    body = text
    if text.startswith("---\n") or text.strip() == "---":
        end = text.find("\n---", 4)
        if end >= 0:
            block = text[4:end]
            rest = text[end + 4:]
            body = rest[1:] if rest.startswith("\n") else rest
            lines = block.split("\n")
            i = 0
            while i < len(lines):
                line = lines[i]
                m = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
                i += 1
                if not m:
                    continue
                key, val = m.group(1), m.group(2).strip()
                if val in (">", "|", ">-", "|-", ">+", "|+"):
                    parts: list[str] = []
                    while i < len(lines) and (lines[i].startswith((" ", "\t")) or not lines[i].strip()):
                        parts.append(lines[i].strip())
                        i += 1
                    joined = (" " if val.startswith(">") else "\n").join(p for p in parts)
                    fm[key] = joined.strip()
                elif val == "":
                    # nested mapping / list (e.g. metadata:) - keep the raw indented block
                    parts = []
                    while i < len(lines) and lines[i].startswith((" ", "\t")):
                        parts.append(lines[i])
                        i += 1
                    if parts:
                        fm[key] = "\n".join(parts)
                else:
                    fm[key] = _unquote(val)
    name = fm.pop("name", "").strip()
    description = " ".join(fm.pop("description", "").split())
    return {"name": name, "description": description, "body": body.strip("\n"), "meta": fm}


def _yaml_scalar(v: str) -> str:
    if v == "" or re.search(r"[:#\n\"'{}\[\],&*!|>%@`]", v) or v != v.strip():
        return json.dumps(v, ensure_ascii=False)
    return v


def to_skill_md(skill: dict[str, Any]) -> str:
    lines = ["---", f"name: {skill['name']}", f"description: {_yaml_scalar(skill.get('description') or '')}"]
    for k, v in (skill.get("meta") or {}).items():
        if not re.match(r"^[A-Za-z0-9_-]+$", str(k)):
            continue
        v = str(v)
        if "\n" in v:
            lines.append(f"{k}:")
            lines.extend(v.split("\n"))
        else:
            lines.append(f"{k}: {_yaml_scalar(v)}")
    lines.append("---")
    return "\n".join(lines) + "\n\n" + (skill.get("body") or "").strip("\n") + "\n"


def validate(name: str, description: str, body: str) -> tuple[str, str, str]:
    name = (name or "").strip()
    if not name or len(name) > MAX_NAME or not NAME_RE.match(name):
        raise AppError("skills.invalid_name", 400)
    description = " ".join((description or "").split())
    if not description or len(description) > MAX_DESCRIPTION:
        raise AppError("skills.invalid_description", 400)
    body = (body or "").strip("\n")
    if len(body) > MAX_BODY:
        raise AppError("skills.body_too_long", 400)
    return name, description, body


def builtin_files() -> list[dict[str, Any]]:
    out = []
    for p in sorted(BUILTIN_DIR.glob("*.md")):
        s = parse_skill_md(p.read_text(encoding="utf-8"))
        s["id"] = "builtin-" + s["name"]
        out.append(s)
    return out


# ------------------------------------------------------------------ store
class SkillStore:
    def __init__(self, db: Database) -> None:
        self.db = db

    async def sync_builtins(self) -> None:
        """Insert or refresh shipped skills; keep the user's enabled flag."""
        async with self.db.connection() as conn:
            async with conn.transaction():
                for s in builtin_files():
                    await conn.execute(
                        """INSERT INTO skills (id, name, description, body, meta, enabled, builtin)
                           VALUES (%s,%s,%s,%s,%s,true,true)
                           ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, description=EXCLUDED.description,
                               body=EXCLUDED.body, meta=EXCLUDED.meta, builtin=true, updated_at=now()
                           WHERE skills.body IS DISTINCT FROM EXCLUDED.body
                              OR skills.description IS DISTINCT FROM EXCLUDED.description
                              OR skills.name IS DISTINCT FROM EXCLUDED.name""",
                        (s["id"], s["name"], s["description"], s["body"], Jsonb(s["meta"])),
                    )

    async def list(self) -> list[dict[str, Any]]:
        return await self.db.fetch(f"SELECT {COLS} FROM skills ORDER BY builtin DESC, name")

    async def get(self, sid: str) -> dict[str, Any]:
        row = await self.db.fetchrow(f"SELECT {COLS} FROM skills WHERE id=%s", (sid,))
        if not row:
            raise AppError("skills.not_found", 404)
        return row

    async def by_name(self, name: str) -> dict[str, Any] | None:
        return await self.db.fetchrow(f"SELECT {COLS} FROM skills WHERE name=%s", (name,))

    async def create(self, name: str, description: str, body: str, enabled: bool = True,
                     meta: dict[str, Any] | None = None) -> dict[str, Any]:
        name, description, body = validate(name, description, body)
        if await self.by_name(name):
            raise AppError("skills.duplicate_name", 409, name=name)
        sid = "s" + uuid.uuid4().hex[:12]
        await self.db.execute(
            "INSERT INTO skills (id, name, description, body, meta, enabled) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (sid, name, description, body, Jsonb(meta or {}), bool(enabled)),
        )
        return await self.get(sid)

    async def update(self, sid: str, data: dict[str, Any]) -> dict[str, Any]:
        cur = await self.get(sid)
        sets: list[str] = []
        params: list[Any] = []
        content_keys = {"name", "description", "body"} & set(data)
        if content_keys:
            if cur["builtin"]:
                raise AppError("skills.builtin_readonly", 400)
            name, description, body = validate(
                data.get("name", cur["name"]), data.get("description", cur["description"]), data.get("body", cur["body"])
            )
            if name != cur["name"]:
                other = await self.by_name(name)
                if other and other["id"] != sid:
                    raise AppError("skills.duplicate_name", 409, name=name)
            sets += ["name=%s", "description=%s", "body=%s"]
            params += [name, description, body]
        if "enabled" in data:
            if not isinstance(data["enabled"], bool):
                raise AppError("request.invalid", 400)
            sets.append("enabled=%s")
            params.append(data["enabled"])
        if sets:
            await self.db.execute(f"UPDATE skills SET {', '.join(sets)}, updated_at=now() WHERE id=%s", (*params, sid))
        return await self.get(sid)

    async def delete(self, sid: str) -> None:
        cur = await self.get(sid)
        if cur["builtin"]:
            raise AppError("skills.builtin_readonly", 400)
        await self.db.execute("DELETE FROM skills WHERE id=%s", (sid,))

    async def import_md(self, text: str, enabled: bool = True) -> dict[str, Any]:
        if len(text or "") > MAX_FILE:
            raise AppError("skills.body_too_long", 400)
        parsed = parse_skill_md(text)
        if not parsed["name"] or not parsed["description"]:
            raise AppError("skills.invalid_file", 400)
        return await self.create(parsed["name"], parsed["description"], parsed["body"], enabled, parsed["meta"])

    # ------------------------------------------------------------ per chat
    async def available(self, project: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Skills a chat may use: enabled skills, narrowed by the project's custom subset."""
        if project and project.get("skill_mode") == "custom":
            return await self.db.fetch(
                f"""SELECT {COLS} FROM skills s WHERE s.enabled
                      AND EXISTS (SELECT 1 FROM project_skills ps WHERE ps.project_id=%s AND ps.skill_id=s.id)
                    ORDER BY s.name""",
                (project["id"],),
            )
        return await self.db.fetch(f"SELECT {COLS} FROM skills WHERE enabled ORDER BY name")

    @staticmethod
    def prompt_index(skills: list[dict[str, Any]]) -> str:
        if not skills:
            return ""
        lines = [
            "Skills: specialised instructions you can load on demand. Before doing a task that a skill covers, "
            "call load_skill with its exact name and follow the instructions it returns. Do not load skills you do not need.",
            "Available skills:",
        ]
        lines += [f"- {s['name']}: {s['description']}" for s in skills]
        return "\n".join(lines)
