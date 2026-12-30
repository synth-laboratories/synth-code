//! A new run that goes on from another run's conversation with Core.
//!
//! The fork holds the conversation as its own `history.carried` facts: what started each settled Core
//! turn, and the answer. Nothing that acts is taken over: no job, approval, grant, wake or queued
//! message, and no usage, which stays with the run that paid it. The source gets no fact at all.
//!
//! A fork's journal opens `run.started`, its carried facts, `run.forked`; a run without them is no fork.

use anyhow::{Result, ensure};
use engine_core::lifecycle::Run as RunLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::{Earlier, Exchange, Prompt, Reply, own};
use crate::blobs::BlobRef;
use crate::budgets::LIMITS;
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::append_explicit;
use crate::provider_receipt::encoded_len;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, RUN_STARTED, SubjectId};
use crate::side_digest::CORE_ROLE;
use crate::turn_facts::StoredText;

pub(crate) const CARRIED: &str = "history.carried";
pub(crate) const FORKED: &str = "run.forked";
pub(crate) mod project;

/// What the person's client is told, and the `run.forked` fact.
#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Forked {
    pub(crate) run: String,
    pub(crate) source: String,
    /// The source's fact that ends the newest exchange taken over.
    pub(crate) through: i64,
    pub(crate) exchanges: usize,
    /// Core turns of the source that had not ended and were not taken over.
    pub(crate) unfinished: usize,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) transfer: Option<project::Transfer>,
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Speaker {
    Owner,
    /// A wake with a stated goal.
    Wake,
    /// Any other cause; the text is its kind.
    Event,
    Core,
}

/// One side of an exchange, as the journal of the fork holds it.
#[derive(Debug, Deserialize, Serialize)]
struct Carried {
    speaker: Speaker,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    moved: bool,
    /// The turn of the run where this was said.
    source_turn: String,
    /// How Core's turn ended. Only Core's side has it.
    #[serde(skip_serializing_if = "Option::is_none")]
    outcome: Option<String>,
    /// Absent when Core's turn ended without an answer.
    #[serde(flatten)]
    text: Option<StoredText>,
}

/// Fork `source` into the new run `into`. Asked again, it answers with the fork that it made.
pub(crate) fn fork(db: &mut Connection, source: &str, into: &str) -> Result<Forked> {
    crate::journal::validate_run_id(into)?;
    let tx = db.transaction()?;
    if tx.query_row("SELECT EXISTS(SELECT 1 FROM runs WHERE run=?)", [into], |row| row.get(0))? {
        let made = made(&tx, into)?.filter(|made| made.source == source && made.transfer.is_none());
        return made.ok_or_else(|| {
            DomainRefusalCode::IdentityConflict.required(Some(into), "fork_run_id_unused").into()
        });
    }
    let (_, mut profile) = crate::profiles::load_active(&tx, source)?;
    // The owner's approval policy is scoped to the original run. This belongs in
    // the fork transaction, before a new client can attach or a worker can wake.
    profile.permissions = Some(crate::profiles::WorkspacePermissions::Manual);
    if profile.agents.is_some() && let Some(version) = crate::profile_agents::store::active(&tx, source)? {
        profile.agents = Some(version.agents);
    }
    start(&tx, into)?;
    let mut through = 0;
    let mut exchanges = 0;
    for fact in facts(&tx, source, -1)?.into_iter().rev() {
        let carried: Carried = serde_json::from_str(&fact.payload)?;
        if let Some(StoredText::Stored(blob)) = &carried.text {
            link(&tx, into, blob)?;
        }
        exchanges += usize::from(carried.speaker == Speaker::Core);
        through = fact.seq;
        append(&tx, into, CARRIED, &Carried { moved: false, ..carried })?;
    }
    let mut unfinished = 0;
    for exchange in own(&tx, source, CORE_ROLE, Earlier::All, 0, -1)? {
        let Some((seq, outcome)) = ended(&tx, source, &exchange.turn)? else {
            unfinished += 1;
            continue;
        };
        carry(&tx, into, exchange, outcome)?;
        through = through.max(seq);
        exchanges += 1;
    }
    ensure!(exchanges > 0, DomainRefusalCode::ForkHistoryEmpty.required(Some(source), "settled_core_exchange_exists"));
    let forked = Forked { run: into.to_owned(), source: source.to_owned(), through, exchanges, unfinished, transfer: None };
    append(&tx, into, FORKED, &forked)?;
    crate::session_label::carry(&tx, source, into)?;
    crate::read_projects::note(&tx, into, crate::read_projects::of(&tx, source)?)?;
    crate::turn_marks::inherit(&tx, source, into)?;
    crate::profiles::configure_in(&tx, into, profile, None, Default::default())?;
    crate::models::copy_choices(&tx, source, into)?;
    if let Some(goal) = crate::agent_tools::plan::pinned_goal(&tx, source)? {
        crate::agent_tools::plan::set_goal(&tx, into, &goal, 0)?;
    }
    tx.commit()?;
    Ok(forked)
}

fn start(tx: &Transaction<'_>, run: &str) -> Result<()> {
    tx.execute("INSERT INTO runs VALUES(?)", [run])?;
    tx.execute("INSERT INTO run_state VALUES(?,?)", params![run, RunLifecycle::Active.phase()])?;
    append(tx, run, RUN_STARTED, &json!({"protocol": 2}))
}

fn append(tx: &Transaction<'_>, run: &str, kind: &str, payload: &impl Serialize) -> Result<()> {
    // `run.started` is the first fact and has no cause; the others follow from it.
    let cause = i64::from(kind != RUN_STARTED);
    append_explicit(tx, run, kind, cause, payload, FactMetadata {
        actor: ActorRef::Owner,
        cause: CauseRef::System("run_fork_requested"),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    })?;
    Ok(())
}

/// The receipt of the fork that made `run`; `None` for a run that is no fork.
fn made(tx: &Transaction<'_>, run: &str) -> Result<Option<Forked>> {
    let raw: Option<String> = tx
        .query_row("SELECT payload FROM events WHERE run=? AND kind=? ORDER BY seq LIMIT 1", params![run, FORKED], |row| {
            row.get(0)
        })
        .optional()?;
    raw.map(|raw| Ok(serde_json::from_str(&raw)?)).transpose()
}

/// The fact that ended `turn` and how it ended; `None` while the turn goes on.
fn ended(tx: &Transaction<'_>, run: &str, turn: &str) -> Result<Option<(i64, String)>> {
    Ok(tx
        .query_row(
            "SELECT e.seq,json_extract(e.payload,'$.outcome.kind') FROM fact_metadata m
             JOIN events e ON e.run=m.run AND e.seq=m.seq
             WHERE m.run=? AND m.turn=? AND e.kind='turn.finished' ORDER BY e.seq DESC LIMIT 1",
            params![run, turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?)
}

fn carry(tx: &Transaction<'_>, into: &str, exchange: Exchange, outcome: String) -> Result<()> {
    let (speaker, asked) = match exchange.prompt {
        Prompt::Owner(text) => (Speaker::Owner, text),
        Prompt::Wake(goal) => (Speaker::Wake, goal),
        Prompt::Event(kind) => (Speaker::Event, kind),
    };
    let said = match exchange.reply {
        Reply::Final(text) => Some(store(tx, into, text)?),
        Reply::Silent | Reply::Unfinished => None,
    };
    let asked = Some(store(tx, into, asked)?);
    append(tx, into, CARRIED, &Carried { speaker, moved: false, source_turn: exchange.turn.clone(), outcome: None, text: asked })?;
    append(tx, into, CARRIED, &Carried {
        speaker: Speaker::Core, moved: false, source_turn: exchange.turn, outcome: Some(outcome), text: said,
    })
}

fn store(tx: &Transaction<'_>, run: &str, text: String) -> Result<StoredText> {
    Ok(if encoded_len(&text)? > LIMITS.inline_text_bytes {
        StoredText::Stored(crate::blobs::put(tx, run, text.as_bytes())?)
    } else {
        StoredText::Inline(text)
    })
}

/// Let `run` read a stored text that another run of this journal already has.
fn link(tx: &Transaction<'_>, run: &str, blob: &BlobRef) -> Result<()> {
    tx.execute("INSERT OR IGNORE INTO run_blobs(run,sha256) VALUES(?,?)", params![run, blob.sha256])?;
    Ok(())
}

struct Fact {
    seq: i64,
    payload: String,
}

/// The newest `limit` carried facts of `run`, newest first; -1 is all of them. They stand together right
/// after `run.started`, so a run that is no fork costs one row.
fn facts(tx: &Transaction<'_>, run: &str, limit: i64) -> Result<Vec<Fact>> {
    Ok(tx
        .prepare(
            "SELECT seq,payload FROM events WHERE run=?1 AND seq>1 AND seq<COALESCE(
               (SELECT seq FROM events WHERE run=?1 AND seq>1 AND kind<>?2 ORDER BY seq LIMIT 1),0)
             ORDER BY seq DESC LIMIT ?3",
        )?
        .query_map(params![run, CARRIED, limit], |row| Ok(Fact { seq: row.get(0)?, payload: row.get(1)? }))?
        .collect::<rusqlite::Result<Vec<_>>>()?)
}

fn read(tx: &Transaction<'_>, run: &str, text: StoredText) -> Result<String> {
    match text {
        StoredText::Inline(text) => Ok(text),
        StoredText::Stored(BlobRef { sha256, bytes }) => {
            crate::blobs::text(tx, run, &sha256, bytes as u64, LIMITS.text_bytes as u64)
        }
    }
}

/// The newest `count` carried exchanges, oldest first. Their event numbers are this run's.
pub(super) fn exchanges(tx: &Transaction<'_>, run: &str, count: usize) -> Result<Vec<Exchange>> {
    let mut exchanges = Vec::with_capacity(count);
    let mut asked = None;
    for fact in facts(tx, run, 2 * i64::try_from(count)?)?.into_iter().rev() {
        let carried: Carried = serde_json::from_str(&fact.payload)?;
        let text = carried.text.map(|text| read(tx, run, text)).transpose()?;
        let prompt = match (carried.speaker, text) {
            (Speaker::Owner, Some(text)) => Prompt::Owner(text),
            (Speaker::Wake, Some(goal)) => Prompt::Wake(goal),
            (Speaker::Event, Some(kind)) => Prompt::Event(kind),
            (Speaker::Core, text) => {
                let Some((cause, prompt)) = asked.take() else {
                    anyhow::bail!("carried_answer_without_question");
                };
                let reply = text.map_or(Reply::Silent, Reply::Final);
                exchanges.push(Exchange { turn: carried.source_turn, cause, ran: 0, prompt, reply });
                continue;
            }
            (_, None) => anyhow::bail!("carried_question_without_text"),
        };
        asked = Some((fact.seq, prompt));
    }
    Ok(exchanges)
}

/// What the owner last asked before the carried fact `before`.
pub(super) fn latest_owner_request(tx: &Transaction<'_>, run: &str, before: i64) -> Result<Option<String>> {
    for fact in facts(tx, run, -1)?.into_iter().filter(|fact| fact.seq < before) {
        let carried: Carried = serde_json::from_str(&fact.payload)?;
        if let (Speaker::Owner, Some(text)) = (carried.speaker, carried.text) {
            return read(tx, run, text).map(Some);
        }
    }
    Ok(None)
}

/// How many carried exchanges began before the event `before`.
pub(super) fn count_before(tx: &Transaction<'_>, run: &str, before: i64) -> Result<usize> {
    Ok(facts(tx, run, -1)?.into_iter().filter(|fact| fact.seq < before).count().div_ceil(2))
}
