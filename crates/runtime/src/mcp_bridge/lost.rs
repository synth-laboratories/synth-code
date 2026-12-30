//! A connected tool that a restart cut off. The host ran outside the journal, so nothing says how far
//! it got: the call is settled as in doubt, once, and is never sent again by itself.
use anyhow::Result;
use rusqlite::Transaction;

use super::host::{HostRefusal, McpRefusalCode};
use super::{Intent, ToolClass, awaiting_host, read_pin, refusal_output, request_of, run_refusal_output, settle};
use crate::turn_steps::{StepKey, close_step, last_step, unsettled_calls};

/// Settle the call that was at the host when the runtime ended. The host runs the calls of a step one
/// after another, so only the first that still waits can have been sent; the others go on.
pub(crate) fn settle_interrupted(tx: &Transaction, run: &str, turn: &str) -> Result<()> {
    let Some((step, _)) = last_step(tx, run, turn)? else { return Ok(()) };
    let key = StepKey { run, turn, step };
    let Some(call_id) = awaiting_host(tx, &key)?.into_iter().next() else { return Ok(()) };
    let intent = request_of(tx, &key, call_id.clone())?.intent;
    if !may_have_run(tx, &key, &intent)? {
        return Ok(());
    }
    let refusal = HostRefusal {
        code: McpRefusalCode::McpCallInDoubt,
        stage: "restart".to_owned(),
        cause: "Synth Code restarted during this call: it may have run, and was not sent again".to_owned(),
        retryable: false,
    };
    let output = if matches!(intent, Intent::Run { .. }) { run_refusal_output(&refusal) } else { refusal_output(&refusal) };
    settle(tx, &key, &call_id, &output, intent.server(), intent.tool(), intent.op(), &[])?;
    if unsettled_calls(tx, run, turn, step)? == 0 {
        close_step(tx, &key)?;
    }
    Ok(())
}

/// The catalog is pinned before a tool is sent. A search and a description read the catalog alone, and a
/// write waits for its card, which the effect queue delivers once.
fn may_have_run(tx: &Transaction, key: &StepKey<'_>, intent: &Intent) -> Result<bool> {
    Ok(match intent {
        Intent::Call { server, tool, .. } => {
            read_pin(tx, key.run, key.turn, server)?.is_some_and(|pin| pin.class(tool) == Some(ToolClass::Read))
        }
        Intent::Run { server, .. } => read_pin(tx, key.run, key.turn, server)?.is_some(),
        Intent::Search { .. } | Intent::Describe { .. } | Intent::PluginDiscover { .. } | Intent::PluginRead { .. } => false,
    })
}
