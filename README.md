# Lanternkeep

Lanternkeep is a **self-hosted, single-user personal AI agent web app** written in Python (FastAPI). It is built for Pterodactyl-style game/app panels (such as X Systems Hosting or Nodaroo): no Docker and no build step. The panel only needs to run `pip install -r requirements.txt` and `python app.py`.

正體中文：[README.zh-TW.md](README.zh-TW.md)

## Features

- **Single-user login**: sign in with `APP_PASSWORD`, with login rate limiting, an HttpOnly + SameSite=Lax signed cookie, and an Origin check on every write request (CSRF protection).
- **Model providers**: any OpenAI-compatible API (custom base URL, API key, model list fetched from `/models` or entered by hand). Manage them on the Settings page (keys are stored encrypted with AES-256-GCM; the browser only ever sees a masked key), or define read-only providers with environment variables. Each model can be tagged **chat / embedding / rerank**; untagged models are guessed from their name (shown with a dashed outline). The default chat, embedding, and rerank models are set separately; the last two are optional.
- **Chat**: conversations live on the server (list, rename, delete with confirmation, title search). Replies stream over SSE; generation runs as a server-side background job written to the database, so closing or reloading the page never loses a reply, and reopening it resumes a stream in progress. Supports stop, global and per-conversation system prompts, temperature, and max output tokens. **Edit** any of your messages and resend it (↑ in an empty composer edits the last one), **regenerate** the last reply, **branch** a new conversation from any message (the original stays as it is), and **export** a conversation as Markdown or JSON. Code blocks and replies have copy buttons. Tool calls are shown as compact cards (state, the file path or URL, arguments, result; file edits as a diff), and while the model is still writing a tool call's arguments the card shows its progress. The header shows the conversation's approximate size in tokens and warns when the oldest messages no longer fit the context sent to the model. Rate limits (429) and server errors (5xx) from the provider are retried with backoff (honouring `Retry-After`) before anything has streamed, with a notice in the chat; errors that remain are explained (bad key, unknown model, rate limit, conversation too long). Long conversations open quickly: only the newest 120 messages are drawn, and earlier ones load as you scroll up. Keyboard: Enter sends, Shift+Enter adds a line, Esc stops a reply, Ctrl/⌘+K searches chats, Ctrl/⌘+Shift+F searches messages, Ctrl/⌘+Shift+O starts a new chat. Long replies stay smooth: deltas waiting for a slow client are merged into one event, and the browser renders at most once per animation frame, re-rendering only the unfinished tail of the Markdown.
- **Agent tool loop** (OpenAI tools format, configurable round limit, default 6). Each built-in tool has a permission mode (see "Tools and permissions"); the default is shown in brackets:
  - Files: `knowledge_search` [Allow]: hybrid search (Postgres full-text search + substring / pg_trgm keyword matching + optional vector cosine similarity). Vectors are stored as `real[]` and scored in SQL, so **pgvector is not required**. CJK queries match too. When a rerank model is set, hybrid search gathers candidate chunks first and then calls `/rerank`; if reranking fails, the hybrid order is used. Files live in **folders** and every file tool takes a path such as `notes/2026/plan.md`. `file_list` (a text tree; a folder and a recursive flag), `file_read` (paged), `file_search` (grep-style, with paths and line numbers, optionally inside one folder) [Allow]; `folder_create` [Allow]; `file_write` [Allow safe, ask risky: creating a new file, and any folders it needs, runs; overwriting or appending asks]; `file_edit` (exact string replacement), `file_delete` (a file, or a whole folder: give a path ending in `/`), `file_move` (move or rename a file or folder across folders; a file can also move between the project and the global files) [Ask]. The tool descriptions tell the model to look at the existing structure first and file its outputs into sensible folders instead of piling them up in the root. Files the model writes are stored and indexed like uploads, in the conversation's scope.
  - Web: `web_search` [Allow] (Jina, Tavily, Serper, LangSearch, self-hosted SearXNG, or key-free DuckDuckGo; see "Web search providers"); `web_fetch` [Allow] (fetches and converts to plain text directly or via Jina Reader; size-capped, SSRF-guarded); `http_request` [Allow safe, ask risky: GET and HEAD run, POST / PUT / PATCH / DELETE ask] sends any of those methods to a public URL with optional headers and a JSON or text body (request up to 1 MB, response body capped at 100 KB, timeout up to 60 s, SSRF-guarded).
  - Code and calculation: `run_python` [Ask] runs Python 3 in a separate process (see "run_python limits"); `calculator` [Allow] evaluates arithmetic exactly (no `eval`).
  - Utilities: `current_time` [Allow] (UTC, plus any IANA time zone), `conversation_search` [Allow] (past conversations in the chat's scope), `todo_write` / `todo_read` [Allow] (a per-conversation task list the user sees update live), `artifact` [Allow] (publishes or updates an artifact; see "Artifacts").
  - Memory: `memory_save` / `memory_list` / `memory_delete` [Allow]: the model can only **propose** a memory or a deletion; nothing changes until you confirm it in the UI, whatever the mode. Confirmed memories are injected into the system prompt (with a length cap).
  - Skills: `load_skill` [Allow] loads a skill's full content (see "Skills").
  - **MCP**: add remote MCP servers (Streamable HTTP, plus legacy SSE; optional Bearer token, stored encrypted). Tools are exposed to the model as `mcp__<server>__<tool>`. MCP tools default to **Ask** per server; a server or a single tool can be set to Allow, Ask, or Off, globally or per project. When asked, the arguments are shown and you approve or deny; a denial is returned to the model as the tool result. Pending approvals are stored in the database and survive a page reload or a server restart.
  - A tool set to Off is not offered to the model at all, and a call to it anyway is refused. Tools that cannot work (for example `web_search` with no search provider, or file tools without S3) are marked unavailable.
- **Scheduled tasks**: send a prompt on a schedule (every N minutes, daily at a time, or a 5-field cron expression, in any IANA time zone) to a dedicated conversation, optionally inside a project. See "Scheduled tasks".
- **Plan / Build mode** (per chat, toggle in the header or `/plan` and `/build`): Build lets the agent use every tool your permissions allow; Plan is read-only research (no file changes, code, or side effects) and ends with a step-by-step plan. The composer is marked "Plan mode · read-only" while it is on.
- **Usage and cost**: every reply shows its model, tokens, and cost (input, output, cached, and reasoning tokens in its tooltip; "≈" when the provider reported no usage and the count is estimated). The header shows the chat's total. Context windows and per-1M-token input / output prices are optional, per model, under Settings > General (with a currency label).
- **Reasoning**: models that stream their thinking show it in a collapsible "Thought for N s" block above the reply.
- **Reply versions**: editing a message or regenerating a reply keeps the earlier versions; switch between them with ‹ i/n ›.
- **Undo file changes**: when a turn changed files (write, edit, delete, move), "Undo file changes (N)" next to the usage line reverts every change of that turn after a confirmation.
- **Message search**: Ctrl/⌘+Shift+F (or "Search messages") finds words in any chat (CJK too) and jumps to the message.
- **Compaction**: "Compact now" or `/compact` summarizes the chat so far; later requests send the summary instead of the older messages, which stay visible. Optionally compact automatically when the context reaches a set share of the window (Settings > General > Context and compaction; default off, 80 %, default window 32,768 tokens).
- **Slash commands**: type `/` in the composer for `/compact`, `/plan`, `/build`, `/new`, `/export md|json`, `/model <name>` (answer the next message with another model; `/model default` returns to the chat's own), and your prompt templates. Each reply shows the model that answered it.
- **Prompt templates**: reusable prompts under Settings > Prompt templates, inserted by typing `/name`. `{{input}}` is replaced by what you type after the command (otherwise that text is added at the end).
- **Agent profiles**: Settings > Agents bundles a system prompt, a model, a toolset (every allowed built-in tool, or only the ones you check; MCP tools on or off), and permission overrides into a named agent. Pick one per chat in the header; its overrides apply on top of the project's and the global permissions.
- **Artifacts**: the model publishes HTML, SVG, Markdown, Mermaid diagrams, and code with the `artifact` tool. They open in a side pane with Preview / Code, versions (‹ v2/2 ›), copy, download, and "Save to files". Previews run in a sandboxed frame with no network or app access; Mermaid is bundled (no CDN) and only loaded inside a Mermaid preview, never on the main page.
- **Images and vision**: paste, drop, or attach images (PNG, JPEG, GIF, WebP; up to 5 MB each, 8 per message). Models tagged **vision** receive them; with another model the chat warns that it will not see them.
- **Share links**: "Share…" creates a read-only link (`/s/<token>`) to a chat, with an optional expiry (1, 7, or 30 days, or never). The page shows your messages, the replies, and artifacts; no tool results, files, or settings. Links can be revoked at any time.
- **Parallel read-only tools**: consecutive read-only tool calls in one round run concurrently (at most 4 at once); anything that asks or changes something still runs in order.
- **Theme**: System (follows the OS), Light, or Dark, under Settings > General or the ☀ / ☾ button in the sidebar. Applied before first paint, so there is no flash.
- **Skills**: the same idea as Claude / Agent Skills. Each skill has a name, a short description, and Markdown content (SKILL.md format, front matter allowed). Only an **index** of enabled skills (name + description) goes into the system prompt; the model reads the full text with `load_skill` when it needs it. Add, edit, enable/disable, delete, and import/export SKILL.md under Settings > Skills. Three built-in skills ship with the app (`web-research`, `knowledge-base-qa`, `summarize`); they are read-only but can be disabled or duplicated and edited. **Built-in skills, tool names, and the tool and parameter descriptions the model sees are always English, whatever the UI language**; the UI (including the short tool summaries in the permission settings) is translated.
- **Projects**: group conversations into projects. Each project has a name, project instructions (added to the system prompt of every conversation in it), a default model, its own file scope (project conversations search the project's files, optionally the global files too), an optional subset of skills, its own tool permission overrides, its own unattended-approval policy, and its scheduled tasks. The sidebar lists projects and their conversations; conversations can be moved in or out of a project (Conversation settings), and conversations outside any project work as usual (searching global files only). Deleting a project shows a confirmation with how many conversations and files it holds and lets you choose: move conversations out of the project or delete them; keep files as global files or delete them (including from S3).
- **Files / knowledge base**: uploaded through the server (multipart, up to `MAX_UPLOAD_MB`) and streamed to S3. The server extracts text (pypdf for PDF, python-docx for DOCX, UTF-8 for plain text and code); a scanned PDF with no text layer is marked "no text layer" and kept. Text is chunked into Postgres, and if an embedding model is set, vectors are generated in background batches (with backfill). Files are organized in **folders** (see "Files and folders"): a folder tree with breadcrumbs, new folder, rename, move (also by drag and drop), delete (recursive, after a confirmation), upload files or a whole folder from your computer (its structure is kept), download a file, or download the whole project, the global files, or any folder as a **ZIP**. Files can be attached to a conversation as context (the picker shows paths and can filter).
- **Backup**: export all data (conversations, projects, skills, model tags, settings without secrets, memories, file metadata and chunks, agent profiles, artifacts, and pasted images) as JSON, format version 6. Version 5 added each chat's Plan / Build mode, the branch flag, and compaction summaries (each chat's active path is exported; earlier reply versions and undo snapshots stay on the instance); version 6 adds agent profiles, artifacts, and images. Share links are not exported, since they belong to the instance that signed them. Older backups (version 1–5) still import, with their files in the root folder when they have no folders; a file whose path is already taken gets " (2)"; built-in skills are not imported as duplicates. Imported scheduled tasks keep their enabled state, and their next run is counted from the time of import. Import merges and never overwrites or deletes existing data.
- **Health check**: `/healthz` (no login) returns `ok` and the database status.
- **Multilingual UI**: English and 正體中文 built in. Languages come from locale files (see "Locales"), can be switched in the UI, and the choice is saved in the browser and in server settings; by default the language follows the browser's `Accept-Language`.

## Requirements

- Python 3.11+ (tested on 3.12)
- `tzdata` is installed from `requirements.txt` so scheduled-task time zones work in slim containers without system time-zone data.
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
4. **Port**: the app always listens on `0.0.0.0` and takes the port from `PORT`, then `SERVER_PORT`, then 8080, so usually nothing to set. The port opens immediately and the database connects in the background, so the panel sees the app as up even while the database is still being reached.
5. **Start** it, open the address the panel assigned (for example `http://your-ip:port/`), and sign in with `APP_PASSWORD`.
6. Go to Settings → Model providers, add an OpenAI-compatible provider, press "Fetch models", then pick a default chat model under Settings → General, and start chatting.

### Buildpack / PaaS platforms (Paketo, Heroku-style)

A `Procfile` (`web: python app.py`) is included, so buildpacks start the app instead of an interactive Python shell. The app listens on `0.0.0.0` at `$PORT` (then `SERVER_PORT`), defaulting to 8080, so set the platform's container port to match `PORT` or leave both at 8080. If the platform asks for a start command instead, use `python app.py`.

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

### PORT

What: the HTTP port. Most platforms (buildpacks, PaaS) set it. Takes priority over `SERVER_PORT`.

Format: integer

Example:

```
PORT=8080
```

### SERVER_PORT

What: the port used when `PORT` is absent. Pterodactyl-style panels provide it automatically. If neither is set, the app uses `8080`.

Format: integer

Example:

```
SERVER_PORT=25565
```

The app always listens on `0.0.0.0` (all interfaces); `HOST` is not used.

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

What: signing key for the login cookie and for share links. If unset it is derived from `ENCRYPTION_KEY` and `APP_PASSWORD`, so **changing the password signs out every session and breaks every share link**. Set it to control this separately; changing it later has the same effect.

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

### Tools and permissions

Settings > Tools & permissions sets a mode for every built-in tool and every MCP server and MCP tool:

| Mode | What happens |
|---|---|
| Allow | Runs without asking. |
| Allow safe, ask risky | Only `file_write` and `http_request`: the safe use runs (creating a new file; GET / HEAD), the risky use asks (overwrite / append; POST / PUT / PATCH / DELETE). |
| Ask | The conversation pauses and shows the call with its arguments until you approve or deny it. File changes show exactly what would change: a diff against the stored file for an overwrite, append, or edit. |
| Off | Not offered to the model; a call is refused. |

- Defaults: `file_edit`, `file_delete` (also for folders), `file_move`, and `run_python` are Ask; `folder_create` is Allow; `file_write` and `http_request` are Allow safe, ask risky; MCP servers are Ask; everything else is Allow. Memory proposals always wait for your confirmation, whatever the mode.
- **Per-project overrides**: project settings show the same list, each entry starting at "Use default (…)". A project can override any built-in tool, any MCP server, or a single MCP tool. Resolution: built-in tool: project → global → the tool's default. MCP tool: project tool → project server → global tool → global server → Ask.
- **run_python limits**: wall-clock timeout (default 30 s, 5–300) and memory limit (default 256 MB, 64–4096), set on the same page. The code runs in a child process with a fresh temporary working directory (deleted afterwards), an environment built from scratch (no server secrets such as `DATABASE_URL` or API keys), CPU / file-size / open-file limits, and capped output; one run at a time per server. It can copy knowledge-base files in (`input_files`) and save files back (`output_files`). **This is resource isolation, not a security sandbox**: the code runs as the server's OS user and can use the network, which is why it defaults to Ask.

### Scheduled tasks

- Settings > Scheduled tasks (or "Manage scheduled tasks" in project settings): name, prompt, optional project, schedule (every N minutes, every day at HH:MM, or a 5-field cron expression `minute hour day-of-month month day-of-week`), IANA time zone, optional model, enabled. Run now, run history, and a link to the task's conversation are on each task card.
- Each task has its own conversation (inside its project, if it has one) and uses the project's instructions, files, skills, and tool permissions.
- The scheduler runs inside the server process. `next_run_at` lives in the database and due tasks are claimed with `FOR UPDATE SKIP LOCKED`, so schedules survive restarts and a slot never runs twice. A slot missed while the server was down runs once when it comes back.
- **Unattended approval**: a scheduled run has nobody watching, so a call that would ask is handled by a policy: **Allow automatically (full access)** (the default for new and existing projects and for tasks outside projects): the call runs without asking, and its card in the task's conversation is marked *auto-approved (unattended)* and recorded, so you can review everything that ran; **Pause and wait for my approval**: the request waits in the task's conversation until you decide; **Deny automatically and tell the model**: the call is recorded as auto-denied and the run continues without it.
- Where the policy comes from: each task has its own setting, **Use the project's setting** (default), Allow, Wait, or Deny; the project's setting applies otherwise (the global one under Settings > Tools & permissions for tasks outside projects). Upgrading moves projects and the global setting that were still on the old default (Deny) to Allow.
- **Tools set to Off stay off**, even with full access. That is how you restrict a background task: turn off the tools it must not use (globally, or for its project).

### Files and folders

- Settings > Files (pick the global files or a project) and the Files section of project settings show the same browser: a folder tree on the left, the current folder's contents with breadcrumbs on the right.
- **New folder** (use `/` for nested folders, e.g. `reports/2026`), **rename** (✎), **move** (⇄ opens a folder picker; a file can also change scope there), **delete** (✕; a folder is deleted with everything inside after a confirmation that says how many files and sub-folders). Drag a file or folder onto a folder, a tree entry, or a breadcrumb to move it. Empty folders are kept.
- **Upload**: *Upload files…* or *Upload a folder…* into the current folder, or drag files and folders from your computer onto the list (or onto a folder row). A dropped folder keeps its structure, empty sub-folders included. A name that is already taken is kept as " (2)".
- **Download**: ⬇ on a file downloads its original bytes (streamed through the server, with the exact UTF-8 file name). *Download ▾* offers the current folder or everything in the scope as a ZIP; ⬇ on a folder row downloads that folder. ZIPs are built while they download (one chunk of one file in memory at a time, so they work on 512 MB panels), keep the folder structure and empty folders, and use UTF-8 names.
- Paths are normalized (Unicode NFC, `/` separators, no `..`, no empty names or `<>:"|?*`), at most 8 levels deep; a file and a folder cannot share a name in one folder. Existing files are in the root folder after the upgrade (two files with the same name in one scope are kept as "name (2)").

### Agents

- Settings > Agents: name, description, system prompt, model (or "Chat / project / default model"), toolset (every built-in tool your permissions allow, or only the checked ones), whether MCP tools are offered, and permission overrides (the same list as a project's).
- The header's agent menu picks a profile per chat. Its system prompt is added, its model is used unless the chat or a `/model` command picks another, and its overrides are applied on top of the project's and the global permissions. Deleting a profile returns its chats to the default agent.

### Prompt templates and slash commands

- Settings > Prompt templates: a command name (lowercase letters, digits, `-` or `_`; not a built-in command), a description, and the prompt. Type `/name` in the composer and pick it; `{{input}}` in the prompt is replaced by the text after the command.
- Built-in commands: `/compact`, `/plan`, `/build`, `/new`, `/export md` or `/export json`, `/model <name>` and `/model default`. Arrow keys choose, Enter or Tab applies, Esc closes the menu.

### Context, usage and compaction

- Settings > General > **Models: context window and prices**: for each chat model, an optional context window and input / output prices per 1M tokens, plus a currency label. Without a price, replies show tokens only.
- **Context and compaction**: default context window (for models without their own), automatic compaction on or off (off by default), and the threshold (default 80 % of the window). Compaction replaces older turns with a summary in what is sent to the model; the original messages stay in the chat, and the summary appears as a collapsible card where it was made.
- Project settings show how much of the model's context the project's instructions and files would take ("Project knowledge"); when it is larger than the window, the agent searches the files instead of reading them all.

### Artifacts

- The `artifact` tool takes an id, a type (`html`, `svg`, `markdown`, `mermaid`, or `code` with a language), a title, and the content (up to 500,000 characters). Publishing the same id again adds a new version.
- The chat shows a card per artifact version; "Open" shows it in the side pane (Preview / Code, ‹ › between versions, Copy, Download, Save to files, which stores it under `artifacts/` in the chat's file scope).
- Previews are served with a sandbox Content-Security-Policy and shown in an `<iframe sandbox="allow-scripts">`: an opaque origin with no cookies, no API access, and no network (`connect-src 'none'`). Only the bundled Mermaid script may load, and only inside a Mermaid preview.

### Share links

- "Share…" in the chat's menu creates a link and copies it; the dialog lists the chat's links with their state (active, expired, revoked) and a Revoke button.
- The token is the share id signed with `SESSION_SECRET` (HMAC-SHA256), so it cannot be guessed or forged. The shared page needs no login and shows only your messages, the replies, and artifacts (previews sandboxed as above).

### Model tags and reranking

- Under Settings > Model providers, each model has four toggle tags: chat / embedding / rerank / vision (multiple allowed; vision marks a chat model that accepts images). A dashed outline means the tag was guessed from the name (for example `embed` → embedding, `rerank` → rerank, `vision`, `-vl`, `gpt-4o`, `gemini` → chat + vision); pressing any tag pins it, and ↺ returns to the guess. Read-only env providers can be tagged too.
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
- Settings > Files has a scope menu (global or a project); a file can be moved to another scope with ⇄ Move. Project settings show that project's files.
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
- `web_fetch` and `http_request` block private, loopback, link-local, and reserved addresses (IPv4 and IPv6), re-checking on every redirect, and cap response size; `http_request` drops the `Host`, `Content-Length`, `Transfer-Encoding`, and `Connection` request headers the model sets, never returns `Set-Cookie`, and turns 303 (and 301/302 for non-GET) into a GET without a body, as browsers do. (Limitation: a theoretical DNS-rebinding window remains between resolution and connection.)
- Model provider and MCP server URLs are set by you and are **not** subject to the private-IP block (so a LAN Ollama or MCP server works).
- Tool permissions are enforced on the server, not just hidden in the UI: an Off tool is refused even if the model calls it, and an Ask call does not run until you approve it. MCP tools default to Ask. Memories are written only after you confirm them.
- Artifact previews run in a sandboxed frame with an opaque origin and no network, so artifact code cannot read your chats or call the API. Mermaid is bundled with the app.
- Share links are read-only and only show messages, replies, and artifacts; anyone holding a link can read that chat until it expires or you revoke it. Changing `SESSION_SECRET` (or, without it, the password or `ENCRYPTION_KEY`) invalidates every link.
- `run_python` is not a security sandbox (see "run_python limits"); keep it on Ask in chats unless you trust every prompt and file the model may read.
- **Scheduled tasks have full access by default**: a call that would ask runs automatically in an unattended run (and is marked auto-approved in the task's conversation). If a task must not run code, send requests, or change files, turn those tools Off for its project (Off always wins), or set the task's policy to Wait or Deny.
- The app supports a **single user** only; do not share the login password.

## Layout

```
app.py                 entry point (python app.py)
requirements.txt       runtime dependencies
agent/
  config.py            environment / .env
  db.py                connection pool and migrations
  migrations/*.sql     numbered migrations (004: tool permissions, to-dos, scheduled tasks; 005: folders;
                       006: unattended full access by default, per-task policy; 007: plan mode, reply versions, undo, search index, branch flag;
                       008: artifacts, images, agent profiles, share links)
  paths.py             folder path and file name rules
  ziputil.py           streamed ZIP archives
  i18n.py, locales/    pluggable locales
  auth.py              login, cookie, rate limit, CSRF
  crypto.py            AES-GCM
  settings_store.py    settings (with encrypted secrets)
  providers.py, llm.py OpenAI-compatible providers and client
  chat.py              conversations and background generation (tool loop, approvals, streaming)
  permissions.py       Allow / Ask / Off resolution (global, project, MCP server, MCP tool)
  scheduler.py         scheduled tasks (interval / daily / cron, time zones, unattended runs)
  tools/               built-in tools: __init__ (registry, modes), kb.py (files), web.py (search, fetch,
                       http_request), pyexec.py (run_python), calc.py (calculator)
  skills.py            skills (SKILL.md parsing, built-in sync)
  skills_builtin/      built-in skills (English)
  projects.py          projects
  mcp.py               MCP client (Streamable HTTP / SSE)
  files.py, extract.py knowledge base: upload, extraction, chunking, vectors, search
  storage.py           S3
  netguard.py          SSRF protection
  backup.py            export / import (format version 6)
  extras.py            artifacts, images, agent profiles, prompt templates, share links
  changes.py           per-turn file-change snapshots (undo)
  web/                 FastAPI app and routes; static.py (precompressed static files, ETags),
                       compress.py (gzip for JSON responses)
static/                frontend (HTML / CSS / vanilla JS; theme.js applies the theme before first paint;
                       share.js renders shared chats; vendor/mermaid.min.js, loaded only in Mermaid previews)
```
