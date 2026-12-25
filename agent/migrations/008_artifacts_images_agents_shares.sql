-- 008: artifacts (versioned, per chat), pasted images for vision models, custom agent profiles,
-- read-only share links. Additive only.

CREATE TABLE IF NOT EXISTS artifacts (
    id              bigserial PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    key             text NOT NULL,                 -- the id the model gave; versions share it
    version         integer NOT NULL,
    type            text NOT NULL,                 -- html | svg | markdown | mermaid | code
    title           text NOT NULL DEFAULT '',
    language        text NOT NULL DEFAULT '',
    content         text NOT NULL DEFAULT '',
    tool_call_id    text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (conversation_id, key, version)
);
CREATE INDEX IF NOT EXISTS artifacts_call_idx ON artifacts (conversation_id, tool_call_id);

-- Images pasted or dropped into the composer; messages reference them in meta.images.
CREATE TABLE IF NOT EXISTS images (
    id          text PRIMARY KEY,
    mime        text NOT NULL,
    name        text NOT NULL DEFAULT '',
    size        integer NOT NULL,
    data        bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS agent_profiles (
    id               text PRIMARY KEY,
    name             text NOT NULL,
    description      text NOT NULL DEFAULT '',
    system_prompt    text NOT NULL DEFAULT '',
    model            text NOT NULL DEFAULT '',
    tools            jsonb,                          -- null = every built-in tool; else the allowed names
    mcp              boolean NOT NULL DEFAULT true,  -- offer MCP tools
    tool_permissions jsonb NOT NULL DEFAULT '{}'::jsonb,  -- overrides, same shape as a project's
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS profile_id text REFERENCES agent_profiles(id) ON DELETE SET NULL;

CREATE TABLE IF NOT EXISTS shares (
    id              text PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz,
    revoked_at      timestamptz
);
CREATE INDEX IF NOT EXISTS shares_conv_idx ON shares (conversation_id);
