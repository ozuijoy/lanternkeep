from __future__ import annotations

import asyncio
import json

from tests.conftest import new_conv, read_sse, send, wait_gen


def apply_events(content: dict[int, str], events: list[dict]) -> None:
    """Client-side merge logic (mirrors app.js): snapshot, then deltas with pos."""
    for ev in events:
        if "conversation" in ev:  # snapshot
            for m in ev["conversation"]["messages"]:
                content[m["id"]] = m["content"]
        elif "message_id" in ev and "pos" in ev:
            cur = content.get(ev["message_id"], "")
            pos, text = ev["pos"], ev["text"]
            if pos == len(cur.encode("utf-16-le")) // 2:
                content[ev["message_id"]] = cur + text
            elif pos < len(cur) < pos + len(text):
                content[ev["message_id"]] = cur + text[len(cur) - pos:]
        elif "message" in ev and isinstance(ev["message"], dict) and ev["message"].get("role") == "assistant":
            content[ev["message"]["id"]] = ev["message"]["content"]


async def test_streaming_chat_persisted(client, llm, app_server):
    answer = "Hello! 你好，這是串流測試 🚀 with emoji."
    llm["ctl"].push({"text": answer, "chunk": 4, "delay": 0.01})
    cid = await new_conv(client)
    gid = await send(client, cid, "hi there")
    events = await read_sse(client, gid)
    assert events[0]["type"] == "snapshot"
    deltas = [e for e in events if e["type"] == "delta"]
    assert len(deltas) > 3
    assert "".join(d["text"] for d in deltas) == answer
    assert events[-1] == {"type": "done", "status": "done"}
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    roles = [m["role"] for m in conv["messages"]]
    assert roles == ["user", "assistant"]
    assert conv["messages"][1]["content"] == answer and conv["messages"][1]["status"] == "done"
    assert conv["title"] == "hi there"
    assert conv["generation"]["status"] == "done"
    # the request to the LLM carried the user message and tools
    req = llm["ctl"].requests[-1]
    assert req["stream"] is True and req["messages"][-1] == {"role": "user", "content": "hi there"}
    assert any(t["function"]["name"] == "knowledge_search" for t in req["tools"])


async def test_reattach_after_disconnect(client, llm, app_server):
    answer = "".join(f"word{i} " for i in range(40))
    llm["ctl"].push({"text": answer, "chunk": 6, "delay": 0.03})
    cid = await new_conv(client)
    gid = await send(client, cid, "long answer please")
    first = await read_sse(client, gid, stop_after=6)  # then disconnect mid-stream
    assert any(e.get("type") == "delta" for e in first)
    await asyncio.sleep(0.2)
    # generation keeps running server-side while nobody listens
    assert gid in app_server["svc"].engine.live
    # a "reloaded page" reattaches: snapshot has partial text, deltas complete it without duplication
    second = await read_sse(client, gid)
    snap = second[0]
    assert snap["type"] == "snapshot"
    msgs = snap["conversation"]["messages"]
    partial = msgs[-1]["content"]
    assert msgs[-1]["role"] == "assistant" and 0 < len(partial) < len(answer) and answer.startswith(partial)
    content: dict[int, str] = {}
    apply_events(content, second)
    assert content[msgs[-1]["id"]] == answer
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["messages"][-1]["content"] == answer
    # attaching after completion: snapshot + done
    third = await read_sse(client, gid)
    assert third[0]["type"] == "snapshot" and third[-1]["type"] == "done"


async def test_answer_survives_without_any_listener(client, llm, app_server):
    llm["ctl"].push({"text": "nobody watched this", "delay": 0.01})
    cid = await new_conv(client)
    gid = await send(client, cid, "fire and forget")
    assert await wait_gen(app_server["svc"], gid) == "done"
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["messages"][-1]["content"] == "nobody watched this"


async def test_stop_generation(client, llm, app_server):
    llm["ctl"].push({"text": "x" * 400, "chunk": 2, "delay": 0.02})
    cid = await new_conv(client)
    gid = await send(client, cid, "go")
    await asyncio.sleep(0.3)
    r = await client.post(f"/api/generations/{gid}/stop")
    assert r.status_code == 200
    assert await wait_gen(app_server["svc"], gid) == "stopped"
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    last = conv["messages"][-1]
    assert last["status"] == "stopped" and 0 < len(last["content"]) < 400
    # conversation usable again
    gid2 = await send(client, cid, "next")
    assert await wait_gen(app_server["svc"], gid2) == "done"


async def test_busy_and_errors(client, llm, app_server, monkeypatch):
    from agent import llm as llm_mod

    monkeypatch.setattr(llm_mod, "BACKOFF_BASE", 0.01)
    llm["ctl"].push({"text": "slow " * 30, "delay": 0.02})
    cid = await new_conv(client)
    gid = await send(client, cid, "one")
    r = await client.post(f"/api/conversations/{cid}/messages", json={"content": "two"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "chat.busy"
    await wait_gen(app_server["svc"], gid)
    llm["ctl"].push(*[{"status": 500}] * llm_mod.MAX_ATTEMPTS)  # every retry fails too
    gid = await send(client, cid, "fail please")
    assert await wait_gen(app_server["svc"], gid) == "error"
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["messages"][-1]["meta"]["error"] == "llm.http_error"
    # no model configured
    await client.patch("/api/settings", json={"default_chat_model": ""})
    cid2 = await new_conv(client)
    r = await client.post(f"/api/conversations/{cid2}/messages", json={"content": "x"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "model.not_configured"


async def test_conversation_crud_and_search(client, app_server):
    a = await new_conv(client, title="Trip to Kyoto")
    b = await new_conv(client, title="Budget 2027")
    r = await client.get("/api/conversations", params={"q": "kyoto"})
    ids = [c["id"] for c in r.json()]
    assert a in ids and b not in ids
    r = await client.patch(f"/api/conversations/{b}", json={"title": "Budget plan", "system_prompt": "Be terse."})
    assert r.json()["title"] == "Budget plan" and r.json()["system_prompt"] == "Be terse."
    assert (await client.delete(f"/api/conversations/{a}")).status_code == 200
    assert (await client.get(f"/api/conversations/{a}")).status_code == 404


async def test_system_prompts_global_and_conversation(client, llm, app_server):
    await client.patch("/api/settings", json={"global_system_prompt": "GLOBAL-PROMPT", "temperature": 0.3, "max_tokens": 123})
    try:
        cid = await new_conv(client, system_prompt="CONV-PROMPT")
        gid = await send(client, cid, "hello")
        await wait_gen(app_server["svc"], gid)
        req = llm["ctl"].requests[-1]
        sys_msg = req["messages"][0]
        assert sys_msg["role"] == "system" and "GLOBAL-PROMPT" in sys_msg["content"] and "CONV-PROMPT" in sys_msg["content"]
        assert req["temperature"] == 0.3 and req["max_tokens"] == 123
    finally:
        await client.patch("/api/settings", json={"global_system_prompt": "", "temperature": 0.7, "max_tokens": 0})


async def test_tool_loop_knowledge_and_fetch_guard(client, llm, app_server):
    llm["ctl"].push(
        {"tool_calls": [
            {"id": "call_k", "name": "knowledge_search", "arguments": {"query": "anything"}},
            {"id": "call_f", "name": "web_fetch", "arguments": {"url": "http://127.0.0.1:5432/"}},
        ]},
        {"text": "final answer after tools"},
    )
    cid = await new_conv(client)
    gid = await send(client, cid, "use tools")
    events = await read_sse(client, gid)
    assert events[-1]["status"] == "done"
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    roles = [m["role"] for m in conv["messages"]]
    assert roles == ["user", "assistant", "tool", "tool", "assistant"]
    assert conv["messages"][-1]["content"] == "final answer after tools"
    tool_msgs = {m["tool_call_id"]: m for m in conv["messages"] if m["role"] == "tool"}
    assert "results" in json.loads(tool_msgs["call_k"]["content"])
    assert json.loads(tool_msgs["call_f"]["content"])["error"] == "netguard.blocked"
    # second LLM request contains the assistant tool_calls + both tool results
    req = llm["ctl"].requests[-1]
    assert [m["role"] for m in req["messages"]][-3:] == ["assistant", "tool", "tool"]
    assert {m.get("tool_call_id") for m in req["messages"] if m["role"] == "tool"} == {"call_k", "call_f"}


async def test_max_tool_rounds(client, llm, app_server):
    await client.patch("/api/settings", json={"max_tool_rounds": 2})
    try:
        call = {"tool_calls": [{"name": "memory_list", "arguments": {}}]}
        llm["ctl"].push(call, call, {"text": "forced final"})
        cid = await new_conv(client)
        gid = await send(client, cid, "loop forever")
        assert await wait_gen(app_server["svc"], gid) == "done"
        reqs = llm["ctl"].requests[-3:]
        assert "tools" in reqs[0] and "tools" in reqs[1] and "tools" not in reqs[2]
        conv = (await client.get(f"/api/conversations/{cid}")).json()
        assert conv["messages"][-1]["content"] == "forced final"
    finally:
        await client.patch("/api/settings", json={"max_tool_rounds": 6})
