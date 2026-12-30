//! Core lane tool for requesting owner-approved subagent capacity expansion (`expand_subagent_capacity`).
//!
//! `expand_subagent_capacity` validates the requested concurrent and per-run subagent limits and
//! proposes an owner approval card (`Action::ExpandCapacity`, `Standing::ChangesAuthority` — never
//! auto-approved by Yolo). On approval, delivery commits atomically inside `Settlement::commit`,
//! recording the run's expanded cap in `subagent_capacity_overrides_v1` and journaling
//! `capacity.expanded`. Both `delegation` and `worker_slots` honor the approved cap immediately.

use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{
    json,
    value::{RawValue, to_raw_value},
};

use crate::{
    agent_tools::LaneTool,
    effect_delivery::ProposalOrigin,
    effect_refusal::{EffectRefusal, bounded_cause},
    files::Action,
    journal::{ProposalInput, append_explicit},
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    temper_config::{DelegationLimits, Limits, RoleClass},
    tool_registry::{
        StepContext, ToolCall, ToolDispatch, ToolRefusalCode, effect_id, refused_with,
    },
};

pub(crate) const EXPAND_TOOL: &str = "expand_subagent_capacity";
pub(crate) const EXPANDED_FACT: &str = "capacity.expanded";
pub(crate) const EXPANDED_CONCURRENT_MAX: u64 = 16;
pub(crate) const EXPANDED_PER_RUN_MAX: u64 = 128;
pub(crate) const EXPANDED_WORKER_SLOTS_MAX: u32 = 24;
const REASON_BYTES_MAX: usize = 512;

/// Migration step `subagent_capacity_overrides_v1`: owner-approved per-run subagent capacity overrides.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS subagent_capacity_overrides_v1(
    run TEXT PRIMARY KEY REFERENCES runs,
    max_concurrent INTEGER NOT NULL,
    max_per_run INTEGER NOT NULL,
    effect_id TEXT NOT NULL,
    reason TEXT NOT NULL,
    updated_seq INTEGER NOT NULL
);";

pub(crate) const EXPAND: LaneTool = LaneTool {
    name: EXPAND_TOOL,
    description: "Ask the owner to expand Core's concurrent and/or per-run subagent capacity for this run. Proposes an owner approval card (never auto-approved by Yolo). Use when parallel independent work exceeds the current slot cap (for example 4 concurrent subagents) and more concurrent slots will materially speed up the work.",
    parameters: EXPAND_SCHEMA,
    handler: expand_handler,
};

const EXPAND_SCHEMA: &str = r#"{
    "type": "object",
    "properties": {
        "max_concurrent": {"type": "integer", "minimum": 1, "maximum": 16, "description": "Requested concurrent subagent cap for this run (1..=16)."},
        "max_per_run": {"type": ["integer", "null"], "minimum": 1, "maximum": 128, "description": "Optional requested total subagents per run (1..=128), or null to scale automatically with max_concurrent."},
        "reason": {"type": "string", "description": "Short plain-language reason shown on the owner approval card (at most 512 bytes)."}
    },
    "required": ["max_concurrent", "max_per_run", "reason"],
    "additionalProperties": false
}"#;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ExpandArgs {
    max_concurrent: u64,
    max_per_run: Option<u64>,
    reason: String,
}

/// Digest-bound approval card body for `Action::ExpandCapacity`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct CapacityCard {
    pub(crate) tool: String,
    pub(crate) approval: String,
    pub(crate) current_concurrent: u64,
    pub(crate) requested_concurrent: u64,
    pub(crate) current_per_run: u64,
    pub(crate) requested_per_run: u64,
    pub(crate) reason: String,
    pub(crate) summary: String,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct CapacityOverride {
    max_concurrent: u64,
    max_per_run: u64,
}

fn load_override(conn: &Connection, run: &str) -> Result<Option<CapacityOverride>> {
    let row: Option<(i64, i64)> = conn
        .query_row(
            "SELECT max_concurrent, max_per_run FROM subagent_capacity_overrides_v1 WHERE run=?1",
            params![run],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    Ok(row.and_then(|(concurrent, per_run)| {
        let concurrent = u64::try_from(concurrent).ok()?;
        let per_run = u64::try_from(per_run).ok()?;
        (concurrent >= 1 && per_run >= concurrent).then_some(CapacityOverride {
            max_concurrent: concurrent.min(EXPANDED_CONCURRENT_MAX),
            max_per_run: per_run.min(EXPANDED_PER_RUN_MAX),
        })
    }))
}

/// Core's effective delegation limits for `run`, applying any owner-approved expansion override.
pub(crate) fn effective_core_delegation(
    conn: &Connection,
    run: &str,
    base: DelegationLimits,
) -> Result<DelegationLimits> {
    let Some(override_cap) = load_override(conn, run)? else {
        return Ok(base);
    };
    let concurrent = base.concurrent.max(override_cap.max_concurrent).min(EXPANDED_CONCURRENT_MAX);
    let per_run = match base.per_run {
        Some(base_per_run) => {
            Some(base_per_run.max(override_cap.max_per_run).max(concurrent).min(EXPANDED_PER_RUN_MAX))
        }
        None => None,
    };
    Ok(DelegationLimits { concurrent, per_run, max_turns: base.max_turns })
}

/// Effective runtime worker limits, ensuring worker slots expand to fit owner-approved subagent
/// concurrency while preserving Core and monitor reserves.
pub(crate) fn effective_worker_limits(conn: &Connection, mut base: Limits) -> Result<Limits> {
    let max_expanded: i64 = conn.query_row(
        "SELECT COALESCE(MAX(max_concurrent), 0) FROM subagent_capacity_overrides_v1",
        [],
        |row| row.get(0),
    )?;
    if let Ok(expanded) = u32::try_from(max_expanded)
        && expanded > 0
    {
        let needed = expanded
            .saturating_add(base.core_reserved_slots)
            .saturating_add(base.monitor_reserved_slots)
            .saturating_add(2);
        base.worker_slots = base.worker_slots.max(needed).min(EXPANDED_WORKER_SLOTS_MAX);
    }
    Ok(base)
}

fn invalid_expand(cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal {
        code: "capacity_arguments_invalid".to_owned(),
        stage: EXPAND_TOOL.to_owned(),
        cause: bounded_cause(cause.as_ref()),
    }
}

fn validated_card(raw: &str, current: DelegationLimits) -> Result<CapacityCard, EffectRefusal> {
    let args: ExpandArgs =
        serde_json::from_str(raw).map_err(|err| invalid_expand(format!("schema: {err}")))?;
    let reason = args.reason.trim();
    if reason.is_empty() || reason.len() > REASON_BYTES_MAX || reason.contains('\0') {
        return Err(invalid_expand(format!(
            "reason must be non-empty UTF-8 up to {REASON_BYTES_MAX} bytes"
        )));
    }
    if !(1..=EXPANDED_CONCURRENT_MAX).contains(&args.max_concurrent) {
        return Err(invalid_expand(format!(
            "max_concurrent must be in 1..={EXPANDED_CONCURRENT_MAX}"
        )));
    }
    let current_per_run = current.per_run.unwrap_or(engine_core::limits::CORE_SUBAGENTS_PER_RUN_MAX);
    let requested_per_run = match args.max_per_run {
        Some(value) => {
            if !(1..=EXPANDED_PER_RUN_MAX).contains(&value) {
                return Err(invalid_expand(format!(
                    "max_per_run must be in 1..={EXPANDED_PER_RUN_MAX}"
                )));
            }
            value
        }
        None => current_per_run
            .max(args.max_concurrent.saturating_mul(6))
            .min(EXPANDED_PER_RUN_MAX),
    };
    if requested_per_run < args.max_concurrent {
        return Err(invalid_expand("max_per_run must be at least max_concurrent"));
    }
    if args.max_concurrent <= current.concurrent && requested_per_run <= current_per_run {
        return Err(invalid_expand(format!(
            "requested capacity ({} concurrent, {} per run) does not exceed current limits ({} concurrent, {} per run)",
            args.max_concurrent, requested_per_run, current.concurrent, current_per_run
        )));
    }
    let requested_concurrent = args.max_concurrent.max(current.concurrent);
    let requested_per_run = requested_per_run.max(current_per_run);
    let summary = format!(
        "Expand subagent capacity: {} → {} concurrent ({} → {} per run)",
        current.concurrent, requested_concurrent, current_per_run, requested_per_run
    );
    Ok(CapacityCard {
        tool: EXPAND_TOOL.to_owned(),
        approval: "changes_authority".to_owned(),
        current_concurrent: current.concurrent,
        requested_concurrent,
        current_per_run,
        requested_per_run,
        reason: reason.to_owned(),
        summary,
    })
}

fn expand_handler(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    let base = crate::temper_config::load(tx)?.delegation(RoleClass::Core)?;
    let current = effective_core_delegation(tx, step.run, base)?;
    let card = match validated_card(call.arguments, current) {
        Ok(card) => card,
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    };
    let digest_id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("expand-capacity-{}", &digest_id[..32]);
    if let Some(digest) = tx
        .query_row(
            "SELECT digest FROM effects WHERE run=?1 AND id=?2",
            [step.run, effect.as_str()],
            |row| row.get(0),
        )
        .optional()?
    {
        return Ok(ToolDispatch::AwaitingApproval { effect_id: effect, digest });
    }
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::ExpandCapacity,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: serde_json::to_string_pretty(&card)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// Journal-transaction delivery arm for an owner-approved `Action::ExpandCapacity` effect.
pub(crate) fn deliver(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    body: &str,
) -> Result<Result<Box<RawValue>, String>> {
    let Ok(card) = serde_json::from_str::<CapacityCard>(body) else {
        return Ok(Err(r#"{"code":"capacity_card_invalid"}"#.to_owned()));
    };
    if !(1..=EXPANDED_CONCURRENT_MAX).contains(&card.requested_concurrent)
        || !(card.requested_concurrent..=EXPANDED_PER_RUN_MAX).contains(&card.requested_per_run)
    {
        return Ok(Err(r#"{"code":"capacity_out_of_bounds"}"#.to_owned()));
    }
    let base = crate::temper_config::load(tx)?.delegation(RoleClass::Core)?;
    let prior = effective_core_delegation(tx, run, base)?;
    let prior_per_run = prior.per_run.unwrap_or(engine_core::limits::CORE_SUBAGENTS_PER_RUN_MAX);
    let new_concurrent = prior.concurrent.max(card.requested_concurrent).min(EXPANDED_CONCURRENT_MAX);
    let new_per_run = prior_per_run
        .max(card.requested_per_run)
        .max(new_concurrent)
        .min(EXPANDED_PER_RUN_MAX);
    let cause_seq: i64 = tx
        .query_row("SELECT COALESCE(MAX(seq), 0) FROM events WHERE run=?1", [run], |row| row.get(0))?;
    let seq = append_explicit(
        tx,
        run,
        EXPANDED_FACT,
        cause_seq,
        json!({
            "effect_id": effect,
            "previous_concurrent": prior.concurrent,
            "max_concurrent": new_concurrent,
            "previous_per_run": prior_per_run,
            "max_per_run": new_per_run,
            "reason": card.reason,
        }),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Effect(effect),
            subject: SubjectId::Run(run),
            turn: None,
            kind_version: 1,
        },
    )?;
    tx.execute(
        "INSERT INTO subagent_capacity_overrides_v1(run, max_concurrent, max_per_run, effect_id, reason, updated_seq)
         VALUES(?1, ?2, ?3, ?4, ?5, ?6)
         ON CONFLICT(run) DO UPDATE SET
           max_concurrent=excluded.max_concurrent,
           max_per_run=excluded.max_per_run,
           effect_id=excluded.effect_id,
           reason=excluded.reason,
           updated_seq=excluded.updated_seq",
        params![
            run,
            i64::try_from(new_concurrent)?,
            i64::try_from(new_per_run)?,
            effect,
            card.reason,
            seq,
        ],
    )?;
    let output = json!({
        "status": "approved",
        "max_concurrent": new_concurrent,
        "max_per_run": new_per_run,
        "previous_concurrent": prior.concurrent,
        "previous_per_run": prior_per_run,
        "reason": card.reason,
    });
    Ok(Ok(to_raw_value(&output)?))
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use crate::temper_config::SlotClass;

    fn test_db() -> Result<Connection> {
        let dir = std::env::temp_dir().join(format!(
            "capacity-test-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let db = crate::journal::open(&dir)?;
        db.execute("INSERT INTO runs(run) VALUES('run-cap')", [])?;
        Ok(db)
    }

    #[test]
    fn validated_card_rejects_noop_and_scales_per_run() {
        let base = DelegationLimits { concurrent: 4, per_run: Some(24), max_turns: None };
        let err = validated_card(
            r#"{"max_concurrent": 4, "max_per_run": null, "reason": "same cap"}"#,
            base,
        )
        .expect_err("no-op request must be refused");
        assert_eq!(err.code, "capacity_arguments_invalid");

        let ok = validated_card(
            r#"{"max_concurrent": 8, "max_per_run": null, "reason": "8 independent proofs"}"#,
            base,
        )
        .expect("valid expansion");
        assert_eq!(ok.current_concurrent, 4);
        assert_eq!(ok.requested_concurrent, 8);
        assert_eq!(ok.current_per_run, 24);
        assert_eq!(ok.requested_per_run, 48);
        assert!(ok.summary.contains("4 → 8 concurrent"));
    }

    #[test]
    fn deliver_persists_override_and_expands_delegation_and_worker_slots() -> Result<()> {
        let mut db = test_db()?;
        let base = DelegationLimits { concurrent: 4, per_run: Some(24), max_turns: None };
        let card = validated_card(
            r#"{"max_concurrent": 10, "max_per_run": 60, "reason": "10 FrontierRL problems in parallel"}"#,
            base,
        )
        .map_err(|err| anyhow::anyhow!(err.cause))?;
        let tx = db.transaction()?;
        let Ok(raw) = deliver(&tx, "run-cap", "expand-capacity-abc", &serde_json::to_string(&card)?)? else {
            anyhow::bail!("valid capacity card refused");
        };
        tx.commit()?;

        let receipt: serde_json::Value = serde_json::from_str(raw.get())?;
        assert_eq!(receipt["status"], "approved");
        assert_eq!(receipt["max_concurrent"], 10);
        assert_eq!(receipt["max_per_run"], 60);

        let eff = effective_core_delegation(&db, "run-cap", base)?;
        assert_eq!(eff.concurrent, 10);
        assert_eq!(eff.per_run, Some(60));

        let base_limits = crate::temper_config::load(&db)?.limits();
        let expanded_limits = effective_worker_limits(&db, base_limits)?;
        assert!(
            expanded_limits.worker_limit_for(SlotClass::Worker) >= 10,
            "worker slots must fit 10 concurrent subagents: {expanded_limits:?}"
        );
        let fact_count: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run='run-cap' AND kind=?1",
            [EXPANDED_FACT],
            |row| row.get(0),
        )?;
        assert_eq!(fact_count, 1);
        Ok(())
    }
}
