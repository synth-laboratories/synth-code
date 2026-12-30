//! Session approval grants (SYN-6659) and standing approvals (SUB-583).
//!
//! The owner can widen one approval into a rule. A standing approval approves later cards from
//! the same tool for [`STANDING_APPROVAL_SECONDS`], only the cards [`standing`] allows, which also
//! holds the edition decision, and only from the agents [`holder`] says it covers. The beta's
//! `all` grant approves every card and belongs to the auto-approve mode the public edition does not
//! have. The rule lives here, in the runtime (the server), so the owner terminal, MCP clients and
//! a runtime with no client attached all apply and see the same rule. It is kept in memory, because it
//! ends with the process (idle exit, stop or crash), and journaled when set and cleared, so every
//! client's event feed shows it. A grant left open by an earlier process is closed with reason
//! `restart` at startup.
//!
//! A grant approves only cards still awaiting their first decision (`proposed`). A card whose
//! apply already failed waits for the owner: a grant never retries it. Grant approvals name the
//! actor `session_grant`, the agent that asked and the grant. Every read of the in-memory
//! rules happens on the journal writer, in the same order as set and clear, so a cleared grant never
//! approves. Model: `model/ApprovalGrants.tla`.

use crate::domain_refusal::DomainRefusalCode;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, Row, RowKind};
use anyhow::{Context, Result, ensure};
use engine_core::limits::STANDING_APPROVAL_SECONDS;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) mod holder;
mod project_files;
pub(crate) mod standing;
use holder::{Asker, Holder};
use standing::Standing;

pub(crate) const GRANT_SET: &str = "approval.grant.set";
pub(crate) const GRANT_CLEARED: &str = "approval.grant.cleared";
/// The decision actor on an approval a grant made.
pub(crate) const GRANT_ACTOR: &str = "session_grant";

/// What one owner approval also allows.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalScope {
    /// This card only.
    #[default]
    Once,
    /// Later cards from the same tool and the agents it covers, until the standing approval expires.
    Tool,
    /// Every later card for the rest of this runtime process (beta only).
    All,
}

/// Which cards a grant approves.
#[derive(Clone, Debug, Deserialize, Serialize, Eq, PartialEq)]
#[serde(tag = "rule", rename_all = "snake_case")]
pub(crate) enum Rule {
    /// A standing approval, given to the agent that asked. `expires_at` is in Unix seconds.
    Tool { tool: String, holder: Holder, expires_at: u64 },
    All,
}

impl Rule {
    fn held_by(&self, agent: &Holder, tool: &str) -> bool {
        matches!(self, Self::Tool { tool: granted, holder, .. } if granted == tool && holder == agent)
    }

    /// Whether this is a standing approval of `tool` that covers `asker`.
    fn stands_for(&self, asker: &Asker, tool: &str) -> bool {
        matches!(self, Self::Tool { tool: granted, holder, .. } if granted == tool && holder.covers(asker))
    }

    fn expired(&self, now: u64) -> bool {
        matches!(self, Self::Tool { expires_at, .. } if *expires_at <= now)
    }
}

/// A grant in force, as clients see it in `owner_view.approval_grants` and approve replies.
#[derive(Clone, Debug, Serialize)]
pub(crate) struct ActiveGrant {
    /// The `approval.grant.set` fact.
    seq: u64,
    #[serde(flatten)]
    rule: Rule,
    /// The card whose approval set it.
    effect: String,
}

#[derive(Deserialize, Serialize)]
struct GrantSet<'a> {
    #[serde(flatten)]
    rule: Rule,
    effect: &'a str,
    instance: &'a str,
}

#[derive(Clone, Copy, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum ClearReason {
    Owner,
    Expired,
    Restart,
}

#[derive(Serialize)]
struct GrantCleared<'a> {
    instance: &'a str,
    reason: ClearReason,
    /// The `approval.grant.set` facts this ends.
    grants: Vec<u64>,
}

/// The reply to `clear_grants`.
#[derive(Serialize)]
pub(crate) struct Cleared {
    /// Grants this command ended; one that had already expired is not counted.
    cleared: usize,
    seq: Option<u64>,
    #[serde(skip)]
    ended: Vec<u64>,
}

/// Whose card a grant approved, and which grant: the approval's fact records both.
#[derive(Clone, Copy)]
pub(crate) struct Granted<'a> {
    pub(crate) asker: &'a Asker,
    /// The `approval.grant.set` fact.
    pub(crate) grant: u64,
}

/// This process's identity in grant facts. No other process honors a grant it recorded.
fn instance() -> &'static str {
    static INSTANCE: OnceLock<String> = OnceLock::new();
    INSTANCE.get_or_init(|| {
        let nanos = SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |since| since.as_nanos());
        format!("{}-{nanos}", std::process::id())
    })
}

fn grants() -> MutexGuard<'static, HashMap<String, Vec<ActiveGrant>>> {
    static GRANTS: OnceLock<Mutex<HashMap<String, Vec<ActiveGrant>>>> = OnceLock::new();
    GRANTS
        .get_or_init(Mutex::default)
        .lock()
        .unwrap_or_else(std::sync::PoisonError::into_inner)
}

fn now() -> Result<u64> {
    Ok(SystemTime::now().duration_since(UNIX_EPOCH).context("clock_before_unix_epoch")?.as_secs())
}

/// The grants of `run` in force at `now`, and the ones that have expired, oldest first.
fn split(run: &str, now: u64) -> (Vec<ActiveGrant>, Vec<ActiveGrant>) {
    let held = grants().get(run).cloned().unwrap_or_default();
    held.into_iter().partition(|grant| !grant.rule.expired(now))
}

/// The grants in force for `run`, oldest first.
pub(crate) fn active(run: &str) -> Result<Vec<ActiveGrant>> {
    Ok(split(run, now()?).0)
}

/// How many grants are in force, in every session of this runtime.
pub(crate) fn in_force() -> Result<usize> {
    let now = now()?;
    Ok(grants().values().flatten().filter(|grant| !grant.rule.expired(now)).count())
}

/// The grant an approval set, once its transaction commits; [`activate`] it then.
pub(crate) enum Recorded {
    New(ActiveGrant),
    /// The agent already had a standing approval for the tool: it keeps its own expiry.
    InForce(ActiveGrant),
}

impl Recorded {
    pub(crate) fn view(&self) -> &ActiveGrant {
        match self {
            Self::New(grant) | Self::InForce(grant) => grant,
        }
    }
}

/// Record the grant an approval of `effect` with `scope` sets, in the approval's transaction.
/// `Once` records nothing. The caller has already checked the digest and approved the card, so
/// a stale or denied card never sets a grant.
pub(crate) fn record(
    tx: &Transaction,
    run: &str,
    effect: &str,
    scope: ApprovalScope,
) -> Result<Option<Recorded>> {
    record_at(tx, run, effect, scope, now()?)
}

fn record_at(
    tx: &Transaction,
    run: &str,
    effect: &str,
    scope: ApprovalScope,
    now: u64,
) -> Result<Option<Recorded>> {
    let rule = match scope {
        ApprovalScope::Once => return Ok(None),
        ApprovalScope::Tool => {
            let asker = holder::of(tx, run, effect)?;
            let standing = standing::of(tx, run, effect, &asker)?;
            if let Some(check) = standing.failed_check() {
                let code = match standing {
                    Standing::EditionExcluded => DomainRefusalCode::ApprovalGrantUnavailable,
                    _ => DomainRefusalCode::StandingApprovalRefused,
                };
                return Err(code.required(Some(run), check).into());
            }
            let Asker::Agent(holder) = asker else {
                let code = DomainRefusalCode::StandingApprovalRefused;
                return Err(code.required(Some(run), standing::PLACE_CHECK).into());
            };
            let tool = tool_of(tx, run, effect)?;
            let held = split(run, now).0.into_iter().find(|grant| grant.rule.held_by(&holder, &tool));
            if let Some(held) = held {
                return Ok(Some(Recorded::InForce(held)));
            }
            Rule::Tool { tool, holder, expires_at: now.saturating_add(STANDING_APPROVAL_SECONDS) }
        }
        ApprovalScope::All => {
            ensure!(
                cfg!(not(feature = "public-edition")),
                DomainRefusalCode::ApprovalGrantUnavailable.required(Some(run), standing::EDITION_CHECK)
            );
            ensure!(
                !standing::index_purchase(tx, run, effect)?,
                DomainRefusalCode::StandingApprovalRefused.required(Some(run), "card_spends_nothing")
            );
            Rule::All
        }
    };
    let cause = effect_cursor(tx, run)?;
    let seq = crate::journal::append_explicit(
        tx,
        run,
        GRANT_SET,
        cause,
        GrantSet { rule: rule.clone(), effect, instance: instance() },
        owner_fact(run, CauseRef::Effect(effect)),
    )?;
    Ok(Some(Recorded::New(ActiveGrant { seq: u64::try_from(seq)?, rule, effect: effect.to_owned() })))
}

/// Put a committed grant in force.
pub(crate) fn activate(run: &str, recorded: Recorded) {
    if let Recorded::New(grant) = recorded {
        grants().entry(run.to_owned()).or_default().push(grant);
    }
}

/// Record that the owner ended grant `only`, or every grant for `run` when it names none, in the
/// command's transaction. Call [`deactivate`] with the reply once it commits.
pub(crate) fn clear(tx: &Transaction, run: &str, only: Option<u64>) -> Result<Cleared> {
    clear_at(tx, run, only, now()?)
}

fn clear_at(tx: &Transaction, run: &str, only: Option<u64>, now: u64) -> Result<Cleared> {
    let (live, expired) = split(run, now);
    let mut ended = close_expired(tx, run, &expired)?;
    let owner: Vec<u64> =
        live.iter().map(|grant| grant.seq).filter(|seq| only.is_none_or(|only| only == *seq)).collect();
    ensure!(
        only.is_none() || !owner.is_empty(),
        DomainRefusalCode::ApprovalGrantNotInForce.required(Some(run), "approval_grant_in_force")
    );
    let Some(&last) = owner.last() else {
        return Ok(Cleared { cleared: 0, seq: None, ended });
    };
    let cleared = owner.len();
    ended.extend(&owner);
    let seq = crate::journal::append_explicit(
        tx,
        run,
        GRANT_CLEARED,
        i64::try_from(last)?,
        GrantCleared { instance: instance(), reason: ClearReason::Owner, grants: owner },
        owner_fact(run, CauseRef::System("approval_grants_clear")),
    )?;
    Ok(Cleared { cleared, seq: Some(u64::try_from(seq)?), ended })
}

/// End the grants a committed [`clear`] recorded.
pub(crate) fn deactivate(run: &str, cleared: &Cleared) {
    forget(run, &cleared.ended);
}

fn forget(run: &str, ended: &[u64]) {
    let mut grants = grants();
    if let Some(held) = grants.get_mut(run) {
        held.retain(|grant| !ended.contains(&grant.seq));
        if held.is_empty() {
            grants.remove(run);
        }
    }
}

/// Record that standing approvals ran out, in the caller's transaction; [`forget`] them after it.
fn close_expired(tx: &Transaction, run: &str, expired: &[ActiveGrant]) -> Result<Vec<u64>> {
    let ended: Vec<u64> = expired.iter().map(|grant| grant.seq).collect();
    if let Some(&last) = ended.last() {
        crate::journal::append_explicit(
            tx,
            run,
            GRANT_CLEARED,
            i64::try_from(last)?,
            GrantCleared { instance: instance(), reason: ClearReason::Expired, grants: ended.clone() },
            engine_fact(run, "approval_grants_expired"),
        )?;
    }
    Ok(ended)
}

/// At startup: close every grant an earlier process left open, so clients reading the feed see
/// it end. No grant from another process is honored either way.
pub(crate) fn close_stale(db: &mut Connection) -> Result<()> {
    let open: Vec<(String, String, Vec<u64>)> = {
        let mut statement = db.prepare(
            "SELECT s.run, json_extract(s.payload,'$.instance'), json_group_array(s.seq)
             FROM events s
             WHERE s.kind=?1 AND json_valid(s.payload) AND json_extract(s.payload,'$.instance')<>?3 AND NOT EXISTS(
                 SELECT 1 FROM events c WHERE c.run=s.run AND c.kind=?2 AND c.seq>s.seq AND json_valid(c.payload)
                   AND json_extract(c.payload,'$.instance')=json_extract(s.payload,'$.instance'))
             GROUP BY s.run, json_extract(s.payload,'$.instance')",
        )?;
        statement
            .query_map(params![GRANT_SET, GRANT_CLEARED, instance()], |row| {
                Ok((row.get(0)?, row.get(1)?, row.get::<_, String>(2)?))
            })?
            .map(|row| {
                let (run, stale, seqs) = row?;
                Ok((run, stale, serde_json::from_str::<Vec<u64>>(&seqs)?))
            })
            .collect::<Result<_>>()?
    };
    if open.is_empty() {
        return Ok(());
    }
    let tx = db.transaction()?;
    for (run, stale, mut ended) in open {
        ended.sort_unstable();
        let last = *ended.last().unwrap_or(&0);
        set_aside::guard(&tx, Row::new(RowKind::ApprovalGrants, &run, &stale), set_aside::now_ms(), || {
            crate::journal::append_explicit(
                &tx,
                &run,
                GRANT_CLEARED,
                i64::try_from(last)?,
                GrantCleared { instance: &stale, reason: ClearReason::Restart, grants: ended },
                engine_fact(&run, "approval_grants_restart"),
            )
        })?;
    }
    tx.commit()?;
    Ok(())
}

/// Approve, in one transaction, every card the grants for `run` cover that still awaits its
/// first decision; `only` limits it to those effects. Returns the approved effects, in proposal
/// order, for the caller to execute after the commit.
pub(crate) fn approve_covered(db: &mut Connection, run: &str, only: Option<&[String]>) -> Result<Vec<String>> {
    approve_covered_at(db, run, only, now()?)
}

fn approve_covered_at(db: &mut Connection, run: &str, only: Option<&[String]>, now: u64) -> Result<Vec<String>> {
    let (live, expired) = split(run, now);
    if live.is_empty() && expired.is_empty() {
        return Ok(Vec::new());
    }
    let tx = db.transaction()?;
    let ended = close_expired(&tx, run, &expired)?;
    let mut approved = Vec::new();
    for (effect, tool) in proposed(&tx, run)? {
        if only.is_some_and(|only| !only.contains(&effect)) {
            continue;
        }
        let asker = holder::of(&tx, run, &effect)?;
        let Some(grant) = covering(&tx, run, &effect, &tool, &asker, &live)? else { continue };
        if set_before_a_limited_turn(&tx, run, &effect, grant)? {
            continue;
        }
        if crate::effect_delivery::approve_granted(&tx, run, &effect, Granted { asker: &asker, grant })? {
            approved.push(effect);
        }
    }
    tx.commit()?;
    forget(run, &ended);
    Ok(approved)
}

/// Whether `grant` was set before the turn that proposed `effect` began, and a Manager message
/// started that turn: an earlier approval does not reach into it. One the owner gives during it does.
fn set_before_a_limited_turn(db: &Connection, run: &str, effect: &str, grant: u64) -> Result<bool> {
    let turn: Option<(String, i64)> = db
        .query_row(
            "SELECT c.turn, r.seq FROM turn_step_calls c JOIN events r ON r.run=c.run
                 AND r.kind='turn.reserved' AND json_extract(r.payload,'$.id')=c.turn
             WHERE c.run=?1 AND c.effect_id=?2 ORDER BY r.seq DESC LIMIT 1",
            params![run, effect],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((turn, began)) = turn else { return Ok(false) };
    Ok(i64::try_from(grant)? < began && crate::wakes::core_manager::limits_reach(db, run, &turn)?)
}

/// The grant among `live` that decides the card `effect`: a standing approval that covers `asker`
/// and that the card allows, else the beta's grant for every card. That one does not answer the command of a
/// subagent, or of an agent whose place is not known: such a card names the agent and waits for the owner.
fn covering(
    db: &Connection,
    run: &str,
    effect: &str,
    tool: &str,
    asker: &Asker,
    live: &[ActiveGrant],
) -> Result<Option<u64>> {
    // Its yes is for one payer and one price: no standing yes, not even one for everything, stands for it.
    if crate::swarms::is_swarm_tool(tool) {
        return Ok(None);
    }
    if let Some(grant) = live.iter().find(|grant| grant.rule.stands_for(asker, tool))
        && standing::of(db, run, effect, asker)? == Standing::Allowed
    {
        return Ok(Some(grant.seq));
    }
    if tool == crate::command_run::TOOL && !asker.is_core_or_beside() {
        return Ok(None);
    }
    Ok(live.iter().find(|grant| grant.rule == Rule::All).map(|grant| grant.seq))
}

/// Apply the grants to a step turn's cards before it parks for the owner. Returns whether any
/// card was approved and applied, so the turn steps again instead of parking.
pub(crate) async fn apply_in_turn<J: crate::step_loop::StepJournal>(
    journal: &J,
    run: &str,
    effect_ids: &[String],
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<bool> {
    let owned_run = run.to_owned();
    let only = effect_ids.to_vec();
    let approved = journal
        .transact(move |db| approve_covered(db, &owned_run, Some(&only)))
        .await?;
    for effect in &approved {
        if cancelled() {
            break;
        }
        journal.execute_effect(run, effect).await?;
    }
    Ok(!approved.is_empty())
}

static DRAIN: OnceLock<tokio::sync::mpsc::UnboundedSender<String>> = OnceLock::new();

/// Start the task that applies grants to cards no turn is waiting to apply: cards queued when a
/// grant is set, and cards the owner proposes. A parked turn whose card it applies is woken by
/// the execute, as for an owner approval.
pub(crate) fn install(journal: crate::journal_actor::Journal) -> Result<()> {
    use crate::step_loop::StepJournal;
    let (sender, mut runs) = tokio::sync::mpsc::unbounded_channel::<String>();
    DRAIN
        .set(sender)
        .map_err(|_| anyhow::anyhow!("approval_grants_drain_already_installed"))?;
    tokio::spawn(async move {
        while let Some(run) = runs.recv().await {
            let owned = run.clone();
            let approved = match journal.transact(move |db| approve_covered(db, &owned, None)).await {
                Ok(approved) => approved,
                Err(error) => {
                    eprintln!("approval_grants_drain_failed run={run}: {error:#}");
                    continue;
                }
            };
            for effect in approved {
                if let Err(error) = journal.execute_effect(&run, &effect).await {
                    eprintln!("approval_grants_apply_failed run={run} effect={effect}: {error:#}");
                }
            }
        }
    });
    Ok(())
}

/// Ask the drain task to apply `run`'s grants. Before [`install`] (tests) nothing runs.
pub(crate) fn nudge(run: &str) {
    if grants().get(run).is_none_or(Vec::is_empty) {
        return;
    }
    if let Some(drain) = DRAIN.get() {
        let _ = drain.send(run.to_owned());
    }
}

fn owner_fact<'a>(run: &'a str, cause: CauseRef<'a>) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Owner,
        cause,
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    }
}

fn engine_fact<'a>(run: &'a str, cause: &'static str) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System(cause),
        subject: SubjectId::Run(run),
        turn: None,
        kind_version: 1,
    }
}

/// The tool a card came from: the step call's tool, or `owner_edit` / `turn_edit` when no step
/// call proposed it (as `owner_view.pending_effects` names it).
fn tool_of(db: &Connection, run: &str, effect: &str) -> Result<String> {
    let tool: Option<String> = db
        .query_row(
            "SELECT COALESCE(c.name,CASE WHEN d.turn IS NULL THEN 'owner_edit' ELSE 'turn_edit' END)
             FROM effect_delivery d
             LEFT JOIN turn_step_calls c ON c.run=d.run AND c.effect_id=d.id
             WHERE d.run=?1 AND d.id=?2",
            params![run, effect],
            |row| row.get(0),
        )
        .optional()?;
    tool.ok_or_else(|| DomainRefusalCode::UnknownEffect.required(Some(run), "effect_exists").into())
}

fn effect_cursor(db: &Connection, run: &str) -> Result<i64> {
    // The approval this grant widens was just appended: the run's latest fact.
    Ok(db.query_row("SELECT COALESCE(MAX(seq),1) FROM events WHERE run=?1", [run], |row| row.get(0))?)
}

/// Cards awaiting their first decision, with their tool, in proposal order.
fn proposed(db: &Connection, run: &str) -> Result<Vec<(String, String)>> {
    let mut statement = db.prepare(
        "SELECT e.id,
                COALESCE(c.name,CASE WHEN d.turn IS NULL THEN 'owner_edit' ELSE 'turn_edit' END)
         FROM effects e JOIN effect_delivery d USING(run,id)
         LEFT JOIN turn_step_calls c ON c.run=e.run AND c.effect_id=e.id
         WHERE e.run=?1 AND e.phase=?2 ORDER BY d.origin_seq",
    )?;
    let rows = statement
        .query_map(
            params![run, engine_core::lifecycle::EffectPhase::Proposed.as_str()],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?
        .collect::<rusqlite::Result<_>>()?;
    Ok(rows)
}

#[cfg(test)]
#[path = "approval_grants_tests.rs"]
mod tests;
