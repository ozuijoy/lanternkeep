# Lanternkeep

A self-hosted, single-user personal AI agent web app in Python (FastAPI), built for Pterodactyl-style game/app panels: no Docker, no build step. The panel runs `pip install -r requirements.txt` and `python app.py`.

The primary documentation (every environment variable, deployment steps, security notes) is in Traditional Chinese: [README.md](README.md). This is a short English summary.

## Features

- Password login (`APP_PASSWORD`), login rate limiting, HttpOnly SameSite=Lax signed cookie (`Secure` on HTTPS, see `COOKIE_SECURE`), Origin-based CSRF check on every write.
- Any OpenAI-compatible provider (UI-managed with AES-256-GCM-encrypted keys that are never sent back to the browser, or read-only via `PROVIDER_N_*` env vars). Models are tagged chat / embedding / rerank (guessed from the name until you tag them); separate default chat, embedding (optional) and rerank (optional) models.
- Server-side conversations; SSE streaming from a background task that persists to Postgres, so reloads never lose an answer and the page reattaches to a running generation. Stop, per-chat and global system prompts, temperature, max tokens.
- Agent tool loop: hybrid `knowledge_search` (full text + substring/pg_trgm + optional cosine over `real[]`, no pgvector needed; then an optional `/rerank` model in the common Jina/Cohere/Voyage/SiliconFlow format, falling back to the hybrid order on failure), `web_search` (Jina, Tavily, Serper, LangSearch, self-hosted SearXNG, or keyless DuckDuckGo; no Brave and no provider that needs a credit card), `load_skill`, SSRF-guarded `web_fetch`, memory tools that only *propose* (user confirms), and remote MCP servers (Streamable HTTP + legacy SSE; own JSON-RPC client). Every MCP call waits for approve/deny in the UI; the pending state lives in the DB.
- Skills (Agent Skills / SKILL.md style): name + description + Markdown body. Only an index of enabled skills goes into the system prompt; the model reads a skill with `load_skill`. CRUD, enable/disable, SKILL.md import/export in Settings > Skills. Three built-in skills (`web-research`, `knowledge-base-qa`, `summarize`), read-only. Built-in skills and all built-in tool names/descriptions are always English; only UI strings are localized.
- Projects: group chats; per-project instructions (added to the system prompt), default model, file scope (project files, optionally plus global files) and optional skill subset. Chats move in/out of projects; deleting a project asks what to do with its chats (move out / delete) and files (keep as global / delete).
- Knowledge base on S3-compatible storage: PDF/DOCX/text extraction, scanned PDFs flagged `no_text_layer`, chunking, background embedding backfill, presigned downloads, delete, attach to a chat. Chat works without S3.
- JSON backup export / merge import (secrets never exported), format v2 covering skills, projects and model tags; v1 backups still import. `/healthz` without auth.
- Data-driven i18n: each locale is one file in `agent/locales/` (metadata + strings). Ships English and Traditional Chinese; drop in a file to add a language.

v2 adds no environment variables: skills, projects, model tags, the rerank model and the search providers are configured in Settings. Memory: ~65 MB idle, ~165 MB peak in the load smoke test (`devtools/rss_smoke.py`). No new dependencies.

## Quick start

```
pip install -r requirements.txt
export DATABASE_URL='postgresql://user:pass@host/db?sslmode=require'
export APP_PASSWORD='a long random password'
export ENCRYPTION_KEY="$(python -c 'import os,base64;print(base64.b64encode(os.urandom(32)).decode())')"
python app.py   # listens on 0.0.0.0:$SERVER_PORT (or $PORT, or 8080)
```

Tests: `pip install -r requirements-dev.txt && TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/postgres pytest`.
