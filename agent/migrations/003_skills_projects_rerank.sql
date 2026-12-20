-- 003: skills, projects, model tags (chat / embedding / rerank). Additive only.

CREATE TABLE IF NOT EXISTS skills (
    id          text PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    description text NOT NULL DEFAULT '',
    body        text NOT NULL DEFAULT '',
    meta        jsonb NOT NULL DEFAULT '{}'::jsonb,
    enabled     boolean NOT NULL DEFAULT true,
    builtin     boolean NOT NULL DEFAULT false,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS projects (
    id               text PRIMARY KEY,
    name             text NOT NULL,
    instructions     text NOT NULL DEFAULT '',
    model            text NOT NULL DEFAULT '',
    use_global_files boolean NOT NULL DEFAULT true,
    skill_mode       text NOT NULL DEFAULT 'inherit',  -- inherit | custom
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS project_skills (
    project_id text NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    skill_id   text NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    PRIMARY KEY (project_id, skill_id)
);

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS project_id text REFERENCES projects(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS conversations_project_idx ON conversations (project_id, updated_at DESC);

-- NULL = a global file (available to chats outside projects, and to projects that include global files)
ALTER TABLE files ADD COLUMN IF NOT EXISTS project_id text REFERENCES projects(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS files_project_idx ON files (project_id);

-- Tags for models of any provider (env providers too, so no foreign key).
CREATE TABLE IF NOT EXISTS model_tags (
    provider_id text NOT NULL,
    model       text NOT NULL,
    tags        jsonb NOT NULL DEFAULT '[]'::jsonb,
    PRIMARY KEY (provider_id, model)
);
