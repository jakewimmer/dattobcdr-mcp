//! dattobcdr-mcp: a read-only MCP server for inspecting Datto BCDR appliances.
//!
//! The crate is a single package: pure configuration, validation, and
//! normalization logic (functional core) plus a thin HTTP client, MCP server,
//! and stdio executable (imperative shell).
pub mod client;
pub mod config;
pub mod error;
pub mod identifiers;
pub mod image;
pub mod input;
pub mod limits;
pub mod logging;
pub mod normalize;
pub mod server;
