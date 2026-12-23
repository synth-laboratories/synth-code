//! The recent conversation an owner or woken role turn carries inline (SYN-6436).
//!
//! Turns are not threaded: each provider request starts from the turn's own context.
//! An owner request therefore carries the role's last exchanges, so a follow-up reads
//! as one; a wake (settled delegates, a monitor, a message) carries them so the woken
//! turn knows which owner request it is continuing instead of searching the workspace.
//! Turns a compaction recap already covers are left to the recap.
//!
//! Only an input the owner submitted (`input.received`) renders as `Owner:`; an engine
//! input (a fired monitor wake, queued as `woken-<seq>`) renders as `Wake:`. When none of
//! the carried exchanges is an owner request, the role's latest owner request before them
//! is carried too: after a few wakes it would otherwise fall out of the window, and the
//! woken turn would finish the run without the request's last asks (dspy-live-1209c: five
//! monitor wakes after the prompt, and the final turn never saw "save the optimized
//! program into this workspace").
use anyhow::{Context, Result};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::Deserialize;

use crate::adapter_frames::MessagePhase;
use crate::blobs::BlobRef;
use crate::budgets::LIMITS;
use crate::delegation::bounded;
use crate::turn_facts::StoredText;

pub(crate) mod forked;
pub(crate) mod shared;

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
    turn: String,
    cause: i64,
    prompt: Prompt,
    reply: Reply,
}

/// The role's most recent exchanges before the current cause, oldest first, and the
/// latest owner request before them when none of them is one.
#[derive(Default)]
pub(crate) struct Conversation {
    anchor: Option<String>,
    exchanges: Vec<Exchange>,
}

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
    #[serde(flatten)]
    text: StoredText,
}

/// How `turn` ended, from its saved result.
fn reply(tx: &Transaction<'_>, run: &str, turn: &str, result: Option<&str>) -> Result<Reply> {
    let Some(raw) = result else { return Ok(Reply::Unfinished) };
    let saved: SavedResult =
        serde_json::from_str(raw).with_context(|| format!("read conversation result of turn {turn}"))?;
    let mut texts = Vec::new();
    for message in saved.messages.into_iter().filter(|message| message.phase == MessagePhase::Final) {
        texts.push(match message.text {
            StoredText::Inline(text) => text,
            StoredText::Stored(BlobRef { sha256, bytes }) => {
                crate::blobs::text(tx, run, &sha256, bytes as u64, LIMITS.text_bytes as u64)
                    .with_context(|| format!("read conversation text of turn {turn}"))?
            }
        });
    }
    Ok(if texts.is_empty() { Reply::Silent } else { Reply::Final(texts.join("\n")) })
}

/// The text of `role`'s latest owner-submitted turn caused before `before`, after the turn `covered`.
fn latest_owner_request(
    tx: &Transaction<'_>, run: &str, role: &str, before: i64, covered: i64,
) -> Result<Option<String>> {
    let turn: Option<String> = tx
        .query_row(
            "SELECT t.id FROM turns t
             JOIN input_queue q ON q.run=t.run AND q.message_seq=t.cause AND q.target=t.role
             JOIN events e ON e.run=q.run AND e.seq=q.message_seq AND e.kind='input.received'
             WHERE t.run=? AND t.role=? AND t.cause<? AND t.rowid>?
             ORDER BY t.cause DESC LIMIT 1",
            params![run, role, before, covered],
            |row| row.get(0),
        )
        .optional()?;
    match turn {
        Some(turn) => crate::input_queue::admitted_text(tx, run, &turn),
        None => Ok(None),
    }
}

/// The last `EXCHANGES` turns of `role` caused before `before`, oldest first, after the
/// role's latest compaction boundary (the recap carries the turns at or before it).
pub(crate) fn recent(tx: &Transaction<'_>, run: &str, role: &str, before: i64) -> Result<Conversation> {
    after(tx, run, role, before, crate::compaction::covered_through(tx, run, role)?)
}

/// As [`recent`], but after the turn whose rowid is `covered`: a reader without the role's recap passes 0.
/// A fork goes on from the exchanges it carries while it has too few of its own.
fn after(tx: &Transaction<'_>, run: &str, role: &str, before: i64, covered: i64) -> Result<Conversation> {
    let mut exchanges = own(tx, run, role, before, covered, i64::from(EXCHANGES))?;
    let oldest_own = exchanges.first().map(|exchange| exchange.cause);
    if role == crate::side_digest::CORE_ROLE && covered == 0 && exchanges.len() < EXCHANGES as usize {
        exchanges.splice(0..0, forked::exchanges(tx, run, EXCHANGES as usize - exchanges.len())?);
    }
    let anchor = match exchanges.first() {
        Some(oldest) if !exchanges.iter().any(|exchange| matches!(exchange.prompt, Prompt::Owner(_))) => {
            let asked = match oldest_own {
                Some(oldest) => latest_owner_request(tx, run, role, oldest, covered)?,
                None => None,
            };
            match asked {
                None if role == crate::side_digest::CORE_ROLE && covered == 0 => {
                    forked::latest_owner_request(tx, run, oldest.cause)?
                }
                asked => asked,
            }
        }
        _ => None,
    };
    Ok(Conversation { anchor, exchanges })
}

/// The last `limit` exchanges of `role` in this run itself, oldest first; -1 is all of them.
/// A request that waited out a provider pause is one exchange: its last turn.
fn own(
    tx: &Transaction<'_>, run: &str, role: &str, before: i64, covered: i64, limit: i64,
) -> Result<Vec<Exchange>> {
    let rows = tx
        .prepare(&format!(
            "SELECT t.id,t.result,e.kind,e.payload,t.cause FROM turns t
             JOIN events e ON e.run=t.run AND e.seq=t.cause
             WHERE t.run=?1 AND t.role=?2 AND t.cause<?3 AND t.rowid>?4 AND t.rowid NOT IN ({replaced})
             ORDER BY t.cause DESC LIMIT ?5",
            replaced = crate::input_queue::pause::replaced_turns_sql()
        ))?
        .query_map(params![run, role, before, covered, limit], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, Option<String>>(1)?,
                row.get::<_, String>(2)?,
                row.get::<_, String>(3)?,
                row.get::<_, i64>(4)?,
            ))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut exchanges = Vec::with_capacity(rows.len());
    for (turn, result, kind, payload, cause) in rows.into_iter().rev() {
        let prompt = match crate::input_queue::admitted_text(tx, run, &turn)? {
            Some(text) if crate::input_queue::owner_submitted(tx, run, cause)? => Prompt::Owner(text),
            Some(text) => Prompt::Wake(text),
            None => match serde_json::from_str::<CauseGoal>(&payload)
                .with_context(|| format!("read conversation cause of turn {turn}"))?
                .goal
                .filter(|goal| !goal.is_empty())
            {
                Some(goal) => Prompt::Wake(goal),
                None => Prompt::Event(kind),
            },
        };
        let reply = reply(tx, run, &turn, result.as_deref())?;
        exchanges.push(Exchange { turn, cause, prompt, reply });
    }
    Ok(exchanges)
}

impl Conversation {
    /// The exchanges as plain lines under a heading; nothing when the role has none.
    pub(crate) fn render(&self) -> Option<String> {
        if self.exchanges.is_empty() {
            return None;
        }
        let mut text = String::from("Conversation so far (oldest first, inline):\n");
        if let Some(request) = &self.anchor {
            text.push_str(&format!("Owner request these turns continue: {}\n", bounded(request)));
        }
        for exchange in &self.exchanges {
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
