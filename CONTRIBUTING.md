# Contributing to dattobcdr-mcp

Contributions are welcome. This guide covers the local setup, required checks, and design guardrails for the project.

## Toolchain

The repository pins Rust `1.100.1` (edition 2024) in `rust-toolchain.toml`. If you have `rustup` installed, running `cargo` inside the repository installs and uses that toolchain automatically.

Dependencies in `Cargo.toml` are exact-pinned and tracked in `Cargo.lock`. Pass `--locked` to Cargo commands so local runs match CI.

## Running checks locally

CI (`.github/workflows/ci.yml`) runs on pull requests and pushes to `main` with read-only permissions, commit-pinned actions, and no access to any Datto endpoint. Run the same sequence before opening a pull request:

```bash
cargo fmt --all -- --check
cargo clippy --all-targets --locked -- -D warnings
cargo test --all-targets --locked
cargo build --release --locked
```

Tests use synthetic fixtures and loopback-only HTTP servers, with no Datto credentials configured. CI fetches dependencies and actions over the network but never contacts Datto. The suite covers four layers:

- **Unit tests** inside `src/` for config parsing, identifier validation, pagination/interval bounds, response normalization, and image signature checks.
- **HTTP integration tests** (`tests/client_wiremock.rs`) against loopback Wiremock servers.
- **In-process MCP tests** (`tests/mcp_integration.rs`) exercising tool registration, annotations, structured output, and error routing.
- **Subprocess stdio tests** (`tests/stdio_subprocess.rs`) running the compiled binary with isolated environments.

## Design guardrails

Keep these invariants intact when proposing changes:

- **Read-only surface:** Every upstream request must remain an HTTP `GET` against the fixed `https://api.datto.com/v1` origin with redirects disabled.
- **Bounded operations:** Preserve the per-operation deadline, streamed body limits, single-page list behavior, and explicit errors on oversized or inconsistent responses rather than silent truncation.
- **No secret or body leakage:** Error messages and `stderr` logs must never include credentials, raw upstream response bodies, or credential-bearing URLs.
- **Synthetic test data only:** Never commit real Datto credentials, appliance serials, hostnames, live response captures, or secret-manager reference URIs in code, tests, or documentation.

## License

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in this repository is dual-licensed under the [MIT License](LICENSE-MIT) and the [Apache License, Version 2.0](LICENSE-APACHE), without any additional terms or conditions.

<!--
Created with: [polytoken:copilot/gemini-4-neon-long(medium)@0kb1vz-widow]
-->
