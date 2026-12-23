//! The typed provider receipt: the only boundary module for adapter receipts.
//!
//! Persisted receipt bytes are written with sorted keys, so every encoding goes
//! through [`canonical`], never through a struct's declaration order.
use std::collections::BTreeMap;

use anyhow::Result;
use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::value::RawValue;

use crate::{
    adapter_frames::{Message, ProviderPayload},
    roles::DispatchProvider,
};

/// A wire field that distinguishes a missing key from an explicit `null`.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub(crate) enum Wire<T> {
    #[default]
    Absent,
    Null,
    Value(T),
}

impl<T> Wire<T> {
    pub(crate) const fn is_absent(&self) -> bool {
        matches!(self, Self::Absent)
    }

    pub(crate) const fn value(&self) -> Option<&T> {
        match self {
            Self::Value(value) => Some(value),
            Self::Absent | Self::Null => None,
        }
    }

}

impl<T: Serialize> Serialize for Wire<T> {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        match self {
            // Absent fields are skipped by `skip_serializing_if`; never reached on the wire.
            Self::Absent | Self::Null => serializer.serialize_none(),
            Self::Value(value) => serializer.serialize_some(value),
        }
    }
}

impl<'de, T: Deserialize<'de>> Deserialize<'de> for Wire<T> {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        Ok(match Option::<T>::deserialize(deserializer)? {
            Some(value) => Self::Value(value),
            None => Self::Null,
        })
    }
}

/// Provider usage stays opaque: shapes differ by provider and Rust only measures it.
#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(transparent)]
pub(crate) struct ProviderUsage(ProviderPayload);

/// Engine-owned keys a provider receipt must never carry in `extra`.
pub(crate) const RESERVED: &[&str] = &[
    "seq",
    "proposal",
    "proposal_error",
    "partial_text",
    "partial_text_ref",
    "partial_receipt",
    "outcome",
    "reason",
    "fault",
    "id",
    "role",
];

#[derive(Clone, Debug, Deserialize, Serialize)]
pub(crate) struct ProviderReceipt<M = Message> {
    pub(crate) provider: DispatchProvider,
    #[serde(default, skip_serializing_if = "Wire::is_absent")]
    pub(crate) model: Wire<String>,
    #[serde(default, skip_serializing_if = "Wire::is_absent")]
    pub(crate) thread: Wire<String>,
    #[serde(default, skip_serializing_if = "Wire::is_absent")]
    pub(crate) turn: Wire<String>,
    #[serde(default = "Wire::default", skip_serializing_if = "Wire::is_absent")]
    pub(crate) messages: Wire<Vec<M>>,
    #[serde(default, skip_serializing_if = "Wire::is_absent")]
    pub(crate) usage: Wire<ProviderUsage>,
    #[serde(default, skip_serializing_if = "Wire::is_absent")]
    pub(crate) session_reusable: Wire<bool>,
    /// Provider-specific keys, forwarded unchanged. The only flatten; must be a map.
    #[serde(flatten)]
    pub(crate) extra: BTreeMap<String, ProviderPayload>,
}

impl<M> ProviderReceipt<M> {
    pub(crate) fn messages(&self) -> &[M] {
        self.messages.value().map_or(&[], Vec::as_slice)
    }

    /// The first engine-owned key the provider tried to set, if any.
    pub(crate) fn reserved_key(&self) -> Option<&str> {
        self.extra
            .keys()
            .map(String::as_str)
            .find(|key| RESERVED.contains(key))
    }
}

/// Encode with sorted keys at every nesting level: the persisted byte contract.
pub(crate) fn canonical(value: &impl Serialize) -> Result<Box<RawValue>> {
    let sorted = serde_json::to_string(&serde_json::to_value(value)?)?;
    Ok(RawValue::from_string(sorted)?)
}

/// The JSON-escaped length of `text`, quotes included: what compaction measures.
pub(crate) fn encoded_len(text: &str) -> Result<usize> {
    Ok(serde_json::to_string(text)?.len())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn round_trip(wire: &str) -> Result<String> {
        let receipt: ProviderReceipt = serde_json::from_str(wire)?;
        Ok(canonical(&receipt)?.get().to_owned())
    }

    #[test]
    fn wire_keeps_null_distinct_from_a_missing_key() -> Result<()> {
        for wire in [
            r#"{"messages":[],"provider":"codex","thread":"t","turn":"one","usage":null}"#,
            r#"{"messages":[],"provider":"inkling-2-mini","thread":null,"turn":"one"}"#,
            r#"{"charge":{"usd":1.5},"provider":"synth-swarms","state":"done"}"#,
            r#"{"history_verified":false,"kind":"receipt","provider":"codex","usage":{"n":18446744073709551615},"version":2}"#,
        ] {
            assert_eq!(round_trip(wire)?, wire);
        }
        Ok(())
    }

    #[test]
    fn receipt_refuses_unknown_message_keys_and_reports_reserved_keys() -> Result<()> {
        assert!(
            serde_json::from_str::<ProviderReceipt>(
                r#"{"provider":"codex","messages":[{"message_id":"m","index":0,"phase":"final","text":"x","stream_final":true,"extra":1}]}"#
            )
            .is_err()
        );
        assert!(
            serde_json::from_str::<ProviderReceipt>(
                r#"{"provider":"codex","session_reusable":"yes"}"#
            )
            .is_err()
        );
        let receipt: ProviderReceipt =
            serde_json::from_str(r#"{"provider":"codex","seq":4}"#)?;
        assert_eq!(receipt.reserved_key(), Some("seq"));
        // Legacy history: the retired provider stays readable, never dispatchable.
        assert_eq!(receipt.provider, DispatchProvider::Retired);
        Ok(())
    }

    #[test]
    fn encoded_len_counts_escapes() -> Result<()> {
        assert_eq!(encoded_len("a\"b")?, 6);
        assert_eq!(encoded_len("é")?, 4);
        Ok(())
    }
}
