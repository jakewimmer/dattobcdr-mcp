// pattern: Functional Core
//! Error types shared by the configuration, input-validation, and client layers.
//!
//! Redaction property: no variant ever carries credential values, raw response
//! bodies, or credential-bearing URLs. Messages are lowercase sentence
//! fragments suitable for composing as "failed to {message}".

/// Rate-limit metadata captured from upstream response headers.
///
/// Header values are retained only in bounded numeric forms; absent headers are
/// `None` and must never be interpreted as an unlimited budget.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RateLimitInfo {
    pub limit: Option<String>,
    pub remaining: Option<String>,
    pub reset: Option<String>,
    pub retry_after: Option<String>,
}

impl RateLimitInfo {
    pub fn is_empty(&self) -> bool {
        self.limit.is_none()
            && self.remaining.is_none()
            && self.reset.is_none()
            && self.retry_after.is_none()
    }
}

/// Which kind of response body hit its size limit.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BodyKind {
    Json,
    Image,
}

impl std::fmt::Display for BodyKind {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            BodyKind::Json => f.write_str("json"),
            BodyKind::Image => f.write_str("image"),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum Error {
    // Configuration (startup).
    #[error("missing required environment variable {variable}")]
    MissingCredential { variable: &'static str },

    #[error("invalid appliance allowlist: {reason}")]
    InvalidAllowlist { reason: String },

    // Tool input validation.
    #[error("missing required parameter {name}")]
    MissingParameter { name: &'static str },

    #[error("invalid parameter {name}: {reason}")]
    InvalidParameter { name: &'static str, reason: String },

    #[error("appliance serial {serial} is outside the configured appliance allowlist")]
    ApplianceNotAllowed { serial: String },

    // HTTP transport and upstream failures.
    #[error("failed to initialize the HTTP client")]
    ClientInit,

    #[error("failed to connect to or read from the Datto API")]
    Connect,

    #[error("failed reading the upstream response body")]
    Body,

    #[error("operation exceeded the per-operation deadline")]
    Timeout,

    #[error(
        "upstream responded with an unexpected redirect (HTTP {status}); redirects are disabled"
    )]
    UnexpectedRedirect { status: u16 },

    #[error("upstream rejected the credentials (HTTP 401)")]
    Unauthorized,

    #[error("upstream denied access (HTTP 403)")]
    Forbidden,

    #[error("not found upstream (HTTP 404): {kind}")]
    NotFound { kind: &'static str },

    #[error("rate limited upstream (HTTP 429){}", rate_limit_detail_suffix(.info))]
    RateLimited { info: Option<RateLimitInfo> },

    #[error("upstream error (HTTP {status})")]
    Upstream { status: u16 },

    #[error("{kind} response exceeded the {limit_bytes} byte limit")]
    BodyTooLarge { kind: BodyKind, limit_bytes: usize },

    #[error("upstream returned malformed JSON")]
    MalformedJson,

    #[error("unexpected upstream response shape: {detail}")]
    Schema { detail: String },

    #[error("invalid image response: {reason}")]
    InvalidImage { reason: String },
}

impl Error {
    /// Rate-limit metadata carried by a rate-limited response, if any.
    pub fn rate_limit(&self) -> Option<&RateLimitInfo> {
        match self {
            Error::RateLimited { info } => info.as_ref(),
            _ => None,
        }
    }
}

/// Render rate-limit metadata for the rate-limited error message.
fn rate_limit_detail_suffix(info: &Option<RateLimitInfo>) -> String {
    let Some(info) = info else {
        return String::new();
    };
    let mut detail = String::new();
    let mut part = |label: &str, value: &Option<String>| {
        if let Some(value) = value {
            use std::fmt::Write as _;
            let _ = write!(detail, "; {label}={value}");
        }
    };
    part("limit", &info.limit);
    part("remaining", &info.remaining);
    part("reset", &info.reset);
    part("retry_after", &info.retry_after);
    detail
}
