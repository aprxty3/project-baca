//! The internal embedding routes at the trust boundary: the runner token,
//! the checks on every imported vector, the canaries, and the finishing job.
//!
//! No test here leases through `POST /leases` (see `embedding_queue_test`):
//! each book is leased by SQL, so it is never the oldest waiting book
//! another test's lease could take.

use crate::common::{self, LogCapture, TestHarness};
use crate::embedding_queue_test::{MODEL, texts, unit, waiting_book, waiting_chunks};
use server::routes::internal_embedding::CANARY_TEXTS;

use axum::body::Body;
use axum::http::{Request, StatusCode, header};
use infra::repositories::embedding_repository::MAX_ATTEMPTS;
use redis::AsyncCommands;
use sea_orm::{ConnectionTrait, Statement};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use uuid::Uuid;

pub(crate) const RUNNER_TOKEN: &str = "probe-runner-token-0123456789abcdef";
const BASE: &str = "/api/v1/internal/embedding";

/// A harness whose server knows the hash of [`RUNNER_TOKEN`].
pub(crate) async fn runner_harness() -> TestHarness {
    TestHarness::with_config(|c| {
        c.ai.runner_token_sha256 = Some(Sha256::digest(RUNNER_TOKEN.as_bytes()).into())
    })
    .await
}

pub(crate) fn runner_call(
    method: &str,
    path: &str,
    auth: Option<&str>,
    body: Value,
) -> Request<Body> {
    let mut builder = Request::builder()
        .method(method)
        .uri(format!("{BASE}{path}"))
        .header(header::CONTENT_TYPE, "application/json");
    if let Some(auth) = auth {
        builder = builder.header(header::AUTHORIZATION, auth);
    }
    builder.body(Body::from(body.to_string())).unwrap()
}

pub(crate) fn bearer() -> String {
    format!("Bearer {RUNNER_TOKEN}")
}

/// A waiting book leased to a runner until `minutes` from now (negative:
/// already expired). Returns the book and its lease.
async fn leased_book(
    harness: &TestHarness,
    passages: &[String],
    minutes: i64,
    attempts: i32,
) -> (Uuid, Uuid) {
    let lease = Uuid::new_v4();
    let until = chrono::Utc::now() + chrono::Duration::minutes(minutes);
    let book = waiting_book(
        harness,
        "processing",
        passages,
        attempts,
        Some((lease, until)),
    )
    .await;
    (book, lease)
}

/// The server's own vectors of `texts`, as an honest runner would send them.
async fn embedded(harness: &TestHarness, texts: &[String]) -> Vec<Vec<f32>> {
    harness
        .state
        .embedding
        .embed_passages(texts)
        .await
        .expect("mock embeds")
}

async fn canaries(harness: &TestHarness) -> Vec<Vec<f32>> {
    let texts: Vec<String> = CANARY_TEXTS.iter().map(|t| t.to_string()).collect();
    embedded(harness, &texts).await
}

async fn import_body(harness: &TestHarness, passages: &[String]) -> Value {
    let vectors: Vec<Value> = passages
        .iter()
        .zip(embedded(harness, passages).await)
        .map(|(t, v)| json!({ "digest": common::text_digest(t), "embedding": v }))
        .collect();
    json!({ "model": MODEL, "vectors": vectors, "canaries": canaries(harness).await })
}

async fn job_state(harness: &TestHarness, book: Uuid) -> (String, Option<Uuid>) {
    let db = &harness.state.db;
    let row = db
        .query_one_raw(Statement::from_sql_and_values(
            db.get_database_backend(),
            "SELECT state, lease_id FROM embedding_jobs WHERE book_id = $1",
            [book.into()],
        ))
        .await
        .expect("query")
        .expect("row");
    (
        row.try_get_by_index(0).expect("state"),
        row.try_get_by_index(1).expect("lease"),
    )
}

/// Ingestion stream entries queued for `book`.
async fn queued_jobs(harness: &TestHarness, book: Uuid) -> usize {
    let mut redis = harness.state.get_redis_conn().await.expect("redis");
    let reply: redis::streams::StreamRangeReply = redis
        .xrevrange_count(infra::INGESTION_STREAM, "+", "-", 1000)
        .await
        .expect("xrevrange");
    reply
        .ids
        .iter()
        .filter(|e| e.get::<String>("book_id").as_deref() == Some(book.to_string().as_str()))
        .count()
}

#[tokio::test]
async fn internal_routes_do_not_exist_without_a_runner_token() {
    let harness = TestHarness::with_config(|c| c.ai.runner_token_sha256 = None).await;
    let id = Uuid::new_v4();
    for (method, path) in [
        ("GET", "/pending".to_string()),
        ("POST", "/leases".to_string()),
        ("POST", format!("/leases/{id}/heartbeat")),
        ("POST", format!("/leases/{id}/release")),
        ("POST", format!("/books/{id}/vectors")),
    ] {
        let (resp, body) = harness
            .send_json_request(runner_call(method, &path, Some(&bearer()), json!({})))
            .await;
        assert_eq!(resp.status(), StatusCode::NOT_FOUND, "{method} {path}");
        assert_eq!(body["error"]["code"], "NOT_FOUND", "{method} {path}");
    }
    harness.cleanup().await;
}

#[tokio::test]
async fn a_missing_or_wrong_runner_token_is_refused_and_logged() {
    let harness = runner_harness().await;
    let logs = LogCapture::start();
    for auth in [
        None,
        Some("Bearer not-the-runner-token".to_string()),
        Some(format!("Basic {RUNNER_TOKEN}")),
        Some(RUNNER_TOKEN.to_string()),
    ] {
        let (resp, body) = harness
            .send_json_request(runner_call("GET", "/pending", auth.as_deref(), json!({})))
            .await;
        assert_eq!(resp.status(), StatusCode::UNAUTHORIZED, "{auth:?}");
        assert_eq!(body["error"]["code"], "UNAUTHORIZED");
    }
    assert_eq!(logs.events("runner.auth.denied").len(), 4);
    assert!(
        !logs.text().contains(RUNNER_TOKEN),
        "the token never reaches a log"
    );

    let (resp, body) = harness
        .send_json_request(runner_call("GET", "/pending", Some(&bearer()), json!({})))
        .await;
    assert_eq!(resp.status(), StatusCode::OK);
    assert!(body["data"]["pending_books"].is_i64());
    assert!(!logs.text().contains(RUNNER_TOKEN));
    harness.cleanup().await;
}

/// Config refuses the hash of an empty token; the middleware refuses an
/// empty token whatever hash it was given.
#[tokio::test]
async fn an_empty_bearer_token_is_refused_even_against_its_own_hash() {
    let harness =
        TestHarness::with_config(|c| c.ai.runner_token_sha256 = Some(Sha256::digest(b"").into()))
            .await;
    let (resp, body) = harness
        .send_json_request(runner_call("GET", "/pending", Some("Bearer "), json!({})))
        .await;
    assert_eq!(resp.status(), StatusCode::UNAUTHORIZED, "{body}");
    harness.cleanup().await;
}

#[tokio::test]
async fn invalid_vectors_are_refused_before_anything_is_stored() {
    let harness = runner_harness().await;
    let passages = texts(1);
    let (book, _) = leased_book(&harness, &passages, 30, 0).await;
    let path = format!("/books/{book}/vectors");
    let digest = common::text_digest(&passages[0]);
    let with = |vectors: Value, canaries: Value| json!({ "model": MODEL, "vectors": vectors, "canaries": canaries });
    let canaries = json!([unit(0), unit(0)]);
    let mut long = unit(0);
    long[0] = 2.0;
    let short: Vec<f32> = unit(0)[..767].to_vec();
    let many: Vec<Value> = (0..201)
        .map(|_| json!({ "digest": digest, "embedding": [] }))
        .collect();

    for (case, body) in [
        (
            "767 values",
            with(
                json!([{ "digest": digest, "embedding": short }]),
                canaries.clone(),
            ),
        ),
        (
            "norm 2",
            with(
                json!([{ "digest": digest, "embedding": long }]),
                canaries.clone(),
            ),
        ),
        (
            "upper-case digest",
            with(
                json!([{ "digest": digest.to_uppercase(), "embedding": unit(1) }]),
                canaries.clone(),
            ),
        ),
        ("no vectors", with(json!([]), canaries.clone())),
        ("201 vectors", with(json!(many), canaries.clone())),
        (
            "one canary",
            with(
                json!([{ "digest": digest, "embedding": unit(1) }]),
                json!([unit(0)]),
            ),
        ),
        (
            "a canary off the unit sphere",
            with(
                json!([{ "digest": digest, "embedding": unit(1) }]),
                json!([long, unit(0)]),
            ),
        ),
    ] {
        let (resp, body) = harness
            .send_json_request(runner_call("POST", &path, Some(&bearer()), body))
            .await;
        assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{case}: {body}");
        assert_eq!(body["error"]["code"], "VALIDATION_FAILED", "{case}");
    }

    let oversized = format!(
        r#"{{"model":"{}","vectors":[],"canaries":[]}}"#,
        "m".repeat(4 * 1024 * 1024 + 1)
    );
    let req = Request::builder()
        .method("POST")
        .uri(format!("{BASE}{path}"))
        .header(header::CONTENT_TYPE, "application/json")
        .header(header::AUTHORIZATION, bearer())
        .body(Body::from(oversized))
        .unwrap();
    assert_eq!(
        harness.send_request(req).await.status(),
        StatusCode::PAYLOAD_TOO_LARGE
    );
    assert_eq!(
        waiting_chunks(&harness.state.db, book).await,
        1,
        "nothing stored"
    );
    harness.cleanup().await;
}

#[tokio::test]
async fn drifted_canaries_refuse_the_whole_import() {
    let harness = runner_harness().await;
    let passages = texts(2);
    let (book, _) = leased_book(&harness, &passages, 30, 0).await;
    let mut body = import_body(&harness, &passages).await;
    body["canaries"][0] = json!(unit(5));

    let (resp, answer) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/books/{book}/vectors"),
            Some(&bearer()),
            body,
        ))
        .await;

    assert_eq!(resp.status(), StatusCode::UNPROCESSABLE_ENTITY, "{answer}");
    assert_eq!(answer["error"]["code"], "CANARY_MISMATCH");
    assert_eq!(
        waiting_chunks(&harness.state.db, book).await,
        2,
        "no row changed"
    );
    harness.cleanup().await;
}

#[tokio::test]
async fn a_book_whose_vectors_all_arrive_gets_one_finishing_job() {
    let harness = runner_harness().await;
    harness
        .live_only()
        .await
        .expect("live Postgres + Redis required (db-up)");
    let passages = texts(2);
    let (book, lease) = leased_book(&harness, &passages, 30, 0).await;

    let (resp, beat) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/leases/{lease}/heartbeat"),
            Some(&bearer()),
            json!({ "done": 0 }),
        ))
        .await;
    assert_eq!(resp.status(), StatusCode::OK, "{beat}");
    let (resp, imported) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/books/{book}/vectors"),
            Some(&bearer()),
            import_body(&harness, &passages).await,
        ))
        .await;
    assert_eq!(resp.status(), StatusCode::OK, "{imported}");
    assert_eq!(
        imported["data"],
        json!({ "updated": 2, "already": 0, "unknown": 0 })
    );

    let (resp, released) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/leases/{lease}/release"),
            Some(&bearer()),
            json!({}),
        ))
        .await;
    assert_eq!(resp.status(), StatusCode::OK, "{released}");
    assert_eq!(
        released["data"],
        json!({ "complete": true, "remaining": 0, "attempts": 0 })
    );
    assert_eq!(
        queued_jobs(&harness, book).await,
        1,
        "one job finishes the book"
    );
    assert_eq!(job_state(&harness, book).await, ("done".to_string(), None));

    let (resp, _) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/leases/{lease}/release"),
            Some(&bearer()),
            json!({}),
        ))
        .await;
    assert_eq!(
        resp.status(),
        StatusCode::NOT_FOUND,
        "a repeated release finds nothing"
    );
    assert_eq!(queued_jobs(&harness, book).await, 1);
    harness.cleanup().await;
}

#[tokio::test]
async fn a_lost_lease_cannot_be_kept() {
    let harness = runner_harness().await;
    let (_, lease) = leased_book(&harness, &texts(1), -1, MAX_ATTEMPTS).await;

    let (resp, body) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/leases/{lease}/heartbeat"),
            Some(&bearer()),
            json!({ "done": 3 }),
        ))
        .await;

    assert_eq!(resp.status(), StatusCode::CONFLICT, "{body}");
    assert_eq!(body["error"]["code"], "CONFLICT");
    harness.cleanup().await;
}

/// The release that completes a book cannot queue its finishing job while
/// Redis is down: it answers 503 and leaves the book waiting with its lease,
/// and the retry once Redis is back completes it.
#[tokio::test]
async fn a_release_without_redis_keeps_the_lease_for_the_retry() {
    let base = infra::AppConfig::from_env().unwrap_or_default();
    let mut relay = common::TcpRelay::start(&common::redis_upstream(&base)).await;
    let relay_url = common::redis_url_via(&base, relay.port());
    let harness = TestHarness::with_config(|c| {
        c.redis.url = relay_url;
        c.ai.runner_token_sha256 = Some(Sha256::digest(RUNNER_TOKEN.as_bytes()).into());
    })
    .await;
    harness
        .live_only()
        .await
        .expect("live Postgres + Redis required (db-up)");
    let passages = texts(1);
    let (book, lease) = leased_book(&harness, &passages, 30, 0).await;
    let (resp, _) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/books/{book}/vectors"),
            Some(&bearer()),
            import_body(&harness, &passages).await,
        ))
        .await;
    assert_eq!(resp.status(), StatusCode::OK);

    relay.cut().await;
    let release = || {
        runner_call(
            "POST",
            &format!("/leases/{lease}/release"),
            Some(&bearer()),
            json!({}),
        )
    };
    let (resp, body) = harness.send_json_request(release()).await;
    assert_eq!(resp.status(), StatusCode::SERVICE_UNAVAILABLE, "{body}");
    assert_eq!(
        job_state(&harness, book).await,
        ("pending".to_string(), Some(lease))
    );

    relay.restore().await;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        let resp = harness.send_request(release()).await;
        if resp.status() == StatusCode::OK {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "release still {} after Redis returned",
            resp.status()
        );
        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
    }
    assert_eq!(job_state(&harness, book).await, ("done".to_string(), None));
    assert_eq!(queued_jobs(&harness, book).await, 1);
    harness.cleanup().await;
}

/// Honest canaries prove the model, not the order: a runner that hands
/// each passage another passage's vector is caught by the server embedding
/// one of them itself.
#[tokio::test]
async fn swapped_vectors_refuse_the_whole_import() {
    let harness = runner_harness().await;
    let passages = texts(2);
    let (book, _) = leased_book(&harness, &passages, 30, 0).await;
    let mut body = import_body(&harness, &passages).await;
    let first = body["vectors"][0]["embedding"].take();
    body["vectors"][0]["embedding"] = body["vectors"][1]["embedding"].take();
    body["vectors"][1]["embedding"] = first;

    let (resp, answer) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/books/{book}/vectors"),
            Some(&bearer()),
            body,
        ))
        .await;

    assert_eq!(resp.status(), StatusCode::UNPROCESSABLE_ENTITY, "{answer}");
    assert_eq!(answer["error"]["code"], "SPOT_CHECK_MISMATCH");
    assert_eq!(
        waiting_chunks(&harness.state.db, book).await,
        2,
        "no row changed"
    );
    harness.cleanup().await;
}

/// A book whose last passages another book's import fills never sees its
/// own release complete it; that import queues its finishing job.
#[tokio::test]
async fn a_book_filled_by_another_books_import_is_finished_by_it() {
    let harness = runner_harness().await;
    harness
        .live_only()
        .await
        .expect("live Postgres + Redis required (db-up)");
    let shared = texts(1);
    let (leased, lease) = leased_book(&harness, &shared, 30, 0).await;
    // Past its attempts as well: no lease would ever take it again.
    let other = waiting_book(&harness, "processing", &shared, MAX_ATTEMPTS, None).await;

    let (resp, imported) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/books/{leased}/vectors"),
            Some(&bearer()),
            import_body(&harness, &shared).await,
        ))
        .await;

    assert_eq!(resp.status(), StatusCode::OK, "{imported}");
    assert_eq!(job_state(&harness, other).await.0, "done");
    assert_eq!(queued_jobs(&harness, other).await, 1);
    assert_eq!(
        job_state(&harness, leased).await,
        ("pending".to_string(), Some(lease)),
        "its runner's release completes the leased book"
    );
    assert_eq!(queued_jobs(&harness, leased).await, 0);
    let (resp, released) = harness
        .send_json_request(runner_call(
            "POST",
            &format!("/leases/{lease}/release"),
            Some(&bearer()),
            json!({}),
        ))
        .await;
    assert_eq!(resp.status(), StatusCode::OK, "{released}");
    assert_eq!(released["data"]["complete"], true);
    assert_eq!(queued_jobs(&harness, leased).await, 1);
    harness.cleanup().await;
}

/// JSON as Python's `json.dumps` writes it (`", "` and `": "`), every value
/// with 17 significant digits: the longest a float repr gets.
fn python_json(digests: &[String], vectors: &[Vec<f32>], canaries: &[Vec<f32>]) -> String {
    let floats = |v: &[f32]| {
        let values: Vec<String> = v
            .iter()
            .map(|x| format!("{:.16e}", f64::from(*x)))
            .collect();
        format!("[{}]", values.join(", "))
    };
    let items: Vec<String> = digests
        .iter()
        .zip(vectors)
        .map(|(d, v)| format!(r#"{{"digest": "{d}", "embedding": {}}}"#, floats(v)))
        .collect();
    let canaries: Vec<String> = canaries.iter().map(|c| floats(c)).collect();
    format!(
        r#"{{"model": "{MODEL}", "vectors": [{}], "canaries": [{}]}}"#,
        items.join(", "),
        canaries.join(", ")
    )
}

#[tokio::test]
async fn a_full_import_fits_the_body_limit_and_one_more_vector_is_refused() {
    let harness = runner_harness().await;
    let passages = texts(201);
    let (book, _) = leased_book(&harness, &passages, 30, 0).await;
    let digests: Vec<String> = passages.iter().map(|t| common::text_digest(t)).collect();
    let vectors = embedded(&harness, &passages).await;
    let canaries = canaries(&harness).await;
    let send = |body: String| {
        let req = Request::builder()
            .method("POST")
            .uri(format!("{BASE}/books/{book}/vectors"))
            .header(header::CONTENT_TYPE, "application/json")
            .header(header::AUTHORIZATION, bearer())
            .body(Body::from(body))
            .unwrap();
        harness.send_json_request(req)
    };

    let over = python_json(&digests, &vectors, &canaries);
    assert!(over.len() < 4 * 1024 * 1024, "{} bytes", over.len());
    let (resp, answer) = send(over).await;
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST, "{answer}");
    assert_eq!(answer["error"]["code"], "VALIDATION_FAILED");

    let full = python_json(&digests[..200], &vectors[..200], &canaries);
    assert!(full.len() > 3_000_000, "{} bytes", full.len());
    let (resp, answer) = send(full).await;
    assert_eq!(resp.status(), StatusCode::OK, "{answer}");
    assert_eq!(answer["data"]["updated"], 200);
    assert_eq!(waiting_chunks(&harness.state.db, book).await, 1);
    harness.cleanup().await;
}
