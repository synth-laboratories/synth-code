//! Session approval grants (SYN-6659).
//!
//! The owner can widen one approval into a rule for the rest of this runtime process: approve
//! every later card from the same tool, or every card. The rule lives here, in the runtime (the
//! server), so the owner terminal, MCP clients and a runtime with no client attached all apply
//! and see the same rule. It is kept in memory, because it ends with the process (idle exit,
//! stop or crash), and journaled when set and cleared, so every client's event feed shows it.
//! A grant left open by an earlier process is closed with reason `restart` at startup.
//!
//! A grant approves only cards still awaiting their first decision (`proposed`). A card whose
//! apply already failed waits for the owner: a grant never retries it. Grant approvals name the
//! actor `session_grant`. Every read of the in-memory rules happens on the journal writer, in
//! the same order as set and clear, so a cleared grant never approves. Model:
//! `model/ApprovalGrants.tla`.

use crate::domain_refusal::DomainRefusalCode;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use std::collections::HashMap;
use std::sync::{Mutex, MutexGuard, OnceLock};
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) const GRANT_SET: &str = "approval.grant.set";
pub(crate) const GRANT_CLEARED: &str = "approval.grant.cleared";
/// The decision actor on an approval a grant made.
#[cfg(any(test, not(feature = "public-edition")))]
pub(crate) const GRANT_ACTOR: &str = "session_grant";

/// What one owner approval also allows for the rest of this runtime process.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum ApprovalScope {
    /// This card only.
    #[default]
    Once,
    /// Every later card from the same tool.
    Tool,
    /// Every later card.
    All,
}

/// Which cards a grant approves.
#[derive(Clone, Debug, Deserialize, Serialize, Eq, PartialEq)]
#[serde(tag = "rule", rename_all = "snake_case")]
pub(crate) enum Rule {
    Tool { tool: String },
    All,
}

#[cfg(any(test, not(feature = "public-edition")))]
impl Rule {
    fn covers(&self, tool: &str) -> bool {
        match self {
            Self::All => true,
            Self::Tool { tool: granted } => granted == tool,
        }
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
    cleared: usize,
    seq: Option<u64>,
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

/// The grants in force for `run`, oldest first.
pub(crate) fn active(run: &str) -> Vec<ActiveGrant> {
    grants().get(run).cloned().unwrap_or_default()
}

/// A grant recorded in an open transaction; [`activate`] it once that transaction commits.
pub(crate) struct Recorded {
    grant: ActiveGrant,
}

impl Recorded {
    pub(crate) fn view(&self) -> &ActiveGrant {
        &self.grant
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
    if scope == ApprovalScope::Once {
        return Ok(None);
    }
    ensure!(
        cfg!(not(feature = "public-edition")),
        DomainRefusalCode::ApprovalGrantUnavailable.required(Some(run), "edition_allows_approval_grants")
    );
    let tool = tool_of(tx, run, effect)?;
    let rule = match scope {
        ApprovalScope::Tool => Rule::Tool { tool },
        ApprovalScope::All | ApprovalScope::Once => Rule::All,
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
    Ok(Some(Recorded {
        grant: ActiveGrant { seq: u64::try_from(seq)?, rule, effect: effect.to_owned() },
    }))
}

/// Put a committed grant in force.
pub(crate) fn activate(run: &str, recorded: Recorded) {
    grants().entry(run.to_owned()).or_default().push(recorded.grant);
}

/// Record that the owner ended every grant for `run`, in the command's transaction. Call
/// [`deactivate`] once it commits.
pub(crate) fn clear(tx: &Transaction, run: &str) -> Result<Cleared> {
    let ended: Vec<u64> = active(run).iter().map(|grant| grant.seq).collect();
    let Some(&last) = ended.last() else {
        return Ok(Cleared { cleared: 0, seq: None });
    };
    let cleared = ended.len();
    let seq = crate::journal::append_explicit(
        tx,
        run,
        GRANT_CLEARED,
        i64::try_from(last)?,
        GrantCleared { instance: instance(), reason: ClearReason::Owner, grants: ended },
        owner_fact(run, CauseRef::System("approval_grants_clear")),
    )?;
    Ok(Cleared { cleared, seq: Some(u64::try_from(seq)?) })
}

/// End every grant for `run` in memory, after [`clear`] committed.
pub(crate) fn deactivate(run: &str) {
    grants().remove(run);
}

/// At startup: close every grant an earlier process left open, so clients reading the feed see
/// it end. No grant from another process is honored either way.
pub(crate) fn close_stale(db: &mut Connection) -> Result<()> {
    let open: Vec<(String, String, Vec<u64>)> = {
        let mut statement = db.prepare(
            "SELECT s.run, json_extract(s.payload,'$.instance'), json_group_array(s.seq)
             FROM events s
             WHERE s.kind=?1 AND json_extract(s.payload,'$.instance')<>?3 AND NOT EXISTS(
                 SELECT 1 FROM events c WHERE c.run=s.run AND c.kind=?2 AND c.seq>s.seq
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
        crate::journal::append_explicit(
            &tx,
            &run,
            GRANT_CLEARED,
            i64::try_from(last)?,
            GrantCleared { instance: &stale, reason: ClearReason::Restart, grants: ended },
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("approval_grants_restart"),
                subject: SubjectId::Run(&run),
                turn: None,
                kind_version: 1,
            },
        )?;
    }
    tx.commit()?;
    Ok(())
}

/// Approve, in one transaction, every card the grants for `run` cover that still awaits its
/// first decision; `only` limits it to those effects. Returns the approved effects, in proposal
/// order, for the caller to execute after the commit.
#[cfg(not(feature = "public-edition"))]
pub(crate) fn approve_covered(db: &mut Connection, run: &str, only: Option<&[String]>) -> Result<Vec<String>> {
    let rules = active(run);
    if rules.is_empty() {
        return Ok(Vec::new());
    }
    let tx = db.transaction()?;
    let mut approved = Vec::new();
    for (effect, tool) in proposed(&tx, run)? {
        if only.is_some_and(|only| !only.contains(&effect)) {
            continue;
        }
        if rules.iter().any(|grant| grant.rule.covers(&tool))
            && crate::effect_delivery::approve_granted(&tx, run, &effect)?
        {
            approved.push(effect);
        }
    }
    tx.commit()?;
    Ok(approved)
}

/// Apply the grants to a step turn's cards before it parks for the owner. Returns whether any
/// card was approved and applied, so the turn steps again instead of parking.
#[cfg(not(feature = "public-edition"))]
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
#[cfg(not(feature = "public-edition"))]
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
#[cfg(not(feature = "public-edition"))]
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
