//! HTTP-level integration tests for the Datto client against loopback HTTP
//! doubles. These exercise the real client, real request construction, real
//! status handling, and real body streaming — not mocked internal logic.
//!
//! All fixtures are synthetic. No production data, identifiers, or credentials
//! appear here.

use std::time::{Duration, Instant};

use base64::Engine as _;
use base64::engine::general_purpose::STANDARD as B64;
use dattobcdr_mcp::client::DattoClient;
use dattobcdr_mcp::config::ApplianceScope;
use dattobcdr_mcp::error::{BodyKind, Error};
use dattobcdr_mcp::input::{ActivityInterval, ActivityUnit, PageParams};
use dattobcdr_mcp::limits::{IMAGE_BODY_LIMIT, JSON_BODY_LIMIT};
use serde_json::{Value, json};
use wiremock::matchers::{header, method, path, query_param};
use wiremock::{Mock, MockServer, ResponseTemplate};

const USER: &str = "dummy-user";
const PASS: &str = "dummy-pass";
const SERIAL: &str = "SERIAL7";
const VOLUME: &str = "VOL1";
const TEST_DEADLINE: Duration = Duration::from_secs(5);

async fn spawn_server() -> MockServer {
    MockServer::start().await
}

async fn client_at(server: &MockServer, scope: ApplianceScope) -> DattoClient {
    client_with_creds(server, scope, USER, PASS, TEST_DEADLINE)
}

fn client_with_creds(
    server: &MockServer,
    scope: ApplianceScope,
    user: &str,
    pass: &str,
    deadline: Duration,
) -> DattoClient {
    DattoClient::new_for_testing(server.uri().parse().unwrap(), scope, user, pass, deadline)
        .unwrap_or_else(|e| panic!("test client must build: {e}"))
}

fn pagination(page: u64, per_page: u64, total_pages: u64, count: u64) -> Value {
    json!({"page": page, "perPage": per_page, "totalPages": total_pages, "count": count})
}

fn list_envelope(items: Value, page: Value) -> Value {
    json!({"items": items, "pagination": page})
}

fn page_params() -> PageParams {
    PageParams {
        page: 1,
        per_page: 25,
    }
}

fn one_day() -> ActivityInterval {
    ActivityInterval {
        since: 1,
        unit: ActivityUnit::Days,
    }
}

async fn assert_no_requests(server: &MockServer) {
    assert!(
        server
            .received_requests()
            .await
            .expect("request recording must be enabled")
            .is_empty(),
        "no request may be recorded"
    );
}

fn assert_no_credentials(error: &Error, user: &str, pass: &str, basic: &str, status: u16) {
    let display = error.to_string();
    let debug = format!("{error:?}");
    for marker in [user, pass, basic] {
        assert!(
            !display.contains(marker),
            "HTTP {status}: display leaked marker {marker:?}: {display}"
        );
        assert!(
            !debug.contains(marker),
            "HTTP {status}: debug leaked marker {marker:?}: {debug}"
        );
    }
}

/// Bind a raw TCP server that answers exactly one connection with a chunked
/// HTTP/1.1 body and no Content-Length header.
async fn spawn_chunked_server(
    content_type: &'static str,
    chunk: Vec<u8>,
    chunks: usize,
) -> std::net::SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .unwrap_or_else(|e| panic!("listener must bind: {e}"));
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        if let Ok((mut socket, _)) = listener.accept().await {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            // Drain the request head before answering, like a real server.
            let mut request = Vec::new();
            let mut byte = [0u8; 1];
            loop {
                if socket.read(&mut byte).await.unwrap_or(0) == 0 {
                    break;
                }
                request.push(byte[0]);
                if request.ends_with(b"\r\n\r\n") {
                    break;
                }
            }
            let head = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            );
            let _ = socket.write_all(head.as_bytes()).await;
            for _ in 0..chunks {
                if socket
                    .write_all(format!("{:x}\r\n", chunk.len()).as_bytes())
                    .await
                    .is_err()
                {
                    break;
                }
                if socket.write_all(&chunk).await.is_err() {
                    break;
                }
                if socket.write_all(b"\r\n").await.is_err() {
                    break;
                }
            }
            let _ = socket.write_all(b"0\r\n\r\n").await;
            let _ = socket.shutdown().await;
        }
    });
    addr
}

async fn spawn_stalled_body_server() -> std::net::SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .unwrap_or_else(|e| panic!("listener must bind: {e}"));
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        if let Ok((mut socket, _)) = listener.accept().await {
            use tokio::io::{AsyncReadExt, AsyncWriteExt};
            let mut request = Vec::new();
            let mut byte = [0u8; 1];
            loop {
                if socket.read(&mut byte).await.unwrap_or(0) == 0 {
                    return;
                }
                request.push(byte[0]);
                if request.ends_with(b"\r\n\r\n") {
                    break;
                }
            }
            let _ = socket
                .write_all(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n1\r\nx\r\n",
                )
                .await;
            tokio::time::sleep(Duration::from_secs(3)).await;
        }
    });
    addr
}

#[tokio::test]
async fn http_method_path_auth_contract() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let auth = B64.encode(format!("{USER}:{PASS}"));
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .and(query_param("_page", "1"))
        .and(query_param("_perPage", "25"))
        .and(header("authorization", format!("Basic {auth}")))
        .and(header("accept", "application/json"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(list_envelope(json!([]), pagination(1, 25, 1, 0))),
        )
        .expect(1)
        .mount(&server)
        .await;
    let output = client
        .list_devices(page_params())
        .await
        .unwrap_or_else(|e| panic!("device list must succeed: {e}"));
    assert_eq!(output["devices"].as_array().map(Vec::len), Some(0));
    assert!(output["retrieved_at_unix_seconds"].is_u64());
}

#[tokio::test]
async fn hostile_identifiers_cannot_change_endpoint() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let hostile_serials = [
        "../etc/passwd",
        "..",
        ".",
        "a/b",
        "a%2Fb",
        "x?y=1",
        "x#frag",
        "设",
        "a\\b",
        "",
        "sp ace",
    ];
    for hostile in hostile_serials {
        let err = client.get_device(hostile).await.unwrap_err();
        assert!(
            matches!(
                err,
                Error::InvalidParameter {
                    name: "serial_number",
                    ..
                }
            ),
            "get_device({hostile:?}) returned {err}"
        );
        for result in [
            client.list_assets(hostile, page_params()).await,
            client.get_asset(hostile, VOLUME).await,
            client.list_alerts(hostile, 1).await,
            client.list_vm_restores(hostile, page_params()).await,
            client
                .list_activity_logs(hostile, one_day(), page_params())
                .await,
        ] {
            let err = result.unwrap_err();
            assert!(
                matches!(
                    err,
                    Error::InvalidParameter { .. } | Error::ApplianceNotAllowed { .. }
                ),
                "hostile serial {hostile:?} produced {err}"
            );
        }
        let err = client
            .get_asset_screenshot(hostile, VOLUME)
            .await
            .unwrap_err();
        assert!(
            matches!(
                err,
                Error::InvalidParameter { .. } | Error::ApplianceNotAllowed { .. }
            ),
            "hostile serial {hostile:?} produced {err}"
        );
    }
    let hostile_volumes = [
        ".", "..", ".hidden", "a/b", "a\\b", "%2F", "a%2Fb", "x?y=1", "x#frag", "设", "",
    ];
    for hostile in hostile_volumes {
        let err = client.get_asset(SERIAL, hostile).await.unwrap_err();
        assert!(
            matches!(err, Error::InvalidParameter { name: "volume", .. }),
            "get_asset({hostile:?}) returned {err}"
        );
        let err = client
            .get_asset_screenshot(SERIAL, hostile)
            .await
            .unwrap_err();
        assert!(
            matches!(err, Error::InvalidParameter { name: "volume", .. }),
            "screenshot({hostile:?}) returned {err}"
        );
    }
    assert_no_requests(&server).await;
}

#[tokio::test]
async fn redirect_receiver_gets_no_request() {
    let server = spawn_server().await;
    let receiver = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    Mock::given(method("GET"))
        .respond_with(
            ResponseTemplate::new(302)
                .insert_header("Location", format!("{}/credential-trap", receiver.uri())),
        )
        .expect(1)
        .mount(&server)
        .await;
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(
        matches!(err, Error::UnexpectedRedirect { status: 302 }),
        "redirect must be an error, got {err}"
    );
    assert!(
        !err.to_string().contains("credential-trap"),
        "error must not advertise the redirect target: {err}"
    );
    assert_no_requests(&receiver).await;
}

#[tokio::test]
async fn failure_markers_are_redacted() {
    let user = "marker-user-7Q";
    let pass = "marker-pass-Zz9";
    let basic = B64.encode(format!("{user}:{pass}"));
    let body_marker = format!("leak-attempt user={user} pass={pass} header=Basic {basic}");

    for status in [401u16, 403, 429, 500] {
        let server = spawn_server().await;
        let client = client_with_creds(&server, ApplianceScope::All, user, pass, TEST_DEADLINE);
        let mut template = ResponseTemplate::new(status).set_body_string(&body_marker);
        if status == 429 {
            template = template
                .insert_header("x-ratelimit-limit", "60")
                .insert_header("x-ratelimit-remaining", "3")
                .insert_header("x-ratelimit-reset", "1700000000")
                .insert_header("retry-after", "12");
        }
        Mock::given(method("GET"))
            .and(path("/bcdr/device"))
            .respond_with(template)
            .mount(&server)
            .await;
        let err = client.list_devices(page_params()).await.unwrap_err();
        assert_no_credentials(&err, user, pass, &basic, status);
        if status == 429 {
            let text = err.to_string();
            assert!(
                text.contains("remaining=3") && text.contains("retry_after=12"),
                "present rate-limit metadata must be surfaced: {text}"
            );
        } else {
            assert!(
                !err.to_string().contains("leak-attempt"),
                "error must not embed the response body: {err}"
            );
        }
    }

    // Malformed JSON must not leak body content into errors.
    let server = spawn_server().await;
    let client = client_with_creds(&server, ApplianceScope::All, user, pass, TEST_DEADLINE);
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .respond_with(ResponseTemplate::new(200).set_body_string(&body_marker))
        .mount(&server)
        .await;
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(matches!(err, Error::MalformedJson), "got {err}");
    assert_no_credentials(&err, user, pass, &basic, 200);

    // A 200 screenshot response whose body is HTML must be rejected without
    // disclosing the body.
    let server = spawn_server().await;
    let client = client_with_creds(&server, ApplianceScope::All, user, pass, TEST_DEADLINE);
    Mock::given(method("GET"))
        .and(path(format!(
            "/bcdr/device/{SERIAL}/asset/{VOLUME}/screenshot/latest"
        )))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(body_marker.as_bytes().to_vec(), "image/jpeg"),
        )
        .mount(&server)
        .await;
    let err = client
        .get_asset_screenshot(SERIAL, VOLUME)
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidImage { .. }), "got {err}");
    assert_no_credentials(&err, user, pass, &basic, 200);
}

#[tokio::test]
async fn hostile_rate_limit_and_content_type_headers_redacted() {
    let user = "marker-user-7Q";
    let pass = "marker-pass-Zz9";
    let basic = B64.encode(format!("{user}:{pass}"));
    let server = spawn_server().await;
    let client = client_with_creds(&server, ApplianceScope::All, user, pass, TEST_DEADLINE);
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header(
                    "retry-after",
                    "0; url=https://evil.example/p?user=marker-user-7Q&pass=marker-pass-Zz9",
                )
                .insert_header("x-ratelimit-limit", pass)
                .insert_header("x-ratelimit-remaining", &basic)
                .insert_header("x-ratelimit-reset", "zzz"),
        )
        .mount(&server)
        .await;
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(matches!(err, Error::RateLimited { .. }), "got {err}");
    assert_no_credentials(&err, user, pass, &basic, 429);

    let valid_server = spawn_server().await;
    let valid_client = client_with_creds(
        &valid_server,
        ApplianceScope::All,
        user,
        pass,
        TEST_DEADLINE,
    );
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .respond_with(
            ResponseTemplate::new(429)
                .insert_header("x-ratelimit-limit", "60")
                .insert_header("x-ratelimit-remaining", "3")
                .insert_header("retry-after", "12"),
        )
        .mount(&valid_server)
        .await;
    let err = valid_client.list_devices(page_params()).await.unwrap_err();
    assert!(matches!(err, Error::RateLimited { .. }), "got {err}");
    let display = err.to_string();
    assert!(display.contains("remaining=3") && display.contains("retry_after=12"));

    let image_server = spawn_server().await;
    let image_client = client_with_creds(
        &image_server,
        ApplianceScope::All,
        user,
        pass,
        TEST_DEADLINE,
    );
    Mock::given(method("GET"))
        .and(path(format!(
            "/bcdr/device/{SERIAL}/asset/{VOLUME}/screenshot/latest"
        )))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_raw(b"<html></html>".to_vec(), "text/marker-user-7Q-html"),
        )
        .mount(&image_server)
        .await;
    let err = image_client
        .get_asset_screenshot(SERIAL, VOLUME)
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidImage { .. }), "got {err}");
    let display = err.to_string();
    let debug = format!("{err:?}");
    assert!(!display.contains(user) && !debug.contains(user));
}

#[tokio::test]
async fn streamed_body_limit_without_content_length() {
    let chunk = vec![b'x'; 64 * 1024];
    let chunks = (JSON_BODY_LIMIT / chunk.len()) + 2;
    let addr = spawn_chunked_server("application/json", chunk, chunks).await;
    let client = DattoClient::new_for_testing(
        format!("http://{addr}").parse().unwrap(),
        ApplianceScope::All,
        USER,
        PASS,
        TEST_DEADLINE,
    )
    .unwrap_or_else(|e| panic!("test client must build: {e}"));
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(
        matches!(
            err,
            Error::BodyTooLarge {
                kind: BodyKind::Json,
                limit_bytes: JSON_BODY_LIMIT
            }
        ),
        "got {err}"
    );
    assert!(
        !err.to_string().contains("xxxx"),
        "oversize body content must not leak into the error: {err}"
    );
}

#[tokio::test]
async fn operation_deadline_bounds_slow_response() {
    let server = spawn_server().await;
    let client = client_with_creds(
        &server,
        ApplianceScope::All,
        USER,
        PASS,
        Duration::from_millis(200),
    );
    Mock::given(method("GET"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_delay(Duration::from_secs(2))
                .set_body_json(list_envelope(json!([]), pagination(1, 25, 1, 0))),
        )
        .mount(&server)
        .await;
    let start = Instant::now();
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(matches!(err, Error::Timeout), "got {err}");
    assert!(
        start.elapsed() < Duration::from_secs(1),
        "the 200ms deadline must bound the wait, took {:?}",
        start.elapsed()
    );
}

#[tokio::test]
async fn stalled_body_hits_deadline() {
    let addr = spawn_stalled_body_server().await;
    let client = DattoClient::new_for_testing(
        format!("http://{addr}").parse().unwrap(),
        ApplianceScope::All,
        USER,
        PASS,
        Duration::from_millis(300),
    )
    .unwrap_or_else(|e| panic!("test client must build: {e}"));
    let start = Instant::now();
    let err = client.list_devices(page_params()).await.unwrap_err();
    assert!(matches!(err, Error::Timeout), "got {err}");
    assert!(start.elapsed() < Duration::from_secs(2));
}

#[tokio::test]
async fn late_completion_cannot_succeed() {
    let server = spawn_server().await;
    Mock::given(method("GET"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(list_envelope(json!([]), pagination(1, 25, 1, 0))),
        )
        .mount(&server)
        .await;
    let client = client_with_creds(&server, ApplianceScope::All, USER, PASS, Duration::ZERO);
    assert!(matches!(
        client.list_devices(page_params()).await,
        Err(Error::Timeout)
    ));

    let image_server = spawn_server().await;
    Mock::given(method("GET"))
        .and(path(format!(
            "/bcdr/device/{SERIAL}/asset/{VOLUME}/screenshot/latest"
        )))
        .respond_with(
            ResponseTemplate::new(200).set_body_raw(vec![0xFF, 0xD8, 0xFF, 0xE0], "image/jpeg"),
        )
        .mount(&image_server)
        .await;
    let image_client = client_with_creds(
        &image_server,
        ApplianceScope::All,
        USER,
        PASS,
        Duration::ZERO,
    );
    assert!(matches!(
        image_client.get_asset_screenshot(SERIAL, VOLUME).await,
        Err(Error::Timeout)
    ));
}

#[tokio::test]
async fn scoped_methods_deny_without_http() {
    let server = spawn_server().await;
    let scope = ApplianceScope::AllowList(["GOOD1".to_owned()].into_iter().collect());
    let client = client_at(&server, scope).await;

    let err = client.get_device("OTHER9").await.unwrap_err();
    assert!(
        matches!(err, Error::ApplianceNotAllowed { .. }),
        "get_device denial: {err}"
    );
    for result in [
        client.list_assets("OTHER9", page_params()).await,
        client.get_asset("OTHER9", VOLUME).await,
        client.list_alerts("OTHER9", 1).await,
        client.list_vm_restores("OTHER9", page_params()).await,
        client
            .list_activity_logs("OTHER9", one_day(), page_params())
            .await,
    ] {
        let err = result.unwrap_err();
        assert!(
            matches!(err, Error::ApplianceNotAllowed { .. }),
            "serial-bearing method must deny before HTTP, got {err}"
        );
    }
    let err = client
        .get_asset_screenshot("OTHER9", VOLUME)
        .await
        .unwrap_err();
    assert!(
        matches!(err, Error::ApplianceNotAllowed { .. }),
        "screenshot must deny before HTTP, got {err}"
    );
    assert_no_requests(&server).await;
}

#[tokio::test]
async fn device_list_filters_scope() {
    let server = spawn_server().await;
    let items = json!([
        {"serialNumber": "GOOD1", "name": "in-scope", "remoteWebUrl": "https://device.example/remote", "localIp": null},
        {"serialNumber": "OTHER9", "name": "out-of-scope"},
        {"name": "no-serial"}
    ]);
    // Upstream pagination is global to the account, not an authorized total.
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(list_envelope(items, pagination(1, 25, 2, 3))),
        )
        .mount(&server)
        .await;

    let scope = ApplianceScope::AllowList(["GOOD1".to_owned()].into_iter().collect());
    let client = client_at(&server, scope).await;
    let output = client
        .list_devices(page_params())
        .await
        .unwrap_or_else(|e| panic!("device list must succeed: {e}"));
    assert_eq!(output["scope_filtered"], json!(true));
    assert_eq!(output["scope_dropped_records"], json!(2));
    assert_eq!(output["more_pages"], json!(true));
    assert_eq!(output["upstream_pagination"]["count"], json!(3));
    let devices = output["devices"]
        .as_array()
        .unwrap_or_else(|| panic!("devices array"));
    assert_eq!(devices.len(), 1);
    assert_eq!(devices[0]["serialNumber"], json!("GOOD1"));
    assert_eq!(devices[0]["name"], json!("in-scope"));
    assert_eq!(devices[0]["localIp"], Value::Null);
    assert!(devices[0].get("remoteWebUrl").is_none());

    let client_all = client_at(&server, ApplianceScope::All).await;
    let output = client_all
        .list_devices(page_params())
        .await
        .unwrap_or_else(|e| panic!("device list must succeed: {e}"));
    assert_eq!(output["scope_filtered"], json!(false));
    assert_eq!(output["scope_dropped_records"], json!(1));
    let devices = output["devices"]
        .as_array()
        .unwrap_or_else(|| panic!("devices array"));
    assert_eq!(devices.len(), 2);
}

#[tokio::test]
async fn directly_constructed_inputs_are_validated_without_http() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    for params in [
        PageParams {
            page: 1,
            per_page: 101,
        },
        PageParams {
            page: 0,
            per_page: 25,
        },
    ] {
        let err = client.list_devices(params).await.unwrap_err();
        assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    }
    let err = client
        .list_assets(
            SERIAL,
            PageParams {
                page: 1,
                per_page: 101,
            },
        )
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    let err = client
        .list_vm_restores(
            SERIAL,
            PageParams {
                page: 1,
                per_page: 101,
            },
        )
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    let err = client
        .list_activity_logs(
            SERIAL,
            one_day(),
            PageParams {
                page: 0,
                per_page: 25,
            },
        )
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    let err = client
        .list_activity_logs(
            SERIAL,
            ActivityInterval {
                since: 0,
                unit: ActivityUnit::Days,
            },
            page_params(),
        )
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    assert_no_requests(&server).await;
}

#[tokio::test]
async fn oversized_direct_pagination_rejected_without_http() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let err = client
        .list_devices(PageParams {
            page: 1,
            per_page: 101,
        })
        .await
        .unwrap_err();
    assert!(matches!(err, Error::InvalidParameter { .. }), "got {err}");
    assert_no_requests(&server).await;

    let items = vec![json!({"serialNumber": "SERIAL7"}); 100];
    Mock::given(method("GET"))
        .and(path("/bcdr/device"))
        .respond_with(
            ResponseTemplate::new(200)
                .set_body_json(list_envelope(json!(items), pagination(1, 100, 1, 100))),
        )
        .expect(1)
        .mount(&server)
        .await;
    let output = client
        .list_devices(PageParams {
            page: 1,
            per_page: 100,
        })
        .await
        .unwrap_or_else(|e| panic!("100 records must succeed: {e}"));
    assert_eq!(output["devices"].as_array().map(Vec::len), Some(100));
}

#[tokio::test]
async fn alert_list_sanitizes_fetchable_urls() {
    let server = spawn_server().await;
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/alert")))
        .respond_with(ResponseTemplate::new(200).set_body_json(list_envelope(
            json!([{
                "id": 7,
                "details": {"remoteUrl": "https://bad.example", "note": null},
                "status": "open"
            }]),
            pagination(1, 25, 1, 1),
        )))
        .mount(&server)
        .await;
    let client = client_at(&server, ApplianceScope::All).await;
    let output = client
        .list_alerts(SERIAL, 1)
        .await
        .unwrap_or_else(|e| panic!("alert list must succeed: {e}"));
    let alert = &output["alerts"][0];
    assert!(alert["details"].get("remoteUrl").is_none());
    assert_eq!(alert["details"]["note"], Value::Null);
    assert_eq!(alert["id"], json!(7));
    assert_eq!(alert["status"], json!("open"));
}

#[tokio::test]
async fn vm_restore_list_sanitizes_fetchable_urls() {
    let server = spawn_server().await;
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/vm-restores")))
        .respond_with(ResponseTemplate::new(200).set_body_json(list_envelope(
            json!([{
                "restoreId": "r1",
                "downloadURL": "https://bad.example",
                "note": null,
                "state": "complete"
            }]),
            pagination(1, 25, 1, 1),
        )))
        .mount(&server)
        .await;
    let client = client_at(&server, ApplianceScope::All).await;
    let output = client
        .list_vm_restores(SERIAL, page_params())
        .await
        .unwrap_or_else(|e| panic!("VM restore list must succeed: {e}"));
    let restore = &output["vm_restores"][0];
    assert!(restore.get("downloadURL").is_none());
    assert_eq!(restore["note"], Value::Null);
    assert_eq!(restore["restoreId"], json!("r1"));
    assert_eq!(restore["state"], json!("complete"));
}

#[tokio::test]
async fn activity_filters_ambiguous_targets() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let items = json!([
        {"targetType": "bcdr-device", "targetId": SERIAL, "action": "ok", "remoteWebUrl": "https://bad.example", "note": null},
        {"targetType": "bcdr-device", "targetId": "OTHER999", "action": "other serial"},
        {"targetType": "agent", "targetId": SERIAL, "action": "matching id wrong type"},
        {"targetId": SERIAL, "action": "missing target type"},
        {"targetType": "bcdr-device", "targetId": null, "action": "null target id"},
        {"targetType": "bcdr-device", "targetId": 42, "action": "numeric target id"}
    ]);
    Mock::given(method("GET"))
        .and(path("/report/activity-log"))
        .and(query_param("target", format!("bcdr-device:{SERIAL}")))
        .and(query_param("since", "1"))
        .and(query_param("sinceUnits", "days"))
        .and(query_param("_page", "1"))
        .and(query_param("_perPage", "25"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(list_envelope(items, pagination(1, 25, 1, 6))),
        )
        .expect(1)
        .mount(&server)
        .await;
    let output = client
        .list_activity_logs(SERIAL, one_day(), page_params())
        .await
        .unwrap_or_else(|e| panic!("activity list must succeed: {e}"));
    let records = output["activity"]
        .as_array()
        .unwrap_or_else(|| panic!("activity array"));
    assert_eq!(records.len(), 1);
    assert_eq!(records[0]["action"], json!("ok"));
    assert_eq!(records[0]["note"], Value::Null);
    assert!(records[0].get("remoteWebUrl").is_none());
    assert_eq!(output["scope_filtered"], json!(true));
    assert_eq!(output["scope_dropped_records"], json!(5));
    assert_eq!(output["upstream_pagination"]["count"], json!(6));
}

#[tokio::test]
async fn asset_response_shapes() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let entry = json!({"timestamp": "2026-12-23T00:00:00Z", "backup": {"status": "ok"}});
    // Bare array (live-observed shape).
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset/v1")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([entry])))
        .mount(&server)
        .await;
    // Object with an items array.
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset/v2")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"items": [entry]})))
        .mount(&server)
        .await;
    // Unsupported object shape is a safe schema error.
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset/v3")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!({"data": []})))
        .mount(&server)
        .await;
    // A non-object entry is a safe schema error.
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset/v4")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!([42])))
        .mount(&server)
        .await;

    let output = client
        .get_asset(SERIAL, "v1")
        .await
        .unwrap_or_else(|e| panic!("bare array must parse: {e}"));
    assert_eq!(output["entry_count"], json!(1));
    assert_eq!(
        output["reported_backup_entries"][0]["backup"]["status"],
        json!("ok")
    );
    assert_eq!(output["serial_number"], json!(SERIAL));
    assert_eq!(output["volume"], json!("v1"));

    let output = client
        .get_asset(SERIAL, "v2")
        .await
        .unwrap_or_else(|e| panic!("items array must parse: {e}"));
    assert_eq!(output["entry_count"], json!(1));

    for volume in ["v3", "v4"] {
        let err = client.get_asset(SERIAL, volume).await.unwrap_err();
        assert!(matches!(err, Error::Schema { .. }), "{volume}: got {err}");
    }
}

#[tokio::test]
async fn listing_omits_backup_history() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let items = json!([
        {
            "name": "web-server",
            "assetId": 12,
            "volume": "vol1",
            "localIp": null,
            "os": "Windows Server 2022",
            "backups": [{"timestamp": "t1"}, {"timestamp": "t2"}, {"timestamp": "t3"}],
            "lastScreenshotUrl": "https://appliance.example/screenshot",
            "protectedMachine": {"agentUrl": "https://appliance.example/agent", "id": 5}
        }
    ]);
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset")))
        .and(query_param("_page", "1"))
        .and(query_param("_perPage", "25"))
        .respond_with(
            ResponseTemplate::new(200).set_body_json(list_envelope(items, pagination(1, 25, 1, 1))),
        )
        .expect(1)
        .mount(&server)
        .await;
    let output = client
        .list_assets(SERIAL, page_params())
        .await
        .unwrap_or_else(|e| panic!("asset list must succeed: {e}"));
    let assets = output["assets"]
        .as_array()
        .unwrap_or_else(|| panic!("assets array"));
    assert_eq!(assets.len(), 1);
    let asset = &assets[0];
    assert_eq!(asset["backup_history_count"], json!(3));
    assert!(
        asset.get("backups").is_none(),
        "backup history must be omitted"
    );
    assert!(
        asset.get("lastScreenshotUrl").is_none(),
        "fetchable URLs must be removed"
    );
    assert!(
        asset["protectedMachine"].get("agentUrl").is_none(),
        "nested fetchable URLs must be removed"
    );
    assert_eq!(asset["protectedMachine"]["id"], json!(5));
    assert_eq!(asset["localIp"], Value::Null);
    assert_eq!(asset["os"], json!("Windows Server 2022"));
}

#[tokio::test]
async fn asset_history_limit_fails_explicitly() {
    let server = spawn_server().await;
    let client = client_at(&server, ApplianceScope::All).await;
    let entries = vec![json!({"timestamp": "t", "backup": {"status": "ok"}}); 1001];
    Mock::given(method("GET"))
        .and(path(format!("/bcdr/device/{SERIAL}/asset/{VOLUME}")))
        .respond_with(ResponseTemplate::new(200).set_body_json(json!(entries)))
        .mount(&server)
        .await;
    let err = client.get_asset(SERIAL, VOLUME).await.unwrap_err();
    assert!(matches!(err, Error::Schema { .. }), "got {err}");
    assert!(
        err.to_string().contains("exceeds"),
        "error must explain the cap: {err}"
    );
}

#[tokio::test]
async fn image_stream_limit() {
    let chunk = vec![b'j'; 64 * 1024];
    let chunks = (IMAGE_BODY_LIMIT / chunk.len()) + 2;
    let addr = spawn_chunked_server("image/jpeg", chunk, chunks).await;
    let client = DattoClient::new_for_testing(
        format!("http://{addr}").parse().unwrap(),
        ApplianceScope::All,
        USER,
        PASS,
        TEST_DEADLINE,
    )
    .unwrap_or_else(|e| panic!("test client must build: {e}"));
    let err = client
        .get_asset_screenshot(SERIAL, VOLUME)
        .await
        .unwrap_err();
    assert!(
        matches!(
            err,
            Error::BodyTooLarge {
                kind: BodyKind::Image,
                limit_bytes: IMAGE_BODY_LIMIT
            }
        ),
        "got {err}"
    );
}
