//! Diagnostic-logging capture regression: proves that the production logging
//! policy never lets dependency library events (including MCP request/result
//! payloads and screenshot bytes) reach stderr, while payload-free application
//! events still flow, across default, trace, and directive-specific filter
//! inputs — with a raw unrestricted positive control proving the capture
//! boundary genuinely observes rmcp's per-message request/result events.
//!
//! This test runs in its own integration binary (one process, one test) so
//! that no other test's threads share the process: under heavy intra-process
//! test parallelism, rmcp's internally spawned tasks were observed to escape
//! the thread-local capture dispatcher nondeterministically, which would make
//! these assertions flaky for reasons unrelated to the logging policy.

use std::io::{self, Write};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as B64;
use dattobcdr_mcp::client::DattoClient;
use dattobcdr_mcp::config::ApplianceScope;
use dattobcdr_mcp::server::BcdrServer;
use rmcp::ServiceExt;
use rmcp::model::{CallToolRequestParams, ContentBlock, ErrorCode, JsonObject};
use serde_json::{Value, json};
use tracing_subscriber::fmt::MakeWriter;
use wiremock::{Mock, MockServer, ResponseTemplate};

const USER: &str = "dummy-user";
const PASS: &str = "dummy-pass";
const SERIAL: &str = "SERIAL7";
const VOLUME: &str = "VOL1";
const TEST_DEADLINE: Duration = Duration::from_secs(5);

fn args(value: Value) -> JsonObject {
    value
        .as_object()
        .expect("tool arguments must be an object")
        .clone()
}

fn pagination(page: u64, per_page: u64, total_pages: u64, count: u64) -> Value {
    json!({"page": page, "perPage": per_page, "totalPages": total_pages, "count": count})
}

fn envelope(items: Value, page: Value) -> Value {
    json!({"items": items, "pagination": page})
}

fn jpeg_fixture() -> Vec<u8> {
    vec![
        0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46, 0x49, 0x46, 0x00, 0x01,
    ]
}

#[derive(Clone)]
struct CaptureWriter(Arc<Mutex<Vec<u8>>>);

impl Write for CaptureWriter {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        let mut captured = self
            .0
            .lock()
            .map_err(|_| io::Error::other("capture writer lock poisoned"))?;
        captured.extend_from_slice(bytes);
        Ok(bytes.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

impl<'a> MakeWriter<'a> for CaptureWriter {
    type Writer = Self;

    fn make_writer(&'a self) -> Self::Writer {
        self.clone()
    }
}

fn run_diagnostic_log_pass(filter: tracing_subscriber::EnvFilter, policy_marker: bool) -> String {
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("capture runtime must build");
    let output = Arc::new(Mutex::new(Vec::new()));
    let subscriber = tracing_subscriber::fmt()
        .with_writer(CaptureWriter(Arc::clone(&output)))
        .with_ansi(false)
        .with_env_filter(filter)
        .finish();
    let (client_transport, server, server_future) =
        runtime.block_on(build_mcp(ApplianceScope::All));
    let fixture = jpeg_fixture();
    runtime.block_on(async {
        Mock::given(wiremock::matchers::method("GET"))
            .and(wiremock::matchers::path("/bcdr/device"))
            .respond_with(ResponseTemplate::new(200).set_body_json(envelope(
                json!([{"serialNumber": SERIAL, "name": "appliance"}]),
                pagination(1, 25, 1, 1),
            )))
            .mount(&server)
            .await;
        Mock::given(wiremock::matchers::method("GET"))
            .and(wiremock::matchers::path(format!(
                "/bcdr/device/{SERIAL}/asset/{VOLUME}"
            )))
            .respond_with(ResponseTemplate::new(200).set_body_json(json!([
                {"timestamp": "first", "backup": {"status": "ok"}},
                {"timestamp": "second", "backup": {"status": "ok"}}
            ])))
            .mount(&server)
            .await;
        Mock::given(wiremock::matchers::method("GET"))
            .and(wiremock::matchers::path(format!(
                "/bcdr/device/{SERIAL}/asset/{VOLUME}/screenshot/latest"
            )))
            .respond_with(ResponseTemplate::new(200).set_body_raw(fixture.clone(), "image/jpeg"))
            .mount(&server)
            .await;
    });

    let client_future = async move {
        if policy_marker {
            tracing::info!(target: "dattobcdr_mcp::server", "diagnostic-policy-MARKER");
        }
        let mut client = ().serve(client_transport).await.unwrap_or_else(|error| {
            panic!("client initialization must succeed: {error}");
        });
        let tools = client
            .list_tools(None)
            .await
            .expect("tools/list must succeed");
        assert!(tools.tools.iter().any(|tool| tool.name == "get_asset"));
        let asset = client
            .call_tool(
                CallToolRequestParams::new("get_asset".to_owned())
                    .with_arguments(args(json!({"serial_number": SERIAL, "volume": VOLUME}))),
            )
            .await
            .expect("get_asset must succeed");
        assert_eq!(
            asset.structured_content.as_ref().unwrap()["entry_count"],
            json!(2)
        );
        let invalid = client
            .call_tool(
                CallToolRequestParams::new("list_devices".to_owned())
                    .with_arguments(args(json!({"serial_number": "BADMARKER1", "page": 0}))),
            )
            .await
            .expect_err("invalid page must be an MCP protocol error");
        assert!(matches!(
            invalid,
            rmcp::service::ServiceError::McpError(ref error)
                if error.code == ErrorCode::INVALID_PARAMS
        ));
        let screenshot = client
            .call_tool(
                CallToolRequestParams::new("get_asset_screenshot".to_owned())
                    .with_arguments(args(json!({"serial_number": SERIAL, "volume": VOLUME}))),
            )
            .await
            .expect("get_asset_screenshot must succeed");
        assert!(matches!(
            screenshot.content.first(),
            Some(ContentBlock::Image(_))
        ));
        client
            .close()
            .await
            .expect("client must close the MCP connection cleanly");
    };
    // Drive both sides under a thread-local default dispatcher: on a
    // current-thread runtime, rmcp's internally spawned per-message tasks are
    // polled on this thread inside block_on, so they emit through this
    // subscriber too — request/result payload events are genuinely captured
    // at this boundary. The server future's result must not be silently
    // discarded.
    let (server_result, ()) = tracing::subscriber::with_default(subscriber, || {
        runtime.block_on(async { tokio::join!(server_future, client_future) })
    });
    server_result.expect("server future must complete successfully");

    String::from_utf8(
        output
            .lock()
            .expect("capture writer lock must remain usable")
            .clone(),
    )
    .expect("captured tracing output must be UTF-8")
}

async fn build_mcp(
    scope: ApplianceScope,
) -> (
    tokio::io::DuplexStream,
    MockServer,
    impl std::future::Future<Output = Result<rmcp::service::QuitReason, String>> + 'static,
) {
    let (server_transport, client_transport) = tokio::io::duplex(64 * 1024);
    let server = MockServer::start().await;
    let datto = DattoClient::new_for_testing(
        server.uri().parse().unwrap(),
        scope,
        USER,
        PASS,
        TEST_DEADLINE,
    )
    .unwrap_or_else(|e| panic!("client must build: {e}"));
    let server_future = async move {
        let running = BcdrServer::new(datto)
            .serve(server_transport)
            .await
            .expect("server initialization must succeed");
        running
            .waiting()
            .await
            .map_err(|error| format!("server did not shut down cleanly: {error}"))
    };
    (client_transport, server, server_future)
}

#[test]
fn diagnostic_log_policy_enforced_over_all_filters() {
    let fixture = jpeg_fixture();
    // Four passes: the production policy at trace, the default policy, the
    // directive-specific bypass attempt, and a raw unrestricted control that
    // proves request/result payload events ARE capturable at this boundary.
    let filtered = run_diagnostic_log_pass(
        dattobcdr_mcp::logging::build_stderr_filter(Some("trace")),
        true,
    );
    // Application events (payload-free by construction) are captured under
    // the thread-local default dispatcher — including those emitted from
    // rmcp's internally spawned tasks (our tool methods) — keeping the
    // absence assertions non-vacuous at this boundary.
    assert!(filtered.contains("diagnostic-policy-MARKER"), "{filtered}");
    assert!(filtered.contains("tool call"), "{filtered}");
    // Library events are suppressed at every level, including rmcp's peer
    // metadata (info) and protocol diagnostics (debug).
    assert!(
        !filtered.contains("Service started as server"),
        "{filtered}"
    );
    assert!(
        !filtered.contains("falling back to a supported version"),
        "{filtered}"
    );
    // Screenshot bytes, result payloads, credential markers, and the hostile
    // input never appear.
    assert!(!filtered.contains(&B64.encode(&fixture)), "{filtered}");
    assert!(!filtered.contains("reported_backup_entries"), "{filtered}");
    assert!(!filtered.contains(PASS), "{filtered}");
    assert!(!filtered.contains("BADMARKER1"), "{filtered}");

    // Default (None) policy behaves identically.
    let default_policy =
        run_diagnostic_log_pass(dattobcdr_mcp::logging::build_stderr_filter(None), true);
    assert!(
        default_policy.contains("diagnostic-policy-MARKER"),
        "{default_policy}"
    );
    assert!(
        !default_policy.contains(&B64.encode(&fixture)),
        "{default_policy}"
    );
    assert!(
        !default_policy.contains("Service started as server"),
        "{default_policy}"
    );

    // Positive control with an unrestricted filter at the same boundary:
    // rmcp's peer metadata, the tool-request payload (containing the hostile
    // serial marker), and the screenshot result payload (base64 fixture) all
    // reach the subscriber — proving the policy filter is what suppresses
    // them in the policy passes.
    let raw = run_diagnostic_log_pass(tracing_subscriber::EnvFilter::new("trace"), false);
    assert!(
        raw.contains("Service started as server"),
        "positive-control peer metadata: {raw}"
    );
    assert!(
        raw.contains(&B64.encode(&fixture)),
        "positive-control screenshot result payload: {raw}"
    );
    assert!(
        raw.contains("BADMARKER1"),
        "positive-control request payload: {raw}"
    );

    // The directive-specific bypass attempt is suppressed like every other
    // policy setting: operator directives never enter the filter.
    let bypass_attempt = run_diagnostic_log_pass(
        dattobcdr_mcp::logging::build_stderr_filter(Some("rmcp::service=trace")),
        true,
    );
    assert!(
        bypass_attempt.contains("diagnostic-policy-MARKER"),
        "{bypass_attempt}"
    );
    assert!(
        !bypass_attempt.contains("Service started as server"),
        "{bypass_attempt}"
    );
    assert!(
        !bypass_attempt.contains(&B64.encode(&fixture)),
        "{bypass_attempt}"
    );
    assert!(
        !bypass_attempt.contains("reported_backup_entries"),
        "{bypass_attempt}"
    );
    assert!(!bypass_attempt.contains(PASS), "{bypass_attempt}");
    assert!(!bypass_attempt.contains("BADMARKER1"), "{bypass_attempt}");
}
