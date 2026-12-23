//! The owner revoked a plugin's access (qfv43): the grant lives in the plugin host, so the
//! runtime only learned of it when an approved read was refused at admission, and the card
//! kept offering apply. The client now sends `plugin.access.revoked` when it revokes, and the
//! runtime writes one `effect.invalidated {effect, reason:"grant_revoked", package, actor}`
//! for each still-undelivered `plugin_read` of that package (proposed, or approved and not yet
//! claimed), so every card changes state at once. Delivery still refuses at admission, which
//! settles Core's call as before. Idempotent: an effect is invalidated once.

use anyhow::{Result, ensure};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};

use crate::domain_refusal::DomainRefusalCode as Code;
use crate::fault::{CheckValue, FaultIds, Refusal, RefusalCode, Stage};
use crate::journal_reply::CommandReply;
use crate::protocol::Request;

pub(crate) const KIND: &str = "effect.invalidated";
const REASON: &str = "grant_revoked";

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Revoked {
    package: String,
}

#[derive(Serialize)]
struct Receipt {
    invalidated: Vec<String>,
}

pub(crate) fn record(db: &mut Connection, request: &Request, input: &Revoked) -> Result<CommandReply> {
    ensure!(
        request.viewer.is_none(),
        Refusal {
            code: RefusalCode::ViewerAccessDenied, stage: Stage::Request,
            retryable: false, retry_after_ms: None, failed_check: "plugin_access_revoked_owner",
            expected: CheckValue::Flag(true), actual: CheckValue::Flag(false),
            ids: FaultIds::default(),
        }
    );
    let run = request.run.as_str();
    ensure!(
        crate::journal::identifier(&input.package),
        Code::InvalidTarget.required(Some(run), "plugin_access_revoked_package_valid")
    );
    let tx = db.transaction()?;
    // Only a plugin read's body is JSON; another effect's body is the file's own text, so each
    // query below parses a body only after it has seen the action.
    let action = serde_json::to_string(&crate::files::Action::PluginRead)?;
    // Preserve the run's revoked scope even if a plugin read has already settled.
    // A later direct file tool must not silently replace the withdrawn grant.
    tx.execute(
        "INSERT OR IGNORE INTO revoked_plugin_reads(run,package,path)
         SELECT e.run,?2,scope.value FROM effects e JOIN file_actions f USING(run,id)
         JOIN json_each(CASE f.action WHEN ?3 THEN e.body END,'$.binding.read_scope') scope
         WHERE e.run=?1 AND scope.type='text'
           AND CASE f.action WHEN ?3 THEN json_extract(e.body,'$.binding.package') END=?2",
        params![run, input.package, action],
    )?;
    // Discovery can expose the tool before any proposal exists. Use only installed
    // plugin host results in this run, never provider-supplied call arguments.
    tx.execute(
        "INSERT OR IGNORE INTO revoked_plugin_reads(run,package,path)
         SELECT c.run,?2,scope.value FROM turn_step_calls c
         JOIN json_each(c.output,'$.output.tools') tool
         JOIN json_each(tool.value,'$.read_scope') scope
         WHERE c.run=?1 AND c.name=?3 AND c.state=?4
           AND json_extract(c.output,'$.status')=?5
           AND json_extract(tool.value,'$.package')=?2 AND scope.type='text'",
        params![
            run,
            input.package,
            crate::core_plugin::DISCOVER,
            crate::turn_steps::CALL_SETTLED,
            crate::output_status::OutputStatus::Complete.as_str()
        ],
    )?;
    let pending: Vec<String> = {
        let mut statement = tx.prepare(
            "SELECT e.id FROM effects e JOIN file_actions f USING(run,id)
              WHERE e.run=?1 AND e.phase IN (?5,?6)
                AND CASE f.action WHEN ?2 THEN json_extract(e.body,'$.binding.package') END=?3
                AND NOT EXISTS(SELECT 1 FROM events v WHERE v.run=e.run AND v.kind=?4
                               AND json_extract(v.payload,'$.effect')=e.id)
              ORDER BY e.cursor,e.id",
        )?;
        let open = (EffectPhase::Proposed.as_str(), EffectPhase::Approved.as_str());
        let rows = statement.query_map(params![run, action, input.package, KIND, open.0, open.1], |row| row.get(0))?;
        rows.collect::<rusqlite::Result<_>>()?
    };
    let mut wakes = Vec::new();
    for effect in &pending {
        // The record ends in the terminal phase too, so store and journal agree (10B).
        let error = refusal(run);
        crate::effect_delivery::invalidate(&tx, run, effect, REASON, &input.package, &error)?;
        // 10B: nothing may ever apply this read, so Core's waiting call ends now, refused with
        // the admission code, instead of waiting on an apply that can only be refused.
        let verdict = crate::step_wake::StepVerdict::Refused(crate::tool_registry::effect_refusal_code(&error), None);
        wakes.extend(crate::step_wake::settle_step_effect(&tx, run, effect, verdict)?);
    }
    tx.commit()?;
    wakes.into_iter().for_each(crate::step_wake::WakeTurn::wake);
    CommandReply::encoded(&Receipt { invalidated: pending })
}

/// A parked turn can already hold file contents from a separate read. Never send
/// its continuation after the owner withdraws the pending grant, even on replay.
/// Returns the revoked package.
pub(crate) fn turn_revoked(db: &Connection, run: &str, turn: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT json_extract(v.payload,'$.package')
             FROM turn_step_calls c JOIN events v ON v.run=c.run
             WHERE c.run=?1 AND c.turn=?2 AND c.effect_id IS NOT NULL
               AND v.kind=?3 AND json_extract(v.payload,'$.reason')=?4
               AND json_extract(v.payload,'$.effect')=c.effect_id
             ORDER BY v.seq LIMIT 1",
            params![run, turn, KIND, REASON],
            |row| row.get(0),
        )
        .optional()?)
}

/// Compare workspace-relative names and filesystem identities, including absolute aliases.
pub(crate) fn check_read(db: &Connection, run: &str, path: &str) -> Result<()> {
    use std::os::unix::fs::MetadataExt;
    let mut query = db.prepare_cached("SELECT path FROM revoked_plugin_reads WHERE run=?1")?;
    let mut rows = query.query([run])?;
    let Some(first) = rows.next()? else { return Ok(()) };
    let requested = std::path::Path::new(path);
    let metadata = requested.metadata().ok();
    let mut scope: String = first.get(0)?;
    loop {
        let protected = std::path::Path::new(&scope);
        if requested == protected || metadata.as_ref().is_some_and(|file| {
            protected.metadata().is_ok_and(|other| (file.dev(), file.ino()) == (other.dev(), other.ino()))
        }) {
            return Err(refusal(run));
        }
        let Some(row) = rows.next()? else { return Ok(()) };
        scope = row.get(0)?;
    }
}

/// The typed refusal for any delivery of an invalidated read.
pub(crate) fn refusal(run: &str) -> anyhow::Error {
    Code::PluginGrantRevoked.required(Some(run), "effect_not_invalidated").into()
}

/// Whether the owner's revoke invalidated effect `id` (delivery refuses it before any claim).
pub(crate) fn invalidated(db: &Connection, run: &str, id: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind=?2 AND json_extract(payload,'$.effect')=?3)",
        params![run, KIND, id],
        |row| row.get(0),
    )?)
}

#[cfg(test)]
#[path = "plugin_revocation_tests.rs"]
mod tests;
