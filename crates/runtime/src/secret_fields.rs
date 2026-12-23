//! Masks the value of a secret-named field written with quotes: `"access_token": "…"`,
//! `'password': '…'`, `PASSWORD="…"`, `api_key = "…"`, and the same inside an escaped string.
//!
//! This is the shape sign-in files and settings print in. Bare `NAME=value` and `NAME: value`
//! assignments, and values that look like a known token, are `command_result`'s own rules.
//! Quoted names are everywhere in ordinary output, so a name is read word by word here:
//! `max_tokens`, `primary_key` and `tokenizer` stay readable.

/// Longest name read back from a separator, in bytes.
const NAME_BYTES_MAX: usize = 128;
/// No issued token is shorter; a model's own token text (`"token": "the"`) usually is.
const TOKEN_CHARS_MIN: usize = 8;

/// What a field's name says its value is.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Field {
    Ordinary,
    /// A password, secret or key, whatever its length.
    Secret,
    /// A token: a secret unless the value is too short to be one.
    Token,
}

/// Words that make `KEY` a credential. `primary_key`, `sort_key` and `cache_key` are not.
const KEY_OWNERS: [&str; 12] = [
    "API", "ACCESS", "SECRET", "PRIVATE", "SIGNING", "ENCRYPTION", "AUTH", "SERVICE", "MASTER", "DEPLOY", "SSH", "ACCOUNT",
];
/// The special tokens of a model's vocabulary.
const VOCABULARY: [&str; 8] = ["EOS", "BOS", "PAD", "UNK", "SEP", "CLS", "MASK", "STOP"];

fn words(name: &str) -> Vec<String> {
    let mut words = vec![String::new()];
    let mut lower = false;
    for c in name.chars() {
        if !c.is_ascii_alphanumeric() || (c.is_ascii_uppercase() && lower) {
            words.push(String::new());
        }
        lower = c.is_ascii_lowercase();
        if c.is_ascii_alphanumeric()
            && let Some(word) = words.last_mut()
        {
            word.push(c.to_ascii_uppercase());
        }
    }
    words.iter_mut().for_each(|word| word.truncate(word.trim_end_matches(|c: char| c.is_ascii_digit()).len()));
    words.retain(|word| !word.is_empty());
    words
}

fn field(name: &str) -> Field {
    let words = words(name);
    let secret = |word: &String| {
        ["PASSWORD", "PASSWD", "PASSPHRASE"].iter().any(|kind| word.contains(kind))
            || ["SECRET", "SECRETS", "CREDENTIAL", "CREDENTIALS", "APIKEY", "SECRETKEY", "ACCESSKEY", "PRIVATEKEY"]
                .iter()
                .any(|kind| word.ends_with(kind))
    };
    if words.iter().any(secret) {
        return Field::Secret;
    }
    let mut named = words.iter().rev().filter(|word| *word != "VALUE");
    let (last, before) = (named.next(), named.next());
    let before_is = |known: &[&str]| before.is_some_and(|word| known.contains(&word.as_str()));
    match last.map(String::as_str) {
        // A setting such as HF_KEY is a credential whoever issued it.
        Some("KEY") if before_is(&KEY_OWNERS) || !name.bytes().any(|b| b.is_ascii_lowercase()) => Field::Secret,
        Some(word) if word.ends_with("TOKEN") && !before_is(&VOCABULARY) => Field::Token,
        _ => Field::Ordinary,
    }
}

/// An opening or closing quote: its mark, and how many backslashes escape it.
#[derive(Clone, Copy, PartialEq, Eq)]
struct Quote {
    mark: u8,
    escapes: usize,
}

impl Quote {
    fn opening(text: &str) -> Option<Self> {
        let escapes = text.bytes().take_while(|b| *b == b'\\').count();
        let mark = *text.as_bytes().get(escapes)?;
        matches!(mark, b'"' | b'\'' | b'`').then_some(Self { mark, escapes })
    }

    fn len(self) -> usize {
        self.escapes + 1
    }

    /// Where the quoted text of `text`, which starts after the opening quote, ends. A string cut
    /// off by the end of the line is quoted to there.
    fn content(self, text: &str) -> usize {
        let mut escapes = 0;
        for (at, b) in text.bytes().enumerate() {
            if b == b'\\' {
                escapes += 1;
                continue;
            }
            let closes = if self.escapes == 0 { escapes % 2 == 0 } else { escapes <= self.escapes };
            if b == self.mark && closes {
                return if self.escapes == 0 { at } else { at - escapes };
            }
            escapes = 0;
        }
        text.len()
    }
}

/// The name a separator follows, and whether it is quoted.
fn name_before(text: &str) -> Option<(&str, bool)> {
    let text = text.trim_end_matches([' ', '\t']);
    let mark = *text.as_bytes().last()?;
    if matches!(mark, b'"' | b'\'' | b'`') {
        let inside = text[..text.len() - 1].trim_end_matches('\\');
        let start = inside.bytes().rposition(|b| b == mark)? + 1;
        let name = &inside[start..];
        return (!name.is_empty() && name.len() <= NAME_BYTES_MAX).then_some((name, true));
    }
    let bare = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.');
    let start = text.bytes().rposition(|b| !bare(b)).map_or(0, |at| at + 1);
    let name = &text[start..];
    (!name.is_empty() && name.len() <= NAME_BYTES_MAX).then_some((name, false))
}

/// The secret part of the value at the start of `text`, as offsets into it.
fn value(text: &str, field: Field, quoted_name: bool) -> Option<(usize, usize)> {
    let start = text.len() - text.trim_start_matches([' ', '\t']).len();
    let rest = &text[start..];
    let (from, end) = match Quote::opening(rest) {
        Some(quote) => {
            let from = start + quote.len();
            (from, from + quote.content(&text[from..]))
        }
        // `"password": 1234`; what opens a list or an object names its own fields.
        None if quoted_name => {
            let end = rest.find([',', '}', ']', ' ', '\t', '{', '[']).unwrap_or(rest.len());
            if matches!(&rest[..end], "null" | "true" | "false") {
                return None;
            }
            (start, start + end)
        }
        None => return None,
    };
    let secret = &text[from..end];
    let short = field == Field::Token && secret.chars().count() < TOKEN_CHARS_MIN;
    (!secret.is_empty() && !short).then_some((from, end))
}

/// `line` with the value of each quoted secret field replaced by `mask`.
pub(crate) fn redact(line: &str, mask: &str) -> String {
    let mut out = String::with_capacity(line.len());
    let (mut copied, mut at) = (0, 0);
    while let Some(found) = line[at..].bytes().position(|b| matches!(b, b':' | b'=')) {
        let separator = at + found;
        at = separator + 1;
        // `==` compares and `::` names a path. No name stands right before the second mark of
        // these, or of `!=` and `<=`.
        if line[at..].starts_with(['=', ':']) {
            continue;
        }
        let mut before = &line[copied..separator];
        if line[separator..].starts_with('=') {
            // `name := "value"` assigns too.
            before = before.strip_suffix(':').unwrap_or(before);
        }
        let Some((name, quoted)) = name_before(before) else { continue };
        let field = field(name);
        if field == Field::Ordinary {
            continue;
        }
        if let Some((from, end)) = value(&line[at..], field, quoted) {
            out.push_str(&line[copied..at + from]);
            out.push_str(mask);
            copied = at + end;
            at = copied;
        }
    }
    out.push_str(&line[copied..]);
    out
}

#[cfg(test)]
mod tests {
    use super::redact;

    const MASK: &str = "[redacted]";

    #[test]
    fn a_quoted_secret_field_is_masked_and_the_rest_of_its_line_is_kept() {
        for (line, shown) in [
            (r#"{"access_token": "abc123def456", "user": "ada"}"#, r#"{"access_token": "[redacted]", "user": "ada"}"#),
            (r#""refresh_token":"abc123def456""#, r#""refresh_token":"[redacted]""#),
            (r#"{'password': 'hunter two', 'host': 'db'}"#, r#"{'password': '[redacted]', 'host': 'db'}"#),
            (r#"PASSWORD="p@ss word!""#, r#"PASSWORD="[redacted]""#),
            (r#"export API_TOKEN='abc123def456' HOST="db""#, r#"export API_TOKEN='[redacted]' HOST="db""#),
            (r#"api_key = "hunter2" # local"#, r#"api_key = "[redacted]" # local"#),
            (r#"client_secret: "hunter2""#, r#"client_secret: "[redacted]""#),
            (r#"password := "hunter2""#, r#"password := "[redacted]""#),
            (r#"{"apiKey":"k1","secretAccessKey":"k2","private_key_2":"k3"}"#,
             r#"{"apiKey":"[redacted]","secretAccessKey":"[redacted]","private_key_2":"[redacted]"}"#),
            (r#"{"OPENAI_API_KEY": "k", "HF_KEY": "k"}"#, r#"{"OPENAI_API_KEY": "[redacted]", "HF_KEY": "[redacted]"}"#),
            (r#"{"password": 12345678, "port": 5432}"#, r#"{"password": [redacted], "port": 5432}"#),
            // Escapes: a quote inside the value, a value ending in a backslash, JSON inside a string.
            (r#""password": "a\"b", "n": 1"#, r#""password": "[redacted]", "n": 1"#),
            (r#""password": "a\\", "n": "b""#, r#""password": "[redacted]", "n": "b""#),
            (r#"body={\"id_token\":\"abc123def456\",\"n\":1}"#, r#"body={\"id_token\":\"[redacted]\",\"n\":1}"#),
            // Cut off by the end of the line.
            (r#""access_token": "abc123def"#, r#""access_token": "[redacted]"#),
        ] {
            assert_eq!(redact(line, MASK), shown);
        }
    }

    #[test]
    fn ordinary_quoted_fields_stay_readable() {
        for line in [
            r#"{"max_tokens": 4096, "total_tokens": "812", "tokenizer": "gpt2", "token_count": 3}"#,
            r#"{"token": "the", "logprob": -0.1}"#,
            r#"{"eos_token": "<|endoftext|>", "pad_token": "<|padding|>"}"#,
            r#"{"primary_key": "run_id", "key": "train/loss", "keys": ["a", "b"], "keyboard": "us-intl"}"#,
            r#"sorted(rows, key="score_mean")"#,
            r#"{"password": null, "secret": "", "use_credentials": true}"#,
            r#"if token == "abc123def456": raise"#,
            r#"if "password" == field: ask()"#,
            r#"if password != "hunter2": raise"#,
            r#"std::secret::token::"abc123def456""#,
            r#"{"Secretary": "Ada Lovelace", "monkey": "banana split"}"#,
            r#"{"message": "the password is checked at sign-in"}"#,
            "token: the word after a colon",
            r#""unclosed"#,
            "",
        ] {
            assert_eq!(redact(line, MASK), line);
        }
    }

    #[test]
    fn text_outside_ascii_is_cut_only_at_its_own_edges() {
        assert_eq!(redact("«naïve»: \"é\" 'passwort' \"password\": \"héé\" → ok", MASK),
                   "«naïve»: \"é\" 'passwort' \"password\": \"[redacted]\" → ok");
    }
}
