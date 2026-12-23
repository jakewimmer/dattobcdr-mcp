// pattern: Functional Core
//! Path-identifier validation.
//!
//! Serial numbers and volume identifiers become exactly one URL path segment.
//! Validation happens at every layer the value passes through (tool input,
//! client construction of the URL), so a hostile identifier can never change
//! the requested endpoint.

use crate::error::Error;
use crate::limits::MAX_IDENTIFIER_LEN;

/// Validate an appliance serial: nonempty ASCII letters and digits only.
///
/// No fixed length is assumed.
pub fn validate_serial(serial: &str) -> Result<(), Error> {
    if serial.is_empty() {
        return Err(Error::InvalidParameter {
            name: "serial_number",
            reason: "must not be empty".to_owned(),
        });
    }
    if !serial.chars().all(|c| c.is_ascii_alphanumeric()) {
        return Err(Error::InvalidParameter {
            name: "serial_number",
            reason: "must contain only ASCII letters and digits".to_owned(),
        });
    }
    Ok(())
}

/// Validate a value that will be encoded as a single URL path segment.
///
/// Rejects empty values, dot-only and leading-dot identifiers, path and
/// percent-encoding delimiters, and anything non-ASCII, so the encoded request
/// path is exactly the intended fixed endpoint plus one segment.
pub fn validate_path_segment(kind: &'static str, value: &str) -> Result<(), Error> {
    let reject = |reason: &str| Error::InvalidParameter {
        name: kind,
        reason: reason.to_owned(),
    };
    if value.is_empty() {
        return Err(reject("must not be empty"));
    }
    if value.len() > MAX_IDENTIFIER_LEN {
        return Err(reject("is too long"));
    }
    if value == "." || value == ".." || value.starts_with('.') {
        return Err(reject("must not be a dot-only or leading-dot identifier"));
    }
    if !value.is_ascii() {
        return Err(reject("must contain only ASCII characters"));
    }
    if value
        .chars()
        .any(|c| matches!(c, '/' | '\\' | '%' | '?' | '#') || c.is_ascii_control())
    {
        return Err(reject(
            "must not contain path, query, fragment, or percent-encoding delimiters",
        ));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn serial_accepts_letters_and_digits() {
        assert!(validate_serial("ABC123").is_ok());
        assert!(validate_serial("a").is_ok());
    }

    #[test]
    fn serial_rejects_empty_and_non_alphanumeric() {
        assert!(validate_serial("").is_err());
        assert!(validate_serial("ABC-123").is_err());
        assert!(validate_serial("ABC 123").is_err());
        assert!(validate_serial("設備").is_err());
        assert!(validate_serial("ABC\t123").is_err());
    }

    #[test]
    fn segment_accepts_typical_volume_names() {
        assert!(validate_path_segment("volume", "vol-1").is_ok());
        assert!(validate_path_segment("volume", "Volume (2): data").is_ok());
        assert!(validate_path_segment("volume", "a1b2c3").is_ok());
    }

    #[test]
    fn segment_rejects_traversal_and_delimiters() {
        for hostile in [
            ".", "..", ".hidden", "a/b", "a\\b", "%2F", "a%2Fb", "x?y=1", "x#frag", "設備", "",
            "a\nb",
        ] {
            assert!(
                validate_path_segment("volume", hostile).is_err(),
                "expected rejection of {hostile:?}"
            );
        }
    }
}
