-- 005: folders for knowledge-base files. Additive: every existing file lands in the root folder ('').

ALTER TABLE files ADD COLUMN IF NOT EXISTS path text NOT NULL DEFAULT '';

-- Older versions allowed two files with the same name in one scope. Keep every file: the newer
-- copies get " (2)", " (3)", ... before the extension (the first free one), so (scope, path,
-- filename) can be unique.
DO $$
DECLARE
    r record;
    n integer;
    cand text;
    base text;
    ext text;
BEGIN
    FOR r IN
        SELECT id, project_id, path, filename FROM (
            SELECT id, project_id, path, filename,
                   row_number() OVER (PARTITION BY COALESCE(project_id, ''), path, filename ORDER BY created_at, id) AS rn
            FROM files) d
        WHERE rn > 1
    LOOP
        IF r.filename ~ '.\.[^./]{1,12}$' THEN
            base := regexp_replace(r.filename, '\.[^./]{1,12}$', '');
            ext := substring(r.filename FROM '(\.[^./]{1,12})$');
        ELSE
            base := r.filename;
            ext := '';
        END IF;
        n := 2;
        LOOP
            cand := base || ' (' || n || ')' || ext;
            EXIT WHEN NOT EXISTS (
                SELECT 1 FROM files WHERE COALESCE(project_id, '') = COALESCE(r.project_id, '')
                  AND path = r.path AND filename = cand);
            n := n + 1;
        END LOOP;
        UPDATE files SET filename = cand WHERE id = r.id;
    END LOOP;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS files_scope_path_name_uq ON files ((COALESCE(project_id, '')), path, filename);
CREATE INDEX IF NOT EXISTS files_updated_idx ON files (updated_at DESC);

-- Every folder, including empty ones and every ancestor of a file's folder. The root ('') has no row.
CREATE TABLE IF NOT EXISTS folders (
    id         bigserial PRIMARY KEY,
    project_id text REFERENCES projects(id) ON DELETE CASCADE,
    path       text NOT NULL CHECK (path <> ''),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS folders_scope_path_uq ON folders ((COALESCE(project_id, '')), path);
