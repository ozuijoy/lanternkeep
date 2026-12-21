"""v4 folders: path rules, folder API, streamed downloads (single file and ZIP), file tools with
paths, migration 005 and backup v4."""
from __future__ import annotations

import io
import json
import uuid
import zipfile
from pathlib import Path
from urllib.parse import unquote

import psycopg
import pytest

from agent import paths as P
from agent.db import Database
from agent.errors import AppError
from agent.tools import run_auto_tool
from tests.conftest import make_db, drop_db, new_conv, read_sse, send, wait_gen
from tests.test_tools_v3 import make_project, s3_text, tool_call, tool_results


def uid() -> str:
    return uuid.uuid4().hex[:8]


async def upload(client, name, data: bytes, scope=None, folder="", relpath=None):
    form = {"folder": folder}
    if scope:
        form["project_id"] = scope
    if relpath:
        form["relpath"] = relpath
    r = await client.post("/api/files", files={"file": (name, data, "text/plain")}, data=form)
    assert r.status_code == 200, r.text
    return r.json()


async def tree(client, scope="global"):
    r = await client.get("/api/files/tree", params={"scope": scope})
    assert r.status_code == 200, r.text
    return r.json()


# ------------------------------------------------------------------ path rules
def test_norm_folder_rules():
    assert P.norm_folder("") == "" and P.norm_folder(None) == ""
    assert P.norm_folder("/notes//") == "notes"
    assert P.norm_folder("a\\b/c") == "a/b/c"
    assert P.norm_folder(" 筆記 / 2026 ") == "筆記/2026"
    # NFC: e + combining acute == é
    assert P.norm_folder("cafe\u0301") == "caf\u00e9"
    for bad in ("..", "a/../b", "a/./b", "a//b/..", "a:b", "x\x00y", "a/" + "x" * 200):
        with pytest.raises(AppError):
            P.norm_folder(bad)
    assert P.norm_folder("/".join("abcdefgh")) == "a/b/c/d/e/f/g/h"
    with pytest.raises(AppError) as exc:
        P.norm_folder("/".join("abcdefghi"))
    assert exc.value.code == "files.path_too_deep"


def test_split_variant_and_sanitize():
    assert P.split("notes/2026/a.md") == ("notes/2026", "a.md")
    assert P.split("a.md") == ("", "a.md")
    assert P.variant("report.md", 2) == "report (2).md" and P.variant(".env", 3) == ".env (3)"
    assert P.sanitize_upload("photos/2026/a:b?.jpg") == ("photos/2026", "a_b_.jpg")
    assert P.sanitize_upload("./x/./y.txt") == ("x", "y.txt")
    with pytest.raises(AppError):
        P.sanitize_upload("../etc/passwd")
    assert P.rebase("a/b/c", "a/b", "z") == "z/c" and P.rebase("a/b", "a/b", "") == ""
    assert P.is_within("a/bc", "a/b") is False and P.is_within("a/b/c", "a/b") is True


# ------------------------------------------------------------------ folder API
async def test_folders_empty_persist_and_tree(client):
    pj = await make_project(client)
    s = pj["id"]
    r = await client.post("/api/folders", json={"scope": s, "path": "/reports/2026/q1/"})
    assert r.status_code == 200 and r.json()["path"] == "reports/2026/q1"
    t = await tree(client, s)
    assert t["folders"] == ["reports", "reports/2026", "reports/2026/q1"] and t["files"] == []
    # idempotent
    assert (await client.post("/api/folders", json={"scope": s, "path": "reports"})).json()["created"] is False
    for bad in ("../x", "a/./b", "a|b"):
        r = await client.post("/api/folders", json={"scope": s, "path": bad})
        assert r.status_code == 400 and r.json()["error"]["code"] == "files.bad_path"


async def test_upload_into_folder_and_dropped_folder_structure(client, app_server):
    pj = await make_project(client)
    s = pj["id"]
    a = await upload(client, "a.txt", b"alpha", s, folder="docs")
    assert a["path"] == "docs" and a["filename"] == "a.txt"
    b = await upload(client, "b.txt", "β".encode(), s, folder="docs", relpath="trip/日本/b.txt")
    assert b["path"] == "docs/trip/日本" and b["filename"] == "b.txt"
    # same name again: both kept
    a2 = await upload(client, "a.txt", b"alpha2", s, folder="docs")
    assert a2["filename"] == "a (2).txt"
    t = await tree(client, s)
    assert t["folders"] == ["docs", "docs/trip", "docs/trip/日本"]
    assert sorted((f["path"], f["filename"]) for f in t["files"]) == [
        ("docs", "a (2).txt"), ("docs", "a.txt"), ("docs/trip/日本", "b.txt")]
    r = await client.post("/api/files", files={"file": ("x.txt", b"x", "text/plain")},
                          data={"project_id": s, "relpath": "../x.txt"})
    assert r.status_code == 400


async def test_move_rename_and_conflicts(client, app_server):
    pj = await make_project(client)
    s = pj["id"]
    f = await upload(client, "plan.md", b"# plan", s)
    g = await upload(client, "plan.md", b"# other", s, folder="archive")
    # move into a folder that has the same name: refused
    r = await client.patch(f"/api/files/{f['id']}", json={"path": "archive"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "files.name_taken"
    # move + rename at once (missing folders are created)
    r = await client.patch(f"/api/files/{f['id']}", json={"path": "archive/2025", "filename": "plan-old.md"})
    assert r.status_code == 200 and (r.json()["path"], r.json()["filename"]) == ("archive/2025", "plan-old.md")
    assert "archive/2025" in (await tree(client, s))["folders"]
    # a file and a folder cannot share a name in one folder
    r = await client.post("/api/folders", json={"scope": s, "path": "archive/plan.md"})
    assert r.status_code == 409
    # rename folder, then move it into another folder
    r = await client.patch("/api/folders", json={"scope": s, "path": "archive", "new_path": "old"})
    assert r.status_code == 200
    assert (await app_server["svc"].files.get(g["id"]))["path"] == "old"
    assert (await app_server["svc"].files.get(f["id"]))["path"] == "old/2025"
    await client.post("/api/folders", json={"scope": s, "path": "keep"})
    r = await client.patch("/api/folders", json={"scope": s, "path": "old", "new_path": "keep/old"})
    assert r.status_code == 200
    assert (await app_server["svc"].files.get(f["id"]))["path"] == "keep/old/2025"
    r = await client.patch("/api/folders", json={"scope": s, "path": "keep", "new_path": "keep/old/inner"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "files.move_into_itself"
    assert (await tree(client, s))["folders"] == ["keep", "keep/old", "keep/old/2025"]
    # move a file to the global scope keeps its folder
    r = await client.patch(f"/api/files/{f['id']}", json={"project_id": None})
    assert r.status_code == 200 and r.json()["project_id"] is None and r.json()["path"] == "keep/old/2025"
    assert "keep/old/2025" in (await tree(client, "global"))["folders"]


async def test_delete_folder_recursive_removes_objects(client, app_server, s3):
    pj = await make_project(client)
    s = pj["id"]
    x = await upload(client, "x.txt", b"x", s, folder="tmp/a")
    y = await upload(client, "y.txt", b"y", s, folder="tmp")
    keep = await upload(client, "z.txt", b"z", s, folder="tmpfolder")  # a prefix, not inside
    r = await client.delete("/api/folders", params={"scope": s, "path": "tmp"})
    assert r.status_code == 200 and r.json()["deleted_files"] == 2 and r.json()["deleted_folders"] == 2
    t = await tree(client, s)
    assert t["folders"] == ["tmpfolder"] and [f["id"] for f in t["files"]] == [keep["id"]]
    for fid in (x["id"], y["id"]):
        with pytest.raises(Exception):
            s3["client"].head_object(Bucket=s3["bucket"], Key=app_server["svc"].storage.key_for(fid))
    assert (await client.delete("/api/folders", params={"scope": s, "path": "tmp"})).status_code == 404


# ------------------------------------------------------------------ downloads
async def test_single_download_bytes_and_utf8_disposition(client):
    data = bytes(range(256)) * 50
    f = await upload(client, f"報告 \"final\" {uid()}.bin", data)
    r = await client.get(f"/api/files/{f['id']}/content")
    assert r.status_code == 200 and r.content == data
    cd = r.headers["content-disposition"]
    assert cd.startswith("attachment; filename=\"") and "filename*=UTF-8''" in cd
    assert unquote(cd.split("filename*=UTF-8''", 1)[1]) == f["filename"]
    assert cd.split('"')[1].isascii() and '"' not in cd.split("filename=")[1].split(";")[0].strip('"')
    assert r.headers["content-length"] == str(len(data))
    assert (await client.get("/api/files/nope/content")).status_code == 404


async def test_zip_scope_and_folder_structure(client, app_server):
    pj = await make_project(client, name="Zip 專案 " + uid())
    s = pj["id"]
    big = ("line\n" * 300_000).encode()  # 1.5 MB, several chunks
    await upload(client, "readme.md", b"# hi", s)
    await upload(client, "a.txt", big, s, folder="docs/2026")
    await upload(client, "筆記.md", "中文內容".encode(), s, folder="docs")
    await client.post("/api/folders", json={"scope": s, "path": "empty/inner"})
    r = await client.get("/api/files/zip", params={"scope": s})
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    top = pj["name"]
    assert unquote(r.headers["content-disposition"].split("UTF-8''")[1]) == top + ".zip"
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert z.testzip() is None
    names = set(z.namelist())
    assert {f"{top}/", f"{top}/docs/", f"{top}/docs/2026/", f"{top}/empty/", f"{top}/empty/inner/",
            f"{top}/readme.md", f"{top}/docs/2026/a.txt", f"{top}/docs/筆記.md"} <= names
    assert z.read(f"{top}/docs/2026/a.txt") == big
    assert z.read(f"{top}/docs/筆記.md").decode() == "中文內容"
    assert z.getinfo(f"{top}/docs/筆記.md").flag_bits & 0x800  # UTF-8 name flag
    # one folder
    r = await client.get("/api/files/zip", params={"scope": s, "path": "docs"})
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == ["docs/", "docs/2026/", "docs/2026/a.txt", "docs/筆記.md"]
    assert (await client.get("/api/files/zip", params={"scope": s, "path": "nope"})).status_code == 404
    # global scope works too
    r = await client.get("/api/files/zip", params={"scope": "global"})
    assert r.status_code == 200 and zipfile.ZipFile(io.BytesIO(r.content)).testzip() is None


# ------------------------------------------------------------------ tools with paths
async def test_tools_write_into_folders_list_tree_read_search(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=False)
    project = await svc.projects.get(pj["id"])
    cid = await new_conv(client, project_id=pj["id"])
    gid, events = await tool_call(client, llm, app_server, cid, "file_write",
                                  {"name": "reports/2026/q1-summary.md", "content": "# Q1\nrevenue up"})
    assert events[-1] == {"type": "done", "status": "done"}  # creating = safe, no approval
    res = (await tool_results(client, cid))[0][0]
    assert res["path"] == "reports/2026/q1-summary.md" and res["created_folders"] == ["reports", "reports/2026"]
    ctx = {"project": project}
    for args in ({"name": "notes/ideas.md", "content": "lanterns"}, {"name": "notes/2026/jan.md", "content": "jan lanterns"}):
        assert json.loads(await run_auto_tool(svc, "file_write", args, cid, ctx))["ok"]
    r = json.loads(await run_auto_tool(svc, "folder_create", {"path": "data/raw"}, cid, ctx))
    assert r["created"] == ["data", "data/raw"]
    await svc.files.wait_idle()
    lst = json.loads(await run_auto_tool(svc, "file_list", {}, cid, ctx))
    assert "├── " in lst["tree"] or "└── " in lst["tree"]
    assert "raw/" in lst["tree"] and "q1-summary.md" in lst["tree"]
    assert {f["path"] for f in lst["files"]} == {"reports/2026/q1-summary.md", "notes/ideas.md", "notes/2026/jan.md"}
    flat = json.loads(await run_auto_tool(svc, "file_list", {"folder": "notes", "recursive": False}, cid, ctx))
    assert [f["path"] for f in flat["files"]] == ["notes/ideas.md"] and flat["folders"] == [{"path": "notes/2026", "scope": "project"}]
    rd = json.loads(await run_auto_tool(svc, "file_read", {"file": "notes/2026/jan.md"}, cid, ctx))
    assert rd["content"] == "jan lanterns" and rd["path"] == "notes/2026/jan.md"
    rd = json.loads(await run_auto_tool(svc, "file_read", {"file": "jan.md"}, cid, ctx))  # unique bare name
    assert rd["path"] == "notes/2026/jan.md"
    sr = json.loads(await run_auto_tool(svc, "file_search", {"pattern": "lanterns", "folder": "notes/2026"}, cid, ctx))
    assert [x["path"] for x in sr["results"]] == ["notes/2026/jan.md"]
    # ambiguous bare name
    await run_auto_tool(svc, "file_write", {"name": "drafts/jan.md", "content": "x"}, cid, ctx)
    amb = json.loads(await run_auto_tool(svc, "file_read", {"file": "jan.md"}, cid, ctx))
    assert "several files" in amb["error"]
    bad = json.loads(await run_auto_tool(svc, "file_write", {"name": "../x.md", "content": "x"}, cid, ctx))
    assert "'..'" in bad["error"]
    hits = await svc.files.search("revenue", scope={"project_id": pj["id"], "include_global": False})
    assert hits[0]["path"] == "reports/2026/q1-summary.md"


async def test_tool_move_and_folder_delete_permissions(client, llm, app_server, s3):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=False)
    project = await svc.projects.get(pj["id"])
    cid = await new_conv(client, project_id=pj["id"])
    ctx = {"project": project}
    w = json.loads(await run_auto_tool(svc, "file_write", {"name": "inbox/todo.md", "content": "a"}, cid, ctx))
    # overwrite of a file inside a folder still asks
    gid, events = await tool_call(client, llm, app_server, cid, "file_write",
                                  {"name": "inbox/todo.md", "content": "b", "mode": "overwrite"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["reason"] == "overwrite_existing"
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": False})
    await wait_gen(svc, gid)
    # move file into another folder (direct call) and rename
    mv = json.loads(await run_auto_tool(svc, "file_move", {"file": "inbox/todo.md", "to": "done/"}, cid, ctx))
    assert mv["path"] == "done/todo.md" and mv["moved_from"] == "inbox/todo.md"
    mv = json.loads(await run_auto_tool(svc, "file_move", {"file": w["id"], "to": "done/2026/todo-final.md"}, cid, ctx))
    assert mv["path"] == "done/2026/todo-final.md"
    # rename a folder
    mv = json.loads(await run_auto_tool(svc, "file_move", {"file": "done/", "to": "archive"}, cid, ctx))
    assert mv["folder"] == "archive/" and (await svc.files.get(w["id"]))["path"] == "archive/2026"
    # folder delete through file_delete asks first (default Ask) and works after approval
    gid, events = await tool_call(client, llm, app_server, cid, "file_delete", {"file": "archive/"})
    ap = next(e["approval"] for e in events if e["type"] == "approval")
    assert ap["tool_name"] == "file_delete" and ap["reason"] == "ask"
    await client.post(f"/api/approvals/{ap['id']}", json={"approve": True})
    assert await wait_gen(svc, gid) == "done"
    res = (await tool_results(client, cid))[0][-1]
    assert res["deleted_folder"] == "archive/" and res["deleted_files"] == 1
    with pytest.raises(AppError):
        await svc.files.get(w["id"])
    # folder_create runs without approval in the loop
    gid, events = await tool_call(client, llm, app_server, cid, "folder_create", {"path": "research/sources"})
    assert not [e for e in events if e["type"] == "approval"] and events[-1]["status"] == "done"


async def test_run_python_keeps_relative_paths(client, llm, app_server, reset_perms):
    svc = app_server["svc"]
    pj = await make_project(client, use_global_files=False)
    project = await svc.projects.get(pj["id"])
    cid = await new_conv(client, project_id=pj["id"])
    ctx = {"project": project}
    await run_auto_tool(svc, "file_write", {"name": "data/in.csv", "content": "a,b\n1,2\n"}, cid, ctx)
    code = "import os\nos.makedirs('out', exist_ok=True)\nopen('out/res.txt','w').write(open('data/in.csv').read().upper())\nprint('ok')"
    res = json.loads(await run_auto_tool(svc, "run_python", {"code": code, "input_files": ["data/in.csv"],
                                                             "output_files": ["out/res.txt"]}, cid, ctx))
    assert res["saved_files"][0]["path"] == "out/res.txt", res


@pytest.fixture
async def reset_perms(client):
    yield
    await client.patch("/api/settings", json={"tool_permissions": {}, "unattended_approval": "deny"})


async def test_attached_files_show_path(client, app_server):
    f = await upload(client, "ctx.md", b"context words here", folder=f"att-{uid()}")
    await app_server["svc"].files.wait_idle()
    cid = await new_conv(client)
    r = await client.post(f"/api/conversations/{cid}/files", json={"file_id": f["id"]})
    assert r.json()[0]["path"] == f["path"]
    ctx = await app_server["svc"].files.attached_context(cid)
    assert f'path="{f["path"]}/ctx.md"' in ctx


async def test_project_delete_keep_files_renames_clashes(client, app_server):
    tag = uid()
    await upload(client, "same.md", b"global", folder=f"clash-{tag}")
    pj = await make_project(client)
    await upload(client, "same.md", b"project", pj["id"], folder=f"clash-{tag}")
    await client.post("/api/folders", json={"scope": pj["id"], "path": f"empty-{tag}"})
    r = await client.delete(f"/api/projects/{pj['id']}", params={"files": "keep"})
    assert r.status_code == 200, r.text
    t = await tree(client, "global")
    names = sorted(f["filename"] for f in t["files"] if f["path"] == f"clash-{tag}")
    assert names == ["same (2).md", "same.md"]
    assert f"empty-{tag}" in t["folders"]


# ------------------------------------------------------------------ migration 005 + backup v4
async def test_migration_005_dedupes_and_moves_files_to_root():
    name = f"lk_mig5_{uid()}"
    url = make_db(name)
    try:
        root = Path(__file__).resolve().parents[1] / "agent" / "migrations"
        with psycopg.connect(url, autocommit=True) as c:
            c.execute("CREATE TABLE schema_migrations (version integer PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            for path in sorted(root.glob("00[1-4]_*.sql")):
                c.execute(path.read_text())
                c.execute("INSERT INTO schema_migrations (version, name) VALUES (%s,%s)", (int(path.name[:3]), path.stem[4:]))
            for i, fn in enumerate(["a.md", "a.md", "a (2).md", "a.md", "noext", "noext"]):
                c.execute("INSERT INTO files (id, filename, s3_key, created_at) VALUES (%s,%s,%s, now() + %s * interval '1 second')",
                          (f"f{i}", fn, f"k{i}", i))
        db = Database(url)
        await db.open()
        try:
            assert await db.migrate() == [5, 6]
            rows = await db.fetch("SELECT id, filename, path FROM files ORDER BY id")
            assert {r["path"] for r in rows} == {""}
            assert [r["filename"] for r in rows] == ["a.md", "a (3).md", "a (2).md", "a (4).md", "noext", "noext (2)"]
            assert await db.fetchval("SELECT count(*) FROM folders") == 0
        finally:
            await db.close()
    finally:
        drop_db(name)


async def test_backup_v4_round_trip_and_v3_into_root(client, app_server):
    svc = app_server["svc"]
    pj = await make_project(client, name="Backup " + uid())
    f = await upload(client, "kept.md", b"kept", pj["id"], folder="a/b")
    await client.post("/api/folders", json={"scope": pj["id"], "path": "empty/one"})
    data = (await client.get("/api/backup/export")).json()
    assert data["version"] == 4
    assert {"project_id": pj["id"], "path": "empty/one"} in [{k: d[k] for k in ("project_id", "path")} for d in data["folders"]]
    assert next(x for x in data["files"] if x["id"] == f["id"])["path"] == "a/b"
    # restore into a fresh database
    name = f"lk_bk4_{uid()}"
    url = make_db(name)
    try:
        db = Database(url)
        await db.open()
        try:
            await db.migrate()
            from agent.backup import import_merge

            counts = await import_merge(db, data)
            assert counts["files"] >= 1 and counts["folders"] >= 4
            row = await db.fetchrow("SELECT path, filename, project_id FROM files WHERE id=%s", (f["id"],))
            assert (row["path"], row["filename"], row["project_id"]) == ("a/b", "kept.md", pj["id"])
            paths = {r["path"] for r in await db.fetch("SELECT path FROM folders WHERE project_id=%s", (pj["id"],))}
            assert {"a", "a/b", "empty", "empty/one"} <= paths
            # a v3 backup (no paths, no folders) lands in the root; a clashing name is kept as " (2)"
            v3 = {"format": "lanternkeep-backup", "version": 3, "files": [
                {"id": "old1", "filename": "kept.md", "s3_key": "k-old1", "project_id": pj["id"]},
                {"id": "old2", "filename": "kept.md", "s3_key": "k-old2", "project_id": pj["id"]}]}
            await db.execute("INSERT INTO files (id, filename, path, s3_key, project_id) VALUES ('x0','kept.md','',%s,%s)",
                             ("k-x0", pj["id"]))
            await import_merge(db, v3)
            got = {r["id"]: (r["path"], r["filename"]) for r in await db.fetch(
                "SELECT id, path, filename FROM files WHERE id IN ('old1','old2')")}
            assert got == {"old1": ("", "kept (2).md"), "old2": ("", "kept (3).md")}
            again = await import_merge(db, data)  # merging twice adds nothing
            assert again.get("files", 0) == 0
        finally:
            await db.close()
    finally:
        drop_db(name)
