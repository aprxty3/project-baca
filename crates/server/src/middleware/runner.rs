//! The one door to the internal embedding routes: the runner's bearer token,
//! checked against the SHA-256 the server holds.

use crate::{AppState, error::HttpError, not_found_handler};
use axum::{
    body::Body,
    extract::State,
    http::{Request, header},
    middleware::Next,
    response::{IntoResponse, Response},
};
use sha2::{Digest, Sha256};
use shared::AppError;
use std::sync::Arc;

/// Lets a request through only with `Authorization: Bearer <runner token>`.
/// With no token configured the routes do not exist (404); a missing, empty,
/// or wrong token is 401 and a security event, never with the token in it.
pub async fn require_runner(
    State(state): State<Arc<AppState>>,
    req: Request<Body>,
    next: Next,
) -> Response {
    let Some(expected) = state.config.ai.runner_token_sha256 else {
        return not_found_handler().await.into_response();
    };
    let presented = req
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .filter(|token| !token.is_empty())
        .map(|token| Sha256::digest(token.as_bytes()));
    // Compared in full whatever the first difference, so the time taken
    // says nothing about how much of the hash matched.
    let matches = presented.is_some_and(|hash| {
        hash.iter()
            .zip(expected.iter())
            .fold(0u8, |acc, (a, b)| acc | (a ^ b))
            == 0
    });
    if !matches {
        tracing::warn!(target: "server::runner", event = "runner.auth.denied", "Runner route refused");
        return HttpError(AppError::Unauthorized(
            "A valid runner token is required".to_string(),
        ))
        .into_response();
    }
    next.run(req).await
}
