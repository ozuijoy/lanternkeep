"""Projects: CRUD, chats in/out, instructions + default model, skill subset, file scope, delete choices."""
from __future__ import annotations

import json

import pytest

from tests.conftest import new_conv, send, wait_gen
from tests.test_files_backup import upload, wait_file


async def make_project(client, **kw) -> dict:
    r = await client.post("/api/projects", json={"name": "Proj", **kw})
    assert r.status_code == 200, r.text
    return r.json()


async def test_project_crud_and_validation(client):
    r = await client.post("/api/projects", json={"name": "  "})
    assert r.status_code == 400 and r.json()["error"]["code"] == "projects.invalid_name"
    r = await client.post("/api/projects", json={"name": "x", "skill_mode": "weird"})
    assert r.json()["error"]["code"] == "request.invalid"
    p = await make_project(client, name="Website relaunch", instructions="Use British English.")
    assert p["use_global_files"] is True and p["skill_mode"] == "inherit" and p["skill_ids"] == []
    assert p["conversation_count"] == 0 and p["file_count"] == 0
    r = await client.patch(f"/api/projects/{p['id']}", json={"name": "Relaunch", "use_global_files": False})
    assert r.json()["name"] == "Relaunch" and r.json()["use_global_files"] is False
    assert any(x["id"] == p["id"] for x in (await client.get("/api/projects")).json())
    assert (await client.get("/api/projects/nope")).status_code == 404
    assert (await client.delete(f"/api/projects/{p['id']}?chats=bogus")).status_code == 400
    assert (await client.delete(f"/api/projects/{p['id']}")).status_code == 200
    assert (await client.get(f"/api/projects/{p['id']}")).status_code == 404


async def test_chats_move_in_and_out(client):
    p = await make_project(client, name="Garden")
    try:
        cid = await new_conv(client, title="Tomatoes", project_id=p["id"])
        loose = await new_conv(client, title="Loose chat")
        conv = (await client.get(f"/api/conversations/{cid}")).json()
        assert conv["project_id"] == p["id"]
        ids = [c["id"] for c in (await client.get("/api/conversations", params={"project": p["id"]})).json()]
        assert ids == [cid]
        none_ids = [c["id"] for c in (await client.get("/api/conversations", params={"project": "none"})).json()]
        assert loose in none_ids and cid not in none_ids
        assert (await client.get(f"/api/projects/{p['id']}")).json()["conversation_count"] == 1
        # move the loose chat in, then the first one out
        r = await client.patch(f"/api/conversations/{loose}", json={"project_id": p["id"]})
        assert r.json()["project_id"] == p["id"]
        r = await client.patch(f"/api/conversations/{cid}", json={"project_id": None})
        assert r.json()["project_id"] is None and r.json()["title"] == "Tomatoes"
        r = await client.patch(f"/api/conversations/{cid}", json={"project_id": "missing"})
        assert r.status_code == 404 and r.json()["error"]["code"] == "projects.not_found"
        r = await client.post("/api/conversations", json={"project_id": "missing"})
        assert r.status_code == 404
    finally:
        await client.delete(f"/api/projects/{p['id']}")


async def test_project_instructions_model_and_skills(client, llm, app_server):
    sk = (await client.post("/api/skills", json={"name": "proj-only-skill", "description": "Only for the project.",
                                                 "body": "do it"})).json()
    p = await make_project(client, name="Thesis", instructions="PROJECT-INSTRUCTIONS-XYZ", model="env1::mock-chat",
                           skill_mode="custom", skill_ids=[sk["id"]])
    try:
        assert p["skill_ids"] == [sk["id"]]
        await client.patch("/api/settings", json={"default_chat_model": ""})  # the project's model must be used
        cid = await new_conv(client, project_id=p["id"], system_prompt="CONV-PROMPT")
        gid = await send(client, cid, "hello")
        assert await wait_gen(app_server["svc"], gid) == "done"
        req = llm["ctl"].requests[-1]
        system = req["messages"][0]["content"]
        assert req["model"] == "mock-chat"
        assert 'project "Thesis"' in system and "PROJECT-INSTRUCTIONS-XYZ" in system and "CONV-PROMPT" in system
        assert system.index("PROJECT-INSTRUCTIONS-XYZ") < system.index("CONV-PROMPT")
        assert "proj-only-skill" in system and "web-research" not in system  # custom subset only
        # a chat outside the project sees the global skill set, not the project's instructions
        await client.patch("/api/settings", json={"default_chat_model": "env1::mock-chat"})
        other = await new_conv(client)
        gid = await send(client, other, "hi")
        await wait_gen(app_server["svc"], gid)
        system2 = llm["ctl"].requests[-1]["messages"][0]["content"]
        assert "PROJECT-INSTRUCTIONS-XYZ" not in system2 and "web-research" in system2
        # inherit mode: all enabled skills
        await client.patch(f"/api/projects/{p['id']}", json={"skill_mode": "inherit"})
        gid = await send(client, cid, "again")
        await wait_gen(app_server["svc"], gid)
        assert "web-research" in llm["ctl"].requests[-1]["messages"][0]["content"]
    finally:
        await client.patch("/api/settings", json={"default_chat_model": "env1::mock-chat"})
        await client.delete(f"/api/projects/{p['id']}?chats=delete")
        await client.delete(f"/api/skills/{sk['id']}")


async def test_project_file_scope(client, llm, app_server):
    p = await make_project(client, name="Scoped")
    try:
        gfile = await upload(client, "global-notes.txt", b"The pelican budget is 42 coins.", "text/plain")
        r = await client.post("/api/files", files={"file": ("proj.txt", b"The pelican roadmap ships in March.", "text/plain")},
                              data={"project_id": p["id"]})
        assert r.status_code == 200, r.text
        pfile = r.json()
        assert pfile["project_id"] == p["id"]
        await wait_file(client, pfile["id"], app_server)
        await wait_file(client, gfile["id"], app_server)
        listed = [f["id"] for f in (await client.get("/api/files", params={"project": p["id"]})).json()]
        assert listed == [pfile["id"]]
        glob = [f["id"] for f in (await client.get("/api/files", params={"project": "global"})).json()]
        assert gfile["id"] in glob and pfile["id"] not in glob

        async def ks(project_id):
            r = await client.post("/api/knowledge/search", json={"query": "pelican", "project_id": project_id})
            return {h["file_id"] for h in r.json()["results"]}

        assert ks_ids_ok(await ks(p["id"]), {pfile["id"], gfile["id"]})  # project + global
        assert pfile["id"] not in await ks(None)  # outside projects: global only
        await client.patch(f"/api/projects/{p['id']}", json={"use_global_files": False})
        assert await ks(p["id"]) == {pfile["id"]}

        # the knowledge_search tool in a project chat uses the same scope
        llm["ctl"].push({"tool_calls": [{"id": "c1", "name": "knowledge_search", "arguments": {"query": "pelican"}}]}, {"text": "ok"})
        cid = await new_conv(client, project_id=p["id"])
        gid = await send(client, cid, "search")
        await wait_gen(app_server["svc"], gid)
        conv = (await client.get(f"/api/conversations/{cid}")).json()
        hits = json.loads(next(m for m in conv["messages"] if m["role"] == "tool")["content"])["results"]
        assert {h["file_id"] for h in hits} == {pfile["id"]}
        assert "the files of this project" in llm["ctl"].requests[-1]["messages"][0]["content"]
        # a chat outside projects never sees the project file
        llm["ctl"].push({"tool_calls": [{"id": "c2", "name": "knowledge_search", "arguments": {"query": "pelican"}}]}, {"text": "ok"})
        cid2 = await new_conv(client)
        gid = await send(client, cid2, "search")
        await wait_gen(app_server["svc"], gid)
        conv = (await client.get(f"/api/conversations/{cid2}")).json()
        hits = json.loads(next(m for m in conv["messages"] if m["role"] == "tool")["content"])["results"]
        assert pfile["id"] not in {h["file_id"] for h in hits}
        # move files between scopes
        r = await client.patch(f"/api/files/{gfile['id']}", json={"project_id": p["id"]})
        assert r.json()["project_id"] == p["id"] and "s3_key" not in r.json()
        assert (await client.patch(f"/api/files/{gfile['id']}", json={"project_id": "missing"})).status_code == 404
        r = await client.patch(f"/api/files/{gfile['id']}", json={"project_id": None})
        assert r.json()["project_id"] is None
        r = await client.post("/api/files", files={"file": ("x.txt", b"x", "text/plain")}, data={"project_id": "missing"})
        assert r.status_code == 404
    finally:
        await client.delete(f"/api/projects/{p['id']}?chats=delete&files=delete")
        await client.delete(f"/api/files/{gfile['id']}")


def ks_ids_ok(got: set, want: set) -> bool:
    return want <= got


@pytest.mark.parametrize("mode", ["keep", "delete"])
async def test_delete_project_choices(client, app_server, s3, mode):
    p = await make_project(client, name=f"Doomed-{mode}")
    cid = await new_conv(client, title="inside", project_id=p["id"])
    r = await client.post("/api/files", files={"file": ("d.txt", b"doomed file content", "text/plain")}, data={"project_id": p["id"]})
    f = r.json()
    await wait_file(client, f["id"], app_server)
    key = await app_server["svc"].db.fetchval("SELECT s3_key FROM files WHERE id=%s", (f["id"],))
    info = (await client.get(f"/api/projects/{p['id']}")).json()
    assert info["conversation_count"] == 1 and info["file_count"] == 1
    r = await client.delete(f"/api/projects/{p['id']}?chats={mode}&files={mode}")
    assert r.status_code == 200, r.text
    body = r.json()
    if mode == "keep":
        assert body["moved_chats"] == 1 and body["moved_files"] == 1 and body["deleted_chats"] == 0
        conv = (await client.get(f"/api/conversations/{cid}")).json()
        assert conv["project_id"] is None  # still there, now without a project
        meta = next(x for x in (await client.get("/api/files")).json() if x["id"] == f["id"])
        assert meta["project_id"] is None  # became a global file
        s3["client"].head_object(Bucket=s3["bucket"], Key=key)
        await client.delete(f"/api/files/{f['id']}")
        await client.delete(f"/api/conversations/{cid}")
    else:
        assert body["deleted_chats"] == 1 and body["deleted_files"] == 1 and body["moved_chats"] == 0
        assert (await client.get(f"/api/conversations/{cid}")).status_code == 404
        assert all(x["id"] != f["id"] for x in (await client.get("/api/files")).json())
        with pytest.raises(Exception):
            s3["client"].head_object(Bucket=s3["bucket"], Key=key)
