// pattern: Functional Core
//! Configuration parsing and appliance scope resolution.
//!
//! The launching process supplies credentials through the environment; the
//! server never resolves secrets itself and never accepts secret values as
//! CLI arguments.

use std::collections::{BTreeSet, HashSet};
use std::fmt;

use crate::error::Error;
use crate::identifiers::validate_serial;

pub const ENV_USERNAME: &str = "DATTO_BCDR_API_USERNAME";
pub const ENV_PASSWORD: &str = "DATTO_BCDR_API_PASSWORD";
pub const ENV_APPLIANCES: &str = "DATTO_BCDR_APPLIANCES";

/// Which appliances this server may talk to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ApplianceScope {
    /// Every appliance the credentials can see.
    All,
    /// Only the listed serials, matched case-sensitively and exactly.
    AllowList(BTreeSet<String>),
}

impl ApplianceScope {
    pub fn allows(&self, serial: &str) -> bool {
        match self {
            ApplianceScope::All => true,
            ApplianceScope::AllowList(list) => list.contains(serial),
        }
    }

    pub fn is_restricted(&self) -> bool {
        matches!(self, ApplianceScope::AllowList(_))
    }
}

/// Fully resolved startup configuration.
///
/// Credential values are held privately and redacted from `Debug` output so
/// accidental logging cannot leak them.
pub struct Config {
    scope: ApplianceScope,
    username: String,
    password: String,
}

impl Config {
    /// Build configuration from already-loaded sources.
    ///
    /// `username` and `password` come from the launching process environment.
    /// `appliance_list` is the already-precedence-resolved allowlist value
    /// (see [`prefer_cli`]): `None` means unrestricted.
    pub fn from_sources(
        username: Option<&str>,
        password: Option<&str>,
        appliance_list: Option<&str>,
    ) -> Result<Self, Error> {
        let username = non_empty_credential(username, ENV_USERNAME)?;
        let password = non_empty_credential(password, ENV_PASSWORD)?;
        let scope = resolve_appliance_scope(appliance_list)?;
        Ok(Self {
            scope,
            username,
            password,
        })
    }

    pub fn scope(&self) -> &ApplianceScope {
        &self.scope
    }

    pub fn username(&self) -> &str {
        &self.username
    }

    pub fn password(&self) -> &str {
        &self.password
    }
}

impl fmt::Debug for Config {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Config")
            .field("scope", &self.scope)
            .field("username", &"<redacted>")
            .field("password", &"<redacted>")
            .finish()
    }
}

fn non_empty_credential(value: Option<&str>, variable: &'static str) -> Result<String, Error> {
    match value {
        Some(value) if !value.is_empty() => Ok(value.to_owned()),
        _ => Err(Error::MissingCredential { variable }),
    }
}

/// Apply CLI-over-environment precedence for the appliance allowlist.
///
/// A value passed via `--appliances` replaces the environment value entirely;
/// the environment is consulted only when the flag is absent.
pub fn prefer_cli(cli: Option<&str>, env: Option<&str>) -> Option<String> {
    cli.map(str::to_owned).or_else(|| env.map(str::to_owned))
}

/// Resolve the appliance scope from one allowlist value.
///
/// An explicitly provided value from either source must parse as a nonempty
/// list of valid serials. Empty or partially empty values are rejected rather
/// than silently broadening scope to the whole account.
pub fn resolve_appliance_scope(list: Option<&str>) -> Result<ApplianceScope, Error> {
    match list {
        None => Ok(ApplianceScope::All),
        Some(raw) => Ok(ApplianceScope::AllowList(
            parse_serial_list(raw)?.into_iter().collect(),
        )),
    }
}

/// Parse a comma-separated allowlist.
///
/// Members are trimmed, must be nonempty valid serials, and are deduplicated
/// byte-exactly (case-sensitive) preserving first-seen order.
pub fn parse_serial_list(raw: &str) -> Result<Vec<String>, Error> {
    let mut out = Vec::new();
    let mut seen = HashSet::new();
    for member in raw.split(',') {
        let trimmed = member.trim();
        if trimmed.is_empty() {
            return Err(Error::InvalidAllowlist {
                reason: "list contains an empty member".to_owned(),
            });
        }
        validate_serial(trimmed).map_err(|e| Error::InvalidAllowlist {
            reason: format!("{e}; offending value {trimmed:?}"),
        })?;
        if seen.insert(trimmed.to_owned()) {
            out.push(trimmed.to_owned());
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn config_allowlist_precedence() {
        // Absent from both sources means unrestricted.
        assert_eq!(prefer_cli(None, None), None);
        assert_eq!(resolve_appliance_scope(None).unwrap(), ApplianceScope::All);
        assert!(!ApplianceScope::All.is_restricted());
        assert!(ApplianceScope::All.allows("ANYTHING1"));

        // The environment value is used when the CLI flag is absent.
        assert_eq!(prefer_cli(None, Some("ENV1")), Some("ENV1".to_owned()));

        // The CLI value overrides the environment value entirely.
        assert_eq!(
            prefer_cli(Some("CLI1"), Some("ENV1")),
            Some("CLI1".to_owned())
        );
        let resolved = resolve_appliance_scope(prefer_cli(Some("CLI1"), Some("ENV1")).as_deref())
            .unwrap_or_else(|e| panic!("valid cli list must resolve: {e}"));
        assert!(resolved.allows("CLI1"));
        assert!(!resolved.allows("ENV1"));

        // An explicit empty CLI value is rejected even when the environment
        // value is valid: the flag replaces the environment entirely.
        assert!(resolve_appliance_scope(prefer_cli(Some(""), Some("ENV1")).as_deref()).is_err());

        // Deduplication is case-sensitive and preserves first-seen order.
        let list = parse_serial_list("B, A, B, b, A").unwrap_or_else(|e| panic!("must parse: {e}"));
        assert_eq!(list, vec!["B".to_owned(), "A".to_owned(), "b".to_owned()]);
    }

    #[test]
    fn config_rejects_empty_members() {
        for hostile in ["", "   ", ",", " , ", "A,,B", "A, ,B", ",A", "A,"] {
            assert!(
                parse_serial_list(hostile).is_err(),
                "expected rejection of {hostile:?}"
            );
        }
        // Invalid serials are rejected with the offending value named.
        let err = parse_serial_list("GOOD1, BAD-2").unwrap_err();
        assert!(err.to_string().contains("BAD-2"), "error was {err}");
        // Valid lists pass.
        assert_eq!(
            parse_serial_list("A1,B2").unwrap_or_else(|e| panic!("must parse: {e}")),
            vec!["A1".to_owned(), "B2".to_owned()]
        );
    }

    #[test]
    fn config_requires_credentials() {
        let err = Config::from_sources(None, Some("p"), None).unwrap_err();
        assert!(err.to_string().contains(ENV_USERNAME), "error was {err}");
        let err = Config::from_sources(Some("u"), None, None).unwrap_err();
        assert!(err.to_string().contains(ENV_PASSWORD), "error was {err}");
        // Empty strings are treated as missing, not as anonymous credentials.
        let err = Config::from_sources(Some(""), Some("p"), None).unwrap_err();
        assert!(err.to_string().contains(ENV_USERNAME), "error was {err}");
        // A valid configuration resolves.
        let cfg = Config::from_sources(Some("u"), Some("p"), Some("A1"))
            .unwrap_or_else(|e| panic!("valid sources must build: {e}"));
        assert_eq!(cfg.username(), "u");
        assert_eq!(cfg.password(), "p");
        assert!(cfg.scope().allows("A1"));
    }

    #[test]
    fn config_debug_redacts_credentials() {
        let cfg = Config::from_sources(Some("secret-user"), Some("secret-pass"), None)
            .unwrap_or_else(|e| panic!("valid sources must build: {e}"));
        let debug = format!("{cfg:?}");
        assert!(
            !debug.contains("secret-user"),
            "debug leaked username: {debug}"
        );
        assert!(
            !debug.contains("secret-pass"),
            "debug leaked password: {debug}"
        );
    }
}
