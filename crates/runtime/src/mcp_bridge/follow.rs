//! What the owner asks for on the card of a tool's result: another tool of the same server.
//!
//! It is a proposal like any other call that leaves this device. Nothing is sent before the owner approves the exact
//! arguments, and the answer goes to the owner's card, never to a model.

use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value, value::to_raw_value};

use super::paid_index::{CANCEL_TOOL, INDEX_SERVER};
use super::results::{CallKey, step_of};
use super::{ToolClass, WriteBody, hex, preview, read_pin};
use crate::{
    approval_summary::{self, ApprovalSummary, Payer},
    domain_refusal::DomainRefusalCode,
    effect_delivery::{ProposalOrigin, ProposalReceipt},
    files::Action,
    journal::ProposalInput,
    turn_steps::StepKey,
};

/// The effects of the owner's calls begin with this, so the results find them.
pub(super) const FOLLOW_PREFIX: &str = "mcp-follow-";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Follow {
    at: CallKey,
    tool: String,
    arguments: Map<String, Value>,
}

pub(crate) fn propose(tx: &Transaction, run: &str, follow: Follow) -> Result<ProposalReceipt> {
    let unknown = |check| DomainRefusalCode::InvalidTargetOrEffect.required(Some(run), check);
    crate::edition::require(Some(run), crate::edition::EditionFeature::Mcp)?;
    let Follow { at, tool, arguments } = follow;
    let arguments = to_raw_value(&arguments)?;
    let step = step_of(tx, run, &at)?.ok_or_else(|| unknown("follow_names_a_connected_tool_call"))?;
    let (request, workspace, original_payer): (String, String, Option<String>) = tx.query_row(
        "SELECT h.request,h.workspace,json_extract(e.body,'$.summary.payer')
         FROM mcp_host_calls h
         LEFT JOIN turn_step_calls c USING(run,turn,step,call_id)
         LEFT JOIN effects e ON e.run=h.run AND e.id=c.effect_id
         WHERE h.run=?1 AND h.turn=?2 AND h.call_id=?3 AND h.op='call'",
        params![run, at.turn, at.call],
        |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
    )?;
    let request: super::Intent = serde_json::from_str(&request)?;
    // The server and its catalog are the ones of that call, so a card reaches no other server.
    let pin = request
        .server()
        .map(|server| read_pin(tx, run, &at.turn, server))
        .transpose()?
        .flatten()
        .ok_or_else(|| unknown("follow_tool_in_the_pinned_catalog"))?;
    let class = pin.class(&tool).ok_or_else(|| unknown("follow_tool_in_the_pinned_catalog"))?;
    // The same request again is the same proposal until it has ended without an answer: a paid answer is there already.
    // A read may say something new each time.
    let asked = hex(serde_json::to_string(&(step, &tool, arguments.get()))?.as_bytes());
    let stem = format!("{FOLLOW_PREFIX}{}", &asked[..32]);
    let ended = [EffectPhase::Denied, EffectPhase::Deferred, EffectPhase::Superseded, EffectPhase::Refused, EffectPhase::InDoubt];
    let reads = class == ToolClass::Read;
    let mut attempt = 0;
    let effect = loop {
        let effect = format!("{stem}-{attempt}");
        let phase: Option<String> = crate::effect_delivery::phase(tx, run, &effect)?;
        let again = phase.as_deref().is_some_and(|phase| {
            ended.iter().any(|end| end.as_str() == phase) || reads && phase == EffectPhase::Succeeded.as_str()
        });
        if !again {
            break effect;
        }
        attempt += 1;
    };
    // Never take a payer from the client. Delivery rechecks the account named by the original call.
    let payer = if pin.server == INDEX_SERVER && !reads && tool != CANCEL_TOOL {
        Some(match original_payer {
            Some(encoded) => serde_json::from_str::<Payer>(&encoded)?,
            None => Payer::Unknown { cause: "original_call_payer_unknown".to_owned() },
        })
    } else {
        None
    };
    let summary = ApprovalSummary::McpCall {
        server: pin.server.clone(), tool: tool.clone(), arguments: preview(arguments.get()), payer,
    };
    let body = WriteBody {
        pinned_class: Some(class),
        server: pin.server,
        identity: pin.identity,
        tool,
        arguments,
        summary: approval_summary::to_value(&summary)?,
        catalog_digest: pin.digest,
        // The owner asks, with the grants that Core has in this project.
        role: "core".to_owned(),
        workspace: workspace.into(),
        // The account that the search's own turn began with pays, also for what the owner opens later.
        turn: Some(StepKey { run, turn: &at.turn, step: 0 }.identity(tx)?),
    };
    crate::effect_delivery::propose(tx, run, ProposalInput {
        cause: step,
        origin: ProposalOrigin::Follow,
        action: Action::McpCall,
        before: None,
        name: format!("{effect}.json"),
        effect,
        content: serde_json::to_string_pretty(&body)?,
    })
}
