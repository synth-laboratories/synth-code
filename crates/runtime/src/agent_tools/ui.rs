//! Terminal-panel agent tools (SYN-6425 uitools): `set_workflow_status`, `hide_monitor` and
//! `open_side_agent_panel`.
//!
//! Each journals one `agent.panel_requested` fact, the kind the TUI already renders:
//! - `panel: "monitor"` with a `status` object pins the monitor above the input
//!   (`terminal_journal.py`, `history.rs` latest-monitor index);
//! - `panel: "monitor"` with `status: null` clears it;
//! - `panel: "side_agent"` opens the side-agent panel (`terminal_surfaces.py`).
//!
//! The payload keeps the pre-retirement shape `{tool_id, panel, status}`; `tool_id` is the call's
//! effect key. Every call is grant-checked by the registry before it reaches a handler here, and
//! journals at most once per call key through [`super::once`].
//!
//! `ui_manage` has no handler: its only consumer is the owner terminal's gateway command
//! (`surface::view::ui_manage_in_tx`, which acts with `Grant::Owner`), and an agent's own
//! presentation goes through the terminal-gated `ui` tool (`surface::agent_ui`). An agent-facing
//! `ui_manage` would either duplicate `ui` or borrow the owner's grant, so it stays unadvertised.

use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::once;
use crate::{
    agent_tools_legacy::MonitorState,
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused},
};

/// The panel a request names; closed, matching `history.rs`'s `Panel`.
#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Panel {
    Monitor,
    SideAgent,
}

/// The pinned monitor's content, as the TUI's `draw_workflow` reads it.
#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct WorkflowStatus {
    text: String,
    state: MonitorState,
    watch: Vec<String>,
    wake_on_settled: bool,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SetWorkflowStatusArgs {
    /// `None` clears the monitor, like `hide_monitor`. Required: a missing key is refused, not
    /// read as a clear.
    #[serde(deserialize_with = "present")]
    status: Option<WorkflowStatus>,
}

/// Deserialize an `Option` whose key must be present (`null` allowed).
fn present<'de, D: serde::Deserializer<'de>>(deserializer: D) -> Result<Option<WorkflowStatus>, D::Error> {
    Option::deserialize(deserializer)
}

/// Arguments of the tools that take none; any field is refused.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct NoArgs {}

#[derive(Serialize)]
struct PanelOutput {
    /// The journal sequence of the `agent.panel_requested` fact.
    panel_requested: i64,
}

/// `set_workflow_status(status)`: pin, update or (with `null`) clear the monitor.
pub(crate) fn set_workflow_status(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    args: SetWorkflowStatusArgs,
) -> Result<ToolDispatch> {
    // No Temper path schedules the settle wake `history_authority` expects (it needs a
    // `tool.started` cause); accepting the flag would promise a wake that never fires.
    if args.status.as_ref().is_some_and(|status| status.wake_on_settled) {
        return Ok(refused(ToolRefusalCode::MonitorWakeUnavailable));
    }
    request(tx, step, call, Panel::Monitor, args.status.as_ref())
}

/// `hide_monitor()`: clear the pinned monitor.
pub(crate) fn hide_monitor(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>, _: NoArgs) -> Result<ToolDispatch> {
    request(tx, step, call, Panel::Monitor, None)
}

/// `open_side_agent_panel()`: ask attached terminals to open the side-agent panel.
pub(crate) fn open_side_agent_panel(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    _: NoArgs,
) -> Result<ToolDispatch> {
    request(tx, step, call, Panel::SideAgent, None)
}

fn request(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    panel: Panel,
    status: Option<&WorkflowStatus>,
) -> Result<ToolDispatch> {
    once(tx, step, call, |key| {
        let panel_requested = append_explicit(
            tx,
            step.run,
            "agent.panel_requested",
            step.cause,
            json!({"tool_id":key,"panel":panel,"status":status}),
            FactMetadata {
                actor: ActorRef::Agent(step.actor),
                cause: CauseRef::Turn(step.turn),
                subject: SubjectId::Node(step.actor),
                turn: Some(step.turn),
                kind_version: 1,
            },
        )?;
        complete(&PanelOutput { panel_requested })
    })
}

#[cfg(test)]
mod tests;
