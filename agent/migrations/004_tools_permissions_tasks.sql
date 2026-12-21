-- 004: built-in file tools, tool permissions, todo lists, scheduled (unattended) tasks. Additive only.

ALTER TABLE files ADD COLUMN IF NOT EXISTS updated_at timestamptz NOT NULL DEFAULT now();

-- Per-project tool permission overrides ({"tools": {...}, "mcp_servers": {...}, "mcp_tools": {...}})
ALTER TABLE projects ADD COLUMN IF NOT EXISTS tool_permissions jsonb NOT NULL DEFAULT '{}'::jsonb;
-- What an unattended (scheduled) run does when a tool needs approval: deny | wait
ALTER TABLE projects ADD COLUMN IF NOT EXISTS unattended_approval text NOT NULL DEFAULT 'deny';

-- The model's per-conversation task list (todo_write / todo_read)
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS todos jsonb NOT NULL DEFAULT '[]'::jsonb;

-- Why an approval was asked for (e.g. overwrite_existing); NULL for MCP / memory proposals
ALTER TABLE tool_approvals ADD COLUMN IF NOT EXISTS reason text;

CREATE TABLE IF NOT EXISTS scheduled_tasks (
    id              text PRIMARY KEY,
    project_id      text REFERENCES projects(id) ON DELETE CASCADE,
    name            text NOT NULL,
    prompt          text NOT NULL,
    schedule        jsonb NOT NULL,             -- {"type":"interval","minutes":N} | {"type":"daily","time":"HH:MM"} | {"type":"cron","expr":"m h dom mon dow"}
    timezone        text NOT NULL DEFAULT 'UTC',
    enabled         boolean NOT NULL DEFAULT true,
    model           text NOT NULL DEFAULT '',
    conversation_id text REFERENCES conversations(id) ON DELETE SET NULL,
    next_run_at     timestamptz,
    last_run_at     timestamptz,
    last_status     text,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS scheduled_tasks_due_idx ON scheduled_tasks (enabled, next_run_at);

CREATE TABLE IF NOT EXISTS task_runs (
    id              bigserial PRIMARY KEY,
    task_id         text NOT NULL REFERENCES scheduled_tasks(id) ON DELETE CASCADE,
    generation_id   text,
    conversation_id text,
    trigger         text NOT NULL DEFAULT 'schedule',  -- schedule | manual
    status          text NOT NULL DEFAULT 'running',
    error           text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    finished_at     timestamptz
);
CREATE INDEX IF NOT EXISTS task_runs_task_idx ON task_runs (task_id, started_at DESC);

ALTER TABLE generations ADD COLUMN IF NOT EXISTS unattended boolean NOT NULL DEFAULT false;
ALTER TABLE generations ADD COLUMN IF NOT EXISTS task_id text;
