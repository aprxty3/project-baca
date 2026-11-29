//! The queue of books whose passage vectors come from the external runner
//! (ADR-52): a cheap summary for its watcher and one lease per book, so two
//! runners never work on the same book.

use chrono::{DateTime, Utc};
use sea_orm::{
    DatabaseBackend, DatabaseConnection, DbErr, FromQueryResult, Statement, TransactionTrait, Value,
};
use shared::AppError;
use uuid::Uuid;

/// Minutes a lease holds without a heartbeat.
pub const LEASE_TTL_MINUTES: i32 = 15;
/// Most passages one lease hands out.
pub const MAX_SLICE: u64 = 512;
/// Leases a book may end in an error or abandon before the runner stops
/// taking it; the fallback embeds it then.
pub const MAX_ATTEMPTS: i32 = 3;

fn statement(sql: &str, values: impl IntoIterator<Item = Value>) -> Statement {
    Statement::from_sql_and_values(DatabaseBackend::Postgres, sql, values)
}

fn failed(context: &'static str) -> impl Fn(DbErr) -> AppError {
    move |e| AppError::Database(format!("{context}: {e}"))
}

/// Books a runner could lease now, and how long the oldest has waited.
#[derive(Debug, Clone, Copy, PartialEq, Eq, FromQueryResult)]
pub struct PendingSummary {
    pub pending_books: i64,
    pub oldest_minutes: i64,
}

/// One book's slice of passages, held by one runner until `leased_until`.
#[derive(Debug, Clone, PartialEq)]
pub struct Lease {
    pub lease_id: Uuid,
    pub book_id: Uuid,
    pub model: String,
    pub leased_until: DateTime<Utc>,
    /// `(digest, text)` of distinct passages still without a vector.
    pub chunks: Vec<(String, String)>,
}

/// Counts the same books [`lease_next`] would hand out, so a watcher starts
/// a paid session only when there is work it can take.
pub async fn pending_summary(db: &DatabaseConnection) -> Result<PendingSummary, AppError> {
    let sql = r#"
        SELECT count(*) AS pending_books,
               COALESCE(EXTRACT(EPOCH FROM NOW() - min(j.created_at)) / 60, 0)::bigint AS oldest_minutes
        FROM embedding_jobs j JOIN books b ON b.id = j.book_id
        WHERE j.state = 'pending' AND b.status = 'processing' AND j.attempts < $1
          AND (j.leased_until IS NULL OR j.leased_until < NOW())
    "#;
    PendingSummary::find_by_statement(statement(sql, [MAX_ATTEMPTS.into()]))
        .one(db)
        .await
        .map_err(failed("Failed to summarise the embedding queue"))?
        .ok_or_else(|| AppError::Internal("Embedding queue summary returned no row".to_string()))
}

/// Leases the oldest waiting book to `runner` with up to `max_chunks`
/// distinct passages (at most [`MAX_SLICE`]). `SKIP LOCKED` hands two runners
/// asking at once two different books. A lease left to expire without a
/// release (the runner died) counts as an attempt when the book is taken
/// again; a released one does not.
pub async fn lease_next(
    db: &DatabaseConnection,
    runner: &str,
    max_chunks: u64,
) -> Result<Option<Lease>, AppError> {
    #[derive(FromQueryResult)]
    struct Leased {
        book_id: Uuid,
        lease_id: Uuid,
        model: String,
        leased_until: DateTime<Utc>,
    }
    #[derive(FromQueryResult)]
    struct Passage {
        text_digest: String,
        chunk_text: String,
    }

    let lease = r#"
        WITH next AS (
            SELECT j.book_id FROM embedding_jobs j JOIN books b ON b.id = j.book_id
            WHERE j.state = 'pending' AND b.status = 'processing' AND j.attempts < $3
              AND (j.leased_until IS NULL OR j.leased_until < NOW())
            ORDER BY j.created_at
            FOR UPDATE OF j SKIP LOCKED
            LIMIT 1)
        UPDATE embedding_jobs j
           SET attempts = j.attempts + CASE WHEN j.lease_id IS NULL THEN 0 ELSE 1 END,
               lease_id = gen_random_uuid(), runner = $1,
               leased_until = NOW() + make_interval(mins => $2), heartbeat_at = NOW(),
               updated_at = NOW()
          FROM next WHERE j.book_id = next.book_id
        RETURNING j.book_id, j.lease_id, j.model, j.leased_until
    "#;
    let slice = r#"
        SELECT DISTINCT ON (text_digest) text_digest, chunk_text
        FROM book_chunks WHERE book_id = $1 AND embedding IS NULL
        ORDER BY text_digest
        LIMIT $2
    "#;
    let txn = db.begin().await.map_err(failed("Failed to open a lease"))?;
    let leased = Leased::find_by_statement(statement(
        lease,
        [runner.into(), LEASE_TTL_MINUTES.into(), MAX_ATTEMPTS.into()],
    ))
    .one(&txn)
    .await
    .map_err(failed("Failed to lease a book"))?;
    let Some(leased) = leased else {
        txn.commit()
            .await
            .map_err(failed("Failed to close a lease"))?;
        return Ok(None);
    };
    let limit = max_chunks.clamp(1, MAX_SLICE) as i64;
    let chunks =
        Passage::find_by_statement(statement(slice, [leased.book_id.into(), limit.into()]))
            .all(&txn)
            .await
            .map_err(failed("Failed to read the leased passages"))?
            .into_iter()
            .map(|p| (p.text_digest, p.chunk_text))
            .collect();
    txn.commit()
        .await
        .map_err(failed("Failed to commit a lease"))?;
    Ok(Some(Lease {
        lease_id: leased.lease_id,
        book_id: leased.book_id,
        model: leased.model,
        leased_until: leased.leased_until,
        chunks,
    }))
}
