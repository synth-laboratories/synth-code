//! SQLite projection of the versioned effect journal.

use super::decider::Decider;
use super::file_authority::FileWitness;
use serde_json::value::RawValue;
use crate::extra_folder::{ExtraFolder, Landing};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::CheckValue;
use crate::files::Action;
use crate::journal::{ProposalInput, append_explicit, identifier};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Context, Result, ensure};
use engine_core::effect_delivery::{Attempt, operation_id};
use engine_core::lifecycle::EffectPhase;
use engine_core::lifecycle::{Effect, EffectChange, EntityId, OperationId, Timestamp, UpstreamRefusal};
use rusqlite::{Connection, OptionalExtension, Row, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

pub const SCHEMA: &str = "
    CREATE TABLE IF NOT EXISTS effect_delivery(
        run TEXT NOT NULL, id TEXT NOT NULL,
        operation TEXT NOT NULL UNIQUE, origin_seq INTEGER NOT NULL,
        lease_until INTEGER, dispatch_seq INTEGER, refusal TEXT, failure TEXT, witness TEXT,
        turn TEXT,
        PRIMARY KEY(run,id), FOREIGN KEY(run,id) REFERENCES effects(run,id),
        FOREIGN KEY(run,origin_seq) REFERENCES events(run,seq)
    );";

pub(super) struct FileEffect {
    pub run: String,
    pub id: String,
    pub name: String,
    pub body: String,
    pub digest: String,
    pub action: Action,
    pub before: Option<String>,
    pub cursor: u64,
    pub operation: OperationId,
    pub state: Effect,
    pub failure: Option<String>,
    /// The folder outside the workspace that `name` lies in.
    folder: Option<ExtraFolder>,
    turn: Option<String>,
    dispatch_seq: Option<u64>,
    witness_json: Option<String>,
    output_json: Option<String>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct VersionedWitness {
    schema_version: u8,
    file: FileWitness,
}

#[derive(Serialize)]
#[serde(untagged)]
pub(super) enum RecordedRefusal<'a> {
    Adapter(&'a crate::effect_refusal::EffectRefusal),
    FileAuthority(&'a crate::fault::Refusal),
}

pub(super) struct Resolution<'a> {
    pub output: Option<Box<RawValue>>,
    pub failure: Option<&'a str>,
    pub refusal: Option<RecordedRefusal<'a>>,
}

struct EffectRow {
    name: String,
    body: String,
    digest: String,
    phase: String,
    cursor: u64,
    action: String,
    before: Option<String>,
    output: Option<String>,
    operation: String,
    origin_seq: u64,
    lease_until: Option<u64>,
    dispatch_seq: Option<u64>,
    refusal: Option<String>,
    failure: Option<String>,
    witness: Option<String>,
    turn: Option<String>,
}

fn decode_row(row: &Row<'_>) -> rusqlite::Result<EffectRow> {
    Ok(EffectRow {
        name: row.get(0)?,
        body: row.get(1)?,
        digest: row.get(2)?,
        phase: row.get(3)?,
        cursor: row.get(4)?,
        action: row.get(5)?,
        before: row.get(6)?,
        output: row.get(7)?,
        operation: row.get(8)?,
        origin_seq: row.get(9)?,
        lease_until: row.get(10)?,
        dispatch_seq: row.get(11)?,
        refusal: row.get(12)?,
        failure: row.get(13)?,
        witness: row.get(14)?,
        turn: row.get(15)?,
    })
}

impl FileEffect {
    /// Where its write lands.
    pub fn landing(&self) -> Landing<'_> {
        Landing::new(&self.name, self.folder.as_ref())
    }

    pub fn read(connection: &Connection, run: &str, id: &str) -> Result<Self> {
        let row = connection
            .query_row(
                "SELECT e.name,e.body,e.digest,e.phase,e.cursor,f.action,f.before,f.output,
                    d.operation,d.origin_seq,d.lease_until,d.dispatch_seq,d.refusal,d.failure,d.witness,d.turn
             FROM effects e JOIN file_actions f USING(run,id) JOIN effect_delivery d USING(run,id)
             WHERE e.run=? AND e.id=?",
                params![run, id],
                decode_row,
            )
            .optional()?
            .ok_or_else(|| DomainRefusalCode::UnknownEffect.required(Some(run), "effect_exists"))?;
        let action = serde_json::from_str(&row.action)?;
        let digest = intent_digest(&action, &row.name, &row.body, row.before.as_deref())?;
        ensure!(
            row.digest == digest,
            "effect_intent_digest_mismatch run={run} effect={id}"
        );
        let operation = operation_for(run, row.origin_seq, id, &digest)?;
        ensure!(
            operation.0 == row.operation,
            "effect_operation_mismatch run={run} effect={id}"
        );
        let state = match row.phase.as_str() {
            "proposed" => Effect::Proposed,
            "approved" => Effect::Approved,
            "denied" => Effect::Denied,
            "deferred" => Effect::Deferred,
            "superseded" => Effect::Superseded,
            "claimed" => Effect::Claimed {
                lease_until: Timestamp(row.lease_until.context("effect_missing_lease")?),
            },
            "dispatching" => Effect::Dispatching {
                operation: operation.clone(),
            },
            "succeeded" => Effect::Succeeded {
                operation: operation.clone(),
            },
            "refused" => Effect::Refused {
                operation: operation.clone(),
                fault: serde_json::from_str(&row.refusal.context("effect_missing_refusal")?)?,
            },
            "in_doubt" => Effect::InDoubt {
                operation: operation.clone(),
            },
            _ => anyhow::bail!(
                "invalid_effect_phase run={run} effect={id} phase={}",
                row.phase
            ),
        };
        Ok(Self {
            run: run.to_owned(),
            id: id.to_owned(),
            folder: crate::extra_folder::of_target(connection, run, &row.name)?,
            name: row.name,
            body: row.body,
            digest,
            action,
            before: row.before,
            cursor: row.cursor,
            operation,
            state,
            failure: row.failure,
            turn: row.turn,
            dispatch_seq: row.dispatch_seq,
            witness_json: row.witness,
            output_json: row.output,
        })
    }

    pub fn check_undispatched_claim(&self) -> Result<()> {
        ensure!(
            self.dispatch_seq.is_none(),
            "claimed_effect_has_dispatch_record"
        );
        Ok(())
    }

    pub fn attempt(&self) -> Result<Attempt> {
        Ok(Attempt {
            operation: self.operation.clone(),
            dispatch_seq: self.dispatch_seq.context("effect_missing_dispatch_fence")?,
        })
    }

    pub fn witness(&self) -> Result<Option<FileWitness>> {
        let Some(encoded) = self.witness_json.as_deref() else {
            return Ok(None);
        };
        let decoded: VersionedWitness = serde_json::from_str(encoded)?;
        ensure!(
            decoded.schema_version == 1,
            "unsupported_effect_witness_version"
        );
        Ok(Some(decoded.file))
    }

    pub fn output(&self) -> Result<Option<Box<RawValue>>> {
        let Some(encoded) = self.output_json.as_deref() else {
            return Ok(None);
        };
        Ok(serde_json::from_str(encoded)?)
    }
}

pub enum ProposalOrigin<'a> {
    Owner,
    /// A command on an automation the owner approved, started by the ticker.
    Automation,
    /// The owner asked for it on the card of a connected tool's result (`mcp_bridge::follow`), which checked it.
    Follow,
    Turn { id: &'a str, actor: &'a str },
}

#[derive(Serialize)]
pub(crate) struct ProposalReceipt {
    pub(crate) effect: String,
    pub(crate) digest: String,
}

/// The phase of an effect, when there is one with this id.
pub(crate) fn phase(transaction: &Transaction, run: &str, id: &str) -> Result<Option<String>> {
    Ok(transaction
        .query_row("SELECT phase FROM effects WHERE run=? AND id=?", params![run, id], |row| row.get(0))
        .optional()?)
}

pub(crate) fn propose(
    transaction: &Transaction,
    run: &str,
    input: ProposalInput<'_>,
) -> Result<ProposalReceipt> {
    let ProposalInput {
        cause,
        origin,
        action,
        before,
        effect,
        name,
        content,
    } = input;
    let code = DomainRefusalCode::InvalidTargetOrEffect;
    ensure!(
        identifier(&effect),
        code.required(Some(run), "effect_identifier")
    );
    let folder = admitted_folder(transaction, run, &origin, &action, &name)?;
    if matches!(action, Action::Create | Action::Replace) {
        // SUB-1538: the person writes these files in an editor, so no card, grant or mode decides it.
        let workspace = crate::monitors::store::bound_workspace(transaction)?;
        crate::turn_context::security_md::refuse_write(workspace.as_deref(), &name, Some(run))?;
    }
    if folder.is_none() {
        crate::files::validate_target(&name, code, Some(run))?;
    }
    const MAX_EDIT_BYTES: u64 = 24 * 1024;
    let bytes = content.len() as u64;
    ensure!(
        bytes <= MAX_EDIT_BYTES,
        DomainRefusalCode::EditTooLarge.limit(Some(run), "edit_bytes_lte", MAX_EDIT_BYTES, bytes)
    );
    if !(action == Action::WorkspaceCompare && matches!(&origin, ProposalOrigin::Owner))
        && action.is_research()
    {
        ensure!(
            matches!(&origin, ProposalOrigin::Turn { actor, .. } if *actor == "core"),
            code.required(Some(run), "research_effect_requires_core_turn")
        );
    }
    if matches!(action, Action::PluginRead | Action::ReadExternal | Action::SecurityChange | Action::OutsideWrite | Action::BoxAgentLaunch) {
        ensure!(
            matches!(&origin, ProposalOrigin::Turn { actor, .. } if *actor == "core"),
            code.required(Some(run), "read_effect_requires_core_turn")
        );
    }
    ensure!(
        !action.needs_a_turn()
            || matches!(&origin, ProposalOrigin::Turn { .. })
            || action == Action::McpCall && matches!(&origin, ProposalOrigin::Follow),
        code.required(Some(run), "effect_requires_agent_turn")
    );
    // One card that cannot be read would fail every later view of the session.
    ensure!(
        action != Action::CommandRun || crate::command_run::StoredCard::read(&content).is_ok(),
        code.required(Some(run), "command_card_readable")
    );
    let revision_required = matches!(action, Action::Replace | Action::CountBytes);
    let revision_provided = before.is_some();
    ensure!(
        revision_required == revision_provided,
        DomainRefusalCode::ExpectedRevisionRequired.check(
            Some(run),
            "effect_revision_provided",
            CheckValue::Flag(revision_required),
            CheckValue::Flag(revision_provided)
        )
    );
    ensure!(
        action != Action::CountBytes || content.is_empty(),
        DomainRefusalCode::CommandTakesNoBody.limit(Some(run), "command_body_bytes_eq", 0, bytes)
    );
    if let Some(pin) = &before {
        let code = DomainRefusalCode::InvalidRevision;
        ensure!(
            pin.len() == 64,
            code.limit(Some(run), "revision_digest_bytes_eq", 64, pin.len() as u64)
        );
        ensure!(
            pin.bytes().all(|b| b.is_ascii_hexdigit()),
            code.required(Some(run), "revision_digest_hex")
        );
    }
    let occupied: bool = transaction.query_row(
        "SELECT EXISTS(SELECT 1 FROM rex_effects WHERE run=? AND id=?)",
        params![run, effect],
        |row| row.get(0),
    )?;
    ensure!(
        !occupied,
        DomainRefusalCode::IdentityConflict.required(Some(run), "effect_identity_unoccupied")
    );
    let digest = intent_digest(&action, &name, &content, before.as_deref())?;
    if let Some((old, original_cause)) = transaction
        .query_row(
            "SELECT e.digest,p.cause FROM effects e JOIN effect_delivery d USING(run,id)
             JOIN events p ON p.run=e.run AND p.seq=d.origin_seq WHERE e.run=? AND e.id=?",
            params![run, effect],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, i64>(1)?)),
        )
        .optional()?
    {
        ensure!(
            original_cause == cause,
            DomainRefusalCode::IdentityConflict.signed(
                Some(run),
                "proposal_cause_eq",
                original_cause,
                cause
            )
        );
        ensure!(
            old == digest,
            DomainRefusalCode::IdentityConflict.required(Some(run), "proposal_matches_previous")
        );
        return Ok(ProposalReceipt { effect, digest });
    }
    // A model's pinned revision must match the file now: a stale pin is refused before any card
    // or approval exists. Replays returned above, so an already-applied write is not re-checked.
    // Execution re-checks the pin, covering a change between approval and the write.
    if let (ProposalOrigin::Turn { .. }, Some(pin)) = (&origin, &before) {
        let (directory, leaf) = Landing::new(&name, folder.as_ref()).open(false)?;
        let original = crate::files::read_revision(&directory, &leaf, pin)?;
        if action == Action::Replace {
            crate::blobs::put(transaction, run, &original)?;
        }
    }
    let seq: u64 = transaction.query_row(
        "SELECT COALESCE(MAX(seq),0)+1 FROM events WHERE run=?",
        [run],
        |row| row.get(0),
    )?;
    let operation = operation_for(run, seq, &effect, &digest)?;
    let (actor, cause_ref, turn) = match origin {
        ProposalOrigin::Owner => (ActorRef::Owner, CauseRef::System("owner_proposal"), None),
        ProposalOrigin::Follow => (ActorRef::Owner, CauseRef::System("owner_follow"), None),
        ProposalOrigin::Automation => (ActorRef::Engine, CauseRef::System("automation"), None),
        ProposalOrigin::Turn { id, actor } => {
            (ActorRef::Agent(actor), CauseRef::Turn(id), Some(id))
        }
    };
    let proposed = append_explicit(
        transaction,
        run,
        "effect.proposed",
        cause,
        json!({"effect":effect,"target":name,"digest":digest,"action":action,"before":before,"op_id":operation}),
        FactMetadata {
            actor,
            cause: cause_ref,
            subject: SubjectId::Effect(&effect),
            turn,
            kind_version: 1,
        },
    )?;
    ensure!(
        seq == u64::try_from(proposed)?,
        "effect_proposal_sequence_changed"
    );
    transaction.execute(
        "INSERT INTO file_actions VALUES(?,?,?,?,NULL)",
        params![run, effect, serde_json::to_string(&action)?, before],
    )?;
    transaction.execute(
        "INSERT INTO effects VALUES(?,?,?,?,?,?,?)",
        params![
            run,
            effect,
            name,
            content,
            digest,
            EffectPhase::Proposed.as_str(),
            seq
        ],
    )?;
    transaction.execute(
        "INSERT INTO effect_delivery(run,id,operation,origin_seq,turn) VALUES(?,?,?,?,?)",
        params![run, effect, operation.0, seq, turn],
    )?;
    super::supersede::settle_replaced(transaction, run, &effect, &action, &name, before.as_deref())?;
    Ok(ProposalReceipt { effect, digest })
}

/// The person's extra folder, for a target that is not a workspace path. Only Core's own create or
/// replace may land there, under the exact real name.
fn admitted_folder(
    db: &Connection,
    run: &str,
    origin: &ProposalOrigin<'_>,
    action: &Action,
    name: &str,
) -> Result<Option<ExtraFolder>> {
    if !name.starts_with('/') {
        return Ok(None);
    }
    let core = matches!(origin, ProposalOrigin::Turn { actor, .. } if *actor == "core");
    let writes = matches!(action, Action::Create | Action::Replace);
    let folder = if core && writes { crate::extra_folder::current(db, run)? } else { None };
    let folder = folder.filter(|folder| folder.named(name).is_ok_and(|real| real == name));
    let code = DomainRefusalCode::InvalidTargetOrEffect;
    Ok(Some(folder.ok_or_else(|| code.required(Some(run), "workspace_relative_target"))?))
}

pub(crate) fn intent_digest(action: &Action, name: &str, body: &str, before: Option<&str>) -> Result<String> {
    let canonical = if action == &Action::Create {
        serde_json::to_vec(&(name, body))?
    } else {
        serde_json::to_vec(&(action, name, body, before))?
    };
    Ok(format!("{:x}", Sha256::digest(canonical)))
}

pub(crate) fn operation_for(run: &str, origin: u64, effect: &str, digest: &str) -> Result<OperationId> {
    let identity = serde_json::to_vec(&(effect, digest))?;
    Ok(operation_id(
        &EntityId(run.to_owned()),
        origin,
        0,
        &identity,
    ))
}

/// Each update compares the observed prior cursor, including when a durable
/// receipt records a new outcome for the same stable operation identity.
pub(super) fn append_change(
    transaction: &Transaction,
    previous: &FileEffect,
    change: &EffectChange,
    resolution: Option<Resolution<'_>>,
) -> Result<u64> {
    persist_change(transaction, previous, change, resolution, None, Decider::Owner)
}

/// Approval by a standing policy (a session grant, YOLO mode, or the read-only command rule),
/// naming that policy as the decider.
pub(super) fn append_policy_approve(
    transaction: &Transaction,
    previous: &FileEffect,
    decider: Decider<'_>,
) -> Result<u64> {
    persist_change(transaction, previous, &EffectChange::Approve, None, None, decider)
}

pub(super) fn append_denied_by_cancellation(
    transaction: &Transaction,
    previous: &FileEffect,
    cancellation: Cancellation<'_>,
) -> Result<u64> {
    persist_change(
        transaction,
        previous,
        &EffectChange::Deny,
        None,
        Some(cancellation),
        Decider::Owner,
    )
}

pub(super) struct Cancellation<'a> {
    pub(super) cause: i64,
    pub(super) operation: &'a str,
    /// The revoked package that ended the turn. `None`: the owner or the run stopped it.
    pub(super) plugin: Option<&'a str>,
}

fn persist_change(
    transaction: &Transaction,
    previous: &FileEffect,
    change: &EffectChange,
    resolution: Option<Resolution<'_>>,
    cancelled: Option<Cancellation<'_>>,
    decider: Decider<'_>,
) -> Result<u64> {
    persist_change_as(transaction, previous, change, resolution, cancelled, decider, None)
}

/// What closed a card that nobody denied: the fact names it instead.
#[derive(Clone, Copy)]
pub(super) enum Closure<'a> {
    /// A newer proposal for the same file and base replaced it (`effect.superseded`).
    Superseded(&'a str),
    /// The owner revoked the grant it needed (`effect.invalidated`); 10B. `failure` is the
    /// refusal any later delivery of the read answers with.
    Invalidated { reason: &'a str, package: &'a str, failure: &'a str },
}

/// The owner's revoke ends a still-undelivered read: terminal, as `effect.invalidated`.
pub(super) fn append_invalidated(
    transaction: &Transaction, previous: &FileEffect, reason: &str, package: &str, failure: &str,
) -> Result<u64> {
    persist_change_as(
        transaction, previous, &EffectChange::Deny, None, None, Decider::OwnerRevoke,
        Some(Closure::Invalidated { reason, package, failure }),
    )
}

/// A proposal replaced by a newer one for the same file and base (`replaced_by`) settles as
/// `effect.superseded` by the runtime, never as the owner's denial. `Superseded` is terminal, so
/// nothing can apply it afterwards.
pub(super) fn append_superseded(transaction: &Transaction, previous: &FileEffect, replaced_by: &str) -> Result<u64> {
    persist_change_as(transaction, previous, &EffectChange::Supersede, None, None, Decider::Runtime, Some(Closure::Superseded(replaced_by)))
}

#[allow(clippy::too_many_arguments)]
fn persist_change_as(
    transaction: &Transaction,
    previous: &FileEffect,
    change: &EffectChange,
    resolution: Option<Resolution<'_>>,
    cancelled: Option<Cancellation<'_>>,
    decider: Decider<'_>,
    closure: Option<Closure<'_>>,
) -> Result<u64> {
    let next = previous.state.advance(change)?;
    let operation = &previous.operation;
    let reconciled = match change {
        EffectChange::LookupSucceeded { .. } => Some("succeeded"),
        EffectChange::LookupRefused { .. } => Some("refused"),
        EffectChange::LookupDefinitelyAbsent { .. } => Some("definitely_absent"),
        _ => None,
    };
    let kind = match (reconciled, &next) {
        (Some(_), _) => "effect.reconciled",
        (_, Effect::Superseded) => "effect.superseded",
        (_, Effect::Deferred) => super::defer::DEFERRED,
        (_, Effect::Denied) if matches!(closure, Some(Closure::Invalidated { .. })) => "effect.invalidated",
        (_, Effect::Approved) => "effect.approved",
        (_, Effect::Denied) => "effect.denied",
        (_, Effect::Claimed { .. }) => "effect.claimed",
        (
            _,
            Effect::Dispatching {
                operation: dispatched,
            },
        ) => {
            ensure!(operation == dispatched, "effect_operation_mismatch");
            super::DISPATCHING
        }
        (_, Effect::Succeeded { .. }) => "effect.succeeded",
        (_, Effect::Refused { .. }) => "effect.refused",
        (_, Effect::InDoubt { .. }) => "effect.in_doubt",
        (_, Effect::Proposed) => anyhow::bail!("invalid_effect_transition"),
    };
    let lease_until = match next {
        Effect::Claimed { lease_until } => Some(lease_until.0),
        _ => None,
    };
    let refusal = match next {
        Effect::Refused { fault, .. } => Some(fault),
        _ => None,
    };
    let failure = resolution
        .as_ref()
        .and_then(|resolution| resolution.failure);
    let mut payload = json!({
        "effect": previous.id, "op_id": operation, "change": change,
        "dispatch_seq": previous.dispatch_seq, "lease_until": lease_until,
        "result": reconciled, "fault": refusal, "detail": failure,
        "cancelled_by": cancelled.as_ref().map(|cause| cause.operation),
        "previous_effect_seq": previous.cursor,
    });
    if let Some(typed) = resolution.as_ref().and_then(|resolution| resolution.refusal.as_ref()) {
        payload["refusal"] = serde_json::to_value(typed)?; // lane:refusecause
    }
    if matches!(change, EffectChange::Approve | EffectChange::Deny | EffectChange::Defer | EffectChange::Supersede) {
        // Decision facts name who decided, when, and what, so history needs no join.
        let at: String = transaction.query_row(
            "SELECT strftime('%Y-%m-%dT%H:%M:%fZ','now')",
            [],
            |row| row.get(0),
        )?;
        let name = if cancelled.is_some() { "engine" } else { decider.name() };
        let fields = payload
            .as_object_mut()
            .context("effect_payload_object_required")?;
        fields.insert("actor".into(), json!(name));
        fields.insert("at".into(), json!(at));
        fields.insert("digest".into(), json!(previous.digest));
        fields.insert("path".into(), json!(previous.name));
        if let Decider::SessionGrant(granted) = decider {
            fields.insert("asked_by".into(), serde_json::to_value(granted.asker)?);
            fields.insert("grant".into(), json!(granted.grant));
        }
        if let Decider::Reviewer(reviewed) = decider {
            fields.insert("asked_by".into(), serde_json::to_value(reviewed.asker)?);
            fields.insert("review".into(), json!(reviewed.review));
        }
        if let Some(package) = cancelled.as_ref().and_then(|cause| cause.plugin) {
            fields.insert("plugin".into(), json!(package));
        }
        match closure {
            Some(Closure::Superseded(replaced_by)) => {
                fields.insert("replaced_by".into(), json!(replaced_by));
            }
            Some(Closure::Invalidated { reason, package, failure: _ }) => {
                // The phase is the terminal Denied, but nobody denied it: the fact says what happened.
                fields.insert("change".into(), json!("invalidate"));
                fields.insert("reason".into(), json!(reason));
                fields.insert("package".into(), json!(package));
                fields.insert("operation".into(), json!(operation));
            }
            None => {}
        }
    }
    let (actor, cause_ref, cause) = match cancelled {
        Some(cancellation) => (
            ActorRef::Engine,
            CauseRef::System("run_cancel"),
            cancellation.cause,
        ),
        None => {
            let actor = match change {
                EffectChange::Approve | EffectChange::Deny | EffectChange::Defer | EffectChange::Supersede => decider.actor(),
                _ => ActorRef::Engine,
            };
            (
                actor,
                CauseRef::Effect(&previous.id),
                i64::try_from(previous.cursor)?,
            )
        }
    };
    let cursor = u64::try_from(append_explicit(
        transaction,
        &previous.run,
        kind,
        cause,
        payload,
        FactMetadata {
            actor,
            cause: cause_ref,
            subject: SubjectId::Effect(&previous.id),
            turn: previous.turn.as_deref(),
            kind_version: 1,
        },
    )?)?;
    let changed = transaction.execute(
        "UPDATE effects SET phase=?,cursor=? WHERE run=? AND id=? AND cursor=?",
        params![
            next.phase(),
            cursor,
            previous.run,
            previous.id,
            previous.cursor
        ],
    )?;
    ensure!(changed == 1, "effect_cursor_changed");
    let dispatch_seq = match change {
        EffectChange::Dispatch { .. } => Some(cursor),
        EffectChange::LookupDefinitelyAbsent { .. } => None,
        _ => previous.dispatch_seq,
    };
    let witness = match change {
        EffectChange::LookupDefinitelyAbsent { .. } => None,
        _ => previous.witness_json.as_deref(),
    };
    // 10B: an invalidated read keeps the refusal a delivery would have recorded, so the
    // delivery record explains itself instead of ending denied with no reason.
    let (refusal, failure) = match closure {
        Some(Closure::Invalidated { failure, .. }) => (Some(UpstreamRefusal::Rejected), Some(failure)),
        Some(Closure::Superseded(_)) | None => (refusal, failure),
    };
    let refusal = refusal
        .map(|fault| serde_json::to_string(&fault))
        .transpose()?;
    let changed = transaction.execute(
        "UPDATE effect_delivery SET lease_until=?,dispatch_seq=?,refusal=?,failure=?,witness=?
         WHERE run=? AND id=?",
        params![
            lease_until,
            dispatch_seq,
            refusal,
            failure,
            witness,
            previous.run,
            previous.id
        ],
    )?;
    ensure!(changed == 1, "effect_delivery_projection_missing");
    if let Some(resolution) = resolution {
        let changed = transaction.execute(
            "UPDATE file_actions SET output=? WHERE run=? AND id=?",
            params![
                serde_json::to_string(&resolution.output)?,
                previous.run,
                previous.id
            ],
        )?;
        ensure!(changed == 1, "file_action_projection_missing");
    }
    Ok(cursor)
}

pub(super) fn record_witness(
    transaction: &Transaction,
    effect: &FileEffect,
    witness: &FileWitness,
) -> Result<()> {
    let encoded = serde_json::to_string(&VersionedWitness {
        schema_version: 1,
        file: *witness,
    })?;
    let changed = transaction.execute(
        "UPDATE effect_delivery SET witness=?
         WHERE run=? AND id=? AND dispatch_seq=? AND witness IS NULL
         AND EXISTS(SELECT 1 FROM effects WHERE run=? AND id=? AND cursor=? AND phase=?)",
        params![
            encoded,
            effect.run,
            effect.id,
            effect.attempt()?.dispatch_seq,
            effect.run,
            effect.id,
            effect.cursor,
            EffectPhase::Dispatching.as_str()
        ],
    )?;
    ensure!(changed == 1, "effect_witness_fence_changed");
    Ok(())
}

#[cfg(test)]
#[path = "owner_proposal_tests.rs"]
mod owner_proposal_tests;
