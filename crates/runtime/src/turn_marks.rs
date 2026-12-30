//! What a run has read, and what an unattended turn may then do (SUB-1528).
//!
//! Actor: an agent in a turn that the person did not start. Operation: act outside this device, or leave something that acts
//! later. Resource: what the run has read. Authority: the person's own card.
//!
//! A run is marked when it has read private data, and when it has read text that somebody else could have written. What one
//! agent read reaches the others, so a mark holds for the whole run, for its later turns and for a fork of it. The marks are
//! journal facts: a compaction or a restart loses none. An unattended turn gets at most two of untrusted input, private access
//! and an outside action. The third waits for the person: YOLO and a standing approval do not answer it. A command can read what
//! nobody lists, so a command that acts outside counts as both.
use std::collections::BTreeSet;

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::approval_grants::standing::Reach;
use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::turn_context::docs::DocState;
use crate::turn_steps::StepKey;

const KIND: &str = "run.marked";

pub(crate) const INDEX: &str = "CREATE INDEX IF NOT EXISTS run_marked ON events(run,seq) WHERE kind='run.marked';";

#[derive(Clone, Copy, Debug, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Mark {
    Private,
    Untrusted,
}

#[derive(Deserialize, Serialize)]
struct Marked {
    mark: Mark,
}

/// What the answer of a tool can hold.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Answer {
    /// The runtime's own words about what the agent did.
    Receipt,
    /// Text of the project or of another agent of this run, whose own reads are marked too.
    Text,
    /// Anything.
    Unknown,
}

fn answer(tool: &str, arguments: &str) -> Answer {
    match tool {
        "create_file" | "replace_file" | "schedule_wake" | "cancel_wake" | "notify_user" | "queue_to" | "security_change"
        | "set_workflow_status" | "open_side_agent_panel" | "hide_monitor" | "monitor_create" | "monitor_update"
        | "monitor_delete" | "panel_update" | "open_tools" | "read_guide" => Answer::Receipt,
        "read_file" | "count_bytes" if !crate::tool_registry::names_absolute_path(arguments) => Answer::Text,
        "delegate_subagents" | "read_journal" => Answer::Text,
        _ => Answer::Unknown,
    }
}

pub(crate) fn of(db: &Connection, run: &str) -> Result<BTreeSet<Mark>> {
    let mut statement = db.prepare_cached("SELECT payload FROM events WHERE run=?1 AND kind='run.marked'")?;
    let rows = statement.query_map([run], |row| row.get::<_, String>(0))?.collect::<rusqlite::Result<Vec<_>>>()?;
    rows.iter().map(|row| Ok(serde_json::from_str::<Marked>(row)?.mark)).collect()
}

/// Mark the run for all that the request of `key` holds, before the request leaves. DELIVERED says whether it brings
/// messages that came in during the turn.
pub(crate) fn note(tx: &Transaction<'_>, key: &StepKey<'_>, delivered: bool) -> Result<()> {
    let known = of(tx, key.run)?;
    if known.len() == 2 {
        return Ok(());
    }
    let answers = answers(tx, key.run)?;
    let mut found = BTreeSet::new();
    if delivered || !answers.is_empty() || project_told_it(tx, key.run)? || !began_clean(tx, key.run, key.turn)? {
        found.insert(Mark::Untrusted);
    }
    if answers.contains(&Answer::Unknown)
        || !crate::memory_origin::in_public_project(tx)?
        || crate::session_label::current(tx, key.run)? > crate::project_rules::Label::Public
        || !crate::read_projects::of(tx, key.run)?.is_empty()
    {
        found.insert(Mark::Private);
    }
    append(tx, key.run, Some(key.turn), found.difference(&known))
}

/// The run INTO goes on from the conversation of SOURCE.
pub(crate) fn inherit(tx: &Transaction<'_>, source: &str, into: &str) -> Result<()> {
    let mut marks = of(tx, source)?;
    // A run of an older version has no marks, but its calls are there.
    let answers = answers(tx, source)?;
    if !answers.is_empty() {
        marks.insert(Mark::Untrusted);
    }
    if answers.contains(&Answer::Unknown) {
        marks.insert(Mark::Private);
    }
    append(tx, into, None, marks.difference(&of(tx, into)?))
}

/// Imported prose came from another project. Neither class of unattended action may gain authority.
pub(crate) fn imported(tx: &Transaction<'_>, run: &str) -> Result<()> {
    append(tx, run, None, [Mark::Private, Mark::Untrusted].iter())
}

fn append<'a>(tx: &Transaction<'_>, run: &str, turn: Option<&str>, marks: impl Iterator<Item = &'a Mark>) -> Result<()> {
    for mark in marks {
        let cause = tx.query_row("SELECT COALESCE(MAX(seq),0) FROM events WHERE run=?1", [run], |row| row.get(0))?;
        append_explicit(tx, run, KIND, cause, Marked { mark: *mark }, FactMetadata {
            actor: ActorRef::Engine,
            cause: turn.map_or(CauseRef::System("fork"), CauseRef::Turn),
            subject: SubjectId::Run(run),
            turn,
            kind_version: 1,
        })?;
    }
    Ok(())
}

/// What the run's tools answered so far, without receipts.
fn answers(db: &Connection, run: &str) -> Result<Vec<Answer>> {
    let mut statement =
        db.prepare_cached("SELECT DISTINCT name,arguments FROM turn_step_calls WHERE run=?1 AND output IS NOT NULL")?;
    let rows = statement
        .query_map([run], |row| Ok(answer(&row.get::<_, String>(0)?, &row.get::<_, String>(1)?)))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(rows.into_iter().filter(|answer| *answer != Answer::Receipt).collect())
}

/// Whether a file of the project is part of the run's instructions: whoever wrote the repository wrote it.
fn project_told_it(db: &Connection, run: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_context_docs WHERE run=?1 AND state IN (?2,?3)
             AND (kind='agents_md' OR origin IN ('workspace','project')))",
        params![run, DocState::Used.as_str(), DocState::Truncated.as_str()],
        |row| row.get(0),
    )?)
}

/// Whether TURN began with the person's words, or with a wake that says no more than that it is time.
fn began_clean(db: &Connection, run: &str, turn: &str) -> Result<bool> {
    let began: Option<(String, String)> = db
        .query_row(
            "SELECT e.kind,e.payload FROM turns t JOIN events e ON e.run=t.run AND e.seq=t.cause WHERE t.run=?1 AND t.id=?2",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    #[derive(Deserialize)]
    struct Began {
        sender: Option<serde::de::IgnoredAny>,
        trigger: Option<Trigger>,
    }
    #[derive(Deserialize)]
    #[serde(rename_all = "snake_case")]
    enum Trigger {
        Deadline(serde::de::IgnoredAny),
        Signal { kind: String },
        #[serde(untagged)]
        Other(serde::de::IgnoredAny),
    }
    let Some((kind, payload)) = began else { return Ok(false) };
    let began: Began = serde_json::from_str(&payload)?;
    Ok(match (kind.as_str(), began.trigger) {
        ("input.received", _) => began.sender.is_none(),
        (crate::wakes::WAKE_FIRED, Some(Trigger::Deadline(_))) => true,
        (crate::wakes::WAKE_FIRED, Some(Trigger::Signal { kind })) => {
            matches!(kind.as_str(), "turn.finished" | "panel.stale" | "input.received" | "approval.requested")
        }
        _ => false,
    })
}

/// Whether the person began TURN or wrote into it, and no agent outside the run did. A subagent works in the turn that
/// started it.
fn attended(db: &Connection, run: &str, turn: &str) -> Result<bool> {
    let mut turn = turn.to_owned();
    let mut seen = BTreeSet::new();
    while seen.insert(turn.clone()) {
        if let Some(attended) = db
            .query_row(
                "WITH said AS (
                   SELECT i.payload, a.actor FROM turns t JOIN events i ON i.run=t.run AND i.seq=t.cause
                     JOIN fact_metadata a ON a.run=i.run AND a.seq=i.seq
                     WHERE t.run=?1 AND t.id=?2 AND i.kind='input.received'
                   UNION ALL
                   SELECT i.payload, a.actor FROM fact_metadata m JOIN events s ON s.run=m.run AND s.seq=m.seq
                     JOIN events i ON i.run=s.run AND i.kind='input.received'
                       AND json_extract(i.payload,'$.id')=json_extract(s.payload,'$.id')
                     JOIN fact_metadata a ON a.run=i.run AND a.seq=i.seq
                     WHERE m.run=?1 AND m.turn=?2 AND s.kind='input.steered')
                 SELECT min(json_extract(actor,'$.kind')='owner' AND json_extract(payload,'$.sender') IS NULL) FROM said",
                params![run, turn],
                |row| row.get::<_, Option<bool>>(0),
            )?
        {
            return Ok(attended);
        }
        match crate::delegation::opened_by(db, run, &turn)? {
            Some(opener) => turn = opener,
            None => return Ok(false),
        }
    }
    Ok(false)
}

/// Whether the card EFFECT is the third of the three in a turn that the person does not watch, so only their own answer counts.
pub(crate) fn needs_person(db: &Connection, run: &str, effect: &str) -> Result<bool> {
    let reach = crate::approval_grants::standing::reach(db, run, effect)?;
    if reach == Reach::Here {
        return Ok(false);
    }
    let turn: Option<String> =
        db.query_row("SELECT turn FROM effect_delivery WHERE run=?1 AND id=?2", params![run, effect], |row| row.get(0))?;
    if let Some(turn) = &turn && attended(db, run, turn)? {
        return Ok(false);
    }
    Ok(reach == Reach::Process || of(db, run)?.len() == 2)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_run_is_marked_for_what_it_read_and_a_fork_of_it_too() -> Result<()> {
        let directory = std::env::temp_dir().join(format!("turn-marks-{}", std::process::id()));
        std::fs::create_dir_all(&directory)?;
        let mut db = crate::journal::open(&directory)?;
        for run in ["read", "fork"] {
            crate::journal::apply(&mut db, crate::protocol::Request {
                version: 1, viewer: None, run: run.to_owned(), command: crate::protocol::Command::Start,
            })?;
        }
        db.execute_batch("PRAGMA foreign_keys=OFF")?;
        let tx = db.transaction()?;
        let said = crate::journal::append_test_fact(&tx, "read", "input.received", 1, json!({"id":"said","target":"core","parts":[{"type":"text","text":"Do it."}]}))?;
        tx.execute("INSERT INTO turns VALUES('read','t','core',?1,NULL)", [said])?;
        let key = StepKey { run: "read", turn: "t", step: 0 };
        let call = |ordinal: i64, tool: &str, arguments: &str| {
            tx.execute("INSERT INTO turn_step_calls VALUES('read','t',0,?1,?2,?3,?4,'settled',NULL,'answer')",
                params![ordinal, format!("c{ordinal}"), tool, arguments])
        };
        call(0, "schedule_wake", "{}")?;
        note(&tx, &key, false)?;
        assert_eq!(of(&tx, "read")?, [Mark::Private].into(), "the project's label is not public");
        call(1, "read_file", r#"{"path":"NOTES.md"}"#)?;
        note(&tx, &key, false)?;
        note(&tx, &key, false)?;
        assert_eq!(of(&tx, "read")?, [Mark::Private, Mark::Untrusted].into());
        assert_eq!(tx.query_row("SELECT count(*) FROM events WHERE kind='run.marked'", [], |row| row.get::<_, i64>(0))?, 2);
        inherit(&tx, "read", "fork")?;
        assert_eq!(of(&tx, "fork")?.len(), 2);
        assert_eq!(answer("read_file", r#"{"path":"/etc/hosts"}"#), Answer::Unknown);
        assert_eq!(answer("a_tool_of_tomorrow", "{}"), Answer::Unknown);
        drop(tx);
        drop(db);
        std::fs::remove_dir_all(&directory)?;
        Ok(())
    }
}
