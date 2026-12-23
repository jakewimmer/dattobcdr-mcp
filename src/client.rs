// pattern: Imperative Shell
//! HTTP client for the fixed, read-only Datto BCDR API surface.
//!
//! Every request uses the fixed production origin (or a loopback test double),
//! a fixed GET method, a fixed path shape with validated single segments, and
//! Basic auth injected per request. Redirects are disabled so credentials can
//! never be routed to another host. Response bodies are streamed under hard
//! size limits, every operation runs under a total deadline, and all failures
//! are categorized without raw bodies, credentials, or credential-bearing URLs.

use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use reqwest::header::{ACCEPT, CONTENT_TYPE, HeaderMap};
use reqwest::redirect::Policy;
use reqwest::{Client, Response, Url};
use serde_json::Value;

use crate::config::{ApplianceScope, Config};
use crate::error::{BodyKind, Error, RateLimitInfo};
use crate::identifiers::{validate_path_segment, validate_serial};
use crate::image::{self, ImageFormat};
use crate::input::{self, ActivityInterval, PageParams};
use crate::limits::{
    ACTIVITY_TARGET_TYPE, API_ORIGIN, IMAGE_BODY_LIMIT, JSON_BODY_LIMIT, MAX_PAGE_SIZE,
    OPERATION_DEADLINE,
};
use crate::normalize::{self, CollectionKey, ParsedPage};

/// A validated screenshot image response.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Screenshot {
    pub bytes: Vec<u8>,
    pub format: ImageFormat,
    pub fetched_at_unix_seconds: u64,
}

pub struct DattoClient {
    http: Client,
    origin: Url,
    scope: ApplianceScope,
    username: String,
    password: String,
    deadline: Duration,
}

impl DattoClient {
    /// Build a client against the fixed production origin.
    pub fn new(config: &Config) -> Result<Self, Error> {
        let origin: Url = API_ORIGIN.parse().map_err(|_| Error::ClientInit)?;
        Self::build(
            origin,
            config.scope().clone(),
            config.username(),
            config.password(),
            OPERATION_DEADLINE,
        )
    }

    /// Build a client against an explicit origin and deadline.
    ///
    /// Intended for loopback HTTP test doubles only. The production entry
    /// point never selects an origin and never overrides the deadline.
    #[doc(hidden)]
    pub fn new_for_testing(
        origin: Url,
        scope: ApplianceScope,
        username: &str,
        password: &str,
        deadline: Duration,
    ) -> Result<Self, Error> {
        Self::build(origin, scope, username, password, deadline)
    }

    /// Expose the fixed request origin for verification; it contains no credentials.
    #[doc(hidden)]
    pub fn origin(&self) -> &Url {
        &self.origin
    }

    fn build(
        origin: Url,
        scope: ApplianceScope,
        username: &str,
        password: &str,
        deadline: Duration,
    ) -> Result<Self, Error> {
        let http = Client::builder()
            .redirect(Policy::none())
            .build()
            .map_err(|_| Error::ClientInit)?;
        Ok(Self {
            http,
            origin,
            scope,
            username: username.to_owned(),
            password: password.to_owned(),
            deadline,
        })
    }

    /// Enforce the appliance allowlist before any HTTP request can occur.
    fn ensure_allowed(&self, serial: &str) -> Result<(), Error> {
        validate_serial(serial)?;
        if !self.scope.allows(serial) {
            return Err(Error::ApplianceNotAllowed {
                serial: serial.to_owned(),
            });
        }
        Ok(())
    }

    /// Build a fixed-shape URL from validated segments and query pairs.
    fn build_url(&self, segments: &[&str], query: &[(&str, String)]) -> Result<Url, Error> {
        let mut url = self.origin.clone();
        {
            let mut path = url.path_segments_mut().map_err(|_| Error::ClientInit)?;
            for segment in segments {
                path.push(segment);
            }
        }
        if !query.is_empty() {
            let mut pairs = url.query_pairs_mut();
            for (name, value) in query {
                pairs.append_pair(name, value);
            }
        }
        Ok(url)
    }

    fn now_unix() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_secs())
            .unwrap_or(0)
    }

    // The deadline gates results; synchronous post-processing is not preempted mid-computation.
    fn ensure_before_deadline(&self, started: Instant) -> Result<(), Error> {
        if started.elapsed() >= self.deadline {
            return Err(Error::Timeout);
        }
        Ok(())
    }

    /// Perform one bounded JSON GET against a fixed path.
    async fn get_json(
        &self,
        started: Instant,
        segments: &[&str],
        query: &[(&str, String)],
        not_found_kind: &'static str,
    ) -> Result<(Value, Option<RateLimitInfo>), Error> {
        let url = self.build_url(segments, query)?;
        let future = async {
            let response = self
                .http
                .get(url)
                .basic_auth(&self.username, Some(&self.password))
                .header(ACCEPT, "application/json")
                .send()
                .await
                .map_err(|_| Error::Connect)?;
            let rate_limit = rate_limit_from(response.headers());
            let response = self.check_status(response, not_found_kind).await?;
            let bytes = self
                .read_limited(response, JSON_BODY_LIMIT, BodyKind::Json)
                .await?;
            let parsed =
                serde_json::from_slice::<Value>(&bytes).map_err(|_| Error::MalformedJson)?;
            Ok((parsed, rate_limit))
        };
        let result = tokio::time::timeout(self.deadline, future)
            .await
            .map_err(|_| Error::Timeout)??;
        self.ensure_before_deadline(started)?;
        Ok(result)
    }

    /// Map non-2xx responses to categorized errors. The response body is
    /// never read on failure, so it can never leak into errors or logs.
    async fn check_status(
        &self,
        response: Response,
        not_found_kind: &'static str,
    ) -> Result<Response, Error> {
        let status = response.status();
        if status.is_success() {
            return Ok(response);
        }
        if status.is_redirection() {
            return Err(Error::UnexpectedRedirect {
                status: status.as_u16(),
            });
        }
        match status.as_u16() {
            401 => Err(Error::Unauthorized),
            403 => Err(Error::Forbidden),
            404 => Err(Error::NotFound {
                kind: not_found_kind,
            }),
            429 => Err(Error::RateLimited {
                info: rate_limit_from(response.headers()),
            }),
            _ => Err(Error::Upstream {
                status: status.as_u16(),
            }),
        }
    }

    /// Stream the response body under a hard size limit, without requiring a
    /// Content-Length header. Oversized bodies fail with no partial result.
    async fn read_limited(
        &self,
        mut response: Response,
        limit: usize,
        kind: BodyKind,
    ) -> Result<Vec<u8>, Error> {
        if let Some(length) = response.content_length()
            && length > limit as u64
        {
            return Err(Error::BodyTooLarge {
                kind,
                limit_bytes: limit,
            });
        }
        let mut body = Vec::with_capacity(64 * 1024);
        while let Some(chunk) = response.chunk().await.map_err(|_| Error::Body)? {
            if body.len().saturating_add(chunk.len()) > limit {
                return Err(Error::BodyTooLarge {
                    kind,
                    limit_bytes: limit,
                });
            }
            body.extend_from_slice(&chunk);
        }
        Ok(body)
    }

    /// List appliances visible to the credentials, filtered locally to the
    /// configured scope before any item is exposed.
    pub async fn list_devices(&self, params: PageParams) -> Result<Value, Error> {
        let started = Instant::now();
        let params = input::validate_page_params(
            Some(u64::from(params.page)),
            Some(u64::from(params.per_page)),
        )?;
        let query = build_page_query(&params);
        let (raw, rate_limit) = self
            .get_json(started, &["bcdr", "device"], &query, "appliance")
            .await?;
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = normalize::parse_list_envelope(raw, params.page)?;
        normalize::check_item_count(&items, params.per_page as usize)?;
        let (kept, dropped) = normalize::filter_devices_by_scope(items, &self.scope);
        let kept = normalize::sanitize_list_records(kept)?;
        let output = normalize::list_output(
            Self::now_unix(),
            self.scope.is_restricted(),
            dropped,
            more_pages,
            upstream_pagination,
            rate_limit.as_ref(),
            CollectionKey::Devices,
            &kept,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// Fetch one appliance detail record by serial.
    pub async fn get_device(&self, serial: &str) -> Result<Value, Error> {
        let started = Instant::now();
        self.ensure_allowed(serial)?;
        let (raw, rate_limit) = self
            .get_json(started, &["bcdr", "device", serial], &[], "appliance")
            .await?;
        let device = normalize::require_object(raw, "device detail")?;
        let output = normalize::device_output(Self::now_unix(), rate_limit.as_ref(), device);
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// List assets (agents and shares) for one appliance.
    pub async fn list_assets(&self, serial: &str, params: PageParams) -> Result<Value, Error> {
        let started = Instant::now();
        let params = input::validate_page_params(
            Some(u64::from(params.page)),
            Some(u64::from(params.per_page)),
        )?;
        self.ensure_allowed(serial)?;
        let query = build_page_query(&params);
        let (raw, rate_limit) = self
            .get_json(
                started,
                &["bcdr", "device", serial, "asset"],
                &query,
                "asset list",
            )
            .await?;
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = normalize::parse_list_envelope(raw, params.page)?;
        normalize::check_item_count(&items, params.per_page as usize)?;
        let items = normalize::normalize_asset_list_items(items)?;
        let output = normalize::list_output(
            Self::now_unix(),
            self.scope.is_restricted(),
            0,
            more_pages,
            upstream_pagination,
            rate_limit.as_ref(),
            CollectionKey::Assets,
            &items,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// Fetch the reported backup entries for one asset volume.
    pub async fn get_asset(&self, serial: &str, volume: &str) -> Result<Value, Error> {
        let started = Instant::now();
        self.ensure_allowed(serial)?;
        validate_path_segment("volume", volume)?;
        let (raw, rate_limit) = self
            .get_json(
                started,
                &["bcdr", "device", serial, "asset", volume],
                &[],
                "asset detail",
            )
            .await?;
        let entries = normalize::parse_asset_detail(raw)?;
        let output = normalize::asset_detail_output(
            Self::now_unix(),
            serial,
            volume,
            rate_limit.as_ref(),
            entries,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// List alerts for one appliance. The upstream alerts endpoint supports a
    /// page parameter only (its own default page size applies).
    pub async fn list_alerts(&self, serial: &str, page: u32) -> Result<Value, Error> {
        let started = Instant::now();
        let validated = input::validate_page_params(Some(u64::from(page)), None)?.page;
        self.ensure_allowed(serial)?;
        let (raw, rate_limit) = self
            .get_json(
                started,
                &["bcdr", "device", serial, "alert"],
                &[("_page", validated.to_string())],
                "alerts",
            )
            .await?;
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = normalize::parse_list_envelope(raw, validated)?;
        normalize::check_item_count(&items, MAX_PAGE_SIZE as usize)?;
        let items = normalize::sanitize_list_records(items)?;
        let output = normalize::list_output(
            Self::now_unix(),
            self.scope.is_restricted(),
            0,
            more_pages,
            upstream_pagination,
            rate_limit.as_ref(),
            CollectionKey::Alerts,
            &items,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// List VM restores for one appliance.
    pub async fn list_vm_restores(&self, serial: &str, params: PageParams) -> Result<Value, Error> {
        let started = Instant::now();
        let params = input::validate_page_params(
            Some(u64::from(params.page)),
            Some(u64::from(params.per_page)),
        )?;
        self.ensure_allowed(serial)?;
        let query = build_page_query(&params);
        let (raw, rate_limit) = self
            .get_json(
                started,
                &["bcdr", "device", serial, "vm-restores"],
                &query,
                "vm restores",
            )
            .await?;
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = normalize::parse_list_envelope(raw, params.page)?;
        normalize::check_item_count(&items, params.per_page as usize)?;
        let items = normalize::sanitize_list_records(items)?;
        let output = normalize::list_output(
            Self::now_unix(),
            self.scope.is_restricted(),
            0,
            more_pages,
            upstream_pagination,
            rate_limit.as_ref(),
            CollectionKey::VmRestores,
            &items,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// List activity records attributable to one appliance.
    ///
    /// The upstream query targets `bcdr-device:<serial>`; surviving records
    /// are re-filtered locally so ambiguous target metadata can never leak
    /// records from another appliance.
    pub async fn list_activity_logs(
        &self,
        serial: &str,
        interval: ActivityInterval,
        params: PageParams,
    ) -> Result<Value, Error> {
        let started = Instant::now();
        let interval = input::validate_activity_interval(interval.since, interval.unit)?;
        let params = input::validate_page_params(
            Some(u64::from(params.page)),
            Some(u64::from(params.per_page)),
        )?;
        self.ensure_allowed(serial)?;
        let target = format!("{ACTIVITY_TARGET_TYPE}:{serial}");
        let since = interval.since.to_string();
        let unit = interval.unit.as_str().to_owned();
        let query = vec![
            ("target", target),
            ("since", since),
            ("sinceUnits", unit),
            ("_page", params.page.to_string()),
            ("_perPage", params.per_page.to_string()),
        ];
        let (raw, rate_limit) = self
            .get_json(started, &["report", "activity-log"], &query, "activity log")
            .await?;
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = normalize::parse_list_envelope(raw, params.page)?;
        normalize::check_item_count(&items, params.per_page as usize)?;
        let (kept, dropped) =
            normalize::filter_activity_records(items, serial, ACTIVITY_TARGET_TYPE)?;
        let kept = normalize::sanitize_list_records(kept)?;
        let output = normalize::list_output(
            Self::now_unix(),
            true,
            dropped,
            more_pages,
            upstream_pagination,
            rate_limit.as_ref(),
            CollectionKey::Activity,
            &kept,
        );
        self.ensure_before_deadline(started)?;
        Ok(output)
    }

    /// Fetch the latest screenshot for one asset volume.
    ///
    /// This is the only path that returns image bytes, and it runs only when
    /// explicitly invoked.
    pub async fn get_asset_screenshot(
        &self,
        serial: &str,
        volume: &str,
    ) -> Result<Screenshot, Error> {
        let started = Instant::now();
        self.ensure_allowed(serial)?;
        validate_path_segment("volume", volume)?;
        let url = self.build_url(
            &[
                "bcdr",
                "device",
                serial,
                "asset",
                volume,
                "screenshot",
                "latest",
            ],
            &[],
        )?;
        let future = async {
            let response = self
                .http
                .get(url)
                .basic_auth(&self.username, Some(&self.password))
                .header(ACCEPT, "image/jpeg, image/png")
                .send()
                .await
                .map_err(|_| Error::Connect)?;
            let response = self.check_status(response, "screenshot").await?;
            let content_type = response
                .headers()
                .get(CONTENT_TYPE)
                .and_then(|value| value.to_str().ok())
                .map(str::to_owned);
            let bytes = self
                .read_limited(response, IMAGE_BODY_LIMIT, BodyKind::Image)
                .await?;
            let format = image::validate_image_response(content_type.as_deref(), &bytes)?;
            Ok(Screenshot {
                bytes,
                format,
                fetched_at_unix_seconds: Self::now_unix(),
            })
        };
        let result = tokio::time::timeout(self.deadline, future)
            .await
            .map_err(|_| Error::Timeout)??;
        self.ensure_before_deadline(started)?;
        Ok(result)
    }
}

/// Query pairs for a page request.
fn build_page_query(params: &PageParams) -> Vec<(&'static str, String)> {
    vec![
        ("_page", params.page.to_string()),
        ("_perPage", params.per_page.to_string()),
    ]
}
/// Extract rate-limit metadata from response headers when present.
fn rate_limit_from(headers: &HeaderMap) -> Option<RateLimitInfo> {
    let value = |name: &str, max_len: usize| {
        headers
            .get(name)
            .and_then(|value| value.to_str().ok())
            .map(str::trim)
            .filter(|value| {
                !value.is_empty()
                    && value.len() <= max_len
                    && value.bytes().all(|byte| byte.is_ascii_digit())
            })
            .map(str::to_owned)
    };
    // HTTP-date retry-after and malformed values are intentionally omitted so hostile text cannot reach errors; missing values imply nothing about budget.
    let info = RateLimitInfo {
        limit: value("x-ratelimit-limit", 19),
        remaining: value("x-ratelimit-remaining", 19),
        reset: value("x-ratelimit-reset", 19),
        retry_after: value("retry-after", 10),
    };
    if info.is_empty() { None } else { Some(info) }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_client(deadline: Duration) -> DattoClient {
        let origin = "http://127.0.0.1:1"
            .parse()
            .unwrap_or_else(|e| panic!("test origin must parse: {e}"));
        DattoClient::build(origin, ApplianceScope::All, "user", "pass", deadline)
            .unwrap_or_else(|e| panic!("test client must build: {e}"))
    }

    #[test]
    fn deadline_gate_rejects_expired_operation() {
        let client = test_client(Duration::from_secs(30));
        let started = Instant::now()
            .checked_sub(Duration::from_secs(3600))
            .expect("clock supports subtraction");

        assert!(matches!(
            client.ensure_before_deadline(started),
            Err(Error::Timeout)
        ));
    }

    #[test]
    fn deadline_gate_accepts_unexpired_operation() {
        let client = test_client(Duration::from_secs(30));

        assert!(client.ensure_before_deadline(Instant::now()).is_ok());
    }

    #[test]
    fn production_origin_is_fixed_for_valid_configuration() {
        let config = Config::from_sources(Some("u"), Some("p"), None)
            .unwrap_or_else(|e| panic!("synthetic config must build: {e}"));
        // Production origin selection with valid synthetic credentials: the
        // fixed origin must be selected. (Environment override names are
        // exercised against the real executable in the stdio subprocess
        // suite; this test deliberately avoids mutating process environment,
        // which is undefined behavior while other tests read it.)
        let client = DattoClient::new(&config)
            .unwrap_or_else(|e| panic!("production client must build: {e}"));
        assert_eq!(client.origin().as_str(), crate::limits::API_ORIGIN);
    }
}
