//! In-process MCP integration: the real BcdrServer and a real rmcp client over
//! a tokio duplex transport, exercising real tools through the real HTTP client
//! against loopback doubles. All fixtures are synthetic.

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as B64;
use dattobcdr_mcp::client::DattoClient;
use dattobcdr_mcp::config::ApplianceScope;
use dattobcdr_mcp::server::BcdrServer;
use rmcp::model::{CallToolRequestParams, ContentBlock, ErrorCode, JsonObject, Tool};
use rmcp::{RoleClient, ServiceExt, service::RunningService};
use serde_json::{Value, json};
use tokio::task::JoinHandle;
use wiremock::MockServer;

const USER: &str = "dummy-user";
const PASS: &str = "dummy-pass";
const SERIAL: &str = "SERIAL7";
const VOLUME: &str = "VOL1";
const GOOD: &str = "GOOD1";
const TEST_DEADLINE: std::time::Duration = std::time::Duration::from_secs(5);

struct McpHarness {
    client: RunningService<RoleClient, ()>,
    server: MockServer,
    server_task: JoinHandle<()>,
}

fn args(value: Value) -> JsonObject {
    value
        .as_object()
        .expect("tool arguments must be an object")
        .clone()
}

async fn spawn_mcp(scope: ApplianceScope) -> McpHarness {
    let (client_transport, server, server_future) = build_mcp(scope).await;
    let server_task = tokio::spawn(async move {
        server_future
            .await
            .expect("server future must shut down cleanly");
    });
    let client = ().serve(client_transport).await.unwrap_or_else(|e| {
        panic!("client initialization must succeed: {e}");
    });
    McpHarness {
        client,
        server,
        server_task,
    }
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
            .map_err(|error| error.to_string())?;
        running.waiting().await.map_err(|error| error.to_string())
    };
    (client_transport, server, server_future)
}

impl McpHarness {
    async fn list_tools(&self) -> Vec<Tool> {
        self.client
            .list_tools(None)
            .await
            .unwrap_or_else(|e| panic!("tools/list must succeed: {e}"))
            .tools
    }

    async fn call(
        &self,
        name: &str,
        arguments: Value,
    ) -> Result<rmcp::model::CallToolResult, rmcp::service::ServiceError> {
        self.client
            .call_tool(CallToolRequestParams::new(name.to_owned()).with_arguments(args(arguments)))
            .await
    }

    async fn call_ok(&self, name: &str, arguments: Value) -> rmcp::model::CallToolResult {
        self.call(name, arguments)
            .await
            .unwrap_or_else(|e| panic!("{name} must succeed: {e}"))
    }

    async fn shutdown(self) {
        drop(self.client);
        tokio::time::timeout(TEST_DEADLINE, self.server_task)
            .await
            .expect("server task must shut down before the deadline")
            .expect("server task must not panic");
    }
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

#[tokio::test]
async fn mcp_tool_inventory_and_schemas() {
    let harness = spawn_mcp(ApplianceScope::All).await;
    let tools = harness.list_tools().await;
    let mut names: Vec<&str> = tools.iter().map(|t| t.name.as_ref()).collect();
    names.sort_unstable();
    assert_eq!(
        names,
        vec![
            "get_asset",
            "get_asset_screenshot",
            "get_device",
            "list_activity_logs",
            "list_alerts",
            "list_assets",
            "list_devices",
            "list_vm_restores",
        ],
        "exactly the eight documented tools must be discoverable"
    );
    // The account-wide agent list tool must be absent.
    assert!(!names.iter().any(|n| n.contains("agent")));

    for tool in &tools {
        let schema = &tool.input_schema;
        assert_eq!(
            schema.get("type").and_then(Value::as_str),
            Some("object"),
            "{} input schema must be an object",
            tool.name
        );
        assert!(
            schema.get("properties").is_some(),
            "{} must declare properties",
            tool.name
        );
        assert!(
            tool.description.is_some(),
            "{} must have an actionable description",
            tool.name
        );
        let annotations = tool
            .annotations
            .as_ref()
            .unwrap_or_else(|| panic!("{} must declare annotations", tool.name));
        assert_eq!(annotations.read_only_hint, Some(true));
        assert_eq!(annotations.destructive_hint, Some(false));
        assert_eq!(annotations.idempotent_hint, Some(true));
        assert_eq!(annotations.open_world_hint, Some(true));
    }

    // Every serial-bearing tool declares serial_number as required.
    for tool in &tools {
        let required: Vec<&str> = tool
            .input_schema
            .get("required")
            .and_then(Value::as_array)
            .map(|items| items.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        let serial_bearing = tool.name.as_ref() != "list_devices";
        let declares_serial = required.contains(&"serial_number");
        assert_eq!(
            declares_serial, serial_bearing,
            "{} serial_number requirement mismatch",
            tool.name
        );
    }
    harness.shutdown().await;
}

#[tokio::test]
async fn mcp_tools_http_roundtrip() {
    let harness = spawn_mcp(ApplianceScope::All).await;
    let server = &harness.server;
    // list_devices
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path("/bcdr/device"))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(envelope(
            json!([{"serialNumber": SERIAL, "name": "appliance"}]),
            pagination(1, 25, 1, 1),
        )))
        .mount(server)
        .await;
    // get_device
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!("/bcdr/device/{SERIAL}")))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(json!({
            "serialNumber": SERIAL, "name": "appliance", "remoteWebUrl": "https://drop.me/x"
        })))
        .mount(server)
        .await;
    // list_assets + get_asset
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!(
            "/bcdr/device/{SERIAL}/asset"
        )))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(envelope(
            json!([{"name": "web", "volume": VOLUME, "backups": [1, 2, 3]}]),
            pagination(1, 25, 1, 1),
        )))
        .mount(server)
        .await;
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!(
            "/bcdr/device/{SERIAL}/asset/{VOLUME}"
        )))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(json!([
            {"timestamp": "t", "backup": {"status": "ok"}}
        ])))
        .mount(server)
        .await;
    // list_alerts + list_vm_restores
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!(
            "/bcdr/device/{SERIAL}/alert"
        )))
        .respond_with(
            wiremock::ResponseTemplate::new(200)
                .set_body_json(envelope(json!([]), pagination(1, 100, 1, 0))),
        )
        .mount(server)
        .await;
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!(
            "/bcdr/device/{SERIAL}/vm-restores"
        )))
        .respond_with(
            wiremock::ResponseTemplate::new(200)
                .set_body_json(envelope(json!([]), pagination(1, 25, 1, 0))),
        )
        .mount(server)
        .await;
    // list_activity_logs
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path("/report/activity-log"))
        .respond_with(wiremock::ResponseTemplate::new(200).set_body_json(envelope(
            json!([{"targetType": "bcdr-device", "targetId": SERIAL, "action": "a"}]),
            pagination(1, 25, 1, 1),
        )))
        .mount(server)
        .await;

    let result = harness.call_ok("list_devices", json!({})).await;
    let structured = result
        .structured_content
        .as_ref()
        .unwrap_or_else(|| panic!("list_devices must return structured content"));
    assert_eq!(structured["devices"][0]["serialNumber"], json!(SERIAL));
    assert_eq!(structured["upstream_pagination"]["count"], json!(1));
    // The text content carries the same JSON payload.
    let text = &result.content[0];
    let Value::String(ref text_json) = serde_json::to_value(text).unwrap()["text"] else {
        panic!("first content block must be text");
    };
    let parsed: Value = serde_json::from_str(text_json).expect("text must be valid JSON");
    assert_eq!(parsed["devices"][0]["serialNumber"], json!(SERIAL));

    let result = harness
        .call_ok("get_device", json!({"serial_number": SERIAL}))
        .await;
    let structured = result.structured_content.as_ref().unwrap();
    assert_eq!(structured["device"]["serialNumber"], json!(SERIAL));
    assert!(structured["device"].get("remoteWebUrl").is_none());

    let result = harness
        .call_ok("list_assets", json!({"serial_number": SERIAL}))
        .await;
    let structured = result.structured_content.as_ref().unwrap();
    assert_eq!(structured["assets"][0]["backup_history_count"], json!(3));

    let result = harness
        .call_ok(
            "get_asset",
            json!({"serial_number": SERIAL, "volume": VOLUME}),
        )
        .await;
    let structured = result.structured_content.as_ref().unwrap();
    assert_eq!(structured["entry_count"], json!(1));

    for (name, arguments) in [
        ("list_alerts", json!({"serial_number": SERIAL})),
        ("list_vm_restores", json!({"serial_number": SERIAL})),
        (
            "list_activity_logs",
            json!({"serial_number": SERIAL, "since": 1, "unit": "days"}),
        ),
    ] {
        let result = harness.call_ok(name, arguments).await;
        let structured = result.structured_content.as_ref().unwrap_or_else(|| {
            panic!("{name} must return structured content");
        });
        assert!(
            structured.get("more_pages").is_some(),
            "{name} must expose more_pages"
        );
    }
    harness.shutdown().await;
}

#[tokio::test]
async fn mcp_scoped_tool_inventory_denial() {
    let harness = spawn_mcp(ApplianceScope::AllowList(
        [GOOD.to_owned()].into_iter().collect(),
    ))
    .await;
    let tools = harness.list_tools().await;
    // Derive the denial matrix from the actual inventory.
    for tool in &tools {
        let required: Vec<&str> = tool
            .input_schema
            .get("required")
            .and_then(Value::as_array)
            .map(|items| items.iter().filter_map(Value::as_str).collect())
            .unwrap_or_default();
        if !required.contains(&"serial_number") {
            continue;
        }
        let name = tool.name.as_ref();
        let mut arguments = json!({"serial_number": "OTHER9"});
        if required.contains(&"volume") {
            arguments["volume"] = json!(VOLUME);
        }
        let error = harness
            .call(name, arguments)
            .await
            .err()
            .unwrap_or_else(|| panic!("{name} with a disallowed serial must be denied"));
        // A denial must surface as a protocol-level invalid-parameter error.
        assert!(
            matches!(error, rmcp::service::ServiceError::McpError(ref e) if e.code == ErrorCode::INVALID_PARAMS),
            "{name} denial must be invalid-params, got {error:?}"
        );
    }
    assert!(
        harness
            .server
            .received_requests()
            .await
            .expect("request recording must be enabled")
            .is_empty(),
        "scope denial must produce zero upstream requests"
    );
    harness.shutdown().await;
}

#[tokio::test]
async fn mcp_scoped_denial_is_invalid_params() {
    let harness = spawn_mcp(ApplianceScope::AllowList(
        [GOOD.to_owned()].into_iter().collect(),
    ))
    .await;
    let error = harness
        .call("get_device", json!({"serial_number": "OTHER9"}))
        .await
        .expect_err("denial must be a protocol error");
    match error {
        rmcp::service::ServiceError::McpError(mcp_error) => {
            assert_eq!(mcp_error.code, ErrorCode::INVALID_PARAMS);
            assert!(
                mcp_error.message.contains("allowlist"),
                "denial message must explain the scope: {}",
                mcp_error.message
            );
        }
        other => panic!("expected McpError, got {other:?}"),
    }
    harness.shutdown().await;
}

#[tokio::test]
async fn mcp_image_bytes_roundtrip() {
    let harness = spawn_mcp(ApplianceScope::All).await;
    let fixture = jpeg_fixture();
    wiremock::Mock::given(wiremock::matchers::method("GET"))
        .and(wiremock::matchers::path(format!(
            "/bcdr/device/{SERIAL}/asset/{VOLUME}/screenshot/latest"
        )))
        .respond_with(
            wiremock::ResponseTemplate::new(200).set_body_raw(fixture.clone(), "image/jpeg"),
        )
        .mount(&harness.server)
        .await;

    let result = harness
        .call_ok(
            "get_asset_screenshot",
            json!({"serial_number": SERIAL, "volume": VOLUME}),
        )
        .await;
    assert!(
        result.structured_content.is_none(),
        "screenshot results carry image + text content, not structured JSON"
    );
    assert_eq!(result.content.len(), 2);
    let encoded = match &result.content[0] {
        ContentBlock::Image(image) => {
            assert_eq!(image.mime_type, "image/jpeg");
            image.data.clone()
        }
        other => panic!("first content block must be an image, got {other:?}"),
    };
    let decoded = B64
        .decode(encoded)
        .expect("image data must be valid base64");
    assert_eq!(decoded, fixture, "image bytes must round-trip exactly");
    let Value::String(ref context) = serde_json::to_value(&result.content[1]).unwrap()["text"]
    else {
        panic!("second content block must be text");
    };
    let context: Value = serde_json::from_str(context).expect("context must be valid JSON");
    assert_eq!(context["serial_number"], json!(SERIAL));
    assert_eq!(context["volume"], json!(VOLUME));
    assert_eq!(context["mime_type"], json!("image/jpeg"));
    assert_eq!(context["byte_count"], json!(fixture.len()));
    assert!(context["fetched_at_unix_seconds"].is_u64());
    harness.shutdown().await;
}
