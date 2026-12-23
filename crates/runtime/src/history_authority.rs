//! A managed build grant follows the committed monitor tool and wake chain.

use crate::turn_actor::JobPhase;
use anyhow::{Result, ensure};
use rusqlite::{Connection, params};
use serde::Serialize;

use crate::domain_refusal::DomainRefusalCode;

#[derive(Serialize)]
pub(crate) struct BuildWakeAuthority {
    authorized: bool,
}

// The authorization query matches typed fact references, discriminators and
// selected producer payload keys on the same run. No caller-supplied payload
// can substitute for the committed wake or originating tool.
pub(crate) fn build_wake(
    db: &Connection,
    run: &str,
    turn: &str,
    revision: &str,
) -> Result<crate::journal_reply::CommandReply> {
    crate::edition::require(Some(run), crate::edition::EditionFeature::BuildGateway)?;
    ensure!(
        crate::journal::identifier(turn) && crate::journal::identifier(revision),
        DomainRefusalCode::InvalidTurnIdentity.required(Some(run), "build_wake_turn_and_revision")
    );
    let authorized = db.query_row(
        "SELECT EXISTS (
           SELECT 1 FROM fact_metadata f
           JOIN events r ON r.run=f.run AND r.seq=f.seq AND r.kind='turn.reserved'
           JOIN jobs j ON j.run=r.run AND j.id=f.turn AND j.phase=?4
           JOIN events wake ON wake.run=r.run AND wake.seq=r.cause
              AND wake.kind='wake.scheduled' AND json_extract(wake.payload,'$.origin')='monitor'
           JOIN events closed ON closed.run=wake.run AND closed.seq=wake.cause
              AND closed.kind='node.closed'
           JOIN events panel ON panel.run=wake.run
              AND panel.seq=json_extract(wake.payload,'$.monitor_seq')
              AND panel.seq<wake.seq AND panel.kind='agent.panel_requested'
              AND json_extract(panel.payload,'$.panel')='monitor'
           JOIN events tool ON tool.run=panel.run AND tool.seq=panel.cause
              AND tool.kind='tool.started'
           JOIN events origin ON origin.run=tool.run AND origin.seq=tool.cause
              AND origin.kind='turn.reserved'
           WHERE f.run=?1 AND f.turn=?2
             AND json_extract(r.payload,'$.role')='core'
             AND json_extract(r.payload,'$.profile')=?3
             AND json_extract(panel.payload,'$.status.wake_on_settled')=1
             AND json_extract(panel.payload,'$.tool_id')=json_extract(tool.payload,'$.tool_id')
             AND json_extract(tool.payload,'$.kind')='agent'
             AND json_extract(tool.payload,'$.target')='synth_agents/set_workflow_status'
             AND json_extract(origin.payload,'$.role')='core'
             AND json_extract(origin.payload,'$.workspace_write')=1
             AND json_extract(origin.payload,'$.profile')=?3
             AND EXISTS(SELECT 1 FROM json_each(panel.payload,'$.status.watch')
                        WHERE value=json_extract(closed.payload,'$.node'))
         )",
        params![run, turn, revision, JobPhase::Running.as_str()],
        |row| row.get::<_, bool>(0),
    )?;
    Ok(crate::journal_reply::CommandReply::from(BuildWakeAuthority { authorized }))
}
