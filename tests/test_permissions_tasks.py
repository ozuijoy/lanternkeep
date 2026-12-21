"""Tool permissions (global + per project, built-in + MCP), scheduled unattended tasks, server-side batching."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import uuid

import pytest

from agent import permissions as perms
from agent.chat import Live, coalesce_deltas
from agent.scheduler import clean_schedule, next_run
from agent.tools import BUILTIN_MODES, TOOLS, build_toolbox
from tests.conftest import new_conv, read_sse, send, wait_gen


def uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def reset_perms(client):
    yield
    await client.patch("/api/settings", json={"tool_permissions": {}, "unattended_approval": "deny"})


@pytest.fixture
async def mcp_server(client, mcp):
    r = await client.post("/api/mcp", json={"name": "perm" + uid()[:4], "url": mcp["base"] + "/mcp"})
    assert r.status_code == 200, r.text
    srv = r.json()
    yield srv
    await client.delete(f"/api/mcp/{srv['id']}")


async def run_call(client, llm, app_server, cid, name, args):
    llm["ctl"].push({"tool_calls": [{"id": f"c_{uid()}", "name": name, "arguments": args}]}, {"text": "fin"})
    gid = await send(client, cid, "go")
    return gid, await read_sse(client, gid)


async def last_tool(client, cid):
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    return [m for m in conv["messages"] if m["role"] == "tool"][-1]["content"]


# ------------------------------------------------------------------ resolution unit tests
def test_defaults_match_the_documented_policy():
    d = {k: v["default"] for k, v in TOOLS.items()}
    assert d["file_write"] == "auto" and d["http_request"] == "auto"
    assert d["file_edit"] == d["file_delete"] == d["file_move"] == d["run_python"] == "ask"
    for ro in ("knowledge_search", "file_list", "file_read", "file_search", "web_search", "web_fetch", "calculator",
               "current_time", "conversation_search", "todo_read", "memory_list"):
        assert d[ro] == "allow", ro
    assert BUILTIN_MODES["memory_save"] == ["allow", "off"]
    assert "auto" not in BUILTIN_MODES["run_python"]


def test_resolution_order():
    glob = {"tools": {"web_fetch": "ask"}, "mcp_servers": {"s1": "allow"}, "mcp_tools": {"s1": {"t2": "off"}}}
    proj = {"tools": {"calculator": "off"}, "mcp_servers": {"s2": "off"}, "mcp_tools": {"s1": {"t3": "ask"}}}
    assert perms.builtin_mode("web_fetch", "allow", glob, proj) == "ask"
    assert perms.builtin_mode("calculator", "allow", glob, proj) == "off"
    assert perms.builtin_mode("calculator", "allow", glob, None) == "allow"
    assert perms.mcp_mode("s1", "t1", glob, proj) == "allow"   # global server
    assert perms.mcp_mode("s1", "t2", glob, proj) == "off"     # global tool beats global server
    assert perms.mcp_mode("s1", "t3", glob, proj) == "ask"     # project tool beats everything
    assert perms.mcp_mode("s2", "t1", glob, proj) == "off"     # project server
    assert perms.mcp_mode("s3", "t1", glob, proj) == "ask"     # default


async def test_permission_validation(client, reset_perms):
    r = await client.patch("/api/settings", json={"tool_permissions": {"tools": {"run_python": "auto"}}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "permissions.invalid"
    r = await client.patch("/api/settings", json={"tool_permissions": {"tools": {"nope": "allow"}}})
    assert r.json()["error"]["code"] == "permissions.unknown_tool"
    r = await client.patch("/api/settings", json={"tool_permissions": {"tools": {"memory_save": "ask"}}})
    assert r.status_code == 400
    r = await client.patch("/api/settings", json={"tool_permissions": {"tools": {"calculator": "inherit", "web_fetch": "off"}}})
    assert r.status_code == 200 and r.json()["tool_permissions"] == {"tools": {"web_fetch": "off"}, "mcp_servers": {}, "mcp_tools": {}}
    r = await client.post("/api/projects", json={"name": "bad", "tool_permissions": {"tools": {"calculator": "sometimes"}}})
    assert r.status_code == 400
    r = await client.post("/api/projects", json={"name": "bad", "unattended_approval": "maybe"})
    assert r.status_code == 400


async def test_catalog_lists_every_tool(client, mcp_server):
    cat = (await client.get("/api/tools")).json()
    names = {t["name"] for t in cat["builtin"]}
    assert names == set(TOOLS)
    srv = next(s for s in cat["mcp"] if s["id"] == mcp_server["id"])
    assert srv["tools"][0]["name"] == "echo" and srv["tools"][0]["exposed"].startswith("mcp__")


# ------------------------------------------------------------------ enforcement in the loop
async def test_off_tool_not_offered_and_rejected(client, llm, app_server, reset_perms):
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"calculator": "off"}}})
    cid = await new_conv(client)
    gid, events = await run_call(client, llm, app_server, cid, "calculator", {"expression": "1+1"})
    first_req = llm["ctl"].requests[-2]
    assert "calculator" not in {t["function"]["name"] for t in first_req["tools"]}
    res = json.loads(await last_tool(client, cid))
    assert res["error"] == "tool_disabled"
    assert not [e for e in events if e["type"] == "approval"]


async def test_ask_mode_on_builtin(client, llm, app_server, reset_perms):
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"calculator": "ask"}}})
    cid = await new_conv(client)
    gid, events = await run_call(client, llm, app_server, cid, "calculator", {"expression": "6*7"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["kind"] == "tool" and events[-1]["status"] == "waiting_approval"
    r = await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert r.json()["resumed"]
    assert await wait_gen(app_server["svc"], gid) == "done"
    assert json.loads(await last_tool(client, cid))["result"] == 42


async def test_allow_mode_skips_approval_for_risky_tool(client, llm, app_server, reset_perms):
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"run_python": "allow"}}})
    cid = await new_conv(client)
    gid, events = await run_call(client, llm, app_server, cid, "run_python", {"code": "print('free')"})
    assert events[-1]["status"] == "done" and not [e for e in events if e["type"] == "approval"]
    assert json.loads(await last_tool(client, cid))["stdout"].strip() == "free"


async def test_mcp_modes(client, llm, mcp, app_server, mcp_server, reset_perms):
    sid = mcp_server["id"]
    name = f"mcp__{mcp_server['name']}__echo"
    mcp["ctl"].calls.clear()
    # server allowed globally -> runs without approval
    await client.patch("/api/settings", json={"tool_permissions": {"mcp_servers": {sid: "allow"}}})
    cid = await new_conv(client)
    gid, events = await run_call(client, llm, app_server, cid, name, {"text": "hi"})
    assert events[-1]["status"] == "done" and mcp["ctl"].calls == [{"name": "echo", "arguments": {"text": "hi"}}]
    # per-tool off beats the server's allow
    await client.patch("/api/settings", json={"tool_permissions": {"mcp_servers": {sid: "allow"}, "mcp_tools": {sid: {"echo": "off"}}}})
    gid, events = await run_call(client, llm, app_server, cid, name, {"text": "again"})
    assert json.loads(await last_tool(client, cid))["error"] == "tool_disabled"
    assert len(mcp["ctl"].calls) == 1
    # a project can turn the server back to ask
    pj = (await client.post("/api/projects", json={"name": "mcp-proj", "tool_permissions": {"mcp_tools": {sid: {"echo": "ask"}}}})).json()
    pcid = await new_conv(client, project_id=pj["id"])
    gid, events = await run_call(client, llm, app_server, pcid, name, {"text": "p"})
    assert events[-1]["status"] == "waiting_approval"
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["kind"] == "mcp"
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    assert await wait_gen(app_server["svc"], gid) == "done"


async def test_project_override_and_inherit(client, llm, app_server, reset_perms):
    svc = app_server["svc"]
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"web_fetch": "ask"}}})
    pj = (await client.post("/api/projects", json={"name": "ovr", "tool_permissions": {"tools": {"web_fetch": "off", "calculator": "inherit"}}})).json()
    assert pj["tool_permissions"] == {"tools": {"web_fetch": "off"}, "mcp_servers": {}, "mcp_tools": {}}
    project = await svc.projects.get(pj["id"])
    box = await build_toolbox(svc, {"project": project})
    assert "web_fetch" not in box.modes and box.modes["calculator"] == "allow"
    box = await build_toolbox(svc, {"project": None})
    assert box.modes["web_fetch"] == "ask"
    pj = (await client.patch(f"/api/projects/{pj['id']}", json={"tool_permissions": {}})).json()
    project = await svc.projects.get(pj["id"])
    assert (await build_toolbox(svc, {"project": project})).modes["web_fetch"] == "ask"


async def test_tool_turned_off_while_waiting(client, llm, app_server, reset_perms):
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"calculator": "ask"}}})
    cid = await new_conv(client)
    gid, events = await run_call(client, llm, app_server, cid, "calculator", {"expression": "2+2"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"calculator": "off"}}})
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert await wait_gen(app_server["svc"], gid) == "done"
    assert json.loads(await last_tool(client, cid))["error"] == "tool_disabled"


# ------------------------------------------------------------------ schedules
def test_schedule_math():
    utc = dt.timezone.utc
    t0 = dt.datetime(2026, 12, 20, 10, 7, 30, tzinfo=utc)  # a Sunday
    assert next_run({"type": "interval", "minutes": 15}, "UTC", t0) == t0 + dt.timedelta(minutes=15)
    # 09:00 Taipei = 01:00 UTC; already past today -> tomorrow
    assert next_run({"type": "daily", "time": "09:00"}, "Asia/Taipei", t0) == dt.datetime(2026, 12, 21, 1, 0, tzinfo=utc)
    assert next_run({"type": "daily", "time": "23:30"}, "UTC", t0) == dt.datetime(2026, 12, 20, 23, 30, tzinfo=utc)
    # weekdays 09:00 UTC: Sunday -> Monday
    assert next_run({"type": "cron", "expr": "0 9 * * 1-5"}, "UTC", t0) == dt.datetime(2026, 12, 21, 9, 0, tzinfo=utc)
    assert next_run({"type": "cron", "expr": "*/20 * * * *"}, "UTC", t0) == dt.datetime(2026, 12, 20, 10, 20, tzinfo=utc)
    assert next_run({"type": "cron", "expr": "0 0 1 1 *"}, "UTC", t0) == dt.datetime(2027, 1, 1, 0, 0, tzinfo=utc)
    assert next_run({"type": "cron", "expr": "30 8 * * 0"}, "UTC", t0) == dt.datetime(2026, 12, 27, 8, 30, tzinfo=utc)
    # DST: 09:00 New York is 13:00 UTC in summer, 14:00 in winter
    summer = dt.datetime(2026, 7, 1, 0, 0, tzinfo=utc)
    assert next_run({"type": "daily", "time": "09:00"}, "America/New_York", summer).hour == 13
    assert next_run({"type": "daily", "time": "09:00"}, "America/New_York", t0).hour == 14
    for bad in ({"type": "cron", "expr": "61 * * * *"}, {"type": "cron", "expr": "* * *"}, {"type": "daily", "time": "25:00"},
                {"type": "interval", "minutes": 0}, {"type": "weekly"}, {"type": "cron", "expr": "0 0 31 2 *"}):
        with pytest.raises(Exception):
            clean_schedule(bad)


async def test_task_crud_and_validation(client):
    r = await client.post("/api/tasks", json={"name": "x", "prompt": "p", "schedule": {"type": "cron", "expr": "bad"}})
    assert r.status_code == 400 and r.json()["error"]["code"] == "tasks.invalid_schedule"
    r = await client.post("/api/tasks", json={"name": "x", "prompt": "p", "schedule": {"type": "interval", "minutes": 5}, "timezone": "Nowhere/City"})
    assert r.json()["error"]["code"] == "tasks.invalid_timezone"
    r = await client.post("/api/tasks", json={"name": "crud", "prompt": "p", "schedule": {"type": "daily", "time": "7:05"}, "timezone": "Asia/Taipei"})
    assert r.status_code == 200, r.text
    tk = r.json()
    assert tk["schedule"] == {"type": "daily", "time": "07:05"} and tk["next_run_at"]
    r = await client.patch(f"/api/tasks/{tk['id']}", json={"enabled": False})
    assert r.json()["next_run_at"] is None
    r = await client.patch(f"/api/tasks/{tk['id']}", json={"enabled": True, "schedule": {"type": "interval", "minutes": 30}})
    assert r.json()["next_run_at"] is not None
    assert (await client.delete(f"/api/tasks/{tk['id']}")).status_code == 200
    assert (await client.get(f"/api/tasks/{tk['id']}/runs")).status_code == 404


async def wait_run(svc, tid, statuses=("done", "error", "waiting_approval", "skipped", "stopped"), timeout=20):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        rows = await svc.db.fetch("SELECT * FROM task_runs WHERE task_id=%s ORDER BY id DESC", (tid,))
        if rows and rows[0]["status"] in statuses:
            return rows
        await asyncio.sleep(0.05)
    raise TimeoutError(tid)


async def test_unattended_run_auto_denies(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = (await client.post("/api/projects", json={"name": "night", "unattended_approval": "deny"})).json()
    tk = (await client.post("/api/tasks", json={"name": "Nightly", "prompt": "run the report", "project_id": pj["id"],
                                                "schedule": {"type": "interval", "minutes": 60}})).json()
    llm["ctl"].push({"tool_calls": [{"id": "c_un1", "name": "run_python", "arguments": {"code": "print(1)"}}]},
                    {"text": "report done without python"})
    r = await client.post(f"/api/tasks/{tk['id']}/run")
    assert r.status_code == 200, r.text
    runs = await wait_run(svc, tk["id"])
    assert runs[0]["status"] == "done" and runs[0]["trigger"] == "manual"
    task = (await client.get("/api/tasks")).json()
    task = next(t for t in task if t["id"] == tk["id"])
    assert task["last_status"] == "done" and task["conversation_id"]
    conv = (await client.get(f"/api/conversations/{task['conversation_id']}")).json()
    assert conv["project_id"] == pj["id"] and conv["title"] == "Nightly"
    ap = conv["approvals"][0]
    assert ap["status"] == "auto_denied" and ap["tool_name"] == "run_python"
    tool = next(m for m in conv["messages"] if m["role"] == "tool")
    assert "unattended" in json.loads(tool["content"])["message"]
    assert conv["messages"][-1]["content"] == "report done without python"
    gen = await svc.db.fetchrow("SELECT unattended, task_id FROM generations WHERE conversation_id=%s", (conv["id"],))
    assert gen == {"unattended": True, "task_id": tk["id"]}
    # the sidebar marks the task's chat
    convs = (await client.get("/api/conversations")).json()
    assert next(c for c in convs if c["id"] == conv["id"])["is_task"] is True
    # a second run reuses the same chat
    await client.post(f"/api/tasks/{tk['id']}/run")
    runs = await wait_run(svc, tk["id"])
    assert len(runs) == 2 and runs[0]["conversation_id"] == conv["id"]
    await client.delete(f"/api/tasks/{tk['id']}")


async def test_unattended_run_waits_when_configured(client, llm, app_server):
    svc = app_server["svc"]
    pj = (await client.post("/api/projects", json={"name": "waiter", "unattended_approval": "wait"})).json()
    tk = (await client.post("/api/tasks", json={"name": "Wait", "prompt": "do it", "project_id": pj["id"],
                                                "schedule": {"type": "interval", "minutes": 60}})).json()
    llm["ctl"].push({"tool_calls": [{"id": "c_w1", "name": "run_python", "arguments": {"code": "print(5)"}}]}, {"text": "ok"})
    await client.post(f"/api/tasks/{tk['id']}/run")
    runs = await wait_run(svc, tk["id"])
    assert runs[0]["status"] == "waiting_approval"
    t = next(x for x in (await client.get(f"/api/tasks?project={pj['id']}")).json() if x["id"] == tk["id"])
    assert t["last_status"] == "waiting_approval"
    ap = (await client.get("/api/approvals")).json()
    ap = next(a for a in ap if a["conversation_id"] == runs[0]["conversation_id"])
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    runs = await wait_run(svc, tk["id"], statuses=("done",))
    assert runs[0]["finished_at"] is not None
    await client.delete(f"/api/tasks/{tk['id']}")


async def test_scheduler_tick_claims_once_and_advances(client, llm, app_server):
    svc = app_server["svc"]
    tk = (await client.post("/api/tasks", json={"name": "Tick", "prompt": "tick", "schedule": {"type": "interval", "minutes": 30}})).json()
    await svc.db.execute("UPDATE scheduled_tasks SET next_run_at = now() - interval '1 minute' WHERE id=%s", (tk["id"],))
    await asyncio.gather(svc.scheduler.tick(), svc.scheduler.tick(), svc.scheduler.tick())
    runs = await wait_run(svc, tk["id"])
    await asyncio.sleep(0.3)
    runs = await svc.db.fetch("SELECT * FROM task_runs WHERE task_id=%s", (tk["id"],))
    assert len(runs) == 1 and runs[0]["trigger"] == "schedule"
    row = await svc.db.fetchrow("SELECT next_run_at FROM scheduled_tasks WHERE id=%s", (tk["id"],))
    assert row["next_run_at"] > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=25)
    # not due -> nothing happens
    assert await svc.scheduler.tick() == 0
    await client.delete(f"/api/tasks/{tk['id']}")


async def test_busy_conversation_run_is_skipped(client, llm, app_server):
    svc = app_server["svc"]
    tk = (await client.post("/api/tasks", json={"name": "Busy", "prompt": "slow", "schedule": {"type": "interval", "minutes": 30}})).json()
    llm["ctl"].push({"text": "s" * 60, "chunk": 2, "delay": 0.05})
    first = (await client.post(f"/api/tasks/{tk['id']}/run")).json()
    r = await client.post(f"/api/tasks/{tk['id']}/run")
    assert r.json()["status"] == "skipped" and r.json()["error"] == "chat.busy"
    assert await wait_gen(svc, first["generation_id"]) == "done"
    await asyncio.sleep(0.1)
    st = await svc.db.fetchval("SELECT status FROM task_runs WHERE id=%s", (first["id"],))
    assert st == "done"
    await client.delete(f"/api/tasks/{tk['id']}")


async def test_backup_round_trip_v3(client, app_server, reset_perms):
    svc = app_server["svc"]
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"web_fetch": "ask"}}})
    pj = (await client.post("/api/projects", json={"name": "bk", "unattended_approval": "wait",
                                                   "tool_permissions": {"tools": {"run_python": "allow"}}})).json()
    tk = (await client.post("/api/tasks", json={"name": "BK", "prompt": "p", "project_id": pj["id"],
                                                "schedule": {"type": "cron", "expr": "0 9 * * 1"}})).json()
    data = (await client.get("/api/backup/export")).json()
    assert data["version"] == 4
    assert data["settings"]["tool_permissions"]["tools"] == {"web_fetch": "ask"}
    p = next(x for x in data["projects"] if x["id"] == pj["id"])
    assert p["tool_permissions"]["tools"] == {"run_python": "allow"} and p["unattended_approval"] == "wait"
    assert any(t["id"] == tk["id"] for t in data["scheduled_tasks"])
    # delete, then import: the project and the task come back
    await client.delete(f"/api/projects/{pj['id']}")
    assert (await client.get(f"/api/tasks/{tk['id']}/runs")).status_code == 404
    r = await client.post("/api/backup/import", json=data)
    assert r.status_code == 200, r.text
    assert r.json()["imported"]["scheduled_tasks"] >= 1
    back = await svc.projects.get(pj["id"])
    assert back["unattended_approval"] == "wait" and back["tool_permissions"]["tools"] == {"run_python": "allow"}
    t = await svc.scheduler.get(tk["id"])
    assert t["project_id"] == pj["id"] and t["next_run_at"] is not None
    await client.delete(f"/api/tasks/{tk['id']}")


# ------------------------------------------------------------------ server-side batching
def test_coalesce_deltas_merges_only_contiguous():
    q: asyncio.Queue = asyncio.Queue()
    from collections import deque

    for ev in ({"type": "delta", "message_id": 1, "pos": 2, "text": "cd"},
               {"type": "delta", "message_id": 1, "pos": 4, "text": "\U0001F680"},  # 2 UTF-16 units
               {"type": "delta", "message_id": 1, "pos": 6, "text": "e"},
               {"type": "message_end", "message": {}},
               {"type": "delta", "message_id": 1, "pos": 7, "text": "f"}):
        q.put_nowait(ev)
    pending: deque = deque()
    out = coalesce_deltas({"type": "delta", "message_id": 1, "pos": 0, "text": "ab"}, q, pending)
    assert out == {"type": "delta", "message_id": 1, "pos": 0, "text": "abcd\U0001F680e"}
    assert pending[0]["type"] == "message_end" and q.qsize() == 1


def test_live_text_pieces():
    live = Live("g", "c")
    live.parts[5] = []
    for piece in ("a", "b", "c"):
        live.parts[5].append(piece)
    assert live.text(5) == "abc" and live.parts[5] == ["abc"] and live.partial == {5: "abc"}


async def test_streaming_db_writes_are_batched(client, llm, app_server, monkeypatch):
    svc = app_server["svc"]
    writes = []
    real = svc.db.execute

    async def counting(sql, params=None):
        if sql.startswith("UPDATE messages SET content=%s WHERE id=%s"):
            writes.append(1)
        return await real(sql, params)

    monkeypatch.setattr(svc.db, "execute", counting)
    text = "token " * 400
    llm["ctl"].push({"text": text, "chunk": 2, "delay": 0.002})  # ~1200 deltas over ~2.5 s
    cid = await new_conv(client)
    gid = await send(client, cid, "stream a lot")
    events = await read_sse(client, gid, timeout=30)
    deltas = [e for e in events if e["type"] == "delta"]
    assert "".join(d["text"] for d in deltas) == text
    assert len(writes) <= 8, len(writes)  # one write per 0.75 s, not one per token
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["messages"][-1]["content"] == text
