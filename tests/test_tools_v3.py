"""v3 built-in tools: files, http_request, run_python, calculator, current_time, conversation_search, todos."""
from __future__ import annotations

import json
import uuid

import pytest

from agent.storage import Storage
from agent.tools import build_toolbox, run_auto_tool
from agent.tools.calc import CalcError, calculate
from tests.conftest import new_conv, read_sse, send, wait_gen


def uid() -> str:
    return uuid.uuid4().hex[:8]


@pytest.fixture
async def reset_perms(client, app_server):
    yield
    await client.patch("/api/settings", json={"tool_permissions": {}, "unattended_approval": "deny"})


async def tool_call(client, llm, app_server, cid, name, args, after="ok", call_id=None):
    """Script one tool call + a final text; returns (gid, events)."""
    llm["ctl"].push({"tool_calls": [{"id": call_id or f"call_{uid()}", "name": name, "arguments": args}]}, {"text": after})
    gid = await send(client, cid, f"please run {name}")
    events = await read_sse(client, gid)
    return gid, events


async def tool_results(client, cid):
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    return [json.loads(m["content"]) for m in conv["messages"] if m["role"] == "tool"], conv


def s3_text(s3, svc, fid) -> str:
    key = svc.storage.key_for(fid)
    return s3["client"].get_object(Bucket=s3["bucket"], Key=key)["Body"].read().decode()


async def make_project(client, **kw):
    r = await client.post("/api/projects", json={"name": kw.pop("name", "P " + uid()), **kw})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ files
async def test_file_tools_offered_with_english_specs(client, llm, app_server):
    cid = await new_conv(client)
    gid = await send(client, cid, "hi")
    await wait_gen(app_server["svc"], gid)
    tools = {t["function"]["name"]: t["function"] for t in llm["ctl"].requests[-1]["tools"]}
    for name in ("file_list", "file_read", "file_write", "file_edit", "file_delete", "file_move", "file_search",
                 "http_request", "run_python", "calculator", "current_time", "conversation_search", "todo_write", "todo_read"):
        assert name in tools, name
        assert tools[name]["description"].isascii()
        for p in tools[name]["parameters"]["properties"].values():
            assert p.get("description", "").isascii()


async def test_file_write_create_runs_without_approval_and_indexes(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=False)
    cid = await new_conv(client, project_id=pj["id"])
    name = f"notes-{uid()}"
    gid, events = await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "# Plan\nbuy lanterns"})
    assert events[-1] == {"type": "done", "status": "done"}
    assert not [e for e in events if e["type"] == "approval"]
    assert any(e["type"] == "files_changed" for e in events)
    results, _ = await tool_results(client, cid)
    res = results[0]
    assert res["action"] == "created" and res["name"] == name + ".md" and res["scope"] == "project"
    await svc.files.wait_idle()
    row = await svc.files.get(res["id"])
    assert row["project_id"] == pj["id"] and row["status"] == "ready" and row["content_type"].startswith("text/markdown")
    assert s3_text(s3, svc, res["id"]) == "# Plan\nbuy lanterns"
    hits = await svc.files.search("lanterns", scope={"project_id": pj["id"], "include_global": False})
    assert hits and hits[0]["file_id"] == res["id"]
    # create again with the same name: refused, the model is told to overwrite/append
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name + ".md", "content": "x"})
    results, _ = await tool_results(client, cid)
    assert "already exists" in results[-1]["error"]


async def test_file_write_rejects_binary_extensions_and_size(client, llm, app_server):
    cid = await new_conv(client)
    await tool_call(client, llm, app_server, cid, "file_write", {"name": "evil.exe", "content": "MZ"})
    await tool_call(client, llm, app_server, cid, "file_write", {"name": f"big-{uid()}.txt", "content": "a" * (3 * 1024 * 1024)})
    results, _ = await tool_results(client, cid)
    assert "only text files" in results[0]["error"]
    assert "MB limit" in results[1]["error"]


async def test_file_overwrite_requires_approval_and_survives_reload(client, llm, app_server, s3):
    svc = app_server["svc"]
    cid = await new_conv(client)
    name = f"draft-{uid()}.md"
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "v1"})
    results, _ = await tool_results(client, cid)
    fid = results[0]["id"]
    gid, events = await tool_call(client, llm, app_server, cid, "file_write",
                                  {"name": name, "content": "v2", "mode": "overwrite"}, after="overwritten")
    assert events[-1] == {"type": "done", "status": "waiting_approval"}
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["kind"] == "tool" and ap["tool_name"] == "file_write" and ap["reason"] == "overwrite_existing"
    assert ap["arguments"]["content"] == "v2"
    assert s3_text(s3, svc, fid) == "v1"  # nothing written yet
    conv = (await client.get(f"/api/conversations/{cid}")).json()  # "reload"
    assert conv["generation"]["status"] == "waiting_approval"
    assert [a["status"] for a in conv["approvals"] if a["id"] == ap["id"]] == ["pending"]
    r = await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert r.status_code == 200 and r.json()["resumed"] is True
    assert await wait_gen(svc, gid) == "done"
    assert s3_text(s3, svc, fid) == "v2"
    results, conv = await tool_results(client, cid)
    assert results[-1]["action"] == "overwritten" and results[-1]["id"] == fid
    assert conv["messages"][-1]["content"] == "overwritten"
    await svc.files.wait_idle()
    assert (await svc.files.get(fid))["status"] == "ready"


async def test_file_append_denied(client, llm, app_server, s3):
    svc = app_server["svc"]
    cid = await new_conv(client)
    name = f"log-{uid()}.txt"
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "line1\n"})
    fid = (await tool_results(client, cid))[0][0]["id"]
    gid, events = await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "line2\n", "mode": "append"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["reason"] == "append_existing"
    r = await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    assert r.json()["status"] == "denied"
    assert await wait_gen(svc, gid) == "done"
    results, _ = await tool_results(client, cid)
    assert results[-1]["error"] == "denied"
    assert s3_text(s3, svc, fid) == "line1\n"


async def test_file_append_approved_and_new_file_via_append_is_free(client, llm, app_server, s3, reset_perms):
    svc = app_server["svc"]
    await client.patch("/api/settings", json={"tool_permissions": {"tools": {"file_write": "allow"}}})
    cid = await new_conv(client)
    name = f"journal-{uid()}.md"
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "a", "mode": "append"})
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": "b", "mode": "append"})
    results, _ = await tool_results(client, cid)
    assert [r["action"] for r in results] == ["created", "appended"]
    assert s3_text(s3, svc, results[0]["id"]) == "ab"


async def test_file_read_paging(client, llm, app_server):
    svc = app_server["svc"]
    cid = await new_conv(client)
    text = "".join(f"line {i:05d}\n" for i in range(3000))  # 33,000 chars
    name = f"big-{uid()}.txt"
    await tool_call(client, llm, app_server, cid, "file_write", {"name": name, "content": text})
    await svc.files.wait_idle()
    ctx = {"project": None}
    r1 = json.loads(await run_auto_tool(svc, "file_read", {"file": name}, cid, ctx))
    assert r1["total_chars"] == len(text) and r1["length"] == 8000 and r1["next_offset"] == 8000
    assert r1["content"] == text[:8000]
    r2 = json.loads(await run_auto_tool(svc, "file_read", {"file": r1["id"], "offset": 30000, "limit": 99999}, cid, ctx))
    assert r2["content"] == text[30000:] and r2["next_offset"] is None and r2["length"] == len(text) - 30000
    r3 = json.loads(await run_auto_tool(svc, "file_read", {"file": name, "offset": 8000, "limit": 50000}, cid, ctx))
    assert r3["length"] == 20000  # capped per call
    missing = json.loads(await run_auto_tool(svc, "file_read", {"file": "nope.md"}, cid, ctx))
    assert "not found" in missing["error"]


async def test_file_scope_project_vs_global(client, llm, app_server):
    svc = app_server["svc"]
    tag = uid()
    gconv = await new_conv(client)
    await tool_call(client, llm, app_server, gconv, "file_write", {"name": f"global-{tag}.md", "content": f"global {tag}"})
    closed = await make_project(client, use_global_files=False)
    open_ = await make_project(client, use_global_files=True)
    c_closed = await new_conv(client, project_id=closed["id"])
    c_open = await new_conv(client, project_id=open_["id"])
    await tool_call(client, llm, app_server, c_closed, "file_write", {"name": f"secret-{tag}.md", "content": f"secret {tag}"})
    await svc.files.wait_idle()

    async def names(cid, project):
        res = json.loads(await run_auto_tool(svc, "file_list", {"name_filter": tag}, cid, {"project": project}))
        return sorted(f["name"] for f in res["files"])

    closed_p = await svc.projects.get(closed["id"])
    open_p = await svc.projects.get(open_["id"])
    assert await names(c_closed, closed_p) == [f"secret-{tag}.md"]
    assert await names(c_open, open_p) == [f"global-{tag}.md"]
    assert await names(gconv, None) == [f"global-{tag}.md"]
    # a project chat without global files cannot read a global file, even by id
    gid_file = (await tool_results(client, gconv))[0][0]["id"]
    res = json.loads(await run_auto_tool(svc, "file_read", {"file": gid_file}, c_closed, {"project": closed_p}))
    assert "not found" in res["error"]
    # grep-style search respects scope too
    res = json.loads(await run_auto_tool(svc, "file_search", {"pattern": tag}, c_open, {"project": open_p}))
    assert {r["name"] for r in res["results"]} == {f"global-{tag}.md"}


async def test_file_edit_search_move_delete(client, llm, app_server, s3, reset_perms):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=True)
    project = await svc.projects.get(pj["id"])
    cid = await new_conv(client, project_id=pj["id"])
    name = f"cfg-{uid()}.py"
    await tool_call(client, llm, app_server, cid, "file_write",
                    {"name": name, "content": "PORT = 8080\nHOST = 'a'\n# PORT again\n"})
    fid = (await tool_results(client, cid))[0][0]["id"]
    await svc.files.wait_idle()
    ctx = {"project": project}
    # search with context lines, and a regex
    res = json.loads(await run_auto_tool(svc, "file_search", {"pattern": "HOST", "file": name}, cid, ctx))
    assert res["results"][0]["line"] == 2 and res["results"][0]["before"] == ["PORT = 8080"]
    res = json.loads(await run_auto_tool(svc, "file_search", {"pattern": r"^PORT\s*=", "regex": True, "file": fid}, cid, ctx))
    assert [r["line"] for r in res["results"]] == [1]
    # edit: ambiguous match refused, unique match applied
    res = json.loads(await run_auto_tool(svc, "file_edit", {"file": fid, "old_string": "PORT", "new_string": "X"}, cid, ctx))
    assert res["matches"] == 2
    res = json.loads(await run_auto_tool(svc, "file_edit", {"file": fid, "old_string": "8080", "new_string": "9090"}, cid, ctx))
    assert res["ok"] and s3_text(s3, svc, fid).startswith("PORT = 9090\n")
    # edit defaults to Ask in the tool loop
    gid, events = await tool_call(client, llm, app_server, cid, "file_edit",
                                  {"file": fid, "old_string": "HOST", "new_string": "ADDR"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["reason"] == "ask"
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert await wait_gen(svc, gid) == "done"
    assert "ADDR = 'a'" in s3_text(s3, svc, fid)
    # move to global and rename
    res = json.loads(await run_auto_tool(svc, "file_move", {"file": fid, "new_name": "moved", "scope": "global"}, cid, ctx))
    assert res["scope"] == "global" and res["name"] == "moved.py"
    assert (await svc.files.get(fid))["project_id"] is None
    # delete
    res = json.loads(await run_auto_tool(svc, "file_delete", {"file": fid}, cid, ctx))
    assert res["ok"]
    with pytest.raises(Exception):
        await svc.files.get(fid)


async def test_no_s3_hides_file_tools_and_explains(client, llm, app_server, monkeypatch):
    svc = app_server["svc"]
    monkeypatch.setattr(Storage, "enabled", property(lambda self: False))
    box = await build_toolbox(svc, {"project": None})
    names = {s["function"]["name"] for s in box.specs}
    assert not names & {"file_list", "file_read", "file_write", "file_edit", "file_delete", "file_move", "file_search"}
    assert "knowledge_search" in names and "run_python" in names
    res = json.loads(await run_auto_tool(svc, "file_read", {"file": "x"}, "c", {}))
    assert res["error"] == "storage_not_configured"
    cat = (await client.get("/api/tools")).json()
    fw = next(t for t in cat["builtin"] if t["name"] == "file_write")
    assert fw["unavailable"] == "storage"
    res = json.loads(await run_auto_tool(svc, "run_python", {"code": "print(1)", "input_files": ["a"]}, "c", {}))
    assert "not configured" in res["error"]


# ------------------------------------------------------------------ http_request
@pytest.fixture
def allow_loopback(monkeypatch):
    import agent.netguard as ng

    monkeypatch.setattr(ng, "ip_is_public", lambda ip: True)


async def test_http_request_get_allowed_post_asks(client, llm, app_server, allow_loopback):
    svc = app_server["svc"]
    url = llm["base"].rsplit("/v1", 1)[0] + "/echo"
    res = json.loads(await run_auto_tool(svc, "http_request", {"url": url, "headers": {"X-Test": "1"}}, "c", {}))
    assert res["status"] == 200 and json.loads(res["body"])["x_test"] == "1"
    res = json.loads(await run_auto_tool(svc, "http_request", {"method": "PATCH", "url": url, "json": {"a": 1}}, "c", {}))
    body = json.loads(res["body"])
    assert body["method"] == "PATCH" and json.loads(body["body"]) == {"a": 1} and "json" in body["content_type"]
    cid = await new_conv(client)
    _, events = await tool_call(client, llm, app_server, cid, "http_request", {"url": url})
    assert events[-1]["status"] == "done"
    gid, events = await tool_call(client, llm, app_server, cid, "http_request", {"method": "POST", "url": url, "body": "x"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["reason"] == "http_method" and events[-1]["status"] == "waiting_approval"
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert await wait_gen(svc, gid) == "done"
    results, _ = await tool_results(client, cid)
    assert json.loads(results[-1]["body"])["method"] == "POST"


async def test_http_request_blocks_private_addresses(app_server):
    svc = app_server["svc"]
    res = json.loads(await run_auto_tool(svc, "http_request", {"url": "http://127.0.0.1:1/x"}, "c", {}))
    assert res["error"] == "netguard.blocked"
    res = json.loads(await run_auto_tool(svc, "http_request", {"url": "file:///etc/passwd"}, "c", {}))
    assert res["error"] == "netguard.bad_url"


# ------------------------------------------------------------------ run_python
async def test_run_python_basic_env_and_files(client, llm, app_server, s3, monkeypatch):
    svc = app_server["svc"]
    monkeypatch.setenv("SECRET_TOKEN_FOR_TEST", "s3cr3t")
    code = (
        "import os, json\n"
        "print(json.dumps({k: os.environ.get(k) for k in ['DATABASE_URL','APP_PASSWORD','ENCRYPTION_KEY',"
        "'S3_SECRET_ACCESS_KEY','SECRET_TOKEN_FOR_TEST']}))\n"
        "print(open('in.txt').read().upper())\n"
        "open('out.csv','w').write('a,b\\n1,2\\n')\n"
        "import sys; print('warn', file=sys.stderr)\n"
    )
    cid = await new_conv(client)
    await tool_call(client, llm, app_server, cid, "file_write", {"name": "in.txt", "content": "hello file"})
    await svc.files.wait_idle()
    res = json.loads(await run_auto_tool(svc, "run_python", {"code": code, "input_files": ["in.txt"],
                                                             "output_files": ["out.csv", "../escape.txt"]}, cid, {}))
    assert res["exit_code"] == 0 and not res["timed_out"], res
    env = json.loads(res["stdout"].splitlines()[0])
    assert all(v is None for v in env.values()), env
    assert "HELLO FILE" in res["stdout"] and res["stderr"].strip() == "warn"
    assert res["input_files"] == ["in.txt"]
    saved = res["saved_files"][0]
    assert saved["name"].startswith("out") and saved["name"].endswith(".csv")
    assert s3_text(s3, svc, saved["id"]) == "a,b\n1,2\n"
    assert res["output_errors"][0]["path"] == "../escape.txt"


async def test_run_python_timeout_and_output_cap(app_server, client):
    svc = app_server["svc"]
    await client.patch("/api/settings", json={"run_python_timeout": 5})
    try:
        res = json.loads(await run_auto_tool(svc, "run_python", {"code": "import time\nprint('start', flush=True)\ntime.sleep(60)"}, "c", {}))
        assert res["timed_out"] is True and res["exit_code"] != 0 and "start" in res["stdout"]
        assert res["duration_ms"] < 15000
        res = json.loads(await run_auto_tool(svc, "run_python", {"code": "print('x' * 200000)"}, "c", {}))
        assert res["output_truncated"] and len(res["stdout"]) <= 32000
        res = json.loads(await run_auto_tool(svc, "run_python", {"code": "raise SystemExit(3)"}, "c", {}))
        assert res["exit_code"] == 3
    finally:
        await client.patch("/api/settings", json={"run_python_timeout": 30})


async def test_run_python_memory_limit(app_server, client):
    svc = app_server["svc"]
    await client.patch("/api/settings", json={"run_python_memory_mb": 128})
    try:
        res = json.loads(await run_auto_tool(svc, "run_python", {"code": "x = bytearray(600 * 1024 * 1024)\nprint('allocated')"}, "c", {}))
        assert res["exit_code"] != 0 and "MemoryError" in res["stderr"]
    finally:
        await client.patch("/api/settings", json={"run_python_memory_mb": 256})


async def test_run_python_defaults_to_ask(client, llm, app_server):
    svc = app_server["svc"]
    cid = await new_conv(client)
    gid, events = await tool_call(client, llm, app_server, cid, "run_python", {"code": "print(6*7)"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert await wait_gen(svc, gid) == "done"
    results, _ = await tool_results(client, cid)
    assert results[-1]["stdout"].strip() == "42"


# ------------------------------------------------------------------ small tools
def test_calculator():
    assert calculate("(2+3)*sqrt(16)") == 20
    assert calculate("2^10") == 1024
    assert calculate("round(pi, 3)") == 3.142
    assert calculate("10 // 3 + 10 % 3") == 4
    for bad in ("__import__('os')", "open('x')", "2**100000", "1/0", "a.b", "[1,2]", "factorial(5000)", ""):
        with pytest.raises(CalcError):
            calculate(bad)


async def test_current_time(app_server):
    svc = app_server["svc"]
    res = json.loads(await run_auto_tool(svc, "current_time", {"timezone": "Asia/Taipei"}, "c", {}))
    assert res["utc"].endswith("+00:00") and res["utc_offset"] == "+08:00" and res["local"].endswith("+08:00")
    res = json.loads(await run_auto_tool(svc, "current_time", {"timezone": "Mars/Base"}, "c", {}))
    assert "unknown timezone" in res["error"] and "utc" in res
    res = json.loads(await run_auto_tool(svc, "calculator", {"expression": "1+"}, "c", {}))
    assert res["error"] == "syntax error"


async def test_conversation_search_in_scope(client, llm, app_server):
    svc = app_server["svc"]
    word = "zebra" + uid()
    pj = await make_project(client)
    project = await svc.projects.get(pj["id"])
    in_proj = await new_conv(client, project_id=pj["id"])
    gid = await send(client, in_proj, f"remember the {word} plan")
    await wait_gen(svc, gid)
    outside = await new_conv(client)
    gid = await send(client, outside, f"another {word} chat")
    await wait_gen(svc, gid)
    here = await new_conv(client, project_id=pj["id"])
    res = json.loads(await run_auto_tool(svc, "conversation_search", {"query": word}, here, {"project": project}))
    assert {r["conversation_id"] for r in res["results"]} == {in_proj}
    assert word in res["results"][0]["snippet"]
    res = json.loads(await run_auto_tool(svc, "conversation_search", {"query": word}, "x", {"project": None}))
    assert {r["conversation_id"] for r in res["results"]} == {outside}


async def test_todo_write_updates_list_and_event(client, llm, app_server):
    cid = await new_conv(client)
    items = [{"content": "Research", "status": "done"}, {"content": "Write", "status": "in_progress"}, {"content": "Ship", "status": "bogus"}]
    _, events = await tool_call(client, llm, app_server, cid, "todo_write", {"items": items})
    ev = next(e for e in events if e["type"] == "todos")
    assert [i["status"] for i in ev["todos"]] == ["done", "in_progress", "pending"]
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    assert conv["todos"] == ev["todos"]
    # the list is in the next system prompt
    gid = await send(client, cid, "next")
    await wait_gen(app_server["svc"], gid)
    system = llm["ctl"].requests[-1]["messages"][0]["content"]
    assert "[in_progress] Write" in system
    res = json.loads(await run_auto_tool(app_server["svc"], "todo_read", {}, cid, {}))
    assert len(res["items"]) == 3
    res = json.loads(await run_auto_tool(app_server["svc"], "todo_write", {"items": "nope"}, cid, {}))
    assert "bad arguments" in res["error"]
