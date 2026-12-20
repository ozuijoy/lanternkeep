# Lanternkeep

Lanternkeep is a **self-hosted, single-user personal AI agent web app** written in Python (FastAPI). It is built for Pterodactyl-style game/app panels (such as X Systems Hosting or Nodaroo): no Docker and no build step. The panel only needs to run `pip install -r requirements.txt` and `python app.py`.

正體中文：[README.zh-TW.md](README.zh-TW.md)

## Features

- **Single-user login**: sign in with `APP_PASSWORD`, with login rate limiting, an HttpOnly + SameSite=Lax signed cookie, and an Origin check on every write request (CSRF protection).
- **Model providers**: any OpenAI-compatible API (custom base URL, API key, model list fetched from `/models` or entered by hand). Manage them on the Settings page (keys are stored encrypted with AES-256-GCM; the browser only ever sees a masked key), or define read-only providers with environment variables. Each model can be tagged **chat / embedding / rerank**; untagged models are guessed from their name (shown with a dashed outline). The default chat, embedding, and rerank models are set separately; the last two are optional.
- **Chat**: conversations live on the server (list, rename, delete with confirmation, title search). Replies stream over SSE; generation runs as a server-side background job written to the database, so closing or reloading the page never loses a reply, and reopening it resumes a stream in progress. Supports stop, global and per-conversation system prompts, temperature, and max output tokens.
- **Agent tool loop** (OpenAI tools format, configurable round limit):
  - `knowledge_search`: hybrid search (Postgres full-text search + substring / pg_trgm keyword matching + optional vector cosine similarity). Vectors are stored as `real[]` and scored in SQL, so **pgvector is not required**. CJK queries match too.
    When a rerank model is set, hybrid search gathers candidate chunks first and then calls `/rerank`; if reranking fails, the hybrid order is used.
  - `web_search` (Jina, Tavily, Serper, LangSearch, self-hosted SearXNG, or key-free DuckDuckGo; see "Web search providers") and `web_fetch` (fetches and converts to plain text directly or via Jina Reader; size-capped, blocks private/internal IPs, re-checked on every redirect).
  - `memory_save` / `memory_list` / `memory_delete`: the model can only **propose** a memory; nothing is written until you confirm it in the UI. Confirmed memories are injected into the system prompt (with a length cap).
  - **MCP**: add remote MCP servers (Streamable HTTP, plus legacy SSE; optional Bearer token, stored encrypted). Tools are exposed to the model as `mcp__<server>__<tool>`. **Every MCP tool call must be approved or denied in the UI** (arguments are shown); a denial is returned to the model as the tool result. Pending approvals are stored in the database and survive a page reload or a server restart.
  - `load_skill`: loads a skill's full content (see "Skills").
- **Skills**: the same idea as Claude / Agent Skills. Each skill has a name, a short description, and Markdown content (SKILL.md format, front matter allowed). Only an **index** of enabled skills (name + description) goes into the system prompt; the model reads the full text with `load_skill` when it needs it. Add, edit, enable/disable, delete, and import/export SKILL.md under Settings > Skills. Three built-in skills ship with the app (`web-research`, `knowledge-base-qa`, `summarize`); they are read-only but can be disabled or duplicated and edited. **Built-in skills and all built-in tool names, descriptions, and parameter descriptions are always English, whatever the UI language**; only UI text is translated.
- **Projects**: group conversations into projects. Each project has a name, project instructions (added to the system prompt of every conversation in it), a default model, its own file scope (project conversations search the project's files, optionally the global files too), and an optional subset of skills. The sidebar lists projects and their conversations; conversations can be moved in or out of a project (Conversation settings), and conversations outside any project work as usual (searching global files only). Deleting a project shows a confirmation with how many conversations and files it holds and lets you choose: move conversations out of the project or delete them; keep files as global files or delete them (including from S3).
- **Files / knowledge base**: uploaded through the server (multipart, up to `MAX_UPLOAD_MB`) and streamed to S3. The server extracts text (pypdf for PDF, python-docx for DOCX, UTF-8 for plain text and code); a scanned PDF with no text layer is marked "no text layer" and kept. Text is chunked into Postgres, and if an embedding model is set, vectors are generated in background batches (with backfill). List, download (presigned URL), delete (removes the S3 object and the index), or attach files to a conversation as context.
- **Backup**: export all data (conversations, projects, skills, model tags, settings without secrets, memories, file metadata and chunks) as JSON (format version 2; version 1 backups still import; built-in skills are not imported as duplicates). Import merges and never overwrites or deletes existing data.
- **Health check**: `/healthz` (no login) returns `ok` and the database status.
- **Multilingual UI**: English and 正體中文 built in. Languages come from locale files (see "Locales"), can be switched in the UI, and the choice is saved in the browser and in server settings; by default the language follows the browser's `Accept-Language`.

## Requirements

- Python 3.11+ (tested on 3.12)
- An external PostgreSQL (for example Neon), 14 or newer recommended
- Optional: S3-compatible object storage (Cloudflare R2, Backblaze B2, AWS S3, MinIO, …). **Chat works without S3**; only file features are disabled, with a clear notice.
- Memory: about 65 MB idle. In a test with 40 conversations (in 5 projects), 30 skills, 21 uploaded files (including 2 MB of plain text), reranked search, web search, and an export, the peak was about 165 MB, so a 512 MB plan is plenty.

## Panel deployment

1. **Get the code**, either way:
   - upload `lanternkeep-dist.zip` in the panel's file manager and extract it into the server root; or
   - if the panel supports Git, `git clone https://github.com/ozuijoy/lanternkeep`.
2. **Startup command**:

   ```
   python app.py
   ```

   Most Python panel eggs run `pip install -r requirements.txt` before startup. If yours does not, add that step before the startup command, or put `requirements.txt` in the panel's "Python Packages / requirements file" field.
3. **Environment variables**: set them on the panel's Startup / Variables page, or upload a `.env` file to the server root (see `.env.example`). Real environment variables win over `.env`.
4. **Port**: the app reads the panel's `SERVER_PORT` (then `PORT`, then 8080) and listens on `0.0.0.0`, so usually nothing to set.
5. **Start** it, open the address the panel assigned (for example `http://your-ip:port/`), and sign in with `APP_PASSWORD`.
6. Go to Settings → Model providers, add an OpenAI-compatible provider, press "Fetch models", then pick a default chat model under Settings → General, and start chatting.

### Buildpack / PaaS platforms (Paketo, Heroku-style)

A `Procfile` (`web: python app.py`) is included, so buildpacks start the app instead of an interactive Python shell. The app listens on `$PORT` (or `SERVER_PORT`), defaulting to 8080, so set the platform's container port to match `PORT` or leave both at 8080. If the platform asks for a start command instead, use `python app.py`.

The database schema is applied on every start (numbered SQL files tracked in a `schema_migrations` table; idempotent, backward-compatible changes only, never deletes user data).

### Creating a Neon database

1. Create a project and database at [Neon](https://neon.tech).
2. Copy the connection string, which looks like:

   ```
   postgresql://user:password@ep-xxxx.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
   ```

3. Put it in `DATABASE_URL`. Parameters such as `sslmode` are passed to libpq as is, so `sslmode=require` takes effect. Neon's pooler (`-pooler` host) works too; server-side prepared statements are disabled for compatibility with transaction-mode pooling.
4. The app tries to enable the `pg_trgm` extension (Neon supports it); without permission it is skipped and search still works.

### Setting up S3-compatible storage

Using **Cloudflare R2** as an example:

1. Create an R2 bucket (for example `lanternkeep-files`).
2. Create an R2 API token (Object Read & Write, scoped to that bucket) and note the Access Key ID and Secret Access Key.
3. Set:

   ```
   S3_ENDPOINT=https://<account-id>.r2.cloudflarestorage.com
   S3_REGION=auto
   S3_BUCKET=lanternkeep-files
   S3_ACCESS_KEY_ID=...
   S3_SECRET_ACCESS_KEY=...
   ```

Other services (AWS S3, Backblaze B2, MinIO, Wasabi, …) work the same way with their own endpoint, region, and keys; self-hosted MinIO usually needs `S3_FORCE_PATH_STYLE=true`. Downloads use presigned URLs opened directly by the browser, so no CORS setup is needed. Keep the bucket **private**.

## Environment variables

Every variable can be set in the panel's environment or in a `.env` file.

### SERVER_PORT

What: the HTTP port. Pterodactyl-style panels provide it automatically. Falls back to `PORT`, then `8080`.

Format: integer

Example:

```
SERVER_PORT=25565
```

### PORT

What: the port used when `SERVER_PORT` is absent (for other platforms).

Format: integer

Example:

```
PORT=8080
```

### HOST

What: listen address. Defaults to `0.0.0.0` (all interfaces); keep the default on panels.

Format: IP address

Example:

```
HOST=0.0.0.0
```

### DATABASE_URL (required)

What: PostgreSQL connection string. Query parameters (such as `sslmode`) are honored.

Format: `postgresql://user:password@host:port/database?params`

Example:

```
DATABASE_URL=postgresql://alex:s3cret@ep-cool-name-123456.ap-southeast-1.aws.neon.tech/neondb?sslmode=require
```

### APP_PASSWORD (required)

What: the login password. Without it nobody can sign in. Use a long random string.

Format: any string

Example:

```
APP_PASSWORD=correct-horse-battery-staple-2027
```

### ENCRYPTION_KEY (strongly recommended)

What: AES-256 key that encrypts API keys, MCP tokens, and other secrets. Without it no keys can be saved. **Do not change or lose it once set**, or saved keys can no longer be decrypted (you would have to re-enter them).

Format: Base64 (standard or URL-safe) of 32 random bytes. Generate one with:

```
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

Example:

```
ENCRYPTION_KEY=q3Jb1m0nW7xQ2oYp8sL5vT9cR4eA6dF1gH3jK5lZ7xU=
```

### SESSION_SECRET

What: signing key for the login cookie. If unset it is derived from `ENCRYPTION_KEY` and `APP_PASSWORD`, so **changing the password signs out every session**. Set it to control this separately.

Format: any long string

Example:

```
SESSION_SECRET=7f1c0e9b2a4d4c8e9a6b3f2d1e0c9b8a
```

### SESSION_TTL_HOURS

What: how long a login lasts, default 336 (14 days).

Format: integer (hours)

Example:

```
SESSION_TTL_HOURS=72
```

### COOKIE_SECURE

What: whether the login cookie gets the `Secure` attribute. `auto` (default): only over HTTPS; `true`: always (login only works over HTTPS); `false`: never. If the panel only gives you `http://IP:port`, keep `auto`; behind an HTTPS reverse proxy, `true` is recommended.

Format: `auto` | `true` | `false`

Example:

```
COOKIE_SECURE=true
```

### TRUST_PROXY

What: whether to trust `X-Forwarded-For`, `X-Forwarded-Proto`, and `X-Forwarded-Host` from a reverse proxy (used for the rate limiter's client IP, HTTPS detection, and the Origin check). Turn it on only when a reverse proxy you control (Cloudflare Tunnel, Nginx, …) sits in front.

Format: `true` | `false` (default `false`)

Example:

```
TRUST_PROXY=true
```

### ALLOWED_ORIGINS

What: extra allowed request origins. By default only the origin matching the current Host is allowed; list others here if you reach the app through another domain (for example when a proxy rewrites Host).

Format: comma-separated full origins (with scheme, no trailing slash)

Example:

```
ALLOWED_ORIGINS=https://agent.example.com,https://agent.example.net
```

### S3_ENDPOINT

What: the S3-compatible endpoint. Leave empty for AWS S3.

Format: URL

Example:

```
S3_ENDPOINT=https://0123456789abcdef.r2.cloudflarestorage.com
```

### S3_REGION

What: region. Use `auto` for R2 (the default).

Format: string

Example:

```
S3_REGION=ap-northeast-1
```

### S3_BUCKET

What: bucket for uploaded files. File features turn on once this and both keys are set.

Format: string

Example:

```
S3_BUCKET=lanternkeep-files
```

### S3_ACCESS_KEY_ID

What: S3 access key ID.

Format: string

Example:

```
S3_ACCESS_KEY_ID=AKIAEXAMPLE123456
```

### S3_SECRET_ACCESS_KEY

What: S3 secret access key.

Format: string

Example:

```
S3_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY
```

### S3_FORCE_PATH_STYLE

What: use path-style URLs (`endpoint/bucket/object`) instead of virtual-hosted style. Self-hosted services like MinIO usually need it.

Format: `true` | `false` (default `false`)

Example:

```
S3_FORCE_PATH_STYLE=true
```

### S3_PREFIX

What: optional object key prefix, for sharing a bucket with other data.

Format: string (no leading or trailing slash)

Example:

```
S3_PREFIX=lanternkeep
```

### MAX_UPLOAD_MB

What: per-file upload limit, default 25. Uploads are buffered to disk, so mind the panel's disk space.

Format: integer (MB)

Example:

```
MAX_UPLOAD_MB=25
```

### DEFAULT_LOCALE

What: fallback locale code, used when the browser language matches no locale file and as the source for strings a locale file is missing. If unset, the locale file marked `"fallback": true` is used (the bundled English file).

Format: a locale file's `meta.code` (case-insensitive)

Example:

```
DEFAULT_LOCALE=zh-TW
```

### LOCALES_DIR

What: optional folder holding the locale files, default `agent/locales`.

Format: path

Example:

```
LOCALES_DIR=/home/container/my-locales
```

### DB_POOL_MAX

What: maximum database pool connections, default 5. Keep the default on Neon's free plan.

Format: integer (at least 2)

Example:

```
DB_POOL_MAX=5
```

### LOG_LEVEL

What: log level, default `info`. Logs never contain passwords or keys.

Format: `debug` | `info` | `warning` | `error`

Example:

```
LOG_LEVEL=warning
```

### PROVIDER_N_NAME / PROVIDER_N_BASE_URL / PROVIDER_N_API_KEY / PROVIDER_N_MODELS

What: read-only model providers from environment variables, `N` from 1 to 20. Only numbers with `PROVIDER_N_BASE_URL` set take effect. They appear on the Settings page but cannot be edited or deleted, and their keys are only shown masked. The app ships with **no built-in providers**.

Format:
- `PROVIDER_N_NAME`: display name
- `PROVIDER_N_BASE_URL`: OpenAI-compatible API root (usually ending in `/v1`)
- `PROVIDER_N_API_KEY`: API key (optional)
- `PROVIDER_N_MODELS`: comma-separated model list ("Fetch models" also works in the UI, but results are not saved for env providers, so listing them here is recommended)

Example:

```
PROVIDER_1_NAME=OpenRouter
PROVIDER_1_BASE_URL=https://openrouter.ai/api/v1
PROVIDER_1_API_KEY=sk-or-v1-xxxxxxxxxxxxxxxx
PROVIDER_1_MODELS=openai/gpt-4o-mini,anthropic/claude-3.5-haiku
PROVIDER_2_NAME=Ollama
PROVIDER_2_BASE_URL=http://192.168.1.20:11434/v1
PROVIDER_2_MODELS=llama3.1:8b,nomic-embed-text
```

## Settings in the UI

Everything below is configured under Settings in the UI and stored in the database; no environment variables are involved.

### Model tags and reranking

- Under Settings > Model providers, each model has three toggle tags: chat / embedding / rerank (multiple allowed). A dashed outline means the tag was guessed from the name (for example `embed` → embedding, `rerank` → rerank); pressing any tag pins it, and ↺ returns to the guess. Read-only env providers can be tagged too.
- Tags decide which menu a model appears in: the chat model menus, "Embedding model", and "Rerank model".
- Settings > General: **Rerank model** (optional) and **candidates sent to rerank** (5–100, default 20).
- Reranking uses the common `/rerank` shape: `POST {base URL}/rerank` with `{"model", "query", "documents", "top_n"}`, accepting responses as `results[{index, relevance_score}]` (Jina, Cohere, SiliconFlow) or `data[...]` (Voyage; the request then uses `top_k`), as well as TEI's `[{index, score}]`. For example base URL `https://api.jina.ai/v1` with `jina-reranker-v2-base-multilingual`, or `https://api.siliconflow.cn/v1` with `BAAI/bge-reranker-v2-m3`.

### Web search providers

| Provider | Needs | Notes |
|---|---|---|
| Jina | API key | `s.jina.ai` |
| Tavily | API key | |
| Serper | API key | Google results; 2,500 free queries on sign-up, no credit card |
| LangSearch | API key | Free plan with a daily quota, no credit card |
| SearXNG | URL | Self-hosted; add `json` to `search.formats` in `settings.yml`. The URL is yours to set and may be a private address (no SSRF block) |
| DuckDuckGo | Nothing | Uses the unofficial HTML page, no sign-up; may be rate-limited on shared hosts |

Brave and services whose sign-up or free plan requires a credit card are intentionally not included. The settings page has a "Test search" button that runs one search with the saved settings.

### Skills

- Names use lowercase letters, digits, and hyphens only (up to 64 characters); descriptions up to 1024 characters.
- Imported SKILL.md format:

```markdown
---
name: release-notes
description: Write release notes from a changelog. Use when the user asks for release notes.
license: MIT
---
# Release notes

1. Group changes into Added, Changed, Fixed.
```

- Front matter fields other than `name` and `description` (such as `license`, `metadata`) are kept and written back on export.

### Projects

- In the sidebar, ＋ next to "Projects" adds a project; ＋ on a project row starts a conversation in it, and ⚙ opens project settings.
- When uploading you choose "Upload to" global or a project; files can also be moved from the file list or project settings.
- Model priority: the model picked in the conversation → the project's default model → the global default chat model.
- Skills: "All enabled skills" or "Only the checked skills" (only globally enabled skills apply).

## Locales

All UI text lives in `agent/locales/<code>.json`; no language is hard-coded. Each file carries its own metadata and strings:

```json
{
  "meta": {"code": "ja", "name": "日本語", "match": ["ja"], "dir": "ltr"},
  "strings": {"chat.send": "送信", "...": "..."}
}
```

- `code`: locale code; `name`: the name shown in the language menu (written in that language); `match`: BCP-47 prefixes matched against the browser's `Accept-Language`; `dir`: `ltr` or `rtl`. Optional `aliases` lists other codes that resolve to this file (the 正體中文 file `zh-TW` also answers to `zh-Hant` and `zh-Hant-TW`).
- **Adding a language is one file and a restart**, with no code changes. Missing strings fall back to the fallback locale.
- Server error messages are translated too, looked up as `err.<code>`.

## Security notes

- **Always set a strong password and `ENCRYPTION_KEY`**, and use HTTPS where you can (for example Cloudflare Tunnel or a reverse proxy in front, with `COOKIE_SECURE=true` and `TRUST_PROXY=true`). The panel's plain `http://IP:port` is unencrypted, so the password and conversations can be sniffed.
- API keys, search keys, and MCP tokens are stored encrypted with AES-256-GCM and **never sent to the browser** (masked only); they never appear in backups or logs. After importing a backup elsewhere, re-enter the keys.
- Failed logins: temporary lockout after 5 attempts per IP in 15 minutes, or 30 overall.
- Every write request checks that `Origin` / `Referer` matches the site (CSRF protection); the cookie is HttpOnly and SameSite=Lax.
- The frontend is fully self-contained (no CDN) with a strict same-origin Content-Security-Policy; Markdown goes through a built-in safe renderer that escapes HTML first and only allows http(s)/mailto links.
- The SearXNG URL, like provider URLs, is set by you, so it may reach your private network; the model-controlled `web_fetch` always applies the blocks below.
- `web_fetch` blocks private, loopback, link-local, and reserved addresses, re-checking on every redirect, and caps response size. (Limitation: a theoretical DNS-rebinding window remains between resolution and connection.)
- Model provider and MCP server URLs are set by you and are **not** subject to the private-IP block (so a LAN Ollama or MCP server works).
- Every MCP tool call needs your approval; memories are written only after you confirm them.
- The app supports a **single user** only; do not share the login password.

## Local development and tests

```
pip install -r requirements-dev.txt
# Needs a PostgreSQL that can create databases; defaults to postgresql://postgres@127.0.0.1:54329/postgres
TEST_PG_URL=postgresql://postgres@127.0.0.1:5432/postgres pytest
```

Tests use a real PostgreSQL, S3 mocked with moto, a custom mock LLM server (streaming and tool calls), and a mock MCP server. `devtools/` holds a demo stack, screenshot, and memory measurement scripts (development only, not needed for deployment).

## Layout

```
app.py                 entry point (python app.py)
requirements.txt       runtime dependencies
agent/
  config.py            environment / .env
  db.py                connection pool and migrations
  migrations/*.sql     numbered migrations
  i18n.py, locales/    pluggable locales
  auth.py              login, cookie, rate limit, CSRF
  crypto.py            AES-GCM
  settings_store.py    settings (with encrypted secrets)
  providers.py, llm.py OpenAI-compatible providers and client
  chat.py              conversations and background generation (tool loop, approvals)
  tools/               built-in tools (knowledge base, web search, memory, load_skill)
  skills.py            skills (SKILL.md parsing, built-in sync)
  skills_builtin/      built-in skills (English)
  projects.py          projects
  mcp.py               MCP client (Streamable HTTP / SSE)
  files.py, extract.py knowledge base: upload, extraction, chunking, vectors, search
  storage.py           S3
  netguard.py          SSRF protection
  backup.py            export / import
  web/                 FastAPI app and routes
static/                frontend (HTML / CSS / vanilla JS)
tests/                 pytest tests
devtools/              development tools (not deployed)
```
