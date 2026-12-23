//! Fixed operational limits and constants.
//!
//! These are compile-time constants, not configuration: the production HTTP
//! origin and the safety limits are deliberately not operator-adjustable.

use std::time::Duration;

/// Fixed production origin for every upstream request.
pub const API_ORIGIN: &str = "https://api.datto.com/v1";

/// Total deadline for one tool operation (connect through body parse).
pub const OPERATION_DEADLINE: Duration = Duration::from_secs(30);

/// Maximum buffered bytes for a JSON response body.
pub const JSON_BODY_LIMIT: usize = 4 * 1024 * 1024;

/// Maximum buffered bytes for a screenshot image response body.
pub const IMAGE_BODY_LIMIT: usize = 8 * 1024 * 1024;

/// Largest upstream page size this server will request or accept.
pub const MAX_PAGE_SIZE: u32 = 100;

/// Default upstream page requested when the caller does not specify one.
pub const DEFAULT_PAGE_SIZE: u32 = 25;

/// Default upstream page number.
pub const DEFAULT_PAGE: u32 = 1;

/// Hard cap on records exposed in any normalized list output.
pub const MAX_LIST_RECORDS: usize = 100;

/// Hard cap on backup entries returned by get_asset.
pub const MAX_BACKUP_ENTRIES: usize = 1000;

/// Maximum activity look-back window, expressed in each supported unit.
pub const ACTIVITY_MAX_DAYS: u64 = 30;
pub const ACTIVITY_MAX_HOURS: u64 = 30 * 24;
pub const ACTIVITY_MAX_MINUTES: u64 = 30 * 24 * 60;

/// Target type prefix used for device-scoped activity-log queries.
pub const ACTIVITY_TARGET_TYPE: &str = "bcdr-device";

/// Longest accepted path-segment identifier.
pub const MAX_IDENTIFIER_LEN: usize = 128;
