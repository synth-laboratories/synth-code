//! General wake journal (SIDE_AGENTS_SPEC.md §2): durable `Deadline` and `Signal`
//! wakes any role can register, fired by the ticker with driver-observed time.
//!
//! Time is an observation: nothing here reads the clock. The ticker passes
//! `observed_ms`, records it as `observed_at`, and tests inject it.
//!
//! Each `(run, role, key)` holds at most one live wake; registering again replaces
//! it. A fired wake is marked `fired` in the same transaction that journals its
//! `wake.fired` fact and queues it as an input to its role, so a restart never
//! fires it twice and the ticker's claim picks it up under the input-queue rules.

mod idle_cadence;
pub(crate) mod condition;
pub(crate) mod core_job_failure;
pub(crate) mod core_manager;
pub(crate) mod deadline;
pub(crate) mod delivery;
pub(crate) mod job_source; // 06B D2
pub(crate) mod monitor_payload;
mod pending;
pub(crate) mod policy;
pub(crate) mod rearm;
pub(crate) mod schedule;
pub(crate) mod stale_card; // lane:followups
pub(crate) mod ticker;

use anyhow::Result;
use engine_core::input_queue::{Part, Submission};
use engine_core::lifecycle::EntityId;
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::{Value, json};

use crate::journal::append_explicit;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::set_aside::{self, RowKind};
use pending::Row;
pub(crate) use condition::{Condition, SignalSource};

/// Migration step `wakes_v1`: appended to the journal schema, idempotent.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS wakes(
    run TEXT NOT NULL REFERENCES runs,
    role TEXT NOT NULL,
    key TEXT NOT NULL,
    condition TEXT NOT NULL,
    state TEXT NOT NULL,
    after_seq INTEGER NOT NULL,
    due_ms INTEGER,
    PRIMARY KEY(run,role,key));
CREATE INDEX IF NOT EXISTS wakes_live ON wakes(state,due_ms);
CREATE TABLE IF NOT EXISTS wake_deliveries(
    schema_version INTEGER NOT NULL DEFAULT 1 CHECK(schema_version=1),
    run TEXT NOT NULL REFERENCES runs,
    role TEXT NOT NULL,
    condition TEXT NOT NULL,
    trigger_seq INTEGER NOT NULL,
    wake_key TEXT NOT NULL,
    trigger_kind TEXT NOT NULL,
    activation_key TEXT,
    disposition TEXT NOT NULL CHECK(disposition IN ('queued','completed','superseded','role_removed','deduplicated')),
    wake_seq INTEGER,
    input_id TEXT,
    observed_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    detail TEXT,
    PRIMARY KEY(run,role,condition,trigger_seq));
CREATE INDEX IF NOT EXISTS wake_deliveries_activation
    ON wake_deliveries(run,role,activation_key)
    WHERE activation_key IS NOT NULL AND disposition IN ('queued','completed');
CREATE INDEX IF NOT EXISTS wake_deliveries_role_open
    ON wake_deliveries(run,role,disposition)
    WHERE disposition='queued';
CREATE INDEX IF NOT EXISTS wakes_owner_inputs
    ON events(run,kind,seq DESC)
    WHERE kind='input.received' AND json_extract(payload,'$.sender') IS NULL;
CREATE INDEX IF NOT EXISTS wakes_autonomous_fired
    ON events(run,kind,seq)
    WHERE kind='wake.fired' AND coalesce(json_extract(payload,'$.trigger.deadline.by'),'')!='owner';
CREATE INDEX IF NOT EXISTS wakes_reaction_depth_skipped
    ON events(run,json_extract(payload,'$.role'),json_extract(payload,'$.key'),seq)
    WHERE kind='wake.skipped' AND json_extract(payload,'$.reason')='reaction_depth_exceeded';";

pub(crate) const DESCRIPTION_SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS temper_descriptions(
    run TEXT NOT NULL REFERENCES runs,
    kind TEXT NOT NULL,
    item_key TEXT NOT NULL,
    description TEXT NOT NULL,
    PRIMARY KEY(run,kind,item_key));";

/// Maximum word count for a Temper UI description (Grok Build style).
pub(crate) const TEMPER_DESCRIPTION_MAX_WORDS: usize = 7;

/// Clamp a Temper UI description to at most 7 clean words.
pub(crate) fn clamp_seven_words(raw: Option<&str>) -> Option<String> {
    let text = raw?.trim();
    if text.is_empty() {
        return None;
    }
    let words: Vec<&str> = text.split_whitespace().take(TEMPER_DESCRIPTION_MAX_WORDS).collect();
    if words.is_empty() { None } else { Some(words.join(" ")) }
}

/// Persist or clear a 7-word max UI description for a wake or monitor.
pub(crate) fn save_description(
    tx: &Transaction<'_>,
    run: &str,
    kind: &str,
    item_key: &str,
    raw: Option<&str>,
) -> Result<Option<String>> {
    // Journal open owns the migration. A legacy writer can still hold a
    // transaction on a journal that predates it. Only that case needs DDL.
    let initialized: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='temper_descriptions')",
        [],
        |row| row.get(0),
    )?;
    if !initialized {
        tx.execute_batch(DESCRIPTION_SCHEMA)?;
    }
    let clamped = clamp_seven_words(raw);
    match &clamped {
        Some(desc) => {
            tx.execute(
                "INSERT INTO temper_descriptions(run,kind,item_key,description) VALUES(?1,?2,?3,?4)
                 ON CONFLICT(run,kind,item_key) DO UPDATE SET description=excluded.description",
                params![run, kind, item_key, desc],
            )?;
        }
        None => {
            tx.execute(
                "DELETE FROM temper_descriptions WHERE run=?1 AND kind=?2 AND item_key=?3",
                params![run, kind, item_key],
            )?;
        }
    }
    Ok(clamped)
}

/// The journaled kind of a fired wake: an input to its role.
pub(crate) const WAKE_FIRED: &str = "wake.fired";

/// Input-id prefix of a fired wake's queued input; the suffix is the `wake.fired`
/// seq, so each firing is one input. Distinct from the advisor's reserved `wake-`.
pub(crate) const WOKEN_INPUT_PREFIX: &str = "woken-";

/// Wake key emitted when `messaging::deliver` queues an `agent.message` to an enabled side agent.
pub(crate) const MESSAGE_KEY: &str = "message";

/// Durable wake lifecycle. `Armed` is a signal wake whose event matched and that
/// now waits out a delay (`approval.pending` over N minutes).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum WakeState {
    Live,
    Armed,
    Fired,
    Cleared,
}

impl WakeState {
    pub(crate) const fn as_str(self) -> &'static str {
        match self {
            Self::Live => "live",
            Self::Armed => "armed",
            Self::Fired => "fired",
            Self::Cleared => "cleared",
        }
    }
}

pub(crate) use monitor_payload::MonitorPayload;

/// Why a wake with a time fired.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum WokenBy {
    /// Its time was up.
    Time,
    /// The owner brought it forward.
    Owner,
}

/// What made a wake fire. Wire (`trigger` in `wake.fired`): `{"deadline":{"at_ms","by"}}`,
/// `{"signal":{"kind","seq"}}` or `{"monitor":{monitor, snapshot, observed_at}}`.
#[derive(Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Trigger {
    Deadline {
        at_ms: i64,
        /// None in a journal of 0.0.7, which does not say it.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        by: Option<WokenBy>,
    },
    Signal { kind: String, seq: i64 },
    /// A fired monitor (spec §2.1).
    Monitor(Box<MonitorPayload>),
}

/// The turn a fired wake's queued input becomes. Typed, so no caller parses ids.
#[allow(dead_code, reason = "Woken is built through input(); Advice by advice::ready_identity")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum TurnIdentity {
    /// A general wake: input `woken-<fired seq>`, caused by the `wake.fired` fact.
    Woken,
    /// An advice-keyed wake: input `wake-{grade}`, caused by the advice wake event,
    /// so `roles` routes it through `advice::wake_delivery` and `advice::reserve`.
    Advice { grade: i64, wake: i64 },
}

impl TurnIdentity {
    /// `(input id, cause seq)` for the input queued by the wake fired at `fired_seq`.
    pub(crate) fn input(self, fired_seq: i64) -> (String, i64) {
        match self {
            Self::Woken => (format!("{WOKEN_INPUT_PREFIX}{fired_seq}"), fired_seq),
            Self::Advice { grade, wake } => (format!("wake-{grade}"), wake),
        }
    }
}

/// One wake fired by a ticker pass.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct FiredWake {
    pub(crate) run: String,
    pub(crate) role: String,
    pub(crate) key: String,
    pub(crate) trigger: Trigger,
    pub(crate) seq: i64,
}

/// The result of one ticker pass.
#[derive(Debug, Default, PartialEq)]
pub(crate) struct Pass {
    pub(crate) fired: Vec<FiredWake>,
    /// Earliest pending deadline; `None` means no time-based wake is pending.
    pub(crate) next_due_ms: Option<i64>,
    /// Approved automation commands the driver must launch now that this pass has committed.
    pub(crate) launches: Vec<crate::automations::jobs::Launch>,
}

impl Pass {
    pub(crate) fn look_again(&mut self, due_ms: i64) {
        self.next_due_ms = Some(self.next_due_ms.map_or(due_ms, |next| next.min(due_ms)));
    }

    /// Take over what one row's own pass found.
    pub(crate) fn absorb(&mut self, row: Self) {
        self.fired.extend(row.fired);
        self.launches.extend(row.launches);
        if let Some(due_ms) = row.next_due_ms {
            self.look_again(due_ms);
        }
    }
}

/// Register (or replace) the wake at `(run, role, key)`. Signal wakes only match
/// events committed after registration.
pub(crate) fn register(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    condition: &Condition,
) -> Result<()> {
    let after_seq = latest_seq(tx, run)?;
    register_after(tx, run, role, key, condition, after_seq)
}

/// [`register`] with an explicit start: signal wakes match events committed after
/// `after_seq`. A caller registering on behalf of an already-committed trigger
/// passes `trigger - 1`, so that trigger itself matches.
pub(crate) fn register_after(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    condition: &Condition,
    after_seq: i64,
) -> Result<()> {
    let due_ms = match condition {
        Condition::Deadline { at_ms } => Some(*at_ms),
        Condition::Signal { .. } => None,
    };
    tx.execute(
        "INSERT INTO wakes(run,role,key,condition,state,after_seq,due_ms) VALUES(?,?,?,?,?,?,?)
         ON CONFLICT(run,role,key) DO UPDATE SET condition=excluded.condition,
           state=excluded.state,after_seq=excluded.after_seq,due_ms=excluded.due_ms",
        params![
            run,
            role,
            key,
            condition.encode()?,
            WakeState::Live.as_str(),
            after_seq,
            due_ms
        ],
    )?;
    Ok(())
}

/// A role leaving the run's agent set clears its pending wakes and records `role_removed`
/// on any still-queued or in-flight wake deliveries so nothing is left orphaned.
pub(crate) fn clear_role(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    observed_ms: i64,
) -> Result<usize> {
    let cleared = tx.execute(
        "UPDATE wakes SET state=? WHERE run=? AND role=? AND state IN (?,?)",
        params![
            WakeState::Cleared.as_str(),
            run,
            role,
            WakeState::Live.as_str(),
            WakeState::Armed.as_str()
        ],
    )?;
    delivery::mark_role_removed(tx, run, role, observed_ms)?;
    Ok(cleared)
}

/// An ended run clears its wakes, so a sleeping role costs nothing afterwards.
pub(crate) fn clear_run(tx: &Transaction<'_>, run: &str) -> Result<usize> {
    Ok(tx.execute(
        "UPDATE wakes SET state=? WHERE run=? AND state IN (?,?)",
        params![
            WakeState::Cleared.as_str(),
            run,
            WakeState::Live.as_str(),
            WakeState::Armed.as_str()
        ],
    )?)
}

/// One ticker pass at driver-observed time `observed_ms`: fire due deadlines,
/// match signal wakes against events committed since the last pass, journal each
/// fired wake as `wake.fired {key, trigger, observed_at}`. Fired wakes whose woken
/// turn has settled are first re-armed by their agent's policy ([`rearm`]).
pub(crate) fn tick(tx: &Transaction<'_>, observed_ms: i64) -> Result<Pass> {
    let mut fired = Vec::new();
    let mut held = false;
    delivery::mark_completed(tx, observed_ms)?;
    policy::start_runs(tx, observed_ms)?;
    rearm::settled(tx, observed_ms)?;
    for key in pending::keys(tx)? {
        match set_aside::guard(tx, key.row(RowKind::Wake), observed_ms, || attend(tx, &key, observed_ms))? {
            Some(Attended::Fired(wake)) => fired.push(wake),
            Some(Attended::Quiet) => {}
            Some(Attended::Held) | None => held = true,
        }
    }
    let next_due_ms = tx.query_row(
        "SELECT min(due_ms) FROM wakes WHERE state IN (?1,?2) AND due_ms IS NOT NULL AND (NOT ?3 OR due_ms>?4)",
        // A held wake is overdue. It fires on the pass that starts one of the waiting reviews. One
        // that was set aside is overdue too, and `ticker::journal_pass` asks for its next try.
        params![WakeState::Live.as_str(), WakeState::Armed.as_str(), held, observed_ms],
        |row| row.get(0),
    )?;
    Ok(Pass { fired, next_due_ms, ..Pass::default() })
}

/// What a pass did with one wake.
enum Attended {
    Quiet,
    /// Its agent has as many reviews waiting as its limit allows.
    Held,
    Fired(FiredWake),
}

fn attend(tx: &Transaction<'_>, key: &pending::Key, observed_ms: i64) -> Result<Attended> {
    let Some(row) = pending::load(tx, key)? else { return Ok(Attended::Quiet) };
    let Some(trigger) = evaluate(tx, &row, observed_ms)? else { return Ok(Attended::Quiet) };
    if idle_cadence::skip(tx, &row, &trigger, observed_ms)? {
        return Ok(Attended::Quiet);
    }
    if crate::review_limit::holds(tx, &row.run, &row.role, &row.key, &row.condition)? {
        return Ok(Attended::Held);
    }
    if !policy::reaction_depth_allows(tx, &row.run, &trigger)? {
        policy::skip_reaction_depth_once(tx, &row.run, &row.role, &row.key, &trigger, observed_ms)?;
        return Ok(Attended::Held);
    }
    fire(tx, row, trigger, observed_ms).map(Attended::Fired)
}

fn evaluate(tx: &Transaction<'_>, row: &Row, observed_ms: i64) -> Result<Option<Trigger>> {
    if let Some(due) = row.due_ms
        && observed_ms >= due
    {
        let trigger = match &row.condition {
            Condition::Deadline { at_ms } => Trigger::Deadline { at_ms: *at_ms, by: Some(WokenBy::Time) },
            Condition::Signal { source } => Trigger::Signal {
                kind: stale_card::kind_at(tx, &row.run, row.after_seq)?
                    .unwrap_or_else(|| source.event_kind().to_owned()),
                seq: row.after_seq,
            },
        };
        if row.state == WakeState::Armed
            && stale_card::card_state(tx, &row.run, row.after_seq)? == stale_card::CardState::Answered
        {
            return skip_answered(tx, row, &trigger, observed_ms);
        }
        let encoded = row.condition.encode()?;
        let (trigger_seq, _) = delivery::trigger_identity(&trigger, row.after_seq);
        if delivery::exists(tx, &row.run, &row.role, &encoded, trigger_seq)? {
            tx.execute(
                "UPDATE wakes SET state=? WHERE run=? AND role=? AND key=?",
                params![WakeState::Fired.as_str(), row.run, row.role, row.key],
            )?;
            return Ok(None);
        }
        return Ok(Some(trigger));
    }
    let Condition::Signal { source } = &row.condition else {
        return Ok(None);
    };
    if row.state == WakeState::Armed {
        return Ok(None);
    }
    let latest = latest_seq(tx, &row.run)?;
    let matched = first_match(tx, row, source, observed_ms)?;
    match (matched, source.delay_ms()) {
        (Some((seq, kind)), None) => Ok(Some(Trigger::Signal { kind, seq })),
        (Some((seq, _)), Some(delay)) => {
            arm(tx, row, seq, observed_ms.saturating_add(delay))?;
            Ok(None)
        }
        (None, _) => {
            advance(tx, row, latest)?;
            Ok(None)
        }
    }
}

/// The first event after `after_seq` of any of `source`'s kinds that matches it:
/// `(seq, kind)`, so a fired trigger names the kind that actually matched. Native
/// domain facts (grades) are journaled as `source.fact`; their own kind is matched.
fn first_match(
    tx: &Transaction<'_>,
    wake: &Row,
    source: &SignalSource,
    observed_ms: i64,
) -> Result<Option<(i64, String)>> {
    let run = wake.run.as_str();
    let role = wake.role.as_str();
    let after_seq = wake.after_seq;
    let encoded_condition = wake.condition.encode()?;
    let kinds = serde_json::to_string(source.event_kinds())?;
    let mut statement = tx.prepare(
        "SELECT seq,kind,payload,role FROM (
           SELECT e.seq,
             CASE WHEN e.kind='source.fact' AND json_extract(e.payload,'$.source') GLOB 'native-*'
                  THEN json_extract(e.payload,'$.kind') ELSE e.kind END AS kind,
             e.payload,t.role FROM events e
           LEFT JOIN fact_metadata m ON m.run=e.run AND m.seq=e.seq
           LEFT JOIN turns t ON t.run=e.run AND t.id=m.turn
           WHERE e.run=?1 AND e.seq>?2)
         WHERE kind IN (SELECT value FROM json_each(?3))
         ORDER BY seq",
    )?;
    let rows = statement
        .query_map(params![run, after_seq, kinds], |r| {
            Ok((
                r.get::<_, i64>(0)?,
                r.get::<_, String>(1)?,
                r.get::<_, String>(2)?,
                r.get::<_, Option<String>>(3)?,
            ))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    let entry = if *source == SignalSource::MonitorableSource {
        let entry = crate::profile_agents::store::active(tx, run)?
            .and_then(|set| set.agents.into_iter().find(|agent| agent.name == role));
        let Some(entry) = entry else { return Ok(None) };
        Some(entry)
    } else {
        None
    };
    for (seq, kind, payload, turn_role) in rows {
        if let Some(entry) = &entry {
            let launch = crate::side_judge::registered_launch(&serde_json::from_str(&payload)?);
            if !launch.is_some_and(|launch| entry.monitor_templates.iter().any(|t| t.launch == launch.kind)) {
                continue;
            }
        }
        if !source.matches(&payload, turn_role.as_deref())?
            || !policy::allows_signal_in_tx(tx, run, seq, &wake.role, &wake.key, source, &payload)?
        {
            continue;
        }
        if delivery::exists(tx, run, role, &encoded_condition, seq)? {
            continue;
        }
        if matches!(source, SignalSource::UserAsked { .. })
            && crate::input_queue::is_direct_request(tx, run, role, seq)?
        {
            let direct_id = delivery::direct_input_id(tx, run, role, seq)?;
            delivery::record_skipped(
                tx,
                &delivery::NewDelivery {
                    run,
                    role,
                    condition: &encoded_condition,
                    trigger_seq: seq,
                    wake_key: &wake.key,
                    trigger_kind: &kind,
                    activation_key: None,
                    observed_at: observed_ms,
                },
                delivery::DeliveryDisposition::Superseded,
                direct_id.as_deref(),
                "direct_owner_request",
            )?;
            continue;
        }
        if let Some(activation) = delivery::registration_activation_key(source, &payload)?
            && delivery::has_sibling_registration_delivery(tx, run, role, &activation, &kind)?
        {
            delivery::record_skipped(
                tx,
                &delivery::NewDelivery {
                    run,
                    role,
                    condition: &encoded_condition,
                    trigger_seq: seq,
                    wake_key: &wake.key,
                    trigger_kind: &kind,
                    activation_key: Some(&activation),
                    observed_at: observed_ms,
                },
                delivery::DeliveryDisposition::Deduplicated,
                None,
                "logical_source_activation",
            )?;
            continue;
        }
        if source.delay_ms().is_none()
            || stale_card::card_state(tx, run, seq)? == stale_card::CardState::Pending
        {
            return Ok(Some((seq, kind)));
        }
    }
    Ok(None)
}

/// An armed delayed wake whose card was answered before the threshold: journal the skip,
/// go back to watching from that card (a later card still arms), and evaluate again now.
fn skip_answered(tx: &Transaction<'_>, row: &Row, trigger: &Trigger, observed_ms: i64) -> Result<Option<Trigger>> {
    stale_card::journal_skip(
        tx,
        &row.run,
        &row.role,
        &row.key,
        trigger,
        stale_card::SkipReason::CardAnswered,
        observed_ms,
    )?;
    tx.execute(
        "UPDATE wakes SET state=?,due_ms=NULL WHERE run=? AND role=? AND key=?",
        params![WakeState::Live.as_str(), row.run, row.role, row.key],
    )?;
    let watching = Row {
        run: row.run.clone(),
        role: row.role.clone(),
        key: row.key.clone(),
        condition: row.condition.clone(),
        state: WakeState::Live,
        after_seq: row.after_seq,
        due_ms: None,
    };
    evaluate(tx, &watching, observed_ms)
}

fn arm(tx: &Transaction<'_>, row: &Row, seq: i64, due_ms: i64) -> Result<()> {
    tx.execute(
        "UPDATE wakes SET state=?,after_seq=?,due_ms=? WHERE run=? AND role=? AND key=?",
        params![
            WakeState::Armed.as_str(),
            seq,
            due_ms,
            row.run,
            row.role,
            row.key
        ],
    )?;
    Ok(())
}

fn advance(tx: &Transaction<'_>, row: &Row, latest: i64) -> Result<()> {
    if latest > row.after_seq {
        tx.execute(
            "UPDATE wakes SET after_seq=? WHERE run=? AND role=? AND key=?",
            params![latest, row.run, row.role, row.key],
        )?;
    }
    Ok(())
}

fn fire(tx: &Transaction<'_>, row: Row, trigger: Trigger, observed_ms: i64) -> Result<FiredWake> {
    let encoded_condition = row.condition.encode()?;
    let next_after_seq = match &trigger {
        Trigger::Signal { seq, .. } => row.after_seq.max(*seq),
        Trigger::Deadline { .. } | Trigger::Monitor(_) => row.after_seq,
    };
    let activation_key = match (&row.condition, &trigger) {
        (Condition::Signal { source }, Trigger::Signal { seq, .. }) => {
            delivery::activation_key_for_event(tx, &row.run, source, *seq)?
        }
        _ => None,
    };
    let changed = tx.execute(
        "UPDATE wakes SET state=?, after_seq=? WHERE run=? AND role=? AND key=? AND state=?",
        params![
            WakeState::Fired.as_str(),
            next_after_seq,
            row.run,
            row.role,
            row.key,
            row.state.as_str()
        ],
    )?;
    anyhow::ensure!(
        changed == 1,
        "wake_state_changed: run={} role={} key={}",
        row.run,
        row.role,
        row.key
    );
    let (fired, input_id) = emit(tx, row.run.clone(), row.role.clone(), row.key.clone(), trigger, observed_ms)?
        .ok_or_else(|| anyhow::anyhow!("wake_reaction_depth_blocked: run={} role={} key={}", row.run, row.role, row.key))?;
    let (trigger_seq, trigger_kind) = delivery::trigger_identity(&fired.trigger, fired.seq);
    delivery::record_queued(
        tx,
        &delivery::NewDelivery {
            run: &fired.run,
            role: &fired.role,
            condition: &encoded_condition,
            trigger_seq,
            wake_key: &fired.key,
            trigger_kind,
            activation_key: activation_key.as_deref(),
            observed_at: observed_ms,
        },
        fired.seq,
        input_id.as_deref(),
    )?;
    Ok(fired)
}

/// Wake `role` when `messaging::deliver` queues an `agent.message` at `msg_seq`, coalescing
/// while an unclaimed `message` wake input is already queued for `(run, role)`.
pub(crate) fn fire_message(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    msg_seq: i64,
    observed_ms: i64,
) -> Result<Option<FiredWake>> {
    let already_queued: bool = tx.query_row(
        "SELECT EXISTS(
             SELECT 1 FROM input_queue q
             JOIN events e ON e.run = q.run AND e.seq = q.message_seq
             WHERE q.run = ?1 AND q.target = ?2 AND q.status = ?3
               AND e.kind = ?4 AND json_extract(e.payload, '$.key') = ?5
         )",
        params![
            run,
            role,
            engine_core::lifecycle::Input::Queued.phase(),
            WAKE_FIRED,
            MESSAGE_KEY,
        ],
        |row| row.get(0),
    )?;
    if already_queued {
        return Ok(None);
    }
    let trigger = Trigger::Signal {
        kind: "agent.message".to_owned(),
        seq: msg_seq,
    };
    Ok(emit(
        tx,
        run.to_owned(),
        role.to_owned(),
        MESSAGE_KEY.to_owned(),
        trigger,
        observed_ms,
    )?
    .map(|(fired, _)| fired))
}

/// Wake `role` for a fired monitor through the same journal + input path as any wake,
/// returning both the committed `wake.fired` record and its queued input id, or `None`
/// when `MAX_REACTION_DEPTH` blocks autonomous wake emission.
pub(crate) fn fire_monitor_with_input(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    monitor_id: &str,
    payload: MonitorPayload,
    observed_ms: i64,
) -> Result<Option<(FiredWake, Option<String>)>> {
    let source_json = serde_json::to_string(&payload.monitor.spec.source)?;
    emit_inner(
        tx,
        run.to_owned(),
        role.to_owned(),
        format!("monitor:{monitor_id}"),
        Trigger::Monitor(Box::new(payload)),
        observed_ms,
        SupersedeTarget::MonitorSource(source_json),
        None,
    )
}

/// Wake the owner at the start of a failed probe sequence and at quarantine.
/// The durable failure fact causes the wake and the input carries redacted diagnostics.
/// Returns `None` when `MAX_REACTION_DEPTH` blocks autonomous wake emission.
pub(crate) fn fire_probe_failure(
    tx: &Transaction<'_>,
    run: &str,
    notice: &crate::monitors::tick::ProbeFailureNotice,
    fact_seq: i64,
    observed_ms: i64,
) -> Result<Option<FiredWake>> {
    let monitor_id = &notice.monitor_id;
    let (key, kind) = if notice.failure.quarantined {
        ("probe_quarantined", crate::monitors::facts::MONITOR_PROBE_QUARANTINED)
    } else {
        ("probe_failed", crate::monitors::facts::MONITOR_PROBE_REFUSED)
    };
    Ok(emit_inner(
        tx,
        run.to_owned(),
        notice.owner_role.clone(),
        format!("{key}:{monitor_id}"),
        Trigger::Signal {
            kind: kind.to_owned(),
            seq: fact_seq,
        },
        observed_ms,
        SupersedeTarget::WakeKey,
        Some(json!({ "monitor_id": monitor_id, "message": notice.wake_message() })),
    )?
    .map(|(fired, _)| fired))
}

/// Receipt returned by `wake.fire_now`.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
pub(crate) struct WakeFireReceipt {
    pub(crate) role: String,
    pub(crate) key: String,
    pub(crate) trigger: String,
    pub(crate) wake_seq: i64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) input_id: Option<String>,
}

/// The owner wakes `role` before its time: the wake named by `key`, or the next one. It fires as it
/// would by itself, so it is journaled, delivered once and gone from its own time. Only a wake that
/// waits for a time: firing one that waits for an event would tell the agent of an event that never came.
pub(crate) fn fire_now(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: Option<&str>,
    observed_ms: i64,
) -> Result<WakeFireReceipt> {
    let selected = tx
        .query_row(
            "SELECT key, condition, state, after_seq, due_ms FROM wakes
             WHERE run=?1 AND role=?2 AND (?3 IS NULL OR key=?3) AND state IN (?4,?5)
               AND json_extract(condition,'$.kind')='deadline'
             ORDER BY due_ms, key LIMIT 1",
            params![run, role, key, WakeState::Live.as_str(), WakeState::Armed.as_str()],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get(3)?,
                    row.get(4)?,
                ))
            },
        )
        .optional()?;
    let Some((key, condition, state, after_seq, due_ms)) = selected else {
        anyhow::bail!("wake_not_pending: run={run} role={role} key={}", key.unwrap_or("next"));
    };
    let row = Row {
        run: run.to_owned(),
        role: role.to_owned(),
        key,
        condition: Condition::decode(&condition)?,
        state: if state == WakeState::Armed.as_str() { WakeState::Armed } else { WakeState::Live },
        after_seq,
        due_ms,
    };
    let fired = fire(tx, row, Trigger::Deadline { at_ms: observed_ms, by: Some(WokenBy::Owner) }, observed_ms)?;
    let input_id = (!crate::advice::is_comparison_key(&fired.key)).then(|| TurnIdentity::Woken.input(fired.seq).0);
    Ok(WakeFireReceipt { role: fired.role, trigger: format!("wake:{}", fired.key), key: fired.key, wake_seq: fired.seq, input_id })
}

/// Wake Core when a launched swarm reaches a terminal state (`swarm.completed` at `seq`).
/// Returns `None` when `MAX_REACTION_DEPTH` blocks autonomous wake emission.
pub(crate) fn fire_swarm(
    tx: &Transaction<'_>,
    run: &str,
    swarm_id: &str,
    seq: i64,
    observed_ms: i64,
    detail: Value,
) -> Result<Option<FiredWake>> {
    let trigger = Trigger::Signal {
        kind: crate::swarms::COMPLETED_FACT.to_owned(),
        seq,
    };
    Ok(emit_inner(
        tx,
        run.to_owned(),
        "core".to_owned(),
        format!("swarm:{swarm_id}"),
        trigger,
        observed_ms,
        SupersedeTarget::WakeKey,
        Some(detail),
    )?
    .map(|(fired, _)| fired))
}

/// Wake `role` for the automation change recorded at `seq`. Each change is its own event, so none
/// supersedes another still queued. Returns `None` when `MAX_REACTION_DEPTH` blocks emission.
pub(crate) fn fire_automation(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
    seq: i64,
    observed_ms: i64,
    detail: Value,
) -> Result<Option<FiredWake>> {
    let trigger = Trigger::Signal { kind: crate::automations::store::TRANSITIONED.to_owned(), seq };
    Ok(emit_inner(
        tx, run.to_owned(), role.to_owned(), key.to_owned(), trigger, observed_ms, SupersedeTarget::WakeKey, Some(detail),
    )?
    .map(|(fired, _)| fired))
}

/// Emit a replacement or resolution wake bound to an existing occurrence, superseding only
/// `prior_input_id` when it is still queued. Returns `None` when `MAX_REACTION_DEPTH` blocks emission.
pub(crate) fn revise_monitor_wake(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    monitor_id: &str,
    prior_input_id: &str,
    payload: MonitorPayload,
    observed_ms: i64,
) -> Result<Option<(FiredWake, String)>> {
    let Some((fired, input_id)) = emit_inner(
        tx,
        run.to_owned(),
        role.to_owned(),
        format!("monitor:{monitor_id}"),
        Trigger::Monitor(Box::new(payload)),
        observed_ms,
        SupersedeTarget::InputId(prior_input_id.to_owned()),
        None,
    )?
    else {
        return Ok(None);
    };
    let input_id = input_id.unwrap_or_else(|| TurnIdentity::Woken.input(fired.seq).0);
    Ok(Some((fired, input_id)))
}

enum SupersedeTarget {
    WakeKey,
    MonitorSource(String),
    InputId(String),
}

fn emit(
    tx: &Transaction<'_>,
    run: String,
    role: String,
    key: String,
    trigger: Trigger,
    observed_ms: i64,
) -> Result<Option<(FiredWake, Option<String>)>> {
    emit_inner(tx, run, role, key, trigger, observed_ms, SupersedeTarget::WakeKey, None)
}

#[allow(clippy::too_many_arguments)]
fn emit_inner(
    tx: &Transaction<'_>,
    run: String,
    role: String,
    key: String,
    trigger: Trigger,
    observed_ms: i64,
    supersede: SupersedeTarget,
    detail: Option<Value>,
) -> Result<Option<(FiredWake, Option<String>)>> {
    // Central autonomous reaction-depth gate (RUST-003): all non-owner wake emitters pass
    // through here; only explicit owner `wake.fire_now` (`WokenBy::Owner`) bypasses the cap.
    if !policy::reaction_depth_allows(tx, &run, &trigger)? {
        policy::skip_reaction_depth_once(tx, &run, &role, &key, &trigger, observed_ms)?;
        return Ok(None);
    }
    struct Row {
        run: String,
        role: String,
        key: String,
    }
    let row = Row { run, role, key };
    let cause = match &trigger {
        Trigger::Signal { seq, .. } if *seq > 0 => *seq,
        Trigger::Monitor(payload) if payload.monitor_fact_seq.is_some_and(|seq| seq > 0) => {
            payload.monitor_fact_seq.unwrap_or(0)
        }
        _ => latest_seq(tx, &row.run)?,
    };
    if crate::advice::is_comparison_key(&row.key) {
        // An advice wake becomes its reserved advice turn (or a typed drop); the
        // turn's claim journals its one `wake.fired`, as before.
        let seq = crate::advice::delivery::fire(tx, &row.run, &row.key, cause)?;
        return Ok(Some((
            FiredWake {
                run: row.run,
                role: row.role,
                key: row.key,
                trigger,
                seq,
            },
            None,
        )));
    }
    let mut woken = json!({
        "key": row.key,
        "trigger": &trigger,
        "observed_at": observed_ms,
    });
    if let Some(detail) = detail {
        woken["detail"] = detail;
    }
    let seq = append_explicit(
        tx,
        &row.run,
        WAKE_FIRED,
        cause,
        json!({
            "key": row.key,
            "role": row.role,
            "trigger": &trigger,
            "observed_at": observed_ms,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::System("wake"),
            subject: SubjectId::Wake(&row.key),
            turn: None,
            kind_version: 1,
        },
    )?;
    let (input_id, input_cause) = TurnIdentity::Woken.input(seq);
    match supersede {
        SupersedeTarget::WakeKey => {
            // A monitor fire is a snapshot and a deadline a reminder, so the newest fire subsumes
            // a still-queued older one. A signal fire names one distinct event (an owner question
            // to a side agent, a registered source, a failed job), so every signal fire stays
            // queued (SYN-6629).
            if !matches!(trigger, Trigger::Signal { .. }) {
                crate::input_queue::supersede_queued_wakes(tx, &row.run, &row.role, &row.key)?;
            }
        }
        SupersedeTarget::MonitorSource(source_json) => {
            let superseded = crate::input_queue::supersede_queued_monitor_wakes(
                tx,
                &row.run,
                &row.role,
                &row.key,
                &source_json,
            )?;
            crate::monitors::store::mark_occurrences_superseded_by_inputs(tx, &row.run, &superseded)?;
        }
        SupersedeTarget::InputId(prior_id) => {
            crate::input_queue::supersede_input(tx, &row.run, &prior_id)?;
        }
    }
    crate::input_queue::enqueue_engine(
        tx,
        &row.run,
        Submission {
            id: EntityId(input_id.clone()),
            target: EntityId(row.role.clone()),
            parts: vec![Part::Text {
                text: crate::side_judge::woken_text(tx, &row.run, &row.role, woken)?, // lane:advisoragent
            }],
            expected_turn_id: None,
            cause_seq: Some(input_cause),
        },
        input_cause,
    )?;
    Ok(Some((
        FiredWake {
            run: row.run,
            role: row.role,
            key: row.key,
            trigger,
            seq,
        },
        Some(input_id),
    )))
}

fn latest_seq(tx: &Transaction<'_>, run: &str) -> Result<i64> {
    Ok(tx
        .query_row("SELECT max(seq) FROM events WHERE run=?", [run], |r| {
            r.get::<_, Option<i64>>(0)
        })
        .optional()?
        .flatten()
        .unwrap_or(0))
}


#[cfg(test)]
#[path = "wakes/wakes_tests.rs"]
mod tests;
