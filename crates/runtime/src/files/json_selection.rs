use super::{MAX, RANGE_CHUNK_BYTES, RANGE_FILE_MAX};
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, ensure};
use serde::de::{DeserializeSeed, Deserializer, IgnoredAny, SeqAccess, Visitor};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};
use std::cell::Cell;
use std::fmt;
use std::io::{self, BufReader, Read};

/// Serde can look one byte past a value to find its end.
const CAPTURE_READ_MAX: usize = MAX + 1;

pub(crate) struct JsonRead {
    pub(crate) sha256: String,
    pub(crate) file_bytes: u64,
    pub(crate) content: Box<RawValue>,
}

struct FileScan<R> {
    source: R,
    bytes: u64,
    hash: Sha256,
}

impl<R: Read> Read for FileScan<R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let count = self.source.read(buffer)?;
        self.bytes += count as u64;
        if self.bytes > RANGE_FILE_MAX as u64 {
            return Err(io::Error::other("JSON input exceeded the file size limit"));
        }
        self.hash.update(&buffer[..count]);
        Ok(count)
    }
}

struct CaptureLimit<'a, R> {
    source: R,
    remaining: &'a Cell<Option<usize>>,
    overflow: bool,
}

impl<R: Read> Read for CaptureLimit<'_, R> {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let Some(remaining) = self.remaining.get() else {
            return self.source.read(buffer);
        };
        if remaining == 0 {
            self.overflow = true;
            return Err(io::Error::other("JSON item exceeded the size limit"));
        }
        let maximum = remaining.min(buffer.len());
        let count = self.source.read(&mut buffer[..maximum])?;
        self.remaining.set(Some(remaining - count));
        Ok(count)
    }
}

struct BoundedItem<'a>(&'a Cell<Option<usize>>);

impl<'de> DeserializeSeed<'de> for BoundedItem<'_> {
    type Value = Box<RawValue>;

    fn deserialize<D: Deserializer<'de>>(self, input: D) -> Result<Self::Value, D::Error> {
        // The array parser consumes the separator and leading whitespace before entering the seed.
        self.0.set(Some(CAPTURE_READ_MAX));
        let value = serde::Deserialize::deserialize(input);
        self.0.set(None);
        value
    }
}

struct ArrayEntry<'a> {
    index: u64,
    remaining: &'a Cell<Option<usize>>,
}

impl<'de> Visitor<'de> for ArrayEntry<'_> {
    type Value = Option<Box<RawValue>>;

    fn expecting(&self, output: &mut fmt::Formatter<'_>) -> fmt::Result {
        output.write_str("a top-level JSON array")
    }

    fn visit_seq<A: SeqAccess<'de>>(self, mut array: A) -> Result<Self::Value, A::Error> {
        for _ in 0..self.index {
            if array.next_element::<IgnoredAny>()?.is_none() {
                return Ok(None);
            }
        }
        let value = array.next_element_seed(BoundedItem(self.remaining))?;
        // Read and hash the rest of the array. Only the selected item is retained.
        while array.next_element::<IgnoredAny>()?.is_some() {}
        Ok(value)
    }
}

pub(super) fn read(source: impl Read, index: u64) -> Result<JsonRead> {
    let mut scan = FileScan {
        source,
        bytes: 0,
        hash: Sha256::new(),
    };
    let remaining = Cell::new(None);
    let (result, overflow) = {
        let mut input = CaptureLimit {
            source: BufReader::with_capacity(RANGE_CHUNK_BYTES, &mut scan),
            remaining: &remaining,
            overflow: false,
        };
        let mut parser = serde_json::Deserializer::from_reader(&mut input);
        let result = parser
            .deserialize_seq(ArrayEntry {
                index,
                remaining: &remaining,
            })
            .and_then(|value| {
                parser.end()?;
                Ok(value)
            });
        (result, input.overflow)
    };
    ensure!(
        scan.bytes <= RANGE_FILE_MAX as u64,
        DomainRefusalCode::FileGrew.limit(
            None,
            "file_bytes_lte",
            RANGE_FILE_MAX as u64,
            scan.bytes
        )
    );
    ensure!(
        !overflow,
        DomainRefusalCode::JsonItemTooLarge.limit(
            None,
            "json_item_bytes_lte",
            MAX as u64,
            MAX as u64 + 1
        )
    );
    let value = match result {
        Ok(value) => value,
        Err(error) if error.is_io() => return Err(error.into()),
        Err(error) => {
            return Err(anyhow::Error::new(error).context(
                DomainRefusalCode::JsonArrayRequired.required(None, "valid_top_level_json_array"),
            ));
        }
    };
    let content = value.ok_or_else(|| {
        DomainRefusalCode::JsonIndexOutOfRange.required(None, "json_index_exists")
    })?;
    ensure!(
        content.get().len() <= MAX,
        DomainRefusalCode::JsonItemTooLarge.limit(
            None,
            "json_item_bytes_lte",
            MAX as u64,
            content.get().len() as u64,
        )
    );
    Ok(JsonRead {
        sha256: format!("{:x}", scan.hash.finalize()),
        file_bytes: scan.bytes,
        content,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::fault::{Refusal, RefusalCode};

    #[test]
    fn selects_an_entry_without_buffering_its_larger_neighbors() -> Result<()> {
        let large_string = "a".repeat(RANGE_CHUNK_BYTES * 3);
        let input =
            format!(r#"["{large_string}",{{"tick":6737,"phase":"relay"}},"{large_string}"]"#);
        let result = read(input.as_bytes(), 1)?;
        assert_eq!(result.content.get(), r#"{"tick":6737,"phase":"relay"}"#);
        assert_eq!(result.file_bytes, input.len() as u64);
        assert_eq!(
            result.sha256,
            format!("{:x}", Sha256::digest(input.as_bytes()))
        );
        Ok(())
    }

    #[test]
    fn caps_the_selected_item_and_ignores_leading_whitespace() -> Result<()> {
        let exact = "b".repeat(MAX - 2);
        let whitespace = " ".repeat(MAX * 2);
        let input = format!(r#"[{whitespace}"{exact}"]"#);
        assert_eq!(read(input.as_bytes(), 0)?.content.get().len(), MAX);

        let too_large = "c".repeat(MAX * 4);
        let input = format!(r#"["{too_large}"]"#);
        assert_refusal(input.as_bytes(), 0, DomainRefusalCode::JsonItemTooLarge);
        Ok(())
    }

    #[test]
    fn refuses_invalid_arrays_and_missing_indexes() {
        assert_refusal(br#"{"tick":1}"#, 0, DomainRefusalCode::JsonArrayRequired);
        assert_refusal(b"[null,]", 0, DomainRefusalCode::JsonArrayRequired);
        assert_refusal(b"[null] []", 0, DomainRefusalCode::JsonArrayRequired);
        assert_refusal(b"[]", 0, DomainRefusalCode::JsonIndexOutOfRange);
        assert_refusal(b"[null]", u64::MAX, DomainRefusalCode::JsonIndexOutOfRange);
    }

    fn assert_refusal(input: &[u8], index: u64, expected: DomainRefusalCode) {
        let Err(error) = read(input, index) else {
            panic!("expected {}", expected.label());
        };
        let code = error.downcast_ref::<Refusal>().map(|refusal| &refusal.code);
        assert_eq!(code, Some(&RefusalCode::Domain(expected)));
    }
}
