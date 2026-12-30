//! Engine authority for workspace views and manifest-declared source data.

pub(crate) mod agent_ui;
pub(crate) mod portal;
mod activity;
mod delegation;
mod grants;
pub(crate) mod inline_data;
mod inline_view;
pub(crate) mod native;
mod schema;
pub(crate) mod paired;
mod panel_json;
mod panel_receipt;
pub(crate) mod panel_standing;
pub(crate) mod retained_measurement;
mod source;
mod swift_panel;
pub(crate) mod view;

pub(crate) use delegation::{committed_tool_pins, delegation_node_changed};
pub(crate) use grants::{ViewGrant, authorize_view, grant_view};
pub(crate) use source::index as source_index;
pub(crate) use grants::GrantReceipt;
pub(crate) use source::{LiveSource, SourceReceipt};
pub(crate) use source::FrameReceipt;
pub(crate) use source::watch_liveness; // lane:glyphhealth
pub(crate) use view::ViewReply;
pub(crate) use source::{
    Feed, FrameRequest, HealthRequest, Notice, NoticeDelivery, Registration, SourceEvents,
    SourceFact, SourceLookup, SourceReceiver,
};
pub(crate) use view::{committed_revisions, observe, require_rex_view, snapshot};

use crate::protocol::Command;
use anyhow::Result;
use rusqlite::Connection;
use serde::Serialize;

pub(crate) fn initialize(db: &Connection) -> Result<()> {
    db.execute_batch(source::SCHEMA)?;
    db.execute_batch(view::SCHEMA)?;
    db.execute_batch(agent_ui::SCHEMA)?;
    db.execute_batch(inline_data::SCHEMA)?;
    db.execute_batch(portal::SCHEMA)?;
    db.execute_batch(grants::SCHEMA)?;
    db.execute_batch(activity::SCHEMA)?;
    db.execute_batch(delegation::SCHEMA)?;
    Ok(())
}

pub(crate) fn write(
    db: &mut Connection,
    run: &str,
    command: Command,
    feed: &Feed,
) -> Result<crate::journal_reply::CommandReply> {
    match command {
        Command::SourceViewer(grant) => Ok(crate::journal_reply::CommandReply::from(grant_view(db, run, grant)?)),
        Command::SourceRegister(registration) => source::register(db, run, registration, feed),
        Command::SourceFact(fact) => source::record(db, run, fact, feed),
        Command::SourceFrame(frame) => source::frame(db, run, frame, feed),
        Command::SourceHealth(health) => source::health(db, run, health, feed),
        Command::AgentUiOwner(action) => agent_ui::owner(db, run, action),
        Command::Portal(req) => portal::write(db,run,req),
        Command::UiManage(operation) => {
            Ok(crate::journal_reply::CommandReply::from(view::manage(db, run, &operation)?))
        }
        _ => anyhow::bail!("unexpected_surface_dispatch"),
    }
}

#[derive(Serialize)]
pub(crate) struct SourceSnapshotReply {
    #[serde(flatten)]
    source: source::SourceSnapshot,
    #[serde(skip_serializing_if = "Option::is_none")]
    view: Option<view::SourceView>,
    #[serde(skip_serializing_if = "Option::is_none")]
    render_digest: Option<String>,
    /// Live transport state, attached by the gateway for owner snapshots.
    #[serde(skip_serializing_if = "Option::is_none")]
    live: Option<LiveState>,
    /// The one state the terminal, the Mac app and MCP show, attached with `live`.
    #[serde(flatten)]
    shown: Option<source::Shown>,
}

/// Live state of a source: journal-backed sources are always connected.
#[derive(Serialize)]
#[serde(untagged)]
pub(crate) enum LiveState {
    Journal {
        health: &'static str,
        streams: std::collections::BTreeMap<String, ()>,
    },
    Push(LiveSource),
}

impl SourceSnapshotReply {
    pub(crate) fn attach_live(&mut self, run: &str, feed: &Feed) -> Result<()> {
        let (live, shown) = self.source.live(run, feed)?;
        self.live = Some(live);
        self.shown = Some(shown);
        Ok(())
    }
}

pub(crate) fn source_snapshot(
    db: &Connection,
    run: &str,
    lookup: &SourceLookup,
) -> Result<crate::journal_reply::CommandReply> {
    let source = source::snapshot(db, run, lookup)?;
    let view = lookup
        .view_id
        .as_ref()
        .map(|id| view::source_view(db, run, &lookup.source, id))
        .transpose()?;
    Ok(crate::journal_reply::CommandReply::from(SourceSnapshotReply {
        source,
        view,
        render_digest: None,
        live: None,
        shown: None,
    }))
}

/// This projection is reachable only after authorizing this source and view.
pub(crate) fn scoped_snapshot(
    db: &Connection,
    run: &str,
    lookup: &SourceLookup,
) -> Result<crate::journal_reply::CommandReply> {
    use crate::journal_reply::CommandReply;

    let CommandReply::SourceSnapshot(mut snapshot) = source_snapshot(db, run, lookup)? else {
        anyhow::bail!("source_snapshot_reply_required");
    };
    let plugin = snapshot.source.plugin();
    snapshot.render_digest = crate::pack_activation::active_render_digest(db, run, plugin)?;
    Ok(CommandReply::SourceSnapshot(snapshot))
}

pub(crate) fn is_command(command: &Command) -> bool {
    matches!(
        command,
        Command::SourceRegister(_)
            | Command::SourceViewer(_)
            | Command::SourceEvents(_)
            | Command::SourceFact(_)
            | Command::SourceFrame(_)
            | Command::SourceHealth(_)
            | Command::SourceSnapshot(_)
            | Command::UiManage(_)
            | Command::Portal(_)
            | Command::AgentUiOwner(_)
    )
}
