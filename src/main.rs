// pattern: Imperative Shell
//! Stdio executable entry point: parse CLI arguments, load configuration from
//! the environment, initialize stderr logging, and serve the MCP server over
//! stdio until EOF.

use clap::Parser;
use dattobcdr_mcp::config::{self, Config};

/// Read-only MCP server for inspecting Datto BCDR appliances.
#[derive(Parser)]
#[command(name = "dattobcdr-mcp", version, about)]
struct Cli {
    /// Comma-separated appliance serial allowlist. Overrides
    /// DATTO_BCDR_APPLIANCES entirely; absent from both sources, every
    /// appliance visible to the credentials is in scope.
    #[arg(long, value_name = "SERIALS")]
    appliances: Option<String>,
}

fn load_config() -> Result<Config, dattobcdr_mcp::error::Error> {
    let cli = Cli::parse();
    let env_appliances = std::env::var(config::ENV_APPLIANCES).ok();
    let appliance_list = config::prefer_cli(cli.appliances.as_deref(), env_appliances.as_deref());
    let username = std::env::var(config::ENV_USERNAME).ok();
    let password = std::env::var(config::ENV_PASSWORD).ok();
    Config::from_sources(
        username.as_deref(),
        password.as_deref(),
        appliance_list.as_deref(),
    )
}

fn main() {
    let config = match load_config() {
        Ok(config) => config,
        Err(error) => {
            // The error message names the problem, never credential values.
            eprintln!("configuration error: {error}");
            std::process::exit(2);
        }
    };
    dattobcdr_mcp::logging::init_tracing();

    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .unwrap_or_else(|error| {
            eprintln!("failed to start the async runtime: {error}");
            std::process::exit(1);
        });

    let exit_code = runtime.block_on(async move {
        let client = match dattobcdr_mcp::client::DattoClient::new(&config) {
            Ok(client) => client,
            Err(error) => {
                eprintln!("failed to initialize the Datto client: {error}");
                return 1;
            }
        };
        let server = dattobcdr_mcp::server::BcdrServer::new(client);
        let transport = rmcp::transport::stdio();
        match dattobcdr_mcp::server::serve_over(server, transport).await {
            Ok(()) => 0,
            Err(error) => {
                eprintln!("MCP server error: {error}");
                1
            }
        }
    });
    std::process::exit(exit_code);
}
