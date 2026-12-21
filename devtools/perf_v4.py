"""Dev-only performance probe: page load, send-to-first-token server overhead, and a long chat,
measured with Playwright against devtools/demo_stack.py of a given source tree (--root), so an
older checkout can be measured the same way for before/after numbers.

Usage: python devtools/perf_v4.py --root PATH --out result.json [--pg URL]
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

import httpx
import psycopg

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
for _k in [k for k in os.environ if k.lower().endswith("_proxy")]:
    del os.environ[_k]
from devtools.e2e_acceptance import PASSWORD, free_port_block, launch  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--pg", default="postgresql://postgres@127.0.0.1:54329/postgres")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    port = free_port_block(4)
    base = f"http://127.0.0.1:{port}"
    db = "lk_perf_" + root.name.replace("-", "_")[:20]
    proc = subprocess.Popen([sys.executable, str(root / "devtools" / "demo_stack.py"), "--pg", a.pg, "--port", str(port), "--db", db],
                            cwd=root, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    res: dict = {"root": str(root)}
    try:
        for _ in range(300):
            try:
                if httpx.get(base + "/healthz", timeout=1).json()["db"] == "ok":
                    break
            except Exception:
                pass
            time.sleep(0.1)
        c = httpx.Client(base_url=base, headers={"Origin": base}, timeout=30)
        c.post("/api/login", json={"password": PASSWORD})
        c.patch("/api/settings", json={"default_chat_model": "env1::mock-chat"})
        # ---- send -> first token, server overhead (mock model answers instantly)
        cid = c.post("/api/conversations", json={}).json()["id"]
        lat = []
        for i in range(25):
            httpx.post(f"http://127.0.0.1:{port + 1}/control/push", json=[{"text": "ok", "chunk": 2}])
            t0 = time.perf_counter()
            gid = c.post(f"/api/conversations/{cid}/messages", json={"content": f"ping {i}"}).json()["generation_id"]
            with c.stream("GET", f"/api/generations/{gid}/events") as r:
                for line in r.iter_lines():
                    if line.startswith("event: delta"):
                        lat.append((time.perf_counter() - t0) * 1000)
                        break
            for _ in range(100):
                if c.get(f"/api/conversations/{cid}").json()["generation"]["status"] != "running":
                    break
                time.sleep(0.02)
        lat = lat[3:]  # warm-up
        res["send_to_first_token_ms"] = {"median": round(statistics.median(lat), 1), "p90": round(sorted(lat)[int(len(lat) * .9)], 1)}
        # ---- long chat
        lid = c.post("/api/conversations", json={"title": "Long"}).json()["id"]
        rows = []
        for i in range(300):
            rows.append((lid, "user", f"Question {i}"))
            rows.append((lid, "assistant", f"## Answer {i}\n\n- one\n- two\n\n```js\nconsole.log({i})\n```\n"))
        with psycopg.connect(a.pg.rsplit("/", 1)[0] + "/" + db, autocommit=True) as pc:
            with pc.cursor() as cur:
                cur.executemany("INSERT INTO messages (conversation_id, role, content) VALUES (%s,%s,%s)", rows)
        with sync_playwright() as pw:
            b = launch(pw)
            ctx = b.new_context(viewport={"width": 1360, "height": 900})
            page = ctx.new_page()
            sizes: dict[str, int] = {}
            page.on("response", lambda r: sizes.__setitem__(r.url.split("?")[0].rsplit("/", 1)[-1],
                                                            int(r.headers.get("content-length") or 0)) if "/static/" in r.url else None)
            page.goto(base + "/login")
            page.fill("#password", PASSWORD)
            page.click("#login-form button[type=submit]")
            page.wait_for_url(base + "/")
            page.wait_for_selector("#new-chat")
            # cold load of the app page (new context = empty cache)
            ctx2 = b.new_context(viewport={"width": 1360, "height": 900}, storage_state=ctx.storage_state())
            p2 = ctx2.new_page()
            cdp = ctx2.new_cdp_session(p2)
            cdp.send("Network.enable")
            transferred = {"bytes": 0}
            cdp.on("Network.loadingFinished", lambda e: transferred.__setitem__("bytes", transferred["bytes"] + int(e.get("encodedDataLength", 0))))
            p2.goto(base + "/")
            p2.wait_for_selector("#new-chat")
            p2.wait_for_timeout(300)
            nav = p2.evaluate("""() => { const n = performance.getEntriesByType('navigation')[0];
                const fcp = performance.getEntriesByName('first-contentful-paint')[0];
                return {dcl: n.domContentLoadedEventEnd, load: n.loadEventEnd, fcp: fcp ? fcp.startTime : null}; }""")
            res["cold_load"] = {"dom_content_loaded_ms": round(nav["dcl"]), "load_ms": round(nav["load"]),
                                "first_contentful_paint_ms": round(nav["fcp"]) if nav["fcp"] else None,
                                "bytes_transferred": transferred["bytes"]}
            transferred["bytes"] = 0
            p2.reload()
            p2.wait_for_selector("#new-chat")
            p2.wait_for_timeout(300)
            res["warm_reload_bytes_transferred"] = transferred["bytes"]
            res["static_uncompressed_sizes"] = {k: len((Path(root) / "static" / k).read_bytes()) for k in ("app.js", "style.css", "md.js", "i18n.js", "index.html")}
            # long chat open
            p2.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", lid)
            t0 = time.perf_counter()
            p2.reload()
            p2.wait_for_selector(".msg.assistant:has-text('Answer 299')")
            res["long_chat_600_open_ms"] = round((time.perf_counter() - t0) * 1000)
            res["long_chat_dom_messages"] = p2.locator("#messages > .msg").count()
            t0 = time.perf_counter()
            p2.evaluate("() => new Promise(r => { const m = document.getElementById('messages'); let n = 0; function step() { m.scrollTop = m.scrollHeight * (1 - n / 30); if (++n <= 30) requestAnimationFrame(step); else r(); } step(); })")
            res["long_chat_scroll_30_frames_ms"] = round((time.perf_counter() - t0) * 1000)
            b.close()
    finally:
        proc.terminate()
        proc.wait(10)
        with psycopg.connect(a.pg, autocommit=True) as pc:
            pc.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
    Path(a.out).write_text(json.dumps(res, indent=2))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
