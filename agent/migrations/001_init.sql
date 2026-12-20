-- 001: initial schema. Additive only; never drop user data in later migrations.

CREATE TABLE IF NOT EXISTS settings (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS providers (
    id          text PRIMARY KEY,
    name        text NOT NULL,
    base_url    text NOT NULL,
    api_key_enc text,
    models      jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS conversations (
    id            text PRIMARY KEY,
    title         text NOT NULL DEFAULT '',
    system_prompt text NOT NULL DEFAULT '',
    model         text NOT NULL DEFAULT '',
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS conversations_updated_idx ON conversations (updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id              bigserial PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            text NOT NULL,
    content         text NOT NULL DEFAULT '',
    tool_calls      jsonb,
    tool_call_id    text,
    name            text,
    status          text NOT NULL DEFAULT 'done',
    meta            jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS messages_conv_idx ON messages (conversation_id, id);

CREATE TABLE IF NOT EXISTS generations (
    id              text PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    status          text NOT NULL,
    rounds          integer NOT NULL DEFAULT 0,
    error           text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS generations_conv_idx ON generations (conversation_id, created_at DESC);

CREATE TABLE IF NOT EXISTS tool_approvals (
    id              text PRIMARY KEY,
    generation_id   text REFERENCES generations(id) ON DELETE CASCADE,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    message_id      bigint REFERENCES messages(id) ON DELETE CASCADE,
    tool_call_id    text NOT NULL,
    kind            text NOT NULL,
    tool_name       text NOT NULL,
    arguments       jsonb NOT NULL DEFAULT '{}'::jsonb,
    status          text NOT NULL DEFAULT 'pending',
    created_at      timestamptz NOT NULL DEFAULT now(),
    decided_at      timestamptz
);
CREATE INDEX IF NOT EXISTS tool_approvals_conv_idx ON tool_approvals (conversation_id, status);

CREATE TABLE IF NOT EXISTS memories (
    id                     bigserial PRIMARY KEY,
    content                text NOT NULL,
    source_conversation_id text,
    created_at             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mcp_servers (
    id          text PRIMARY KEY,
    name        text NOT NULL UNIQUE,
    url         text NOT NULL,
    transport   text NOT NULL DEFAULT 'http',
    headers_enc text,
    enabled     boolean NOT NULL DEFAULT true,
    tools       jsonb NOT NULL DEFAULT '[]'::jsonb,
    last_error  text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS files (
    id           text PRIMARY KEY,
    filename     text NOT NULL,
    content_type text NOT NULL DEFAULT 'application/octet-stream',
    size         bigint NOT NULL DEFAULT 0,
    s3_key       text NOT NULL,
    status       text NOT NULL DEFAULT 'processing',
    error        text,
    char_count   integer NOT NULL DEFAULT 0,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS chunks (
    id              bigserial PRIMARY KEY,
    file_id         text NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    ord             integer NOT NULL,
    content         text NOT NULL,
    tsv             tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
    embedding       real[],
    embedding_model text
);
CREATE INDEX IF NOT EXISTS chunks_file_idx ON chunks (file_id, ord);
CREATE INDEX IF NOT EXISTS chunks_tsv_idx ON chunks USING gin (tsv);

CREATE TABLE IF NOT EXISTS conversation_files (
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    file_id         text NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    PRIMARY KEY (conversation_id, file_id)
);

-- Cosine similarity over real[] so pgvector is not required.
CREATE OR REPLACE FUNCTION lanternkeep_cosine(a real[], b real[]) RETURNS double precision
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN norm_a = 0 OR norm_b = 0 THEN 0 ELSE dot / (sqrt(norm_a) * sqrt(norm_b)) END
    FROM (
        SELECT sum(x::float8 * y::float8) AS dot,
               sum(x::float8 * x::float8) AS norm_a,
               sum(y::float8 * y::float8) AS norm_b
        FROM unnest(a, b) AS t(x, y)
    ) s
$$;
