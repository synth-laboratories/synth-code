//! A Manager request queued to Core reaches Core exactly once, even when Core is idle.
//!
//! Side agents may only queue to Core, and a queued message used to start no Core turn: in run
//! `code-qfn32` the Manager's failure request (`agent.message`, mode `queue`) sat in Core's
//! inbox for good. Now [`fire`] queues one Core wake (key [`KEY`]) beside the inbox row, in the
//! delivery transaction; a still-queued one is superseded, so several Manager requests before
//! Core's next turn start one turn. When an open Core turn's next `step.requested` drains the
//! last pending Manager request, that request transaction supersedes the wake ([`retire_seen`]),
//! so the open turn reads it and no second turn starts. Otherwise the wake's turn reads the
//! inbox at `turn.reserved`. The wake follows the ordinary claim rules (busy Core, approval
//! hold, provider pause keep it queued).
//!
//! Only the Manager's queue does this. Advisor and Visualizer advice (`messaging::advice` and
//! their `queue_to`) still waits in the inbox for Core's next step or turn: advice is not a
//! reason to spend a Core turn.

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};

use crate::effect_refusal::EffectRefusal;
use super::{SupersedeTarget, Trigger, emit_inner};

/// The only sender whose queued request starts a Core turn.
pub(crate) const MANAGER: &str = "manager";

const CORE: &str = "core";

/// The wake key on `wake.fired` and in `/trace`.
pub(crate) const KEY: &str = "message:manager";

/// What a limited turn may still call. Each stays inside the project, only writes a note or a card,
/// or runs a command that [`limits_reach`] confines. Anything else, a new tool too, is refused.
const WITHIN_REACH: [&str; 19] = [
    "read_file",
    "count_bytes",
    "create_file",
    "replace_file",
    "command_run",
    "command_result",
    "script_launch",
    "script_result",
    "queue_to",
    "notify_user",
    "read_journal",
    "set_workflow_status",
    "open_side_agent_panel",
    "hide_monitor",
    "monitor_list",
    "memory_read",
    "research_record_query",
    "read_guide",
    "open_tools",
];

/// Owner, 2026-12-24: a Core turn that a Manager message started reaches only the project until
/// the owner sends a message into it. Its read-only commands are confined to the project, earlier
/// approvals do not apply to its cards, and tools that could read or act outside it are refused.
///
/// The turn that begins because a job of a limited turn failed goes on with that work, so it is
/// limited too. A limited turn starts no subagent and no monitor, so neither begins one for it.
pub(crate) fn limits_reach(db: &Connection, run: &str, turn: &str) -> Result<bool> {
    let mut turn = turn.to_owned();
    loop {
        let Some((key, trigger)) = started_by_wake(db, run, &turn)? else { return Ok(false) };
        if owner_spoke(db, run, &turn)? {
            return Ok(false);
        }
        if key == KEY {
            return Ok(true);
        }
        let launched_by = match trigger.filter(|_| key == super::core_job_failure::KEY) {
            Some(failure) => crate::job_launch_custody::launched_by(db, run, failure)?,
            None => None,
        };
        // A job ends after the turn that launched it began, so this walks back and ends.
        match launched_by {
            Some(earlier) if earlier != turn => turn = earlier,
            _ => return Ok(false),
        }
    }
}

/// The key of the wake that started Core's `turn`, and the fact that fired it; `None` for a turn
/// that no wake started. A second try after a provider pause has the wake of the first.
fn started_by_wake(db: &Connection, run: &str, turn: &str) -> Result<Option<(String, Option<i64>)>> {
    Ok(db
        .query_row(
            "SELECT json_extract(w.payload,'$.key'), json_extract(w.payload,'$.trigger.signal.seq')
             FROM fact_metadata m JOIN events r ON r.run=m.run AND r.seq=m.seq
             JOIN events w ON w.run=r.run AND w.seq=r.cause
             WHERE m.run=?1 AND m.turn=?2 AND r.kind='turn.reserved' AND json_extract(r.payload,'$.id')=?2
               AND json_extract(r.payload,'$.role')=?3 AND w.kind=?4 AND json_extract(w.payload,'$.role')=?3
             ORDER BY r.seq DESC LIMIT 1",
            params![run, turn, CORE, super::WAKE_FIRED],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?)
}

/// Whether `turn` has read a message that the owner sent into it. The steer alone does not say who
/// wrote it: the message it delivered does, and names a `sender` when an agent outside the run did.
fn owner_spoke(db: &Connection, run: &str, turn: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(
           SELECT 1 FROM fact_metadata m JOIN events s ON s.run=m.run AND s.seq=m.seq
           WHERE m.run=?1 AND m.turn=?2 AND s.kind='input.steered' AND (
             EXISTS(SELECT 1 FROM fact_metadata a JOIN events i ON i.run=a.run AND i.seq=a.seq
                    WHERE a.run=?1 AND a.turn=?2 AND i.kind='input.received'
                      AND json_extract(i.payload,'$.id')=json_extract(s.payload,'$.id')
                      AND json_extract(a.actor,'$.kind')='owner' AND json_extract(i.payload,'$.sender') IS NULL)
             OR EXISTS(SELECT 1 FROM input_queue q JOIN events i ON i.run=q.run AND i.seq=q.message_seq
                       JOIN fact_metadata a ON a.run=i.run AND a.seq=i.seq
                       WHERE q.run=?1 AND q.id=json_extract(s.payload,'$.id') AND i.kind='input.received'
                         AND json_extract(a.actor,'$.kind')='owner' AND json_extract(i.payload,'$.sender') IS NULL)))",
        params![run, turn],
        |row| row.get(0),
    )?)
}

/// The refusal a call of a limited turn gets, else `None`. A file read takes a project path only.
pub(crate) fn out_of_reach(name: &str, arguments: &str) -> Option<EffectRefusal> {
    let read = crate::tool_registry::is_side_read_tool(name);
    let cause = if !WITHIN_REACH.contains(&name) {
        format!("A Manager message started this turn, so {name} waits until the owner sends a message.")
    } else if read && crate::tool_registry::names_absolute_path(arguments) {
        "A Manager message started this turn, so only the project can be read. Give a path relative to it.".to_owned()
    } else {
        return None;
    };
    Some(refusal(cause))
}

fn refusal(cause: String) -> EffectRefusal {
    EffectRefusal { code: "manager_turn_reach".to_owned(), stage: "tool_dispatch".to_owned(), cause }
}

/// The refusal of a read-only command that would start in the folder outside the project that the
/// owner gave their own turns.
pub(crate) fn command_starts_outside(cwd: &str) -> EffectRefusal {
    refusal(format!(
        "A Manager message started this turn, so a command that only reads starts in the project. {cwd} is outside it. \
         Give a cwd relative to the project, or wait until the owner sends a message."
    ))
}

/// Wake Core for the Manager's `agent.message` at `msg_seq`, already in Core's inbox.
pub(crate) fn fire(tx: &Transaction<'_>, run: &str, msg_seq: i64) -> Result<()> {
    let trigger = Trigger::Signal { kind: "agent.message".to_owned(), seq: msg_seq };
    if !super::policy::reaction_depth_allows(tx, run, &trigger)? {
        super::policy::skip_reaction_depth_once(tx, run, CORE, KEY, &trigger, 0)?;
        return Ok(());
    }
    crate::input_queue::supersede_queued_wakes(tx, run, CORE, KEY)?;
    emit_inner(
        tx,
        run.to_owned(),
        CORE.to_owned(),
        KEY.to_owned(),
        trigger,
        0,
        SupersedeTarget::WakeKey,
        None,
    )?;
    Ok(())
}

/// Whether Core's turns have read every request that the Manager queued.
pub(crate) fn all_read(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT count(*)>0 AND count(*)=count(i.consumed) FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
         WHERE i.run=?1 AND i.recipient=?2 AND e.kind='agent.message' AND json_extract(e.payload,'$.from')=?3",
        params![run, CORE, MANAGER],
        |row| row.get(0),
    )?)
}

/// In a Core step's request transaction, after its inbox drain is consumed by `requested_seq`:
/// when that step delivered a Manager request and none is still pending, supersede the queued
/// Manager wake.
pub(crate) fn retire_seen(tx: &Transaction<'_>, run: &str, recipient: &str, requested_seq: i64) -> Result<()> {
    if recipient != CORE {
        return Ok(());
    }
    let manager_rows = "FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
        WHERE i.run=?1 AND i.recipient=?2 AND e.kind='agent.message' AND json_extract(e.payload,'$.from')=?3";
    let (delivered, pending): (bool, bool) = tx.query_row(
        &format!(
            "SELECT EXISTS(SELECT 1 {manager_rows} AND i.consumed=?4),
                    EXISTS(SELECT 1 {manager_rows} AND i.consumed IS NULL)"
        ),
        params![run, CORE, MANAGER, requested_seq],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    if delivered && !pending {
        crate::input_queue::supersede_queued_wakes(tx, run, CORE, KEY)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Tools that read outside the project, start something that does, or decide for the owner.
    #[test]
    fn a_limited_turn_starts_no_monitor_no_subagent_and_no_outside_tool() {
        for name in [
            "monitor_create", "monitor_update", "monitor_delete", "delegate_subagents", "mcp_search", "mcp_describe",
            "mcp_call", "mcp_run", "plugin_discover", "plugin_read", "enable_pack", "hillclimb_launch", "glyph_mount",
            "hillclimb_results", "temper_automation", "ui", "ui_manage", "portal", "a_tool_of_tomorrow",
        ] {
            let refusal = out_of_reach(name, "{}").unwrap_or_else(|| panic!("{name} is in reach"));
            assert!(refusal.cause.contains(name) && refusal.cause.contains("until the owner sends a message"));
        }
        assert!(out_of_reach("read_file", r#"{"path":"notes/a.md"}"#).is_none());
        assert!(out_of_reach("read_file", r#"{"path":"/notes/a.md"}"#).is_some());
    }
}
