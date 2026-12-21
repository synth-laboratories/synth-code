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
//! mailbox empty, the same request transaction retires the parent's Ready delegation
//! wake ([`retire_delivered_wake`]), so no turn opens with nothing to deliver.

use anyhow::{Context, Result};
use engine_core::lifecycle::Job as JobLifecycle;
use rusqlite::{OptionalExtension, Transaction, params};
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
    topology::{self, AgentStatus, DelegatedBy, NodePhase, SettlementCause},
};

/// A settled subagent node result and mailbox delivery summary are bounded at 8 KiB.
const RESULT_BYTES: usize = engine_core::limits::DELEGATION_RESULT_BYTES_MAX;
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
    let limits = config.delegation(class)?;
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
    tx.execute_batch(&format!("SAVEPOINT {SAVEPOINT}"))?;
    let mut assignments = Vec::with_capacity(args.assignments.len());
    let mut failure = None;
    for (index, assignment) in args.assignments.iter().enumerate() {
        let by = DelegatedBy { index, ..base_by };
        match topology::delegate(tx, run, step.actor, &assignment.id, &assignment.goal, by) {
            Ok(opened) => assignments.push(opened),
            Err(error) => {
                failure = Some((index, assignment.id.as_str(), error));
                break;
            }
        }
    }
    match failure {
        None => {
            tx.execute_batch(&format!("RELEASE {SAVEPOINT}"))?;
            complete(&DelegateOutput { assignments })
        }
        Some((index, node_id, error)) => {
            // Keep the cause: a failed rollback is context, not the error the caller sees.
            if let Err(rollback) = tx.execute_batch(&format!("ROLLBACK TO {SAVEPOINT}; RELEASE {SAVEPOINT}")) {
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

/// A delegated subagent's node closed with `outcome`: queue its result to the parent
/// and, when that leaves the parent no delegated subagent open, wake the parent.
/// Never fails the caller's transaction for a delivery refusal.
pub(crate) fn report_settled(
    tx: &Transaction,
    run: &str,
    node: &str,
    turn: Option<&str>,
    seq: i64,
    outcome: AgentStatus,
    settlement: SettlementCause,
    result: &str,
) -> Result<()> {
    let parent: String =
        tx.query_row("SELECT parent FROM nodes WHERE run=? AND id=?", params![run, node], |row| row.get(0))?;
    if parent == "side" || (parent != "core" && !is_open(tx, run, &parent)?) {
        return Ok(());
    }
    let status_word = if settlement == SettlementCause::TimedOut {
        "timed_out"
    } else {
        outcome.as_str()
    };
    let text = bounded(&format!("Subagent {node} {status_word}: {result}"));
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
    crate::messaging::checked(tx, run, node, seq, || wake_parent(tx, run, &parent, seq))
}

/// An explicit close or cancel of a delegated node: a cancelled subagent reports like a
/// settled one; a completed close already queued its result, so only the wake is owed.
pub(crate) fn report_closed(tx: &Transaction, run: &str, node: &str, seq: i64, cancel: bool, result: &str) -> Result<()> {
    let delegated: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM node_assignments WHERE run=? AND node=?)",
        params![run, node],
        |row| row.get(0),
    )?;
    if !delegated {
        return Ok(());
    }
    if cancel || result.is_empty() {
        let (outcome, settlement) = if cancel {
            (AgentStatus::Shutdown, SettlementCause::Cancelled)
        } else {
            (AgentStatus::Completed, SettlementCause::Completed)
        };
        return report_settled(tx, run, node, None, seq, outcome, settlement, result);
    }
    let parent: String =
        tx.query_row("SELECT parent FROM nodes WHERE run=? AND id=?", params![run, node], |row| row.get(0))?;
    if parent == "side" || (parent != "core" && !is_open(tx, run, &parent)?) || has_open_delegates(tx, run, &parent)? {
        return Ok(());
    }
    crate::messaging::checked(tx, run, node, seq, || wake_parent(tx, run, &parent, seq))
}

/// An engine-owned wake with the `monitor` origin (the settled-subagents wake the native
/// monitor used): no message re-authorization at claim, which the already-closed reporting
/// node would fail, and no composition-machine bookkeeping on finish.
fn wake_parent(tx: &Transaction, run: &str, parent: &str, cause: i64) -> Result<()> {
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
                requires it.";
    let wake = wake_schedule(
        tx,
        run,
        cause,
        &id,
        ActorRef::Engine,
        CauseRef::System("delegation_settled"),
        json!({"origin":"monitor","role":parent,"id":id,"goal":goal,"source":cause,"profile":profile}),
    )?;
    tx.execute(
        "INSERT INTO module_jobs VALUES(?1,?2,?3,?4,?5,?6)",
        params![run, id, parent, wake, profile, JobLifecycle::Ready.phase()],
    )
    .context("delegation_wake_job")?;
    Ok(())
}

/// Retire `recipient`'s Ready delegation wake once step `key.step`'s delivery has
/// left it nothing to deliver (lane:wakefix, SYN-6469). Runs in the step's request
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
    let refused: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events e JOIN nodes n ON n.run=e.run AND n.id=json_extract(e.payload,'$.from')
         WHERE e.run=?1 AND e.kind='agent.message_refused' AND n.parent=?2
           AND e.seq > COALESCE((SELECT seq FROM jobs WHERE run=?1 AND id=?3),0))",
        params![key.run, recipient, key.turn],
        |row| row.get(0),
    )?;
    if refused {
        return Ok(());
    }
    let ready: Vec<(String, i64)> = tx
        .prepare(
            "SELECT id,cause FROM module_jobs WHERE run=? AND role=? AND state=? AND substr(id,1,?)=? ORDER BY rowid",
        )?
        .query_map(
            params![key.run, recipient, JobLifecycle::Ready.phase(), WAKE_PREFIX.len() as i64, WAKE_PREFIX],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )?
        .collect::<rusqlite::Result<_>>()?;
    for (id, scheduled) in ready {
        let (completed, pending) = jobs::cancel(
            tx,
            jobs::Queue::Module,
            key.run,
            &id,
            requested_seq,
            JobLifecycle::Ready.phase(),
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
