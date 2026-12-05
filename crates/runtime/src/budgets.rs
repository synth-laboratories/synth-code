//! Shared adapter and live-stream budgets, exposed by gateway initialization.
use serde::{Deserialize, Serialize};
use std::sync::LazyLock;

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Budgets {
    pub version: u16,
    pub adapter_line_bytes: usize,
    pub adapter_receipt_bytes: usize,
    pub adapter_stdout_bytes: usize,
    pub provider_line_bytes: usize,
    pub text_bytes: usize,
    pub output_bytes: usize,
    pub activity_bytes: usize,
    pub steer_bytes: u64,
    pub live_frames: usize,
    pub live_retained_bytes: usize,
    pub live_delta_bytes: usize,
    pub inline_text_bytes: usize,
    pub adapter_timeout_seconds: u64,
    pub core_turn_timeout_seconds: u64,
}

impl Budgets {
    /// Core turns run the tool loop and get the longer budget, whatever the
    /// provider; `_provider` stays for callers that still pass it.
    pub fn timeout_seconds(&self, role: &str, _provider: &str) -> u64 {
        if role == "core" {
            self.core_turn_timeout_seconds
        } else {
            self.adapter_timeout_seconds
        }
    }
}
// The persisted index adds a journal cursor and a content reference per file fact.
pub const DIFF_ENTRY_OVERHEAD_BYTES: usize = 160;

pub struct ByteCharge {
    pub accepted: usize,
    pub attempted: usize,
}

/// Compute how much of an incoming charge fits and report attempted usage.
pub fn charge_bytes(used: usize, incoming: usize, limit: usize) -> ByteCharge {
    assert!(used <= limit);
    ByteCharge {
        accepted: incoming.min(limit - used),
        attempted: used.saturating_add(incoming),
    }
}

pub static LIMITS: LazyLock<Budgets> = LazyLock::new(|| {
    // The checked-in document also ships in the Python adapter wheel.
    let Ok(limits) = serde_json::from_str::<Budgets>(include_str!("../schema/budgets.json")) else {
        panic!("invalid embedded engine budgets");
    };
    assert_eq!(limits.version, 2);
    assert!(limits.live_delta_bytes < limits.live_retained_bytes);
    assert!(limits.live_frames > 0);
    assert!(limits.inline_text_bytes < limits.text_bytes);
    assert!(limits.adapter_receipt_bytes <= limits.adapter_line_bytes);
    assert!(limits.adapter_line_bytes < limits.adapter_stdout_bytes);
    limits
});

#[cfg(kani)]
mod proofs;

#[cfg(test)]
mod tests {
    use super::charge_bytes;

    #[test]
    fn byte_charge_fills_only_remaining_capacity_and_saturates_attempted_usage() {
        let exact = charge_bytes(3, 2, 5);
        assert_eq!(exact.accepted, 2);
        assert_eq!(exact.attempted, 5);

        let limited = charge_bytes(3, 3, 5);
        assert_eq!(limited.accepted, 2);
        assert_eq!(limited.attempted, 6);

        let overflow = charge_bytes(3, usize::MAX, 5);
        assert_eq!(overflow.accepted, 2);
        assert_eq!(overflow.attempted, usize::MAX);
    }
}
