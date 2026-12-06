//! Engine authority for workspace views and manifest-declared source data.

pub(crate) mod agent_ui;
mod activity;
mod delegation;
mod grants;
pub(crate) mod native;
mod schema;
mod source;
mod view;

pub(crate) use delegation::{committed_tool_pins, delegation_node_changed};
pub(crate) use grants::{ViewGrant, authorize_view, grant_view};
pub(crate) use source::index as source_index;
pub(crate) use grants::GrantReceipt;
pub(crate) use source::{LiveSource, SourceReceipt, Transport as SourceTransport};
pub(crate) use source::FrameReceipt;
pub(crate) use view::ViewReply;
pub(crate) use source::{
    Feed, FrameRequest, HealthRequest, Notice, NoticeDelivery, Registration, SourceEvents,
    SourceFact, SourceLookup, SourceReceiver,
};
pub(crate) use view::{committed_revision, observe, require_rex_view, snapshot};

use crate::protocol::Command;
use anyhow::Result;
use rusqlite::Connection;
use serde::Serialize;

pub(crate) fn initialize(db: &Connection) -> Result<()> {
    db.execute_batch(source::SCHEMA)?;
    db.execute_batch(view::SCHEMA)?;
    db.execute_batch(agent_ui::SCHEMA)?;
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
        Command::SourceRegister(registration) => source::register(db, run, registration),
        Command::SourceFact(fact) => source::record(db, run, fact, feed),
        Command::SourceFrame(frame) => source::frame(db, run, frame, feed),
        Command::SourceHealth(health) => source::health(db, run, health, feed),
        Command::AgentUiOwner(action) => agent_ui::owner(db, run, action),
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
    pub(crate) live: Option<LiveState>,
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
    pub(crate) fn transport(&self) -> SourceTransport {
        self.source.transport()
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
    }))
}

/// This projection is reachable only after authorizing this source and view.
pub(crate) fn scoped_snapshot(
    db: &Connection,
    run: &str,
    lookup: &SourceLookup,
) -> Result<crate::journal_reply::CommandReply> {
    use crate::journal_reply::CommandReply;
    use rusqlite::OptionalExtension;

    let CommandReply::SourceSnapshot(mut snapshot) = source_snapshot(db, run, lookup)? else {
        anyhow::bail!("source_snapshot_reply_required");
    };
    let plugin = snapshot.source.plugin();
    let target = format!("synth-plugin-{plugin}.json");
    // Mirror the owner CLI's latest successfully delivered pack-setting proposal.
    // Apply enabled/digest checks after selecting the latest, so disable wins.
    let digest: Option<Option<String>> = db.query_row(
        "SELECT CASE WHEN json_extract(e.body,'$.pack')=?3
                     AND json_type(e.body,'$.enabled')='true'
                     AND json_type(e.body,'$.digest')='text'
                     THEN json_extract(e.body,'$.digest') END
         FROM effects e
         WHERE e.run=?1 AND e.name=?2 AND e.phase='succeeded' AND e.id GLOB 'pack-setting-*'
           AND EXISTS (SELECT 1 FROM events p JOIN fact_metadata m USING(run,seq)
                       WHERE p.run=e.run AND p.kind='effect.proposed'
                         AND json_extract(p.payload,'$.effect')=e.id
                         AND json_extract(p.payload,'$.target')=e.name
                         AND json_extract(m.actor,'$.kind')='owner')
         ORDER BY e.cursor DESC LIMIT 1",
        rusqlite::params![run, target, plugin], |row| row.get(0),
    ).optional()?;
    snapshot.render_digest = digest.flatten().filter(|s| s.len() == 64
        && s.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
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
            | Command::AgentUiOwner(_)
    )
}
