//! Which stored MCP cards buy hosted Index work.
//!
//! The person decides each of these cards. Beta's YOLO mode and "approve all" may change files,
//! but the owner has not decided that they may spend money.

use anyhow::{Context, Result};
use serde::Deserialize;
use serde_json::value::RawValue;

use super::{ToolClass, WriteBody};
use super::host::HostRefusal;
use crate::approval_summary::Payer;

/// The bundled server with the hosted Index tools (`python/synth_code/mcp_host/bundled.py`).
/// No registered server can take this id.
pub(super) const INDEX_SERVER: &str = "synth-index";
/// Stops paid work and costs nothing. Its other write tools charge, and so may one added later.
pub(super) const CANCEL_TOOL: &str = "index_cancel";

/// Whether the call in the body of a stored `Action::McpCall` card may charge the person.
pub(crate) fn may_charge(body: &str) -> Result<bool> {
    let body: WriteBody = serde_json::from_str(body).context("mcp_write_body_invalid")?;
    // A result button also creates a card for a free read. A missing payer is never proof of a read.
    let read = body.pinned_class == Some(ToolClass::Read)
        && !body.catalog_digest.trim().is_empty()
        && body.summary["kind"] == "mcp_call"
        && body.summary["server"] == INDEX_SERVER
        && body.summary["tool"] == body.tool.as_str()
        && body.summary.get("payer").is_none()
        && matches!(body.tool.as_str(), "index_prices" | "index_sources" | "index_search_status" | "index_search_result");
    Ok(body.server == INDEX_SERVER && body.tool != CANCEL_TOOL && !read)
}

#[derive(Deserialize)]
struct CheckReply {
    payer: Option<Payer>,
}

/// Who pays for `tool`, from the host's `check` reply. The host answers for each tool that may
/// charge, also when it could not read the organization; a card that names nobody is not shown.
pub(super) fn payer(tool: &str, reply: &RawValue) -> Result<Option<Payer>, HostRefusal> {
    let CheckReply { payer } = serde_json::from_str(reply.get())
        .map_err(|error| HostRefusal::host_failed("check", format!("check_reply_invalid: {error}")))?;
    if payer.is_none() && tool != CANCEL_TOOL {
        return Err(HostRefusal::host_failed("check", format!("check_reply_names_no_payer: {tool}")));
    }
    Ok(payer)
}
