//! A launch target safe to put in a monitor id (SYN-6427): lowercase ASCII letters and digits
//! joined by single `-`, at most `limits.toml` `rust_monitor_target_slug_chars_max` chars.

use engine_core::limits::MONITOR_TARGET_SLUG_CHARS_MAX;
use serde::Serialize;

const SEPARATOR: char = '-';

/// A slugged target. Built only by [`TargetSlug::from_text`]; text with no letter or digit has
/// no slug (the named absence is `None`).
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
#[serde(transparent)]
pub(crate) struct TargetSlug(String);

impl TargetSlug {
    pub(crate) fn from_text(text: &str) -> Option<Self> {
        let mut slug = String::new();
        for ch in text.chars() {
            if slug.len() >= MONITOR_TARGET_SLUG_CHARS_MAX {
                break;
            }
            if ch.is_ascii_alphanumeric() {
                slug.push(ch.to_ascii_lowercase());
            } else if !slug.is_empty() && !slug.ends_with(SEPARATOR) {
                slug.push(SEPARATOR);
            }
        }
        let slug = slug.trim_end_matches(SEPARATOR);
        (!slug.is_empty()).then(|| Self(slug.to_owned()))
    }

    pub(crate) fn as_str(&self) -> &str {
        &self.0
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_slug_is_safe_and_bounded() {
        assert_eq!(TargetSlug::from_text("Job-3 ../../etc {target}").map(|s| s.0), Some("job-3-etc-target".to_owned()));
        assert_eq!(TargetSlug::from_text("  ?? !! "), None);
        // Guard: the length bound; removing it lets the whole text through.
        let long = TargetSlug::from_text(&"a".repeat(MONITOR_TARGET_SLUG_CHARS_MAX * 4)).map(|s| s.0.len());
        assert_eq!(long, Some(MONITOR_TARGET_SLUG_CHARS_MAX));
    }
}
