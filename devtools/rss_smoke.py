"""Dev-only smoke test: start `python app.py` as a subprocess (with external mocks), exercise it, report RSS."""
import base64, json, os, subprocess, sys, time
from pathlib import Path
import httpx
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _k in [k for k in os.environ if k.lower().endswith("_proxy")]:
    del os.environ[_k]
PY = sys.executable
def rss(pid):
    for line in open(f"/proc/{pid}/status"):
        if line.startswith(("VmRSS", "VmHWM")):
            print("  ", line.strip())
procs = []
try:
    procs.append(subprocess.Popen([PY, "-m", "moto.server", "-H", "127.0.0.1", "-p", "18993"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    procs.append(subprocess.Popen([PY, "-c", "import sys,uvicorn;sys.path.insert(0,'.');from tests.mocks import *;uvicorn.run(llm_app(LLMControl()),host='127.0.0.1',port=18991,log_level='warning')"], cwd=ROOT))
    time.sleep(3)
    import boto3
    boto3.client("s3", endpoint_url="http://127.0.0.1:18993", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x").create_bucket(Bucket="rss-smoke")
    env = dict(os.environ, SERVER_PORT="18990", DATABASE_URL=sys.argv[1], APP_PASSWORD="pw", ENCRYPTION_KEY=base64.b64encode(b"k" * 32).decode(),
               S3_ENDPOINT="http://127.0.0.1:18993", S3_BUCKET="rss-smoke", S3_ACCESS_KEY_ID="x", S3_SECRET_ACCESS_KEY="x", S3_REGION="us-east-1", S3_FORCE_PATH_STYLE="true",
               PROVIDER_1_NAME="mock", PROVIDER_1_BASE_URL="http://127.0.0.1:18991/v1", PROVIDER_1_MODELS="mock-chat,mock-embed,mock-rerank", LOG_LEVEL="warning")
    app = subprocess.Popen([PY, "app.py"], cwd=ROOT, env=env)
    procs.append(app)
    base = "http://127.0.0.1:18990"
    for _ in range(100):
        try:
            if httpx.get(base + "/healthz").json()["db"] == "ok": break
        except Exception: pass
        time.sleep(0.2)
    print("healthz:", httpx.get(base + "/healthz").json())
    print("login page:", httpx.get(base + "/login").status_code)
    print("RSS after startup:"); rss(app.pid)
    c = httpx.Client(base_url=base, headers={"Origin": base}, timeout=30)
    assert c.post("/api/login", json={"password": "pw"}).status_code == 200
    c.patch("/api/settings", json={"default_chat_model": "env1::mock-chat", "default_embedding_model": "env1::mock-embed",
                                   "default_rerank_model": "env1::mock-rerank", "web_search_provider": "searxng",
                                   "searxng_url": "http://127.0.0.1:18991"})
    projects = [c.post("/api/projects", json={"name": f"P{i}", "instructions": "be brief " * 100}).json()["id"] for i in range(5)]
    for i in range(30):
        c.post("/api/skills", json={"name": f"skill-{i}", "description": f"Skill number {i}.", "body": "step\n" * 2000})
    for i, pid in enumerate(projects * 4):
        cid = c.post("/api/conversations", json={"project_id": pid}).json()["id"]
        c.post(f"/api/conversations/{cid}/messages", json={"content": f"project chat {i}"})
    for _ in range(10): c.post("/api/search/test", json={"query": "panel hosting"})
    for i in range(20):
        cid = c.post("/api/conversations", json={}).json()["id"]
        c.post(f"/api/conversations/{cid}/messages", json={"content": f"hello {i} " * 50})
    pdf = (ROOT / "tests").exists()
    from tests.test_files_backup import make_pdf, make_docx
    big = make_pdf([f"line {i} lorem ipsum dolor sit amet" for i in range(30)] )
    for i in range(10):
        c.post("/api/files", files={"file": (f"f{i}.pdf", big, "application/pdf")})
        c.post("/api/files", files={"file": (f"d{i}.docx", make_docx(["paragraph"] * 200), "application/octet-stream")},
               data={"project_id": projects[i % 5]})
    c.post("/api/files", files={"file": ("big.txt", ("lorem ipsum " * 180000).encode(), "text/plain")})
    time.sleep(4)
    for _ in range(10): c.post("/api/knowledge/search", json={"query": "lorem ipsum"})
    for pid in projects: c.post("/api/knowledge/search", json={"query": "paragraph", "project_id": pid})
    c.get("/api/backup/export")
    # folders + streamed downloads: 40 files in nested folders (8 MB incompressible), whole-scope ZIP and single files
    for i in range(40):
        c.post("/api/files", files={"file": (f"blob-{i}.bin", os.urandom(200_000))}, data={"folder": f"bulk/{i % 4}/sub-{i % 3}"})
    c.post("/api/folders", json={"scope": "global", "path": "bulk/empty"})
    with c.stream("GET", "/api/files/zip", params={"scope": "global"}) as r:
        zsize = sum(len(ch) for ch in r.iter_bytes())
    for f in c.get("/api/files/tree", params={"scope": "global"}).json()["files"][:10]:
        c.get(f"/api/files/{f['id']}/content")
    print("streamed ZIP of the global files:", zsize, "bytes")
    print("files:", [(f["filename"], f["status"]) for f in c.get("/api/files").json()][:3], "...")
    print("RSS after 40 chats (20 in 5 projects), 30 skills, 21 uploads (incl. 2 MB text), reranked search, web search, export:"); rss(app.pid)
finally:
    for p in procs: p.terminate()
