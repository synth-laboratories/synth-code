//! The recent conversation an owner or woken role turn carries inline (SYN-6436).
//!
//! Turns are not threaded: each provider request starts from the turn's own context.
//! An owner request therefore carries the role's last exchanges, so a follow-up reads
//! as one; a wake (settled delegates, a monitor, a message) carries them so the woken
//! turn knows which owner request it is continuing instead of searching the workspace.
//! Turns a compaction recap already covers are left to the recap.
use anyhow::{Context, Result};
use rusqlite::{Transaction, params};
use serde::Deserialize;

use crate::adapter_frames::MessagePhase;
use crate::delegation::bounded;

/// Exchanges carried: enough to reach the turn that delegated or scheduled the wake.
const EXCHANGES: u32 = 4;

/// What started an earlier turn of the role.
enum Prompt {
    /// The owner's queued request, rendered within the node-result bound.
    Owner(String),
    /// A wake with a stated goal.
    Wake(String),
    /// Any other cause; the event kind names it.
    Event(String),
}

/// How an earlier turn of the role ended.
enum Reply {
    /// The turn's final message text.
    Final(String),
    /// The turn finished without final text (refused, failed or tool-only).
    Silent,
    /// The turn has no saved result yet.
    Unfinished,
}

struct Exchange {
    prompt: Prompt,
    reply: Reply,
}

/// The role's most recent exchanges before the current cause, oldest first.
pub(crate) struct Conversation(Vec<Exchange>);

/// The fields of a cause payload that name a wake's goal.
#[derive(Deserialize)]
struct CauseGoal {
    #[serde(default)]
    goal: Option<String>,
}

/// The fields of a saved turn result this module reads.
#[derive(Deserialize)]
struct SavedResult {
    #[serde(default)]
    messages: Vec<SavedMessage>,
}

#[derive(Deserialize)]
struct SavedMessage {
    phase: MessagePhase,
    text: String,
}

/// The last `EXCHANGES` turns of `role` caused before `before`, oldest first, after the
/// role's latest compaction boundary (the recap carries the turns at or before it).
pub(crate) fn recent(tx: &Transaction<'_>, run: &str, role: &str, before: i64) -> Result<Conversation> {
    let rows = tx
        .prepare(
            "SELECT t.id,t.result,e.kind,e.payload FROM turns t
             JOIN events e ON e.run=t.run AND e.seq=t.cause
             WHERE t.run=? AND t.role=? AND t.cause<?
               AND t.rowid>(SELECT COALESCE(MAX(c.turn_rowid),0) FROM role_compactions c
                            WHERE c.run=t.run AND c.role=t.role)
             ORDER BY t.cause DESC LIMIT ?",
        )?
        .query_map(params![run, role, before, EXCHANGES], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut exchanges = Vec::with_capacity(rows.len());
    for (turn, result, kind, payload) in rows.into_iter().rev() {
        let prompt = match crate::input_queue::admitted_text(tx, run, &turn)? {
            Some(text) => Prompt::Owner(text),
            None => match serde_json::from_str::<CauseGoal>(&payload)
                .with_context(|| format!("read conversation cause of turn {turn}"))?
                .goal
                .filter(|goal| !goal.is_empty())
            {
                Some(goal) => Prompt::Wake(goal),
                None => Prompt::Event(kind),
            },
        };
        let reply = match result {
            None => Reply::Unfinished,
            Some(raw) => {
                let saved: SavedResult = serde_json::from_str(&raw)
                    .with_context(|| format!("read conversation result of turn {turn}"))?;
                let text: Vec<String> = saved
                    .messages
                    .into_iter()
                    .filter(|message| message.phase == MessagePhase::Final)
                    .map(|message| message.text)
                    .collect();
                if text.is_empty() { Reply::Silent } else { Reply::Final(text.join("\n")) }
            }
        };
        exchanges.push(Exchange { prompt, reply });
    }
    Ok(Conversation(exchanges))
}

impl Conversation {
    /// The exchanges as plain lines under a heading; nothing when the role has none.
    pub(crate) fn render(&self) -> Option<String> {
        if self.0.is_empty() {
            return None;
        }
        let mut text = String::from("Conversation so far (oldest first, inline):\n");
        for exchange in &self.0 {
            match &exchange.prompt {
                Prompt::Owner(request) => text.push_str(&format!("Owner: {}\n", bounded(request))),
                Prompt::Wake(goal) => text.push_str(&format!("Wake: {}\n", bounded(goal))),
                Prompt::Event(kind) => text.push_str(&format!("Event: {kind}\n")),
            }
            match &exchange.reply {
                Reply::Final(reply) => text.push_str(&format!("You: {}\n", bounded(reply))),
                Reply::Silent => text.push_str("You: (no reply text)\n"),
                Reply::Unfinished => text.push_str("You: (turn not finished)\n"),
            }
        }
        Some(text)
    }
}
