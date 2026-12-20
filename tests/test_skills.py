"""Skills: SKILL.md parsing, built-ins (English, read-only), CRUD/import/export API, load_skill tool flow."""
from __future__ import annotations

import json
import re

from agent.skills import builtin_files, parse_skill_md, to_skill_md
from agent.tools import BUILTIN_SPECS
from tests.conftest import new_conv, send, wait_gen

CJK = re.compile(r"[\u2e80-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]")


# ------------------------------------------------------------------ parsing
def test_parse_skill_md_variants():
    text = (
        "\ufeff---\r\nname: code-review\r\ndescription: \"Review code: bugs, style\"\r\nlicense: MIT\r\n"
        "metadata:\r\n  author: me\r\n---\r\n# Steps\r\n\r\n1. Read the diff\r\n"
    )
    s = parse_skill_md(text)
    assert s["name"] == "code-review" and s["description"] == "Review code: bugs, style"
    assert s["body"] == "# Steps\n\n1. Read the diff"
    assert s["meta"]["license"] == "MIT" and "author: me" in s["meta"]["metadata"]
    folded = parse_skill_md("---\nname: x\ndescription: >\n  first line\n  second line\n---\nbody")
    assert folded["description"] == "first line second line" and folded["body"] == "body"
    single = parse_skill_md("---\nname: y\ndescription: 'it''s fine'\n---\n")
    assert single["description"] == "it's fine" and single["body"] == ""
    bare = parse_skill_md("# Just markdown\n\nno front matter")
    assert bare["name"] == "" and bare["body"].startswith("# Just markdown")


def test_skill_md_round_trip():
    skill = {"name": "data-cleanup", "description": "Clean CSV data: trim, dedupe, fix dates.", "body": "## Do\n\n- trim\n",
             "meta": {"license": "Apache-2.0", "metadata": "  owner: ops\n  version: 2"}}
    again = parse_skill_md(to_skill_md(skill))
    assert again["name"] == skill["name"] and again["description"] == skill["description"]
    assert again["body"] == skill["body"].strip("\n") and again["meta"]["license"] == "Apache-2.0"
    assert "owner: ops" in again["meta"]["metadata"]


def test_builtin_skills_and_tool_specs_are_english():
    files = builtin_files()
    assert 2 <= len(files) <= 5
    for s in files:
        assert re.fullmatch(r"[a-z0-9-]+", s["name"]) and s["description"] and len(s["body"]) > 200
        for part in (s["name"], s["description"], s["body"]):
            assert not CJK.search(part), s["name"]
            assert all(ord(ch) < 0x2500 for ch in part), s["name"]  # plain English text
    dump = json.dumps(BUILTIN_SPECS, ensure_ascii=False)
    assert not CJK.search(dump) and all(ord(ch) < 128 for ch in dump)


# ------------------------------------------------------------------ API
async def test_builtins_seeded_and_read_only(client):
    skills = (await client.get("/api/skills")).json()
    built = [s for s in skills if s["builtin"]]
    assert {s["name"] for s in built} == {s["name"] for s in builtin_files()}
    b = built[0]
    r = await client.patch(f"/api/skills/{b['id']}", json={"body": "changed"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "skills.builtin_readonly"
    r = await client.delete(f"/api/skills/{b['id']}")
    assert r.json()["error"]["code"] == "skills.builtin_readonly"
    r = await client.patch(f"/api/skills/{b['id']}", json={"enabled": False})
    assert r.status_code == 200 and r.json()["enabled"] is False
    await client.patch(f"/api/skills/{b['id']}", json={"enabled": True})
    r = await client.get(f"/api/skills/{b['id']}/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    assert parse_skill_md(r.text)["name"] == b["name"]


async def test_builtin_sync_keeps_enabled_flag(client, app_server):
    svc = app_server["svc"]
    b = next(s for s in (await client.get("/api/skills")).json() if s["builtin"])
    await client.patch(f"/api/skills/{b['id']}", json={"enabled": False})
    await svc.db.execute("UPDATE skills SET body='stale' WHERE id=%s", (b["id"],))
    await svc.skills.sync_builtins()
    row = await svc.skills.get(b["id"])
    assert row["enabled"] is False and row["body"] == b["body"]
    await client.patch(f"/api/skills/{b['id']}", json={"enabled": True})


async def test_skill_crud_import_export(client):
    r = await client.post("/api/skills", json={"name": "Bad Name", "description": "x", "body": ""})
    assert r.status_code == 400 and r.json()["error"]["code"] == "skills.invalid_name"
    r = await client.post("/api/skills", json={"name": "ok-name", "description": "", "body": ""})
    assert r.json()["error"]["code"] == "skills.invalid_description"
    r = await client.post("/api/skills", json={"name": "release-notes", "description": "Write release notes from a changelog.",
                                               "body": "## Format\n\n- Added\n- Fixed\n"})
    assert r.status_code == 200, r.text
    sk = r.json()
    assert sk["enabled"] is True and sk["builtin"] is False
    r = await client.post("/api/skills", json={"name": "release-notes", "description": "dup", "body": ""})
    assert r.status_code == 409 and r.json()["error"]["code"] == "skills.duplicate_name"
    r = await client.patch(f"/api/skills/{sk['id']}", json={"description": "Draft release notes.", "body": "v2 body"})
    assert r.json()["description"] == "Draft release notes." and r.json()["body"] == "v2 body"
    exported = (await client.get(f"/api/skills/{sk['id']}/export")).text
    assert exported.startswith("---\nname: release-notes\n")
    # import: multipart file, then JSON; duplicates are refused
    md = "---\nname: meeting-minutes\ndescription: Turn a transcript into minutes.\nlicense: MIT\n---\n# Minutes\n\nDecisions first.\n"
    r = await client.post("/api/skills/import", files={"file": ("SKILL.md", md.encode(), "text/markdown")})
    assert r.status_code == 200, r.text
    imp = r.json()
    assert imp["name"] == "meeting-minutes" and imp["body"] == "# Minutes\n\nDecisions first." and imp["meta"]["license"] == "MIT"
    r = await client.post("/api/skills/import", json={"content": md})
    assert r.status_code == 409
    r = await client.post("/api/skills/import", json={"content": "# no front matter"})
    assert r.json()["error"]["code"] == "skills.invalid_file"
    for s in (sk, imp):
        assert (await client.delete(f"/api/skills/{s['id']}")).status_code == 200
    assert (await client.get(f"/api/skills/{sk['id']}")).status_code == 404


# ------------------------------------------------------------------ tool flow
async def test_load_skill_tool_flow(client, llm, app_server):
    r = await client.post("/api/skills", json={"name": "haiku-writer", "description": "Write haiku in 5-7-5.",
                                               "body": "SECRET-BODY-MARKER: count syllables 5, 7, 5."})
    sk = r.json()
    try:
        llm["ctl"].push(
            {"tool_calls": [{"id": "call_ls", "name": "load_skill", "arguments": {"name": "haiku-writer"}}]},
            {"text": "An old silent pond"},
        )
        cid = await new_conv(client)
        gid = await send(client, cid, "write a haiku")
        assert await wait_gen(app_server["svc"], gid) == "done"
        first, second = llm["ctl"].requests[-2:]
        system = first["messages"][0]["content"]
        assert "haiku-writer: Write haiku in 5-7-5." in system and "load_skill" in system
        assert "SECRET-BODY-MARKER" not in system  # only the index goes into the prompt
        assert any(t["function"]["name"] == "load_skill" for t in first["tools"])
        tool_msg = next(m for m in second["messages"] if m["role"] == "tool")
        loaded = json.loads(tool_msg["content"])
        assert loaded["name"] == "haiku-writer" and "SECRET-BODY-MARKER" in loaded["instructions"]
        conv = (await client.get(f"/api/conversations/{cid}")).json()
        assert [m["role"] for m in conv["messages"]] == ["user", "assistant", "tool", "assistant"]

        # disabled skills leave the index and cannot be loaded
        await client.patch(f"/api/skills/{sk['id']}", json={"enabled": False})
        llm["ctl"].push({"tool_calls": [{"id": "call_ls2", "name": "load_skill", "arguments": {"name": "haiku-writer"}}]},
                        {"text": "ok"})
        gid = await send(client, cid, "again")
        await wait_gen(app_server["svc"], gid)
        req = llm["ctl"].requests[-2]
        assert "haiku-writer" not in req["messages"][0]["content"]
        err = json.loads([m for m in llm["ctl"].requests[-1]["messages"] if m["role"] == "tool"][-1]["content"])
        assert "unknown or disabled skill" in err["error"] and "haiku-writer" not in err["available"]
    finally:
        await client.delete(f"/api/skills/{sk['id']}")


async def test_no_skills_means_no_load_skill_tool(client, llm, app_server):
    skills = (await client.get("/api/skills")).json()
    enabled = [s for s in skills if s["enabled"]]
    for s in enabled:
        await client.patch(f"/api/skills/{s['id']}", json={"enabled": False})
    try:
        cid = await new_conv(client)
        gid = await send(client, cid, "hello")
        await wait_gen(app_server["svc"], gid)
        req = llm["ctl"].requests[-1]
        assert all(t["function"]["name"] != "load_skill" for t in req["tools"])
        assert "Available skills" not in req["messages"][0]["content"]
    finally:
        for s in enabled:
            await client.patch(f"/api/skills/{s['id']}", json={"enabled": True})


async def test_model_facing_text_is_english_in_any_ui_language(client, llm, app_server):
    loc = app_server["svc"].locales
    other = next(c for c in loc.locales if c != loc.fallback)
    await client.put("/api/locale", json={"code": other})
    try:
        cid = await new_conv(client)
        gid = await send(client, cid, "hi")
        await wait_gen(app_server["svc"], gid)
        req = llm["ctl"].requests[-1]
        assert not CJK.search(req["messages"][0]["content"])
        assert not CJK.search(json.dumps(req["tools"], ensure_ascii=False))
        assert "web-research" in req["messages"][0]["content"]  # built-in index, in English
    finally:
        await client.patch("/api/settings", json={"ui_locale": ""})
        client.cookies.delete("lang")
