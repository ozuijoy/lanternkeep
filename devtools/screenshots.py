"""Dev-only: seed a running demo stack and capture screenshots with Playwright (headless Chromium).

Usage: python devtools/screenshots.py --base http://127.0.0.1:8090 --lang <locale code> --out DIR --v2out DIR --files DIR
The language is chosen through the UI's language switcher. Playwright is NOT an app dependency.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

CONTENT = {
    "en": {
        "md_q": "Compare Postgres hosting options for a small personal app.",
        "md_a": (
            "## Postgres hosting for a personal app\n\n"
            "For a single user with light traffic, a **serverless** plan is usually enough:\n\n"
            "- **Neon**: free tier, branching, scales to zero\n"
            "- **Supabase**: Postgres plus auth and storage\n"
            "- *Self-hosted*: cheapest, but you run backups yourself\n\n"
            "| Option | Free tier | Scale to zero |\n|---|---|---|\n"
            "| Neon | 0.5 GB | Yes |\n| Supabase | 500 MB | No |\n| Self-hosted | n/a | n/a |\n\n"
            "Connect with `sslmode=require`:\n\n"
            "```python\nimport psycopg\nconn = psycopg.connect(os.environ[\"DATABASE_URL\"])\n"
            "print(conn.execute(\"select version()\").fetchone())\n```\n\n"
            "> Tip: keep `DATABASE_URL` in the panel's environment, never in the repo."
        ),
        "mcp_q": "Use the demo echo tool to say hello to the team.",
        "mcp_arg": "Hello team, the weekly sync moves to Thursday 10:00.",
        "mem_q": "By the way, I prefer answers in short bullet points.",
        "mem": "Prefers short bullet-point answers.",
        "mem_a": "Got it. I proposed saving that preference; confirm it in Memory.",
        "memories": ["Works on a self-hosted AI agent called Lanternkeep.", "Time zone: Asia/Taipei."],
        "other": ["Weekend trip ideas", "Fix the S3 CORS settings"],
        "project": "Zephyr launch",
        "project_instr": "Answer as a product analyst for the Zephyr launch. Keep answers short and cite the report.",
        "project_file": "quarterly-report.pdf",
        "project2": "Home lab",
        "project2_chat": "Proxmox backup schedule",
        "proj_chat2": "Launch checklist",
        "skill_q": "What drove revenue growth last quarter?",
        "skill_kq": "revenue growth",
        "skill_a": "Revenue grew **18%** last quarter, driven by the **new espresso line** (quarterly-report.pdf, chunk 0).\n\nThat is the only growth driver the report names; it gives no regional breakdown.",
        "skill_name": "release-notes",
        "skill_desc": "Write release notes from a changelog with Added, Changed and Fixed sections. Use when the user asks for release notes or a changelog summary.",
        "skill_body": "# Release notes\n\n1. Group changes into **Added**, **Changed**, **Fixed**.\n2. One line per change, user-facing wording.\n3. Put breaking changes first, marked **Breaking**.\n4. End with upgrade steps if any.\n",
        "search_q": "self-hosted search engine",
    },
    "zh-TW": {
        "md_q": "幫我比較小型個人應用適合的 Postgres 託管方案。",
        "md_a": (
            "## 個人應用的 Postgres 託管方案\n\n"
            "單一使用者、流量不大時，**Serverless** 方案通常就夠用了：\n\n"
            "- **Neon**：有免費方案、支援分支、閒置時自動縮減到零\n"
            "- **Supabase**：Postgres 加上身分驗證與檔案儲存\n"
            "- *自行架設*：最便宜，但備份要自己處理\n\n"
            "| 方案 | 免費額度 | 閒置縮減到零 |\n|---|---|---|\n"
            "| Neon | 0.5 GB | 是 |\n| Supabase | 500 MB | 否 |\n| 自行架設 | 不適用 | 不適用 |\n\n"
            "連線時請加上 `sslmode=require`：\n\n"
            "```python\nimport psycopg\nconn = psycopg.connect(os.environ[\"DATABASE_URL\"])\n"
            "print(conn.execute(\"select version()\").fetchone())\n```\n\n"
            "> 小提醒：`DATABASE_URL` 請放在面板的環境變數，不要放進程式碼庫。"
        ),
        "mcp_q": "用示範的 echo 工具跟團隊打聲招呼。",
        "mcp_arg": "大家好，每週例會改到週四上午 10:00。",
        "mem_q": "對了，我比較喜歡簡短的條列式回答。",
        "mem": "偏好簡短的條列式回答。",
        "mem_a": "了解。我已提出記住這個偏好的建議，請到「記憶」確認。",
        "memories": ["正在開發一個名為 Lanternkeep 的自架 AI 助理。", "時區：Asia/Taipei。"],
        "other": ["週末出遊點子", "修正 S3 的 CORS 設定"],
        "project": "Zephyr 新品上市",
        "project_instr": "以 Zephyr 新品上市的產品分析師角度回答，內容簡短並引用報告。",
        "project_file": "台北門市研究報告.pdf",
        "project2": "家用實驗室",
        "project2_chat": "Proxmox 備份排程",
        "proj_chat2": "上市檢查清單",
        "skill_q": "上一季營收成長的原因是什麼？",
        "skill_kq": "營收成長",
        "skill_a": "第二季營收成長 **百分之二十**（台北門市研究報告.pdf，第 0 段）。\n\n報告只寫到成長幅度，沒有說明是哪一項產品帶動的。",
        "skill_name": "release-notes",
        "skill_desc": "依照變更紀錄撰寫版本說明，分成新增、變更、修正三段。使用者要求版本說明或變更摘要時使用。",
        "skill_body": "# 版本說明\n\n1. 將變更分成 **新增**、**變更**、**修正**。\n2. 每項變更一行，用使用者看得懂的說法。\n3. 不相容的變更放最前面並標示 **重大變更**。\n4. 如有升級步驟，放在最後。\n",
        "search_q": "自架搜尋引擎",
    },
}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8090")
    ap.add_argument("--lang", default="en")
    ap.add_argument("--out", required=True)
    ap.add_argument("--v2out", required=True)
    ap.add_argument("--files", required=True)
    ap.add_argument("--password", default="demo-password")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    v2 = Path(a.v2out)
    v2.mkdir(parents=True, exist_ok=True)
    port = int(a.base.rsplit(":", 1)[1])
    llm_base = f"http://127.0.0.1:{port + 1}"
    mcp_url = f"http://127.0.0.1:{port + 2}/mcp"
    C = CONTENT[a.lang]
    L = a.lang

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=1, locale="en-US")
        page = ctx.new_page()
        errors: list[str] = []
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(str(e)))

        def shot(name: str, folder: Path = out) -> None:
            page.wait_for_timeout(400)
            page.evaluate("() => { const t = document.getElementById('toast'); if (t) t.className = 'toast hidden'; }")
            page.screenshot(path=str(folder / f"{L}-{name}.png"))
            print("saved", folder / f"{L}-{name}.png", flush=True)

        H = {"Origin": a.base}

        def api(method: str, path: str, data=None, multipart=None):
            r = ctx.request.fetch(a.base + path, method=method, headers=H, data=data, multipart=multipart)
            assert r.ok, (path, r.status, r.text())
            return r.json()

        def llm_push(steps):
            r = ctx.request.post(llm_base + "/control/push", data=json.dumps(steps), headers={"Content-Type": "application/json"})
            assert r.ok

        def chat(title: str, q: str, project_id: str | None = None) -> str:
            c = api("POST", "/api/conversations", {"title": title, "project_id": project_id})
            gid = api("POST", f"/api/conversations/{c['id']}/messages", {"content": q})["generation_id"]
            for _ in range(100):
                g = api("GET", f"/api/conversations/{c['id']}")["generation"]
                if g["status"] != "running":
                    break
                time.sleep(0.1)
            return c["id"]

        # ---- login page (language picked with the switcher)
        page.goto(a.base + "/login")
        page.wait_for_selector("#lang-select option", state="attached")
        page.select_option("#lang-select", L)
        page.wait_for_function("code => document.documentElement.lang === code", arg=L)
        shot("01-login")
        page.fill("#password", a.password)
        page.click("#login-form button[type=submit]")
        page.wait_for_url(a.base + "/")
        page.wait_for_selector("#conv-list", state="attached")

        # ---- seed data through the API (as the signed-in user)
        prov = api("POST", "/api/providers", {"name": "OpenRouter", "base_url": llm_base + "/v1",
                                               "api_key": "sk-or-v1-9f3a7c1e5b2d4a6c8e0f1a2b3c4d5e6f"})
        api("POST", f"/api/providers/{prov['id']}/models/fetch")
        api("PATCH", "/api/settings", {"default_chat_model": f"{prov['id']}::mock-chat",
                                       "default_embedding_model": "env1::mock-embed",
                                       "web_search_provider": "tavily", "tavily_api_key": "tvly-dev-4c2b9e1f7a0d3e5b"})
        api("POST", "/api/mcp", {"name": "demo", "url": mcp_url, "bearer": "mcp-demo-token-123"})
        for m in C["memories"]:
            api("POST", "/api/memories", {"content": m})
        # v2: providers with tagged models, rerank, projects, a custom skill
        sf = api("POST", "/api/providers", {"name": "SiliconFlow", "base_url": llm_base + "/v1", "api_key": "sk-sf-0d9e8c7b6a5f4e3d2c1b",
                                            "models": "Qwen/Qwen3-8B, BAAI/bge-m3, BAAI/bge-reranker-v2-m3, deepseek-ai/DeepSeek-V3"})
        api("PUT", f"/api/providers/{sf['id']}/tags", {"model": "BAAI/bge-m3", "tags": ["embedding"]})
        api("PUT", f"/api/providers/{prov['id']}/tags", {"model": "mock-rerank", "tags": ["rerank"]})
        api("PUT", f"/api/providers/{prov['id']}/tags", {"model": "mock-chat", "tags": ["chat"]})
        api("PATCH", "/api/settings", {"default_rerank_model": f"{sf['id']}::BAAI/bge-reranker-v2-m3"})
        api("POST", "/api/skills", {"name": C["skill_name"], "description": C["skill_desc"], "body": C["skill_body"]})
        skills = api("GET", "/api/skills")
        proj = api("POST", "/api/projects", {"name": C["project"], "instructions": C["project_instr"], "model": f"{prov['id']}::mock-chat",
                                            "skill_mode": "custom", "use_global_files": True,
                                            "skill_ids": [s["id"] for s in skills if s["name"] in ("knowledge-base-qa", "summarize", C["skill_name"])]})
        proj2 = api("POST", "/api/projects", {"name": C["project2"]})
        files = Path(a.files)
        for f in sorted(files.iterdir()):
            mp = {"file": {"name": f.name, "mimeType": "application/octet-stream", "buffer": f.read_bytes()}}
            if f.name == C["project_file"]:
                mp["project_id"] = proj["id"]
            api("POST", "/api/files", multipart=mp)
        for _ in range(50):
            fl = api("GET", "/api/files")
            if all(f["status"] != "processing" for f in fl):
                break
            time.sleep(0.2)
        llm_push([{"text": "OK."}])
        chat(C["project2_chat"], C["project2_chat"], proj2["id"])
        llm_push([{"text": "OK."}])
        chat(C["proj_chat2"], C["proj_chat2"], proj["id"])
        llm_push([{"tool_calls": [{"id": "call_skill1", "name": "load_skill", "arguments": {"name": "knowledge-base-qa"}}]},
                  {"tool_calls": [{"id": "call_ks1", "name": "knowledge_search", "arguments": {"query": C["skill_kq"]}}]},
                  {"text": C["skill_a"], "chunk": 30}])
        skill_cid = chat("", C["skill_q"], proj["id"])
        for t in C["other"]:
            llm_push([{"text": "OK."}])
            chat(t, t)
        llm_push([{"tool_calls": [{"id": "call_mem1", "name": "memory_save", "arguments": {"content": C["mem"]}}]},
                  {"text": C["mem_a"]}])
        chat("", C["mem_q"])
        llm_push([{"tool_calls": [{"id": "call_echo1", "name": "mcp__demo__echo", "arguments": {"text": C["mcp_arg"]}}]}])
        mcp_cid = chat("", C["mcp_q"])
        llm_push([{"text": C["md_a"], "chunk": 40}])
        md_cid = chat("", C["md_q"])

        # ---- chat with a Markdown answer
        page.reload()
        page.wait_for_selector("#conv-list li")
        page.click(f"#conv-list li:nth-child(1) .conv-title")
        page.wait_for_selector(".msg.assistant .md table")
        shot("02-chat-markdown")

        # ---- chat with a pending MCP confirmation
        page.click("#conv-list li:nth-child(2) .conv-title")
        page.wait_for_selector(".approval.pending")
        shot("03-chat-mcp-pending")

        def tab(name: str, wait: str | None = None, filename: str | None = None) -> None:
            if not page.is_visible("#settings-dialog"):
                page.click("#open-settings")
            page.click(f"#settings-tabs button[data-tab={name}]")
            if wait:
                page.wait_for_selector(wait)
            shot(filename or name)

        tab("general", None, "04-settings-general")
        tab("providers", "#provider-list .card", "05-settings-providers")
        tab("search", None, "06-settings-search")
        tab("mcp", "#mcp-list .card", "07-settings-mcp")
        page.click("#mcp-list details summary")
        shot("07b-settings-mcp-tools")
        for _ in range(50):
            fl = api("GET", "/api/files")
            if all(f["status"] != "processing" for f in fl) and all(f["embedded"] == f["chunks"] for f in fl):
                break
            time.sleep(0.2)
        tab("files", "#file-list li", "08-settings-files")
        tab("memory", "#memory-pending .approval", "09-settings-memory")
        tab("backup", None, "10-settings-backup")
        page.click("#settings-close")
        # ---- conversation settings + attach dialog
        page.click("#conv-list li:nth-child(1) .conv-title")
        page.click("#attach-btn")
        page.wait_for_selector("#attach-list li")
        shot("11-attach-files")
        page.keyboard.press("Escape")

        # ================================================================ v2 screens
        page.evaluate("id => localStorage.setItem('lanternkeep.conv', id)", skill_cid)
        page.reload()
        page.wait_for_selector(".project-item.open .conv-item.active")
        page.wait_for_selector("details.skill-call")
        shot("01-sidebar-projects", v2)
        for d in page.query_selector_all("details.tool-call, details.tool-result"):
            d.evaluate("d => d.open = true")
        page.evaluate("() => { const m = document.getElementById('messages'); m.scrollTop = 0; }")
        shot("02-chat-load-skill", v2)
        # project settings + delete confirmation
        page.click(".project-item.current .project-head button[aria-label]:last-child")
        page.wait_for_selector("#project-dialog[open] #pj-file-list li")
        shot("03-project-settings", v2)
        page.click("#pj-delete")
        page.wait_for_selector("#project-delete-dialog[open]")
        shot("04-project-delete-confirm", v2)
        page.click("#project-delete-form button[value=cancel]")
        page.click("#project-form button[value=cancel]")
        # conversation settings: move between projects
        page.click("#conv-settings-btn")
        page.wait_for_selector("#conv-dialog[open]")
        shot("05-chat-settings-project", v2)
        page.click("#conv-form button[value=cancel]")
        # settings: skills list + editors
        page.click("#open-settings")
        page.click("#settings-tabs button[data-tab=skills]")
        page.wait_for_selector("#skill-list .skill-card")
        shot("06-settings-skills", v2)
        page.click("#skill-list .skill-card:not(:has(.badge.builtin)) button.ghost")
        page.wait_for_selector("#skill-dialog[open]")
        shot("07-skill-editor", v2)
        page.click("#skill-form button[value=cancel]")
        page.click("#skill-list .skill-card:has(.badge.builtin) button.ghost")
        page.wait_for_selector("#skill-dialog[open] #sk-builtin-note:not(.hidden)")
        shot("08-skill-builtin-view", v2)
        page.click("#skill-form button[value=cancel]")
        # providers with model tags
        page.click("#settings-tabs button[data-tab=providers]")
        page.wait_for_selector("#provider-list .tag-row")
        shot("09-settings-providers-tags", v2)
        page.evaluate("() => { const b = document.querySelector('.tab-body'); b.scrollTop = 420; }")
        shot("09b-settings-providers-tags-more", v2)
        # general: embedding + rerank defaults
        page.click("#settings-tabs button[data-tab=general]")
        page.wait_for_selector("#s-rerank-model option", state="attached")
        shot("10-settings-general-rerank", v2)
        # search: SearXNG + a test search
        page.click("#settings-tabs button[data-tab=search]")
        page.wait_for_function("() => document.getElementById('s-search-provider').value === 'tavily' && document.getElementById('s-search-note').textContent")
        page.select_option("#s-search-provider", "searxng")
        page.fill("#s-searxng-url", llm_base)
        page.click("#s-search-save")
        page.wait_for_timeout(400)
        page.fill("#search-test-q", C["search_q"])
        page.click("#search-test-form button[type=submit]")
        page.wait_for_selector("#search-test-out .search-results li")
        shot("11-settings-search-searxng", v2)
        page.select_option("#s-search-provider", "duckduckgo")
        page.evaluate("() => { document.getElementById('search-test-out').textContent = ''; document.querySelector('.tab-body').scrollTop = 0; }")
        shot("12-settings-search-duckduckgo", v2)
        page.select_option("#s-search-provider", "serper")
        shot("13-settings-search-serper", v2)
        # files: scopes
        page.click("#settings-tabs button[data-tab=files]")
        page.wait_for_selector("#file-list li .scope-select")
        shot("14-settings-files-scope", v2)
        page.click("#settings-close")
        browser.close()
        if errors:
            print("CONSOLE ERRORS:", errors)


if __name__ == "__main__":
    main()
