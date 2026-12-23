// pattern: Functional Core
//! Screenshot media validation: declared media type and byte signature must
//! both be present and must agree.

use crate::error::Error;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ImageFormat {
    Jpeg,
    Png,
}

impl ImageFormat {
    pub fn mime_type(self) -> &'static str {
        match self {
            ImageFormat::Jpeg => "image/jpeg",
            ImageFormat::Png => "image/png",
        }
    }
}

const JPEG_SIGNATURE: [u8; 3] = [0xFF, 0xD8, 0xFF];
const PNG_SIGNATURE: [u8; 8] = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A];

/// Detect a JPEG or PNG signature at the start of the bytes.
pub fn detect_format(bytes: &[u8]) -> Option<ImageFormat> {
    if bytes.starts_with(&JPEG_SIGNATURE) {
        Some(ImageFormat::Jpeg)
    } else if bytes.starts_with(&PNG_SIGNATURE) {
        Some(ImageFormat::Png)
    } else {
        None
    }
}

/// Validate a screenshot response.
///
/// The declared media type (ignoring parameters such as `; charset=`) must be
/// `image/jpeg` or `image/png`, a matching signature must be present, and the
/// two must agree. Anything else is rejected without disclosure of content.
pub fn validate_image_response(
    content_type: Option<&str>,
    bytes: &[u8],
) -> Result<ImageFormat, Error> {
    let detected = detect_format(bytes);
    let declared = content_type.map(|ct| {
        ct.split(';')
            .next()
            .unwrap_or("")
            .trim()
            .to_ascii_lowercase()
    });
    match (declared.as_deref(), detected) {
        (Some("image/jpeg"), Some(format @ ImageFormat::Jpeg))
        | (Some("image/png"), Some(format @ ImageFormat::Png)) => Ok(format),
        (Some("image/jpeg" | "image/png"), _) => Err(Error::InvalidImage {
            reason: "declared media type does not match the detected image signature".to_owned(),
        }),
        (Some(_), _) => Err(Error::InvalidImage {
            reason: "unsupported media type".to_owned(),
        }),
        (None, _) => Err(Error::InvalidImage {
            reason: "response is missing a content type".to_owned(),
        }),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn jpeg_bytes() -> Vec<u8> {
        vec![0xFF, 0xD8, 0xFF, 0xE0, 0x00, 0x10, 0x4A, 0x46]
    }

    fn png_bytes() -> Vec<u8> {
        vec![0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00]
    }

    #[test]
    fn image_mime_signature_validation() {
        assert_eq!(
            validate_image_response(Some("image/jpeg"), &jpeg_bytes())
                .unwrap_or_else(|e| panic!("jpeg must validate: {e}")),
            ImageFormat::Jpeg
        );
        assert_eq!(
            validate_image_response(Some("image/png; charset=binary"), &png_bytes())
                .unwrap_or_else(|e| panic!("png must validate: {e}")),
            ImageFormat::Png
        );
        // Mismatched signature and media type are rejected.
        assert!(validate_image_response(Some("image/jpeg"), &png_bytes()).is_err());
        assert!(validate_image_response(Some("image/png"), &jpeg_bytes()).is_err());
        // HTTP 200 HTML payloads are rejected.
        assert!(validate_image_response(Some("text/html"), b"<html></html>").is_err());
        assert!(validate_image_response(Some("image/jpeg"), b"<html></html>").is_err());
        // Missing media type is rejected even with a valid signature.
        assert!(validate_image_response(None, &jpeg_bytes()).is_err());
        // Empty and non-image payloads are rejected.
        assert!(validate_image_response(Some("image/jpeg"), &[]).is_err());
        assert!(validate_image_response(Some("image/png"), &[0x00, 0x01]).is_err());
        // Case-insensitive media type with parameters still validates.
        assert!(validate_image_response(Some("IMAGE/JPEG"), &jpeg_bytes()).is_ok());
    }
}
