from __future__ import annotations

import json

import pytest

from tests.conftest import new_conv, read_sse, send, wait_gen


@pytest.fixture
async def mcp_server(client, mcp):
    r = await client.post("/api/mcp", json={"name": "mock", "url": mcp["base"] + "/mcp", "bearer": "mcp-token-xyz"})
    assert r.status_code == 200, r.text
    srv = r.json()
    yield srv
    await client.delete(f"/api/mcp/{srv['id']}")


async def test_mcp_tools_listed_with_prefix(client, mcp_server, mcp, llm, app_server):
    assert [t["name"] for t in mcp_server["tools"]] == ["echo"]
    assert mcp_server["has_auth"] and "mcp-token-xyz" not in json.dumps(mcp_server)
    assert "Bearer mcp-token-xyz" in mcp["ctl"].auth_headers
    cid = await new_conv(client)
    gid = await send(client, cid, "hello")
    await wait_gen(app_server["svc"], gid)
    names = [t["function"]["name"] for t in llm["ctl"].requests[-1]["tools"]]
    assert "mcp__mock__echo" in names


async def test_mcp_approve_flow_survives_reload(client, mcp_server, mcp, llm, app_server):
    svc = app_server["svc"]
    mcp["ctl"].calls.clear()
    llm["ctl"].push(
        {"tool_calls": [{"id": "call_m1", "name": "mcp__mock__echo", "arguments": {"text": "ping"}}]},
        {"text": "the tool said pong-ish"},
    )
    cid = await new_conv(client)
    gid = await send(client, cid, "call the tool")
    events = await read_sse(client, gid)
    assert events[-1] == {"type": "done", "status": "waiting_approval"}
    approval = next(e["approval"] for e in events if e["type"] == "approval")
    assert approval["kind"] == "mcp" and approval["arguments"] == {"text": "ping"} and approval["status"] == "pending"
    assert mcp["ctl"].calls == []  # nothing ran yet
    # "reload": state comes from the DB
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["generation"]["status"] == "waiting_approval"
    assert [a["status"] for a in conv["approvals"]] == ["pending"]
    # cannot send while waiting
    r = await client.post(f"/api/conversations/{cid}/messages", json={"content": "more"})
    assert r.status_code == 409
    r = await client.post(f"/api/approvals/{approval['id']}", json={"approve": True})
    assert r.status_code == 200 and r.json()["resumed"] is True
    assert await wait_gen(svc, gid) == "done"
    assert mcp["ctl"].calls == [{"name": "echo", "arguments": {"text": "ping"}}]
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    tool = next(m for m in conv["messages"] if m["role"] == "tool")
    assert tool["content"] == "echoed: ping" and tool["tool_call_id"] == "call_m1"
    assert conv["messages"][-1]["content"] == "the tool said pong-ish"
    # deciding twice is refused
    r = await client.post(f"/api/approvals/{approval['id']}", json={"approve": False})
    assert r.status_code == 409 and r.json()["error"]["code"] == "approval.already_decided"


async def test_mcp_deny_flow(client, mcp_server, mcp, llm, app_server):
    mcp["ctl"].calls.clear()
    llm["ctl"].push(
        {"tool_calls": [{"id": "call_d1", "name": "mcp__mock__echo", "arguments": {"text": "secret"}}]},
        {"text": "ok, I will not run it"},
    )
    cid = await new_conv(client)
    gid = await send(client, cid, "call the tool")
    await wait_gen(app_server["svc"], gid)
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    ap = conv["approvals"][0]
    r = await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    assert r.json()["status"] == "denied"
    assert await wait_gen(app_server["svc"], gid) == "done"
    assert mcp["ctl"].calls == []
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    tool = next(m for m in conv["messages"] if m["role"] == "tool")
    assert json.loads(tool["content"])["error"] == "denied"
    # the model saw the denial as the tool result
    last_req = llm["ctl"].requests[-1]
    assert any(m["role"] == "tool" and "denied" in m["content"] for m in last_req["messages"])


async def test_stop_while_waiting_cancels(client, mcp_server, llm, app_server):
    llm["ctl"].push({"tool_calls": [{"id": "call_s1", "name": "mcp__mock__echo", "arguments": {"text": "x"}}]})
    cid = await new_conv(client)
    gid = await send(client, cid, "call")
    assert await wait_gen(app_server["svc"], gid) == "waiting_approval"
    await client.post(f"/api/generations/{gid}/stop")
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["generation"]["status"] == "stopped" and conv["approvals"][0]["status"] == "cancelled"
    # next turn works; the dangling tool call gets a synthetic "cancelled" result for the model
    gid2 = await send(client, cid, "never mind")
    assert await wait_gen(app_server["svc"], gid2) == "done"
    msgs = llm["ctl"].requests[-1]["messages"]
    assert any(m["role"] == "tool" and m["tool_call_id"] == "call_s1" and "cancelled" in m["content"] for m in msgs)


async def test_mcp_legacy_sse_transport(client, mcp):
    r = await client.post("/api/mcp", json={"name": "legacy", "url": mcp["base"] + "/sse", "transport": "sse"})
    assert r.status_code == 200, r.text
    srv = r.json()
    try:
        assert [t["name"] for t in srv["tools"]] == ["echo"] and srv["last_error"] is None
    finally:
        await client.delete(f"/api/mcp/{srv['id']}")


async def test_mcp_validation(client):
    r = await client.post("/api/mcp", json={"name": "bad name!", "url": "http://x"})
    assert r.json()["error"]["code"] == "mcp.invalid_name"
    r = await client.post("/api/mcp", json={"name": "down", "url": "http://127.0.0.1:9/mcp"})
    assert r.status_code == 200 and r.json()["last_error"]
    await client.delete(f"/api/mcp/{r.json()['id']}")


async def test_memory_proposal_requires_confirmation(client, llm, app_server):
    for m in (await client.get("/api/memories")).json():
        await client.delete(f"/api/memories/{m['id']}")
    llm["ctl"].push(
        {"tool_calls": [{"id": "call_mem", "name": "memory_save", "arguments": {"content": "User likes oolong tea"}}]},
        {"text": "I proposed a memory."},
    )
    cid = await new_conv(client)
    gid = await send(client, cid, "remember I like tea")
    assert await wait_gen(app_server["svc"], gid) == "done"  # proposals do not block the loop
    assert (await client.get("/api/memories")).json() == []  # nothing written yet
    pending = [a for a in (await client.get("/api/approvals")).json() if a["kind"] == "memory_save"]
    assert len(pending) == 1
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    tool = next(m for m in conv["messages"] if m["role"] == "tool")
    assert "must confirm" in tool["content"]
    r = await client.post(f"/api/approvals/{pending[0]['id']}", json={"approve": True, "content": "User likes oolong tea, no sugar"})
    assert r.status_code == 200
    mems = (await client.get("/api/memories")).json()
    assert [m["content"] for m in mems] == ["User likes oolong tea, no sugar"]
    # confirmed memory is injected into the system prompt
    gid = await send(client, cid, "what do I drink?")
    await wait_gen(app_server["svc"], gid)
    assert "User likes oolong tea, no sugar" in llm["ctl"].requests[-1]["messages"][0]["content"]
    # memory_delete is also a proposal; dismissing keeps the memory
    llm["ctl"].push({"tool_calls": [{"name": "memory_delete", "arguments": {"id": mems[0]["id"]}}]}, {"text": "ok"})
    gid = await send(client, cid, "forget it")
    await wait_gen(app_server["svc"], gid)
    pend = [a for a in (await client.get("/api/approvals")).json() if a["kind"] == "memory_delete"]
    await client.post(f"/api/approvals/{pend[0]['id']}", json={"approve": False})
    assert len((await client.get("/api/memories")).json()) == 1
    llm["ctl"].push({"tool_calls": [{"name": "memory_delete", "arguments": {"id": mems[0]["id"]}}]}, {"text": "ok"})
    gid = await send(client, cid, "really forget it")
    await wait_gen(app_server["svc"], gid)
    pend = [a for a in (await client.get("/api/approvals")).json() if a["kind"] == "memory_delete"]
    await client.post(f"/api/approvals/{pend[0]['id']}", json={"approve": True})
    assert (await client.get("/api/memories")).json() == []


async def test_memory_manual_crud(client):
    r = await client.post("/api/memories", json={"content": "Lives in Taipei"})
    mid = r.json()["id"]
    await client.patch(f"/api/memories/{mid}", json={"content": "Lives in Tainan"})
    assert any(m["content"] == "Lives in Tainan" for m in (await client.get("/api/memories")).json())
    assert (await client.delete(f"/api/memories/{mid}")).status_code == 200
    assert (await client.delete(f"/api/memories/{mid}")).json()["error"]["code"] == "memory.not_found"
