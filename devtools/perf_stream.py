"""Dev-only: measure front-end cost of a long streamed reply against a running demo stack.

Usage: python devtools/perf_stream.py --base http://127.0.0.1:8090 [--old-js path/to/old/app.js] [--chars 12000]
Streams a long Markdown reply from the mock LLM in small chunks and reports, from Chrome's
Performance metrics: script / layout / style time, layout count, and how often (and over how many
characters) the Markdown renderer ran. With --old-js the page is served that app.js instead, for a
before/after comparison on the same server. Playwright is NOT an app dependency.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

WRAP = """
(() => {
  const st = { calls: 0, chars: 0, ms: 0 };
  window.__mdStats = st;
  let real = null;
  Object.defineProperty(window, 'renderMarkdown', {
    configurable: true,
    get() { return real && function (s) { const t = performance.now(); st.calls++; st.chars += (s || '').length;
      const r = real(s); st.ms += performance.now() - t; return r; }; },
    set(v) { real = v; },
  });
})();
"""


def reply(chars: int) -> str:
    parts, i = [], 0
    while sum(len(p) for p in parts) < chars:
        i += 1
        parts.append(f"## Section {i}\n\nThis is **paragraph {i}** with `inline code` and a [link](https://example.com/{i}). "
                     "Lorem ipsum dolor sit amet, consectetur adipiscing elit, sed do eiusmod tempor.\n\n"
                     f"- item {i}.1\n- item {i}.2\n\n```python\nprint({i})\n```\n\n")
    return "".join(parts)[:chars]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--password", default="demo-password")
    ap.add_argument("--old-js")
    ap.add_argument("--chars", type=int, default=12000)
    ap.add_argument("--chunk", type=int, default=4)
    a = ap.parse_args()
    port = int(a.base.rsplit(":", 1)[1])
    llm = f"http://127.0.0.1:{port + 1}"
    with sync_playwright() as pw:
        b = pw.chromium.launch()
        ctx = b.new_context(viewport={"width": 1280, "height": 860})
        ctx.add_init_script(WRAP)
        if a.old_js:
            body = Path(a.old_js).read_text(encoding="utf-8")
            ctx.route("**/static/app.js", lambda r: r.fulfill(status=200, content_type="text/javascript", body=body))
        page = ctx.new_page()
        page.goto(a.base + "/login")
        page.fill("#password", a.password)
        page.click("#login-form button[type=submit]")
        page.wait_for_url(a.base + "/")
        H = {"Origin": a.base}
        ctx.request.patch(a.base + "/api/settings", headers=H, data={"default_chat_model": "env1::mock-chat"})
        c = ctx.request.post(a.base + "/api/conversations", headers=H, data={"title": "perf"}).json()
        page.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", c["id"])
        page.reload()
        page.wait_for_selector("#composer")
        text = reply(a.chars)
        ctx.request.post(llm + "/control/push", data=json.dumps([{"text": text, "chunk": a.chunk, "delay": 0.002}]),
                         headers={"Content-Type": "application/json"})
        cdp = ctx.new_cdp_session(page)
        cdp.send("Performance.enable")
        before = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
        page.evaluate("() => { window.__mdStats.calls = 0; window.__mdStats.chars = 0; window.__mdStats.ms = 0; }")
        t0 = time.monotonic()
        page.fill("#input", "stream please")
        page.click("#send-btn")
        page.wait_for_function("n => { const b = document.querySelectorAll('.msg.assistant .bubble'); "
                               "return b.length && !document.querySelector('#stop-btn:not(.hidden)') && "
                               "b[b.length-1].textContent.length > n; }", arg=int(a.chars * 0.5), timeout=120000)
        wall = time.monotonic() - t0
        after = {m["name"]: m["value"] for m in cdp.send("Performance.getMetrics")["metrics"]}
        md = page.evaluate("() => window.__mdStats")
        stats = page.evaluate("() => window.__lanternkeepStats || null")
        out = {
            "variant": "old" if a.old_js else "new", "reply_chars": len(text), "chunk": a.chunk,
            "wall_s": round(wall, 2),
            "script_ms": round((after["ScriptDuration"] - before["ScriptDuration"]) * 1000),
            "layout_ms": round((after["LayoutDuration"] - before["LayoutDuration"]) * 1000),
            "style_ms": round((after["RecalcStyleDuration"] - before["RecalcStyleDuration"]) * 1000),
            "layouts": int(after["LayoutCount"] - before["LayoutCount"]),
            "md_calls": md["calls"], "md_chars_parsed": md["chars"], "md_ms": round(md["ms"]),
            "client_stats": stats,
        }
        print(json.dumps(out))
        b.close()


if __name__ == "__main__":
    main()
