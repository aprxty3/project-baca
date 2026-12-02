//! The queue of books whose passage vectors come from the external runner
//! (ADR-52): a cheap summary for its watcher, one lease per book so two
//! runners never work on the same book, idempotent imports, and the one
//! path that marks a book done (see [`complete_drained`]).

use chrono::{DateTime, Utc};
use sea_orm::{
    ConnectionTrait, DatabaseBackend, DatabaseConnection, DbErr, FromQueryResult, Statement,
    TransactionTrait, Value,
};
use shared::{AppError, EmbeddingJobDto};
use uuid::Uuid;

/// Minutes a lease holds without a heartbeat.
pub const LEASE_TTL_MINUTES: i32 = 15;
/// Most passages one lease hands out, and most vectors one import carries:
/// 200 vectors of 768 values in Python's float repr are about 3.4 MB of
/// JSON, inside the import's 4 MB body limit.
pub const MAX_SLICE: u64 = 200;
/// Leases a book may end in an error or abandon before the runner stops
/// taking it; the fallback embeds it then.
pub const MAX_ATTEMPTS: i32 = 3;

fn statement(sql: &str, values: impl IntoIterator<Item = Value>) -> Statement {
    Statement::from_sql_and_values(DatabaseBackend::Postgres, sql, values)
}

fn failed(context: &'static str) -> impl Fn(DbErr) -> AppError {
    move |e| AppError::Database(format!("{context}: {e}"))
}

/// Every book not done yet, oldest first, for the curator's queue view.
pub async fn list_unfinished(db: &DatabaseConnection) -> Result<Vec<EmbeddingJobDto>, AppError> {
    #[derive(FromQueryResult)]
    struct Row {
        book_id: Uuid,
        title: String,
        state: String,
        done_chunks: i32,
        total_chunks: i32,
        attempts: i32,
        last_error: Option<String>,
        runner: Option<String>,
        leased_until: Option<DateTime<Utc>>,
        heartbeat_at: Option<DateTime<Utc>>,
        created_at: DateTime<Utc>,
        stale: bool,
    }
    let sql = r#"
        SELECT j.book_id, b.title, j.state, j.done_chunks, j.total_chunks, j.attempts, j.last_error,
               j.runner, j.leased_until, j.heartbeat_at, j.created_at,
               (j.lease_id IS NOT NULL AND j.leased_until < NOW()) AS stale
        FROM embedding_jobs j JOIN books b ON b.id = j.book_id
        WHERE j.state <> 'done'
        ORDER BY j.created_at, j.book_id
    "#;
    let rows = Row::find_by_statement(statement(sql, []))
        .all(db)
        .await
        .map_err(failed("Failed to list the embedding queue"))?;
    Ok(rows
        .into_iter()
        .map(|r| EmbeddingJobDto {
            book_id: r.book_id,
            title: r.title,
            state: r.state,
            done_chunks: r.done_chunks,
            total_chunks: r.total_chunks,
            attempts: r.attempts,
            last_error: r.last_error,
            runner: r.runner,
            leased_until: r.leased_until,
            heartbeat_at: r.heartbeat_at,
            created_at: r.created_at,
            stale: r.stale,
        })
        .collect())
}

/// Hands a waiting book to the server's own embedder: its row turns
/// `fallback` and `queue_local_job(book_id, storage_path)` queues the job
/// that embeds it, before the commit, so a queue failure leaves the book
/// waiting. A book the runner holds a live lease on is `Conflict`; one that
/// does not wait is `NotFound`. Returns the queued job id.
pub async fn fall_back<F: Future<Output = Result<String, AppError>>>(
    db: &DatabaseConnection,
    book_id: Uuid,
    queue_local_job: impl Fn(Uuid, String) -> F,
) -> Result<String, AppError> {
    #[derive(FromQueryResult)]
    struct Waiting {
        storage_path: String,
        leased: bool,
    }
    let waiting = r#"
        SELECT j.storage_path, (j.lease_id IS NOT NULL AND j.leased_until > NOW()) AS leased
        FROM embedding_jobs j JOIN books b ON b.id = j.book_id
        WHERE j.book_id = $1 AND j.state = 'pending' AND b.status = 'processing'
        FOR UPDATE OF j
    "#;
    let fallback = r#"
        UPDATE embedding_jobs SET state = 'fallback', lease_id = NULL, leased_until = NULL, updated_at = NOW()
        WHERE book_id = $1
    "#;
    let txn = db
        .begin()
        .await
        .map_err(failed("Failed to open a fallback"))?;
    let row = Waiting::find_by_statement(statement(waiting, [book_id.into()]))
        .one(&txn)
        .await
        .map_err(failed("Failed to read the embedding job"))?
        .ok_or_else(|| {
            AppError::NotFound("This book does not wait for passage vectors".to_string())
        })?;
    if row.leased {
        return Err(AppError::Conflict(
            "The runner is embedding this book; try again once its lease ends".to_string(),
        ));
    }
    txn.execute_raw(statement(fallback, [book_id.into()]))
        .await
        .map_err(failed("Failed to mark the fallback"))?;
    let job_id = queue_local_job(book_id, row.storage_path).await?;
    txn.commit()
        .await
        .map_err(failed("Failed to commit a fallback"))?;
    Ok(job_id)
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

/// Counts the books [`lease_next`] would hand out or complete, so a watcher
/// starts a paid session only when there is work it can take.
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
/// again; a released one does not. A book with no passage left is never
/// leased: it is completed first (see [`complete_drained`]), without an
/// attempt, and the lease goes to the next book.
pub async fn lease_next<F: Future<Output = Result<String, AppError>>>(
    db: &DatabaseConnection,
    runner: &str,
    max_chunks: u64,
    queue_finishing_job: impl Fn(Uuid, String) -> F,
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
              AND EXISTS (SELECT 1 FROM book_chunks c WHERE c.book_id = j.book_id AND c.embedding IS NULL)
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
    complete_drained(&txn, None, &queue_finishing_job).await?;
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

/// What one import did with each digest it carried.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct StoreOutcome {
    /// Digests whose waiting passages took the vector now.
    pub updated: u64,
    /// Digests of this book that already had their vector.
    pub already: u64,
    /// Digests this book does not have; nothing was written for them.
    pub unknown: u64,
}

fn vector_literal(vector: &[f32]) -> String {
    let values: Vec<String> = vector.iter().map(f32::to_string).collect();
    format!("[{}]", values.join(","))
}

/// Writes imported vectors into every passage, in any book, that waits for
/// the same digest, and never over a vector already stored, so a repeated
/// import changes nothing. Only digests of `book_id` are written, and only
/// when `model` is the one the book waits for. The vectors themselves are
/// checked by the caller. A book this import leaves with no passage and no
/// live lease, another edition sharing the digests or this book after its
/// lease ran out, is completed here (see [`complete_drained`]): no release
/// would come for it.
pub async fn store_vectors<F: Future<Output = Result<String, AppError>>>(
    db: &DatabaseConnection,
    book_id: Uuid,
    model: &str,
    items: &[(String, Vec<f32>)],
    queue_finishing_job: impl Fn(Uuid, String) -> F,
) -> Result<StoreOutcome, AppError> {
    #[derive(FromQueryResult)]
    struct Waiting {
        model: String,
    }
    #[derive(FromQueryResult)]
    struct Found {
        found: bool,
    }
    #[derive(FromQueryResult)]
    struct Filled {
        book_id: Uuid,
    }

    let fill = r#"
        UPDATE book_chunks SET embedding = $1::vector
        WHERE text_digest = $2 AND embedding IS NULL
          AND EXISTS (SELECT 1 FROM book_chunks WHERE book_id = $3 AND text_digest = $2)
        RETURNING book_id
    "#;
    let in_book = "SELECT EXISTS (SELECT 1 FROM book_chunks WHERE book_id = $1 AND text_digest = $2) AS found";
    let progress = r#"
        UPDATE embedding_jobs SET updated_at = NOW(), done_chunks = (
            SELECT count(DISTINCT text_digest) FROM book_chunks
            WHERE book_id = $1 AND embedding IS NOT NULL)
        WHERE book_id = $1
    "#;

    let txn = db
        .begin()
        .await
        .map_err(failed("Failed to open an import"))?;
    let waiting = Waiting::find_by_statement(statement(
        "SELECT model FROM embedding_jobs WHERE book_id = $1",
        [book_id.into()],
    ))
    .one(&txn)
    .await
    .map_err(failed("Failed to read the embedding job"))?
    .ok_or_else(|| AppError::NotFound("This book does not wait for passage vectors".to_string()))?;
    if waiting.model != model {
        return Err(AppError::Conflict(format!(
            "This book waits for vectors of {}, not {model}",
            waiting.model
        )));
    }

    // One order for every import, so two that share digests lock the same
    // rows in the same order and never deadlock.
    let mut sorted: Vec<&(String, Vec<f32>)> = items.iter().collect();
    sorted.sort_by(|a, b| a.0.cmp(&b.0));
    let mut outcome = StoreOutcome::default();
    let mut filled_books: Vec<Uuid> = Vec::new();
    for (digest, vector) in sorted {
        let filled = Filled::find_by_statement(statement(
            fill,
            [
                vector_literal(vector).into(),
                digest.as_str().into(),
                book_id.into(),
            ],
        ))
        .all(&txn)
        .await
        .map_err(failed("Failed to store a passage vector"))?;
        if !filled.is_empty() {
            outcome.updated += 1;
            filled_books.extend(filled.into_iter().map(|row| row.book_id));
            continue;
        }
        let known =
            Found::find_by_statement(statement(in_book, [book_id.into(), digest.as_str().into()]))
                .one(&txn)
                .await
                .map_err(failed("Failed to look up a digest"))?
                .is_some_and(|row| row.found);
        if known {
            outcome.already += 1;
        } else {
            outcome.unknown += 1;
        }
    }
    txn.execute_raw(statement(progress, [book_id.into()]))
        .await
        .map_err(failed("Failed to count the stored vectors"))?;
    filled_books.sort_unstable();
    filled_books.dedup();
    for filled in filled_books {
        complete_drained(&txn, Some(filled), &queue_finishing_job).await?;
    }
    txn.commit()
        .await
        .map_err(failed("Failed to commit an import"))?;
    Ok(outcome)
}

/// Marks done each waiting book (only `book` when given) that has no
/// passage left and no live lease, and queues its finishing job before the
/// caller commits. Release completes a book this way, and so do an import
/// and a lease for a book no release will come for: one whose last passages
/// another book's import filled, or whose completing release failed until
/// its lease ran out. No attempt is counted. If queueing fails the error
/// rolls the caller's transaction back (503 at the route) and the book
/// stays waiting. A row another transaction holds is skipped, so this never
/// waits on a lease or an import; the next lease completes what it skipped.
async fn complete_drained<F: Future<Output = Result<String, AppError>>>(
    txn: &impl ConnectionTrait,
    book: Option<Uuid>,
    queue_finishing_job: &impl Fn(Uuid, String) -> F,
) -> Result<Vec<(Uuid, String)>, AppError> {
    #[derive(FromQueryResult)]
    struct Drained {
        book_id: Uuid,
        storage_path: String,
    }
    let sql = r#"
        WITH drained AS (
            SELECT j.book_id FROM embedding_jobs j JOIN books b ON b.id = j.book_id
            WHERE j.state = 'pending' AND b.status = 'processing'
              AND ($1::uuid IS NULL OR j.book_id = $1)
              AND (j.leased_until IS NULL OR j.leased_until < NOW())
              AND NOT EXISTS (SELECT 1 FROM book_chunks c WHERE c.book_id = j.book_id AND c.embedding IS NULL)
            FOR UPDATE OF j SKIP LOCKED)
        UPDATE embedding_jobs j SET state = 'done', updated_at = NOW()
          FROM drained WHERE j.book_id = drained.book_id
        RETURNING j.book_id, j.storage_path
    "#;
    let drained = Drained::find_by_statement(statement(sql, [book.into()]))
        .all(txn)
        .await
        .map_err(failed("Failed to complete the embedded books"))?;
    let mut completed = Vec::with_capacity(drained.len());
    for row in drained {
        let job_id = queue_finishing_job(row.book_id, row.storage_path).await?;
        tracing::info!(target: "infra::embedding", event = "embedding.book.completed", book_id = %row.book_id, %job_id, "Every passage vector in; finishing job queued");
        completed.push((row.book_id, job_id));
    }
    Ok(completed)
}

/// One passage of `book_id` among `digests`, picked at random and one still
/// waiting when there is one, for the server to embed itself and compare
/// with the import: `(digest, text)`, or `None` when the book has none of
/// them. `digests` are validated hex, so a comma joins them safely.
pub async fn spot_check_passage(
    db: &DatabaseConnection,
    book_id: Uuid,
    digests: &[&str],
) -> Result<Option<(String, String)>, AppError> {
    #[derive(FromQueryResult)]
    struct Passage {
        text_digest: String,
        chunk_text: String,
    }
    let sql = r#"
        SELECT text_digest, chunk_text FROM book_chunks
        WHERE book_id = $1 AND text_digest = ANY(string_to_array($2, ','))
        ORDER BY embedding IS NOT NULL, random()
        LIMIT 1
    "#;
    Ok(
        Passage::find_by_statement(statement(sql, [book_id.into(), digests.join(",").into()]))
            .one(db)
            .await
            .map_err(failed("Failed to pick a passage to check"))?
            .map(|p| (p.text_digest, p.chunk_text)),
    )
}

/// Keeps a live lease for another [`LEASE_TTL_MINUTES`]. A lease that has
/// expired, or whose book left the queue, is lost: `Conflict`. `done` is the
/// runner's own count, logged only; the stored count comes from imports.
pub async fn extend_lease(
    db: &DatabaseConnection,
    lease_id: Uuid,
    done: i32,
) -> Result<DateTime<Utc>, AppError> {
    #[derive(FromQueryResult)]
    struct Extended {
        book_id: Uuid,
        leased_until: DateTime<Utc>,
    }
    let sql = r#"
        UPDATE embedding_jobs
           SET leased_until = NOW() + make_interval(mins => $2), heartbeat_at = NOW(), updated_at = NOW()
         WHERE lease_id = $1 AND leased_until > NOW() AND state = 'pending'
        RETURNING book_id, leased_until
    "#;
    let extended =
        Extended::find_by_statement(statement(sql, [lease_id.into(), LEASE_TTL_MINUTES.into()]))
            .one(db)
            .await
            .map_err(failed("Failed to extend a lease"))?
            .ok_or_else(|| AppError::Conflict("Lease lost; lease the book again".to_string()))?;
    tracing::info!(target: "infra::embedding", event = "embedding.lease.extended", %lease_id, book_id = %extended.book_id, done, "Embedding lease extended");
    Ok(extended.leased_until)
}

/// What a release left behind.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReleaseOutcome {
    /// Every passage of the book has its vector; the book is done now, only
    /// this release saw it so, and `job_id` finishes its ingestion.
    Complete {
        book_id: Uuid,
        job_id: String,
        attempts: i32,
    },
    /// Passages still wait; `attempts` counts the leases that ended badly.
    Open { remaining: i64, attempts: i32 },
}

/// Gives a lease back, with the runner's error if its slice failed (an
/// attempt). The release that finds no passage left completes the book
/// through [`complete_drained`], which calls
/// `queue_finishing_job(book_id, storage_path)` before it commits: if that
/// fails, nothing changes and the lease stays for the runner's retry. The
/// row lock the release takes makes a second release of the same lease wait
/// and then find nothing, so only one ever sees `Complete`.
pub async fn release_lease<F: Future<Output = Result<String, AppError>>>(
    db: &DatabaseConnection,
    lease_id: Uuid,
    error: Option<&str>,
    queue_finishing_job: impl Fn(Uuid, String) -> F,
) -> Result<ReleaseOutcome, AppError> {
    #[derive(FromQueryResult)]
    struct Released {
        book_id: Uuid,
        attempts: i32,
    }
    #[derive(FromQueryResult)]
    struct Remaining {
        remaining: i64,
    }
    let release = r#"
        UPDATE embedding_jobs
           SET lease_id = NULL, leased_until = NULL,
               attempts = attempts + CASE WHEN $2::text IS NULL THEN 0 ELSE 1 END,
               last_error = COALESCE(left($2::text, 500), last_error), updated_at = NOW()
         WHERE lease_id = $1
        RETURNING book_id, attempts
    "#;
    let waiting =
        "SELECT count(*) AS remaining FROM book_chunks WHERE book_id = $1 AND embedding IS NULL";

    let txn = db
        .begin()
        .await
        .map_err(failed("Failed to open a release"))?;
    let released = Released::find_by_statement(statement(
        release,
        [lease_id.into(), error.map(str::to_string).into()],
    ))
    .one(&txn)
    .await
    .map_err(failed("Failed to release a lease"))?
    .ok_or_else(|| AppError::NotFound("Lease not found".to_string()))?;
    let completed = complete_drained(&txn, Some(released.book_id), &queue_finishing_job).await?;
    let outcome = match completed.into_iter().next() {
        Some((book_id, job_id)) => ReleaseOutcome::Complete {
            book_id,
            job_id,
            attempts: released.attempts,
        },
        None => ReleaseOutcome::Open {
            remaining: Remaining::find_by_statement(statement(waiting, [released.book_id.into()]))
                .one(&txn)
                .await
                .map_err(failed("Failed to count the waiting passages"))?
                .map_or(0, |row| row.remaining),
            attempts: released.attempts,
        },
    };
    txn.commit()
        .await
        .map_err(failed("Failed to commit a release"))?;
    Ok(outcome)
}
