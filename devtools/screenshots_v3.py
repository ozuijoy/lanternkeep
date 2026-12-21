"""Dev-only: seed a fresh demo stack with v3 data (file tools, approvals, permissions, scheduled tasks)
and capture screenshots in light and dark themes with Playwright (headless Chromium).

Usage: python devtools/screenshots_v3.py --base http://127.0.0.1:8090 --lang <locale code> --out DIR
Run it against a freshly started devtools/demo_stack.py (one language per fresh stack).
Files are written as <lang>-<NN-name>-<light|dark>.png. Playwright is NOT an app dependency.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

C = {
    "en": {
        "project": "Zephyr launch", "instr": "Answer as the launch analyst. Keep answers short.",
        "q": "Draft the launch plan and keep a task list.",
        "todos": [["Collect requirements", "done"], ["Draft launch-plan.md", "done"], ["Update the plan with the new date", "in_progress"], ["Share with the team", "pending"]],
        "plan_v1": "# Launch plan\n\n- Date: 3 March\n- Owner: Mia\n", "plan_v2": "# Launch plan\n\n- Date: 10 March (moved)\n- Owner: Mia\n- Venue: Taipei 101\n",
        "intro": "I created **launch-plan.md**. The date changed, so I need to overwrite it:",
        "md_q": "Summarize the plan.", "md_a": "## Summary\n\n| Item | Value |\n|---|---|\n| Date | 10 March |\n| Owner | Mia |\n\n```python\nprint('launch')\n```\n",
        "task1": "Daily news digest", "task1_p": "Summarize today's product news into daily-news.md.",
        "task2": "Hourly uptime check", "task2_p": "Check the status page and post the result to the team webhook.",
        "chat2": "Pricing questions",
        "task2_done": "The webhook call was declined because nobody was there to approve it. Reporting here instead: all services are up.",
    },
    "zh-TW": {
        "project": "Zephyr 新品上市", "instr": "以上市分析師的角度回答，內容簡短。",
        "q": "幫我草擬上市計畫，並維護一份待辦清單。",
        "todos": [["整理需求", "done"], ["草擬 launch-plan.md", "done"], ["依新日期更新計畫", "in_progress"], ["分享給團隊", "pending"]],
        "plan_v1": "# 上市計畫\n\n- 日期：3 月 3 日\n- 負責人：Mia\n", "plan_v2": "# 上市計畫\n\n- 日期：3 月 10 日（延後）\n- 負責人：Mia\n- 地點：台北 101\n",
        "intro": "我已建立 **launch-plan.md**。日期有變動，所以需要覆寫這個檔案：",
        "md_q": "幫我摘要這份計畫。", "md_a": "## 摘要\n\n| 項目 | 內容 |\n|---|---|\n| 日期 | 3 月 10 日 |\n| 負責人 | Mia |\n\n```python\nprint('launch')\n```\n",
        "task1": "每日新聞摘要", "task1_p": "把今天的產品新聞整理成 daily-news.md。",
        "task2": "每小時服務檢查", "task2_p": "檢查狀態頁面，並把結果送到團隊的 webhook。",
        "chat2": "定價問題",
        "task2_done": "無人可以核准，所以 webhook 呼叫已被拒絕。改在這裡回報：所有服務運作正常。",
    },
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--out", required=True)
    ap.add_argument("--password", default="demo-password")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    port = int(a.base.rsplit(":", 1)[1])
    llm_base = f"http://127.0.0.1:{port + 1}"
    mcp_url = f"http://127.0.0.1:{port + 2}/mcp"
    T = C[a.lang]
    L = a.lang
    H = {"Origin": a.base}

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        seed_ctx = browser.new_context()
        req = seed_ctx.request

        def api(method, path, data=None):
            r = req.fetch(a.base + path, method=method, headers=H, data=data)
            assert r.ok, (path, r.status, r.text())
            return r.json()

        def push(steps):
            assert req.post(llm_base + "/control/push", data=json.dumps(steps), headers={"Content-Type": "application/json"}).ok

        def wait_conv(cid, until=("done", "waiting_approval", "error", "stopped")):
            for _ in range(200):
                g = api("GET", f"/api/conversations/{cid}")["generation"]
                if g and g["status"] in until:
                    return
                time.sleep(0.1)

        assert req.post(a.base + "/api/login", data={"password": a.password}, headers=H).ok
        api("PATCH", "/api/settings", {"default_chat_model": "env1::mock-chat", "ui_locale": L})
        srv = api("POST", "/api/mcp", {"name": "demo", "url": mcp_url})
        api("PATCH", "/api/settings", {"tool_permissions": {"tools": {"web_fetch": "ask"}, "mcp_servers": {srv["id"]: "ask"}}})
        proj = api("POST", "/api/projects", {
            "name": T["project"], "instructions": T["instr"], "unattended_approval": "deny",
            "tool_permissions": {"tools": {"run_python": "allow", "file_delete": "off", "http_request": "ask"},
                                 "mcp_tools": {srv["id"]: {"echo": "allow"}}}})
        # chat with a task list and a pending overwrite approval
        c = api("POST", "/api/conversations", {"project_id": proj["id"]})
        push([
            {"tool_calls": [{"id": "c_t1", "name": "todo_write", "arguments": {"items": [{"content": x, "status": s} for x, s in T["todos"]]}}]},
            {"tool_calls": [{"id": "c_f1", "name": "file_write", "arguments": {"name": "launch-plan.md", "content": T["plan_v1"]}}]},
            {"text": T["intro"], "tool_calls": [{"id": "c_f2", "name": "file_write", "arguments": {"name": "launch-plan.md", "content": T["plan_v2"], "mode": "overwrite"}}]},
        ])
        api("POST", f"/api/conversations/{c['id']}/messages", {"content": T["q"]})
        wait_conv(c["id"])
        c2 = api("POST", "/api/conversations", {"title": T["chat2"], "project_id": proj["id"]})
        push([{"text": T["md_a"], "chunk": 40}])
        api("POST", f"/api/conversations/{c2['id']}/messages", {"content": T["md_q"]})
        wait_conv(c2["id"])
        # scheduled tasks: one daily, one that ran unattended and had a call auto-denied
        api("POST", "/api/tasks", {"name": T["task1"], "prompt": T["task1_p"], "project_id": proj["id"],
                                   "schedule": {"type": "daily", "time": "08:30"}, "timezone": "Asia/Taipei"})
        t2 = api("POST", "/api/tasks", {"name": T["task2"], "prompt": T["task2_p"], "project_id": proj["id"],
                                        "schedule": {"type": "cron", "expr": "0 * * * 1-5"}, "timezone": "Asia/Taipei"})
        push([{"tool_calls": [{"id": "c_h1", "name": "http_request", "arguments": {"method": "POST", "url": "https://hooks.example.com/team", "json": {"status": "ok"}}}]},
              {"text": T["task2_done"]}])
        api("POST", f"/api/tasks/{t2['id']}/run")
        time.sleep(1.5)
        seed_ctx.close()

        for theme in ("light", "dark"):
            ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="en-US")
            ctx.add_init_script(f"try {{ localStorage.setItem('lanternkeep.theme', '{theme}'); }} catch (e) {{}}")
            page = ctx.new_page()
            errors: list[str] = []
            page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
            page.on("pageerror", lambda e: errors.append(str(e)))

            def shot(name: str) -> None:
                page.wait_for_timeout(350)
                page.evaluate("() => { const t = document.getElementById('toast'); if (t) t.className = 'toast hidden'; }")
                path = out / f"{L}-{name}-{theme}.png"
                page.screenshot(path=str(path))
                print("saved", path, flush=True)

            page.goto(a.base + "/login")
            page.wait_for_selector("#lang-select option", state="attached")
            page.select_option("#lang-select", L)
            page.wait_for_function("code => document.documentElement.lang === code", arg=L)
            shot("01-login")
            page.fill("#password", a.password)
            page.click("#login-form button[type=submit]")
            page.wait_for_url(a.base + "/")
            page.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", c["id"])
            page.reload()
            page.wait_for_selector(".approval.pending")
            page.click("#todo-bar summary")
            page.evaluate("() => { const m = document.getElementById('messages'); m.scrollTop = m.scrollHeight; }")
            shot("02-chat-file-approval")
            page.click(f".conv-item:has-text('{T['chat2']}') .conv-title")
            page.wait_for_selector(".msg.assistant .md table")
            shot("03-chat-markdown")
            # project settings: permissions
            page.click(".project-item .project-head button[aria-label]:last-child")
            page.wait_for_selector("#project-dialog[open] #pj-perm-box .perm-row", state="attached")
            page.click("#pj-perm-details summary")
            page.evaluate("() => { const f = document.querySelector('#pj-perm-details'); f.scrollIntoView({block: 'start'}); }")
            shot("04-project-permissions")
            page.evaluate("() => { const r = [...document.querySelectorAll('#pj-perm-box .perm-group')].pop(); r.scrollIntoView({block: 'start'}); }")
            shot("05-project-permissions-mcp")
            page.click("#project-form button[value=cancel]")
            page.click("#open-settings")
            page.click("#settings-tabs button[data-tab=tools]")
            page.wait_for_selector("#perm-global .perm-row")
            shot("06-settings-tools")
            page.evaluate("() => { const g = [...document.querySelectorAll('#perm-global .perm-group')][1]; g.scrollIntoView({block: 'start'}); }")
            shot("07-settings-tools-web-code")
            page.click("#settings-tabs button[data-tab=tasks]")
            page.wait_for_selector("#task-list .task-card")
            for d in page.query_selector_all("#task-list details.task-history"):
                d.evaluate("d => { d.open = true; d.dispatchEvent(new Event('toggle')); }")
            page.wait_for_selector("#task-list .run-row")
            shot("08-settings-tasks")
            page.evaluate("() => { document.getElementById('task-form').scrollIntoView({block: 'start'}); }")
            page.select_option("#tk-type", "cron")
            shot("09-settings-task-form")
            page.click("#settings-tabs button[data-tab=general]")
            page.wait_for_selector("#s-theme")
            shot("10-settings-general-theme")
            page.click("#settings-close")
            # the unattended task's chat (auto-denied approval)
            page.click(".conv-item:has(.task-mark) .conv-title")
            page.wait_for_selector(".approval.auto_denied")
            shot("11-task-chat-auto-denied")
            if errors:
                print("CONSOLE ERRORS:", theme, errors, flush=True)
            ctx.close()
        browser.close()


if __name__ == "__main__":
    main()
