-- 002: optional pg_trgm for fuzzy keyword matching. Skipped silently if not permitted.
DO $$
BEGIN
    BEGIN
        CREATE EXTENSION IF NOT EXISTS pg_trgm;
    EXCEPTION WHEN OTHERS THEN
        RAISE NOTICE 'pg_trgm not available: %', SQLERRM;
    END;
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm') THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS chunks_trgm_idx ON chunks USING gin (content gin_trgm_ops)';
        EXECUTE 'CREATE INDEX IF NOT EXISTS conversations_title_trgm_idx ON conversations USING gin (title gin_trgm_ops)';
    END IF;
END
$$;
