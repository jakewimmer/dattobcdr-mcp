// pattern: Imperative Shell
//! Stderr tracing setup that emits only payload-free application diagnostics.
//!
//! Dependency library events are never enabled: rmcp trace events format full request and result
//! payloads (including screenshot image bytes), while warn-level protocol errors can include
//! ErrorData text quoting request fragments. `RUST_LOG` controls only this application's own
//! events as a bare level; per-target directives are intentionally not honored. Application events
//! are payload-free by construction.

use tracing::Level;
use tracing_subscriber::EnvFilter;

/// Build a filter for this application's events, using `info` when the supplied value is absent,
/// empty, or not exactly a tracing level.
pub fn build_stderr_filter(rust_log: Option<&str>) -> EnvFilter {
    let Some(value) = rust_log.map(str::trim) else {
        return EnvFilter::new("dattobcdr_mcp=info");
    };
    if value.eq_ignore_ascii_case("off") {
        return EnvFilter::new("off");
    }
    let level = value.parse::<Level>().unwrap_or(Level::INFO);
    let level = level.to_string().to_ascii_lowercase();
    EnvFilter::new(format!("dattobcdr_mcp={level}"))
}

/// Install the stderr tracing subscriber for the process.
pub fn init_tracing() {
    tracing_subscriber::fmt()
        .with_writer(std::io::stderr)
        .with_env_filter(build_stderr_filter(
            std::env::var("RUST_LOG").ok().as_deref(),
        ))
        .init();
}

#[cfg(test)]
mod tests {
    use std::io::{self, Write};
    use std::sync::{Arc, Mutex};

    use tracing_subscriber::fmt::MakeWriter;

    use super::build_stderr_filter;

    #[derive(Clone)]
    struct CaptureWriter(Arc<Mutex<Vec<u8>>>);

    impl Write for CaptureWriter {
        fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
            let mut captured = self
                .0
                .lock()
                .map_err(|_| io::Error::other("capture writer lock poisoned"))?;
            captured.extend_from_slice(bytes);
            Ok(bytes.len())
        }

        fn flush(&mut self) -> io::Result<()> {
            Ok(())
        }
    }

    impl<'a> MakeWriter<'a> for CaptureWriter {
        type Writer = Self;

        fn make_writer(&'a self) -> Self::Writer {
            self.clone()
        }
    }

    fn captured_events(rust_log: Option<&str>) -> String {
        let output = Arc::new(Mutex::new(Vec::new()));
        let subscriber = tracing_subscriber::fmt()
            .with_writer(CaptureWriter(Arc::clone(&output)))
            .with_ansi(false)
            .with_env_filter(build_stderr_filter(rust_log))
            .finish();

        tracing::subscriber::with_default(subscriber, || {
            tracing::trace!(target: "rmcp::service", "trace-payload-MARKER");
            tracing::info!(target: "rmcp::service", "info-payload-MARKER");
            tracing::warn!(target: "rmcp::service", "warn-payload-MARKER");
            tracing::info!(target: "dattobcdr_mcp::server", "app-event-MARKER");
        });

        String::from_utf8(
            output
                .lock()
                .expect("capture writer lock must remain usable")
                .clone(),
        )
        .expect("captured tracing output must be UTF-8")
    }

    fn assert_payload_policy(rust_log: Option<&str>) {
        let captured = captured_events(rust_log);
        assert!(captured.contains("app-event-MARKER"), "{captured}");
        assert!(!captured.contains("trace-payload-MARKER"), "{captured}");
        assert!(!captured.contains("info-payload-MARKER"), "{captured}");
        assert!(!captured.contains("warn-payload-MARKER"), "{captured}");
    }

    #[test]
    fn default_filter_captures_only_application_events() {
        assert_payload_policy(None);
    }

    #[test]
    fn trace_filter_captures_only_application_events() {
        assert_payload_policy(Some("trace"));
    }

    #[test]
    fn per_target_filter_attempt_falls_back_to_info() {
        let captured = captured_events(Some("rmcp::service=trace"));
        assert!(captured.contains("app-event-MARKER"), "{captured}");
        assert!(!captured.contains("trace-payload-MARKER"), "{captured}");
        assert!(!captured.contains("info-payload-MARKER"), "{captured}");
        assert!(!captured.contains("warn-payload-MARKER"), "{captured}");
    }

    #[test]
    fn off_filter_suppresses_application_events_too() {
        let captured = captured_events(Some("off"));
        assert!(!captured.contains("app-event-MARKER"), "{captured}");
        assert!(!captured.contains("trace-payload-MARKER"), "{captured}");
        assert!(!captured.contains("info-payload-MARKER"), "{captured}");
        assert!(!captured.contains("warn-payload-MARKER"), "{captured}");
    }
}
