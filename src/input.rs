// pattern: Functional Core
//! Tool input validation for pagination and activity look-back windows.

use crate::error::Error;
use crate::limits::{
    ACTIVITY_MAX_DAYS, ACTIVITY_MAX_HOURS, ACTIVITY_MAX_MINUTES, DEFAULT_PAGE, DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
};

/// Validated upstream page request parameters.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PageParams {
    pub page: u32,
    pub per_page: u32,
}

/// Validate optional page/page_size inputs, applying documented defaults.
///
/// `page` must be positive; `page_size` must be between 1 and
/// [`MAX_PAGE_SIZE`].
pub fn validate_page_params(
    page: Option<u64>,
    page_size: Option<u64>,
) -> Result<PageParams, Error> {
    let page = page.unwrap_or(DEFAULT_PAGE as u64);
    let per_page = page_size.unwrap_or(DEFAULT_PAGE_SIZE as u64);
    if page == 0 || page > u64::from(u32::MAX) {
        return Err(Error::InvalidParameter {
            name: "page",
            reason: "must be a positive integer no greater than u32::MAX".to_owned(),
        });
    }
    if per_page == 0 || per_page > MAX_PAGE_SIZE as u64 {
        return Err(Error::InvalidParameter {
            name: "page_size",
            reason: format!("must be between 1 and {MAX_PAGE_SIZE}"),
        });
    }
    Ok(PageParams {
        page: page as u32,
        per_page: per_page as u32,
    })
}

/// Unit for an activity look-back window.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Deserialize, schemars::JsonSchema)]
#[serde(rename_all = "lowercase")]
pub enum ActivityUnit {
    Days,
    Hours,
    Minutes,
}

impl ActivityUnit {
    pub fn as_str(self) -> &'static str {
        match self {
            ActivityUnit::Days => "days",
            ActivityUnit::Hours => "hours",
            ActivityUnit::Minutes => "minutes",
        }
    }

    fn max_since(self) -> u64 {
        match self {
            ActivityUnit::Days => ACTIVITY_MAX_DAYS,
            ActivityUnit::Hours => ACTIVITY_MAX_HOURS,
            ActivityUnit::Minutes => ACTIVITY_MAX_MINUTES,
        }
    }
}

/// Validated activity look-back window (bounded at 30 days equivalent).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ActivityInterval {
    pub since: u64,
    pub unit: ActivityUnit,
}

/// Validate an activity look-back window.
///
/// `since` must be a positive integer within the 30-day-equivalent bound for
/// the chosen unit.
pub fn validate_activity_interval(
    since: u64,
    unit: ActivityUnit,
) -> Result<ActivityInterval, Error> {
    if since == 0 {
        return Err(Error::InvalidParameter {
            name: "since",
            reason: "must be a positive integer".to_owned(),
        });
    }
    let max = unit.max_since();
    if since > max {
        return Err(Error::InvalidParameter {
            name: "since",
            reason: format!(
                "look-back must not exceed 30 days (maximum {} {})",
                max,
                unit.as_str()
            ),
        });
    }
    Ok(ActivityInterval { since, unit })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn page_params_defaults_and_bounds() {
        let defaults =
            validate_page_params(None, None).unwrap_or_else(|e| panic!("defaults valid: {e}"));
        assert_eq!(defaults.page, 1);
        assert_eq!(defaults.per_page, 25);
        assert_eq!(
            validate_page_params(Some(3), Some(100)).unwrap_or_else(|e| panic!("valid: {e}")),
            PageParams {
                page: 3,
                per_page: 100
            }
        );
        for (page, size) in [
            (Some(0u64), Some(10u64)),
            (None, Some(0)),
            (None, Some(101)),
        ] {
            assert!(
                validate_page_params(page, size).is_err(),
                "page {page:?} size {size:?} must be rejected"
            );
        }
        assert!(validate_page_params(Some(u64::from(u32::MAX)), None).is_ok());
        assert!(validate_page_params(Some(u64::from(u32::MAX) + 1), None).is_err());
        assert!(validate_page_params(Some(0), None).is_err());
        assert!(validate_page_params(None, Some(0)).is_err());
        assert!(validate_page_params(None, Some(101)).is_err());
    }

    #[test]
    fn activity_interval_bounds() {
        assert_eq!(
            validate_activity_interval(1, ActivityUnit::Days)
                .unwrap_or_else(|e| panic!("valid: {e}")),
            ActivityInterval {
                since: 1,
                unit: ActivityUnit::Days
            }
        );
        assert!(validate_activity_interval(0, ActivityUnit::Days).is_err());
        assert!(validate_activity_interval(31, ActivityUnit::Days).is_err());
        assert!(validate_activity_interval(721, ActivityUnit::Hours).is_err());
        assert!(validate_activity_interval(43_201, ActivityUnit::Minutes).is_err());
        assert!(validate_activity_interval(720, ActivityUnit::Hours).is_ok());
        assert!(validate_activity_interval(43_200, ActivityUnit::Minutes).is_ok());
    }
}
