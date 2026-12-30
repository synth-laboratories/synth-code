//! Declarative modules are installed and removed at the same boundary as a profile.
use crate::advice::{
    facts::{self, ADVICE_PAUSED, MachineAction, WakeOrigin, wake_origin},
    jobs,
};
use crate::domain_refusal::DomainRefusalCode;
use crate::journal::{append_explicit, identifier};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::surface::native;
use anyhow::{Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use engine_core::{
    EntityId,
    lifecycle::{Composition, CompositionChange, MAX_REACTION_DEPTH, ReactionDepth},
};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize, de::IgnoredAny};
use serde_json::{Number, json, value::RawValue};
use std::{cell::Cell, collections::BTreeSet};

mod bindings;
mod catalog;
pub(crate) use bindings::bind_workflow;
pub use catalog::{ActiveComposition, Requirement, Unavailable, active, installed_capabilities};

pub const SCHEMA:&str="
CREATE TABLE IF NOT EXISTS agent_boxes(run TEXT,id INTEGER,owner TEXT,event TEXT,definition TEXT,PRIMARY KEY(run,id));
CREATE TABLE IF NOT EXISTS machines(run TEXT,name TEXT,revision TEXT,state TEXT,count INTEGER,definition TEXT,PRIMARY KEY(run,name));
CREATE TABLE IF NOT EXISTS workflow_replays(run TEXT,revision TEXT,event INTEGER,definition TEXT,receipt INTEGER,PRIMARY KEY(run,revision,event));
CREATE TABLE IF NOT EXISTS workspace_workflow_bindings(workspace TEXT,name TEXT,revision TEXT,definition TEXT,active INTEGER,PRIMARY KEY(workspace,name));
CREATE TABLE IF NOT EXISTS module_jobs(run TEXT,id TEXT,role TEXT,cause INTEGER,revision TEXT,state TEXT,PRIMARY KEY(run,id));";
const BASE: &[&str] = &[
    "research",
    "memory",
    "skills",
    "swarms",
    crate::hillclimb::PLUGIN,
];

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Machine {
    name: String,
    pub goal: String,
    initial: String,
    limit: u8,
    requires: Vec<String>,
    transitions: Vec<Rule>,
}

impl Machine {
    pub(crate) fn normalize_legacy_roles(&mut self) {
        use crate::role_migration::{event_kind, role};
        for rule in &mut self.transitions {
            rule.on = event_kind(&rule.on);
            match &mut rule.action {
                Action::Message { recipient, .. } => *recipient = role(recipient).to_owned(),
                Action::Wake { role: target } => *target = role(target).to_owned(),
                Action::Panel { .. } | Action::Review { .. } => {}
            }
        }
    }
}
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Rule {
    from: String,
    on: String,
    to: String,
    field: Option<String>,
    equals: Option<PredicateInput>,
    action: Action,
}
#[derive(Debug, Deserialize, Serialize)]
#[serde(untagged)]
enum PredicateInput {
    Scalar(PredicateScalar),
    // Preserve the typed configuration refusal for arrays and objects.
    #[serde(skip_serializing)]
    Unsupported(UnsupportedPredicate),
}

#[derive(Debug)]
struct UnsupportedPredicate;

impl<'de> Deserialize<'de> for UnsupportedPredicate {
    fn deserialize<D: serde::Deserializer<'de>>(input: D) -> Result<Self, D::Error> {
        IgnoredAny::deserialize(input)?;
        Ok(Self)
    }
}

#[derive(Debug, Deserialize, PartialEq, Serialize)]
#[serde(untagged)]
enum PredicateScalar {
    Boolean(bool),
    Number(Number),
    Text(String),
}

impl Rule {
    fn matches(
        &self,
        tx: &Connection,
        kind: &str,
        state: &str,
        data: &RawValue,
    ) -> Result<bool> {
        if source_kind(&self.on) != kind || self.from != state {
            return Ok(false);
        }
        match (&self.field, &self.equals) {
            (None, None) => Ok(true),
            (Some(field), Some(PredicateInput::Scalar(expected))) => {
                // The field grammar only permits dotted object keys. SQLite's JSON
                // text operator preserves booleans and integer versus float forms.
                let path = format!("$.{field}");
                let scalar: Option<String> =
                    tx.query_row("SELECT ?1 -> ?2", params![data.get(), path], |row| {
                        row.get(0)
                    })?;
                Ok(scalar
                    .and_then(|raw| serde_json::from_str::<PredicateScalar>(&raw).ok())
                    .as_ref()
                    == Some(expected))
            }
            _ => anyhow::bail!("invalid_installed_machine_predicate"),
        }
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
enum Action {
    Message { recipient: String, text: String },
    Wake { role: String },
    Panel { text: String },
    Review { mount: Box<engine_core::view_state::Mount> },
}
pub(crate) fn source_kind(kind: &str) -> &str {
    match kind {
        "user.message" => "input.received",
        "core.node.complete" => "node.closed",
        "pressure.correction.recorded" | "pressure.correction.revised" => "pressure.correction",
        "tanha.constraint.recorded" | "tanha.constraint.revised" => "tanha.constraint",
        "experiment.observation.recorded" | "experiment.observation.revised" => {
            "experiment.observation"
        }
        native::PAIRED_GRADE => "experiment.paired_grade",
        native::SWARM_RESULT => "swarms.result",
        "index.observation.recorded" => "index.observation",
        other => other,
    }
}

pub(crate) fn source(kind: &str) -> bool {
    matches!(
        source_kind(kind),
        "input.received"
            | "pressure.correction"
            | "tanha.constraint"
            | "experiment.observation"
            | "experiment.paired_grade"
            | "swarms.result"
            | "index.observation"
            | "node.closed"
    )
}
pub fn validate(run: &str, modules: &[Machine], plugins: Option<&[String]>) -> Result<()> {
    const MAX_MACHINES: u64 = 12;
    const MAX_TRANSITIONS: u64 = 12;
    const MAX_MACHINE_BUDGET: u64 = 12;
    const MAX_GOAL_BYTES: u64 = 700;
    const MAX_EFFECT_BYTES: u64 = 700;
    const MAX_FIELD_BYTES: u64 = 80;
    const MAX_EQUALS_BYTES: u64 = 100;
    let run = Some(run);
    ensure!(
        modules.len() as u64 <= MAX_MACHINES,
        DomainRefusalCode::MachineLimit.limit(
            run,
            "machines_lte",
            MAX_MACHINES,
            modules.len() as u64
        )
    );
    let mut names = BTreeSet::new();
    for m in modules {
        let code = DomainRefusalCode::InvalidMachine;
        ensure!(
            identifier(&m.name) && names.insert(&m.name) && identifier(&m.initial),
            code.required(run, "machine_name_unique_and_states_valid")
        );
        let goal_bytes = m.goal.len() as u64;
        ensure!(
            (1..=MAX_GOAL_BYTES).contains(&goal_bytes),
            code.range(run, "machine_goal_bytes", 1, MAX_GOAL_BYTES, goal_bytes)
        );
        let budget = u64::from(m.limit);
        ensure!(
            (1..=MAX_MACHINE_BUDGET).contains(&budget),
            code.range(run, "machine_budget", 1, MAX_MACHINE_BUDGET, budget)
        );
        ensure!(
            m.requires.len() <= BASE.len(),
            DomainRefusalCode::UnsatisfiedService.limit(
                run,
                "machine_requirements_lte",
                BASE.len() as u64,
                m.requires.len() as u64
            )
        );
        ensure!(
            m.requires.iter().all(|p| BASE.contains(&p.as_str())
                && if p == crate::hillclimb::PLUGIN {
                    plugins.is_some_and(|xs| xs.contains(p))
                } else {
                    plugins.is_none_or(|xs| xs.contains(p))
                }),
            DomainRefusalCode::UnsatisfiedService.required(run, "machine_services_active")
        );
        ensure!(
            (1..=MAX_TRANSITIONS).contains(&(m.transitions.len() as u64)),
            DomainRefusalCode::TransitionLimit.range(
                run,
                "machine_transition_count",
                1,
                MAX_TRANSITIONS,
                m.transitions.len() as u64
            )
        );
        for r in &m.transitions {
            let code = DomainRefusalCode::InvalidTransition;
            if let Some(field) = &r.field {
                ensure!(
                    field.len() as u64 <= MAX_FIELD_BYTES,
                    code.limit(
                        run,
                        "transition_field_bytes_lte",
                        MAX_FIELD_BYTES,
                        field.len() as u64
                    )
                );
            }
            if let Some(PredicateInput::Scalar(PredicateScalar::Text(value))) = &r.equals {
                ensure!(
                    value.len() as u64 <= MAX_EQUALS_BYTES,
                    code.limit(
                        run,
                        "transition_equals_bytes_lte",
                        MAX_EQUALS_BYTES,
                        value.len() as u64
                    )
                );
            }
            ensure!(
                identifier(&r.from)
                    && identifier(&r.to)
                    && source(&r.on)
                    && r.field.is_some() == r.equals.is_some()
                    && r.field
                        .as_ref()
                        .is_none_or(|f| f.split('.').all(identifier))
                    && r.equals
                        .as_ref()
                        .is_none_or(|v| matches!(v, PredicateInput::Scalar(_))),
                code.required(run, "transition_rule_matches_source_and_predicate")
            );
            let code = DomainRefusalCode::InvalidMachineEffect;
            let text = match &r.action {
                Action::Message { recipient, text } => {
                    ensure!(
                        identifier(recipient),
                        code.required(run, "machine_recipient_identifier")
                    );
                    Some(text)
                }
                Action::Wake { role } => {
                    ensure!(
                        identifier(role) && role != "swarm-dispatch",
                        code.required(run, "machine_wake_role_allowed")
                    );
                    None
                }
                Action::Review { mount } => {
                    ensure!(mount.mounted_by.is_none()
                        && mount.comparison.as_ref().is_some_and(|spec| spec.valid()),
                        code.required(run, "owner_review_has_valid_episode_comparison"));
                    None
                }
                Action::Panel { text } => Some(text),
            };
            if let Some(text) = text {
                let bytes = text.len() as u64;
                ensure!(
                    (1..=MAX_EFFECT_BYTES).contains(&bytes),
                    code.range(run, "machine_effect_text_bytes", 1, MAX_EFFECT_BYTES, bytes)
                );
            }
        }
    }
    Ok(())
}
pub fn install(
    tx: &Transaction,
    run: &str,
    rev: &str,
    configured: i64,
    defs: &[Machine],
) -> Result<()> {
    tx.execute("DELETE FROM machines WHERE run=?", [run])?;
    jobs::cancel_pending(tx, run, configured, jobs::Cancellation::ProfileChanged)?;
    for m in defs {
        tx.execute(
            "INSERT INTO machines VALUES(?,?,?,?,0,?)",
            params![run, m.name, rev, m.initial, serde_json::to_string(m)?],
        )?;
    }
    Ok(())
}
thread_local! {
    static REACTION_DEPTH: Cell<ReactionDepth> = Cell::new(ReactionDepth::default());
}

fn trigger<'a>(kind: &'a str, raw: &'a str) -> Result<Option<(&'a str, &'a RawValue)>> {
    if kind != "source.fact" && !source(kind) {
        return Ok(None);
    }
    #[derive(Deserialize)]
    struct Envelope<'a> {
        source: &'a str,
        kind: &'a str,
        #[serde(borrow)]
        payload: &'a RawValue,
    }
    let (kind, data) = if kind == "source.fact" {
        let envelope: Envelope<'_> = serde_json::from_str(raw)?;
        if !native::is_native_source(envelope.source) {
            return Ok(None);
        }
        (source_kind(envelope.kind), envelope.payload)
    } else {
        (source_kind(kind), serde_json::from_str::<&RawValue>(raw)?)
    };
    if !source(kind) || !reactive(kind, data)? {
        return Ok(None);
    }
    Ok(Some((kind, data)))
}

#[derive(Serialize)]
pub(crate) struct TriggerPreview<'a> {
    event: i64,
    state: &'a str,
    next_state: &'a str,
    action: Option<&'a Action>,
    reason: &'static str,
}

/// Evaluate one historical event from the proposed workflow's initial state without applying effects.
pub(crate) fn preview_trigger<'a>(
    db: &Connection,
    run: &str,
    machine: &'a Machine,
    event: i64,
) -> Result<TriggerPreview<'a>> {
    use crate::edition::{EDITION, Edition, EditionFeature, require};
    require(Some(run), EditionFeature::ReviewWorkflow)?;
    if matches!(EDITION, Edition::Public) {
        require_one_review(run, machine)?;
    }
    let (_, profile) = crate::profiles::load_active(db, run)?;
    validate(run, std::slice::from_ref(machine), profile.plugins.as_deref())?;
    let (kind, raw): (String, String) = db.query_row(
        "SELECT kind,payload FROM events WHERE run=? AND seq=?",
        params![run, event],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let mut preview = TriggerPreview { event, state: &machine.initial, next_state: &machine.initial,
        action: None, reason: "ineligible_event" };
    if let Some((kind, data)) = trigger(&kind, &raw)? {
        preview.reason = "no_matching_rule";
        for rule in &machine.transitions {
            if rule.matches(db, kind, &machine.initial, data)? {
                preview.next_state = &rule.to;
                preview.action = Some(&rule.action);
                preview.reason = "matched";
                break;
            }
        }
    }
    Ok(preview)
}

fn require_one_review(run: &str, machine: &Machine) -> Result<()> {
    ensure!(
        matches!(machine.transitions.as_slice(), [Rule { action: Action::Review { .. }, .. }]),
        DomainRefusalCode::InvalidMachineEffect.required(Some(run), "workflow_requires_one_review")
    );
    Ok(())
}

#[derive(Serialize)]
pub(crate) struct ReviewReceipt { seq: i64 }

/// Replay one saved review through the native predicate and mount path. Retries reuse its receipt.
pub(crate) fn replay_workflow(tx: &Transaction, run: &str, machine: &Machine, revision: &str, event: i64) -> Result<ReviewReceipt> {
    use crate::edition::{EditionFeature, require};
    require(Some(run), EditionFeature::ReviewWorkflow)?;
    ensure!(revision.len() == 64 && revision.bytes().all(|b| b.is_ascii_hexdigit()), "invalid_workflow_revision");
    require_one_review(run, machine)?;
    let definition = serde_json::to_string(machine)?;
    if let Some((stored, seq)) = tx.query_row(
        "SELECT definition,receipt FROM workflow_replays WHERE run=? AND revision=? AND event=?",
        params![run, revision, event], |r| Ok((r.get::<_, String>(0)?, r.get::<_, i64>(1)?))
    ).optional()? {
        ensure!(stored == definition, "workflow_revision_conflict");
        return Ok(ReviewReceipt {seq});
    }
    let preview = preview_trigger(tx, run, machine, event)?;
    let reason = match preview.action {
        Some(Action::Review { mount }) => crate::surface::view::review_mount(tx, run, mount)?.unwrap_or("mounted"),
        _ => preview.reason,
    };
    let seq = append_explicit(tx, run, "workflow.reviewed", event,
        json!({"revision": revision, "machine": machine.name, "event": event, "reason": reason, "trigger": preview}),
        FactMetadata { actor: ActorRef::Owner, cause: CauseRef::System("workflow_replay"),
            subject: SubjectId::Machine(&machine.name), turn: None, kind_version: 1 })?;
    tx.execute("INSERT INTO workflow_replays(run,revision,event,definition,receipt) VALUES(?,?,?,?,?)",
        params![run, revision, event, definition, seq])?;
    Ok(ReviewReceipt { seq })
}

pub fn fire(tx: &Transaction<'_>, run: &str, kind: &str, event: i64, raw: &str) -> Result<()> {
    let Some((kind, data)) = trigger(kind, raw)? else {
        return Ok(());
    };
    REACTION_DEPTH.with(|current| {
        let depth = current.get();
        let Some(next) = depth.descend() else {
            return Err(DomainRefusalCode::MachineBudgetExhausted
                .limit(
                    Some(run),
                    "reaction_depth_lt",
                    MAX_REACTION_DEPTH.into(),
                    depth.occupied().into(),
                )
                .into());
        };
        current.set(next);
        let result = react(tx, run, kind, event, data)
            .and_then(|()| bindings::fire_bound_reviews(tx, run, kind, event, data));
        current.set(depth);
        result
    })
}

fn reactive(kind: &str, data: &RawValue) -> Result<bool> {
    #[derive(Deserialize)]
    struct Closed {
        status: crate::topology::AgentStatus,
    }
    #[derive(Deserialize)]
    struct Input<'a> {
        delivery: Option<&'a str>,
    }
    Ok(match kind {
        "node.closed" => {
            serde_json::from_str::<Closed>(data.get())?.status
                == crate::topology::AgentStatus::Completed
        }
        "input.received" => {
            serde_json::from_str::<Input<'_>>(data.get())?.delivery != Some("turn_only")
        }
        _ => true,
    })
}

fn react(tx: &Transaction, run: &str, kind: &str, event: i64, data: &RawValue) -> Result<()> {
    crate::messaging::fire(tx, run, kind, event)?;
    let rows = tx
        .prepare(
            "SELECT name,revision,state,count,definition FROM machines WHERE run=? ORDER BY name",
        )?
        .query_map([run], |r| {
            Ok((
                r.get::<_, String>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, u8>(3)?,
                r.get::<_, String>(4)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (name, rev, state, count, raw) in rows {
        let m: Machine = serde_json::from_str(&raw)?;
        let mut selected = None;
        for rule in &m.transitions {
            if rule.matches(tx, kind, &state, data)? {
                selected = Some(rule);
                break;
            }
        }
        let Some(rule) = selected else {
            continue;
        };
        if count >= m.limit {
            let already_paused: bool = tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM events \
                 WHERE run=? AND kind=? \
                 AND json_extract(payload,'$.revision')=? \
                 AND json_extract(payload,'$.cause')='machine_budget_exhausted' \
                 AND json_extract(payload,'$.machine')=? \
                 AND seq>(SELECT COALESCE(MAX(seq),0) FROM profiles WHERE run=?))",
                params![run, ADVICE_PAUSED, rev, name, run],
                |r| r.get(0),
            )?;
            if !already_paused {
                facts::rule_paused(
                    tx,
                    run,
                    event,
                    &name,
                    "machine_budget_exhausted",
                    json!({
                        "revision": rev,
                        "cause": "machine_budget_exhausted",
                        "rule": name,
                        "machine": name,
                        "limit": m.limit,
                        "transitions_used": count,
                        "refusal": DomainRefusalCode::MachineBudgetExhausted.limit(
                            Some(run), "machine_transitions_used_lt", m.limit.into(), count.into(),
                        ),
                        "source": event,
                    }),
                )?;
            }
            continue;
        }
        if let Action::Review { mount } = &rule.action
            && let Some(reason) = crate::surface::view::review_mount(tx, run, mount)?
        {
            facts::machine_transition(tx, run, event, &name, &state, &state,
                MachineAction::Block, None, json!({"profile": rev, "source": event, "reason": reason}))?;
            continue;
        }
        let previous = Composition::Active {
            step: EntityId(state.clone()),
        };
        let next = previous.advance(&CompositionChange::Transition {
            step: EntityId(rule.to.clone()),
        })?;
        let Composition::Active { step } = next else {
            anyhow::bail!("composition_transition_must_stay_active");
        };
        tx.execute(
            "UPDATE machines SET state=?,count=count+1 WHERE run=? AND name=?",
            params![step.0, run, name],
        )?;
        let action = match &rule.action {
            Action::Message { .. } => MachineAction::Message,
            Action::Panel { .. } | Action::Review { .. } => MachineAction::Panel,
            Action::Wake { .. } => MachineAction::Wake,
        };
        let seq = facts::machine_transition(
            tx,
            run,
            event,
            &name,
            &state,
            &step.0,
            action,
            None,
            json!({"profile":rev,"goal":m.goal,"source":event}),
        )?;
        match &rule.action {
            Action::Message { recipient, text } => {
                let msg = append_explicit(
                    tx,
                    run,
                    "agent.message",
                    seq,
                    json!({"from":name,"to":recipient,"summary":text,"mode":"queue"}),
                    FactMetadata {
                        actor: ActorRef::Engine,
                        cause: CauseRef::System("composition_message"),
                        subject: SubjectId::Node(recipient),
                        turn: None,
                        kind_version: 1,
                    },
                )?;
                tx.execute(
                    "INSERT INTO inbox VALUES(?,?,?,?,NULL)",
                    params![run, msg, recipient, text],
                )?;
            }
            Action::Review { .. } => {} // The mount and transition share this transaction.
            Action::Panel { text } => {
                native::append(
                    tx,
                    run,
                    native::NOTE_REVISED,
                    seq,
                    json!({"summary":text,"profile":rev,"machine":name,"source":event}),
                    ActorRef::Engine,
                    None,
                )?;
            }
            Action::Wake { role } => {
                let id = format!("machine-{seq}");
                let wake = facts::wake_schedule(
                    tx,
                    run,
                    seq,
                    &id,
                    ActorRef::Engine,
                    CauseRef::System("composition_wake"),
                    json!({"origin":"machine","machine":name,"role":role,"id":id,"goal":m.goal,
                        "source":event,"observation":data,"profile":rev}),
                )?;
                tx.execute(
                    "INSERT INTO module_jobs VALUES(?1,?2,?3,?4,?5,?6)",
                    params![run, id, role, wake, rev, JobLifecycle::Ready.phase()],
                )?;
            }
        }
    }
    Ok(())
}
pub(crate) fn claim(db: &mut Connection) -> Result<Option<jobs::Claim>> {
    // Prioritize Core, then monitor wakes, then FIFO rowid, skipping rows blocked on worker
    // capacity so queued delegated subagents never head-of-line starve a monitor wake (SYN-6598).
    let candidates: Vec<(String, String, String, i64)> = {
        let mut stmt = db.prepare(&format!(
            "SELECT m.run,m.id,m.role,m.cause FROM module_jobs m
             LEFT JOIN events e ON e.run=m.run AND e.seq=m.cause
             WHERE m.state=?1
               AND NOT EXISTS(SELECT 1 FROM endings endg WHERE endg.run=m.run)
               AND NOT EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id)
                              WHERE j.run=m.run AND t.role=m.role AND j.phase IN ({}))
             ORDER BY
               CASE
                 WHEN m.role='core' THEN 0
                 WHEN e.kind='monitor.fired' OR json_extract(e.payload,'$.origin')='monitor' THEN 1
                 ELSE 2
               END,
               m.rowid",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ))?;
        stmt.query_map(params![JobLifecycle::Ready.phase()], |r| {
            Ok((r.get(0)?, r.get(1)?, r.get(2)?, r.get(3)?))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?
    };
    for (run, id, role, cause) in candidates {
        if crate::delegation::drop_read_wake(db, &run, &id, &role, cause)? {
            continue;
        }
        // Its account is signed out: a block here would need the owner after the sign-in.
        if crate::accounts::waits(db, &run, &role, crate::accounts::StartedBy::Fact(cause)).unwrap_or(false) {
            continue;
        }
        match crate::roles::turn(db, &run, &id, &role, cause) {
            Err(error) if crate::journal_contention(&error) => return Err(error),
            Err(error)
                if error
                    .downcast_ref::<crate::fault::Refusal>()
                    .is_some_and(|refusal| {
                        refusal.code == crate::fault::RefusalCode::WorkerCapacity
                    }) =>
            {
                continue;
            }
            Ok(crate::roles::TurnReservation::Dispatch(work)) => {
                return Ok(Some(jobs::Claim::Dispatch { run, id, work }));
            }
            other => {
                let reason = other
                    .err()
                    .map(|e| e.to_string())
                    .unwrap_or_else(|| "reservation_exists".into());
                let tx = db.transaction()?;
                let paused = jobs::pause(&tx, jobs::Queue::Module, &run, &id, cause, &reason, true)?;
                facts::wake_disposition(
                    &tx,
                    &run,
                    paused,
                    &id,
                    facts::EVENT_GATED_WAKE,
                    facts::WakeDisposition::Block,
                    json!({"reason":reason}),
                )?;
                if let Some(machine) = invocation(&tx, &run, cause)? {
                    let state = Composition::Active {
                        step: EntityId(machine.clone()),
                    };
                    let next = state.advance(&CompositionChange::Block)?;
                    facts::machine_transition(
                        &tx,
                        &run,
                        paused,
                        &machine,
                        state.phase(),
                        next.phase(),
                        MachineAction::Block,
                        None,
                        json!({"id":id,"reason":reason}),
                    )?;
                }
                tx.commit()?;
                return Ok(Some(jobs::Claim::Retry {
                    retry_admission: true,
                }));
            }
        }
    }
    Ok(None)
}

fn invocation(tx: &Transaction<'_>, run: &str, source: i64) -> Result<Option<String>> {
    let (kind, payload): (String, String) = tx.query_row(
        "SELECT kind,payload FROM events WHERE run=? AND seq=?",
        params![run, source],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?;
    if wake_origin(&kind, &payload)? != Some(WakeOrigin::Machine) {
        return Ok(None);
    }
    #[derive(Deserialize)]
    struct Invocation {
        machine: String,
    }
    Ok(Some(serde_json::from_str::<Invocation>(&payload)?.machine))
}

pub(crate) fn resume_invocation(
    tx: &Transaction<'_>,
    run: &str,
    wake: i64,
    job: &str,
) -> Result<()> {
    if let Some(machine) = invocation(tx, run, wake)? {
        let state = Composition::Blocked {
            step: EntityId(machine.clone()),
        };
        let next = state.advance(&CompositionChange::Wake)?;
        facts::machine_transition(
            tx,
            run,
            wake,
            &machine,
            state.phase(),
            next.phase(),
            MachineAction::Wake,
            None,
            json!({"id":job,"reason":"scheduler_resume"}),
        )?;
    }
    Ok(())
}

pub(crate) fn finish_job<'de, D>(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    role: &str,
    terminal: i64,
    result: D,
    fault: Option<&crate::fault::EngineFault>,
) -> Result<()>
where
    D: serde::Deserializer<'de>,
    D::Error: std::error::Error + Send + Sync + 'static,
{
    let source = tx
        .query_row(
            "SELECT cause FROM module_jobs WHERE run=?1 AND id=?2 AND state=?3",
            params![run, id, JobLifecycle::Running.phase()],
            |row| row.get::<_, i64>(0),
        )
        .optional()?;
    let Some(source) = source else {
        return Ok(());
    };
    let completion = match fault {
        Some(fault) => jobs::Completion::Failed {
            code: fault.detail.code.name(),
            detail: fault.detail.code.name(),
            fault,
        },
        None => jobs::Completion::Done,
    };
    let completed = jobs::complete(tx, jobs::Queue::Module, run, id, terminal, completion)?;
    let Some(machine) = invocation(tx, run, source)? else {
        return Ok(());
    };
    #[derive(Deserialize)]
    struct Message<'a> {
        #[serde(borrow)]
        text: std::borrow::Cow<'a, str>,
    }
    #[derive(Deserialize)]
    struct Reply<'a> {
        outcome: Option<&'a str>,
        #[serde(borrow, default)]
        messages: Vec<Message<'a>>,
    }
    let reply = Reply::deserialize(result)?;
    let message = reply
        .messages
        .last()
        .map_or("", |message| &message.text)
        .chars()
        .take(700)
        .collect::<String>();
    let target = tx
        .query_row(
            "SELECT parent FROM nodes WHERE run=? AND id=?",
            params![run, role],
            |row| row.get::<_, String>(0),
        )
        .optional()?
        .unwrap_or_else(|| "core".into());
    let state = Composition::Active {
        step: EntityId(machine.clone()),
    };
    let next = state.advance(&CompositionChange::Return)?;
    let cursor = facts::machine_transition(
        tx,
        run,
        completed,
        &machine,
        state.phase(),
        next.phase(),
        MachineAction::Return,
        Some(id),
        json!({"id":id,"role":role,"target":target,"summary":message,"outcome":reply.outcome}),
    )?;
    if !message.is_empty() {
        tx.execute(
            "INSERT INTO inbox VALUES(?,?,?,?,NULL)",
            params![run, cursor, target, message],
        )?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn review_workflow_refuses_arbitrary_machine_actions() -> Result<()> {
        use crate::fault::{Refusal, RefusalCode};

        let machine: Machine = serde_json::from_value(json!({
            "name": "foreign-action", "goal": "Trigger a wake", "initial": "ready",
            "limit": 1, "requires": [],
            "transitions": [{
                "from": "ready", "to": "used", "on": "experiment.observation",
                "action": {"kind": "wake", "role": "core"}
            }]
        }))?;
        let Err(error) = require_one_review("review", &machine) else {
            anyhow::bail!("expected the foreign workflow action to be refused");
        };
        let refusal = error.downcast::<Refusal>()?;
        assert_eq!(refusal.code, RefusalCode::Domain(DomainRefusalCode::InvalidMachineEffect));
        assert_eq!(refusal.failed_check, "workflow_requires_one_review");
        Ok(())
    }

    #[test]
    fn composition_predicate_preserves_scalar_equality_and_rejects_compounds() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        let tx = db.transaction()?;
        let rule: Rule = serde_json::from_str(
            r#"{"from":"ready","on":"input.received","to":"used","field":"observation.flag","equals":true,"action":{"kind":"panel","text":"Matched"}}"#,
        )?;
        for (raw, expected) in [
            (r#"{"observation":{"flag":true}}"#, true),
            (r#"{"observation":{"flag":1}}"#, false),
            (r#"{"observation":{"flag":null}}"#, false),
            (r#"{"observation":{"flag":[true]}}"#, false),
            (r#"{"observation":[{"flag":true}]}"#, false),
        ] {
            let data = serde_json::from_str::<&RawValue>(raw)?;
            assert_eq!(
                rule.matches(&tx, "input.received", "ready", data)?,
                expected
            );
        }
        let unsupported = serde_json::from_str::<PredicateInput>(r#"{"nested":true}"#)?;
        assert!(matches!(unsupported, PredicateInput::Unsupported(_)));
        Ok(())
    }
}
