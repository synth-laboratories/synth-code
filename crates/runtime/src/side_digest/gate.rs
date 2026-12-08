//! The side-turn start gate: build the agent's digest, then either skip an unchanged
//! cadence review (no model call) or record the digest the turn reviews.
//!
//! Each decision is one journaled fact per turn, so a redispatched turn replays it:
//! - `side_digest.reviewed {role, turn, through_seq, hash, checkpoint_hash, section}`;
//! - `side_digest.skipped_unchanged {role, turn, through_seq, hash, checkpoint_hash}`.
//!
//! The latest of either for a role is its checkpoint. `checkpoint_hash` is the hash of
//! the digest with an empty window and the state at that turn's start, so the next
//! cadence wake over a quiet journal hashes equal to it.

use std::collections::BTreeMap;

use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use super::{DIGEST_ITEM, build, content_hash};
use crate::journal::append_explicit;
use crate::profile_agents::store;
use crate::provider_receipt::{ProviderReceipt, Wire};
use crate::roles::DispatchProvider;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::wakes::{WAKE_FIRED, WOKEN_INPUT_PREFIX, rearm::CADENCE_KEY};

/// The fact recording the digest a side turn reviews.
pub(crate) const REVIEWED: &str = "side_digest.reviewed";
/// The fact recording an unchanged cadence review settled without a model call.
pub(crate) const SKIPPED_UNCHANGED: &str = "side_digest.skipped_unchanged";
/// The receipt key a skipped turn settles with.
pub(crate) const SKIPPED_RECEIPT_KEY: &str = "skipped_unchanged";

/// What the side turn does.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Gate {
    /// The role is not an enabled agent whose recipe asks for a digest.
    NoDigest,
    /// Review with this section appended to the turn's context.
    Review { section: String },
    /// Settle as `skipped_unchanged` with no model call.
    Skip { hash: String },
}

/// Why the turn woke, from its `woken-<seq>` input.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Woken {
    Cadence,
    /// A signal, a monitor, a one-shot key, or not a wake at all: never skipped.
    Other,
}

#[derive(Serialize, Deserialize)]
struct Decision {
    role: String,
    turn: String,
    through_seq: i64,
    hash: String,
    checkpoint_hash: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    section: Option<String>,
}

/// Decide `turn` of `role`; idempotent per turn.
pub(crate) fn gate(db: &mut Connection, run: &str, turn: &str, role: &str) -> Result<Gate> {
    let tx = db.transaction()?;
    let Some(agent) = store::active(&tx, run)?.and_then(|set| {
        set.agents
            .into_iter()
            .find(|agent| agent.enabled && agent.name == role && agent.context.items.iter().any(|item| item == DIGEST_ITEM))
    }) else {
        return Ok(Gate::NoDigest);
    };
    if let Some((kind, decision)) = decided(&tx, run, turn)? {
        return Ok(replayed(&kind, decision));
    }
    let checkpoint = checkpoint(&tx, run, role)?;
    let since = checkpoint.as_ref().map_or(0, |c| c.through_seq);
    let digest = build(&tx, run, role, since, turn, agent.budget)?;
    super::spend::record_threshold(&tx, run, role, digest.through_seq, digest.spend)?;
    let hash = digest.hash()?;
    let unchanged = checkpoint.as_ref().is_some_and(|c| c.checkpoint_hash == hash);
    let skip = agent.wake.skip_when_unchanged && unchanged && woken(&tx, run, turn)? == Woken::Cadence;
    let (kind, decision, gate) = if skip {
        let decision = Decision {
            role: role.to_owned(),
            turn: turn.to_owned(),
            through_seq: digest.through_seq,
            hash: hash.clone(),
            checkpoint_hash: hash.clone(),
            section: None,
        };
        (SKIPPED_UNCHANGED, decision, Gate::Skip { hash })
    } else {
        let section = digest.context_section()?;
        let decision = Decision {
            role: role.to_owned(),
            turn: turn.to_owned(),
            through_seq: digest.through_seq,
            hash,
            checkpoint_hash: content_hash(&digest.content.quiet())?,
            section: Some(section.clone()),
        };
        (REVIEWED, decision, Gate::Review { section })
    };
    append_explicit(
        &tx,
        run,
        kind,
        digest.through_seq,
        serde_json::to_value(&decision)?,
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("side_digest"),
            subject: SubjectId::Node(role),
            turn: Some(turn),
            kind_version: 1,
        },
    )?;
    tx.commit()?;
    Ok(gate)
}

/// The digest section recorded for `turn`, so a rebuilt step request is byte-identical.
pub(crate) fn recorded_context(db: &Connection, run: &str, turn: &str) -> Result<Option<String>> {
    Ok(decided(db, run, turn)?.and_then(|(_, decision)| decision.section))
}

/// The receipt an unchanged review settles with: no model, no messages, no usage.
pub(crate) fn skipped_receipt(provider: DispatchProvider, hash: &str) -> Result<ProviderReceipt> {
    let marker = serde_json::from_value(json!({"digest_hash": hash}))?;
    Ok(ProviderReceipt {
        provider,
        model: Wire::Null,
        thread: Wire::Null,
        turn: Wire::Null,
        messages: Wire::Value(Vec::new()),
        usage: Wire::Absent,
        session_reusable: Wire::Absent,
        extra: BTreeMap::from([(SKIPPED_RECEIPT_KEY.to_owned(), marker)]),
    })
}

fn replayed(kind: &str, decision: Decision) -> Gate {
    match (kind, decision.section) {
        (REVIEWED, Some(section)) => Gate::Review { section },
        _ => Gate::Skip { hash: decision.hash },
    }
}

fn decided(db: &Connection, run: &str, turn: &str) -> Result<Option<(String, Decision)>> {
    let row: Option<(String, String)> = db
        .query_row(
            "SELECT e.kind,e.payload FROM events e JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
             WHERE e.run=?1 AND m.turn=?2 AND e.kind IN (?3,?4) ORDER BY e.seq DESC LIMIT 1",
            params![run, turn, REVIEWED, SKIPPED_UNCHANGED],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    row.map(|(kind, payload)| Ok((kind, serde_json::from_str(&payload).context("side_digest_decision_invalid")?)))
        .transpose()
}

fn checkpoint(db: &Connection, run: &str, role: &str) -> Result<Option<Decision>> {
    let payload: Option<String> = db
        .query_row(
            "SELECT payload FROM events WHERE run=?1 AND kind IN (?2,?3)
             AND json_extract(payload,'$.role')=?4 ORDER BY seq DESC LIMIT 1",
            params![run, REVIEWED, SKIPPED_UNCHANGED, role],
            |r| r.get(0),
        )
        .optional()?;
    payload
        .map(|payload| serde_json::from_str(&payload).context("side_digest_checkpoint_invalid"))
        .transpose()
}

fn woken(db: &Connection, run: &str, turn: &str) -> Result<Woken> {
    let Some(seq) = turn.strip_prefix(WOKEN_INPUT_PREFIX).and_then(|seq| seq.parse::<i64>().ok()) else {
        return Ok(Woken::Other);
    };
    let key: Option<String> = db
        .query_row(
            "SELECT json_extract(payload,'$.key') FROM events WHERE run=? AND seq=? AND kind=?",
            params![run, seq, WAKE_FIRED],
            |r| r.get(0),
        )
        .optional()?
        .flatten();
    Ok(if key.as_deref() == Some(CADENCE_KEY) { Woken::Cadence } else { Woken::Other })
}
