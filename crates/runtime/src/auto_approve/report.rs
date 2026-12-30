//! `auto_approve.report`: what the reviewer let run since the person last opened a window, why, and what waits. It covers
//! every session of the project.
use anyhow::{Context, Result};
use engine_core::lifecycle::EffectPhase;
use rusqlite::{Connection, params};
use serde::Serialize;
use serde_json::value::RawValue;

use super::setting::{Place, Window};
use super::{Answer, Decision, Reviewed};
use crate::approval_grants::holder::{self, Asker};

/// An action, and how far it is now.
#[derive(Debug, Serialize)]
struct Entry {
    run: String,
    effect: String,
    at: String,
    asked_by: Asker,
    action: Box<RawValue>,
    path: String,
    /// Of a command: its card's text.
    command: Option<Box<RawValue>>,
    phase: String,
}

#[derive(Debug, Serialize)]
struct Review {
    #[serde(flatten)]
    entry: Entry,
    #[serde(flatten)]
    answer: Answer,
    decided: Decision,
    /// The reviewer stopped for this turn here.
    stops: bool,
}

#[derive(Debug, Serialize)]
pub(crate) struct Report {
    window: Option<Window>,
    open: bool,
    /// Every action that the reviewer looked at in the window, oldest first.
    reviewed: Vec<Review>,
    /// What an approval that the person gave let through in the window.
    standing: Vec<Entry>,
    /// Every action that waits for the person now.
    waiting: Vec<Entry>,
    /// How many of the person's approvals decide later actions now.
    approvals: usize,
}

const ENTRY: &str = "e.run,e.id,t.at,f.action,e.name,CASE WHEN f.action='\"command_run\"' THEN json_extract(e.body,'$.command') END,e.phase";
const EFFECTS: &str = "FROM effects e JOIN file_actions f USING(run,id) JOIN effect_delivery d USING(run,id)";

type Stored = (String, String, String, String, String, Option<String>, String);

fn stored(row: &rusqlite::Row<'_>) -> rusqlite::Result<Stored> {
    Ok((row.get(0)?, row.get(1)?, row.get(2)?, row.get(3)?, row.get(4)?, row.get(5)?, row.get(6)?))
}

fn entry(db: &Connection, (run, effect, at, action, path, command, phase): Stored) -> Result<Entry> {
    Ok(Entry {
        asked_by: holder::of(db, &run, &effect)?,
        action: RawValue::from_string(action).context("invalid_stored_action")?,
        command: command.map(RawValue::from_string).transpose().context("command_run card body")?,
        run,
        effect,
        at,
        path,
        phase,
    })
}

fn window(db: &Connection, place: &Place) -> Result<Option<Window>> {
    if let Some(window) = place.setting().and_then(|setting| setting.window) {
        return Ok(Some(window));
    }
    let last: Option<String> = db.query_row(
        "SELECT (SELECT json_extract(v.payload,'$.window') FROM events v WHERE v.kind='auto_approve.reviewed'
                 AND json_extract(v.payload,'$.window') IS NOT NULL ORDER BY json_extract(v.payload,'$.window.since') DESC LIMIT 1)",
        [],
        |row| row.get(0),
    )?;
    last.map(|last| serde_json::from_str(&last).context("auto_approve_window")).transpose()
}

pub(crate) fn read(db: &Connection) -> Result<Report> {
    of(db, &Place::here()?)
}

pub(super) fn of(db: &Connection, place: &Place) -> Result<Report> {
    let window = window(db, place)?;
    let since = window.as_ref().map(|window| window.since.as_str());
    let reviewed = db
        .prepare(&format!(
            "SELECT {ENTRY},v.payload {EFFECTS} JOIN events v ON v.run=e.run AND v.kind='auto_approve.reviewed'
               AND json_extract(v.payload,'$.effect')=e.id AND json_extract(v.payload,'$.digest')=e.digest
             JOIN event_time t ON t.run=v.run AND t.seq=v.seq
             WHERE json_extract(v.payload,'$.window.since')=?1 ORDER BY t.at,v.seq"
        ))?
        .query_map([since], |row| Ok((stored(row)?, row.get::<_, String>(7)?)))?
        .map(|row| {
            let (row, payload) = row?;
            let Reviewed { answer, decided, stops, .. } = serde_json::from_str(&payload).context("auto_approve_reviewed")?;
            Ok(Review { entry: entry(db, row)?, answer, decided, stops })
        })
        .collect::<Result<_>>()?;
    let standing = entries(
        db,
        "JOIN events v ON v.run=e.run AND v.kind='effect.approved' AND json_extract(v.payload,'$.effect')=e.id
         JOIN event_time t ON t.run=v.run AND t.seq=v.seq
         WHERE json_extract(v.payload,'$.actor')=?1 AND julianday(t.at)>=julianday(?2) ORDER BY t.at,v.seq",
        params![crate::approval_grants::GRANT_ACTOR, since],
    )?;
    let waiting = entries(
        db,
        "JOIN event_time t ON t.run=e.run AND t.seq=d.origin_seq WHERE e.phase IN (?1,?2) ORDER BY t.at,d.origin_seq",
        params![EffectPhase::Proposed.as_str(), EffectPhase::Approved.as_str()],
    )?;
    // The window of a mode that the person switched off is still named here, and is not open.
    let open = place.setting().and_then(|setting| setting.window).map(|window| window.open(db)).transpose()? == Some(true);
    Ok(Report { open, window, reviewed, standing, waiting, approvals: crate::approval_grants::in_force()? })
}

fn entries(db: &Connection, rest: &str, values: impl rusqlite::Params) -> Result<Vec<Entry>> {
    db.prepare(&format!("SELECT {ENTRY} {EFFECTS} {rest}"))?
        .query_map(values, stored)?
        .map(|row| entry(db, row?))
        .collect()
}
