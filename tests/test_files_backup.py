from __future__ import annotations

import asyncio
import io
import json

import httpx
import pytest

from tests.conftest import new_conv, send, wait_gen


def make_pdf(lines: list[str], cjk: bool = False) -> bytes:
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    if cjk:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.cidfonts import UnicodeCIDFont

        pdfmetrics.registerFont(UnicodeCIDFont("MSung-Light"))
        c.setFont("MSung-Light", 14)
    y = 760
    for line in lines:
        c.drawString(60, y, line)
        y -= 22
    c.save()
    return buf.getvalue()


def make_blank_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.rect(100, 100, 300, 300, fill=1)  # an "image-only" page with no text layer
    c.save()
    return buf.getvalue()


def make_docx(paragraphs: list[str]) -> bytes:
    import docx

    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    t = d.add_table(rows=1, cols=2)
    t.rows[0].cells[0].text = "表格欄位"
    t.rows[0].cells[1].text = "TableCellValue"
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


async def upload(client, name: str, data: bytes, ctype: str) -> dict:
    r = await client.post("/api/files", files={"file": (name, data, ctype)})
    assert r.status_code == 200, r.text
    return r.json()


async def wait_file(client, fid: str, app_server) -> dict:
    await app_server["svc"].files.wait_idle()
    for _ in range(100):
        f = next(x for x in (await client.get("/api/files")).json() if x["id"] == fid)
        if f["status"] != "processing":
            return f
        await asyncio.sleep(0.05)
    raise TimeoutError


async def test_upload_extract_search_download_delete(client, app_server, s3, llm):
    pdf = make_pdf(["Quarterly report for the Zephyr project.", "Revenue grew because of quantum espresso."])
    cjk = make_pdf(["臺北市的量子咖啡館研究報告", "第二季營收成長百分之二十"], cjk=True)
    blank = make_blank_pdf()
    dx = make_docx(["會議紀錄：下週三討論預算", "Action item: buy more marmalade."])
    code = "def fibonacci(n):\n    return n if n < 2 else fibonacci(n-1) + fibonacci(n-2)\n".encode()

    f_pdf = await upload(client, "report.pdf", pdf, "application/pdf")
    f_cjk = await upload(client, "台北報告.pdf", cjk, "application/pdf")
    f_blank = await upload(client, "scan.pdf", blank, "application/pdf")
    f_docx = await upload(client, "notes.docx", dx, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    f_code = await upload(client, "fib.py", code, "text/x-python")
    assert "s3_key" not in f_pdf

    assert (await wait_file(client, f_pdf["id"], app_server))["status"] == "ready"
    assert (await wait_file(client, f_cjk["id"], app_server))["status"] == "ready"
    nb = await wait_file(client, f_blank["id"], app_server)
    assert nb["status"] == "no_text_layer" and nb["chunks"] == 0
    assert (await wait_file(client, f_docx["id"], app_server))["status"] == "ready"
    assert (await wait_file(client, f_code["id"], app_server))["status"] == "ready"

    async def search(q):
        r = await client.post("/api/knowledge/search", json={"query": q})
        return r.json()["results"]

    assert (await search("quantum espresso"))[0]["file_id"] == f_pdf["id"]
    assert (await search("量子咖啡"))[0]["file_id"] == f_cjk["id"]
    assert (await search("營收成長"))[0]["file_id"] == f_cjk["id"]
    assert (await search("預算"))[0]["file_id"] == f_docx["id"]
    assert (await search("marmalade"))[0]["file_id"] == f_docx["id"]
    assert (await search("TableCellValue"))[0]["file_id"] == f_docx["id"]
    assert (await search("fibonacci"))[0]["file_id"] == f_code["id"]
    assert await search("zzqqxxnotpresent") == []

    # knowledge_search as a tool through the agent loop
    llm["ctl"].push({"tool_calls": [{"id": "call_ks", "name": "knowledge_search", "arguments": {"query": "量子咖啡館"}}]}, {"text": "found"})
    cid = await new_conv(client)
    gid = await send(client, cid, "search my files")
    await wait_gen(app_server["svc"], gid)
    conv = (await client.get(f"/api/conversations/{cid}")).json()
    tool = json.loads(next(m for m in conv["messages"] if m["role"] == "tool")["content"])
    assert tool["results"][0]["filename"] == "台北報告.pdf"

    # embeddings (optional): turn on, backfill, hybrid search still works
    await client.patch("/api/settings", json={"default_embedding_model": "env1::mock-embed"})
    try:
        await app_server["svc"].files.embed_pending()  # the background loop may already have done it
        assert await app_server["svc"].db.fetchval("SELECT count(*) FROM chunks WHERE embedding IS NULL") == 0
        assert llm["ctl"].embed_calls > 0
        f = next(x for x in (await client.get("/api/files")).json() if x["id"] == f_cjk["id"])
        assert f["embedded"] == f["chunks"] > 0
        assert (await search("量子咖啡"))[0]["file_id"] == f_cjk["id"]
    finally:
        await client.patch("/api/settings", json={"default_embedding_model": ""})

    # attach to a conversation -> content goes into the system prompt
    r = await client.post(f"/api/conversations/{cid}/files", json={"file_id": f_docx["id"]})
    assert [x["id"] for x in r.json()] == [f_docx["id"]]
    gid = await send(client, cid, "summarise the attached notes")
    await wait_gen(app_server["svc"], gid)
    assert "marmalade" in llm["ctl"].requests[-1]["messages"][0]["content"]

    # download via presigned URL
    url = (await client.get(f"/api/files/{f_cjk['id']}/download")).json()["url"]
    async with httpx.AsyncClient() as raw:
        got = await raw.get(url)
    assert got.status_code == 200 and got.content == cjk

    # delete removes the S3 object and the chunks
    key = await app_server["svc"].db.fetchval("SELECT s3_key FROM files WHERE id=%s", (f_cjk["id"],))
    assert (await client.delete(f"/api/files/{f_cjk['id']}")).status_code == 200
    with pytest.raises(Exception):
        s3["client"].head_object(Bucket=s3["bucket"], Key=key)
    assert await app_server["svc"].db.fetchval("SELECT count(*) FROM chunks WHERE file_id=%s", (f_cjk["id"],)) == 0
    assert await search("量子咖啡") == []


async def test_upload_limits(client):
    r = await client.post("/api/files", files={"file": ("big.txt", b"a" * (3 * 1024 * 1024), "text/plain")})
    assert r.status_code == 413 and r.json()["error"]["code"] == "files.too_large"
    r = await client.post("/api/files", files={"file": ("empty.txt", b"", "text/plain")})
    assert r.json()["error"]["code"] == "files.empty"


async def test_storage_not_configured_is_clear():
    from agent.config import Config
    from agent.errors import AppError
    from agent.files import FileService
    from agent.storage import Storage

    st = Storage(Config())
    assert not st.enabled
    fs = FileService(None, st, None, None, None, 25)  # type: ignore[arg-type]
    with pytest.raises(AppError) as e:
        await fs.save_upload("a.txt", "text/plain", None)
    assert e.value.code == "storage.not_configured" and e.value.status == 503


async def test_backup_round_trip(client, app_server, llm):
    from agent import backup
    from agent.db import Database
    from tests.conftest import drop_db, make_db

    cid = await new_conv(client, title="Backup me")
    gid = await send(client, cid, "a message to keep")
    await wait_gen(app_server["svc"], gid)
    await client.post("/api/memories", json={"content": "backup memory line"})
    await client.patch("/api/settings", json={"tavily_api_key": "tvly-should-not-export"})
    r = await client.get("/api/backup/export")
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    for needle in ("tvly-should-not-export", '"v1:'):
        i = r.text.find(needle)
        assert i < 0, r.text[max(0, i - 300): i + 100]
    data = r.json()
    assert data["format"] == "lanternkeep-backup"
    await client.patch("/api/settings", json={"tavily_api_key": ""})

    url = make_db("lanternkeep_backup_test")
    try:
        db = Database(url)
        await db.open()
        await db.migrate()
        counts = await backup.import_merge(db, data)
        assert counts["conversations"] == len(data["conversations"])
        assert counts["messages"] == len(data["messages"])
        again = await backup.import_merge(db, data)  # merge is idempotent
        assert again.get("conversations", 0) == 0 and again.get("messages", 0) == 0 and again.get("memories", 0) == 0
        out = await backup.export_all(db)
        assert {c["id"] for c in out["conversations"]} == {c["id"] for c in data["conversations"]}
        assert sorted(m["content"] for m in out["messages"]) == sorted(m["content"] for m in data["messages"])
        assert "backup memory line" in [m["content"] for m in out["memories"]]
        assert len(out["chunks"]) == len(data["chunks"])
        await db.close()
    finally:
        drop_db("lanternkeep_backup_test")
    # import through the API into the live instance (merge: nothing duplicated)
    r = await client.post("/api/backup/import", files={"file": ("b.json", json.dumps(data).encode(), "application/json")})
    assert r.status_code == 200 and r.json()["imported"].get("conversations", 0) == 0
    r = await client.post("/api/backup/import", json={"format": "nope"})
    assert r.json()["error"]["code"] == "backup.invalid_format"
