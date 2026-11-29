//! Internal routes the embedding runner calls (ADR-52): it learns whether
//! work waits, leases one book's passages, keeps the lease alive, and gives
//! it back. Mounted behind `require_runner` and left out of the OpenAPI
//! document; the runner holds no database credential.

use crate::{AppState, error::HttpError};
use axum::{
    Json, Router,
    extract::{DefaultBodyLimit, Path, State},
    http::StatusCode,
    response::{IntoResponse, Response},
    routing::{get, post},
};
use infra::ai::embedding::PASSAGE_PREFIX;
use infra::repositories::embedding_repository::{
    ReleaseOutcome, extend_lease, lease_next, pending_summary, release_lease, store_vectors,
};
use shared::{
    ApiResponse, EmbeddingHeartbeatRequest, EmbeddingImportDto, EmbeddingImportRequest,
    EmbeddingLeaseDto, EmbeddingLeaseExtendedDto, EmbeddingLeaseRequest, EmbeddingPassageDto,
    EmbeddingPendingDto, EmbeddingReleaseDto, EmbeddingReleaseRequest,
};
use std::sync::Arc;
use uuid::Uuid;
use validator::Validate;

/// 256 vectors as JSON take about 2.4 MB; every other route keeps axum's 2 MB.
const IMPORT_BODY_LIMIT: usize = 4 * 1024 * 1024;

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

/// The oldest waiting book's next slice, or 204 when nothing waits.
async fn lease(
    State(state): State<Arc<AppState>>,
    Json(req): Json<EmbeddingLeaseRequest>,
) -> Result<Response, HttpError> {
    req.validate()?;
    let Some(lease) = lease_next(&state.db, &req.runner, req.max_chunks).await? else {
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

/// Gives a lease back, with the error that ended its slice if any.
async fn release(
    State(state): State<Arc<AppState>>,
    Path(lease_id): Path<Uuid>,
    Json(req): Json<EmbeddingReleaseRequest>,
) -> Result<impl IntoResponse, HttpError> {
    req.validate()?;
    let outcome = release_lease(&state.db, lease_id, req.error.as_deref()).await?;
    let dto = match outcome {
        ReleaseOutcome::Complete {
            book_id, attempts, ..
        } => {
            tracing::info!(target: "server::runner", event = "runner.book.embedded", %book_id, "Every passage vector of the book is in");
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
/// before any is written: it comes from outside the host. Valid whether or
/// not the lease that asked for it still holds, since a digest's vector is
/// the same whoever computed it.
async fn import_vectors(
    State(state): State<Arc<AppState>>,
    Path(book_id): Path<Uuid>,
    Json(req): Json<EmbeddingImportRequest>,
) -> Result<impl IntoResponse, HttpError> {
    req.validate()?;
    let items: Vec<(String, Vec<f32>)> = req
        .vectors
        .into_iter()
        .map(|v| (v.digest, v.embedding))
        .collect();
    let outcome = store_vectors(&state.db, book_id, &req.model, &items).await?;
    if outcome.unknown > 0 {
        tracing::warn!(target: "server::runner", event = "runner.import.unknown_digests", %book_id, unknown = outcome.unknown, "Import carried digests the book does not have");
    }
    Ok(Json(ApiResponse::success(EmbeddingImportDto {
        updated: outcome.updated,
        already: outcome.already,
        unknown: outcome.unknown,
    })))
}
