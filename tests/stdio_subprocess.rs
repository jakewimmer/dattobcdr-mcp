//! Executable stdio tests: handshake, tool inventory, invalid inputs, config
//! errors, clean EOF, and protocol-only stdout, all without Datto credentials
//! or network access.
//!
//! Every subprocess runs with a cleared environment so inherited real
//! credentials can never be used; only explicitly supplied synthetic values
//! and (on Windows) loader-required system variables are visible to the
//! binary.

use std::process::Stdio;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use serde_json::{Value, json};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::process::{Child, ChildStderr, ChildStdin, ChildStdout, Command};

const BIN: &str = env!("CARGO_BIN_EXE_dattobcdr-mcp");
const SYNTHETIC_USER: &str = "synthetic-user";
const SYNTHETIC_PASS: &str = "synthetic-pass";

/// Windows system variables the process loader and Winsock need even in a
/// cleared environment. Only these OS-level values are inherited; credentials
/// and application configuration never are. Without SystemRoot a cleared
/// environment cannot start a Windows process at all.
#[cfg(windows)]
const REQUIRED_WINDOWS_SYSTEM_VARS: [&str; 5] =
    ["SystemRoot", "SystemDrive", "COMSPEC", "TEMP", "TMP"];

fn isolated_command(extra_env: &[(&str, &str)]) -> Command {
    let mut cmd = Command::new(BIN);
    cmd.env_clear();
    cmd.env(
        "PATH",
        std::env::var("PATH").unwrap_or_else(|_| "/usr/bin:/bin".to_owned()),
    );
    #[cfg(windows)]
    for name in REQUIRED_WINDOWS_SYSTEM_VARS {
        if let Ok(value) = std::env::var(name) {
            cmd.env(name, value);
        }
    }
    for (name, value) in extra_env {
        cmd.env(name, value);
    }
    cmd.stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    cmd
}

struct StdioProcess {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
    stderr: ChildStderr,
}

impl StdioProcess {
    fn spawn(extra_env: &[(&str, &str)]) -> Self {
        let mut child = isolated_command(extra_env).spawn().expect("spawn server");
        let stdin = child.stdin.take().expect("stdin piped");
        let stdout = BufReader::new(child.stdout.take().expect("stdout piped"));
        let stderr = child.stderr.take().expect("stderr piped");
        Self {
            child,
            stdin: Some(stdin),
            stdout,
            stderr,
        }
    }

    async fn send(&mut self, frame: Value) {
        let stdin = self.stdin.as_mut().expect("stdin still open for writing");
        stdin
            .write_all(format!("{frame}\n").as_bytes())
            .await
            .expect("write request");
        stdin.flush().await.expect("flush request");
    }

    /// Close the write half, signalling EOF to the server.
    fn close_stdin(&mut self) {
        self.stdin.take().expect("stdin still present");
    }

    /// Read one line-delimited JSON-RPC frame and verify it parses as protocol.
    async fn read_frame(&mut self, expected_id: u64) -> Value {
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(5), self.stdout.read_line(&mut line))
            .await
            .expect("a response line within 5s")
            .expect("read stdout");
        assert!(
            line.ends_with('\n'),
            "stdout frames must be line-delimited: {line:?}"
        );
        let frame: Value = serde_json::from_str(&line)
            .unwrap_or_else(|e| panic!("stdout must parse as JSON: {line:?}: {e}"));
        assert_eq!(
            frame["jsonrpc"],
            json!("2.0"),
            "stdout frames must be JSON-RPC: {line:?}"
        );
        assert_eq!(frame["id"], json!(expected_id), "frame: {line:?}");
        frame
    }

    async fn initialize(&mut self) {
        self.send(json!({
            "jsonrpc": "2.0", "id": 0, "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "stdio-test", "version": "0.0.0"}
            }
        }))
        .await;
        let init = self.read_frame(0).await;
        assert_eq!(
            init["result"]["serverInfo"]["name"],
            json!("dattobcdr-mcp"),
            "initialize result: {init}"
        );
        self.send(json!({"jsonrpc": "2.0", "method": "notifications/initialized"}))
            .await;
    }

    async fn drain_stderr(&mut self) -> String {
        let mut stderr = Vec::new();
        self.stderr
            .read_to_end(&mut stderr)
            .await
            .expect("read stderr through EOF");
        String::from_utf8_lossy(&stderr).into_owned()
    }
}

async fn wait_with_timeout(child: &mut Child, label: &str) -> std::process::ExitStatus {
    tokio::time::timeout(Duration::from_secs(10), child.wait())
        .await
        .unwrap_or_else(|_| panic!("{label}: process must exit promptly"))
        .expect("wait on child")
}

#[tokio::test]
async fn stdio_initialize_inventory_eof() {
    let mut process = StdioProcess::spawn(&[
        ("DATTO_BCDR_API_USERNAME", SYNTHETIC_USER),
        ("DATTO_BCDR_API_PASSWORD", SYNTHETIC_PASS),
    ]);
    process.initialize().await;

    process
        .send(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        .await;
    let tools = process.read_frame(1).await;
    let mut names: Vec<&str> = tools["result"]["tools"]
        .as_array()
        .expect("tools array")
        .iter()
        .map(|t| t["name"].as_str().expect("tool name"))
        .collect();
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
        ]
    );

    // EOF on stdin must shut the server down promptly with success.
    process.close_stdin();
    let status = wait_with_timeout(&mut process.child, "EOF shutdown").await;
    assert_eq!(status.code(), Some(0), "clean EOF must exit 0");
}

#[tokio::test]
async fn stdio_invalid_config() {
    // Missing credentials fail clearly before any protocol traffic.
    let mut child = isolated_command(&[]).spawn().expect("spawn server");
    let mut stdout_pipe = child.stdout.take().expect("stdout piped");
    let mut stderr_pipe = child.stderr.take().expect("stderr piped");
    let status = wait_with_timeout(&mut child, "invalid config").await;
    assert_eq!(status.code(), Some(2), "missing credentials must exit 2");
    let mut stdout = Vec::new();
    let _ = stdout_pipe.read_to_end(&mut stdout).await;
    assert!(
        stdout.is_empty(),
        "no protocol frames may be produced on config failure: {:?}",
        String::from_utf8_lossy(&stdout)
    );
    let mut stderr = Vec::new();
    let _ = stderr_pipe.read_to_end(&mut stderr).await;
    let stderr = String::from_utf8_lossy(&stderr);
    assert!(
        stderr.contains("configuration error") && stderr.contains("DATTO_BCDR_API_USERNAME"),
        "stderr must name the configuration problem: {stderr}"
    );

    // An explicitly configured-but-invalid allowlist also fails clearly, and
    // credential values never reach stderr.
    let mut process = StdioProcess::spawn(&[
        ("DATTO_BCDR_API_USERNAME", "marker-user-7Q"),
        ("DATTO_BCDR_API_PASSWORD", "marker-pass-Zz9"),
        ("DATTO_BCDR_APPLIANCES", ","),
    ]);
    let status = wait_with_timeout(&mut process.child, "invalid allowlist").await;
    assert_eq!(status.code(), Some(2), "invalid allowlist must exit 2");
    let stderr = process.drain_stderr().await;
    assert!(
        stderr.contains("allowlist"),
        "stderr must explain the allowlist problem: {stderr}"
    );
    assert!(
        !stderr.contains("marker-user-7Q") && !stderr.contains("marker-pass-Zz9"),
        "credential values must never reach stderr: {stderr}"
    );
}

#[tokio::test]
async fn stdio_stdout_is_protocol_only() {
    let mut process = StdioProcess::spawn(&[
        ("DATTO_BCDR_API_USERNAME", SYNTHETIC_USER),
        ("DATTO_BCDR_API_PASSWORD", SYNTHETIC_PASS),
    ]);
    process.initialize().await;
    process
        .send(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        .await;
    let _tools = process.read_frame(1).await;
    // Invalid tool input produces a JSON-RPC error frame with zero network.
    process
        .send(json!({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_device", "arguments": {"serial_number": "a/b"}}
        }))
        .await;
    let error_frame = process.read_frame(2).await;
    assert!(
        error_frame["error"].is_object(),
        "invalid serial must produce an error frame: {error_frame}"
    );

    // EOF on stdin, then verify clean shutdown and credential-free stderr.
    process.close_stdin();
    let status = wait_with_timeout(&mut process.child, "protocol-only shutdown").await;
    assert_eq!(status.code(), Some(0));

    let mut remaining_stdout = Vec::new();
    process
        .stdout
        .read_to_end(&mut remaining_stdout)
        .await
        .expect("read remaining stdout through EOF");
    if !remaining_stdout.is_empty() {
        let remaining = String::from_utf8(remaining_stdout)
            .expect("remaining stdout must be UTF-8 protocol text");
        for line in remaining.lines().filter(|line| !line.is_empty()) {
            let frame: Value = serde_json::from_str(line).unwrap_or_else(|e| {
                panic!("remaining stdout line must parse as JSON: {line:?}: {e}")
            });
            assert_eq!(
                frame.get("jsonrpc").and_then(Value::as_str),
                Some("2.0"),
                "remaining frame: {frame}"
            );
        }
    }

    let stderr = process.drain_stderr().await;
    assert!(
        !stderr.contains(SYNTHETIC_USER) && !stderr.contains(SYNTHETIC_PASS),
        "credentials must never reach stderr: {stderr}"
    );
}

#[tokio::test]
async fn stdio_trace_logging_stays_payload_free() {
    for rust_log in ["trace", "rmcp::service=trace"] {
        let mut process = StdioProcess::spawn(&[
            ("DATTO_BCDR_API_USERNAME", SYNTHETIC_USER),
            ("DATTO_BCDR_API_PASSWORD", SYNTHETIC_PASS),
            // Restrict scope so the hostile-marker serial below is denied
            // before any HTTP request could ever leave the process.
            ("DATTO_BCDR_APPLIANCES", "GOODSERIAL1"),
            ("RUST_LOG", rust_log),
        ]);
        process.initialize().await;
        process
            .send(json!({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
            .await;
        let tools = process.read_frame(1).await;
        let tool_list_text = serde_json::to_string(&tools).expect("tools response must serialize");
        assert!(tool_list_text.contains("Fetch the latest verification screenshot"));
        process
            .send(json!({
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "get_device", "arguments": {"serial_number": "BADMARKER2"}}
            }))
            .await;
        let error_frame = process.read_frame(2).await;
        assert!(error_frame["error"].is_object());

        process.close_stdin();
        let status = wait_with_timeout(&mut process.child, "trace logging shutdown").await;
        assert_eq!(status.code(), Some(0), "clean EOF must exit 0");

        let stderr = process.drain_stderr().await;
        // Positive control at the process boundary: the payload-free
        // application events reach the real global subscriber, so the absence
        // assertions below are load-bearing.
        assert!(
            stderr.contains("tool call"),
            "RUST_LOG={rust_log}: application tool-call events must reach stderr: {stderr}"
        );
        for payload in [
            "Fetch the latest verification screenshot",
            SYNTHETIC_USER,
            SYNTHETIC_PASS,
            "reported_backup_entries",
            "BADMARKER2",
        ] {
            assert!(
                !stderr.contains(payload),
                "RUST_LOG={rust_log}: stderr leaked {payload:?}: {stderr}"
            );
        }

        let mut remaining_stdout = Vec::new();
        process
            .stdout
            .read_to_end(&mut remaining_stdout)
            .await
            .expect("read remaining stdout through EOF");
        if !remaining_stdout.is_empty() {
            let remaining = String::from_utf8(remaining_stdout)
                .expect("remaining stdout must be UTF-8 protocol text");
            for line in remaining.lines().filter(|line| !line.is_empty()) {
                let frame: Value = serde_json::from_str(line).unwrap_or_else(|e| {
                    panic!("remaining stdout line must parse as JSON: {line:?}: {e}")
                });
                assert_eq!(
                    frame.get("jsonrpc").and_then(Value::as_str),
                    Some("2.0"),
                    "remaining frame: {frame}"
                );
            }
        }
    }
}

#[tokio::test]
async fn production_origin_is_not_configurable() {
    // A listener that would receive traffic if any origin override existed.
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind hostile origin listener");
    let hostile_origin = format!("http://{}", listener.local_addr().expect("local addr"));
    let connections = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&connections);
    tokio::spawn(async move {
        while let Ok((_, _)) = listener.accept().await {
            counter.fetch_add(1, Ordering::SeqCst);
        }
    });

    // Every plausible origin-override environment name is set; the server must
    // fail on the missing credential configuration instead of ever connecting.
    let mut process = StdioProcess::spawn(&[
        ("DATTO_BCDR_API_USERNAME", SYNTHETIC_USER),
        ("DATTO_BCDR_API_URL", hostile_origin.as_str()),
        ("DATTO_BCDR_API_BASE_URL", hostile_origin.as_str()),
        ("DATTO_BCDR_ORIGIN", hostile_origin.as_str()),
        ("DATTO_BCDR_BASE_URL", hostile_origin.as_str()),
    ]);
    let status = wait_with_timeout(&mut process.child, "origin override attempt").await;
    assert_eq!(
        status.code(),
        Some(2),
        "configuration failure must precede any network attempt"
    );
    assert_eq!(
        connections.load(Ordering::SeqCst),
        0,
        "no origin-override environment may route traffic to the hostile origin"
    );

    // No CLI surface may select an origin either.
    let mut help = isolated_command(&[]);
    help.arg("--help");
    let output = help.output().await.expect("--help must run");
    let text = String::from_utf8_lossy(&output.stdout).to_ascii_lowercase();
    assert!(
        !text.contains("url") && !text.contains("origin"),
        "--help must expose no origin selection: {text}"
    );
}
