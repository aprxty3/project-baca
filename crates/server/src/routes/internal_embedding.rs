//! Internal routes the embedding runner calls (ADR-52): it learns whether
//! work waits, leases one book's passages, keeps the lease alive, and gives
//! it back. Mounted behind `require_runner` and left out of the OpenAPI
//! document; the runner holds no database credential.

use crate::{
    AppState,
    error::{HttpError, field_refusal},
};
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Path, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, post},
};
use infra::ai::embedding::PASSAGE_PREFIX;
use infra::repositories::embedding_repository::{
    ReleaseOutcome, extend_lease, lease_next, pending_summary, release_lease, spot_check_passage,
    store_vectors,
};
use infra::{REDIS_RETRY_AFTER_SECS, publish_ingestion_job};
use shared::{
    ApiResponse, AppError, EmbeddingCanaryDto, EmbeddingHeartbeatRequest, EmbeddingImportDto,
    EmbeddingImportRequest, EmbeddingLeaseDto, EmbeddingLeaseExtendedDto, EmbeddingLeaseRequest,
    EmbeddingPassageDto, EmbeddingPendingDto, EmbeddingReleaseDto, EmbeddingReleaseRequest,
    error_code,
};
use std::sync::Arc;
use uuid::Uuid;
use validator::Validate;

/// An import carries at most 200 vectors plus the canaries: in Python's
/// float repr (17 significant digits, `", "` between values) that is about
/// 3.4 MB of JSON. Every other route keeps axum's 2 MB.
const IMPORT_BODY_LIMIT: usize = 4 * 1024 * 1024;

/// Passages every lease carries and every import sends back embedded, so a
/// change of GPU, driver, or library on the runner's side shows before its
/// vectors reach the index. Public domain: the opening of the preamble of
/// the 1945 Constitution, which Indonesian law keeps out of copyright, and
/// of Pride and Prejudice (1813).
pub const CANARY_TEXTS: [&str; 2] = [
    "Bahwa sesungguhnya kemerdekaan itu ialah hak segala bangsa dan oleh sebab itu, maka penjajahan di atas dunia harus dihapuskan, karena tidak sesuai dengan perikemanusiaan dan perikeadilan. Dan perjuangan pergerakan kemerdekaan Indonesia telah sampailah kepada saat yang berbahagia dengan selamat sentausa mengantarkan rakyat Indonesia ke depan pintu gerbang kemerdekaan Negara Indonesia, yang merdeka, bersatu, berdaulat, adil dan makmur.",
    "It is a truth universally acknowledged, that a single man in possession of a good fortune, must be in want of a wife. However little known the feelings or views of such a man may be on his first entering a neighbourhood, this truth is so well fixed in the minds of the surrounding families, that he is considered the rightful property of some one or other of their daughters.",
];

/// Least cosine between a runner's vector and the server's own, for the
/// canaries and for the spot-checked passage.
const CANARY_MIN_COSINE: f64 = 0.99;

/// One cosine per expected vector, each at least [`CANARY_MIN_COSINE`]. A
/// missing vector or a NaN (a zero vector) fails, never passes.
fn all_close(cosines: &[f64], expected: usize) -> bool {
    cosines.len() == expected && cosines.iter().all(|c| *c >= CANARY_MIN_COSINE)
}

/// 422 for an import whose vectors are not the server's; nothing is stored.
fn mismatch(code: &str, message: &str, cosines: &[f64]) -> Response {
    (
        StatusCode::UNPROCESSABLE_ENTITY,
        Json(ApiResponse::<()>::error(
            code,
            message,
            Some(serde_json::json!({ "cosines": cosines, "min": CANARY_MIN_COSINE })),
        )),
    )
        .into_response()
}

/// Queues the job that finishes a book's ingestion (cards, recaps,
/// publish). With Redis down it fails as 503: the caller's transaction
/// rolls back, and the runner's retry queues it.
async fn queue_finishing_job(
    state: &AppState,
    book_id: Uuid,
    storage_path: String,
) -> Result<String, AppError> {
    let mut redis = state.get_redis_conn().await?;
    publish_ingestion_job(&mut redis, book_id, &storage_path)
        .await
        .map_err(|e| {
            tracing::error!(target: "server::runner", error = %e, %book_id, "Finishing job not queued");
            AppError::ServiceUnavailable {
                retry_after: REDIS_RETRY_AFTER_SECS,
            }
        })
}

/// The server's vectors of [`CANARY_TEXTS`], computed once per process.
/// An embedder that is down answers 503, so the runner tries again later
/// instead of spending a session on vectors no import could check.
async fn canary_vectors(state: &AppState) -> Result<&Vec<Vec<f32>>, HttpError> {
    let texts: Vec<String> = CANARY_TEXTS.iter().map(|t| t.to_string()).collect();
    Ok(state
        .embedding_canaries
        .get_or_try_init(|| state.embedding.embed_passages(&texts))
        .await?)
}

fn cosine(a: &[f32], b: &[f32]) -> f64 {
    let dot: f64 = a
        .iter()
        .zip(b)
        .map(|(x, y)| f64::from(*x) * f64::from(*y))
        .sum();
    let norm = |v: &[f32]| v.iter().map(|x| f64::from(*x).powi(2)).sum::<f64>().sqrt();
    dot / (norm(a) * norm(b))
}

pub fn internal_embedding_routes() -> Router<Arc<AppState>> {
    Router::new()
        .route("/pending", get(pending))
        .route("/leases", post(lease))
        .route("/leases/{lease_id}/heartbeat", post(heartbeat))
        .route("/leases/{lease_id}/release", post(release))
        .route(
            "/books/{book_id}/vectors",
            post(import_vectors).layer(DefaultBodyLimit::max(IMPORT_BODY_LIMIT)),
        )
}

/// How many books a runner could lease now; cheap enough for every tick.
async fn pending(State(state): State<Arc<AppState>>) -> Result<impl IntoResponse, HttpError> {
    let summary = pending_summary(&state.db).await?;
    Ok(Json(ApiResponse::success(EmbeddingPendingDto {
        pending_books: summary.pending_books,
        oldest_minutes: summary.oldest_minutes,
    })))
}

/// The oldest waiting book's next slice, or 204 when nothing waits. A book
/// with every vector already in is completed on the way, not leased.
async fn lease(
    State(state): State<Arc<AppState>>,
    Json(req): Json<EmbeddingLeaseRequest>,
) -> Result<Response, HttpError> {
    req.validate()?;
    canary_vectors(&state).await?;
    let queue = |book: Uuid, path: String| queue_finishing_job(&state, book, path);
    let Some(lease) = lease_next(&state.db, &req.runner, req.max_chunks, queue).await? else {
        return Ok(StatusCode::NO_CONTENT.into_response());
    };
    tracing::info!(target: "server::runner", event = "runner.lease.granted", runner = %req.runner, lease_id = %lease.lease_id, book_id = %lease.book_id, passages = lease.chunks.len(), "Embedding lease granted");
    Ok(Json(ApiResponse::success(EmbeddingLeaseDto {
        lease_id: lease.lease_id,
        book_id: lease.book_id,
        model: lease.model,
        prefix: PASSAGE_PREFIX.to_string(),
        leased_until: lease.leased_until,
        chunks: lease
            .chunks
            .into_iter()
            .map(|(digest, text)| EmbeddingPassageDto { digest, text })
            .collect(),
        canaries: CANARY_TEXTS
            .iter()
            .map(|text| EmbeddingCanaryDto {
                text: text.to_string(),
            })
            .collect(),
    }))
    .into_response())
}

/// Keeps a live lease; 409 once it is lost.
async fn heartbeat(
    State(state): State<Arc<AppState>>,
    Path(lease_id): Path<Uuid>,
    Json(req): Json<EmbeddingHeartbeatRequest>,
) -> Result<impl IntoResponse, HttpError> {
    req.validate()?;
    let leased_until = extend_lease(&state.db, lease_id, req.done).await?;
    Ok(Json(ApiResponse::success(EmbeddingLeaseExtendedDto {
        leased_until,
    })))
}

/// Gives a lease back, with the error that ended its slice if any. The
/// release that completes a book queues the job that finishes its
/// ingestion (cards, recaps, publish); with Redis down it answers 503 and
/// changes nothing, so the runner's retry queues it.
async fn release(
    State(state): State<Arc<AppState>>,
    Path(lease_id): Path<Uuid>,
    Json(req): Json<EmbeddingReleaseRequest>,
) -> Result<impl IntoResponse, HttpError> {
    req.validate()?;
    let queue = |book: Uuid, path: String| queue_finishing_job(&state, book, path);
    let outcome = release_lease(&state.db, lease_id, req.error.as_deref(), queue).await?;
    let dto = match outcome {
        ReleaseOutcome::Complete {
            book_id,
            job_id,
            attempts,
        } => {
            tracing::info!(target: "server::runner", event = "runner.book.embedded", %book_id, %job_id, "Embedding complete; finishing job queued");
            EmbeddingReleaseDto {
                complete: true,
                remaining: 0,
                attempts,
            }
        }
        ReleaseOutcome::Open {
            remaining,
            attempts,
        } => EmbeddingReleaseDto {
            complete: false,
            remaining,
            attempts,
        },
    };
    Ok(Json(ApiResponse::success(dto)))
}

/// Stores the vectors of one book's passages. Every vector is checked
/// before any is written: it comes from outside the host, and its canaries
/// must match the server's own vectors or the whole import is refused. The
/// canaries prove the model, not that each vector belongs to its passage,
/// and a stored vector is never overwritten; so the server also embeds one
/// imported passage, picked at random, and refuses the whole import when
/// the runner's vector for it is not its own (a runner that shuffles its
/// vectors is caught, sooner the more it shuffles). Valid whether or not the
/// lease that asked for it still holds, since a digest's vector is the same
/// whoever computed it.
async fn import_vectors(
    State(state): State<Arc<AppState>>,
    Path(book_id): Path<Uuid>,
    Json(req): Json<EmbeddingImportRequest>,
) -> Result<Response, HttpError> {
    req.validate()?;
    if req.canaries.len() != CANARY_TEXTS.len() {
        return Err(field_refusal(
            "canaries",
            "count",
            format!(
                "an import carries the {} canary vectors in lease order",
                CANARY_TEXTS.len()
            ),
        ));
    }
    let own = canary_vectors(&state).await?;
    let cosines: Vec<f64> = req
        .canaries
        .iter()
        .zip(own)
        .map(|(sent, mine)| cosine(sent, mine))
        .collect();
    if !all_close(&cosines, CANARY_TEXTS.len()) {
        tracing::error!(target: "server::runner", event = "runner.import.canary_mismatch", %book_id, ?cosines, "Canary vectors drifted; import refused");
        return Ok(mismatch(
            error_code::CANARY_MISMATCH,
            "The canary vectors do not match the server's; nothing was stored",
            &cosines,
        ));
    }
    let digests: Vec<&str> = req.vectors.iter().map(|v| v.digest.as_str()).collect();
    if let Some((digest, text)) = spot_check_passage(&state.db, book_id, &digests).await? {
        let sent = req
            .vectors
            .iter()
            .find(|v| v.digest == digest)
            .map(|v| &v.embedding);
        let mine = state.embedding.embed_passages(&[text]).await?;
        let cosines: Vec<f64> = sent
            .into_iter()
            .zip(&mine)
            .map(|(sent, mine)| cosine(sent, mine))
            .collect();
        if !all_close(&cosines, 1) {
            tracing::error!(target: "server::runner", event = "runner.import.spot_check_mismatch", %book_id, %digest, ?cosines, "Imported vector is not its passage's; import refused");
            return Ok(mismatch(
                error_code::SPOT_CHECK_MISMATCH,
                "A vector does not match its passage; nothing was stored",
                &cosines,
            ));
        }
    }
    let items: Vec<(String, Vec<f32>)> = req
        .vectors
        .into_iter()
        .map(|v| (v.digest, v.embedding))
        .collect();
    let queue = |book: Uuid, path: String| queue_finishing_job(&state, book, path);
    let outcome = store_vectors(&state.db, book_id, &req.model, &items, queue).await?;
    if outcome.unknown > 0 {
        tracing::warn!(target: "server::runner", event = "runner.import.unknown_digests", %book_id, unknown = outcome.unknown, "Import carried digests the book does not have");
    }
    Ok(Json(ApiResponse::success(EmbeddingImportDto {
        updated: outcome.updated,
        already: outcome.already,
        unknown: outcome.unknown,
    }))
    .into_response())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_check_passes_only_with_every_cosine_close() {
        assert!(all_close(&[0.995, 1.0], 2));
        assert!(!all_close(&[0.995, 0.98], 2), "one drifted");
        assert!(!all_close(&[0.995], 2), "one missing");
        assert!(!all_close(&[], 1), "none at all");
        assert!(!all_close(&[f64::NAN, 1.0], 2), "NaN is not close");
        let zero = vec![0.0f32; 4];
        assert!(cosine(&zero, &[1.0, 0.0, 0.0, 0.0]).is_nan());
    }
}
