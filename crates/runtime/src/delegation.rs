//! `delegate_subagents`: a stepped agent opens subagent nodes whose first turns the
//! supervisor runs as Temper-stepped delegate turns (SYN-6436).
//!
//! The call commits with its step: `dispatch_calls` records the call's output in the
//! same transaction, so a crash keeps every opened node and the output, or neither,
//! and a settled call is never redispatched. A refused batch opens nothing.
//!
//! Results reach the parent when a delegated node closes (its turn settles, or it is
//! closed or cancelled): an `agent.message` fact queues the result in the parent's
//! inbox, and once the parent has no delegated subagent left open the engine wakes it.
//! Delivery runs under `messaging::checked`: a full mailbox is recorded as
//! `agent.message_refused` and never fails the child's settlement. The wakes journal
//! (SIDE_AGENTS_SPEC §2) replaces this interim path.
//!
//! A result that settles while the parent's turn keeps stepping is delivered at the
//! parent's next step boundary (`step_inbox`). When that delivery leaves the parent's
//! mailbox empty, the same request transaction retires the parent's pending delegation
//! wake ([`retire_delivered_wake`]), so no turn opens with nothing to deliver.

use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::json;

use crate::{
    advice::{facts::wake_schedule, jobs},
    domain_refusal::DomainRefusalCode as Code,
    effect_refusal::EffectRefusal,
    fault::{Refusal, RefusalCode},
    journal::append_explicit,
    node_actor::{MailboxMessage, NodeActor},
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    temper_config::{self, RoleClass},
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused_with},
    settlement_cause::{Left, SettlementCause},
    topology::{self, DelegatedBy, NodePhase},
    turn_actor::JobPhase,
    turn_steps::StepKey,
};

/// A settled subagent node result and mailbox delivery summary are bounded at 8 KiB.
pub(crate) const RESULT_BYTES: usize = engine_core::limits::DELEGATION_RESULT_BYTES_MAX;
const SAVEPOINT: &str = "delegate_subagents";
pub(crate) const REFUSED: &str = "delegation.refused";
/// One call's batch bound; equals `DELEGATE_SCHEMA` `maxItems`.
const BATCH_MAX: u64 = 8;
/// Id prefix of the engine wake that follows a parent's settled delegations.
const WAKE_PREFIX: &str = "delegation-";

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct DelegateArgs {
    assignments: Vec<Assignment>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Assignment {
    id: String,
    goal: String,
    #[serde(default)]
    description: Option<String>,
}

#[derive(Serialize)]
struct DelegateOutput {
    assignments: Vec<topology::OpenedNode>,
}

#[derive(Serialize)]
pub(crate) struct CompletedResult {
    node: String,
    result: String,
}

/// Recover one batch of completed results for a new owner turn. Pending reports
/// still arrive through the inbox, including when their delivery spans steps.
pub(crate) fn recent_completed_results(tx: &Transaction, run: &str, parent: &str) -> Result<Vec<CompletedResult>> {
    let mut statement = tx.prepare(
        "SELECT n.id,n.result FROM nodes n JOIN node_assignments a ON a.run=n.run AND a.node=n.id
         WHERE n.run=?1 AND n.parent=?2 AND n.state=?3 AND n.result<>''
           AND NOT EXISTS (
             SELECT 1 FROM inbox i JOIN events e ON e.run=i.run AND e.seq=i.seq
             WHERE i.run=n.run AND i.recipient=n.parent AND i.consumed IS NULL
               AND e.kind='agent.message' AND json_extract(e.payload,'$.from')=n.id
           )
         ORDER BY n.opened DESC LIMIT ?4",
    )?;
    Ok(statement
        .query_map(params![run, parent, NodePhase::Complete.as_str(), BATCH_MAX], |row| {
            Ok(CompletedResult { node: row.get(0)?, result: row.get(1)? })
        })?
        .collect::<rusqlite::Result<_>>()?)
}

/// Open one subagent per assignment under the calling agent, within the operator's limits.
pub(crate) fn delegate(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    args: DelegateArgs,
) -> Result<ToolDispatch> {
    let run = step.run;
    let requested = args.assignments.len() as u64;
    if !(1..=BATCH_MAX).contains(&requested) {
        return capacity_refusal(tx, step, call, CapacityScope::Batch, BATCH_MAX, requested, None);
    }
    let config = temper_config::load(tx)?;
    let Some(class) = parent_class(tx, run, step.actor)? else {
        // A side agent never delegates: its limit is zero open subagents.
        return capacity_refusal(tx, step, call, CapacityScope::Concurrent, 0, requested, None);
    };
    let base_limits = config.delegation(class)?;
    let limits = if matches!(class, RoleClass::Core) {
        crate::capacity::effective_core_delegation(tx, run, base_limits)?
    } else {
        base_limits
    };
    if let Some(max_turns) = limits.max_turns {
        let turns: u64 = tx.query_row(
            "SELECT count(*) FROM module_jobs WHERE run=? AND role=?",
            params![run, step.actor],
            |row| row.get(0),
        )?;
        let limit = u64::from(max_turns);
        if turns > limit {
            return capacity_refusal(tx, step, call, CapacityScope::Turns, limit, requested, Some(turns));
        }
    }
    // Only subagents this caller delegated count: owner-spawned nodes have their own lifecycle.
    let open: u64 = tx.query_row(
        "SELECT count(*) FROM nodes n JOIN node_assignments a ON a.run=n.run AND a.node=n.id
         WHERE n.run=? AND n.parent=? AND n.state=?",
        params![run, step.actor, NodePhase::Open.as_str()],
        |row| row.get(0),
    )?;
    if open + requested > limits.concurrent {
        return capacity_refusal(
            tx, step, call, CapacityScope::Concurrent, limits.concurrent, requested, Some(open),
        );
    }
    if let Some(per_run) = limits.per_run {
        let delegated: u64 = tx.query_row(
            "SELECT count(*) FROM node_assignments a JOIN nodes n ON n.run=a.run AND n.id=a.node
             WHERE a.run=? AND n.parent=?",
            params![run, step.actor],
            |row| row.get(0),
        )?;
        if delegated + requested > per_run {
            return capacity_refusal(
                tx, step, call, CapacityScope::PerRun, per_run, requested, Some(delegated),
            );
        }
    }
    let profile: String = tx.query_row(
        "SELECT revision FROM jobs WHERE run=? AND id=?",
        params![run, step.turn],
        |row| row.get(0),
    )?;
    let base_by = DelegatedBy {
        turn: step.turn,
        tool_id: call.call_id,
        parent_tool_id: None,
        cause: step.cause,
        profile: &profile,
        index: 0,
    };
    tx.execute(&format!("SAVEPOINT {SAVEPOINT}"), [])?;
    let mut assignments = Vec::with_capacity(args.assignments.len());
    let mut failure = None;
    for (index, assignment) in args.assignments.iter().enumerate() {
        let by = DelegatedBy { index, ..base_by };
        match topology::delegate(tx, run, step.actor, &assignment.id, &assignment.goal, by) {
            Ok(opened) => {
                let _ = crate::agent_tools::save_subagent_description(
                    tx,
                    run,
                    &assignment.id,
                    assignment.description.as_deref(),
                )?;
                assignments.push(opened);
            }
            Err(error) => {
                failure = Some((index, assignment.id.as_str(), error));
                break;
            }
        }
    }
    match failure {
        None => {
            tx.execute(&format!("RELEASE {SAVEPOINT}"), [])?;
            complete(&DelegateOutput { assignments })
        }
        Some((index, node_id, error)) => {
            // Keep the cause: a failed rollback is context, not the error the caller sees.
            let undone = tx.execute(&format!("ROLLBACK TO {SAVEPOINT}"), [])
                .and_then(|_| tx.execute(&format!("RELEASE {SAVEPOINT}"), []));
            if let Err(rollback) = undone {
                return Err(error.context(format!("delegate_rollback_failed: {rollback}")));
            }
            if error
                .downcast_ref::<Refusal>()
                .is_some_and(|refusal| refusal.code == RefusalCode::Domain(Code::NodeIdentityConflict))
            {
                return Ok(refused_with(
                    ToolRefusalCode::Domain(Code::NodeIdentityConflict),
                    EffectRefusal {
                        code: Code::NodeIdentityConflict.name().to_owned(),
                        stage: "delegate_subagents".to_owned(),
                        cause: topology::identity_conflict_cause(node_id, index),
                    },
                ));
            }
            Err(error)
        }
    }
}

#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum CapacityScope {
    PerRun,
    Concurrent,
    Turns,
    Batch,
}

#[derive(Serialize)]
struct CapacityRefusal<'a> {
    code: &'static str,
    parent: &'a str,
    scope: CapacityScope,
    limit: u64,
    requested: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    current: Option<u64>,
}

fn capacity_refusal(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    scope: CapacityScope,
    limit: u64,
    requested: u64,
    current: Option<u64>,
) -> Result<ToolDispatch> {
    let code = Code::AgentAssignmentLimit;
    let run = Some(step.run);
    let refusal = match scope {
        CapacityScope::PerRun => {
            code.limit(run, "run_subagents_lte", limit, current.unwrap_or(0) + requested)
        }
        CapacityScope::Concurrent => {
            code.limit(run, "open_subagents_lte", limit, current.unwrap_or(0) + requested)
        }
        CapacityScope::Turns => {
            code.limit(run, "subagent_turns_lte", limit, current.unwrap_or(0))
        }
        CapacityScope::Batch => code.range(run, "assignment_batch_size", 1, limit, requested),
    };
    // All capacity guards run before the assignment savepoint. The registry converts the
    // refusal into a settled tool output in this transaction, which rolls back both facts
    // if settlement fails. Replays dispatch only pending calls.
    append_explicit(
        tx,
        step.run,
        REFUSED,
        step.cause,
        CapacityRefusal { code: code.name(), parent: step.actor, scope, limit, requested, current },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Tool(call.call_id),
            subject: SubjectId::Tool(call.call_id),
            turn: Some(step.turn),
            kind_version: 1,
        },
    )?;
    Err(refusal.into())
}

/// The role class whose `[temper.roles.*]` limits apply to `actor`'s delegations; named
/// absence for a side agent, which has no delegation limits.
fn parent_class(tx: &Transaction, run: &str, actor: &str) -> Result<Option<RoleClass>> {
    match actor {
        "core" => return Ok(Some(RoleClass::Core)),
        "side" => return Ok(None),
        _ => (),
    }
    let kind: Option<String> = tx
        .query_row(
            "SELECT json_extract(input,'$[1]') FROM nodes WHERE run=? AND id=? AND state=?",
            params![run, actor, NodePhase::Open.as_str()],
            |row| row.get(0),
        )
        .optional()?;
    match kind.as_deref() {
        None => Err(Code::OpenAgentRequired.required(Some(run), "agent_open").into()),
        Some("subagent") => Ok(Some(RoleClass::Subagent)),
        Some(_) => Ok(None),
    }
}

/// A delegated subagent's node closed for `settlement`: queue its report to the parent
/// and, when that leaves the parent no delegated subagent open, wake the parent.
/// Never fails the caller's transaction for a delivery refusal.
pub(crate) fn report_settled(
    tx: &Transaction,
    run: &str,
    node: &str,
    turn: Option<&str>,
    seq: i64,
    settlement: SettlementCause,
    left: Left<'_>,
) -> Result<()> {
    let parent: String =
        tx.query_row("SELECT parent FROM nodes WHERE run=? AND id=?", params![run, node], |row| row.get(0))?;
    if parent == "side" || (parent != "core" && !is_open(tx, run, &parent)?) {
        return Ok(());
    }
    let text = bounded(&left.report(node, settlement));
    let mut payload = json!({
        "from": node,
        "to": parent,
        "summary": text,
        "mode": "queue",
        "settlement_cause": settlement,
        "status_label": settlement.label(),
    });
    if let Some(turn_id) = turn {
        payload["turn"] = json!(turn_id);
    }
    crate::messaging::checked(tx, run, node, seq, || {
        let message = append_explicit(
            tx,
            run,
            "agent.message",
            seq,
            payload,
            FactMetadata {
                actor: ActorRef::Agent(node),
                cause: CauseRef::Node(node),
                subject: SubjectId::Node(&parent),
                turn: None,
                kind_version: 1,
            },
        )?;
        NodeActor { run, id: &parent }.deliver(tx, message, MailboxMessage::Queue { text: &text })
    })?;
    // The wake is separate from the queue: a refused result still wakes the parent,
    // whose turn sees the `agent.message_refused` fact.
    if has_open_delegates(tx, run, &parent)? {
        return Ok(());
    }
    crate::messaging::checked(tx, run, node, seq, || wake_parent(tx, run, &parent, seq, None))
}

/// The identity of the turn that delegated the turn of KEY. None for a turn that nobody delegated.
pub(crate) fn started_by(db: &Connection, key: &StepKey<'_>) -> Result<Option<String>> {
    let turn = opened_by(db, key.run, key.turn)?;
    turn.map(|turn| StepKey { run: key.run, turn: &turn, step: 0 }.identity(db)).transpose()
}

/// The turn that delegated TURN.
pub(crate) fn opened_by(db: &Connection, run: &str, turn: &str) -> Result<Option<String>> {
    Ok(db
        .query_row(
            "SELECT json_extract(o.payload,'$.opened_by_turn') FROM node_assignments a
             JOIN nodes n ON n.run=a.run AND n.id=a.node
             JOIN events o ON o.run=n.run AND o.seq=n.opened WHERE a.run=? AND a.turn=?",
            params![run, turn],
            |row| row.get(0),
        )
        .optional()?
        .flatten())
}

/// Whether `node` was opened by a `delegate_subagents` call.
pub(crate) fn is_delegated(db: &Connection, run: &str, node: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM node_assignments WHERE run=? AND node=?)",
        params![run, node],
        |row| row.get(0),
    )?)
}

/// Refuse owner input that would wait for a delegated subagent's next turn. Its node closes when
/// its only turn settles, so the input would be accepted and then never read. A message to the
/// turn that runs is `steer`, which that turn reads at its next step (`step_steering`).
pub(crate) fn refuse_owner_input(db: &Connection, run: &str, node: &str, input: &str) -> Result<()> {
    ensure!(
        !is_delegated(db, run, node)?,
        Code::SubagentInputUnsupported
            .required(Some(run), "target_outlives_its_turn")
            .with_turn(input)
    );
    Ok(())
}

/// Refuse a message that arrived after a delegated subagent's only turn ended, with a code of its
/// own: the person learns that it had finished, not that something is wrong with the message.
pub(crate) fn refuse_finished(db: &Connection, run: &str, node: &str, turn: &str, phase: JobPhase) -> Result<()> {
    ensure!(
        !phase.is_settled() || !is_delegated(db, run, node)?,
        Code::SubagentFinished.required(Some(run), "subagent_turn_active").with_turn(turn)
    );
    Ok(())
}

/// An explicit close or cancel of a delegated node: a cancelled subagent reports like a
/// settled one; a completed close already queued its result, so only the wake is owed.
pub(crate) fn report_closed(tx: &Transaction, run: &str, node: &str, seq: i64, cancel: bool, result: &str) -> Result<()> {
    if !is_delegated(tx, run, node)? {
        return Ok(());
    }
    if cancel || result.is_empty() {
        let (settlement, left) = if cancel {
            // The text of a cancel is the note of whoever closed it, not the subagent's words.
            (SettlementCause::Cancelled, Left::Unfinished { said: "", fault: None })
        } else {
            (SettlementCause::Completed, Left::Answer(result))
        };
        return report_settled(tx, run, node, None, seq, settlement, left);
    }
    let parent: String =
        tx.query_row("SELECT parent FROM nodes WHERE run=? AND id=?", params![run, node], |row| row.get(0))?;
    if parent == "side" || (parent != "core" && !is_open(tx, run, &parent)?) || has_open_delegates(tx, run, &parent)? {
        return Ok(());
    }
    crate::messaging::checked(tx, run, node, seq, || wake_parent(tx, run, &parent, seq, None))
}

/// An engine-owned wake with the `monitor` origin (the settled-subagents wake the native
/// monitor used): no message re-authorization at claim, which the already-closed reporting
/// node would fail, and no composition-machine bookkeeping on finish.
/// `after_pause_of` is the parent's turn that a provider pause ended before it could use the results.
fn wake_parent(tx: &Transaction, run: &str, parent: &str, cause: i64, after_pause_of: Option<&str>) -> Result<()> {
    let waiting: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM module_jobs WHERE run=? AND role=? AND state=?)",
        params![run, parent, JobLifecycle::Ready.phase()],
        |row| row.get(0),
    )?;
    if waiting {
        // A ready turn for the parent will read the inbox; one wake is enough.
        return Ok(());
    }
    let (profile, _) = crate::profiles::load_active(tx, run)?;
    let id = format!("{WAKE_PREFIX}{cause}");
    let goal = "Your delegated subagents have settled. Answer the owner's request, shown under \
                Conversation so far, using their results, which are inline below under Delivered \
                messages (up to 8 per turn; later turns deliver the rest). The results are not \
                files to open, and no workspace exploration is needed unless the request itself \
                requires it. When a subagent did not finish, say which part is missing and why; \
                a part whose subagent the owner stopped is not yours to do.";
    let mut payload =
        json!({"origin":"monitor","role":parent,"id":id,"goal":goal,"source":cause,"profile":profile});
    if let Some(turn) = after_pause_of {
        payload["after_pause_of"] = json!(turn);
    }
    let wake = wake_schedule(
        tx,
        run,
        cause,
        &id,
        ActorRef::Engine,
        CauseRef::System("delegation_settled"),
        payload,
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?1,?2,?3,?4,?5,?6)",
        params![run, id, parent, wake, profile, JobLifecycle::Ready.phase()],
    )
    .context("delegation_wake_job")?;
    Ok(())
}

/// The provider paused before Core's `turn` could use its subagents' results: the results are unread
/// again and Core is owed another wake. Any other turn is left alone.
pub(crate) fn wake_again(tx: &Transaction, run: &str, turn: &str) -> Result<()> {
    let woken: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM module_jobs WHERE run=? AND id=? AND role='core' AND state=? AND substr(id,1,?)=?)",
        params![run, turn, JobLifecycle::Running.phase(), WAKE_PREFIX.len() as i64, WAKE_PREFIX],
        |row| row.get(0),
    )?;
    if !woken {
        return Ok(());
    }
    NodeActor { run, id: "core" }.give_back(tx, turn)?;
    let paused: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [run], |row| row.get(0))?;
    wake_parent(tx, run, "core", paused, Some(turn))
}

/// Core's delegation wake that waits, if any: the turn that it goes on from after a provider pause.
/// One that a restart paused is not meant: nothing of an earlier session starts without the owner's `/resume`.
pub(crate) fn waiting_wake(tx: &Transaction, run: &str) -> Result<Option<Option<String>>> {
    Ok(tx
        .query_row(
            "SELECT json_extract(e.payload,'$.after_pause_of') FROM module_jobs m
             JOIN events e ON e.run=m.run AND e.seq=m.cause
             WHERE m.run=?1 AND m.role='core' AND substr(m.id,1,?2)=?3 AND m.state IN (?4,?5)
             ORDER BY m.rowid LIMIT 1",
            params![
                run,
                WAKE_PREFIX.len() as i64,
                WAKE_PREFIX,
                JobLifecycle::Ready.phase(),
                engine_core::lifecycle::Wake::Blocked.phase(),
            ],
            |row| row.get(0),
        )
        .optional()?)
}

/// The owner changed the profile at `configured`, which withdrew the wakes scheduled under the old one.
/// Core is still owed the results of its subagents, now from the provider that the owner chose.
pub(crate) fn wake_under_profile(tx: &Transaction, run: &str, configured: i64, after_pause_of: Option<&str>) -> Result<()> {
    wake_parent(tx, run, "core", configured, after_pause_of)
}

/// Drop Core's Ready delegation wake `id` when another turn of Core has taken every result: the owner's
/// message went first after a provider pause, for one. Returns whether it was dropped.
pub(crate) fn drop_read_wake(db: &mut Connection, run: &str, id: &str, role: &str, scheduled: i64) -> Result<bool> {
    if role != "core" || !id.starts_with(WAKE_PREFIX) {
        return Ok(false);
    }
    let tx = db.transaction()?;
    let (reported, unread): (bool, bool) = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM inbox WHERE run=?1 AND recipient=?2 AND consumed IS NOT NULL),
                EXISTS(SELECT 1 FROM inbox WHERE run=?1 AND recipient=?2 AND consumed IS NULL)",
        params![run, role],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    // A refused result is no mail: a turn that began after the refusal and completed has told of it.
    let begun: i64 = tx.query_row(
        "SELECT COALESCE(max(j.seq),0) FROM jobs j JOIN turns t USING(run,id) WHERE j.run=? AND t.role=? AND j.phase=?",
        params![run, role, crate::turn_actor::JobPhase::Complete.as_str()],
        |row| row.get(0),
    )?;
    let lost = NodeActor { run, id: role }.lost_since(&tx, scheduled)?;
    if !reported || unread || lost || refused_since(&tx, run, role, begun)? {
        return Ok(false);
    }
    let (completed, pending) = jobs::cancel(
        &tx, jobs::Queue::Module, run, id, scheduled, JobLifecycle::Ready.phase(), jobs::Cancellation::DeliveredToTurn,
    )?;
    crate::advice::facts::wake_disposition(
        &tx, run, completed, id, pending, crate::advice::facts::WakeDisposition::Supersede,
        json!({"reason":"delivered_to_turn","scheduled":scheduled}),
    )?;
    tx.commit()?;
    Ok(true)
}

/// Whether a subagent of `parent` had its result refused after `seq`.
fn refused_since(tx: &Transaction, run: &str, parent: &str, seq: i64) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events e JOIN nodes n ON n.run=e.run AND n.id=json_extract(e.payload,'$.from')
         WHERE e.run=?1 AND e.kind='agent.message_refused' AND n.parent=?2 AND e.seq>?3)",
        params![run, parent, seq],
        |row| row.get(0),
    )?)
}

/// Retire a ready or restart-paused delegation wake once step `key.step`'s
/// delivery leaves it nothing to deliver (SYN-6469). Runs in the step's request
/// transaction, after the drained rows are consumed by `requested_seq`, so the
/// delivery and the retirement commit together or not at all; a resend drains nothing
/// and so never retires. The wake is kept while any inbox row is still unconsumed
/// (cap overflow, or a result queued after this request) and while a result refused
/// since this turn started is unseen: that turn reads it from the run's facts.
pub(crate) fn retire_delivered_wake(
    tx: &Transaction,
    key: &crate::turn_steps::StepKey<'_>,
    recipient: &str,
    drained: &crate::step_inbox::Drained,
    requested_seq: i64,
) -> Result<()> {
    if drained.is_empty() {
        return Ok(());
    }
    let unread: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM inbox WHERE run=? AND recipient=? AND consumed IS NULL)",
        params![key.run, recipient],
        |row| row.get(0),
    )?;
    if unread {
        return Ok(());
    }
    let started: Option<i64> = tx
        .query_row("SELECT seq FROM jobs WHERE run=? AND id=?", params![key.run, key.turn], |row| row.get(0))
        .optional()?;
    if refused_since(tx, key.run, recipient, started.unwrap_or(0))? {
        return Ok(());
    }
    let pending: Vec<(String, i64, String)> = tx
        .prepare(
            "SELECT id,cause,state FROM module_jobs
             WHERE run=? AND role=? AND state IN (?,?) AND substr(id,1,?)=? ORDER BY rowid",
        )?
        .query_map(
            params![
                key.run, recipient, JobLifecycle::Ready.phase(), JobLifecycle::Paused.phase(),
                WAKE_PREFIX.len() as i64, WAKE_PREFIX,
            ],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )?
        .collect::<rusqlite::Result<_>>()?;
    for (id, scheduled, state) in pending {
        let (completed, pending) = jobs::cancel(
            tx,
            jobs::Queue::Module,
            key.run,
            &id,
            requested_seq,
            &state,
            jobs::Cancellation::DeliveredAtStep,
        )?;
        crate::advice::facts::wake_disposition(
            tx,
            key.run,
            completed,
            &id,
            pending,
            crate::advice::facts::WakeDisposition::Supersede,
            json!({"reason":"delivered_at_step","scheduled":scheduled,"turn":key.turn,"step":key.step}),
        )?;
    }
    Ok(())
}

fn has_open_delegates(tx: &Transaction, run: &str, parent: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM nodes n JOIN node_assignments a ON a.run=n.run AND a.node=n.id
         WHERE n.run=? AND n.parent=? AND n.state=?)",
        params![run, parent, NodePhase::Open.as_str()],
        |row| row.get(0),
    )?)
}

fn is_open(tx: &Transaction, run: &str, id: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM nodes WHERE run=? AND id=? AND state=?)",
        params![run, id, NodePhase::Open.as_str()],
        |row| row.get(0),
    )?)
}

/// `text` cut cleanly at a line (or word/UTF-8) boundary with an explicit truncation marker
/// so settled subagent reports and mailbox deliveries fit within [`RESULT_BYTES`].
pub(crate) fn bounded(text: &str) -> String {
    if text.len() <= RESULT_BYTES {
        return text.to_owned();
    }
    let marker = format!("\n[truncated; original {} bytes]", text.len());
    let budget = RESULT_BYTES.saturating_sub(marker.len());
    if budget == 0 {
        let mut end = RESULT_BYTES;
        while !marker.is_char_boundary(end) {
            end -= 1;
        }
        return marker[..end].to_owned();
    }
    let mut end = budget.min(text.len());
    while !text.is_char_boundary(end) {
        end -= 1;
    }
    let slice = &text[..end];
    // Prefer breaking at a newline in the latter half of the budget so multi-line reports
    // never split mid-sentence or mid-table-row.
    let cut = slice
        .rfind('\n')
        .filter(|&pos| pos >= budget / 2)
        .or_else(|| {
            slice
                .rfind(|ch: char| ch == ' ' || ch == '\t')
                .filter(|&pos| pos >= (budget * 3) / 4)
        })
        .unwrap_or(end);
    let prefix = slice[..cut].trim_end_matches([' ', '\t', '\r', '\n']);
    format!("{prefix}{marker}")
}

#[cfg(test)]
mod bounded_tests {
    use super::{RESULT_BYTES, bounded};

    #[test]
    fn preserves_reports_up_to_limit_without_truncation() {
        let report = "Line of invoice reconciliation findings.\n".repeat(70);
        assert!(report.len() > 2048 && report.len() < RESULT_BYTES);
        assert_eq!(bounded(&report), report);
    }

    #[test]
    fn truncates_multiline_reports_on_line_boundary_with_marker() {
        let mut report = String::new();
        for idx in 0..400 {
            report.push_str(&format!("Row {idx:03}: invoice IN-{idx:04} verified ($18.00)\n"));
        }
        assert!(report.len() > RESULT_BYTES);
        let out = bounded(&report);
        assert!(out.len() <= RESULT_BYTES, "len {} > {RESULT_BYTES}", out.len());
        let expected_marker = format!("\n[truncated; original {} bytes]", report.len());
        assert!(out.ends_with(&expected_marker), "missing marker in tail: {:?}", &out[out.len().saturating_sub(80)..]);
        let body = out.strip_suffix(&expected_marker).unwrap_or_default();
        let last_line = body.lines().last().unwrap_or_default();
        assert!(last_line.ends_with("($18.00)"), "cut mid-line: {last_line:?}");
    }

    #[test]
    fn truncates_unbroken_multibyte_utf8_within_byte_limit() {
        let report = "€".repeat(RESULT_BYTES);
        let out = bounded(&report);
        assert!(out.len() <= RESULT_BYTES);
        assert!(out.contains("[truncated; original "));
    }
}
