//! The embedding queue against Postgres: leases, idempotent imports, and the
//! release that finishes a book once.
//!
//! `lease_next` takes the oldest waiting book in the whole database while
//! these tests run in parallel, so every lease is taken inside
//! `embedding_leases_end_to_end`, and every other book this binary queues
//! has spent its attempts, which no lease takes.

use crate::common::{self, TestHarness};
use crate::internal_embedding_test::{bearer, runner_call, runner_harness};

use axum::http::StatusCode;
use infra::entities::{book_chunks, chapters, embedding_jobs};
use infra::repositories::embedding_repository::{
    MAX_ATTEMPTS, ReleaseOutcome, StoreOutcome, extend_lease, lease_next, pending_summary,
    release_lease, store_vectors,
};
use sea_orm::{ActiveModelTrait, ConnectionTrait, DatabaseConnection, Set, Statement};
use shared::AppError;
use uuid::Uuid;

pub(crate) const MODEL: &str = "probe-model@rev/onnx/model.onnx";

pub(crate) fn unit(hot: usize) -> Vec<f32> {
    let mut v = vec![0.0f32; 768];
    v[hot] = 1.0;
    v
}

/// A book in `status` whose passages `texts` wait for their vectors, held
/// by `lease` (id and end) from the moment its queue row exists, so no
/// parallel lease can take it first.
pub(crate) async fn waiting_book(
    harness: &TestHarness,
    status: &str,
    texts: &[String],
    attempts: i32,
    lease: Option<(Uuid, chrono::DateTime<chrono::Utc>)>,
) -> Uuid {
    let db = &harness.state.db;
    let book_id = common::seed_book(harness, status).await;
    let chapter_id = Uuid::new_v4();
    chapters::ActiveModel {
        id: Set(chapter_id),
        book_id: Set(book_id),
        chapter_number: Set(1),
        title: Set("Probe".to_string()),
        word_count: Set(10),
        html_content: Set("<p>probe</p>".to_string()),
        created_at: Set(chrono::Utc::now().into()),
    }
    .insert(db)
    .await
    .expect("seed chapter");
    for (index, text) in texts.iter().enumerate() {
        book_chunks::ActiveModel {
            id: Set(Uuid::new_v4()),
            book_id: Set(book_id),
            chapter_id: Set(chapter_id),
            chunk_index: Set(index as i32),
            chunk_text: Set(text.clone()),
            cfi_range: Set(None),
            embedding: Set(None),
            text_digest: Set(Some(common::text_digest(text))),
            created_at: Set(chrono::Utc::now().into()),
        }
        .insert(db)
        .await
        .expect("seed waiting chunk");
    }
    let now = chrono::Utc::now();
    embedding_jobs::ActiveModel {
        book_id: Set(book_id),
        job_id: Set("probe".to_string()),
        storage_path: Set(format!("raw-epubs/{book_id}.epub")),
        model: Set(MODEL.to_string()),
        state: Set("pending".to_string()),
        lease_id: Set(lease.map(|(id, _)| id)),
        runner: Set(lease.map(|_| "probe".to_string())),
        leased_until: Set(lease.map(|(_, until)| until.into())),
        heartbeat_at: Set(None),
        done_chunks: Set(0),
        total_chunks: Set(texts.len() as i32),
        attempts: Set(attempts),
        last_error: Set(None),
        created_at: Set(now.into()),
        updated_at: Set(now.into()),
    }
    .insert(db)
    .await
    .expect("seed embedding job");
    book_id
}

/// Stands in for the Redis queue: answers with a job id naming the upload.
async fn queued(_book_id: Uuid, storage_path: String) -> Result<String, AppError> {
    Ok(format!("job for {storage_path}"))
}

/// Passages no other test, and no other run, shares.
pub(crate) fn texts(count: usize) -> Vec<String> {
    let tag = Uuid::new_v4();
    (0..count)
        .map(|i| format!("Probe passage {i} of {tag}."))
        .collect()
}

pub(crate) async fn scalar_i64(db: &DatabaseConnection, sql: &str, book_id: Uuid) -> i64 {
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            db.get_database_backend(),
            sql,
            [book_id.into()],
        ))
        .await
        .expect("query")
        .expect("one row");
    row.try_get_by_index::<i64>(0).expect("bigint")
}

pub(crate) async fn waiting_chunks(db: &DatabaseConnection, book_id: Uuid) -> i64 {
    scalar_i64(
        db,
        "SELECT count(*) FROM book_chunks WHERE book_id = $1 AND embedding IS NULL",
        book_id,
    )
    .await
}

/// `embedding_jobs.state` of a queued book.
pub(crate) async fn state_of(db: &DatabaseConnection, book_id: Uuid) -> String {
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            db.get_database_backend(),
            "SELECT state FROM embedding_jobs WHERE book_id = $1",
            [book_id.into()],
        ))
        .await
        .expect("query")
        .expect("one row");
    row.try_get_by_index::<String>(0).expect("state")
}

#[tokio::test]
async fn embedding_leases_end_to_end() {
    let harness = runner_harness().await;
    let db = &harness.state.db;
    let a = waiting_book(&harness, "processing", &texts(2), 0, None).await;
    let b = waiting_book(&harness, "processing", &texts(2), 0, None).await;
    let archived = waiting_book(&harness, "archived", &texts(1), 0, None).await;
    let spent = waiting_book(&harness, "processing", &texts(1), MAX_ATTEMPTS, None).await;
    // Every vector arrived while its lease held, but the release that would
    // have completed it failed (Redis down) until the lease ran out.
    let drained_texts = texts(1);
    let drained_lease = Uuid::new_v4();
    let until = chrono::Utc::now() + chrono::Duration::minutes(30);
    let drained = waiting_book(
        &harness,
        "processing",
        &drained_texts,
        0,
        Some((drained_lease, until)),
    )
    .await;
    let drained_items = vec![(common::text_digest(&drained_texts[0]), unit(0))];
    store_vectors(db, drained, MODEL, &drained_items, queued)
        .await
        .unwrap();
    assert_eq!(state_of(db, drained).await, "pending", "its lease holds");
    db.execute_raw(Statement::from_sql_and_values(
        db.get_database_backend(),
        "UPDATE embedding_jobs SET leased_until = NOW() - interval '1 minute' WHERE book_id = $1",
        [drained.into()],
    ))
    .await
    .expect("expire lease");
    assert_eq!(
        pending_summary(db).await.unwrap().pending_books,
        3,
        "two to lease, one to complete"
    );

    let (first, second) = tokio::join!(
        lease_next(db, "runner-a", 200, queued),
        lease_next(db, "runner-b", 200, queued)
    );
    let first = first.unwrap().expect("runner a gets a book");
    let second = second.unwrap().expect("runner b gets a book");
    assert_ne!(first.book_id, second.book_id, "one book, one runner");
    for lease in [&first, &second] {
        assert!([a, b].contains(&lease.book_id));
        assert_eq!(lease.model, MODEL);
        assert_eq!(lease.chunks.len(), 2);
        assert!(
            lease
                .chunks
                .iter()
                .all(|(d, t)| *d == common::text_digest(t))
        );
    }
    assert!(
        lease_next(db, "runner-c", 200, queued)
            .await
            .unwrap()
            .is_none(),
        "an archived book and one past its attempts are never leased"
    );
    assert_eq!(pending_summary(db).await.unwrap().pending_books, 0);
    assert_eq!(
        state_of(db, drained).await,
        "done",
        "completed by a lease, never handed out empty"
    );
    assert_eq!(
        scalar_i64(
            db,
            "SELECT attempts::bigint FROM embedding_jobs WHERE book_id = $1",
            drained
        )
        .await,
        0,
        "completing a book is not an attempt"
    );

    // The runner holding the first lease died: its lease runs out.
    db.execute_raw(Statement::from_sql_and_values(
        db.get_database_backend(),
        "UPDATE embedding_jobs SET leased_until = NOW() - interval '1 minute' WHERE book_id = $1",
        [first.book_id.into()],
    ))
    .await
    .expect("expire lease");
    assert!(matches!(
        extend_lease(db, first.lease_id, 0).await,
        Err(AppError::Conflict(_))
    ));
    // Through the route: the runner's view of the same lease.
    let lease_request = || {
        runner_call(
            "POST",
            "/leases",
            Some(&bearer()),
            serde_json::json!({ "runner": "runner-c", "max_chunks": 200 }),
        )
    };
    let (resp, again) = harness.send_json_request(lease_request()).await;
    assert_eq!(
        resp.status(),
        StatusCode::OK,
        "an expired lease frees its book: {again}"
    );
    let again = &again["data"];
    assert_eq!(again["book_id"], first.book_id.to_string());
    assert_ne!(again["lease_id"], first.lease_id.to_string());
    assert_eq!(again["model"], MODEL);
    assert_eq!(again["prefix"], infra::ai::embedding::PASSAGE_PREFIX);
    assert_eq!(again["chunks"].as_array().map(Vec::len), Some(2));
    assert_eq!(again["canaries"].as_array().map(Vec::len), Some(2));
    let again_lease: Uuid = again["lease_id"]
        .as_str()
        .and_then(|s| s.parse().ok())
        .expect("lease id");
    assert_eq!(
        harness.send_request(lease_request()).await.status(),
        StatusCode::NO_CONTENT,
        "nothing left to lease"
    );
    assert_eq!(
        scalar_i64(
            db,
            "SELECT attempts::bigint FROM embedding_jobs WHERE book_id = $1",
            first.book_id
        )
        .await,
        1,
        "an abandoned lease is an attempt"
    );
    assert!(extend_lease(db, second.lease_id, 1).await.unwrap() > chrono::Utc::now());

    let vectors: Vec<(String, Vec<f32>)> = second
        .chunks
        .iter()
        .enumerate()
        .map(|(i, (digest, _))| (digest.clone(), unit(i)))
        .collect();
    let stored = store_vectors(db, second.book_id, MODEL, &vectors, queued)
        .await
        .unwrap();
    assert_eq!(stored.updated, 2);
    assert_eq!(
        state_of(db, second.book_id).await,
        "pending",
        "a live lease is completed by its release"
    );
    let (one, other) = tokio::join!(
        release_lease(db, second.lease_id, None, queued),
        release_lease(db, second.lease_id, None, queued)
    );
    let complete: Vec<_> = [&one, &other]
        .into_iter()
        .filter(|r| matches!(r, Ok(ReleaseOutcome::Complete { .. })))
        .collect();
    assert_eq!(
        complete.len(),
        1,
        "one release finishes the book: {one:?} {other:?}"
    );
    assert!(
        [&one, &other]
            .into_iter()
            .any(|r| matches!(r, Err(AppError::NotFound(_)))),
        "the other finds its lease gone"
    );
    if let Some(Ok(ReleaseOutcome::Complete {
        book_id,
        job_id,
        attempts,
    })) = complete.first()
    {
        assert_eq!(*book_id, second.book_id);
        assert_eq!(*job_id, format!("job for raw-epubs/{book_id}.epub"));
        assert_eq!(*attempts, 0);
    }
    assert_eq!(
        scalar_i64(
            db,
            "SELECT count(*) FROM embedding_jobs WHERE book_id = $1 AND state = 'done'",
            second.book_id
        )
        .await,
        1
    );

    let failed = release_lease(db, again_lease, Some("colab exec timed out"), queued)
        .await
        .unwrap();
    assert_eq!(
        failed,
        ReleaseOutcome::Open {
            remaining: 2,
            attempts: 2
        }
    );
    for untouched in [archived, spent] {
        assert_eq!(
            scalar_i64(
                db,
                "SELECT count(*) FROM embedding_jobs WHERE book_id = $1 AND runner IS NULL",
                untouched
            )
            .await,
            1,
            "never leased"
        );
    }
    harness.cleanup().await;
}

#[tokio::test]
async fn storing_twice_changes_nothing() {
    let harness = TestHarness::new().await;
    let db = &harness.state.db;
    let passages = texts(2);
    let book = waiting_book(&harness, "processing", &passages, MAX_ATTEMPTS, None).await;
    let items: Vec<(String, Vec<f32>)> = passages
        .iter()
        .enumerate()
        .map(|(i, t)| (common::text_digest(t), unit(i)))
        .collect();

    let first = store_vectors(db, book, MODEL, &items, queued)
        .await
        .unwrap();
    assert_eq!(
        first,
        StoreOutcome {
            updated: 2,
            already: 0,
            unknown: 0
        }
    );
    let replay: Vec<(String, Vec<f32>)> = items.iter().map(|(d, _)| (d.clone(), unit(7))).collect();
    let second = store_vectors(db, book, MODEL, &replay, queued)
        .await
        .unwrap();
    assert_eq!(
        second,
        StoreOutcome {
            updated: 0,
            already: 2,
            unknown: 0
        }
    );
    assert_eq!(
        scalar_i64(
            db,
            "SELECT count(*) FROM book_chunks WHERE book_id = $1 AND (embedding::real[])[8] = 1",
            book
        )
        .await,
        0,
        "a stored vector is never overwritten"
    );
    assert_eq!(
        scalar_i64(
            db,
            "SELECT done_chunks::bigint FROM embedding_jobs WHERE book_id = $1",
            book
        )
        .await,
        2
    );
    assert!(matches!(
        store_vectors(db, book, "another-model", &items, queued).await,
        Err(AppError::Conflict(_))
    ));
    harness.cleanup().await;
}

#[tokio::test]
async fn unknown_digest_is_reported_not_written() {
    let harness = TestHarness::new().await;
    let db = &harness.state.db;
    let book = waiting_book(&harness, "processing", &texts(1), MAX_ATTEMPTS, None).await;
    let elsewhere = texts(1);
    let other = waiting_book(&harness, "processing", &elsewhere, MAX_ATTEMPTS, None).await;

    let items = vec![
        (common::text_digest(&elsewhere[0]), unit(0)),
        (common::text_digest("never stored"), unit(1)),
    ];
    let outcome = store_vectors(db, book, MODEL, &items, queued)
        .await
        .unwrap();

    assert_eq!(
        outcome,
        StoreOutcome {
            updated: 0,
            already: 0,
            unknown: 2
        }
    );
    assert_eq!(waiting_chunks(db, book).await, 1);
    assert_eq!(
        waiting_chunks(db, other).await,
        1,
        "a digest of another book is not written through this one"
    );
    harness.cleanup().await;
}

#[tokio::test]
async fn a_digest_shared_by_two_books_is_filled_once() {
    let harness = TestHarness::new().await;
    let db = &harness.state.db;
    let shared_text = texts(1);
    let first = waiting_book(&harness, "processing", &shared_text, MAX_ATTEMPTS, None).await;
    let second = waiting_book(&harness, "processing", &shared_text, MAX_ATTEMPTS, None).await;

    let items = vec![(common::text_digest(&shared_text[0]), unit(0))];
    let outcome = store_vectors(db, first, MODEL, &items, queued)
        .await
        .unwrap();

    assert_eq!(outcome.updated, 1);
    assert_eq!(waiting_chunks(db, first).await, 0);
    assert_eq!(
        waiting_chunks(db, second).await,
        0,
        "the other edition took it too"
    );
    for book in [first, second] {
        assert_eq!(
            state_of(db, book).await,
            "done",
            "no lease holds either, so no release would complete it"
        );
    }
    let again = store_vectors(db, second, MODEL, &items, queued)
        .await
        .unwrap();
    assert_eq!(again.already, 1, "and has nothing left to import");
    harness.cleanup().await;
}

#[tokio::test]
async fn imports_sharing_digests_in_opposite_orders_do_not_deadlock() {
    let harness = TestHarness::new().await;
    let db = &harness.state.db;
    let shared_texts = texts(6);
    let first = waiting_book(&harness, "processing", &shared_texts, MAX_ATTEMPTS, None).await;
    let second = waiting_book(&harness, "processing", &shared_texts, MAX_ATTEMPTS, None).await;
    let items: Vec<(String, Vec<f32>)> = shared_texts
        .iter()
        .enumerate()
        .map(|(i, t)| (common::text_digest(t), unit(i)))
        .collect();
    let reversed: Vec<(String, Vec<f32>)> = items.iter().rev().cloned().collect();

    let (one, other) = tokio::join!(
        store_vectors(db, first, MODEL, &items, queued),
        store_vectors(db, second, MODEL, &reversed, queued)
    );

    let (one, other) = (one.expect("first import"), other.expect("second import"));
    assert_eq!(one.updated + other.updated, 6, "{one:?} {other:?}");
    assert_eq!(
        waiting_chunks(db, first).await + waiting_chunks(db, second).await,
        0
    );
    harness.cleanup().await;
}

/// A book handed to the fallback is the worker's: the runner's late lease
/// is gone, its late import completes and queues nothing, and a queue that
/// fails leaves the book waiting as it was.
#[tokio::test]
async fn a_late_runner_cannot_undo_the_fallback() {
    use infra::repositories::embedding_repository::fall_back;
    let harness = TestHarness::new().await;
    let db = &harness.state.db;
    let lease = Uuid::new_v4();
    let ran_out = chrono::Utc::now() - chrono::Duration::minutes(1);
    let book_texts = texts(2);
    let book = waiting_book(
        &harness,
        "processing",
        &book_texts,
        MAX_ATTEMPTS,
        Some((lease, ran_out)),
    )
    .await;

    let refused = fall_back(db, book, |_, _| async {
        Err::<String, _>(AppError::ServiceUnavailable { retry_after: 5 })
    })
    .await;
    assert!(matches!(refused, Err(AppError::ServiceUnavailable { .. })));
    assert_eq!(
        state_of(db, book).await,
        "pending",
        "nothing changes without the job"
    );

    let job = fall_back(db, book, queued).await.unwrap();
    assert_eq!(job, format!("job for raw-epubs/{book}.epub"));
    assert_eq!(state_of(db, book).await, "fallback");
    assert!(matches!(
        fall_back(db, book, queued).await,
        Err(AppError::NotFound(_))
    ));

    assert!(matches!(
        extend_lease(db, lease, 1).await,
        Err(AppError::Conflict(_))
    ));
    assert!(matches!(
        release_lease(db, lease, None, queued).await,
        Err(AppError::NotFound(_))
    ));
    let items: Vec<(String, Vec<f32>)> = book_texts
        .iter()
        .map(|t| (common::text_digest(t), unit(1)))
        .collect();
    let never =
        |_: Uuid, _: String| async { panic!("a fallback book is never completed by an import") };
    let outcome = store_vectors(db, book, MODEL, &items, never).await.unwrap();
    assert_eq!(outcome.unknown, 0);
    assert_eq!(state_of(db, book).await, "fallback");
    harness.cleanup().await;
}
