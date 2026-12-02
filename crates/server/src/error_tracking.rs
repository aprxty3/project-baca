//! PostHog Error Tracking for panics and server errors, without personal
//! data. Events are personless; each request adds only its id and its path
//! without the query, never headers, cookies or body; every string the event
//! carries passes one scrubber that masks text looking like an email address
//! or a JWT.

use posthog::{ClientOptionsBuilder, ErrorTrackingOptionsBuilder, Event, RequestContext};
use serde_json::Value;
use std::fmt;
use std::future::Future;
use std::task::{Context, Waker};
use tracing::field::{Field, Visit};
use tracing::{Level, Subscriber};
use tracing_subscriber::Layer;
use tracing_subscriber::layer;

const REDACTED: &str = "[redacted]";
pub const RELEASE: &str = concat!("server@", env!("CARGO_PKG_VERSION"));
pub const DEFAULT_HOST: &str = "https://us.i.posthog.com";

/// Client options for `posthog::init_global`: panic capture, no GeoIP, and
/// the scrubber on every event, which then stamps release `server@<crate
/// version>` and environment from `APP_ENV`. The caller sets key and host.
pub fn options(environment: &str) -> ClientOptionsBuilder {
    let environment = environment.to_string();
    let mut options = ClientOptionsBuilder::default();
    options
        .disable_geoip(true)
        .error_tracking(
            ErrorTrackingOptionsBuilder::default()
                .capture_panics(true)
                .build()
                .unwrap_or_default(),
        )
        .before_send(move |event| Some(scrub_event(event, &environment)));
    options
}

/// The per-request properties every exception captured while serving the
/// request carries, panics included.
pub fn request_context(request_id: &str, path: &str) -> RequestContext {
    RequestContext::new()
        .property("request_id", request_id)
        .and_then(|context| context.property("path", path))
        .unwrap_or_default()
}

/// Tracing into PostHog: an `error` line becomes an exception, everything
/// else stays local. Inert until `posthog::init_global` binds a client.
pub fn tracing_layer() -> ErrorLayer {
    ErrorLayer
}

pub struct ErrorLayer;

impl<S: Subscriber> Layer<S> for ErrorLayer {
    fn on_event(&self, event: &tracing::Event<'_>, _ctx: layer::Context<'_, S>) {
        let metadata = event.metadata();
        // The SDK logs its own delivery failures; capturing them would loop.
        if *metadata.level() != Level::ERROR || metadata.target().starts_with("posthog") {
            return;
        }
        let mut error = LoggedError(String::new());
        event.record(&mut error);
        // shortcut: the SDK only enqueues for its background worker, so the
        // capture future is ready on its first poll; the integration test
        // fails if an SDK upgrade ever makes it wait.
        let capture = std::pin::pin!(posthog::capture_exception(&error));
        let _ = capture.poll(&mut Context::from_waker(Waker::noop()));
    }
}

/// An `error` line as an exception: its message, then its fields.
#[derive(Debug)]
pub struct LoggedError(String);

impl fmt::Display for LoggedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for LoggedError {}

impl Visit for LoggedError {
    fn record_debug(&mut self, field: &Field, value: &dyn fmt::Debug) {
        use std::fmt::Write;
        let separator = if self.0.is_empty() { "" } else { " " };
        let _ = if field.name() == "message" {
            write!(self.0, "{separator}{value:?}")
        } else {
            write!(self.0, "{separator}{}={value:?}", field.name())
        };
    }

    fn record_str(&mut self, field: &Field, value: &str) {
        self.record_debug(field, &format_args!("{value}"));
    }
}

fn sensitive(word: &str) -> bool {
    word.contains('@') || word.contains("%40") || word.contains("eyJ")
}

/// Masks every whitespace-separated word that holds an email address
/// (raw or percent-encoded) or a JWT, whose segments start with `eyJ`.
fn redact(text: &str) -> String {
    text.split(' ')
        .map(|word| if sensitive(word) { REDACTED } else { word })
        .collect::<Vec<_>>()
        .join(" ")
}

fn redact_value(value: &mut Value) {
    match value {
        Value::String(text) => *text = redact(text),
        Value::Array(items) => items.iter_mut().for_each(redact_value),
        Value::Object(fields) => fields.values_mut().for_each(redact_value),
        _ => {}
    }
}

/// Redacts every property, then stamps release and environment, which hold
/// an `@` of their own.
fn scrub_event(mut event: Event, environment: &str) -> Event {
    let keys: Vec<String> = event.properties().keys().cloned().collect();
    for key in keys {
        if let Some(mut value) = event.remove_prop(&key) {
            redact_value(&mut value);
            let _ = event.insert_prop(key, value);
        }
    }
    let _ = event.insert_prop("release", RELEASE);
    let _ = event.insert_prop("environment", environment);
    event
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn redact_masks_addresses_and_jwts_only() {
        assert_eq!(
            redact("login for reader@example.com with Bearer eyJhbGciOi.x.y failed"),
            "login for [redacted] with Bearer [redacted] failed"
        );
        assert_eq!(redact("q=reader%40example.com"), REDACTED);
        assert_eq!(redact("Database error: timeout"), "Database error: timeout");
    }

    #[test]
    fn scrubbed_event_masks_nested_strings_and_keeps_release() {
        let mut event = Event::new_anon("$exception");
        event
            .insert_prop(
                "$exception_list",
                serde_json::json!([{ "type": "LoggedError", "value": "denied for a@b.c" }]),
            )
            .unwrap();
        event.insert_prop("path", "/api/v1/me").unwrap();
        let event = scrub_event(event, "production");
        let properties = event.properties();
        assert_eq!(
            properties["$exception_list"][0]["value"],
            "denied for [redacted]"
        );
        assert_eq!(properties["path"], "/api/v1/me");
        assert_eq!(properties["release"], RELEASE);
        assert_eq!(properties["environment"], "production");
    }
}
