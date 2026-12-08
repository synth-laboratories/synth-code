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

use anyhow::{Result, anyhow};
use engine_core::lifecycle::Run as RunLifecycle;
use rusqlite::{Connection, Transaction, params};
use serde_json::json;

use super::{Condition, SignalSource, latest_seq, register, rearm::CADENCE_KEY};
use crate::journal::append_explicit;
use crate::profile_agents::{self, AgentEntry, Cadence, ToolCatalog, store};
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

/// The journaled fact marking a run's agents as armed. Once per run.
pub(crate) const AGENT_WAKES_ARMED: &str = "agent_wakes.armed";

/// Key prefix of a policy signal wake; the suffix is the signal as written in the profile.
pub(crate) const SIGNAL_KEY_PREFIX: &str = "signal:";

const MS_PER_SECOND: i64 = 1_000;

/// The policy signal wake key for `signal` as written in profile data.
pub(crate) fn signal_key(signal: &str) -> String {
    format!("{SIGNAL_KEY_PREFIX}{}", signal.trim())
}

/// Arm every active, configured run not yet armed, and every run whose active agent set a
/// later configure applied after its last arm ([`configure_agents`]). Returns the runs armed;
/// a run whose pass armed nothing over nothing ([`Armed::Unchanged`]) is not among them.
pub(crate) fn start_runs(tx: &Transaction<'_>, observed_ms: i64) -> Result<Vec<String>> {
    let mut statement = tx.prepare(
        "SELECT s.run FROM run_state s WHERE s.phase=?1
         AND EXISTS(SELECT 1 FROM profiles p WHERE p.run=s.run)
         AND (NOT EXISTS(SELECT 1 FROM events e WHERE e.run=s.run AND e.kind=?2)
              OR (SELECT json_extract(v.change,'$.op')='configure' AND v.version >
                         (SELECT max(json_extract(e.payload,'$.version')) FROM events e
                          WHERE e.run=s.run AND e.kind=?2)
                  FROM agent_profile_versions v WHERE v.run=s.run
                  ORDER BY v.version DESC LIMIT 1))
         ORDER BY s.run",
    )?;
    let runs = statement
        .query_map(params![RunLifecycle::Active.phase(), AGENT_WAKES_ARMED], |r| {
            r.get::<_, String>(0)
        })?
        .collect::<Result<Vec<_>, _>>()?;
    let mut armed = Vec::new();
    for run in runs {
        if let Armed::Journaled = start(tx, &run, observed_ms)? {
            armed.push(run);
        }
    }
    Ok(armed)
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
        super::clear_role(tx, run, &gone.name)?;
    }
    let configured = configure_seq(tx, run)?;
    let mut registered = Vec::new();
    for agent in enabled {
        let unchanged = previous.iter().any(|old| old == agent);
        for (key, condition) in conditions(agent, observed_ms)? {
            if !unchanged {
                register_after(tx, run, &agent.name, &key, &condition, configured)?;
            }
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
fn conditions(agent: &AgentEntry, observed_ms: i64) -> Result<Vec<(String, Condition)>> {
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
    let agents = match (profile.subagents_enabled(), profile.agents) {
        (false, _) => Vec::new(),
        (true, Some(agents)) => agents,
        (true, None) => profile_agents::defaults()?,
    };
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    store::seed(db, run, &agents, &catalog, &store::ChangeActor::User)
}

/// SYN-6299: a configure that leaves the subagents pack on applies its agents (or seeds the
/// shipped defaults when `agents` is omitted over an empty active set); it is never accepted
/// and ignored. Before the run is seeded nothing happens here (the seed reads this profile).
/// Explicit `Some(vec![])` stays empty; an already non-empty set is left intact when `agents`
/// is omitted. The set already in effect is a no-op. Over an empty set (the pack was off at
/// start) it applies at once and the ticker arms it as at run start; over a non-empty set it
/// is staged for the next turn boundary like any agent change.
pub(crate) fn configure_agents(db: &Connection, run: &str, profile: &crate::profiles::Profile) -> Result<()> {
    if !profile.subagents_enabled() {
        return Ok(());
    }
    let Some(active) = store::active(db, run)? else {
        return Ok(());
    };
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
    let catalog = ToolCatalog::new(crate::tool_registry::catalog_names());
    if active.agents.is_empty() {
        store::apply_over_empty(db, run, agents, &catalog, &store::ChangeActor::User)?;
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
