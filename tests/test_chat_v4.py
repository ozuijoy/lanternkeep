"""v4 chat: regenerate / edit / branch, export, provider retries and error codes, streamed tool-call
progress, approval diffs, unattended full access, static asset caching."""
from __future__ import annotations

import json
import uuid
from pathlib import Path

import psycopg
import pytest

from agent import llm as llm_mod
from agent.db import Database
from tests.conftest import drop_db, make_db, new_conv, read_sse, send, wait_gen
from tests.test_tools_v3 import make_project, tool_results


def uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
def fast_retry(monkeypatch):
    monkeypatch.setattr(llm_mod, "BACKOFF_BASE", 0.01)


async def wait_run(svc, tid, n=1, until=("done", "error", "waiting_approval", "skipped", "stopped"), timeout=20):
    """Wait until the task has n runs and the newest is in one of `until`."""
    import asyncio

    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        rows = await svc.db.fetch("SELECT * FROM task_runs WHERE task_id=%s ORDER BY id DESC", (tid,))
        if len(rows) >= n and rows[0]["status"] in until and not svc.engine.live.get(rows[0]["generation_id"] or ""):
            return rows
        await asyncio.sleep(0.05)
    raise TimeoutError(tid)


async def conv_of(client, cid):
    return (await client.get(f"/api/conversations/{cid}")).json()


# ------------------------------------------------------------------ regenerate / edit / branch
async def test_regenerate_edit_and_fork(client, llm, app_server):
    svc = app_server["svc"]
    cid = await new_conv(client)
    llm["ctl"].push({"text": "first answer"})
    await wait_gen(svc, await send(client, cid, "question one"))
    llm["ctl"].push({"text": "second answer"})
    await wait_gen(svc, await send(client, cid, "question two"))
    conv = await conv_of(client, cid)
    users = [m for m in conv["messages"] if m["role"] == "user"]
    # regenerate the last reply
    llm["ctl"].push({"text": "second answer, take two"})
    r = await client.post(f"/api/conversations/{cid}/messages/{users[1]['id']}/rerun", json={})
    assert r.status_code == 200
    await wait_gen(svc, r.json()["generation_id"])
    conv = await conv_of(client, cid)
    assert [m["content"] for m in conv["messages"]] == ["question one", "first answer", "question two", "second answer, take two"]
    # branch at the first answer keeps the original untouched
    first_answer = conv["messages"][1]
    r = await client.post(f"/api/conversations/{cid}/fork", json={"message_id": first_answer["id"]})
    assert r.status_code == 200
    branch = await conv_of(client, r.json()["id"])
    assert [m["content"] for m in branch["messages"]] == ["question one", "first answer"]
    assert branch["title"].startswith("\u2442 ")
    # edit the first question: everything after it is replaced
    llm["ctl"].push({"text": "answer to the edited question"})
    r = await client.post(f"/api/conversations/{cid}/messages/{users[0]['id']}/rerun", json={"content": "question one, edited"})
    await wait_gen(svc, r.json()["generation_id"])
    conv = await conv_of(client, cid)
    assert [m["content"] for m in conv["messages"]] == ["question one, edited", "answer to the edited question"]
    assert llm["ctl"].requests[-1]["messages"][-1] == {"role": "user", "content": "question one, edited"}
    assert (await conv_of(client, branch["id"]))["messages"][1]["content"] == "first answer"
    # errors: not a user message, unknown message, busy
    r = await client.post(f"/api/conversations/{cid}/messages/{conv['messages'][1]['id']}/rerun", json={})
    assert r.status_code == 404 and r.json()["error"]["code"] == "chat.message_not_found"
    llm["ctl"].push({"text": "slow " * 40, "delay": 0.02})
    gid = await send(client, cid, "long one")
    r = await client.post(f"/api/conversations/{cid}/messages/{conv['messages'][0]['id']}/rerun", json={})
    assert r.status_code == 409
    await wait_gen(svc, gid)


async def test_export_markdown_and_json(client, llm, app_server):
    svc = app_server["svc"]
    cid = await new_conv(client, title="Export 測試")
    llm["ctl"].push({"tool_calls": [{"id": "c_x1", "name": "calculator", "arguments": {"expression": "6*7"}}]},
                    {"text": "It is **42**."})
    await wait_gen(svc, await send(client, cid, "what is 6*7?"))
    r = await client.get(f"/api/conversations/{cid}/export", params={"format": "md"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/markdown")
    assert "filename*=UTF-8''Export%20%E6%B8%AC%E8%A9%A6.md" in r.headers["content-disposition"]
    md = r.text
    assert md.startswith("# Export 測試") and "## User" in md and "It is **42**." in md and "calculator" in md and '"result": 42' in md
    r = await client.get(f"/api/conversations/{cid}/export", params={"format": "md"}, cookies={"lang": "zh-TW"})
    assert "## 使用者" in r.text and "## 助理" in r.text and "工具呼叫：calculator" in r.text
    r = await client.get(f"/api/conversations/{cid}/export", params={"format": "json"})
    data = r.json()
    assert data["id"] == cid and [m["role"] for m in data["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert (await client.get(f"/api/conversations/{cid}/export", params={"format": "pdf"})).status_code == 400


# ------------------------------------------------------------------ provider errors
async def test_rate_limit_is_retried_then_succeeds(client, llm, app_server, fast_retry):
    svc = app_server["svc"]
    cid = await new_conv(client)
    llm["ctl"].push({"status": 429, "headers": {"Retry-After": "0"}}, {"status": 503}, {"text": "made it"})
    gid = await send(client, cid, "hi")
    events = await read_sse(client, gid)
    retries = [e for e in events if e["type"] == "retrying"]
    assert [e["attempt"] for e in retries] == [1, 2] and retries[0]["reason"] == "HTTP 429"
    assert events[-1]["status"] == "done"
    assert (await conv_of(client, cid))["messages"][-1]["content"] == "made it"


async def test_provider_error_codes(client, llm, app_server, fast_retry):
    svc = app_server["svc"]
    cases = [({"status": 401}, "llm.auth_failed"), ({"status": 404}, "llm.model_not_found"),
             ({"status": 400, "message": "This model's maximum context length is 8192 tokens"}, "llm.context_too_long"),
             ({"status": 400, "message": "bad thing"}, "llm.http_error")]
    for step, code in cases:
        cid = await new_conv(client)
        llm["ctl"].push(step)
        assert await wait_gen(svc, await send(client, cid, "x")) == "error"
        assert (await conv_of(client, cid))["messages"][-1]["meta"]["error"] == code, step
    cid = await new_conv(client)
    llm["ctl"].push(*[{"status": 429}] * llm_mod.MAX_ATTEMPTS)
    assert await wait_gen(svc, await send(client, cid, "x")) == "error"
    assert (await conv_of(client, cid))["messages"][-1]["meta"]["error"] == "llm.rate_limited"


async def test_tool_args_progress_event(client, llm, app_server):
    cid = await new_conv(client)
    llm["ctl"].push({"tool_calls": [{"id": "c_ta", "name": "calculator", "arguments": {"expression": "1+1"}}]}, {"text": "2"})
    events = await read_sse(client, await send(client, cid, "add"))
    ta = [e for e in events if e["type"] == "tool_args"]
    assert ta and ta[0]["name"] == "calculator" and ta[0]["length"] > 0


# ------------------------------------------------------------------ approval diff preview
async def test_approval_preview_diff(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=False)
    cid = await new_conv(client, project_id=pj["id"])
    from agent.tools import run_auto_tool

    project = await svc.projects.get(pj["id"])
    await run_auto_tool(svc, "file_write", {"name": "docs/plan.md", "content": "# Plan\ndate: 3 March\nowner: Mia\n"}, cid,
                        {"project": project})
    llm["ctl"].push({"tool_calls": [{"id": "c_pv1", "name": "file_write",
                                     "arguments": {"name": "docs/plan.md", "content": "# Plan\ndate: 10 March\nowner: Mia\n", "mode": "overwrite"}}]})
    gid = await send(client, cid, "move the date")
    events = await read_sse(client, gid)
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    r = (await client.get(f"/api/approvals/{ap['id']}/preview")).json()
    assert r["path"] == "docs/plan.md"
    assert "-date: 3 March" in r["diff"] and "+date: 10 March" in r["diff"] and r["diff"].startswith("--- a/docs/plan.md")
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    await wait_gen(svc, gid)
    llm["ctl"].push({"tool_calls": [{"id": "c_pv2", "name": "file_edit",
                                     "arguments": {"file": "docs/plan.md", "old_string": "Mia", "new_string": "Lin"}}]})
    gid = await send(client, cid, "change owner")
    events = await read_sse(client, gid)
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    r = (await client.get(f"/api/approvals/{ap['id']}/preview")).json()
    assert "-owner: Mia" in r["diff"] and "+owner: Lin" in r["diff"]
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    await wait_gen(svc, gid)


# ------------------------------------------------------------------ unattended: full access by default
async def test_unattended_full_access_default_and_overrides(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = (await client.post("/api/projects", json={"name": "auto " + uid()})).json()
    assert pj["unattended_approval"] == "allow"
    tk = (await client.post("/api/tasks", json={"name": "Auto", "prompt": "do it", "project_id": pj["id"],
                                                "schedule": {"type": "interval", "minutes": 60}})).json()
    assert tk["approval_policy"] == "inherit"
    llm["ctl"].push({"tool_calls": [{"id": "c_fa1", "name": "run_python", "arguments": {"code": "print(6*7)"}}]},
                    {"text": "ran it"})
    await client.post(f"/api/tasks/{tk['id']}/run")
    runs = await wait_run(svc, tk["id"])
    assert runs[0]["status"] == "done"
    task = next(t for t in (await client.get("/api/tasks")).json() if t["id"] == tk["id"])
    conv = await conv_of(client, task["conversation_id"])
    ap = conv["approvals"][0]
    assert ap["status"] == "auto_approved" and ap["tool_name"] == "run_python" and ap["decided_at"]
    tool = next(m for m in conv["messages"] if m["role"] == "tool")
    assert "42" in json.loads(tool["content"])["stdout"]
    # a tool set to Off stays off, even with full access
    await client.patch(f"/api/projects/{pj['id']}", json={"tool_permissions": {"tools": {"run_python": "off"}}})
    llm["ctl"].push({"tool_calls": [{"id": "c_fa2", "name": "run_python", "arguments": {"code": "print(1)"}}]}, {"text": "no python"})
    await client.post(f"/api/tasks/{tk['id']}/run")
    await wait_run(svc, tk["id"], n=2)
    conv = await conv_of(client, task["conversation_id"])
    tool = [m for m in conv["messages"] if m["role"] == "tool"][-1]
    assert json.loads(tool["content"])["error"] == "tool_disabled"
    assert "run_python" not in {t["function"]["name"] for t in llm["ctl"].requests[-2].get("tools", [])}
    # the task's own policy overrides the project's
    await client.patch(f"/api/projects/{pj['id']}", json={"tool_permissions": {}})
    r = await client.patch(f"/api/tasks/{tk['id']}", json={"approval_policy": "deny"})
    assert r.status_code == 200 and r.json()["approval_policy"] == "deny"
    llm["ctl"].push({"tool_calls": [{"id": "c_fa3", "name": "run_python", "arguments": {"code": "print(2)"}}]}, {"text": "denied"})
    await client.post(f"/api/tasks/{tk['id']}/run")
    await wait_run(svc, tk["id"], n=3)
    conv = await conv_of(client, task["conversation_id"])
    assert conv["approvals"][-1]["status"] == "auto_denied"
    r = await client.patch(f"/api/tasks/{tk['id']}", json={"approval_policy": "wait"})
    llm["ctl"].push({"tool_calls": [{"id": "c_fa4", "name": "run_python", "arguments": {"code": "print(3)"}}]}, {"text": "after wait"})
    await client.post(f"/api/tasks/{tk['id']}/run")
    runs = await wait_run(svc, tk["id"], n=4, until=("waiting_approval",))
    conv = await conv_of(client, task["conversation_id"])
    assert conv["approvals"][-1]["status"] == "pending"
    await client.post(f"/api/approvals/{conv['approvals'][-1]['id']}", json={"approve": True})
    await wait_run(svc, tk["id"], n=4)
    assert (await client.patch(f"/api/tasks/{tk['id']}", json={"approval_policy": "maybe"})).status_code == 400
    # interactive chats in the same project still ask
    cid = await new_conv(client, project_id=pj["id"])
    llm["ctl"].push({"tool_calls": [{"id": "c_fa5", "name": "run_python", "arguments": {"code": "print(4)"}}]})
    events = await read_sse(client, await send(client, cid, "run"))
    assert next(e for e in events if e["type"] == "approval")["approval"]["status"] == "pending"
    await client.delete(f"/api/tasks/{tk['id']}")


async def test_migration_006_moves_old_default_to_allow():
    name = f"lk_mig6_{uid()}"
    url = make_db(name)
    try:
        root = Path(__file__).resolve().parents[1] / "agent" / "migrations"
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("CREATE TABLE schema_migrations (version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            for path in sorted(root.glob("00[1-5]_*.sql")):
                c.execute(path.read_text())
                c.execute("INSERT INTO schema_migrations (version, name) VALUES (%s,%s)", (int(path.name[:3]), path.stem[4:]))
            c.execute("INSERT INTO projects (id, name) VALUES ('p_old', 'old default')")
            c.execute("INSERT INTO projects (id, name, unattended_approval) VALUES ('p_wait', 'waits', 'wait')")
            c.execute("""INSERT INTO settings (key, value) VALUES ('unattended_approval', '"deny"')""")
            c.execute("""INSERT INTO scheduled_tasks (id, name, prompt, schedule) VALUES ('t1', 'n', 'p', '{"type":"interval","minutes":5}')""")
        db = Database(url)
        await db.open()
        try:
            assert await db.migrate() == [6]
            rows = {r["id"]: r["unattended_approval"] for r in await db.fetch("SELECT id, unattended_approval FROM projects")}
            assert rows == {"p_old": "allow", "p_wait": "wait"}
            assert await db.fetchval("SELECT value FROM settings WHERE key='unattended_approval'") == "allow"
            assert await db.fetchval("SELECT approval_policy FROM scheduled_tasks WHERE id='t1'") == "inherit"
            await db.execute("INSERT INTO projects (id, name) VALUES ('p_new', 'new')")
            assert await db.fetchval("SELECT unattended_approval FROM projects WHERE id='p_new'") == "allow"
        finally:
            await db.close()
    finally:
        drop_db(name)


# ------------------------------------------------------------------ static assets
async def test_static_assets_compressed_and_cached(anon):
    r = await anon.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip"
    assert r.headers["etag"] and "no-cache" in r.headers["cache-control"] and r.headers["vary"] == "Accept-Encoding"
    assert "createFileBrowser" in r.text
    r2 = await anon.get("/static/app.js", headers={"If-None-Match": r.headers["etag"], "Accept-Encoding": "gzip"})
    assert r2.status_code == 304 and not r2.content
    page = await anon.get("/login")
    assert page.status_code == 200
    v = await anon.get("/static/style.css?v=" + "x" * 8)
    assert "immutable" in v.headers["cache-control"]
    plain = await anon.get("/static/app.js", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and len(plain.content) > len(r.content) * 0 and "createFileBrowser" in plain.text
    assert (await anon.get("/static/../agent/config.py")).status_code == 404
    assert (await anon.get("/static/nope.js")).status_code == 404


async def test_json_gzip_and_i18n_etag(client, anon):
    r = await anon.get("/api/i18n/strings/zh-TW", headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and r.headers.get("content-encoding") == "gzip" and r.json()["code"] == "zh-TW"
    r2 = await anon.get("/api/i18n/strings/zh-TW", headers={"If-None-Match": r.headers["etag"]})
    assert r2.status_code == 304
    r = await client.get("/api/tools", headers={"Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip" and r.json()["builtin"]
    r = await client.get("/api/tools", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in r.headers and r.json()["builtin"]
    # SSE and downloads are never compressed by it
    f = (await client.post("/api/files", files={"file": ("plain.txt", b"x" * 5000, "text/plain")})).json()
    r = await client.get(f"/api/files/{f['id']}/content", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in r.headers and r.content == b"x" * 5000
