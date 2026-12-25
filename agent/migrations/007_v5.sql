-- 007: v5. Additive only: Plan/Build mode per chat, reply versions (archived branches), per-turn
-- file-change snapshots (undo), per-generation model and turn anchor, a message search index, and a
-- branch flag instead of a title prefix.

ALTER TABLE conversations ADD COLUMN IF NOT EXISTS mode text NOT NULL DEFAULT 'build';  -- build | plan
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS is_branch boolean NOT NULL DEFAULT false;
ALTER TABLE conversations ADD COLUMN IF NOT EXISTS branched_from text;
-- v4 marked branches with a "U+2442 " title prefix; keep the marker as a flag instead
UPDATE conversations SET is_branch = true, title = substr(title, 3) WHERE title LIKE U&'\2442 %';

-- Reply versions: replaced tails of a conversation (edit / regenerate) are kept as archived branches.
-- messages.branch_id NULL = on the conversation's active path.
CREATE TABLE IF NOT EXISTS branches (
    id              bigserial PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    anchor_id       bigint NOT NULL,                     -- the user message the versions answer
    vno             integer NOT NULL,                    -- version number shown as n/N
    anchor_content  text NOT NULL DEFAULT '',            -- that user message's text in this version
    anchor_meta     jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS branches_anchor_idx ON branches (conversation_id, anchor_id);
ALTER TABLE messages ADD COLUMN IF NOT EXISTS branch_id bigint;
CREATE INDEX IF NOT EXISTS messages_active_idx ON messages (conversation_id, id) WHERE branch_id IS NULL;

ALTER TABLE generations ADD COLUMN IF NOT EXISTS user_message_id bigint;   -- the turn it answers
ALTER TABLE generations ADD COLUMN IF NOT EXISTS model text NOT NULL DEFAULT '';  -- per-turn model override

-- File changes the agent made, per turn, with what is needed to revert them.
CREATE TABLE IF NOT EXISTS file_changes (
    id              bigserial PRIMARY KEY,
    conversation_id text NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    generation_id   text,
    user_message_id bigint,
    op              text NOT NULL,         -- create | modify | move | delete | folder_create | folder_move | folder_delete
    file_id         text,
    data            jsonb NOT NULL DEFAULT '{}'::jsonb,
    snapshot_key    text,                  -- S3 copy of the bytes before the change (modify / delete)
    undone_at       timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS file_changes_turn_idx ON file_changes (conversation_id, user_message_id, id);

-- Full-text search over message bodies: a trigram index (works for CJK text) when pg_trgm exists.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS messages_content_trgm_idx ON messages USING gin (content gin_trgm_ops) '
                'WHERE role IN (''user'', ''assistant'')';
    END IF;
END
$$;
