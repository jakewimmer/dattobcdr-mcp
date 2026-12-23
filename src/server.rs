// pattern: Imperative Shell
//! MCP tool wiring: the eight read-only tools exposed over the Model Context
//! Protocol, backed by the guarded Datto client.
//!
//! Input validation problems (missing or malformed parameters, identifiers
//! outside the appliance allowlist) surface as standard MCP invalid-parameter
//! errors. Upstream and transport failures surface as sanitized tool error
//! results; raw bodies, credentials, and credential-bearing URLs never enter
//! either path.

use std::sync::Arc;

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as B64;
use rmcp::{
    ErrorData as McpError, RoleServer, ServerHandler, ServiceExt,
    handler::server::{router::tool::ToolRouter, wrapper::Parameters},
    model::{
        CallToolResult, ContentBlock, ErrorCode, Implementation, ServerCapabilities, ServerConfig,
    },
    tool, tool_handler, tool_router,
};

use crate::client::DattoClient;
use crate::error::Error;
use crate::input::{self, ActivityUnit};

/// A tool parameter set for list_devices.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct ListDevicesParams {
    /// Upstream page number (default 1).
    #[serde(default)]
    pub page: Option<u64>,
    /// Upstream page size, 1-100 (default 25).
    #[serde(default)]
    pub page_size: Option<u64>,
}

/// A tool parameter set for get_device.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct GetDeviceParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
}

/// A tool parameter set for list_assets.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct ListAssetsParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
    /// Upstream page number (default 1).
    #[serde(default)]
    pub page: Option<u64>,
    /// Upstream page size, 1-100 (default 25).
    #[serde(default)]
    pub page_size: Option<u64>,
}

/// A tool parameter set for get_asset.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct GetAssetParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
    /// Volume identifier, encoded as a single path segment.
    pub volume: String,
}

/// A tool parameter set for list_alerts.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct ListAlertsParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
    /// Upstream page number (default 1). The upstream alerts endpoint does
    /// not accept a page size parameter.
    #[serde(default)]
    pub page: Option<u64>,
}

/// A tool parameter set for list_vm_restores.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct ListVmRestoresParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
    /// Upstream page number (default 1).
    #[serde(default)]
    pub page: Option<u64>,
    /// Upstream page size, 1-100 (default 25).
    #[serde(default)]
    pub page_size: Option<u64>,
}

/// A tool parameter set for list_activity_logs.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct ListActivityLogsParams {
    /// Appliance serial number (ASCII letters and digits). Required even when
    /// no appliance allowlist is configured.
    pub serial_number: String,
    /// Look-back amount in the chosen unit (default 1).
    #[serde(default)]
    pub since: Option<u64>,
    /// Unit for the look-back window (default days).
    #[serde(default)]
    pub unit: Option<ActivityUnit>,
    /// Upstream page number (default 1).
    #[serde(default)]
    pub page: Option<u64>,
    /// Upstream page size, 1-100 (default 25).
    #[serde(default)]
    pub page_size: Option<u64>,
}

/// A tool parameter set for get_asset_screenshot.
#[derive(Debug, serde::Deserialize, schemars::JsonSchema)]
pub struct GetAssetScreenshotParams {
    /// Appliance serial number (ASCII letters and digits).
    pub serial_number: String,
    /// Volume identifier, encoded as a single path segment.
    pub volume: String,
}

pub struct BcdrServer {
    client: Arc<DattoClient>,
    tool_router: ToolRouter<Self>,
}

impl BcdrServer {
    pub fn new(client: DattoClient) -> Self {
        Self {
            client: Arc::new(client),
            tool_router: Self::tool_router(),
        }
    }

    /// Map a client input-validation error to a standard MCP invalid-parameter
    /// error. Caller-supplied values are safe to echo back to the caller.
    fn invalid_parameter(error: Error) -> McpError {
        let message = error.to_string();
        McpError::new(ErrorCode::INVALID_PARAMS, message, None)
    }

    /// Route a client error to either an invalid-parameter protocol error or
    /// a sanitized tool failure result.
    fn route_error(error: Error) -> Result<CallToolResult, McpError> {
        match error {
            Error::MissingParameter { .. }
            | Error::InvalidParameter { .. }
            | Error::ApplianceNotAllowed { .. } => Err(Self::invalid_parameter(error)),
            other => Ok(CallToolResult::error(vec![ContentBlock::text(
                other.to_string(),
            )])),
        }
    }

    /// Complete a JSON tool call: convert output to a structured result, or
    /// route the failure.
    fn run_tool(result: Result<serde_json::Value, Error>) -> Result<CallToolResult, McpError> {
        match result {
            Ok(output) => Ok(Self::json_result(output)),
            Err(error) => Self::route_error(error),
        }
    }
}

#[tool_router]
impl BcdrServer {
    #[tool(
        description = "List Datto BCDR appliances visible to the configured credentials. Returns one upstream page of device records filtered locally to the configured appliance allowlist; each record omits fetchable upstream URLs. Output includes the retrieval timestamp, scope_filtered, scope_dropped_records, more_pages, and the upstream (account-global) pagination metadata, which is not an authorized total.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn list_devices(
        &self,
        Parameters(params): Parameters<ListDevicesParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "list_devices", "tool call");
        let page = input::validate_page_params(params.page, params.page_size)
            .map_err(Self::invalid_parameter)?;
        Self::run_tool(self.client.list_devices(page).await)
    }

    #[tool(
        description = "Get one Datto BCDR appliance detail record by serial number, including agent, alert, and share summaries. Fetchable upstream URLs are removed. Requires the appliance to be inside the configured allowlist when one is set.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn get_device(
        &self,
        Parameters(params): Parameters<GetDeviceParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "get_device", "tool call");
        Self::run_tool(self.client.get_device(&params.serial_number).await)
    }

    #[tool(
        description = "List assets (agents and shares) protected by one appliance. Backup histories are replaced with their available counts; use get_asset for a volume's reported backup entries. Output includes the retrieval timestamp, scope_filtered, more_pages, and upstream (appliance-global) pagination metadata.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn list_assets(
        &self,
        Parameters(params): Parameters<ListAssetsParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "list_assets", "tool call");
        let page = input::validate_page_params(params.page, params.page_size)
            .map_err(Self::invalid_parameter)?;
        Self::run_tool(self.client.list_assets(&params.serial_number, page).await)
    }

    #[tool(
        description = "Get the backup entries reported for one asset volume: timestamps plus backup, local verification, and advanced verification details. This is what upstream reports for the volume, not an assertion of complete historical coverage. Returns at most 1000 entries and fails explicitly if upstream offers more.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn get_asset(
        &self,
        Parameters(params): Parameters<GetAssetParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "get_asset", "tool call");
        Self::run_tool(
            self.client
                .get_asset(&params.serial_number, &params.volume)
                .await,
        )
    }

    #[tool(
        description = "List alerts for one appliance, one upstream page at a time. The upstream alerts endpoint supports a page parameter only and applies its own default page size. Output includes the retrieval timestamp, scope_filtered, more_pages, and upstream pagination metadata.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn list_alerts(
        &self,
        Parameters(params): Parameters<ListAlertsParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "list_alerts", "tool call");
        let page =
            input::validate_page_params(params.page, None).map_err(Self::invalid_parameter)?;
        Self::run_tool(
            self.client
                .list_alerts(&params.serial_number, page.page)
                .await,
        )
    }

    #[tool(
        description = "List VM restores for one appliance, one upstream page at a time. Output includes the retrieval timestamp, scope_filtered, more_pages, and upstream pagination metadata.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn list_vm_restores(
        &self,
        Parameters(params): Parameters<ListVmRestoresParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "list_vm_restores", "tool call");
        let page = input::validate_page_params(params.page, params.page_size)
            .map_err(Self::invalid_parameter)?;
        Self::run_tool(
            self.client
                .list_vm_restores(&params.serial_number, page)
                .await,
        )
    }

    #[tool(
        description = "List appliance activity records attributable to one serial number. Always requires serial_number, even without an allowlist. The look-back window (since + unit, days/hours/minutes) is bounded at 30 days equivalent. Records are queried by target and re-filtered locally so records with ambiguous target metadata can never leak from another appliance. Output includes scope_filtered, scope_dropped_records, more_pages, and upstream pagination metadata.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn list_activity_logs(
        &self,
        Parameters(params): Parameters<ListActivityLogsParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "list_activity_logs", "tool call");
        let page = input::validate_page_params(params.page, params.page_size)
            .map_err(Self::invalid_parameter)?;
        let interval = input::validate_activity_interval(
            params.since.unwrap_or(1),
            params.unit.unwrap_or(ActivityUnit::Days),
        )
        .map_err(Self::invalid_parameter)?;
        let output = self
            .client
            .list_activity_logs(&params.serial_number, interval, page)
            .await;
        Self::run_tool(output)
    }

    #[tool(
        description = "Fetch the latest verification screenshot for one asset volume. Explicit invocation only; screenshots are never fetched automatically and are not persisted. Returns an MCP image content block (JPEG or PNG, validated by signature) plus a small text context with the serial, volume, media type, byte count, and fetch time. The capture time of the screenshot itself is whatever the image shows; no capture timestamp is asserted.",
        annotations(
            read_only_hint = true,
            destructive_hint = false,
            idempotent_hint = true,
            open_world_hint = true
        )
    )]
    async fn get_asset_screenshot(
        &self,
        Parameters(params): Parameters<GetAssetScreenshotParams>,
    ) -> Result<CallToolResult, McpError> {
        tracing::info!(target: "dattobcdr_mcp::server", tool = "get_asset_screenshot", "tool call");
        let screenshot = match self
            .client
            .get_asset_screenshot(&params.serial_number, &params.volume)
            .await
        {
            Ok(screenshot) => screenshot,
            Err(error) => return Self::route_error(error),
        };
        let encoded = B64.encode(&screenshot.bytes);
        let context = serde_json::json!({
            "serial_number": params.serial_number,
            "volume": params.volume,
            "mime_type": screenshot.format.mime_type(),
            "byte_count": screenshot.bytes.len(),
            "fetched_at_unix_seconds": screenshot.fetched_at_unix_seconds,
        });
        Ok(CallToolResult::success(vec![
            ContentBlock::image(encoded, screenshot.format.mime_type()),
            ContentBlock::text(context.to_string()),
        ]))
    }
}

impl BcdrServer {
    /// Build a tool result carrying both structured content and a compatible
    /// JSON text block.
    fn json_result(output: serde_json::Value) -> CallToolResult {
        let text = output.to_string();
        let mut result = CallToolResult::structured(output);
        result.content = vec![ContentBlock::text(text)];
        result
    }
}

#[tool_handler(router = self.tool_router)]
impl ServerHandler for BcdrServer {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_server_info(
                Implementation::new(env!("CARGO_PKG_NAME"), env!("CARGO_PKG_VERSION"))
                    .with_title("Datto BCDR inspector")
                    .with_description("Read-only MCP server for inspecting Datto BCDR appliances"),
            )
            .with_instructions(
                "Read-only inspection of Datto BCDR appliances: devices, assets, backup \
                 evidence, alerts, VM restores, activity, and screenshots. All operations \
                 are bounded, sanitized GET requests against the fixed Datto API origin.",
            )
    }
}

/// Serve the MCP server over the given byte transport until it closes.
pub async fn serve_over<S, E, A>(server: BcdrServer, transport: S) -> Result<(), McpError>
where
    S: rmcp::transport::IntoTransport<RoleServer, E, A>,
    E: std::error::Error + Send + Sync + 'static,
{
    let running = server.serve(transport).await.map_err(|error| {
        McpError::new(
            ErrorCode::INTERNAL_ERROR,
            format!("MCP server failed to start: {error}"),
            None,
        )
    })?;
    running.waiting().await.map_err(|error| {
        McpError::new(
            ErrorCode::INTERNAL_ERROR,
            format!("MCP server terminated: {error}"),
            None,
        )
    })?;
    Ok(())
}
