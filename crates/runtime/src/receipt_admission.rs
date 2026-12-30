//! Pure admission checks for a provider receipt's header: who sent it, how
//! big it is, which keys it may carry, and the turn/thread identity its
//! provider owes. Message-stream reconciliation stays in `adapter_stream`,
//! because it needs the live stream state.
use std::fmt;

use crate::{
    fault::FaultCode,
    provider_receipt::{ProviderReceipt, Wire, canonical},
    roles::DispatchProvider,
};

/// What the turn expects of the receipt it is about to admit.
#[derive(Clone, Copy, Debug)]
pub(crate) struct ExpectedReceipt {
    pub(crate) provider: DispatchProvider,
    pub(crate) byte_limit: usize,
}

/// The thread identity a provider owes on its receipt.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ThreadExpectation {
    /// Swarms receipts are lifecycle records: no turn, no thread, no messages.
    LifecycleOnly,
    /// Inkling has no threads; the key must be an explicit `null`.
    ExplicitNull,
}

impl ThreadExpectation {
    /// `None` for the retired provider: its receipts are readable history,
    /// never admissible for a new turn.
    const fn of(provider: DispatchProvider) -> Option<Self> {
        match provider {
            DispatchProvider::Swarms => Some(Self::LifecycleOnly),
            DispatchProvider::Inkling
            | DispatchProvider::ChatGptSubscription
            | DispatchProvider::MorphSubscription
            | DispatchProvider::ReflectionSubscription
            | DispatchProvider::OnDevice => Some(Self::ExplicitNull),
            DispatchProvider::Retired => None,
        }
    }
}

/// Every reason a receipt header is refused. Closed: callers map each variant
/// to exactly one fault code via [`ReceiptRefusal::fault_code`].
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum ReceiptRefusal {
    ProviderMismatch {
        expected: DispatchProvider,
        actual: DispatchProvider,
    },
    /// The receipt could not be encoded to measure its size.
    Unencodable { cause: String },
    TooLarge { bytes: usize, limit: usize },
    ReservedKey { key: String },
    MissingTurn,
    /// A legacy receipt from the retired provider offered for a new turn.
    ProviderRetired,
    UnexpectedInklingThread,
}

impl ReceiptRefusal {
    /// A receipt over its byte budget is a budget fault; every other refusal
    /// is a malformed adapter frame.
    pub(crate) const fn fault_code(&self) -> FaultCode {
        match self {
            Self::TooLarge { .. } => FaultCode::OutputBudgetExceeded,
            Self::ProviderMismatch { .. }
            | Self::Unencodable { .. }
            | Self::ReservedKey { .. }
            | Self::MissingTurn
            | Self::ProviderRetired
            | Self::UnexpectedInklingThread => FaultCode::AdapterProtocol,
        }
    }
}

/// The fault cause text. These strings are the pre-existing causes; keep them
/// byte-identical so persisted faults and any client matching stay stable.
impl fmt::Display for ReceiptRefusal {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ProviderMismatch { .. } => f.write_str("provider_receipt_mismatch"),
            Self::Unencodable { cause } => write!(f, "provider_receipt_unencodable: {cause}"),
            Self::TooLarge { bytes, limit } => {
                write!(f, "adapter_receipt_bytes: limit {limit}, actual {bytes}")
            }
            Self::ReservedKey { key } => write!(f, "provider_receipt_reserved_key: {key}"),
            Self::MissingTurn => f.write_str("missing_provider_turn"),
            Self::ProviderRetired => f.write_str("provider_retired"),
            Self::UnexpectedInklingThread => f.write_str("unexpected_inkling_thread"),
        }
    }
}

impl std::error::Error for ReceiptRefusal {}

/// Admit a receipt header, or name the first check it fails. Checks run in a
/// fixed order: provider, retired provider, size, reserved keys, turn, thread.
pub(crate) fn admit<M: serde::Serialize>(
    receipt: &ProviderReceipt<M>,
    expected: &ExpectedReceipt,
) -> Result<(), ReceiptRefusal> {
    if receipt.provider != expected.provider {
        return Err(ReceiptRefusal::ProviderMismatch {
            expected: expected.provider,
            actual: receipt.provider,
        });
    }
    let Some(thread) = ThreadExpectation::of(receipt.provider) else {
        return Err(ReceiptRefusal::ProviderRetired);
    };
    let bytes = canonical(receipt)
        .map_err(|error| ReceiptRefusal::Unencodable {
            cause: format!("{error:#}"),
        })?
        .get()
        .len();
    if bytes > expected.byte_limit {
        return Err(ReceiptRefusal::TooLarge {
            bytes,
            limit: expected.byte_limit,
        });
    }
    if let Some(key) = receipt.reserved_key() {
        return Err(ReceiptRefusal::ReservedKey {
            key: key.to_owned(),
        });
    }
    if thread == ThreadExpectation::LifecycleOnly {
        return Ok(());
    }
    if !receipt.turn.value().is_some_and(|id| !id.is_empty()) {
        return Err(ReceiptRefusal::MissingTurn);
    }
    match (thread, &receipt.thread) {
        (ThreadExpectation::ExplicitNull, Wire::Null) | (ThreadExpectation::LifecycleOnly, _) => {
            Ok(())
        }
        (ThreadExpectation::ExplicitNull, _) => Err(ReceiptRefusal::UnexpectedInklingThread),
    }
}

#[cfg(test)]
mod tests {
    use anyhow::{Result, ensure};

    use super::*;

    const LIMIT: usize = 4096;

    fn expect(provider: DispatchProvider) -> ExpectedReceipt {
        ExpectedReceipt {
            provider,
            byte_limit: LIMIT,
        }
    }

    fn refusal(wire: &str, provider: DispatchProvider) -> Result<Option<ReceiptRefusal>> {
        let receipt: ProviderReceipt = serde_json::from_str(wire)?;
        Ok(admit(&receipt, &expect(provider)).err())
    }

    #[test]
    fn admits_well_formed_receipts_for_each_provider() -> Result<()> {
        for (wire, provider) in [
            (
                r#"{"provider":"inkling-2-mini","thread":null,"turn":"tu"}"#,
                DispatchProvider::Inkling,
            ),
            (
                r#"{"provider":"synth-swarms","state":"done"}"#,
                DispatchProvider::Swarms,
            ),
        ] {
            ensure!(refusal(wire, provider)?.is_none(), "refused {wire}");
        }
        Ok(())
    }

    #[test]
    fn refuses_a_receipt_from_another_provider() -> Result<()> {
        let got = refusal(
            r#"{"provider":"synth-swarms","state":"done"}"#,
            DispatchProvider::Inkling,
        )?;
        ensure!(
            got == Some(ReceiptRefusal::ProviderMismatch {
                expected: DispatchProvider::Inkling,
                actual: DispatchProvider::Swarms,
            }),
            "{got:?}"
        );
        let refusal = got.ok_or_else(|| anyhow::anyhow!("no refusal"))?;
        ensure!(refusal.to_string() == "provider_receipt_mismatch");
        ensure!(refusal.fault_code() == FaultCode::AdapterProtocol);
        Ok(())
    }

    #[test]
    fn refuses_an_oversized_receipt_as_a_budget_fault() -> Result<()> {
        let wire = format!(
            r#"{{"provider":"inkling-2-mini","thread":null,"turn":"tu","pad":"{}"}}"#,
            "x".repeat(LIMIT)
        );
        let got = refusal(&wire, DispatchProvider::Inkling)?
            .ok_or_else(|| anyhow::anyhow!("oversized receipt admitted"))?;
        let ReceiptRefusal::TooLarge { bytes, limit } = got else {
            anyhow::bail!("wrong refusal {got:?}");
        };
        ensure!(limit == LIMIT && bytes > LIMIT, "{bytes} {limit}");
        ensure!(got.fault_code() == FaultCode::OutputBudgetExceeded);
        ensure!(got.to_string() == format!("adapter_receipt_bytes: limit {LIMIT}, actual {bytes}"));
        Ok(())
    }

    #[test]
    fn refuses_every_reserved_key_including_seq_and_proposal() -> Result<()> {
        for key in crate::provider_receipt::RESERVED {
            let wire =
                format!(r#"{{"provider":"inkling-2-mini","thread":null,"turn":"tu","{key}":1}}"#);
            let got = refusal(&wire, DispatchProvider::Inkling)?;
            ensure!(
                got == Some(ReceiptRefusal::ReservedKey {
                    key: (*key).to_owned()
                }),
                "{key}: {got:?}"
            );
        }
        for key in ["seq", "proposal"] {
            let wire = format!(r#"{{"provider":"synth-swarms","{key}":1}}"#);
            let got = refusal(&wire, DispatchProvider::Swarms)?
                .ok_or_else(|| anyhow::anyhow!("{key} admitted"))?;
            ensure!(got.to_string() == format!("provider_receipt_reserved_key: {key}"));
            ensure!(got.fault_code() == FaultCode::AdapterProtocol);
        }
        Ok(())
    }

    #[test]
    fn refuses_a_missing_or_empty_turn() -> Result<()> {
        for wire in [
            r#"{"provider":"inkling-2-mini","thread":null}"#,
            r#"{"provider":"inkling-2-mini","thread":null,"turn":null}"#,
            r#"{"provider":"inkling-2-mini","thread":null,"turn":""}"#,
        ] {
            let got = refusal(wire, DispatchProvider::Inkling)?;
            ensure!(got == Some(ReceiptRefusal::MissingTurn), "{wire}: {got:?}");
        }
        Ok(())
    }

    #[test]
    fn refuses_a_legacy_retired_receipt_for_a_new_turn() -> Result<()> {
        let wire = r#"{"provider":"codex","thread":"th","turn":"tu","messages":[]}"#;
        let got = refusal(wire, DispatchProvider::Retired)?;
        ensure!(got == Some(ReceiptRefusal::ProviderRetired), "{wire}: {got:?}");
        let refusal = got.ok_or_else(|| anyhow::anyhow!("no refusal"))?;
        ensure!(refusal.to_string() == "provider_retired");
        Ok(())
    }

    #[test]
    fn refuses_an_inkling_receipt_unless_thread_is_explicit_null() -> Result<()> {
        for wire in [
            r#"{"provider":"inkling-2-mini","turn":"tu"}"#,
            r#"{"provider":"inkling-2-mini","turn":"tu","thread":"th"}"#,
        ] {
            let got = refusal(wire, DispatchProvider::Inkling)?;
            ensure!(
                got == Some(ReceiptRefusal::UnexpectedInklingThread),
                "{wire}: {got:?}"
            );
        }
        Ok(())
    }
}
