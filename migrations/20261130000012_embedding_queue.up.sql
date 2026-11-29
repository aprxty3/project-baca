-- Passage vectors may arrive later from an external runner (ADR-52).
ALTER TABLE book_chunks ALTER COLUMN embedding DROP NOT NULL;

-- SHA-256 of model, passage prompt, and text: the vector of one digest is
-- valid wherever that digest appears. TEXT rather than CHAR(64), because a
-- text-typed parameter compared with CHAR skips the index. NULL marks a
-- vector of unknown model, written before digests existed: it is never
-- reused, and a new ingestion of its book embeds it again. No backfill, so
-- the table is locked only for the scans below.
ALTER TABLE book_chunks ADD COLUMN IF NOT EXISTS text_digest TEXT;
ALTER TABLE book_chunks DROP CONSTRAINT IF EXISTS chk_book_chunks_text_digest;
ALTER TABLE book_chunks ADD CONSTRAINT chk_book_chunks_text_digest
    CHECK (text_digest ~ '^[0-9a-f]{64}$');
-- Partial: every lookup names a digest, and the rows without one stay out.
CREATE INDEX IF NOT EXISTS idx_book_chunks_text_digest ON book_chunks (text_digest)
    WHERE text_digest IS NOT NULL;

-- One row per book whose passages wait for the runner; it outlives the
-- seven-day job hash in Redis.
CREATE TABLE IF NOT EXISTS embedding_jobs (
    book_id UUID PRIMARY KEY REFERENCES books(id) ON DELETE CASCADE,
    job_id TEXT NOT NULL,
    storage_path TEXT NOT NULL,
    model TEXT NOT NULL,
    state VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'done', 'fallback')),
    lease_id UUID,
    runner TEXT,
    leased_until TIMESTAMPTZ,
    heartbeat_at TIMESTAMPTZ,
    done_chunks INTEGER NOT NULL DEFAULT 0,
    total_chunks INTEGER NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_embedding_jobs_state ON embedding_jobs (state, created_at);
