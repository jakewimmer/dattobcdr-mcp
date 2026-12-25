# dattobcdr-mcp

`dattobcdr-mcp` is a read-only [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) server over stdio for inspecting Datto BCDR appliances. It exposes devices, protected assets (agents and shares), per-volume backup evidence, alerts, VM restores, appliance activity logs, and verification screenshots to MCP-compatible clients and agent harnesses.

This server is an evidence-inspection tool. It returns the structured data that the Datto BCDR API reports, with fetchable upstream URLs stripped, and makes no claim about backup recoverability or complete historical coverage.

## Requirements and installation

GitHub Releases from `v0.1.1` onward publish prebuilt archives for five platforms (four Unix `.tar.gz` archives and one Windows `x86_64` `.zip` archive) alongside `SHA256SUMS`. (`v0.1.0` shipped the four Unix archives and `SHA256SUMS`.) The `jakewimmer/tools` Homebrew tap installs only the four Unix platforms; Windows users download the ZIP archive directly from GitHub Releases.

### Install on macOS and Linux (Homebrew)

From `v0.1.0` onward, prebuilt binaries for macOS (`arm64` and `x86_64`) and Linux (`arm64` and `x86_64`) are distributed as a binary formula through the `jakewimmer/tools` Homebrew tap using this project's release archives:

```bash
brew install jakewimmer/tools/dattobcdr-mcp
```

There is deliberately no Homebrew entry for Windows.

### Install on Windows (GitHub Releases ZIP)

From `v0.1.1` onward, a prebuilt Windows `x86_64` archive (`dattobcdr-mcp-x86_64-pc-windows-msvc.zip`) containing a single root executable (`dattobcdr-mcp.exe`) is published on each [GitHub Release](https://github.com/jakewimmer/dattobcdr-mcp/releases).

1. Download `dattobcdr-mcp-x86_64-pc-windows-msvc.zip` and `SHA256SUMS` from the release page into the same directory.
2. Verify the archive checksum against `SHA256SUMS` (see [Verify release checksums](#verify-release-checksums)).
3. Extract the archive and confirm the binary runs:

```powershell
Expand-Archive -Path .\dattobcdr-mcp-x86_64-pc-windows-msvc.zip -DestinationPath .\dattobcdr-mcp
.\dattobcdr-mcp\dattobcdr-mcp.exe --version
```

Windows binary caveats:

- **Unsigned artifact:** `dattobcdr-mcp.exe` is unsigned (no code-signing service is configured). Windows SmartScreen or endpoint security policies may warn or require explicit approval before running it.
- **Tested host and runtime:** The binary is built with the `x86_64-pc-windows-msvc` target on GitHub Actions `windows-2025` (a Windows Server runner) and verified on that host before and after publication. Client Windows editions (such as Windows 10 or Windows 11) are not tested in CI, and target hosts may need the Microsoft Visual C++ runtime installed.

### Verify release checksums

Every GitHub Release includes a `SHA256SUMS` manifest listing the SHA-256 digest of every published archive.

On macOS or Linux (or in a shell with `sha256sum`), download the release assets and `SHA256SUMS` into one directory and run:

```bash
sha256sum -c SHA256SUMS
```

Pass `--ignore-missing` if you downloaded only the archive for your platform.

In Windows PowerShell, compare the output of `Get-FileHash` against the matching line in `SHA256SUMS`:

```powershell
(Get-FileHash -Algorithm SHA256 .\dattobcdr-mcp-x86_64-pc-windows-msvc.zip).Hash.ToLowerInvariant()
Select-String -Path .\SHA256SUMS -Pattern 'dattobcdr-mcp-x86_64-pc-windows-msvc\.zip'
```

### Build from source

`dattobcdr-mcp` is not published to crates.io. You can build it locally from source with Rust (edition 2024). The repository pins Rust `1.100.1` via `rust-toolchain.toml`, which `rustup` picks up automatically.

```bash
git clone https://github.com/jakewimmer/dattobcdr-mcp.git
cd dattobcdr-mcp
cargo build --release --locked
```

The release binary is written to `target/release/dattobcdr-mcp` (or `target\release\dattobcdr-mcp.exe` on Windows).

## Configuration

All configuration is validated at startup before the server touches MCP stdio or the network. If configuration is invalid, the process prints a concise message to `stderr` and exits with status `2`.

Startup is lazy about Datto connectivity: the server starts and answers MCP requests without contacting `api.datto.com` until a tool is called.

### Credentials

Supply your Datto BCDR API credentials through the launching process environment:

| Variable | Required | Description |
| --- | --- | --- |
| `DATTO_BCDR_API_USERNAME` | Yes | Datto BCDR API public key / username. |
| `DATTO_BCDR_API_PASSWORD` | Yes | Datto BCDR API private key / password. |

Empty strings are treated as missing. Credentials are never accepted as CLI flags so they don't appear in process listings or shell history.

### Appliance allowlist

By default, every appliance visible to your credentials is in scope. To restrict inspection to specific appliances, provide a comma-separated list of serial numbers using either:

- `--appliances SERIAL1,SERIAL2` (CLI flag)
- `DATTO_BCDR_APPLIANCES=SERIAL1,SERIAL2` (environment variable)

Precedence and validation rules:

- `--appliances` overrides `DATTO_BCDR_APPLIANCES` completely when both are present.
- Members are trimmed of surrounding whitespace, matched case-sensitively, and deduplicated byte-exactly.
- Each serial must be a nonempty string of ASCII letters and digits.
- Empty, whitespace-only, delimiter-only, or partially empty values (such as `""`, `","`, or `"SERIAL1,,SERIAL2"`) fail at startup. The server rejects them rather than silently broadening scope to the entire account.

### Logging

Diagnostic logs go to `stderr` (leaving `stdout` exclusively for MCP framing) and default to `info`. `RUST_LOG` accepts a bare level (`trace`, `debug`, `info`, `warn`, `error`, or `off`) for this server's own events; per-target directives are intentionally ignored because dependency-library events are suppressed for payload safety. Credentials and raw upstream response bodies are never logged.

## Running with an MCP client

Your MCP client or agent harness launches `dattobcdr-mcp` as a subprocess and talks to it over `stdin`/`stdout`.

### Plain environment variables

Export your credentials in the environment that launches the MCP client, then point the client at the built binary:

```bash
export DATTO_BCDR_API_USERNAME="your-api-username"
export DATTO_BCDR_API_PASSWORD="your-api-password"
```

```json
{
  "mcpServers": {
    "dattobcdr": {
      "command": "/absolute/path/to/dattobcdr-mcp",
      "args": ["--appliances", "SERIAL1,SERIAL2"]
    }
  }
}
```

On Windows, set `command` to the full path to `dattobcdr-mcp.exe`. Omit `args` if you don't want an appliance allowlist.

### Secret manager (1Password CLI)

To avoid keeping credentials in shell startup files or plain environment blocks, wrap the server with a secret-manager launcher such as the 1Password CLI (`op run`). Store your secret references in a local environment file outside version control and pass it to `op run`:

```json
{
  "mcpServers": {
    "dattobcdr": {
      "command": "op",
      "args": [
        "run",
        "--env-file",
        "/absolute/path/to/env-file",
        "--",
        "/absolute/path/to/dattobcdr-mcp",
        "--appliances",
        "SERIAL1,SERIAL2"
      ]
    }
  }
}
```

Your environment file defines `DATTO_BCDR_API_USERNAME` and `DATTO_BCDR_API_PASSWORD` using your secret manager's syntax; `dattobcdr-mcp` only sees the resolved environment variables in memory.

## Available tools

All eight tools are read-only and carry the MCP annotations `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, and `openWorldHint: true`.

| Tool | Parameters | Description |
| --- | --- | --- |
| `list_devices` | `page?`, `page_size?` | Fetches one upstream page of appliances and filters records locally to the allowlist. Records with missing or malformed serials are dropped and counted in `scope_dropped_records`. |
| `get_device` | `serial_number` | Fetches detail for one appliance, including agent, alert, and share summaries. Fetchable upstream URLs are removed. |
| `list_assets` | `serial_number`, `page?`, `page_size?` | Lists agents and shares protected by one appliance. Embedded backup arrays are replaced with `backup_history_count` to keep list responses compact; call `get_asset` for individual backup entries. |
| `get_asset` | `serial_number`, `volume` | Returns the backup entries the API reports for one volume (`timestamp`, `backup`, `localVerification`, `advancedVerification`, and any other fields upstream provides). Capped at 1,000 entries and fails explicitly if upstream returns more. |
| `list_alerts` | `serial_number`, `page?` | Lists one page of alerts for an appliance. The upstream alerts endpoint only accepts a page number and applies its own default page size. |
| `list_vm_restores` | `serial_number`, `page?`, `page_size?` | Lists one page of VM restores for an appliance. |
| `list_activity_logs` | `serial_number`, `since?`, `unit?`, `page?`, `page_size?` | Lists activity records for one appliance. `serial_number` is always required, even without an allowlist. Look-back defaults to `1` `days` (`unit`: `days`, `hours`, or `minutes`) and is capped at 30 days equivalent (`30` days, `720` hours, or `43200` minutes). Records are re-filtered locally to exact `targetType == "bcdr-device"` and `targetId == serial_number`, with filtered items counted in `scope_dropped_records`. |
| `get_asset_screenshot` | `serial_number`, `volume` | Fetches the latest verification screenshot for one volume. Only runs on explicit invocation and never writes to disk. Validates both the declared media type and the file signature (JPEG or PNG). |

Identifier rules:

- `serial_number` must contain only ASCII letters and digits.
- `volume` must be a single ASCII URL path segment (1–128 characters, no leading `.`, no `/`, `\`, `%`, `?`, `#`, or control characters).

## Response format and pagination

### JSON tool responses

Every successful JSON tool call returns both MCP `structuredContent` and an identical JSON text content block so clients that read either surface get the same data. Fetchable URL fields (object keys ending in `url`, case-insensitive) are recursively removed from upstream payloads.

All JSON tool responses include:

- `retrieved_at_unix_seconds` — UTC Unix timestamp when the server built the response.
- `rate_limit` — Object with `limit`, `remaining`, `reset`, and `retry_after` (bounded numeric strings) when upstream sent rate-limit headers, or `null` when absent. `null` implies nothing about your remaining API budget.

List tools (`list_devices`, `list_assets`, `list_alerts`, `list_vm_restores`, `list_activity_logs`) wrap their collection (`devices`, `assets`, `alerts`, `vm_restores`, or `activity`) with:

- `scope_filtered` — `true` when an appliance allowlist is active, `false` otherwise.
- `scope_dropped_records` — Number of records dropped by local scope or target-attribution filtering on this page.
- `more_pages` — `true` or `false` based on upstream page metadata, or `null` when upstream gave no `totalPages` value.
- `upstream_pagination` — Verbatim pagination object from the Datto API. These totals are account-global or appliance-global, **not** an authorized or post-filter count.

Single-resource tools return:

- `get_device`: `retrieved_at_unix_seconds`, `rate_limit`, and `device`.
- `get_asset`: `retrieved_at_unix_seconds`, `serial_number`, `volume`, `rate_limit`, `entry_count`, and `reported_backup_entries`.

### Screenshot responses

`get_asset_screenshot` returns two MCP content blocks:

1. An MCP image content block (`image/jpeg` or `image/png`) carrying the validated image bytes.
2. A JSON text content block with `serial_number`, `volume`, `mime_type`, `byte_count`, and `fetched_at_unix_seconds`.

No screenshot capture timestamp is asserted; the capture time is whatever the image itself shows.

### Pagination contract

Each list call issues exactly one upstream HTTP request. There is no automatic pagination or hidden looping, which keeps latency and API quota usage predictable.

- `page` defaults to `1` and must be a positive integer (`1` to `u32::MAX`).
- `page_size` defaults to `25` and must be between `1` and `100`.
- An empty filtered page can still return `more_pages: true` when matching appliances appear on later upstream pages.
- Inconsistent upstream pagination metadata (such as a returned `page` that differs from the requested page, or a `totalPages` count lower than a nonempty returned page) is rejected as an error instead of causing a paging loop.
- Responses exceeding their record cap (`100` items for list tools, `1,000` backup entries for `get_asset`) return an error rather than silently truncating data.

## Error handling

Errors split into two categories:

- **Input and scope errors** (missing or malformed parameters, out-of-range pagination or look-back values, or a `serial_number` outside the configured allowlist) return a standard MCP `INVALID_PARAMS` protocol error before any network request is made.
- **Upstream and transport errors** (HTTP status failures, timeouts, unexpected redirects, malformed JSON, schema violations, oversized bodies, or invalid images) return a sanitized MCP tool error result (`isError: true`).

Error messages never include raw upstream response bodies, credentials, or credential-bearing URLs. On HTTP 429 responses, any numeric rate-limit headers from upstream are included in the error message.

## HTTP behavior and limits

These limits are compiled in rather than configurable so callers get predictable bounds:

- **Fixed origin:** `https://api.datto.com/v1` (no CLI, environment, or tool override).
- **Method and auth:** `GET` only, with HTTP Basic auth attached per request.
- **No redirects:** HTTP redirects are disabled so credentials can never be forwarded to another host.
- **Timeout:** 30-second total deadline per tool call.
- **Body size limits:** 4 MiB for JSON responses and 8 MiB for screenshot images, enforced while streaming even when `Content-Length` is absent.
- **No retries:** Failed requests surface immediately to the caller.

## Security and trust boundary

- **Client-side allowlist:** `--appliances` and `DATTO_BCDR_APPLIANCES` are a client-side convenience filter, not a security boundary. Always use minimally privileged Datto BCDR API credentials.
- **Upstream attribution:** The Datto BCDR API exposes device-scoped endpoints under `/bcdr/device/{serial}/...` (per the published spec at `https://api.datto.com/v1/api/spec`). For serial-bearing tools, the server checks the allowlist before making a request and trusts the API's attribution of nested responses to the requested appliance. For `list_devices` and `list_activity_logs`, the server also re-filters returned records locally so malformed or ambiguous records can't leak across appliances.
- **Verification screenshots:** Screenshots can contain sensitive desktop or server screen content. `dattobcdr-mcp` only fetches a screenshot when `get_asset_screenshot` is explicitly invoked and never writes image bytes to disk or logs.

## Development and testing

Tests use synthetic fixtures and loopback-only HTTP servers, with no Datto credentials configured. CI fetches dependencies and actions over the network but never contacts Datto. The suite includes automated unit logic, Wiremock HTTP integration, in-process MCP integration, and stdio subprocess execution with environment isolation, running on both Linux and Windows (`windows-2025`).

CI runs tests with `cargo-nextest` pinned at `0.9.154`. To match CI locally, install it with `cargo install cargo-nextest --locked --version 0.9.154` (or use the installer at `https://get.nexte.st`).

Run the same checks that GitHub Actions runs on pull requests and pushes to `main`:

```bash
cargo fmt --all -- --check
cargo clippy --all-targets --locked -- -D warnings
cargo nextest run --all-targets --locked
python3 -m unittest discover -s tests/release
actionlint .github/workflows/ci.yml .github/workflows/dependabot-approve.yml .github/workflows/release.yml
cargo build --release --locked
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for contribution guidelines.

## Releases

Pushing a `vX.Y.Z` tag that matches the `Cargo.toml` package version triggers `.github/workflows/release.yml`. A gate checks that the tag binds to a commit reachable from `main` with a completed successful push-to-main CI run, then builds native binaries for five targets (`x86_64-unknown-linux-gnu`, `aarch64-unknown-linux-gnu`, `aarch64-apple-darwin`, `x86_64-apple-darwin`, and `x86_64-pc-windows-msvc`), packages deterministic `.tar.gz` archives for Unix, a `.zip` archive for Windows, and `SHA256SUMS`, runs an extracted-binary Windows smoke check before and after publication, independently verifies all published release bytes, and notifies the `jakewimmer/tools` Homebrew tap (which updates the four-platform Unix formula). A read-only `workflow_dispatch` build mode is available for pre-publication validation without writing a release.

Dependabot checks Cargo dependencies and GitHub Actions weekly (Monday `06:00 UTC`, 7-day cooldown on version updates; security updates are never delayed). Verified Dependabot minor and patch pull requests are auto-approved without merging, while major updates require manual review.

## License

Dual-licensed under either of:

- [MIT License](LICENSE-MIT)
- [Apache License, Version 2.0](LICENSE-APACHE)

at your option.

<!--
Created with: [polytoken:copilot/gemini-4-neon-long(medium)@0kb1vz-widow]
Last updated with: [polytoken:copilot/gemini-4-neon-long(medium)@0kb1vz-widow]
-->
