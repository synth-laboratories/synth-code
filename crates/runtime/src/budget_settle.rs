//! A budget carve refused while sibling calls hold the grant (SYN-6436 budget402).
//!
//! Shoal carves each call's maximum cost from the grant's hold before it sends the call.
//! With several calls in flight on one credential, the last few carves of a small budget
//! are refused (`402 shoal_budget_limit_exceeded`) where a sequential call would pass
//! once the others settled. The transport then waits for a sibling to settle and re-sends
//! once per settle, within `PROVIDER_BUDGET_SETTLE_WAIT_SECONDS`. The wait is a typed fact
//! on the receipt ([`BudgetSettleWait`]) or on the final refusal.

use std::fmt;

use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::fault::{FaultCode, ProviderFault};

/// Shoal's typed code for a carve the grant's hold cannot cover (Core `carve_hold`).
const SHOAL_BUDGET_LIMIT_EXCEEDED: &str = "shoal_budget_limit_exceeded";
const PAYMENT_REQUIRED: u16 = 402;

/// The adapter's report of Shoal refusing the call's budget carve: `quota` from HTTP 402
/// with Shoal's base code as the cause (`provider_fault.py` `_http_fault`). Nothing ran.
pub(crate) fn budget_carve_refused(fault: &ProviderFault) -> bool {
    fault.code == FaultCode::Quota
        && fault.upstream_status == Some(PAYMENT_REQUIRED)
        && fault.cause == SHOAL_BUDGET_LIMIT_EXCEEDED
}

/// The fact's kind. Closed.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) enum BudgetWaitKind {
    #[serde(rename = "budget.wait_for_settle")]
    WaitForSettle,
}

/// A step's wait for sibling settles after a refused budget carve.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct BudgetSettleWait {
    pub(crate) kind: BudgetWaitKind,
    /// Refused carves the step met (each one ended an attempt that sent nothing billable).
    pub(crate) refusals: u32,
    /// Re-sends, one per sibling settle.
    pub(crate) resends: u32,
    pub(crate) waited_ms: u64,
}

impl BudgetSettleWait {
    pub(crate) const fn new() -> Self {
        Self { kind: BudgetWaitKind::WaitForSettle, refusals: 0, resends: 0, waited_ms: 0 }
    }
}

/// Why a refused carve stayed final after the step had waited. Closed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum SettleEnd {
    /// No sibling call was left in flight to free hold.
    NoSiblings,
    /// The bounded wait ran out before the carve passed.
    WaitExpired,
}

impl fmt::Display for SettleEnd {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::NoSiblings => "no_siblings_in_flight",
            Self::WaitExpired => "settle_wait_expired",
        })
    }
}

/// The step frame for budget re-send `resend` (from 1): the frame plus `budget_resend`, from
/// which the adapter derives a fresh Idempotency-Key, `<step key>:budget-resend-<n>`
/// (`shoal.py` `budget_resend_key`). Shoal replays a stored funding refusal for a key it has
/// seen, so re-sending under the step's own key would only replay the 402. The count is the
/// only input, so a replayed step derives the same keys. Safe because a funding refusal executed
/// nothing, and a lost answer (`step_transport` `answer_lost`) ran no tool.
pub(crate) fn with_budget_resend(request: &RawValue, resend: u32) -> Result<Box<RawValue>, String> {
    let mut frame: std::collections::BTreeMap<String, Box<RawValue>> =
        serde_json::from_str(request.get()).map_err(|error| format!("step_request_frame: {error}"))?;
    let count = RawValue::from_string(resend.to_string()).map_err(|error| format!("budget_resend: {error}"))?;
    frame.insert("budget_resend".to_owned(), count);
    serde_json::value::to_raw_value(&frame).map_err(|error| format!("step_request_frame: {error}"))
}
