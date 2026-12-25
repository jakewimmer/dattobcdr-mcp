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

### CI topology and runner selection

`.github/workflows/ci.yml` splits work across three mandatory jobs behind one always-running aggregate job named `checks`:

- **`rust-checks` (`ubuntu-latest`):** Runs `cargo fmt`, `cargo clippy`, `cargo nextest`, and `cargo build --release --locked` on a full Linux VM.
- **`windows-tests` (`windows-2025`):** Runs native Windows tests (`cargo nextest run --all-targets --locked`), including the stdio subprocess and logging suites, with `AWS_LC_SYS_PREBUILT_NASM=1` because the runner has no NASM assembler installed.
- **`release-contracts` (`ubuntu-slim`):** Runs the Python release-contract test suite and pinned `actionlint`.
- **`checks` (`ubuntu-slim`, `if: always()`):** Evaluates all three mandatory job results and succeeds only when every mandatory job succeeded; any failed, cancelled, or skipped dependency fails `checks`.

`ubuntu-slim` is a minimal 1-CPU runner with a 15-minute cap. Use it only for lightweight jobs measured to fit (such as Python contract tests, `actionlint`, manifest generation, tap notification, and Dependabot metadata approval in `.github/workflows/dependabot-approve.yml`). Heavy Rust builds and tests stay on full VMs.

## Release process

### Version bump and tagging

1. Update `[package].version` in `Cargo.toml` to the new `X.Y.Z` version.
2. Refresh `Cargo.lock` for the workspace package only without shifting pinned dependencies:

```bash
cargo update -w
```

3. Merge the version bump to `main` and wait for the push-to-main CI run (`checks`) to complete successfully.
4. Push the matching `vX.Y.Z` tag pointing to that `main` commit.

Never move an existing release tag or replace published release assets; publish a new patch version instead.

### Release pipeline and asset contracts

`.github/workflows/release.yml` gates the tagged commit, builds and packages the target archives with `SHA256SUMS`, verifies the staged Windows binary, publishes the GitHub release, independently verifies all published release bytes and the published Windows binary, and notifies the `jakewimmer/tools` Homebrew tap.

Release asset contracts in `scripts/release/release_core.py` are versioned:

- **`v0.1.0`:** Exactly the four Unix `.tar.gz` archives (`aarch64-apple-darwin`, `x86_64-apple-darwin`, `aarch64-unknown-linux-gnu`, `x86_64-unknown-linux-gnu`) plus `SHA256SUMS` (5 assets).
- **`v0.1.1` and later:** Those five assets plus `dattobcdr-mcp-x86_64-pc-windows-msvc.zip` containing a single root `dattobcdr-mcp.exe` (6 assets). The Windows binary is built on `windows-2025` with the `x86_64-pc-windows-msvc` target and is unsigned.

Release runner pinning:

- `gate`, `publish`, `verify`, and the native build jobs stay on full VMs with OS-pinned labels (`ubuntu-24.04`, `ubuntu-24.04-arm`, `macos-15`, `macos-15-intel`, `windows-2025`). Pinning the OS release prevents rolling `latest` images from silently raising glibc or OS requirements for release binaries.
- Lightweight release jobs (`manifest`, `notify-tap`, and the read-only `workflow_dispatch` `slim-capability-probe`) run on `ubuntu-slim`.

### Windows release smoke verification

`scripts/release/windows_smoke.py` validates the Windows ZIP both before publication (`staged-windows-smoke`) and after publication (`published-windows-smoke`) on `windows-2025`:

- Verifies that the staging/download directory holds only `dattobcdr-mcp-x86_64-pc-windows-msvc.zip` and `SHA256SUMS`, confirms the manifest and ZIP structure, and checks the SHA-256 digest.
- Extracts `dattobcdr-mcp.exe` into a fresh temporary directory and runs `--version` (exact version match) and `--help` with Datto credential environment variables scrubbed.
- Runs an MCP stdio session (`initialize`, `notifications/initialized`, `tools/list`) with synthetic credentials, asserting JSON-RPC-only `stdout`, the exact eight-tool inventory, credential-free `stderr`, and exit status `0` on `stdin` EOF without contacting Datto.

`notify-tap` runs only after both `verify` and `published-windows-smoke` succeed. The `jakewimmer/homebrew-tools` tap verifies the full release (including the Windows ZIP) while rendering only the four Unix targets in `Formula/dattobcdr-mcp.rb`. If a tap notification is missed or needs to be re-run, replay it via `workflow_dispatch` on `.github/workflows/update-cask.yml` in `jakewimmer/homebrew-tools` with the target `tag` (`vX.Y.Z`).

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
Last updated with: [polytoken:copilot/gemini-4-neon-long(medium)@0kb1vz-widow]
-->
