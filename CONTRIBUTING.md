# Contributing to dattobcdr-mcp

Contributions are welcome. This guide covers the local setup, required checks, and design guardrails for the project.

## Toolchain

The repository pins Rust `1.100.1` (edition 2024) in `rust-toolchain.toml`. If you have `rustup` installed, running `cargo` inside the repository installs and uses that toolchain automatically.

Dependencies in `Cargo.toml` are exact-pinned and tracked in `Cargo.lock`. Pass `--locked` to Cargo commands so local runs match CI.

## Running checks locally

CI (`.github/workflows/ci.yml`) runs on pull requests and pushes to `main` with read-only permissions, commit-pinned actions, and no access to any Datto endpoint. CI pins `cargo-nextest` at `0.9.154`; install it locally with `cargo install cargo-nextest --locked --version 0.9.154` (or via `https://get.nexte.st`) for CI parity.

Run the same sequence before opening a pull request:

```bash
cargo fmt --all -- --check
cargo clippy --all-targets --locked -- -D warnings
cargo nextest run --all-targets --locked
python3 -m unittest discover -s tests/release
actionlint .github/workflows/ci.yml .github/workflows/dependabot-approve.yml .github/workflows/release.yml
cargo build --release --locked
```

Tests use synthetic fixtures and loopback-only HTTP servers, with no Datto credentials configured. CI fetches dependencies and actions over the network but never contacts Datto. The Rust suite covers four layers:

- **Unit tests** inside `src/` for config parsing, identifier validation, pagination/interval bounds, response normalization, and image signature checks.
- **HTTP integration tests** (`tests/client_wiremock.rs`) against loopback Wiremock servers.
- **In-process MCP tests** (`tests/mcp_integration.rs`) exercising tool registration, annotations, structured output, and error routing.
- **Subprocess stdio tests** (`tests/stdio_subprocess.rs`) running the compiled binary with isolated environments.

`tests/release` adds a Python unittest suite validating the release-pipeline scripts and contracts, and `actionlint` validates the GitHub Actions workflow files.

## Release process

To cut a release, push a `vX.Y.Z` tag pointing to a `main` commit whose `Cargo.toml` version matches `X.Y.Z` and whose push-to-main CI run has already passed. `.github/workflows/release.yml` gates the commit, builds and packages the four target archives with `SHA256SUMS`, publishes and verifies the GitHub release, and notifies the `jakewimmer/tools` Homebrew tap. Never move an existing release tag or replace published release assets; publish a new patch version instead.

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
