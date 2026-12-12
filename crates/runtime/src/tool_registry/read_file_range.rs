//! The model-facing reply for a ranged `read_file` call.

use serde::Serialize;

use crate::files::{READ_BYTES_MAX, RangeRead};

/// `sha256` and `file_bytes` describe the whole file.
#[derive(Serialize)]
pub(super) struct RangeOutput<'a> {
    path: &'a str,
    sha256: String,
    file_bytes: u64,
    offset: u64,
    content: String,
    next_offset: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    next_limit: Option<u64>,
}

impl<'a> RangeOutput<'a> {
    pub(super) fn new(path: &'a str, read: RangeRead, limit_bytes: usize) -> Self {
        // Offer a larger final page only when it can save at least one call.
        let next_limit = read
            .next_offset
            .and_then(|offset| read.file_bytes.checked_sub(offset))
            .filter(|&remaining| {
                remaining > limit_bytes as u64 && remaining <= READ_BYTES_MAX as u64
            });
        Self {
            path,
            sha256: read.sha256,
            file_bytes: read.file_bytes,
            offset: read.offset,
            content: read.content,
            next_offset: read.next_offset,
            next_limit,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::files::RANGE_LIMIT_MIN;
    use serde_json::json;

    #[test]
    fn only_recommend_a_larger_final_page() -> anyhow::Result<()> {
        let cap = READ_BYTES_MAX as u64;
        let next = "é".len() as u64;
        for (file_bytes, next_offset, expected) in [
            (next + cap, Some(next), Some(cap)),
            (next + cap + 1, Some(next), None),
            (next + RANGE_LIMIT_MIN as u64, Some(next), None),
            (next, None, None),
        ] {
            let read = RangeRead {
                sha256: "revision".into(),
                file_bytes,
                offset: 0,
                content: "é".into(),
                next_offset,
            };
            let output = serde_json::to_value(RangeOutput::new("file.txt", read, RANGE_LIMIT_MIN))?;
            assert_eq!(output["content"], "é");
            assert_eq!(output["file_bytes"], file_bytes);
            assert_eq!(output["next_offset"], json!(next_offset));
            assert_eq!(
                output.get("next_limit").and_then(serde_json::Value::as_u64),
                expected
            );
            assert_eq!(output.get("next_limit").is_some(), expected.is_some());
        }
        Ok(())
    }
}
