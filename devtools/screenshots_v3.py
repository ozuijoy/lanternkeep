"""Dev-only: seed a fresh demo stack with v3/v4 data (file tools, folders, approvals, permissions,
scheduled tasks) and capture screenshots in light and dark themes with Playwright (headless Chromium).

Usage: python devtools/screenshots_v3.py --base http://127.0.0.1:8090 --lang <locale code> --out DIR
Run it against a freshly started devtools/demo_stack.py (one language per fresh stack), or pass
--spawn to start (and stop) one itself.
Files are written as <lang>-<NN-name>-<light|dark>.png. Playwright is NOT an app dependency.
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

for _k in [k for k in os.environ if k.lower().endswith("_proxy")]:  # local demo stack: never via a proxy
    del os.environ[_k]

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
        "org_q": "Write the Q1 report and notes from this week's meetings, and keep them organized.",
        "org_a": "Done. I put the **report** in `reports/2026/` and the meeting notes in `notes/meetings/`, next to the research you uploaded.",
        "report": "# Q1 report\n\nRevenue up 12%.\n", "note1": "# Kickoff\n- scope agreed\n", "note2": "# Review\n- launch moves to 10 March\n",
        "research": {"research/interviews/mia.md": "# Interview: Mia\n", "research/interviews/taipei.md": "# Taipei visit\n",
                     "research/data/prices.csv": "item,price\nlantern,12\n", "research/sources.md": "# Sources\n"},
        "task3": "Weekly file tidy-up", "task3_p": "Move last week's drafts into archive/ and summarize what changed.",
        "task3_done": "Moved 1 draft into archive/2026/. Summary: the launch plan now says 10 March.",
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
        "org_q": "幫我寫第一季報告和本週的會議紀錄，並且整理好檔案。",
        "org_a": "完成了。**報告**放在 `報告/2026/`，會議紀錄放在 `筆記/會議/`，和你上傳的研究資料放在一起。",
        "report": "# 第一季報告\n\n營收成長 12%。\n", "note1": "# 啟動會議\n- 已確認範圍\n", "note2": "# 檢討會議\n- 上市延到 3 月 10 日\n",
        "research": {"研究/訪談/mia.md": "# 訪談：Mia\n", "研究/訪談/台北.md": "# 台北拜訪\n",
                     "研究/資料/價格.csv": "品項,價格\n燈籠,12\n", "研究/來源.md": "# 來源\n"},
        "task3": "每週整理檔案", "task3_p": "把上週的草稿移到 archive/，並摘要有哪些變更。",
        "task3_done": "已把 1 份草稿移到 archive/2026/。摘要：上市計畫的日期改為 3 月 10 日。",
    },
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--out", required=True)
    ap.add_argument("--password", default="demo-password")
    ap.add_argument("--spawn", action="store_true", help="start a fresh devtools/demo_stack.py for this run")
    ap.add_argument("--pg", default="postgresql://postgres@127.0.0.1:54329/postgres")
    a = ap.parse_args()
    proc = None
    if a.spawn:
        import subprocess
        import sys
        import urllib.request

        port = int(a.base.rsplit(":", 1)[1])
        proc = subprocess.Popen([sys.executable, str(Path(__file__).with_name("demo_stack.py")), "--pg", a.pg, "--port", str(port),
                                 "--db", f"lk_shots_{a.lang.replace('-', '_').lower()}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(300):
            try:
                if b'"db":"ok"' in urllib.request.urlopen(a.base + "/healthz", timeout=1).read().replace(b" ", b""):
                    break
            except Exception:
                pass
            time.sleep(0.1)
    try:
        run(a)
    finally:
        if proc:
            proc.terminate()
            proc.wait(10)


def run(a: argparse.Namespace) -> None:
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    port = int(a.base.rsplit(":", 1)[1])
    llm_base = f"http://127.0.0.1:{port + 1}"
    mcp_url = f"http://127.0.0.1:{port + 2}/mcp"
    T = C[a.lang]
    L = a.lang
    H = {"Origin": a.base}

    with sync_playwright() as pw:
        env = dict(os.environ)
        if os.environ.get("LK_BROWSER_LD"):
            env["LD_LIBRARY_PATH"] = os.environ["LK_BROWSER_LD"]
        browser = pw.chromium.launch(env=env)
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
            {"tool_calls": [{"id": "c_f1", "name": "file_write", "arguments": {"name": "plans/launch-plan.md", "content": T["plan_v1"]}}]},
            {"text": T["intro"], "tool_calls": [{"id": "c_f2", "name": "file_write", "arguments": {"name": "plans/launch-plan.md", "content": T["plan_v2"], "mode": "overwrite"}}]},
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
        # v4: uploaded research in folders, an empty folder, and a chat where the agent files its outputs
        for rel, body in T["research"].items():
            folder, fname = rel.rsplit("/", 1)
            r = req.post(a.base + "/api/files", headers=H, multipart={
                "file": {"name": fname, "mimeType": "text/plain", "buffer": body.encode()}, "folder": folder, "project_id": proj["id"]})
            assert r.ok, r.text()
        api("POST", "/api/folders", {"scope": proj["id"], "path": "archive/2026"})
        rep_dir, notes_dir = ("報告/2026", "筆記/會議") if L == "zh-TW" else ("reports/2026", "notes/meetings")
        c3 = api("POST", "/api/conversations", {"project_id": proj["id"], "title": T["org_q"][:24]})
        push([
            {"tool_calls": [{"id": "c_o1", "name": "file_list", "arguments": {}}]},
            {"tool_calls": [{"id": "c_o2", "name": "file_write", "arguments": {"name": rep_dir + "/q1.md", "content": T["report"]}},
                            {"id": "c_o3", "name": "file_write", "arguments": {"name": notes_dir + "/2026-03-01.md", "content": T["note1"]}},
                            {"id": "c_o4", "name": "file_write", "arguments": {"name": notes_dir + "/2026-03-08.md", "content": T["note2"]}}]},
            {"text": T["org_a"], "chunk": 30},
        ])
        api("POST", f"/api/conversations/{c3['id']}/messages", {"content": T["org_q"]})
        wait_conv(c3["id"])
        # a task with full access: its file_move is auto-approved and shown
        t3 = api("POST", "/api/tasks", {"name": T["task3"], "prompt": T["task3_p"], "project_id": proj["id"], "approval_policy": "allow",
                                        "schedule": {"type": "cron", "expr": "0 18 * * 5"}, "timezone": "Asia/Taipei"})
        push([{"tool_calls": [{"id": "c_m1", "name": "file_move", "arguments": {"file": "plans/launch-plan.md", "to": "archive/2026/"}}]},
              {"text": T["task3_done"]}])
        api("POST", f"/api/tasks/{t3['id']}/run")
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
            page.click(f".conv-item:has(.task-mark) .conv-title:has-text('{T['task2']}')")
            page.wait_for_selector(".tool-card .badge.ap-auto_denied")
            page.click(".tool-card:has(.badge.ap-auto_denied) summary")
            shot("11-task-chat-auto-denied")
            # v4: the agent's outputs in folders (tool cards with paths)
            page.click(f".conv-item .conv-title:has-text('{T['org_q'][:10]}')")
            page.wait_for_selector(".msg.assistant .md code")
            page.click(".tool-card:has-text('file_list') summary")
            page.evaluate("() => { const m = document.getElementById('messages'); m.scrollTop = 0; }")
            shot("12-chat-agent-wrote-into-folders")
            # v4: the task chat with an auto-approved call
            page.click(f".conv-item .conv-title:has-text('{T['task3']}')")
            page.wait_for_selector(".tool-card .badge.auto-approved")
            page.click(".tool-card:has(.badge.auto-approved) summary")
            shot("13-task-chat-auto-approved")
            # v4: the folder tree with files, and the Download (ZIP) menu
            page.click("#open-settings")
            page.click("#settings-tabs button[data-tab=files]")
            page.wait_for_selector("#files-scope option", state="attached")
            page.select_option("#files-scope", proj["id"])
            page.wait_for_selector("#files-browser .fb-row.folder")
            first = "研究" if L == "zh-TW" else "research"
            page.click(f"#files-browser .fb-tree .tree-label:text-is('{first}')")
            page.wait_for_selector("#files-browser .fb-row.folder")
            for _ in range(20):  # expand every folder in the tree (each click re-renders it)
                closed = page.locator("#files-browser .fb-tree .tree-caret:not([disabled]):text-is('\u25B8')")
                if not closed.count():
                    break
                closed.first.click()
            shot("14-files-folder-tree")
            page.click("#files-browser .fb-toolbar details.menu:last-of-type summary")
            page.wait_for_selector("#files-browser details.menu[open] .menu-item")
            shot("15-files-download-zip-menu")
            page.keyboard.press("Escape")
            page.click("#settings-close")
            # v4: the scheduled task form with the per-task policy
            page.click("#open-settings")
            page.click("#settings-tabs button[data-tab=tasks]")
            page.wait_for_selector("#task-list .task-card")
            page.evaluate("() => { document.getElementById('tk-policy').scrollIntoView({block: 'center'}); }")
            shot("16-task-form-policy")
            page.click("#settings-close")
            # v4: message actions (copy, regenerate, branch) and the export menu
            page.click(f".conv-item:has-text('{T['chat2']}') .conv-title")
            page.wait_for_selector(".msg.assistant .md table")
            page.hover(".msg.assistant:last-child")
            page.click("#export-menu summary")
            page.wait_for_selector("#export-md", state="visible")
            page.hover(".msg.assistant:last-child")
            shot("17-chat-actions-export")
            page.click("#export-menu summary")
            # v4: editing the last message in place (ArrowUp in an empty composer)
            page.locator("#input").focus()
            page.keyboard.press("ArrowUp")
            page.wait_for_selector(".edit-box")
            shot("18-chat-edit-message")
            page.keyboard.press("Escape")
            if errors:
                print("CONSOLE ERRORS:", theme, errors, flush=True)
            ctx.close()
        browser.close()


if __name__ == "__main__":
    main()
