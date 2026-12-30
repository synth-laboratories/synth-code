//! `schedule_wake` and `cancel_wake` tool handlers (SIDE_AGENTS_SPEC.md §2, §3). The tools lane owns
//! advertisement and dispatch; this module owns the typed arguments and the write.
use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};

use super::Condition;
use crate::domain_refusal::DomainRefusalCode;
use crate::agent_tools::LaneTool;
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// `schedule_wake` arguments. The calling role is the step's actor, never an argument.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ScheduleWakeArgs {
    pub(crate) key: String,
    pub(crate) condition: Condition,
    #[serde(default)]
    pub(crate) description: Option<String>,
}

#[derive(Serialize)]
struct Scheduled<'a> {
    key: &'a str,
    role: &'a str,
    condition: &'a Condition,
    #[serde(skip_serializing_if = "Option::is_none")]
    description: Option<&'a str>,
}

/// Register (or replace) the caller's wake at `key` in the step's transaction.
/// An empty key, a key in the advice namespace, and a role the active profile cannot
/// assign are typed refusals.
pub(crate) fn schedule_wake(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    args: ScheduleWakeArgs,
) -> Result<ToolDispatch> {
    if let Some(code) = refusal(tx, step.run, step.actor, &args.key)? {
        return Ok(refused(ToolRefusalCode::Domain(code)));
    }
    super::register(tx, step.run, step.actor, &args.key, &args.condition)?;
    let item_key = format!("{}:{}", step.actor, args.key);
    let desc = super::save_description(tx, step.run, "wake", &item_key, args.description.as_deref())?;
    complete(&Scheduled {
        key: &args.key,
        role: step.actor,
        condition: &args.condition,
        description: desc.as_deref(),
    })
}

const WAKE_KEY_BYTES_MAX: usize = 128;
const ADVICE_KEY_PREFIX: &str = "advice:";
const MONITOR_KEY_PREFIX: &str = "monitor:";
const SWARM_KEY_PREFIX: &str = "swarm:";
const MESSAGE_KEY_PREFIX: &str = "message:";

fn has_prefix_ignore_ascii_case(text: &str, prefix: &str) -> bool {
    text.get(..prefix.len())
        .is_some_and(|head| head.eq_ignore_ascii_case(prefix))
}

/// Whether `key` belongs to a host-managed wake namespace (`advice:`, `cadence`, `signal:`,
/// `monitor:`, `swarm:`, `message`, or `message:*` including `message:manager`).
/// Matching is ASCII case-insensitive to mirror SQLite's `LIKE` exclusion and prevent agents
/// from overwriting, cancelling, or bypassing `WAITING_WAKES_MAX`.
pub(crate) fn is_reserved_key(key: &str) -> bool {
    let trimmed = key.trim();
    crate::advice::is_comparison_key(key)
        || crate::advice::is_comparison_key(trimmed)
        || has_prefix_ignore_ascii_case(trimmed, ADVICE_KEY_PREFIX)
        || trimmed.eq_ignore_ascii_case(super::rearm::CADENCE_KEY)
        || trimmed.eq_ignore_ascii_case(super::MESSAGE_KEY)
        || trimmed.eq_ignore_ascii_case(super::core_manager::KEY)
        || has_prefix_ignore_ascii_case(trimmed, super::policy::SIGNAL_KEY_PREFIX)
        || has_prefix_ignore_ascii_case(trimmed, MONITOR_KEY_PREFIX)
        || has_prefix_ignore_ascii_case(trimmed, SWARM_KEY_PREFIX)
        || has_prefix_ignore_ascii_case(trimmed, MESSAGE_KEY_PREFIX)
}

/// Why `role` may not register a wake at `key`; `None` admits it.
pub(crate) fn refusal(
    tx: &Transaction<'_>,
    run: &str,
    role: &str,
    key: &str,
) -> Result<Option<DomainRefusalCode>> {
    if key.trim().is_empty() {
        return Ok(Some(DomainRefusalCode::WakeKeyEmpty));
    }
    if key.len() > WAKE_KEY_BYTES_MAX {
        return Ok(Some(DomainRefusalCode::WakeKeyTooLong));
    }
    // Host-managed namespaces (`advice:`, `cadence`, `signal:`) are reserved:
    // agent tool calls may not register, overwrite, or smuggle wakes into them.
    if is_reserved_key(key) {
        return Ok(Some(DomainRefusalCode::WakeKeyReserved));
    }
    let (_, profile) = crate::profiles::load_active(tx, run)?;
    match profile.assignment(tx, run, role) {
        Ok(_) => {}
        Err(error)
            if error
                .downcast_ref::<crate::fault::Refusal>()
                .is_some_and(|refusal| {
                    refusal.code
                        == crate::fault::RefusalCode::Domain(
                            DomainRefusalCode::OpenDelegatedNodeRequired,
                        )
                }) =>
        {
            return Ok(Some(DomainRefusalCode::WakeRoleUnknown));
        }
        Err(error) => return Err(error),
    }
    let updating_existing: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM wakes WHERE run=?1 AND role=?2 AND key=?3 AND state IN (?4,?5))",
        rusqlite::params![
            run,
            role,
            key,
            super::WakeState::Live.as_str(),
            super::WakeState::Armed.as_str(),
        ],
        |row| row.get(0),
    )?;
    if !updating_existing {
        let active_custom: u64 = tx.query_row(
            "SELECT count(*) FROM wakes
             WHERE run=?1 AND role=?2 AND state IN (?3,?4)
               AND key != ?5 AND key NOT LIKE ?6",
            rusqlite::params![
                run,
                role,
                super::WakeState::Live.as_str(),
                super::WakeState::Armed.as_str(),
                super::rearm::CADENCE_KEY,
                format!("{}%", super::policy::SIGNAL_KEY_PREFIX),
            ],
            |row| row.get(0),
        )?;
        if active_custom >= engine_core::limits::WAITING_WAKES_MAX {
            return Ok(Some(DomainRefusalCode::WakeLimitExceeded));
        }
    }
    Ok(None)
}

/// `cancel_wake` arguments: the caller's wake key; the role is the step's actor.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct CancelWakeArgs {
    pub(crate) key: String,
}

#[derive(Serialize)]
struct Cancelled<'a> {
    key: &'a str,
    /// `false` names the absence: no wake was registered at `key`.
    removed: bool,
}

/// Remove the caller's wake at `key` from the run. Cancelling an absent key is a
/// completed no-op that says so; an empty or host-reserved key is a typed refusal.
pub(crate) fn cancel_wake(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    args: CancelWakeArgs,
) -> Result<ToolDispatch> {
    if args.key.trim().is_empty() {
        return Ok(refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyEmpty)));
    }
    if is_reserved_key(&args.key) {
        return Ok(refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyReserved)));
    }
    let removed = tx.execute(
        "DELETE FROM wakes WHERE run=? AND role=? AND key=?",
        rusqlite::params![step.run, step.actor, args.key],
    )? > 0;
    complete(&Cancelled { key: &args.key, removed })
}

fn lane_args<T: serde::de::DeserializeOwned>(call: &ToolCall<'_>) -> Option<T> {
    serde_json::from_str(call.arguments).ok()
}

fn schedule_handler(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    match lane_args(call) {
        Some(args) => schedule_wake(tx, step, args),
        None => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

fn cancel_handler(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    match lane_args(call) {
        Some(args) => cancel_wake(tx, step, args),
        None => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

/// `schedule_wake` in the tool catalog (`agent_tools::LANE_TOOLS`, `// lane:wakes`).
pub(crate) const SCHEDULE: LaneTool = LaneTool {
    name: "schedule_wake",
    description: "Register or replace your wake at `key`: a deadline (driver-observed ms) or a journal signal. You are woken with an input when it fires.",
    parameters: SCHEDULE_WAKE_SCHEMA,
    handler: schedule_handler,
};

/// `cancel_wake` in the tool catalog (`agent_tools::LANE_TOOLS`, `// lane:wakes`).
pub(crate) const CANCEL: LaneTool = LaneTool {
    name: "cancel_wake",
    description: "Remove your wake at `key`. Reports whether one was registered.",
    parameters: CANCEL_WAKE_SCHEMA,
    handler: cancel_handler,
};

const CANCEL_WAKE_SCHEMA: &str = r#"{"type":"object","properties":{"key":{"type":"string"}},"required":["key"],"additionalProperties":false}"#;

const SCHEDULE_WAKE_SCHEMA: &str = r#"{"type":"object","properties":{
"key":{"type":"string"},
"description":{"type":["string","null"],"description":"Short UI label (7 words max, e.g. 'Watch build compile and test replay'), or null."},
"condition":{"anyOf":[
 {"type":"object","properties":{"kind":{"const":"deadline"},"at_ms":{"type":"integer"}},"required":["kind","at_ms"],"additionalProperties":false},
 {"type":"object","properties":{"kind":{"const":"signal"},"source":{"anyOf":[
  {"type":"object","properties":{"source":{"enum":["job_finished","job_failed","grade_recorded","paired_evidence","source_registered","panel_stale"]}},"required":["source"],"additionalProperties":false},
  {"type":"object","properties":{"source":{"enum":["turn_settled","user_asked"]},"role":{"type":"string"}},"required":["source","role"],"additionalProperties":false},
  {"type":"object","properties":{"source":{"const":"approval_pending"},"minutes":{"type":"integer","minimum":0}},"required":["source","minutes"],"additionalProperties":false}
 ]}},"required":["kind","source"],"additionalProperties":false}
]}},
"required":["key","description","condition"],"additionalProperties":false}"#;

#[cfg(test)]
mod tests {
    use super::*;
    use rusqlite::{Connection, params};

    const RUN: &str = "wake-schedule-test";

    fn step_for<'a>(actor: &'a str) -> StepContext<'a> {
        StepContext {
            run: RUN,
            identity: "test/wake-schedule-test/t1",
            step: 1,
            turn: "t1",
            actor,
            cause: 1,
        }
    }

    fn setup_run() -> Result<(std::path::PathBuf, Connection)> {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "sc-wakes-schedule-reserved-{}-{nonce}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs(run) VALUES(?1)", [RUN])?;
        db.execute("INSERT INTO run_state(run, phase) VALUES(?1, 'active')", [RUN])?;
        db.execute(
            "INSERT INTO events(run, seq, kind, cause, payload) VALUES(?1, 1, 'run.started', NULL, '{}')",
            [RUN],
        )?;
        let profile: crate::profiles::Profile = serde_json::from_str(
            r#"{"protocol":1,"core":"inkling-2-mini","side":"inkling-2-mini","wake":"manual","subagents":"on"}"#,
        )?;
        crate::profiles::configure(&mut db, RUN, profile, None)?;
        Ok((dir, db))
    }

    #[test]
    fn schedule_and_cancel_wake_reject_reserved_cadence_and_signal_keys_case_insensitively() -> Result<()> {
        let (dir, mut db) = setup_run()?;
        let deadline = Condition::Deadline { at_ms: 10_000 };
        let signal = Condition::Signal {
            source: super::super::SignalSource::JobFinished,
        };
        let step = step_for("side");

        // System/internal seeding registers `cadence` and `signal:` wakes directly via `wakes::register`.
        {
            let tx = db.transaction()?;
            super::super::register(&tx, RUN, "side", super::super::rearm::CADENCE_KEY, &deadline)?;
            super::super::register(&tx, RUN, "side", "signal:job.finished", &signal)?;
            tx.commit()?;
        }

        // Agent `schedule_wake` and `cancel_wake` must reject host-managed namespaces
        // (`cadence`, `signal:*`, `advice:*`, `monitor:*`, `swarm:*`, `message`, `message:*`)
        // case-insensitively with `WakeKeyReserved`, leaving seeded system wakes intact.
        let reserved_keys = [
            "cadence",
            "CADENCE",
            "CaDeNcE",
            "  cadence ",
            "signal:foo",
            "SIGNAL:foo",
            "Signal:job.finished",
            "signal:",
            "SIGNAL:",
            "advice:cmp",
            "ADVICE:cmp",
            "monitor:watch-1",
            "MONITOR:watch-1",
            "  Monitor:watch-1 ",
            "monitor:",
            "swarm:s1",
            "SWARM:s1",
            "Swarm:",
            "message",
            "MESSAGE",
            "Message",
            "  message ",
            "message:manager",
            "MESSAGE:MANAGER",
            "Message:other",
        ];
        {
            let tx = db.transaction()?;
            for key in reserved_keys {
                assert_eq!(
                    refusal(&tx, RUN, "side", key)?,
                    Some(DomainRefusalCode::WakeKeyReserved),
                    "refusal must reject reserved key {key:?}"
                );
                let scheduled = schedule_wake(
                    &tx,
                    &step,
                    ScheduleWakeArgs {
                        key: key.to_owned(),
                        condition: deadline.clone(),
                        description: None,
                    },
                )?;
                assert_eq!(
                    scheduled,
                    refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyReserved)),
                    "schedule_wake must refuse {key:?}"
                );
                let cancelled = cancel_wake(
                    &tx,
                    &step,
                    CancelWakeArgs {
                        key: key.to_owned(),
                    },
                )?;
                assert_eq!(
                    cancelled,
                    refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyReserved)),
                    "cancel_wake must refuse {key:?}"
                );
            }
            tx.commit()?;
        }

        // Non-reserved custom keys sharing only a word stem must still be admitted.
        {
            let tx = db.transaction()?;
            for allowed in ["monitor-note", "swarm-note", "message-followup"] {
                assert_eq!(
                    refusal(&tx, RUN, "side", allowed)?,
                    None,
                    "custom key {allowed:?} must not be treated as reserved"
                );
            }
            tx.commit()?;
        }

        // Verify the internal system-seeded wakes were neither overwritten nor deleted.
        let seeded_count: i64 = db.query_row(
            "SELECT count(*) FROM wakes WHERE run=?1 AND role='side' AND key IN ('cadence','signal:job.finished')",
            params![RUN],
            |r| r.get(0),
        )?;
        assert_eq!(seeded_count, 2);

        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }

    #[test]
    fn custom_wakes_enforce_waiting_wakes_max_alongside_system_wakes() -> Result<()> {
        let (dir, mut db) = setup_run()?;
        let step = step_for("side");
        let deadline = Condition::Deadline { at_ms: 50_000 };
        let signal = Condition::Signal {
            source: super::super::SignalSource::JobFinished,
        };

        // System-seeded policy wakes do not consume custom wake slots.
        {
            let tx = db.transaction()?;
            super::super::register(&tx, RUN, "side", super::super::rearm::CADENCE_KEY, &deadline)?;
            super::super::register(&tx, RUN, "side", "signal:job.finished", &signal)?;

            for index in 0..engine_core::limits::WAITING_WAKES_MAX {
                let outcome = schedule_wake(
                    &tx,
                    &step,
                    ScheduleWakeArgs {
                        key: format!("custom-{index}"),
                        condition: deadline.clone(),
                        description: None,
                    },
                )?;
                assert!(
                    matches!(outcome, ToolDispatch::Completed { .. }),
                    "custom wake {index} must succeed: {outcome:?}"
                );
            }

            // Updating an existing custom key at the cap is allowed.
            let updated = schedule_wake(
                &tx,
                &step,
                ScheduleWakeArgs {
                    key: "custom-0".to_owned(),
                    condition: Condition::Deadline { at_ms: 60_000 },
                    description: None,
                },
            )?;
            assert!(matches!(updated, ToolDispatch::Completed { .. }));

            // A 9th custom wake is refused with WakeLimitExceeded.
            let overflow = schedule_wake(
                &tx,
                &step,
                ScheduleWakeArgs {
                    key: "custom-overflow".to_owned(),
                    condition: deadline.clone(),
                    description: None,
                },
            )?;
            assert_eq!(
                overflow,
                refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeLimitExceeded))
            );

            // And smuggling past the cap with `SIGNAL:bypass` or `CADENCE` is rejected as reserved.
            for bypass in ["SIGNAL:bypass", "signal:bypass", "CADENCE", "cadence"] {
                let blocked = schedule_wake(
                    &tx,
                    &step,
                    ScheduleWakeArgs {
                        key: bypass.to_owned(),
                        condition: deadline.clone(),
                        description: None,
                    },
                )?;
                assert_eq!(
                    blocked,
                    refused(ToolRefusalCode::Domain(DomainRefusalCode::WakeKeyReserved)),
                    "bypass key {bypass:?} must be refused as reserved"
                );
            }

            // Cancelling one ordinary custom key succeeds and frees a slot.
            let cancelled = cancel_wake(
                &tx,
                &step,
                CancelWakeArgs {
                    key: "custom-0".to_owned(),
                },
            )?;
            assert!(matches!(cancelled, ToolDispatch::Completed { .. }));
            let replacement = schedule_wake(
                &tx,
                &step,
                ScheduleWakeArgs {
                    key: "custom-replacement".to_owned(),
                    condition: deadline,
                    description: None,
                },
            )?;
            assert!(matches!(replacement, ToolDispatch::Completed { .. }));
            tx.commit()?;
        }

        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
