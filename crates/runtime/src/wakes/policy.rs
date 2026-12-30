//! Arm side agents at run start (SIDE_AGENTS_SPEC.md §2, SYN-6423, SYN-6422).
//!
//! The first ticker pass that sees an active, configured run seeds its agent store
//! (version 1: the profile's `agents`, or the shipped defaults) and registers each
//! enabled agent's policy signal wakes and its first cadence `Deadline` at the
//! ticker's observed time plus the cadence. Signal wakes match from the run's
//! configure seq ([`register_after`]), so a signal committed between configure and
//! that first pass still fires. `rearm` keeps them going afterwards.
//! One `agent_wakes.armed` fact per run makes the start exactly-once across restarts. A pass
//! that would arm nothing over a set that armed nothing (the `subagents` pack off, or no enabled
//! agent has a wake) journals no fact: nothing changed, so there is nothing to record.
//!
//! The store seed is also reachable from the turn boundary ([`turn_version`]), so a
//! turn that starts before the first pass still records the version it ran under.

use std::collections::BTreeSet;

use anyhow::{Result, anyhow};
use engine_core::lifecycle::{MAX_REACTION_DEPTH, ReactionDepth, Run as RunLifecycle};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde_json::json;

use super::{
    Condition, SignalSource, Trigger, WAKE_FIRED, WakeState, WokenBy, latest_seq, register,
    rearm::CADENCE_KEY,
};
use crate::journal::append_explicit;
use crate::profile_agents::{self, AgentEntry, Cadence, ToolCatalog, store};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, Row, RowKind};

/// The journaled fact marking a run's agents as armed. Once per run.
pub(crate) const AGENT_WAKES_ARMED: &str = "agent_wakes.armed";

/// Key prefix of a policy signal wake; the suffix is the signal as written in the profile.
pub(crate) const SIGNAL_KEY_PREFIX: &str = "signal:";

const MS_PER_SECOND: i64 = 1_000;

/// The policy signal wake key for `signal` as written in profile data.
pub(crate) fn signal_key(signal: &str) -> String {
    format!("{SIGNAL_KEY_PREFIX}{}", signal.trim())
}

/// An automatic Manager review on Core settlement needs a completion or failure.
/// A cancelled turn remains available for cadence, explicit wakes and monitors to review.
pub(super) fn allows_signal(
    role: &str,
    key: &str,
    source: &SignalSource,
    payload: &str,
) -> Result<bool> {
    if role == "manager"
        && key.strip_prefix(SIGNAL_KEY_PREFIX) == Some("turn.settled:core")
        && matches!(source, SignalSource::TurnSettled { role } if role == "core")
    {
        return Ok(!crate::turn_facts::finished_was_cancelled(payload)?);
    }
    if matches!(source, SignalSource::SourceRegistered | SignalSource::GlyphSourceRegistered) {
        #[derive(serde::Deserialize)]
        struct Registered<'a> {
            source: &'a str,
        }
        let registered: Registered<'_> = serde_json::from_str(payload)?;
        if matches!(source, SignalSource::GlyphSourceRegistered) {
            // Ordinary command streams carry job lifecycle, not a new dashboard or review.
            if crate::command_run::is_job_stream(&registered.source) && matches!(role, "advisor" | "visualizer") && key.starts_with(SIGNAL_KEY_PREFIX) {
                return Ok(false);
            }
            return Ok(registered.source != crate::research_evaluation::STREAM);
        }
        if registered.source == crate::surface::native::RESEARCH_SCORES {
            return Ok(role == "visualizer");
        }
        if registered.source == crate::research_evaluation::STREAM && role == "visualizer" {
            return Ok(false);
        }
        if registered.source == crate::surface::native::WORKSPACE_SCORE_SOURCE && role == "advisor" {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Signal filter with journal context: in addition to [`allows_signal`], suppresses automatic
/// `signal:turn.settled:core` wakes for Manager-initiated Core turns so Core <-> Manager cannot
/// enter an unbounded feedback loop.
pub(super) fn allows_signal_in_tx(
    tx: &Transaction<'_>,
    run: &str,
    seq: i64,
    role: &str,
    key: &str,
    source: &SignalSource,
    payload: &str,
) -> Result<bool> {
    if !allows_signal(role, key, source, payload)? {
        return Ok(false);
    }
    if role == "manager"
        && key.strip_prefix(SIGNAL_KEY_PREFIX) == Some("turn.settled:core")
        && matches!(source, SignalSource::TurnSettled { role } if role == "core")
    {
        let turn_id: Option<String> = tx
            .query_row(
                "SELECT m.turn FROM fact_metadata m WHERE m.run=?1 AND m.seq=?2",
                params![run, seq],
                |row| row.get(0),
            )
            .optional()?
            .flatten();
        if let Some(turn_id) = turn_id
            && super::core_manager::limits_reach(tx, run, &turn_id)?
        {
            return Ok(false);
        }
    }
    Ok(true)
}

/// Sequence of the most recent owner-authored `input.received` in `run`, or `0` if none.
fn last_owner_input_seq(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx.query_row(
        "SELECT coalesce(max(e.seq), 0)
         FROM events e
         LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         WHERE e.run=?1
           AND e.kind='input.received'
           AND coalesce(json_extract(m.actor,'$.kind'), 'owner')='owner'
           AND json_extract(e.payload,'$.sender') IS NULL",
        [run],
        |row| row.get(0),
    )?)
}

/// Current autonomous reaction depth in `run` since the latest owner input, capped at
/// [`MAX_REACTION_DEPTH`]. Coalesced/superseded wakes whose queued input was never delivered
/// do not advance autonomous reaction depth.
pub(crate) fn reaction_depth(tx: &Transaction<'_>, run: &str) -> Result<ReactionDepth> {
    let since = last_owner_input_seq(tx, run)?;
    let not_delivered = engine_core::lifecycle::Input::NotDelivered {
        reason: engine_core::lifecycle::NonDelivery::Superseded,
    }
    .phase();
    // Rendered, not bound: SQLite uses the partial index `wakes_autonomous_fired` only for matching constants.
    let fired: i64 = tx.query_row(
        &format!(
            "SELECT count(*) FROM events e
             WHERE e.run=?1 AND e.seq>?2 AND e.kind='{WAKE_FIRED}'
               AND coalesce(json_extract(e.payload,'$.trigger.deadline.by'),'')!='owner'
               AND NOT EXISTS(
                   SELECT 1 FROM input_queue q
                   WHERE q.run=e.run AND q.message_seq=e.seq AND q.status=?3
               )"
        ),
        params![run, since, not_delivered],
        |row| row.get(0),
    )?;
    let mut depth = ReactionDepth::default();
    for _ in 0..fired.clamp(0, i64::from(MAX_REACTION_DEPTH)) {
        let Some(next) = depth.descend() else {
            break;
        };
        depth = next;
    }
    Ok(depth)
}

/// Whether an autonomous wake for `trigger` may fire without exceeding [`MAX_REACTION_DEPTH`].
/// Explicit owner-triggered wakes (`wake.fire_now`) bypass the autonomous reaction cap.
pub(crate) fn reaction_depth_allows(
    tx: &Transaction<'_>,
    run: &str,
    trigger: &Trigger,
) -> Result<bool> {
    if matches!(trigger, Trigger::Deadline { by: Some(WokenBy::Owner), .. }) {
        return Ok(true);
    }
    Ok(reaction_depth(tx, run)?.descend().is_some())
}

/// Journal `wake.skipped { reason: "reaction_depth_exceeded" }` once per `(run, role, key)`
/// after the latest owner input so held wakes do not append duplicate skip facts on later ticks.
pub(crate) fn skip_reaction_depth_once(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    trigger: &Trigger,
    observed_ms: i64,
) -> Result<bool> {
    let since = last_owner_input_seq(tx, run)?;
    // Rendered, not bound: SQLite uses the partial index `wakes_reaction_depth_skipped` only for matching constants.
    let skipped = super::stale_card::WAKE_SKIPPED;
    let already_skipped: bool = tx.query_row(
        &format!(
            "SELECT EXISTS(
                 SELECT 1 FROM events
                 WHERE run=?1 AND seq>?2 AND kind='{skipped}'
                   AND json_extract(payload,'$.role')=?3
                   AND json_extract(payload,'$.key')=?4
                   AND json_extract(payload,'$.reason')='reaction_depth_exceeded'
             )"
        ),
        params![run, since, role, key],
        |row| row.get(0),
    )?;
    if already_skipped {
        return Ok(false);
    }
    super::stale_card::journal_skip(
        tx,
        run,
        role,
        key,
        trigger,
        super::stale_card::SkipReason::ReactionDepthExceeded,
        observed_ms,
    )?;
    Ok(true)
}

/// Arm every active, configured run not yet armed, and every run whose active agent set a
/// later configure applied after its last arm ([`configure_agents`]). Returns the runs armed;
/// a run whose pass armed nothing over nothing ([`Armed::Unchanged`]) is not among them.
pub(crate) fn start_runs(tx: &Transaction<'_>, observed_ms: i64) -> Result<Vec<String>> {
    let mut statement = tx.prepare(
        "SELECT s.run FROM run_state s WHERE s.phase=?1
         AND EXISTS(SELECT 1 FROM profiles p WHERE p.run=s.run) ORDER BY s.run",
    )?;
    let runs = statement
        .query_map([RunLifecycle::Active.phase()], |r| r.get::<_, String>(0))?
        .collect::<Result<Vec<_>, _>>()?;
    let mut armed = Vec::new();
    for run in runs {
        let row = Row::new(RowKind::AgentWakes, &run, &run);
        let armed_now = set_aside::guard(tx, row, observed_ms, || {
            if wants_arming(tx, &run)? { start(tx, &run, observed_ms) } else { Ok(Armed::Unchanged) }
        })?;
        if let Some(Armed::Journaled) = armed_now {
            armed.push(run);
        }
    }
    reconcile_removed_roles(tx, observed_ms)?;
    Ok(armed)
}

/// Whether `run` was never armed, or was configured again since.
fn wants_arming(tx: &Transaction<'_>, run: &str) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT NOT EXISTS(SELECT 1 FROM events e WHERE e.run=?1 AND e.kind=?2)
              OR coalesce((SELECT json_extract(v.change,'$.op')='configure' AND v.version >
                         (SELECT max(json_extract(e.payload,'$.version')) FROM events e
                          WHERE e.run=?1 AND e.kind=?2)
                  FROM agent_profile_versions v WHERE v.run=?1
                  ORDER BY v.version DESC LIMIT 1),0)",
        params![run, AGENT_WAKES_ARMED],
        |row| row.get(0),
    )?)
}

/// Settle pending wakes and open deliveries for roles removed outside a `configure` op
/// (for example via `agent_remove`, `agent_revise`, or `agent_rollback`) once activated.
fn reconcile_removed_roles(tx: &Transaction<'_>, observed_ms: i64) -> Result<()> {
    let mut statement = tx.prepare(
        "SELECT DISTINCT run FROM (
             SELECT run FROM wakes WHERE state IN (?1,?2)
             UNION
             SELECT run FROM wake_deliveries WHERE disposition='queued'
         ) ORDER BY run",
    )?;
    let runs = statement
        .query_map(params![WakeState::Live.as_str(), WakeState::Armed.as_str()], |row| {
            row.get::<_, String>(0)
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for run in runs {
        let row = Row::new(RowKind::RemovedAgents, &run, &run);
        set_aside::guard(tx, row, observed_ms, || clear_removed(tx, &run, observed_ms))?;
    }
    Ok(())
}

fn clear_removed(tx: &Transaction<'_>, run: &str, observed_ms: i64) -> Result<()> {
    let Some(active) = store::active(tx, run)? else { return Ok(()) };
    for gone in previously_armed(tx, run)?.iter().filter(|old| {
        old.enabled && !active.agents.iter().any(|agent| agent.enabled && agent.name == old.name)
    }) {
        super::clear_role(tx, run, &gone.name, observed_ms)?;
    }
    Ok(())
}

/// What one [`start`] pass did to a run's armed wakes.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum Armed {
    /// The armed set changed (or was armed for the first time): one `agent_wakes.armed` fact.
    Journaled,
    /// No wake is armed now and none was before: no fact, the journal is untouched.
    Unchanged,
}

/// Seed `run`'s agent store and register its enabled agents' wakes at `observed_ms`.
///
/// Re-arming a set a later configure applied ([`configure_agents`]) makes the armed wakes
/// exactly the new set's: every wake of an agent the previously armed set enabled and the new
/// set does not is cleared, and an agent whose entry is unchanged keeps its wakes as they are.
pub(crate) fn start(tx: &Transaction<'_>, run: &str, observed_ms: i64) -> Result<Armed> {
    let version = seed(tx, run)?;
    let active = store::active(tx, run)?.ok_or(profile_agents::AgentRefusal::NoAgentVersion)?;
    let previous = previously_armed(tx, run)?;
    let enabled: Vec<&AgentEntry> = active.agents.iter().filter(|agent| agent.enabled).collect();
    for gone in previous
        .iter()
        .filter(|old| old.enabled && !enabled.iter().any(|agent| agent.name == old.name))
    {
        super::clear_role(tx, run, &gone.name, observed_ms)?;
    }
    let configured = configure_seq(tx, run)?;
    let mut registered = Vec::new();
    for agent in enabled {
        let previous_entry = previous.iter().find(|old| old.enabled && old.name == agent.name);
        let desired = conditions(agent, observed_ms)?;
        let desired_keys: BTreeSet<&str> = desired.iter().map(|(key, _)| key.as_str()).collect();
        clear_dropped_policy_keys(tx, run, &agent.name, &desired_keys)?;
        for (key, condition) in desired {
            reconcile_condition(tx, run, agent, previous_entry, &key, &condition, configured)?;
            registered.push(json!({"role": agent.name, "key": key}));
        }
    }
    if registered.is_empty() && !previous.iter().any(|old| old.enabled) {
        return Ok(Armed::Unchanged);
    }
    let cause = latest_seq(tx, run)?;
    append_explicit(
        tx,
        run,
        AGENT_WAKES_ARMED,
        cause,
        json!({"version": version, "wakes": registered, "observed_at": observed_ms}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("run_start"),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(Armed::Journaled)
}

/// The agent set the run's last `agent_wakes.armed` fact armed; empty before the first arm.
fn previously_armed(tx: &Transaction<'_>, run: &str) -> Result<Vec<AgentEntry>> {
    let version: Option<i64> = tx.query_row(
        "SELECT max(json_extract(payload,'$.version')) FROM events WHERE run=? AND kind=?",
        params![run, AGENT_WAKES_ARMED],
        |row| row.get(0),
    )?;
    Ok(match version {
        Some(version) => store::at(tx, run, version)?.unwrap_or_default(),
        None => Vec::new(),
    })
}

/// The seq of the run's active configure: the profile row the agents were seeded from.
fn configure_seq(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx.query_row("SELECT max(seq) FROM profiles WHERE run=?", [run], |row| row.get(0))?)
}

/// Clear policy-managed wakes that a surviving role dropped in its new profile revision.
fn clear_dropped_policy_keys(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    desired_keys: &BTreeSet<&str>,
) -> Result<()> {
    let mut statement = tx.prepare(
        "SELECT key FROM wakes WHERE run=?1 AND role=?2 AND state IN (?3,?4)",
    )?;
    let existing = statement
        .query_map(
            params![run, role, WakeState::Live.as_str(), WakeState::Armed.as_str()],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    for key in existing {
        let managed = key.starts_with(SIGNAL_KEY_PREFIX) || key == CADENCE_KEY;
        if managed && !desired_keys.contains(key.as_str()) {
            tx.execute(
                "UPDATE wakes SET state=?1 WHERE run=?2 AND role=?3 AND key=?4",
                params![WakeState::Cleared.as_str(), run, role, key],
            )?;
        }
    }
    Ok(())
}

/// Preserve an unchanged effective condition's state and cursor across profile revisions.
fn reconcile_condition(
    tx: &Transaction<'_>,
    run: &str,
    agent: &AgentEntry,
    previous_entry: Option<&AgentEntry>,
    key: &str,
    condition: &Condition,
    configured: i64,
) -> Result<()> {
    let existing: Option<(String, String, i64)> = tx
        .query_row(
            "SELECT condition, state, after_seq FROM wakes WHERE run=?1 AND role=?2 AND key=?3",
            params![run, agent.name, key],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    let active_state = |state: &str| {
        state == WakeState::Live.as_str()
            || state == WakeState::Armed.as_str()
            || state == WakeState::Fired.as_str()
    };
    match condition {
        Condition::Signal { .. } => {
            let encoded = condition.encode()?;
            if let Some((stored_condition, state, _)) = &existing
                && stored_condition == &encoded
                && active_state(state)
            {
                return Ok(());
            }
            let start_after = existing
                .map_or(configured, |(_, _, after_seq)| after_seq.max(configured));
            register_after(tx, run, &agent.name, key, condition, start_after)?;
        }
        Condition::Deadline { .. } => {
            if key == CADENCE_KEY
                && previous_entry.is_some_and(|old| old.wake.cadence == agent.wake.cadence)
                && existing.as_ref().is_some_and(|(_, state, _)| active_state(state))
            {
                return Ok(());
            }
            register(tx, run, &agent.name, key, condition)?;
        }
    }
    Ok(())
}

/// [`register`], but a signal wake matches events committed after `after_seq`
/// rather than after registration. A deadline is unaffected.
fn register_after(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    condition: &Condition,
    after_seq: i64,
) -> Result<()> {
    register(tx, run, role, key, condition)?;
    if matches!(condition, Condition::Signal { .. }) {
        tx.execute(
            "UPDATE wakes SET after_seq=?4 WHERE run=?1 AND role=?2 AND key=?3",
            params![run, role, key, after_seq],
        )?;
    }
    Ok(())
}

/// The wakes one agent's policy registers at start: each policy signal, then its cadence.
pub(crate) fn conditions(agent: &AgentEntry, observed_ms: i64) -> Result<Vec<(String, Condition)>> {
    let mut out = Vec::new();
    for signal in &agent.wake.signals {
        let source = signal
            .parse(&agent.name)
            .map_err(|refusal| anyhow!(refusal))?;
        // advisor4 (SYN-6423) moves the Advisor onto an advice-keyed wake for graded
        // evidence; a generic `grade.recorded` wake here would duplicate its turns.
        if source == SignalSource::GradeRecorded {
            continue;
        }
        out.push((signal_key(&signal.0), Condition::Signal { source }));
    }
    if let Cadence::Every { seconds } = agent.wake.cadence {
        let every = i64::try_from(seconds)?.saturating_mul(MS_PER_SECOND);
        out.push((
            CADENCE_KEY.to_owned(),
            Condition::Deadline {
                at_ms: observed_ms.saturating_add(every),
            },
        ));
    }
    Ok(out)
}

/// Seed version 1 from the run's profile agents, or the shipped defaults when it names
/// none. With the `subagents` pack off (SYN-6299, the default) the set is empty: no side
/// agent exists, so none is armed or woken. Idempotent once seeded.
pub(crate) fn seed(db: &Connection, run: &str) -> Result<i64> {
    if let Some(current) = store::active(db, run)? {
        return Ok(current.version);
    }
    let profile = crate::profiles::load_active(db, run)?.1;
    let agents = initial_agents(&profile)?;
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    store::seed(db, run, &agents, &catalog, &store::ChangeActor::User)
}

/// The roster a run would seed before its first wake tick or turn.
pub(crate) fn initial_agents(profile: &crate::profiles::Profile) -> Result<Vec<AgentEntry>> {
    match (profile.subagents_enabled(), profile.agents.as_ref()) {
        (false, _) => Ok(Vec::new()),
        (true, Some(agents)) => Ok(agents.clone()),
        (true, None) => Ok(profile_agents::defaults()?),
    }
}

/// SYN-6299: a configure that leaves the subagents pack on applies its agents (or seeds the
/// shipped defaults when `agents` is omitted over an empty active set); it is never accepted
/// and ignored. Before the run is seeded nothing happens here (the seed reads this profile).
/// An explicit empty set stays empty. With the pack on, omitting `agents` keeps a non-empty
/// roster. With it off, the idle boundary retires the roster and its staged edits together.
/// The next ticker pass clears those roles' timers and signals before firing any due wake.
pub(crate) fn configure_agents(db: &Connection, run: &str, profile: &crate::profiles::Profile) -> Result<()> {
    let Some(active) = store::active(db, run)? else {
        return Ok(());
    };
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    if !profile.subagents_enabled() {
        if !active.agents.is_empty() || !store::working(db, run)?.agents.is_empty() {
            // Configuration holds the idle boundary. Waiting for another turn would let
            // the very timer the owner disabled start a new subscription request.
            store::apply_configured(db, run, &[], &catalog, &store::ChangeActor::User)?;
        }
        return Ok(());
    }
    let defaults;
    let agents = match profile.agents.as_ref() {
        Some(agents) => agents,
        None if active.agents.is_empty() => {
            defaults = profile_agents::defaults()?;
            &defaults
        }
        None => return Ok(()),
    };
    if &store::working(db, run)?.agents == agents {
        return Ok(());
    }
    let active_jobs: i64 = db.query_row(
        "SELECT count(*) FROM jobs WHERE run=?1 AND phase IN (?2,?3)",
        params![
            run,
            crate::turn_actor::JobPhase::Running.as_str(),
            crate::turn_actor::JobPhase::Stopping.as_str()
        ],
        |row| row.get(0),
    )?;
    if active.agents.is_empty() {
        store::apply_over_empty(db, run, agents, &catalog, &store::ChangeActor::User)?;
    } else if active_jobs == 0 {
        // `profiles::configure` enforces an idle boundary (zero running/stopping jobs); apply
        // explicit roster edits immediately so `start_runs` disarms removed default-on roles
        // before the next producer event wakes them.
        store::apply_configured(db, run, agents, &catalog, &store::ChangeActor::User)?;
    } else {
        store::stage(
            db,
            run,
            agents,
            &store::AgentChange::Configure,
            &store::ChangeActor::User,
            "configure",
            &catalog,
        )?;
    }
    Ok(())
}

/// The turn boundary hook: seed if needed, then record the version `turn` runs under.
/// A replayed turn keeps its recorded version.
pub(crate) fn turn_version(db: &Connection, run: &str, turn: &str) -> Result<i64> {
    if let Some(version) = store::version_for_turn(db, run, turn)? {
        return Ok(version);
    }
    seed(db, run)?;
    store::begin_turn(db, run, turn)
}

#[test]
fn routine_command_burst_skips_automatic_reviews() -> Result<()> {
    for role in ["advisor","visualizer"] {
        for i in 0..100 {
            let payload = format!(r#"{{"source":"command-{i:012x}"}}"#);
            assert!(!allows_signal(role,"signal:glyph.source.registered",&SignalSource::GlyphSourceRegistered,&payload)?);
            assert!(allows_signal(role,"custom",&SignalSource::GlyphSourceRegistered,&payload)?);
        }
    }
    Ok(())
}

#[test]
fn reaction_depth_circuit_breaker_halts_autonomous_chain_until_owner_input() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-wake-depth-{}", std::process::id()));
    if dir.exists() {
        std::fs::remove_dir_all(&dir)?;
    }
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs(run) VALUES('r')", [])?;
    let tx = db.transaction()?;
    let trigger = Trigger::Deadline { at_ms: 100, by: Some(WokenBy::Time) };
    for index in 0..i64::from(MAX_REACTION_DEPTH) {
        assert!(reaction_depth_allows(&tx, "r", &trigger)?, "depth {index} must be allowed");
        append_explicit(
            &tx,
            "r",
            WAKE_FIRED,
            index,
            json!({"key": format!("k-{index}"), "role": "manager", "trigger": &trigger, "observed_at": 100 + index}),
            FactMetadata {
                actor: ActorRef::Engine,
                cause: CauseRef::System("wake"),
                subject: SubjectId::Wake("k"),
                turn: None,
                kind_version: 1,
            },
        )?;
    }
    assert_eq!(reaction_depth(&tx, "r")?.occupied(), MAX_REACTION_DEPTH);
    assert!(!reaction_depth_allows(&tx, "r", &trigger)?, "autonomous wake at MAX_REACTION_DEPTH must be blocked");
    assert!(
        reaction_depth_allows(&tx, "r", &Trigger::Deadline { at_ms: 200, by: Some(WokenBy::Owner) })?,
        "explicit owner wake.fire_now must bypass autonomous depth cap"
    );
    assert!(skip_reaction_depth_once(&tx, "r", "manager", "cadence", &trigger, 200)?);
    assert!(!skip_reaction_depth_once(&tx, "r", "manager", "cadence", &trigger, 201)?);
    // A new owner `input.received` resets autonomous reaction depth to 0.
    let latest = latest_seq(&tx, "r")?;
    append_explicit(
        &tx,
        "r",
        "input.received",
        latest,
        json!({"id": "owner-1", "target": "core", "parts": [{"type": "text", "text": "continue"}]}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("owner"),
            subject: SubjectId::Run("r"),
            turn: None,
            kind_version: 1,
        },
    )?;
    assert_eq!(reaction_depth(&tx, "r")?.occupied(), 0);
    assert!(reaction_depth_allows(&tx, "r", &trigger)?);
    tx.commit()?;
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn manager_turn_settled_signal_skips_manager_initiated_core_turns() -> Result<()> {
    let dir = std::env::temp_dir().join(format!("sc-wake-loop-{}", std::process::id()));
    if dir.exists() {
        std::fs::remove_dir_all(&dir)?;
    }
    std::fs::create_dir_all(&dir)?;
    let mut db = crate::journal::open(&dir)?;
    db.execute("INSERT INTO runs(run) VALUES('r')", [])?;
    let tx = db.transaction()?;
    let wake_seq = append_explicit(
        &tx,
        "r",
        WAKE_FIRED,
        0,
        json!({"key": super::core_manager::KEY, "role": "core", "trigger": {"signal": {"kind": "agent.message", "seq": 1}}, "observed_at": 1}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake"),
            subject: SubjectId::Wake(super::core_manager::KEY),
            turn: None,
            kind_version: 1,
        },
    )?;
    let reserved_seq = append_explicit(
        &tx,
        "r",
        "turn.reserved",
        wake_seq,
        json!({"id": "woken-1", "role": "core"}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn("woken-1"),
            subject: SubjectId::Turn("woken-1"),
            turn: Some("woken-1"),
            kind_version: 1,
        },
    )?;
    let finished_payload = r#"{"outcome":{"kind":"completed"}}"#;
    let finished_seq = append_explicit(
        &tx,
        "r",
        "turn.finished",
        reserved_seq,
        json!({"outcome": {"kind": "completed"}}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn("woken-1"),
            subject: SubjectId::Turn("woken-1"),
            turn: Some("woken-1"),
            kind_version: 1,
        },
    )?;
    let source = SignalSource::TurnSettled { role: "core".to_owned() };
    assert!(
        !allows_signal_in_tx(&tx, "r", finished_seq, "manager", "signal:turn.settled:core", &source, finished_payload)?,
        "Manager must not auto-wake on a Core turn started by message:manager"
    );
    tx.commit()?;
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}

#[test]
fn policy_reaction_depth_queries_use_partial_indexes() -> Result<()> {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)?
        .as_nanos();
    let dir = std::env::temp_dir().join(format!("sc-wake-idx-{}-{nonce}", std::process::id()));
    std::fs::create_dir_all(&dir)?;
    let db = crate::journal::open(&dir)?;
    let plan = |sql: &str| -> Result<String> {
        let mut stmt = db.prepare(&format!("EXPLAIN QUERY PLAN {sql}"))?;
        let lines = stmt
            .query_map([], |row| row.get::<_, String>(3))?
            .collect::<rusqlite::Result<Vec<_>>>()?;
        Ok(lines.join("\n"))
    };
    let owner_plan = plan(
        "SELECT coalesce(max(e.seq), 0)
         FROM events e
         LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
         WHERE e.run='r'
           AND e.kind='input.received'
           AND coalesce(json_extract(m.actor,'$.kind'), 'owner')='owner'
           AND json_extract(e.payload,'$.sender') IS NULL",
    )?;
    assert!(owner_plan.contains("wakes_owner_inputs"), "{owner_plan}");

    let fired_plan = plan(&format!(
        "SELECT count(*) FROM events e
         WHERE e.run='r' AND e.seq>0 AND e.kind='{WAKE_FIRED}'
           AND coalesce(json_extract(e.payload,'$.trigger.deadline.by'),'')!='owner'
           AND NOT EXISTS(
               SELECT 1 FROM input_queue q
               WHERE q.run=e.run AND q.message_seq=e.seq AND q.status='not_delivered'
           )"
    ))?;
    assert!(fired_plan.contains("wakes_autonomous_fired"), "{fired_plan}");

    let skipped = super::stale_card::WAKE_SKIPPED;
    let skipped_plan = plan(&format!(
        "SELECT EXISTS(
             SELECT 1 FROM events
             WHERE run='r' AND seq>0 AND kind='{skipped}'
               AND json_extract(payload,'$.role')='manager'
               AND json_extract(payload,'$.key')='cadence'
               AND json_extract(payload,'$.reason')='reaction_depth_exceeded'
         )"
    ))?;
    assert!(skipped_plan.contains("wakes_reaction_depth_skipped"), "{skipped_plan}");

    drop(db);
    let _ = std::fs::remove_dir_all(&dir);
    Ok(())
}
