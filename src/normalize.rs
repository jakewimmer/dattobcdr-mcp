// pattern: Functional Core
//! Pure response normalization: envelope validation, pagination consistency,
//! appliance scope filtering, activity target filtering, and sanitization of
//! upstream evidence into structured tool output.

use serde_json::{Value, json};

use crate::config::ApplianceScope;
use crate::error::{Error, RateLimitInfo};
use crate::identifiers::validate_serial;
use crate::limits::MAX_BACKUP_ENTRIES;

/// Which collection a normalized list output exposes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CollectionKey {
    Devices,
    Assets,
    Alerts,
    VmRestores,
    Activity,
}

impl CollectionKey {
    pub fn as_str(self) -> &'static str {
        match self {
            CollectionKey::Devices => "devices",
            CollectionKey::Assets => "assets",
            CollectionKey::Alerts => "alerts",
            CollectionKey::VmRestores => "vm_restores",
            CollectionKey::Activity => "activity",
        }
    }
}

/// A validated upstream list page.
#[derive(Debug, Clone, PartialEq)]
pub struct ParsedPage {
    pub items: Vec<Value>,
    /// Upstream pagination metadata, preserved verbatim and labeled upstream:
    /// its totals describe the upstream account or appliance, not an
    /// authorization boundary.
    pub upstream_pagination: Value,
    /// Whether upstream metadata indicates further pages. `None` when upstream
    /// provided no usable total-pages value.
    pub more_pages: Option<bool>,
}

/// Parse and validate a list envelope (`{"items": [...], "pagination": {...}}`).
///
/// The returned page must equal the requested page, and a nonempty page cannot
/// be preceded by its own total-page count. Inconsistent metadata is rejected
/// rather than turned into a paging loop.
pub fn parse_list_envelope(raw: Value, requested_page: u32) -> Result<ParsedPage, Error> {
    let schema_err = |detail: String| Error::Schema { detail };
    let Value::Object(root) = &raw else {
        return Err(schema_err(
            "expected an object envelope with items and pagination".to_owned(),
        ));
    };
    let items = root
        .get("items")
        .and_then(Value::as_array)
        .ok_or_else(|| schema_err("envelope is missing an items array".to_owned()))?;
    let pagination = root
        .get("pagination")
        .and_then(Value::as_object)
        .ok_or_else(|| schema_err("envelope is missing a pagination object".to_owned()))?;
    let returned_page = pagination
        .get("page")
        .and_then(Value::as_u64)
        .ok_or_else(|| schema_err("pagination.page is missing or not a number".to_owned()))?;
    if returned_page != u64::from(requested_page) {
        return Err(schema_err(format!(
            "upstream returned page {returned_page} but page {requested_page} was requested"
        )));
    }
    let total_pages = pagination.get("totalPages").and_then(Value::as_u64);
    if let Some(total) = total_pages
        && !items.is_empty()
        && total < returned_page
    {
        return Err(schema_err(format!(
            "upstream reported {total} total pages which precedes the nonempty returned page {returned_page}"
        )));
    }
    let more_pages = total_pages.map(|total| returned_page < total);
    Ok(ParsedPage {
        items: items.clone(),
        upstream_pagination: Value::Object(pagination.clone()),
        more_pages,
    })
}

/// Reject upstream pages that exceed the requested page size or the fixed cap.
pub fn check_item_count(items: &[Value], max_allowed: usize) -> Result<(), Error> {
    let max_allowed = max_allowed.min(crate::limits::MAX_LIST_RECORDS);
    if items.len() > max_allowed {
        return Err(Error::Schema {
            detail: format!(
                "upstream returned {} records which exceeds the requested page size cap of {max_allowed}",
                items.len()
            ),
        });
    }
    Ok(())
}

/// Keep only records whose `serialNumber` is a valid serial inside the scope.
///
/// Records with a missing, malformed, or out-of-scope serial are excluded
/// before any item is exposed. Returns the kept records and the dropped count.
pub fn filter_devices_by_scope(items: Vec<Value>, scope: &ApplianceScope) -> (Vec<Value>, u64) {
    let mut kept = Vec::new();
    let mut dropped = 0u64;
    for item in items {
        let passes = item
            .get("serialNumber")
            .and_then(Value::as_str)
            .is_some_and(|serial| validate_serial(serial).is_ok() && scope.allows(serial));
        if passes {
            kept.push(item);
        } else {
            dropped += 1;
        }
    }
    (kept, dropped)
}

/// Validate list records as objects and recursively remove fetchable URLs.
pub fn sanitize_list_records(items: Vec<Value>) -> Result<Vec<Value>, Error> {
    items
        .into_iter()
        .map(|mut item| {
            if !item.is_object() {
                return Err(Error::Schema {
                    detail: "record is not an object".to_owned(),
                });
            }
            remove_fetchable_urls(&mut item);
            Ok(item)
        })
        .collect()
}

/// Keep only activity records attributable to the requested appliance.
///
/// A record survives only when `targetType` exactly matches the expected
/// target type and `targetId` exactly matches the requested serial. Records
/// with missing, null, non-string, or conflicting target fields are dropped
/// and can never leak. Returns the kept records and the dropped count.
pub fn filter_activity_records(
    items: Vec<Value>,
    serial: &str,
    expected_target_type: &str,
) -> Result<(Vec<Value>, u64), Error> {
    let mut kept = Vec::new();
    let mut dropped = 0u64;
    for item in items {
        let obj = item.as_object().ok_or_else(|| Error::Schema {
            detail: "activity record is not an object".to_owned(),
        })?;
        let target_type = obj.get("targetType").and_then(Value::as_str);
        let target_id = obj.get("targetId").and_then(Value::as_str);
        if target_type == Some(expected_target_type) && target_id == Some(serial) {
            kept.push(Value::Object(obj.clone()));
        } else {
            dropped += 1;
        }
    }
    Ok((kept, dropped))
}

/// Normalize asset list items.
///
/// Heavy backup histories are replaced with their available count (directing
/// callers to get_asset), and fetchable upstream URLs are removed. All other
/// fields, including nulls and unknown fields, are preserved.
pub fn normalize_asset_list_items(items: Vec<Value>) -> Result<Vec<Value>, Error> {
    items
        .into_iter()
        .map(|item| {
            let mut obj = match item {
                Value::Object(map) => map,
                other => {
                    return Err(Error::Schema {
                        detail: format!(
                            "asset list item is not an object (got {})",
                            json_type(&other)
                        ),
                    });
                }
            };
            match obj.remove("backups") {
                None => {}
                Some(Value::Null) => {
                    obj.insert("backup_history_count".to_owned(), Value::Null);
                }
                Some(Value::Array(entries)) => {
                    let count = entries.len();
                    obj.insert("backup_history_count".to_owned(), json!(count));
                }
                Some(_) => {
                    return Err(Error::Schema {
                        detail: "asset backups field is not an array".to_owned(),
                    });
                }
            }
            let mut value = Value::Object(obj);
            remove_fetchable_urls(&mut value);
            match value {
                Value::Object(map) => Ok(Value::Object(map)),
                _ => unreachable!("object survives url sanitization"),
            }
        })
        .collect()
}

/// Recursively remove object fields whose names end in "url"
/// (case-insensitive). Upstream links are never exposed as fetchable targets.
pub fn remove_fetchable_urls(value: &mut Value) {
    match value {
        Value::Object(map) => {
            let removable: Vec<String> = map
                .keys()
                .filter(|key| key.to_ascii_lowercase().ends_with("url"))
                .cloned()
                .collect();
            for key in removable {
                map.remove(&key);
            }
            for child in map.values_mut() {
                remove_fetchable_urls(child);
            }
        }
        Value::Array(items) => items.iter_mut().for_each(remove_fetchable_urls),
        _ => {}
    }
}

/// Require an object root and sanitize fetchable URLs out of it.
pub fn require_object(raw: Value, what: &str) -> Result<Value, Error> {
    let mut object = match raw {
        object @ Value::Object(_) => object,
        other => {
            return Err(Error::Schema {
                detail: format!("{what} is not an object (got {})", json_type(&other)),
            });
        }
    };
    remove_fetchable_urls(&mut object);
    Ok(object)
}

/// Parse asset detail: a bare array of backup entries, or an object with an
/// `items` array. Every matching element is retained; unsupported shapes are
/// safe schema errors. Entries beyond the cap fail explicitly rather than
/// truncating.
pub fn parse_asset_detail(raw: Value) -> Result<Vec<Value>, Error> {
    let entries: Vec<Value> = match raw {
        Value::Array(items) => items,
        Value::Object(ref object) => match object.get("items") {
            Some(Value::Array(items)) => items.clone(),
            _ => {
                return Err(Error::Schema {
                    detail: "asset detail must be a bare array or an object with an items array"
                        .to_owned(),
                });
            }
        },
        other => {
            return Err(Error::Schema {
                detail: format!(
                    "asset detail must be an array or object with items (got {})",
                    json_type(&other)
                ),
            });
        }
    };
    for entry in &entries {
        if !entry.is_object() {
            return Err(Error::Schema {
                detail: "asset detail entry is not an object".to_owned(),
            });
        }
    }
    if entries.len() > MAX_BACKUP_ENTRIES {
        return Err(Error::Schema {
            detail: format!(
                "upstream returned {} backup entries which exceeds the {MAX_BACKUP_ENTRIES} entry cap",
                entries.len()
            ),
        });
    }
    Ok(entries
        .into_iter()
        .map(|mut entry| {
            remove_fetchable_urls(&mut entry);
            entry
        })
        .collect())
}

fn json_type(value: &Value) -> &'static str {
    match value {
        Value::Null => "null",
        Value::Bool(_) => "boolean",
        Value::Number(_) => "number",
        Value::String(_) => "string",
        Value::Array(_) => "array",
        Value::Object(_) => "object",
    }
}

/// Rate-limit metadata as a serializable value. `null` means no metadata was
/// present and implies nothing about the remaining budget.
fn rate_limit_value(info: Option<&RateLimitInfo>) -> Value {
    match info {
        None => Value::Null,
        Some(info) => json!({
            "limit": info.limit,
            "remaining": info.remaining,
            "reset": info.reset,
            "retry_after": info.retry_after,
        }),
    }
}

/// Build a normalized list output envelope.
#[allow(clippy::too_many_arguments)]
pub fn list_output(
    retrieved_at_unix_seconds: u64,
    scope_filtered: bool,
    scope_dropped_records: u64,
    more_pages: Option<bool>,
    upstream_pagination: Value,
    rate_limit: Option<&RateLimitInfo>,
    key: CollectionKey,
    items: &[Value],
) -> Value {
    json!({
        "retrieved_at_unix_seconds": retrieved_at_unix_seconds,
        "scope_filtered": scope_filtered,
        "scope_dropped_records": scope_dropped_records,
        "more_pages": more_pages,
        "upstream_pagination": upstream_pagination,
        "rate_limit": rate_limit_value(rate_limit),
        key.as_str(): items,
    })
}

/// Build a normalized device detail output.
pub fn device_output(
    retrieved_at_unix_seconds: u64,
    rate_limit: Option<&RateLimitInfo>,
    device: Value,
) -> Value {
    json!({
        "retrieved_at_unix_seconds": retrieved_at_unix_seconds,
        "rate_limit": rate_limit_value(rate_limit),
        "device": device,
    })
}

/// Build a normalized asset detail output.
///
/// The entries are what upstream reported for this volume; they are not an
/// assertion of complete historical backup coverage.
pub fn asset_detail_output(
    retrieved_at_unix_seconds: u64,
    serial: &str,
    volume: &str,
    rate_limit: Option<&RateLimitInfo>,
    entries: Vec<Value>,
) -> Value {
    json!({
        "retrieved_at_unix_seconds": retrieved_at_unix_seconds,
        "serial_number": serial,
        "volume": volume,
        "rate_limit": rate_limit_value(rate_limit),
        "entry_count": entries.len(),
        "reported_backup_entries": entries,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::limits::MAX_BACKUP_ENTRIES;

    fn pagination(page: u64, per_page: u64, total_pages: u64, count: u64) -> Value {
        json!({"page": page, "perPage": per_page, "totalPages": total_pages, "count": count})
    }

    fn envelope(items: Value, pagination: Value) -> Value {
        json!({"items": items, "pagination": pagination})
    }

    #[test]
    fn pagination_total_is_not_page_length() {
        // Live-observed shape: one item returned while count reports 45 total.
        let raw = envelope(json!([{"name": "device-a"}]), pagination(1, 1, 45, 45));
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = parse_list_envelope(raw, 1).unwrap_or_else(|e| panic!("must parse: {e}"));
        assert_eq!(items.len(), 1);
        assert_eq!(upstream_pagination["count"], 45);
        assert_eq!(more_pages, Some(true));
        let output = list_output(
            0,
            false,
            0,
            more_pages,
            upstream_pagination,
            None,
            CollectionKey::Devices,
            &items,
        );
        assert_eq!(output["upstream_pagination"]["count"], 45);
        assert_eq!(output["devices"].as_array().map(Vec::len), Some(1));
        assert_eq!(output["more_pages"], json!(true));
    }

    #[test]
    fn inconsistent_pagination_rejected() {
        // Returned page differs from the requested page.
        let raw = envelope(json!([{"a": 1}]), pagination(2, 25, 1, 1));
        assert!(parse_list_envelope(raw, 1).is_err());
        // Total pages precede the nonempty returned page.
        let raw = envelope(json!([{"a": 1}]), pagination(2, 25, 1, 1));
        assert!(parse_list_envelope(raw, 2).is_err());
        // Missing or non-numeric pagination fields are rejected.
        let raw = json!({"items": [], "pagination": {"perPage": 25}});
        assert!(parse_list_envelope(raw, 1).is_err());
        let raw = json!({"items": "nope", "pagination": {}});
        assert!(parse_list_envelope(raw, 1).is_err());
    }

    #[test]
    fn filtered_empty_page_retains_next_page() {
        // An empty filtered page beyond the first can still have next pages.
        let raw = envelope(json!([]), pagination(2, 25, 5, 100));
        let ParsedPage {
            items,
            upstream_pagination,
            more_pages,
        } = parse_list_envelope(raw, 2).unwrap_or_else(|e| panic!("must parse: {e}"));
        assert_eq!(more_pages, Some(true));
        assert!(items.is_empty());
        let output = list_output(
            0,
            true,
            0,
            more_pages,
            upstream_pagination,
            None,
            CollectionKey::Devices,
            &items,
        );
        assert_eq!(output["more_pages"], json!(true));
        assert_eq!(output["devices"].as_array().map(Vec::len), Some(0));
        // A genuinely final empty page reports no next page.
        let raw = envelope(json!([]), pagination(1, 25, 1, 0));
        let parsed = parse_list_envelope(raw, 1).unwrap_or_else(|e| panic!("must parse: {e}"));
        assert_eq!(parsed.more_pages, Some(false));
        // Upstream without totalPages leaves next-page state unknown.
        let raw = json!({"items": [], "pagination": {"page": 1, "perPage": 25}});
        let parsed = parse_list_envelope(raw, 1).unwrap_or_else(|e| panic!("must parse: {e}"));
        assert_eq!(parsed.more_pages, None);
    }

    #[test]
    fn check_item_count_enforces_requested_size() {
        let items = vec![json!({}); 26];
        assert!(check_item_count(&items, 25).is_err());
        assert!(check_item_count(&items[..25], 25).is_ok());
        let at_global_cap = vec![json!({}); 100];
        let above_global_cap = vec![json!({}); 101];
        assert!(check_item_count(&above_global_cap, 101).is_err());
        assert!(check_item_count(&at_global_cap, 100).is_ok());
    }

    #[test]
    fn list_record_sanitization_removes_urls_and_requires_objects() {
        let records = sanitize_list_records(vec![json!({
            "name": "appliance",
            "remoteWebUrl": "https://bad.example",
            "details": {"nestedURL": "https://bad.example/nested", "note": null}
        })])
        .unwrap_or_else(|e| panic!("object record must sanitize: {e}"));
        assert_eq!(records[0]["name"], json!("appliance"));
        assert_eq!(records[0]["details"]["note"], Value::Null);
        assert!(records[0].get("remoteWebUrl").is_none());
        assert!(records[0]["details"].get("nestedURL").is_none());
        let err = sanitize_list_records(vec![json!(7)]).unwrap_err();
        assert!(matches!(err, Error::Schema { detail } if detail == "record is not an object"));
    }

    #[test]
    fn device_scope_filtering_drops_malformed_and_foreign() {
        let scope = ApplianceScope::AllowList(["GOOD1".to_owned()].into_iter().collect());
        let items = vec![
            json!({"serialNumber": "GOOD1", "name": "in-scope"}),
            json!({"serialNumber": "OTHER9", "name": "out-of-scope"}),
            json!({"name": "missing serial"}),
            json!({"serialNumber": 123, "name": "numeric serial"}),
        ];
        let (kept, dropped) = filter_devices_by_scope(items, &scope);
        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0]["name"], "in-scope");
        assert_eq!(dropped, 3);
        // Unrestricted scope still drops malformed serials only.
        let items = vec![
            json!({"serialNumber": "GOOD1"}),
            json!({"serialNumber": "OTHER9"}),
            json!({"name": "missing serial"}),
        ];
        let (kept, dropped) = filter_devices_by_scope(items, &ApplianceScope::All);
        assert_eq!(kept.len(), 2);
        assert_eq!(dropped, 1);
    }

    #[test]
    fn activity_filters_ambiguous_targets() {
        let serial = "SERIAL7";
        let items = vec![
            json!({"targetType": "bcdr-device", "targetId": "SERIAL7", "action": "ok"}),
            json!({"targetType": "bcdr-device", "targetId": "OTHER999", "action": "other serial"}),
            json!({"targetType": "agent", "targetId": "SERIAL7", "action": "matching id wrong type"}),
            json!({"targetId": "SERIAL7", "action": "missing target type"}),
            json!({"targetType": "bcdr-device", "targetId": null, "action": "null target id"}),
            json!({"targetType": "bcdr-device", "targetId": 42, "action": "numeric target id"}),
            json!({"targetType": null, "targetId": "SERIAL7", "action": "null target type"}),
            json!(7),
        ];
        // The non-object record is a safe schema error rather than a leak.
        assert!(filter_activity_records(items, serial, "bcdr-device").is_err());
        let items = vec![
            json!({"targetType": "bcdr-device", "targetId": "SERIAL7", "action": "ok"}),
            json!({"targetType": "bcdr-device", "targetId": "OTHER999"}),
            json!({"targetType": "agent", "targetId": "SERIAL7"}),
            json!({"targetId": "SERIAL7"}),
            json!({"targetType": "bcdr-device", "targetId": null}),
            json!({"targetType": "bcdr-device", "targetId": 42}),
        ];
        let (kept, dropped) = filter_activity_records(items, serial, "bcdr-device")
            .unwrap_or_else(|e| panic!("must filter: {e}"));
        assert_eq!(kept.len(), 1);
        assert_eq!(kept[0]["action"], "ok");
        assert_eq!(dropped, 5);
    }

    #[test]
    fn listing_omits_backup_history() {
        let item = json!({
            "name": "web-server",
            "assetId": 12,
            "volume": "vol1",
            "localIp": null,
            "backups": [{"timestamp": "t1"}, {"timestamp": "t2"}, {"timestamp": "t3"},
                         {"timestamp": "t4"}, {"timestamp": "t5"}, {"timestamp": "t6"}, {"timestamp": "t7"}],
            "lastScreenshotUrl": "https://appliance.example/screenshot",
            "os": "Windows Server 2022"
        });
        let normalized = normalize_asset_list_items(vec![item])
            .unwrap_or_else(|e| panic!("must normalize: {e}"));
        assert_eq!(normalized.len(), 1);
        let asset = &normalized[0];
        assert_eq!(asset["backup_history_count"], 7);
        assert!(
            asset.get("backups").is_none(),
            "backup history must be omitted"
        );
        assert!(
            asset.get("lastScreenshotUrl").is_none(),
            "fetchable URL must be removed"
        );
        assert_eq!(asset["localIp"], Value::Null);
        assert_eq!(asset["os"], "Windows Server 2022");
        // A null backups field is preserved as an unknown count.
        let item = json!({"name": "x", "backups": null});
        let normalized = normalize_asset_list_items(vec![item])
            .unwrap_or_else(|e| panic!("must normalize: {e}"));
        assert_eq!(normalized[0]["backup_history_count"], Value::Null);
        // A non-array backups field is a safe schema error.
        assert!(normalize_asset_list_items(vec![json!({"backups": "nope"})]).is_err());
        // Non-object items are a safe schema error.
        assert!(normalize_asset_list_items(vec![json!(7)]).is_err());
    }

    #[test]
    fn nullable_unknown_fields_preserved() {
        let device = json!({
            "serialNumber": "GOOD1",
            "internalIP": null,
            "customThing": {"a": [1, 2], "nestedUrl": "https://drop.me"},
            "remoteWebUrl": "https://appliance.example/remote",
            "unknownStatus": "weird-status-value"
        });
        let sanitized = require_object(device, "device detail")
            .unwrap_or_else(|e| panic!("must sanitize: {e}"));
        assert_eq!(sanitized["internalIP"], Value::Null);
        assert_eq!(sanitized["unknownStatus"], "weird-status-value");
        assert_eq!(sanitized["customThing"]["a"], json!([1, 2]));
        assert!(sanitized["customThing"].get("nestedUrl").is_none());
        assert!(sanitized.get("remoteWebUrl").is_none());
        assert!(require_object(json!([1]), "device detail").is_err());
    }

    #[test]
    fn asset_response_shapes() {
        let entries = json!([
            {"timestamp": "2026-12-23T00:00:00Z", "backup": {"status": "ok"}, "localVerification": {}, "advancedVerification": null}
        ]);
        // Bare array (live-observed shape).
        let parsed = parse_asset_detail(entries.clone())
            .unwrap_or_else(|e| panic!("bare array must parse: {e}"));
        assert_eq!(parsed.len(), 1);
        // Object with items array is also accepted.
        let parsed = parse_asset_detail(json!({"items": entries}))
            .unwrap_or_else(|e| panic!("items array must parse: {e}"));
        assert_eq!(parsed.len(), 1);
        // Unsupported shapes are safe schema errors.
        assert!(parse_asset_detail(json!({"data": []})).is_err());
        assert!(parse_asset_detail(json!("nope")).is_err());
        assert!(parse_asset_detail(json!([1])).is_err());
    }

    #[test]
    fn asset_history_limit_fails_explicitly() {
        let entries = vec![json!({"timestamp": "t"}); MAX_BACKUP_ENTRIES + 1];
        let err = parse_asset_detail(Value::Array(entries)).unwrap_err();
        assert!(
            err.to_string().contains("exceeds"),
            "error must explain the cap: {err}"
        );
        // Exactly at the cap is allowed.
        let entries = vec![json!({"timestamp": "t"}); MAX_BACKUP_ENTRIES];
        assert!(parse_asset_detail(Value::Array(entries)).is_ok());
    }
}
