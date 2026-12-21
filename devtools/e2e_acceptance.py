"""Dev-only end-to-end acceptance pass: drives the real UI with Playwright (headless Chromium)
against devtools/demo_stack.py (real Postgres, an S3 server, the mock model that issues tool calls).

Usage: python devtools/e2e_acceptance.py --pg postgresql://postgres@127.0.0.1:54329/postgres \
           --scenario a|b|c|d|e|f|g|mobile|long --out DIR
Each scenario starts its own stack (fresh database) and writes DIR/<scenario>.json with its checks.
Scenarios that need state from another (e uses a backup, f restarts) set it up themselves.
Set LK_BROWSER_LD to a directory of shared libraries Chromium needs, if the system lacks them.
Playwright is NOT an app dependency.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
for _k in [k for k in os.environ if k.lower().endswith("_proxy")]:
    del os.environ[_k]

import logging  # noqa: E402

import httpx  # noqa: E402

logging.getLogger("werkzeug").setLevel(logging.ERROR)
import psycopg  # noqa: E402
from playwright.sync_api import Page, expect, sync_playwright  # noqa: E402

PASSWORD = "demo-password"


def free_port_block(n: int = 4) -> int:
    for _ in range(50):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            base = s.getsockname()[1]
        if base + n < 65000 and all(_free(base + i) for i in range(n)):
            return base
    raise RuntimeError("no free ports")


def _free(port: int) -> bool:
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


class S3:
    """An S3 server (moto) that outlives app restarts within one scenario."""

    def __init__(self) -> None:
        from moto.server import ThreadedMotoServer

        self.port = free_port_block(1)
        self.server = ThreadedMotoServer(ip_address="127.0.0.1", port=self.port, verbose=False)
        self.server.start()
        self.endpoint = f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.server.stop()


class Stack:
    def __init__(self, pg: str, s3: S3, db: str, tick: float = 1.0) -> None:
        self.pg, self.s3, self.db, self.tick = pg, s3, db, tick
        self.port = free_port_block(3)
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None
        self.log = Path(tempfile.gettempdir()) / f"e2e-{db}.log"

    @property
    def llm(self) -> str:
        return f"http://127.0.0.1:{self.port + 1}"

    @property
    def db_url(self) -> str:
        return self.pg.rsplit("/", 1)[0] + "/" + self.db

    def start(self, keep_db: bool = False) -> "Stack":
        env = dict(os.environ, LANTERNKEEP_SCHEDULER_TICK=str(self.tick))
        args = [sys.executable, str(ROOT / "devtools" / "demo_stack.py"), "--pg", self.pg, "--port", str(self.port),
                "--db", self.db, "--s3-endpoint", self.s3.endpoint]
        if keep_db:
            args.append("--keep-db")
        self.proc = subprocess.Popen(args, cwd=ROOT, env=env, stdout=open(self.log, "a"), stderr=subprocess.STDOUT)
        for _ in range(300):
            try:
                if httpx.get(self.base + "/healthz", timeout=1).json()["db"] == "ok":
                    return self
            except Exception:
                pass
            if self.proc.poll() is not None:
                raise RuntimeError("stack exited: " + self.log.read_text()[-2000:])
            time.sleep(0.1)
        raise RuntimeError("stack did not start")

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None

    def drop(self) -> None:
        with psycopg.connect(self.pg, autocommit=True) as c:
            c.execute(f'DROP DATABASE IF EXISTS "{self.db}" WITH (FORCE)')

    def sql(self, q: str, params: Any = None) -> list[tuple]:
        with psycopg.connect(self.db_url, autocommit=True) as c:
            cur = c.execute(q, params)
            return cur.fetchall() if cur.description else []


class Api:
    def __init__(self, stack: Stack) -> None:
        self.s = stack
        self.c = httpx.Client(base_url=stack.base, headers={"Origin": stack.base}, timeout=30)
        assert self.c.post("/api/login", json={"password": PASSWORD}).status_code == 200

    def __call__(self, method: str, path: str, **kw: Any) -> Any:
        r = self.c.request(method, path, **kw)
        assert r.status_code < 400, (method, path, r.status_code, r.text[:500])
        ctype = r.headers.get("content-type", "")
        return r.json() if ctype.startswith("application/json") else r

    def push(self, *steps: dict[str, Any]) -> None:
        assert httpx.post(self.s.llm + "/control/push", json=list(steps)).status_code == 200

    def wait_gen(self, cid: str, until=("done", "waiting_approval", "error", "stopped"), timeout: float = 20) -> dict[str, Any]:
        end = time.time() + timeout
        while time.time() < end:
            conv = self("GET", f"/api/conversations/{cid}")
            g = conv.get("generation")
            if g and g["status"] in until:
                return conv
            time.sleep(0.1)
        raise TimeoutError(cid)


class Report:
    def __init__(self, name: str, out: Path) -> None:
        self.name, self.out = name, out
        self.checks: list[dict[str, Any]] = []
        self.console: list[str] = []
        self.t0 = time.time()

    def check(self, what: str, ok: bool, detail: Any = "") -> None:
        self.checks.append({"check": what, "ok": bool(ok), "detail": str(detail)[:500]})
        print(("PASS " if ok else "FAIL ") + what + (f"  [{detail}]" if detail and not ok else ""), flush=True)

    def save(self, error: str | None = None) -> bool:
        ok = error is None and all(c["ok"] for c in self.checks) and not self.console
        data = {"scenario": self.name, "ok": ok, "seconds": round(time.time() - self.t0, 1), "checks": self.checks,
                "console_errors": self.console, "error": error}
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / f"{self.name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2))
        print(f"== scenario {self.name}: {'PASS' if ok else 'FAIL'} ({len(self.checks)} checks, {data['seconds']} s)", flush=True)
        return ok


def launch(pw: Any) -> Any:
    env = dict(os.environ)
    if os.environ.get("LK_BROWSER_LD"):
        env["LD_LIBRARY_PATH"] = os.environ["LK_BROWSER_LD"]
    return pw.chromium.launch(env=env)


def new_page(browser: Any, rep: Report, stack: Stack, viewport=(1360, 900), theme: str | None = None, lang: str = "en") -> Page:
    ctx = browser.new_context(viewport={"width": viewport[0], "height": viewport[1]}, accept_downloads=True, locale="en-US")
    if theme:
        ctx.add_init_script(f"try {{ localStorage.setItem('lanternkeep.theme', '{theme}'); }} catch (e) {{}}")
    page = ctx.new_page()
    page.set_default_timeout(10000)
    page.on("console", lambda m: rep.console.append(m.text[:300]) if m.type == "error" and m.text[:300] not in rep.console else None)
    page.on("pageerror", lambda e: rep.console.append("pageerror: " + str(e)))
    PROMPTS[id(page)] = ""
    page.on("dialog", lambda d: d.accept(PROMPTS.get(id(page), "")) if d.type == "prompt" else d.accept())
    page.goto(stack.base + "/login")
    if lang != "en":
        page.wait_for_selector("#lang-select option", state="attached")
        page.select_option("#lang-select", lang)
    page.fill("#password", PASSWORD)
    page.click("#login-form button[type=submit]")
    page.wait_for_url(stack.base + "/")
    page.wait_for_selector("#new-chat")
    return page


PROMPTS: dict[int, str] = {}


def prompt_next(page: Page, value: str) -> None:
    PROMPTS[id(page)] = value


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()[:16]


def make_source_tree(base: Path) -> dict[str, bytes]:
    """A folder on disk to upload: nested, UTF-8 names, a binary file, an empty folder."""
    files = {
        "research/README.md": b"# Research\n\nSources for the launch.\n",
        "research/interviews/2026-01 Mia.txt": "Interview notes with Mia: wants lanterns.\n".encode(),
        "research/interviews/訪談-台北.md": "# 台北訪談\n\n使用者喜歡燈籠。\n".encode(),
        "research/data/prices.csv": b"item,price\nlantern,12\nwick,1\n",
        "research/data/blob.bin": bytes(range(256)) * 64,
    }
    for rel, data in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (base / "research" / "empty-later").mkdir(parents=True, exist_ok=True)
    return files


def tree_of(api: Api, scope: str) -> dict[str, Any]:
    return api("GET", "/api/files/tree", params={"scope": scope})


def wait_ready(api: Api, scope: str, timeout: float = 15) -> dict[str, Any]:
    end = time.time() + timeout
    while time.time() < end:
        t = tree_of(api, scope)
        if all(f["status"] != "processing" for f in t["files"]):
            return t
        time.sleep(0.2)
    return tree_of(api, scope)


def project_button(page: Page, name: str, which: str) -> None:
    """Click a project's hover button: which = 'settings' (gear) or 'new_chat' (+)."""
    head = f".project-item:has-text('{name}') .project-head"
    if page.locator(head).count() == 0:  # created through the API after the page loaded
        page.reload()
        page.wait_for_selector(head)
    page.hover(head)
    page.click(head + (" button[aria-label]:last-child" if which == "settings" else " button[aria-label]:nth-last-child(2)"))


def open_project_files(page: Page, name: str) -> None:
    project_button(page, name, "settings")
    page.wait_for_selector("#project-dialog[open] #pj-files-browser .fb-toolbar")


def open_task_chat(page: Page, project: str) -> None:
    sel = ".conv-item:has(.task-mark) .conv-title"
    if not page.locator(sel).first.is_visible():
        page.click(f".project-item:has-text('{project}') .project-toggle")
    page.click(sel)


def row_action(page: Page, row: str, label: str) -> None:
    """Hover a file-browser row (its buttons show on hover) and press one of them."""
    page.hover(row)
    page.click(f"{row} button[aria-label='{label}']")


def send_ui(page: Page, text: str) -> None:
    page.fill("#input", text)
    page.press("#input", "Enter")


# ============================================================================ scenarios
def scenario_a(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Project, folder upload from disk, agent writes report + notes into folders, edit, move, Ask prompts."""
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    api("PATCH", "/api/settings", json={"default_chat_model": "env1::mock-chat"})
    # create a project through the UI
    page.click("#new-project")
    page.fill("#pj-name", "Lantern launch")
    page.click("#pj-save")
    page.wait_for_selector(".project-item:has-text('Lantern launch')")
    proj = next(p for p in api("GET", "/api/projects") if p["name"] == "Lantern launch")
    rep.check("project created in the UI", proj["unattended_approval"] == "allow", proj)
    # upload a folder from disk (webkitdirectory input) into the project's files
    src = tmp / "src"
    files = make_source_tree(src)
    open_project_files(page, "Lantern launch")
    page.set_input_files("#pj-files-browser input[webkitdirectory]", str(src / "research"))
    page.wait_for_selector("#pj-files-browser .fb-row.folder:has-text('research')", timeout=20000)
    t = wait_ready(api, proj["id"])
    got = {f"{f['path']}/{f['filename']}" for f in t["files"]}
    rep.check("folder upload keeps relative structure", got == set(files), sorted(got))
    rep.check("sub-folders are created for the upload", {"research", "research/data", "research/interviews"} <= set(t["folders"]), t["folders"])
    # drop files from the OS onto a folder row (simulated DataTransfer)
    page.click("#pj-files-browser .fb-row.folder:has-text('research') .fb-name")
    page.wait_for_selector("#pj-files-browser .fb-row.folder:has-text('interviews')")
    page.evaluate("""() => {
        const dt = new DataTransfer();
        dt.items.add(new File(['dropped one'], 'dropped.txt', {type: 'text/plain'}));
        const row = document.querySelector('#pj-files-browser .fb-row.folder[data-folder="research/interviews"]');
        row.dispatchEvent(new DragEvent('drop', {dataTransfer: dt, bubbles: true, cancelable: true}));
    }""")
    page.wait_for_timeout(1500)
    t = tree_of(api, proj["id"])
    rep.check("OS drop onto a folder uploads into it",
              any(f["path"] == "research/interviews" and f["filename"] == "dropped.txt" for f in t["files"]))
    # create a folder, rename it, drag a file onto it, then delete it (with confirm)
    prompt_next(page, "scratch")
    page.click("#pj-files-browser .fb-toolbar button:has-text('New folder')")
    page.wait_for_selector("#pj-files-browser .fb-row.folder[data-folder='research/scratch']")
    prompt_next(page, "scratch-renamed")
    row_action(page, "#pj-files-browser .fb-row.folder[data-folder='research/scratch']", "Rename")
    page.wait_for_selector("#pj-files-browser .fb-row.folder[data-folder='research/scratch-renamed']")
    readme = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "README.md")
    page.drag_and_drop(f"#pj-files-browser .fb-row.file[data-file='{readme['id']}']",
                       "#pj-files-browser .fb-row.folder[data-folder='research/scratch-renamed']")
    page.wait_for_timeout(800)
    moved = next(f for f in tree_of(api, proj["id"])["files"] if f["id"] == readme["id"])
    rep.check("drag a file onto a folder moves it", moved["path"] == "research/scratch-renamed", moved["path"])
    # move it back with the Move dialog
    page.click("#pj-files-browser .fb-row.folder[data-folder='research/scratch-renamed'] .fb-name")
    row_action(page, f"#pj-files-browser .fb-row.file[data-file='{readme['id']}']", "Move")
    page.wait_for_selector("#move-dialog[open] #mv-folders input")
    page.check("#move-dialog input[name=mv-folder][value='research']")
    page.click("#move-dialog button[value=move]")
    page.wait_for_timeout(600)
    moved = next(f for f in tree_of(api, proj["id"])["files"] if f["id"] == readme["id"])
    rep.check("move dialog moves a file back", moved["path"] == "research", moved["path"])
    page.click("#pj-files-browser .fb-crumbs .crumb:has-text('research')")
    row_action(page, "#pj-files-browser .fb-row.folder[data-folder='research/scratch-renamed']", "Delete")
    page.wait_for_timeout(600)
    rep.check("delete an (empty) folder after confirm", "research/scratch-renamed" not in tree_of(api, proj["id"])["folders"])
    page.click("#project-form button[value=cancel]")
    # chat in the project: the agent organizes its outputs into folders
    project_button(page, "Lantern launch", "new_chat")
    api.push(
        {"tool_calls": [{"id": "a1", "name": "file_list", "arguments": {}}]},
        {"tool_calls": [{"id": "a2", "name": "file_write", "arguments": {"name": "reports/2026/launch-report.md", "content": "# Launch report\n\nStatus: on track.\nOwner: Mia\n"}},
                        {"id": "a3", "name": "file_write", "arguments": {"name": "notes/meetings/2026-03-01-kickoff.md", "content": "# Kickoff\n- agree scope\n"}},
                        {"id": "a4", "name": "file_write", "arguments": {"name": "notes/meetings/2026-03-08-review.md", "content": "# Review\n- slip one week\n"}},
                        {"id": "a5", "name": "file_write", "arguments": {"name": "notes/ideas.md", "content": "- paper lanterns\n"}}]},
        {"text": "I wrote the **report** under `reports/2026/` and three notes under `notes/`."},
    )
    send_ui(page, "Write a launch report and meeting notes, organized in folders.")
    page.wait_for_selector(".msg.assistant:has-text('I wrote the')", timeout=20000)
    t = wait_ready(api, proj["id"])
    paths = {f"{f['path']}/{f['filename']}" for f in t["files"]}
    want = {"reports/2026/launch-report.md", "notes/meetings/2026-03-01-kickoff.md", "notes/meetings/2026-03-08-review.md", "notes/ideas.md"}
    rep.check("agent outputs land in sensible folders (not the root)", want <= paths and not any("/" not in p for p in want & paths), sorted(paths))
    cards = page.locator(".tool-card.done").count()
    rep.check("tool cards show each call finished", cards >= 5, cards)
    rep.check("tool card shows the path", page.locator(".tool-card .tool-target:has-text('reports/2026/launch-report.md')").count() == 1)
    # edit (Ask) with a diff, approve it
    api.push({"tool_calls": [{"id": "a6", "name": "file_edit", "arguments": {"file": "reports/2026/launch-report.md", "old_string": "on track", "new_string": "one week late"}}]},
             {"text": "Updated the status."})
    send_ui(page, "The launch slipped a week; update the report.")
    page.wait_for_selector(".approval.pending", timeout=20000)
    page.wait_for_selector(".approval.pending pre.diff .del:has-text('on track')")
    rep.check("edit approval shows a diff", page.locator(".approval.pending pre.diff .add:has-text('one week late')").count() >= 1)
    page.click(".approval.pending button.primary")
    page.wait_for_selector(".msg.assistant:has-text('Updated the status.')", timeout=20000)
    rep_file = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "launch-report.md")
    body = api("GET", f"/api/files/{rep_file['id']}/content").content.decode()
    rep.check("approved edit changed the stored file", "one week late" in body, body)
    # move (Ask): deny first, then approve
    api.push({"tool_calls": [{"id": "a7", "name": "file_move", "arguments": {"file": "notes/ideas.md", "to": "notes/archive/"}}]},
             {"text": "Okay, I left it."})
    send_ui(page, "Archive the ideas note.")
    page.wait_for_selector(".approval.pending", timeout=20000)
    page.click(".approval.pending button.ghost")
    page.wait_for_selector(".msg.assistant:has-text('Okay, I left it.')", timeout=20000)
    ideas = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "ideas.md")
    rep.check("denied move leaves the file", ideas["path"] == "notes", ideas["path"])
    rep.check("denied call is shown as denied", page.locator(".tool-card.denied").count() >= 1)
    api.push({"tool_calls": [{"id": "a8", "name": "file_move", "arguments": {"file": "notes/ideas.md", "to": "notes/archive/"}}]},
             {"text": "Archived."})
    send_ui(page, "Please archive it after all.")
    page.wait_for_selector(".approval.pending", timeout=20000)
    page.click(".approval.pending button.primary")
    page.wait_for_selector(".msg.assistant:has-text('Archived.')", timeout=20000)
    ideas = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "ideas.md")
    rep.check("approved move moved the file into a new folder", ideas["path"] == "notes/archive", ideas["path"])
    # regenerate, edit, branch, export from the UI
    page.hover(".msg.assistant:last-child")
    api.push({"text": "Archived (again)."})
    page.click(".msg.assistant:last-child button[aria-label='Regenerate reply']")
    page.wait_for_selector(".msg.assistant:has-text('Archived (again).')", timeout=20000)
    rep.check("regenerate replaces the last reply", page.locator(".msg.assistant:has-text('Archived.')").count() == 0)
    api.push({"text": "Edited answer."})
    page.locator("#input").focus()
    page.keyboard.press("ArrowUp")
    page.wait_for_selector(".edit-box")
    page.fill(".edit-box", "Please archive it after all, thanks.")
    page.keyboard.press("Enter")
    page.wait_for_selector(".msg.assistant:has-text('Edited answer.')", timeout=20000)
    rep.check("edit last message (ArrowUp) resends it", page.locator(".msg.user:has-text('thanks.')").count() == 1)
    with page.expect_download() as dl:
        page.click("#export-menu summary")
        page.click("#export-md")
    md = Path(dl.value.path()).read_text()
    rep.check("export Markdown downloads the chat", md.startswith("# ") and "launch-report.md" in md, md[:200])
    page.hover(".msg.user >> nth=0")
    page.click(".msg.user >> nth=0 >> button[aria-label^='Branch']")
    page.wait_for_selector(".conv-item.active .conv-title:has-text('\u2442')")
    rep.check("branch opens a new chat with the first message", page.locator(".msg.user").count() == 1)
    page.click(".msg pre.has-copy >> nth=0", timeout=2000) if page.locator(".msg pre.has-copy").count() else None
    browser.close()


def scenario_b(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Single-file download and project ZIP from the UI; unzip and compare structure and bytes."""
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    proj = api("POST", "/api/projects", json={"name": "Downloads 下載"})
    src = tmp / "src"
    files = make_source_tree(src)
    for rel, data in files.items():
        folder, name = rel.rsplit("/", 1)
        api("POST", "/api/files", files={"file": (name, data)}, data={"project_id": proj["id"], "folder": folder})
    api("POST", "/api/folders", json={"scope": proj["id"], "path": "research/empty-later"})
    wait_ready(api, proj["id"])
    open_project_files(page, "Downloads 下載")
    page.click("#pj-files-browser .fb-row.folder:has-text('research') .fb-name")
    page.click("#pj-files-browser .fb-row.folder[data-folder='research/data'] .fb-name")
    blob = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "blob.bin")
    with page.expect_download() as dl:
        row_action(page, f"#pj-files-browser .fb-row.file[data-file='{blob['id']}']", "Download")
    d = dl.value
    data = Path(d.path()).read_bytes()
    rep.check("single download returns the original bytes", data == files["research/data/blob.bin"], (len(data), sha(data)))
    rep.check("single download keeps the file name", d.suggested_filename == "blob.bin", d.suggested_filename)
    # a UTF-8 name
    page.click("#pj-files-browser .fb-crumbs .crumb:has-text('research')")
    page.click("#pj-files-browser .fb-row.folder[data-folder='research/interviews'] .fb-name")
    zh = next(f for f in tree_of(api, proj["id"])["files"] if f["filename"] == "訪談-台北.md")
    with page.expect_download() as dl:
        row_action(page, f"#pj-files-browser .fb-row.file[data-file='{zh['id']}']", "Download")
    rep.check("UTF-8 file name survives download", dl.value.suggested_filename == "訪談-台北.md", dl.value.suggested_filename)
    # the whole project as ZIP from the Download menu
    page.click("#pj-files-browser .fb-crumbs .crumb >> nth=0")
    with page.expect_download() as dl:
        page.click("#pj-files-browser .fb-toolbar details.menu:has-text('Download') summary")
        page.click("#pj-files-browser .menu-item:has-text('as ZIP')")
    z = zipfile.ZipFile(io.BytesIO(Path(dl.value.path()).read_bytes()))
    names = set(z.namelist())
    top = "Downloads 下載"
    rep.check("ZIP is named after the project", dl.value.suggested_filename == top + ".zip", dl.value.suggested_filename)
    ok_bytes = all(z.read(f"{top}/{rel}") == data for rel, data in files.items())
    rep.check("ZIP has every file with identical bytes", ok_bytes, sorted(names))
    rep.check("ZIP keeps the empty folder", f"{top}/research/empty-later/" in names)
    rep.check("ZIP passes an integrity test", z.testzip() is None)
    out = tmp / "unzipped"
    if shutil.which("unzip"):
        r = subprocess.run(["unzip", "-q", "-o", dl.value.path(), "-d", str(out)], capture_output=True)
        rep.check("unzip (Info-ZIP) extracts it with UTF-8 names", r.returncode == 0 and (out / top / "research/interviews/訪談-台北.md").exists(), r.stderr[:200])
    # one folder as ZIP
    page.click("#pj-files-browser .fb-row.folder:has-text('research') .fb-name")
    with page.expect_download() as dl:
        row_action(page, "#pj-files-browser .fb-row.folder[data-folder='research/data']", "Download as ZIP")
    z = zipfile.ZipFile(io.BytesIO(Path(dl.value.path()).read_bytes()))
    rep.check("folder ZIP contains only that folder", sorted(z.namelist()) == ["data/", "data/blob.bin", "data/prices.csv"], z.namelist())
    browser.close()


def _due(stack: Stack, tid: str) -> None:
    stack.sql("UPDATE scheduled_tasks SET next_run_at = now() - interval '1 second' WHERE id=%s", (tid,))


def _wait_task(api: Api, tid: str, n: int, until=("done", "error", "waiting_approval"), timeout: float = 25) -> list[dict[str, Any]]:
    end = time.time() + timeout
    while time.time() < end:
        runs = api("GET", f"/api/tasks/{tid}/runs")
        if len(runs) >= n and runs[0]["status"] in until:
            return runs
        time.sleep(0.2)
    raise TimeoutError(tid)


def scenario_c(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Scheduled tasks run unattended: full access (default, auto-approved and shown), Off stays off,
    per-task deny and wait-for-approval (approved in the UI)."""
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    api("PATCH", "/api/settings", json={"default_chat_model": "env1::mock-chat"})
    proj = api("POST", "/api/projects", json={"name": "Night shift"})
    rep.check("new projects default to full access", proj["unattended_approval"] == "allow")
    # create the task in the UI
    page.click("#open-settings")
    page.click("#settings-tabs button[data-tab=tasks]")
    page.fill("#tk-name", "Nightly digest")
    page.fill("#tk-prompt", "Write tonight's digest into digests/.")
    page.select_option("#tk-project", proj["id"])
    page.select_option("#tk-type", "interval")
    page.fill("#tk-minutes", "60")
    page.click("#task-form button[type=submit]")
    page.wait_for_selector("#task-list .task-card:has-text('Nightly digest')")
    tk = next(t for t in api("GET", "/api/tasks") if t["name"] == "Nightly digest")
    rep.check("task defaults to the project's policy", tk["approval_policy"] == "inherit")
    rep.check("task card says full access", page.locator("#task-list .task-card:has-text('Full access')").count() == 1)
    page.click("#settings-close")
    # 1) due -> runs by itself with full access: an Ask tool (run_python) is auto-approved and shown
    api.push({"tool_calls": [{"id": "c1", "name": "run_python", "arguments": {"code": "print(6*7)"}},
                             {"id": "c2", "name": "file_write", "arguments": {"name": "digests/2026-03-01.md", "content": "# Digest\n42\n"}}]},
             {"text": "Digest written."})
    _due(stack, tk["id"])
    runs = _wait_task(api, tk["id"], 1)
    rep.check("due task ran unattended by the scheduler", runs[0]["status"] == "done" and runs[0]["trigger"] == "schedule", runs[0])
    tk = next(t for t in api("GET", "/api/tasks") if t["id"] == tk["id"])
    conv = api("GET", f"/api/conversations/{tk['conversation_id']}")
    aps = {a["tool_name"]: a["status"] for a in conv["approvals"]}
    rep.check("Ask tool auto-approved and recorded", aps.get("run_python") == "auto_approved", aps)
    out = next(json.loads(m["content"]) for m in conv["messages"] if m["role"] == "tool" and m["name"] == "run_python")
    rep.check("auto-approved tool actually ran", "42" in out.get("stdout", ""), out)
    page.reload()
    page.wait_for_selector("#new-chat")
    open_task_chat(page, "Night shift")
    page.wait_for_selector(".tool-card .badge.auto-approved")
    rep.check("task chat marks the call auto-approved (unattended)",
              page.locator(".tool-card:has-text('run_python') .badge.auto-approved").count() == 1)
    rep.check("safe call (create file) is not marked", page.locator(".tool-card:has-text('file_write') .badge").count() == 0)
    # 2) a tool set to Off stays off even with full access
    api("PATCH", f"/api/projects/{proj['id']}", json={"tool_permissions": {"tools": {"run_python": "off"}}})
    api.push({"tool_calls": [{"id": "c3", "name": "run_python", "arguments": {"code": "print(1)"}}]}, {"text": "Could not run python."})
    _due(stack, tk["id"])
    _wait_task(api, tk["id"], 2)
    conv = api("GET", f"/api/conversations/{tk['conversation_id']}")
    last_tool = [json.loads(m["content"]) for m in conv["messages"] if m["role"] == "tool"][-1]
    rep.check("Off tool is refused in full access", last_tool.get("error") == "tool_disabled", last_tool)
    api("PATCH", f"/api/projects/{proj['id']}", json={"tool_permissions": {}})
    # 3) per-task override: deny (set in the UI)
    page.click("#open-settings")
    page.click("#settings-tabs button[data-tab=tasks]")
    page.click("#task-list .task-card:has-text('Nightly digest') button:has-text('Edit')")
    page.select_option("#tk-policy", "deny")
    page.click("#task-form button[type=submit]")
    page.wait_for_selector("#task-list .task-card:has-text('Denies approvals')")
    page.click("#settings-close")
    api.push({"tool_calls": [{"id": "c4", "name": "run_python", "arguments": {"code": "print(2)"}}]}, {"text": "Denied, skipping."})
    _due(stack, tk["id"])
    _wait_task(api, tk["id"], 3)
    conv = api("GET", f"/api/conversations/{tk['conversation_id']}")
    rep.check("task override deny auto-denies", conv["approvals"][-1]["status"] == "auto_denied", conv["approvals"][-1]["status"])
    # 4) wait for approval, then approve in the UI
    api("PATCH", f"/api/tasks/{tk['id']}", json={"approval_policy": "wait"})
    api.push({"tool_calls": [{"id": "c5", "name": "run_python", "arguments": {"code": "print(3)"}}]}, {"text": "Ran after approval."})
    _due(stack, tk["id"])
    runs = _wait_task(api, tk["id"], 4, until=("waiting_approval",))
    rep.check("wait policy pauses the run", runs[0]["status"] == "waiting_approval")
    page.reload()
    page.wait_for_selector("#new-chat")
    open_task_chat(page, "Night shift")
    page.wait_for_selector(".approval.pending", timeout=10000)
    page.click(".approval.pending button.primary")
    runs = _wait_task(api, tk["id"], 4, until=("done",))
    rep.check("approved waiting run finishes", runs[0]["status"] == "done")
    browser.close()


def scenario_d(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Switch theme and language mid-session, with a chat open and the file browser showing."""
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    api("PATCH", "/api/settings", json={"default_chat_model": "env1::mock-chat"})
    proj = api("POST", "/api/projects", json={"name": "Theme test"})
    api("POST", "/api/folders", json={"scope": proj["id"], "path": "docs/2026"})
    api.push({"text": "```python\nprint('hi')\n```\nDone."})
    send_ui(page, "hello")
    page.wait_for_selector(".msg.assistant:has-text('Done.')")
    themes = []
    for _ in range(3):
        page.click("#theme-btn")
        themes.append(page.evaluate("() => document.documentElement.getAttribute('data-theme') || 'light'"))
    rep.check("theme button cycles light/dark", "dark" in themes and "light" in themes, themes)
    for _ in range(3):  # cycle to "dark" (system -> light -> dark)
        if page.evaluate("() => localStorage.getItem('lanternkeep.theme')") == "dark":
            break
        page.click("#theme-btn")
    bg = page.evaluate("() => getComputedStyle(document.body).backgroundColor")
    rep.check("dark theme applies", bg in ("rgb(20, 22, 27)",), bg)
    page.select_option("#lang-select", "zh-TW")
    page.wait_for_function("() => document.documentElement.lang === 'zh-TW'")
    rep.check("language switch re-renders the chat", page.locator("#send-btn").inner_text() == "送出", page.locator("#send-btn").inner_text())
    rep.check("copy button translated", page.locator(".copy-code").first.inner_text() == "複製")
    open_project_files(page, "Theme test")
    rep.check("file browser in zh-TW", page.locator("#pj-files-browser .fb-toolbar button:has-text('新增資料夾')").count() == 1)
    page.click("#project-form button[value=cancel]")
    page.select_option("#lang-select", "en")
    page.wait_for_function("() => document.documentElement.lang === 'en'")
    rep.check("back to English without reload", page.locator("#send-btn").inner_text() == "Send")
    page.reload()
    page.wait_for_selector("#new-chat")
    rep.check("theme survives a reload", page.evaluate("() => document.documentElement.getAttribute('data-theme')") == "dark")
    browser.close()


def scenario_e(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path, pg: str = "", s3: S3 | None = None) -> None:
    """Backup from the UI, restore into a fresh database from the UI: folders, permissions, tasks."""
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    proj = api("POST", "/api/projects", json={"name": "Backed up", "unattended_approval": "wait",
                                              "tool_permissions": {"tools": {"run_python": "off", "http_request": "allow"}}})
    api("POST", "/api/files", files={"file": ("plan.md", b"# plan")}, data={"project_id": proj["id"], "folder": "docs/2026"})
    api("POST", "/api/folders", json={"scope": proj["id"], "path": "empty/one"})
    api("POST", "/api/files", files={"file": ("global.txt", b"global")}, data={"folder": "shared"})
    tk = api("POST", "/api/tasks", json={"name": "Weekly", "prompt": "p", "project_id": proj["id"], "approval_policy": "deny",
                                          "schedule": {"type": "cron", "expr": "0 9 * * 1"}, "timezone": "Asia/Taipei"})
    api("PATCH", "/api/settings", json={"tool_permissions": {"tools": {"web_fetch": "ask"}}})
    wait_ready(api, proj["id"])
    page.click("#open-settings")
    page.click("#settings-tabs button[data-tab=backup]")
    with page.expect_download() as dl:
        page.click("#backup-export")
    backup = Path(dl.value.path()).read_bytes()
    data = json.loads(backup)
    rep.check("backup is v4 with folders", data["version"] == 4 and any(d["path"] == "empty/one" for d in data["folders"]))
    browser.close()
    # restore into a fresh database (same object storage)
    fresh = Stack(stack.pg, stack.s3, stack.db + "_restore")
    fresh.start()
    try:
        browser = launch(pw)
        page = new_page(browser, rep, fresh)
        bk = tmp / "backup.json"
        bk.write_bytes(backup)
        page.click("#open-settings")
        page.click("#settings-tabs button[data-tab=backup]")
        page.set_input_files("#import-input", str(bk))
        page.click("#import-form button[type=submit]")
        page.wait_for_selector("#import-status:has-text('Import finished')", timeout=15000)
        api2 = Api(fresh)
        p2 = next(p for p in api2("GET", "/api/projects") if p["name"] == "Backed up")
        rep.check("project permissions restored", p2["tool_permissions"]["tools"] == {"run_python": "off", "http_request": "allow"}
                  and p2["unattended_approval"] == "wait", p2)
        t2 = tree_of(api2, p2["id"])
        rep.check("folders restored (incl. empty)", {"docs", "docs/2026", "empty", "empty/one"} <= set(t2["folders"]), t2["folders"])
        f2 = next(f for f in t2["files"] if f["filename"] == "plan.md")
        rep.check("file restored in its folder and downloadable", f2["path"] == "docs/2026"
                  and api2("GET", f"/api/files/{f2['id']}/content").content == b"# plan")
        g2 = tree_of(api2, "global")
        rep.check("global folder restored", any(f["path"] == "shared" for f in g2["files"]))
        tasks = api2("GET", "/api/tasks")
        rep.check("task restored with its policy and schedule", any(t["id"] == tk["id"] and t["approval_policy"] == "deny"
                                                                   and t["schedule"] == {"type": "cron", "expr": "0 9 * * 1"} for t in tasks), tasks)
        s = api2("GET", "/api/settings")
        rep.check("global tool permissions restored", (s.get("tool_permissions") or {}).get("tools", {}).get("web_fetch") == "ask")
        browser.close()
    finally:
        fresh.stop()
        fresh.drop()


def scenario_f(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Restart the server: schedules, pending approvals, files and folders survive; a task that
    came due while it was down runs after the restart."""
    api("PATCH", "/api/settings", json={"default_chat_model": "env1::mock-chat"})
    proj = api("POST", "/api/projects", json={"name": "Survivor"})
    api("POST", "/api/files", files={"file": ("keep.md", b"keep me")}, data={"project_id": proj["id"], "folder": "a/b"})
    tk = api("POST", "/api/tasks", json={"name": "Hourly", "prompt": "check", "project_id": proj["id"],
                                          "schedule": {"type": "interval", "minutes": 60}})
    cid = api("POST", "/api/conversations", json={"project_id": proj["id"]})["id"]
    api.push({"tool_calls": [{"id": "r1", "name": "file_delete", "arguments": {"file": "a/b/keep.md"}}]}, {"text": "deleted after restart"})
    api("POST", f"/api/conversations/{cid}/messages", json={"content": "delete keep.md"})
    conv = api.wait_gen(cid)
    rep.check("approval pending before restart", conv["generation"]["status"] == "waiting_approval")
    before = next(t for t in api("GET", "/api/tasks") if t["id"] == tk["id"])["next_run_at"]
    stack.stop()
    stack.sql("UPDATE scheduled_tasks SET next_run_at = now() - interval '5 minutes' WHERE id=%s", (tk["id"],))
    stack.start(keep_db=True)
    api2 = Api(stack)
    runs = _wait_task(api2, tk["id"], 1)
    rep.check("task due during downtime runs after restart", runs[0]["status"] == "done", runs[0])
    t = next(t for t in api2("GET", "/api/tasks") if t["id"] == tk["id"])
    import datetime as dt

    nxt = dt.datetime.fromisoformat(t["next_run_at"]) if t["next_run_at"] else None
    rep.check("schedule moved forward after the missed slot", t["enabled"] and nxt and nxt > dt.datetime.now(dt.timezone.utc), t)
    conv = api2("GET", f"/api/conversations/{cid}")
    pend = [a for a in conv["approvals"] if a["status"] == "pending"]
    rep.check("pending approval survives restart", len(pend) == 1 and conv["generation"]["status"] == "waiting_approval")
    f = next(f for f in tree_of(api2, proj["id"])["files"] if f["filename"] == "keep.md")
    rep.check("files and folders survive restart", f["path"] == "a/b" and api2("GET", f"/api/files/{f['id']}/content").content == b"keep me")
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    api2.push({"text": "deleted after restart"})
    page.click(f".project-item:has-text('Survivor') .project-toggle") if page.locator(".conv-item .conv-title").count() < 2 else None
    page.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", cid)
    page.reload()
    page.wait_for_selector(".approval.pending")
    page.click(".approval.pending button.primary")
    try:
        page.wait_for_selector(".msg.assistant:has-text('deleted after restart')", timeout=8000)
    except Exception:
        c2 = api2("GET", f"/api/conversations/{cid}")
        print("DEBUG", json.dumps({"gen": c2["generation"], "msgs": [(m["role"], m["status"], m["content"][:80]) for m in c2["messages"]],
                                   "aps": [a["status"] for a in c2["approvals"]]}, default=str))
        print("UI", page.locator("#messages").inner_text()[:1500])
        raise
    rep.check("approving after restart resumes and runs the tool", not any(x["filename"] == "keep.md" for x in tree_of(api2, proj["id"])["files"]))
    browser.close()


def scenario_g(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Memory: run devtools/rss_smoke.py (a fresh server process) and read its peak RSS."""
    r = subprocess.run([sys.executable, str(ROOT / "devtools" / "rss_smoke.py"), stack.pg.rsplit("/", 1)[0] + "/" + stack.db],
                       cwd=ROOT, capture_output=True, text=True, timeout=110)
    out = r.stdout + r.stderr
    (rep.out / "rss_smoke.txt").write_text(out)
    peaks = [int(line.split()[1]) for line in out.splitlines() if line.strip().startswith("VmHWM")]
    rep.check("rss_smoke completed", r.returncode == 0 and peaks, out[-800:])
    if peaks:
        rep.check("peak RSS under 300 MB (panel has ~512 MB)", max(peaks) < 300 * 1024, f"{max(peaks) // 1024} MB")


def scenario_mobile(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """Phone-sized viewport: nothing overflows sideways; sidebar, chat, settings and files are usable."""
    browser = launch(pw)
    page = new_page(browser, rep, stack, viewport=(390, 844))
    api("PATCH", "/api/settings", json={"default_chat_model": "env1::mock-chat"})
    proj = api("POST", "/api/projects", json={"name": "Phone"})
    api("POST", "/api/files", files={"file": ("a-rather-long-file-name-for-a-phone-screen.md", b"x")}, data={"project_id": proj["id"], "folder": "notes/2026"})
    api.push({"text": "| a | b |\n|---|---|\n| 1 | 2 |\n\n```\n" + "x" * 300 + "\n```"})
    send_ui(page, "hello from a phone")
    page.wait_for_selector(".msg.assistant table")

    def overflow() -> int:
        return page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    rep.check("chat has no sideways overflow", overflow() <= 0, overflow())
    page.screenshot(path=str(rep.out / "mobile-chat.png"))
    page.click("#sidebar-open")
    page.wait_for_timeout(300)
    rep.check("sidebar opens as a drawer", page.locator("#sidebar.open").count() == 1)
    project_button(page, "Phone", "settings")
    page.wait_for_selector("#project-dialog[open] #pj-files-browser .fb-toolbar")
    rep.check("project dialog fits the screen", overflow() <= 0, overflow())
    page.click("#pj-files-browser .fb-row.folder:has-text('notes') .fb-name")
    page.click("#pj-files-browser .fb-row.folder:has-text('2026') .fb-name")
    rep.check("file actions visible without hover", page.locator("#pj-files-browser .fb-row.file button[aria-label='Download']").is_visible())
    page.screenshot(path=str(rep.out / "mobile-files.png"))
    page.click("#project-form button[value=cancel]")
    page.click("#open-settings", force=True)
    page.wait_for_selector("#settings-dialog[open]")
    rep.check("settings fit the screen", overflow() <= 0, overflow())
    page.screenshot(path=str(rep.out / "mobile-settings.png"))
    browser.close()


def scenario_long(pw: Any, stack: Stack, api: Api, rep: Report, tmp: Path) -> None:
    """A 600-message conversation: time to render, scroll to the top loads earlier messages."""
    cid = api("POST", "/api/conversations", json={"title": "Long one"})["id"]
    rows = []
    for i in range(300):
        rows.append((cid, "user", f"Question {i}: how about item {i}?"))
        rows.append((cid, "assistant", f"## Answer {i}\n\nHere is **item {i}** with a list:\n\n- one\n- two\n\n```js\nconsole.log({i})\n```\n"))
    with psycopg.connect(stack.db_url, autocommit=True) as c:
        with c.cursor() as cur:
            cur.executemany("INSERT INTO messages (conversation_id, role, content) VALUES (%s,%s,%s)", rows)
    browser = launch(pw)
    page = new_page(browser, rep, stack)
    page.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", cid)
    t0 = time.time()
    page.reload()
    page.wait_for_selector(".msg.assistant:has-text('Answer 299')")
    load_ms = (time.time() - t0) * 1000
    n = page.locator("#messages > .msg").count()
    rep.check("long chat opens fast (< 2.5 s incl. login cookie reload)", load_ms < 2500, f"{load_ms:.0f} ms")
    rep.check("only a window of messages is rendered", n <= 130, n)
    rep.metrics = {"long_open_ms": round(load_ms), "rendered_nodes": n}  # type: ignore[attr-defined]
    t1 = time.time()
    for _ in range(6):
        page.evaluate("() => { document.getElementById('messages').scrollTop = 0; }")
        page.wait_for_timeout(250)
    rep.check("scrolling up loads earlier messages", page.locator(".msg.user:has-text('Question 0:')").count() == 1,
              page.locator("#messages > .msg").count())
    rep.check("scroll-loading 600 messages stays quick", (time.time() - t1) < 4, f"{(time.time() - t1):.1f} s")
    browser.close()


SCENARIOS = {"a": scenario_a, "b": scenario_b, "c": scenario_c, "d": scenario_d, "e": scenario_e, "f": scenario_f,
             "g": scenario_g, "mobile": scenario_mobile, "long": scenario_long}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pg", default="postgresql://postgres@127.0.0.1:54329/postgres")
    ap.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    ap.add_argument("--out", default=str(ROOT.parent / "e2e"))
    a = ap.parse_args()
    out = Path(a.out)
    rep = Report(a.scenario, out)
    s3 = S3()
    stack = Stack(a.pg, s3, f"lk_e2e_{a.scenario}")
    tmp = Path(tempfile.mkdtemp(prefix="lk-e2e-"))
    err = None
    try:
        stack.start()
        api = Api(stack)
        with sync_playwright() as pw:
            SCENARIOS[a.scenario](pw, stack, api, rep, tmp)
    except Exception:
        err = traceback.format_exc()
        print(err, flush=True)
    finally:
        stack.stop()
        try:
            stack.drop()
        except Exception:
            pass
        s3.stop()
        shutil.rmtree(tmp, ignore_errors=True)
    ok = rep.save(err)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
