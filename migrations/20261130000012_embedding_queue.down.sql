DROP TABLE IF EXISTS embedding_jobs;
-- A chunk still waiting for its vector cannot satisfy NOT NULL again.
DELETE FROM book_chunks WHERE embedding IS NULL;
DROP INDEX IF EXISTS idx_book_chunks_text_digest;
ALTER TABLE book_chunks DROP COLUMN IF EXISTS text_digest;
ALTER TABLE book_chunks ALTER COLUMN embedding SET NOT NULL;
