//! Bounded, redacted stderr tail kept for a failed probe (SYN-6709).
//!
//! Probes run with a cleared environment, so there are no approved credential values to
//! mask by value (the `script_result` path). Redaction here is by shape: well-known token
//! prefixes, `Bearer <x>`, and `name=value` pairs whose name looks secret. The marker is the
//! same `[redacted]` the command-output path uses.

/// Lines of stderr kept for the owner (the last ones).
pub(crate) const PROBE_STDERR_TAIL_LINES_MAX: usize = 20;
/// Total bytes of stderr kept across all tail lines.
pub(crate) const PROBE_STDERR_TAIL_BYTES_MAX: usize = 2_048;
/// Bytes kept for any one line before it is cut.
const PROBE_STDERR_LINE_BYTES_MAX: usize = 240;
/// Marker shared with command-output redaction.
pub(crate) const REDACTED_MARKER: &str = "[redacted]";

const TOKEN_PREFIXES: &[&str] = &[
    "sk-", "sk_live_", "sk_test_", "rk_live_", "pk_live_", "ghp_", "gho_", "ghu_", "ghs_", "ghr_",
    "github_pat_", "xoxb-", "xoxp-", "xoxa-", "xoxs-", "AKIA", "ASIA", "AIza", "glpat-", "hf_",
    "eyJ",
];
const SECRET_NAME_PARTS: &[&str] =
    &["token", "secret", "password", "passwd", "api_key", "apikey", "auth", "credential", "private_key"];
const TOKEN_BODY_MIN: usize = 8;

/// The last [`PROBE_STDERR_TAIL_LINES_MAX`] non-empty lines of `bytes`, each control-free,
/// redacted, cut to a line bound, and all within [`PROBE_STDERR_TAIL_BYTES_MAX`] bytes.
/// When the byte bound bites, the oldest lines are dropped first.
pub(crate) fn stderr_tail(bytes: &[u8]) -> Vec<String> {
    let text = String::from_utf8_lossy(bytes);
    let mut kept: Vec<String> = Vec::new();
    let mut total = 0_usize;
    for raw in text.lines().rev() {
        if kept.len() == PROBE_STDERR_TAIL_LINES_MAX {
            break;
        }
        let line = bounded_line(&redact_line(&control_free(raw)));
        if line.is_empty() {
            continue;
        }
        if total + line.len() > PROBE_STDERR_TAIL_BYTES_MAX {
            break;
        }
        total += line.len();
        kept.push(line);
    }
    kept.reverse();
    kept
}

/// Replace secret-shaped words in `line` with [`REDACTED_MARKER`].
pub(crate) fn redact_line(line: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut redact_next = false;
    for (index, word) in line.split(' ').enumerate() {
        if index > 0 {
            out.push(' ');
        }
        if redact_next && !word.is_empty() {
            out.push_str(REDACTED_MARKER);
            redact_next = false;
            continue;
        }
        redact_next = word.eq_ignore_ascii_case("bearer") || word.eq_ignore_ascii_case("authorization:");
        out.push_str(&redact_word(word));
    }
    out
}

fn redact_word(word: &str) -> String {
    if let Some((name, value)) = word.split_once(['=', ':'])
        && !value.is_empty()
        && looks_secret_name(name)
    {
        let sep = &word[name.len()..=name.len()];
        return format!("{name}{sep}{REDACTED_MARKER}");
    }
    let trimmed = word.trim_matches(|c: char| matches!(c, '"' | '\'' | ',' | ';' | '(' | ')'));
    if looks_token(trimmed) { word.replace(trimmed, REDACTED_MARKER) } else { word.to_owned() }
}

fn looks_secret_name(name: &str) -> bool {
    let lower = name.trim_matches(|c: char| !c.is_ascii_alphanumeric() && c != '_').to_ascii_lowercase();
    !lower.is_empty() && SECRET_NAME_PARTS.iter().any(|part| lower.contains(part))
}

fn looks_token(word: &str) -> bool {
    TOKEN_PREFIXES.iter().any(|prefix| {
        word.strip_prefix(prefix).is_some_and(|body| {
            body.len() >= TOKEN_BODY_MIN
                && body.chars().all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        })
    })
}

fn control_free(raw: &str) -> String {
    raw.chars().map(|ch| if ch.is_control() { ' ' } else { ch }).collect::<String>().trim().to_owned()
}

fn bounded_line(line: &str) -> String {
    if line.len() <= PROBE_STDERR_LINE_BYTES_MAX {
        return line.to_owned();
    }
    let mut cut = PROBE_STDERR_LINE_BYTES_MAX;
    while !line.is_char_boundary(cut) {
        cut -= 1;
    }
    line[..cut].to_owned()
}
