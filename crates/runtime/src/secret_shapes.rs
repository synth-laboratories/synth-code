//! Secrets that show by their shape, wherever they stand in a line of output.
//!
//! `python/synth_code/redact.py` masks the same shapes in exports, cards and memory. Both are
//! tested with `schema/secret_shapes.json`, so neither can know a shape the other misses.

/// Keys that start alike, and the length from which such a word is a whole key.
struct Issued {
    shortest: usize,
    prefixes: &'static [&'static str],
}

/// What follows the prefix may hold `-` and `_`.
const KEYS: Issued = Issued { shortest: 20, prefixes: &[
    "sk-", "sk_live_", "sk_test_", "rk_live_", "rk_test_", "pk_live_", "whsec_", "ghp_", "gho_", "ghs_", "ghu_", "ghr_", "github_pat_",
    "xoxa-", "xoxb-", "xoxp-", "xoxr-", "xoxs-", "xapp-", "glpat-", "AIza", "pypi-", "hvs.",
] };
/// Ordinary names start with these too (`hf_hub_download`): letters and digits only follow.
const PLAIN_KEYS: Issued = Issued { shortest: 30, prefixes: &["hf_", "npm_"] };
/// A key cut off by a line bound still shows this much after its prefix.
const CUT_KEY_BYTES_MIN: usize = 8;

/// A word shaped like a key that a known service issued.
pub(crate) fn issued_key(word: &str) -> bool {
    let long = word.len() >= KEYS.shortest;
    (long && KEYS.prefixes.iter().any(|prefix| word.starts_with(prefix)))
        || PLAIN_KEYS.prefixes.iter().any(|prefix| {
            word.len() >= PLAIN_KEYS.shortest
                && word.strip_prefix(prefix).is_some_and(|rest| rest.bytes().all(|b| b.is_ascii_alphanumeric()))
        })
        || (word.len() == 20
            && (word.starts_with("AKIA") || word.starts_with("ASIA"))
            && word.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit()))
        || (word.starts_with("eyJ") && word.matches('.').count() == 2 && long)
}

/// A word that starts like an issued key and may have been cut off, for output that is bounded first.
pub(crate) fn started_key(word: &str) -> bool {
    issued_key(word)
        || KEYS.prefixes.iter().chain(&["hf_", "AKIA", "ASIA", "eyJ"]).any(|prefix| {
            word.strip_prefix(prefix).is_some_and(|body| {
                body.len() >= CUT_KEY_BYTES_MIN
                    && body.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.'))
            })
        })
}

/// `line` with the secret of a URL, a `Basic` sign-in, a cookie header or a netrc entry masked.
pub(crate) fn redact(line: &str, mask: &str) -> String {
    let line = in_urls(line, mask);
    let line = after(&line, mask, basic);
    let line = after(&line, mask, cookie);
    after(&line, mask, netrc)
}

/// Replace what FIND names, once per line: these shapes fill the rest of a header or an entry.
fn after(line: &str, mask: &str, find: fn(&str) -> Option<(usize, usize)>) -> String {
    match find(line) {
        Some((from, end)) => format!("{}{mask}{}", &line[..from], &line[end..]),
        None => line.to_owned(),
    }
}

/// `scheme://user:password@host`, or a key in the user's place.
fn in_urls(line: &str, mask: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let mut rest = line;
    while let Some(at) = rest.find("://") {
        let (head, authority) = rest.split_at(at + 3);
        out.push_str(head);
        let end = authority
            .find(|c: char| c.is_whitespace() || matches!(c, '/' | '?' | '#' | '"' | '\'' | '`' | '<' | '>'))
            .unwrap_or(authority.len());
        rest = authority;
        if let Some((user, _)) = authority[..end].rsplit_once('@') {
            match user.split_once(':') {
                Some((name, password)) if !password.is_empty() => {
                    out.push_str(name);
                    out.push(':');
                    out.push_str(mask);
                    rest = &authority[user.len()..];
                }
                None if issued_key(user) => {
                    out.push_str(mask);
                    rest = &authority[user.len()..];
                }
                _ => {}
            }
        }
    }
    out.push_str(rest);
    out
}

/// Where WORD ends in `lower`, when no letter or digit stands right before it.
fn word_end(lower: &str, word: &str) -> Option<usize> {
    lower.match_indices(word).find_map(|(at, _)| {
        let joined = lower[..at].bytes().next_back().is_some_and(|b| b.is_ascii_alphanumeric());
        (!joined).then_some(at + word.len())
    })
}

/// `Authorization: Basic <base64>`. `Basic` alone is an ordinary word.
fn basic(line: &str) -> Option<(usize, usize)> {
    let lower = line.to_ascii_lowercase();
    let header = word_end(&lower, "authorization")?;
    let scheme = header + word_end(&lower[header..], "basic")?;
    let from = scheme + line[scheme..].len() - line[scheme..].trim_start_matches(' ').len();
    let end = line[from..].find(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '+' | '/' | '=' | '-' | '_')))
        .map_or(line.len(), |at| from + at);
    (from > scheme && end > from).then_some((from, end))
}

/// The value of a `Cookie:` or `Set-Cookie:` header, up to the quote or line that closes it.
fn cookie(line: &str) -> Option<(usize, usize)> {
    let colon = word_end(&line.to_ascii_lowercase(), "cookie:")?;
    let from = colon + line[colon..].len() - line[colon..].trim_start_matches(' ').len();
    let end = line[from..].find(['"', '\'']).map_or(line.len(), |at| from + at);
    line[from..end].contains('=').then_some((from, end))
}

/// The password of `machine … login … password …`: one word stands between the two names.
fn netrc(line: &str) -> Option<(usize, usize)> {
    let word = |from: usize| {
        let start = from + line[from..].len() - line[from..].trim_start().len();
        let end = line[start..].find(char::is_whitespace).map_or(line.len(), |at| start + at);
        (start, end)
    };
    let (_, name) = word(word_end(&line.to_ascii_lowercase(), "login ")?);
    let (at, label) = word(name);
    let (from, end) = word(label);
    (line[at..label].eq_ignore_ascii_case("password") && end > from).then_some((from, end))
}

#[cfg(test)]
mod tests {
    use crate::command_result::redact;

    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Shape {
        name: String,
        text: Vec<String>,
        secret: Vec<String>,
    }

    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Shapes {
        #[serde(rename = "about")]
        _about: String,
        masked: Vec<Shape>,
        ordinary: Vec<String>,
    }

    fn shapes() -> serde_json::Result<Shapes> {
        serde_json::from_str(include_str!("../schema/secret_shapes.json"))
    }

    #[test]
    fn every_known_shape_is_masked_in_command_output() -> serde_json::Result<()> {
        let shown: Vec<String> = shapes()?
            .masked
            .into_iter()
            .filter(|shape| redact(&shape.text.concat()).contains(&shape.secret.concat()))
            .map(|shape| shape.name)
            .collect();
        assert_eq!(shown, Vec::<String>::new());
        Ok(())
    }

    #[test]
    fn a_probe_error_line_masks_what_stands_in_an_address_or_a_header() -> serde_json::Result<()> {
        let named = ["url password", "second url password", "basic", "cookie", "set-cookie", "netrc"];
        let rows: Vec<Shape> = shapes()?.masked.into_iter().filter(|shape| named.contains(&shape.name.as_str())).collect();
        assert_eq!(rows.len(), named.len());
        for shape in rows {
            let line = crate::monitors::probe_stderr::redact_line(&shape.text.concat());
            assert!(!line.contains(&shape.secret.concat()), "{}", shape.name);
        }
        Ok(())
    }

    #[test]
    fn ordinary_lines_that_resemble_a_shape_stay_readable() -> serde_json::Result<()> {
        for line in shapes()?.ordinary {
            assert_eq!(redact(&line), line);
        }
        Ok(())
    }
}
