//! What the connected tools of a run answered, for the cards that the owner sees in the conversation.
//!
//! Read from the journal alone: a session that opens again, or a runtime that starts again, shows the same and asks no
//! server. A result is the server's own `structuredContent`; one from before a server sent any keeps its text.

use anyhow::Result;
use engine_core::lifecycle::EffectPhase;
use engine_core::limits::{MCP_CARD_RESULT_BYTES_MAX, MCP_CARD_TEXT_BYTES_MAX, MCP_CARDS_MAX};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use super::Intent;
use super::follow::FOLLOW_PREFIX;
use crate::turn_steps::CallState;

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum State {
    /// The owner has not answered its approval card.
    NeedsYou,
    Running,
    Answered,
    Declined,
    /// Nothing was sent, or the server refused.
    Refused,
    /// It was sent, and nobody knows how it ended.
    InDoubt,
    /// The turn ended before the call did.
    Stopped,
}

#[derive(Debug, Serialize)]
struct Answer {
    is_error: bool,
    /// What the server gave as data; `None` when it gave text alone or more than the journal keeps.
    structured: Option<Box<RawValue>>,
    text: String,
    /// The text or the data is not all of it.
    cut: bool,
}

/// The call of a step in the conversation.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CallKey {
    pub(crate) turn: String,
    pub(crate) call: String,
}

#[derive(Debug, Serialize)]
struct Call {
    /// The call that a model made, or the one whose card the owner used to ask for this.
    at: CallKey,
    /// The owner asked for it on the card of `at`.
    owner: bool,
    /// Where the step stands in the journal.
    seq: Option<i64>,
    server: String,
    tool: String,
    /// `None` when they are longer than a card reads.
    arguments: Option<Box<RawValue>>,
    effect: Option<String>,
    state: State,
    /// The stable code of a refusal.
    code: Option<String>,
    began: Option<String>,
    ended: Option<String>,
    answer: Option<Answer>,
}

#[derive(Debug, Serialize)]
pub(crate) struct Results {
    run: String,
    /// In the order they were made.
    calls: Vec<Call>,
    /// How many older calls this reply leaves out.
    omitted: usize,
    /// Legacy card readers require the original three fields.
    #[serde(skip_serializing_if = "Option::is_none")]
    next_before: Option<String>,
}

/// The host's reply to `call`, as the journal keeps it.
#[derive(Default, Deserialize)]
struct HostReply {
    #[serde(default)]
    is_error: bool,
    #[serde(default)]
    content: Vec<Block>,
    #[serde(default)]
    structured: Option<Box<RawValue>>,
    #[serde(default)]
    truncated: bool,
}

#[derive(Deserialize)]
struct Block {
    #[serde(default)]
    text: Option<String>,
}

/// `ToolOutput` as it is stored.
#[derive(Deserialize)]
struct Stored {
    status: String,
    #[serde(default)]
    output: Option<Box<RawValue>>,
    #[serde(default)]
    code: Option<String>,
}

/// One row before its result is read. Both kinds of call have the same columns.
struct Row {
    at: CallKey,
    owner: bool,
    request: String,
    settled: bool,
    went_on: bool,
    effect: Option<String>,
    phase: Option<String>,
    output: Option<String>,
    failure: Option<String>,
    turn_ended: bool,
    seq: Option<i64>,
    began: Option<String>,
    ended: Option<String>,
}

// A step can enqueue several calls at the same cause. The ordinal preserves their
// order and the primary key breaks ties. Owner proposals have their own event.
type Cursor = (i64, i64, String, i64, String);
type Ordered = (Cursor, Row);

pub(crate) fn read(db: &Connection, run: &str, before: Option<&str>, limit: Option<usize>) -> Result<Results> {
    let paged = before.is_some() || limit.is_some();
    let limit = limit.unwrap_or(MCP_CARDS_MAX);
    anyhow::ensure!((1..=MCP_CARDS_MAX).contains(&limit), "invalid MCP result limit");
    let bound: Cursor = match before {
        Some(token) => {
            let (scope, cursor): (String, Cursor) = serde_json::from_str(token)?;
            anyhow::ensure!(scope == run, "MCP cursor belongs to another run");
            cursor
        }
        None => (i64::MAX, i64::MAX, String::new(), 0, String::new()),
    };
    let mut total = 0;
    let mut rows = asked_by_models(db, run, &bound, limit, &mut total)?;
    rows.extend(asked_by_owner(db, run, &bound, limit, &mut total)?);
    rows.sort_by(|a, b| b.0.cmp(&a.0));
    rows.truncate(limit);
    let omitted = total - rows.len();
    let next_before = if paged && omitted > 0 {
        let (key, _) = rows.last().ok_or_else(|| anyhow::anyhow!("missing MCP page boundary"))?;
        Some(serde_json::to_string(&(run, key))?)
    } else {
        None
    };
    let mut calls = Vec::with_capacity(rows.len());
    let mut room = MCP_CARD_RESULT_BYTES_MAX;
    for (_, row) in rows {
        calls.extend(shown(row, &mut room)?);
    }
    calls.reverse();
    Ok(Results { run: run.to_owned(), calls, omitted, next_before })
}

pub(super) const ASKED_BY_MODELS_SQL: &str =
    "WITH page AS (
         SELECT h.turn,h.call_id,h.request,h.cause,c.ordinal,c.state,c.effect_id,c.output,h.step,
                count(*) OVER () AS available
         FROM mcp_host_calls h JOIN turn_step_calls c USING(run,turn,step,call_id)
         WHERE h.run=?1 AND h.op='call' AND (h.cause,c.ordinal,h.turn,h.step,h.call_id)<(?2,?3,?4,?5,?6)
         ORDER BY h.cause DESC,c.ordinal DESC,h.turn DESC,h.step DESC,h.call_id DESC LIMIT ?7
     ),
     m AS MATERIALIZED (
         SELECT p.turn,p.call_id,p.request,p.cause,p.ordinal,p.state,p.effect_id,p.output,p.step,p.available,
                (SELECT min(v.seq) FROM fact_metadata f JOIN events v USING(run,seq)
                 WHERE f.run=?1 AND f.turn=p.turn AND v.kind='tool.started'
                   AND json_extract(v.payload,'$.tool_id')=p.call_id) AS seq,
                (SELECT max(v.seq) FROM fact_metadata f JOIN events v USING(run,seq)
                 WHERE f.run=?1 AND f.turn=p.turn AND v.kind='tool.settled'
                   AND json_extract(v.payload,'$.call_id')=p.call_id) AS settled
         FROM page p
     )
     SELECT m.seq,m.turn,m.call_id,m.request,m.state,m.effect_id,e.phase,m.output,t.result IS NOT NULL,
            (SELECT at FROM event_time WHERE run=?1 AND seq=m.seq),
            (SELECT at FROM event_time WHERE run=?1 AND seq=m.settled),
            m.cause,a.output,coalesce(d.failure,json_extract(d.refusal,'$.code')),m.ordinal,m.step,m.available
     FROM m
     LEFT JOIN turns t ON t.run=?1 AND t.id=m.turn
     LEFT JOIN effects e ON e.run=?1 AND e.id=m.effect_id
     LEFT JOIN file_actions a ON a.run=?1 AND a.id=m.effect_id
     LEFT JOIN effect_delivery d ON d.run=?1 AND d.id=m.effect_id";

fn asked_by_models(db: &Connection, run: &str, bound: &Cursor, limit: usize, total: &mut usize) -> Result<Vec<Ordered>> {
    let mut statement = db.prepare_cached(ASKED_BY_MODELS_SQL)?;
    let mut available = 0;
    let rows = statement
        .query_map(params![run, bound.0, bound.1, bound.2, bound.3, bound.4, limit], |row| {
            available = row.get::<_, usize>(16)?;
            let seq: Option<i64> = row.get(0)?;
            let cause: i64 = row.get(11)?;
            let output: Option<String> = row.get(7)?;
            // Later receipt evidence belongs to the effect, not the immutable model history.
            let effect: Option<String> = row.get(5)?;
            let went_on = output.as_deref().is_some_and(|raw| {
                serde_json::from_str::<Stored>(raw).is_ok_and(|stored| {
                    stored.status == crate::step_wake::WAITS_STATUS
                        || (stored.status == "unknown" && effect.is_some())
                })
            });
            Ok(((cause, row.get(14)?, row.get(1)?, row.get(15)?, row.get(2)?), Row {
                at: CallKey { turn: row.get(1)?, call: row.get(2)? },
                owner: false,
                request: row.get(3)?,
                settled: !went_on && row.get::<_, String>(4)? == CallState::Settled.as_str(),
                went_on,
                effect,
                phase: row.get(6)?,
                output: if went_on { row.get(12)? } else { output },
                failure: row.get(13)?,
                turn_ended: row.get(8)?,
                seq,
                began: row.get(9)?,
                ended: row.get(10)?,
            }))
        })?
        .collect::<rusqlite::Result<_>>()?;
    *total += available;
    Ok(rows)
}

/// What the owner asked for on a card. Its proposal names the step of that card as its cause.
fn asked_by_owner(db: &Connection, run: &str, bound: &Cursor, limit: usize, total: &mut usize) -> Result<Vec<Ordered>> {
    let mut statement = db.prepare_cached(
        "SELECT d.origin_seq,f.turn,json_extract(s.payload,'$.tool_id'),e.body,e.id,e.phase,a.output,
                coalesce(d.failure,json_extract(d.refusal,'$.code')),s.seq,
                (SELECT at FROM event_time WHERE run=e.run AND seq=d.origin_seq),
                (SELECT at FROM event_time WHERE run=e.run AND seq=e.cursor),count(*) OVER ()
         FROM effects e JOIN effect_delivery d USING(run,id) JOIN file_actions a USING(run,id)
         JOIN events p ON p.run=e.run AND p.seq=d.origin_seq
         JOIN events s ON s.run=e.run AND s.seq=p.cause
         JOIN fact_metadata f ON f.run=s.run AND f.seq=s.seq
         WHERE e.run=?1 AND substr(e.id,1,length(?2))=?2 AND f.turn IS NOT NULL
           AND (d.origin_seq,-1,'',0,e.id)<(?3,?4,?5,?6,?7)
         ORDER BY d.origin_seq DESC,e.id DESC LIMIT ?8",
    )?;
    let mut available = 0;
    let rows = statement
        .query_map(params![run, FOLLOW_PREFIX, bound.0, bound.1, bound.2, bound.3, bound.4, limit], |row| {
            available = row.get::<_, usize>(11)?;
            Ok(((row.get(0)?, -1, String::new(), 0, row.get(4)?), Row {
                at: CallKey { turn: row.get(1)?, call: row.get(2)? },
                owner: true,
                request: row.get(3)?,
                settled: false,
                went_on: false,
                effect: row.get(4)?,
                phase: row.get(5)?,
                output: row.get(6)?,
                failure: row.get(7)?,
                turn_ended: false,
                seq: row.get(8)?,
                began: row.get(9)?,
                ended: row.get(10)?,
            }))
        })?
        .collect::<rusqlite::Result<_>>()?;
    *total += available;
    Ok(rows)
}

fn shown(row: Row, room: &mut usize) -> Result<Option<Call>> {
    let (server, tool, arguments) = if row.owner {
        let body: super::WriteBody = serde_json::from_str(&row.request)?;
        (body.server, body.tool, body.arguments)
    } else {
        let Intent::Call { server, tool, arguments } = serde_json::from_str(&row.request)? else { return Ok(None) };
        (server, tool, RawValue::from_string(arguments)?)
    };
    let waits = match row.phase.as_deref() {
        Some(phase) if phase == EffectPhase::Proposed.as_str() => State::NeedsYou,
        _ => State::Running,
    };
    let (state, code, reply) = if row.settled {
        settled(row.output.as_deref())
    } else if row.owner || row.went_on {
        delivered(row.phase.as_deref(), row.output, row.failure)
    } else if row.turn_ended {
        (State::Stopped, None, None)
    } else {
        (waits, None, None)
    };
    let ended = match state {
        State::NeedsYou | State::Running => None,
        _ => row.ended,
    };
    Ok(Some(Call {
        at: row.at,
        owner: row.owner,
        seq: row.seq,
        server,
        tool,
        arguments: (arguments.get().len() <= MCP_CARD_TEXT_BYTES_MAX).then_some(arguments),
        effect: row.effect,
        state,
        code,
        began: row.began,
        ended,
        answer: reply.map(|raw| answer(&raw, room)),
    }))
}

type Ending = (State, Option<String>, Option<Box<RawValue>>);

/// How a model's call ended, from the output that the model got.
fn settled(output: Option<&str>) -> Ending {
    let Some(stored) = output.and_then(|raw| serde_json::from_str::<Stored>(raw).ok()) else {
        return (State::InDoubt, None, None);
    };
    match stored.status.as_str() {
        "complete" => (State::Answered, None, stored.output),
        "denied" | "deferred" => (State::Declined, None, None),
        // The call was sent, and the runtime ended before the reply.
        "refused" if stored.code.as_deref() == Some("mcp_call_in_doubt") => (State::InDoubt, stored.code, None),
        "refused" => (State::Refused, stored.code, None),
        _ => (State::InDoubt, stored.code, None),
    }
}

/// How a call of the owner ended, from its effect: it has no step.
fn delivered(phase: Option<&str>, output: Option<String>, failure: Option<String>) -> Ending {
    let is = |other: EffectPhase| phase == Some(other.as_str());
    if is(EffectPhase::Proposed) {
        (State::NeedsYou, None, None)
    } else if is(EffectPhase::Succeeded) {
        (State::Answered, None, output.and_then(|raw| RawValue::from_string(raw).ok()))
    } else if is(EffectPhase::Denied) || is(EffectPhase::Deferred) || is(EffectPhase::Superseded) {
        (State::Declined, None, None)
    } else if is(EffectPhase::Refused) {
        (State::Refused, failure, None)
    } else if is(EffectPhase::InDoubt) {
        (State::InDoubt, failure, None)
    } else {
        (State::Running, None, None)
    }
}

fn answer(raw: &RawValue, room: &mut usize) -> Answer {
    let reply: HostReply = serde_json::from_str(raw.get()).unwrap_or_default();
    let mut cut = reply.truncated;
    let structured = reply.structured.filter(|data| {
        let fits = data.get().len() <= *room;
        cut |= !fits;
        *room -= if fits { data.get().len() } else { 0 };
        fits
    });
    // With data there is no need for the text, which says the same.
    let mut text = String::new();
    if structured.is_none() {
        text = reply.content.into_iter().filter_map(|block| block.text).collect::<Vec<_>>().join("\n");
        let most = MCP_CARD_TEXT_BYTES_MAX.min(*room);
        if text.len() > most {
            text.truncate(text.floor_char_boundary(most));
            cut = true;
        }
        *room -= text.len();
    }
    Answer { is_error: reply.is_error, structured, text, cut }
}

/// The journal sequence of the step of `at`, when a connected tool was called there.
pub(super) fn step_of(db: &Connection, run: &str, at: &CallKey) -> Result<Option<i64>> {
    Ok(db
        .query_row(
            "SELECT min(e.seq) FROM fact_metadata f JOIN events e USING(run,seq)
             WHERE f.run=?1 AND f.turn=?2 AND e.kind='tool.started' AND json_extract(e.payload,'$.tool_id')=?3
               AND EXISTS(SELECT 1 FROM mcp_host_calls h WHERE h.run=?1 AND h.turn=?2 AND h.call_id=?3 AND h.op='call')",
            params![run, at.turn, at.call],
            |row| row.get::<_, Option<i64>>(0),
        )
        .optional()?
        .flatten())
}
