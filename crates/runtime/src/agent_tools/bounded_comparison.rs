//! `run_bounded_comparison` (SYN-6506): Core lane tool recording a bounded, matched comparison
//! anchored to a selected failure or checkpoint, enforcing explicit trial/wall/cost bounds,
//! metric parity, compatible restore semantics, and idempotent operation custody
//! (`research.comparison.recorded`).

use anyhow::Result;
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{LaneTool, once};
use crate::glyph_bridge::view_intent_op::{valid_sha256_hex, valid_slug};
use crate::journal::append_explicit;
use crate::provider_receipt::canonical;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused};

/// Journal fact kind emitted when Core commits a bounded comparison artifact reference.
pub(crate) const COMPARISON_RECORDED_KIND: &str = "research.comparison.recorded";
const MAX_TRIALS_CEILING: u32 = 256;
const MAX_WALL_SECONDS_CEILING: u64 = 604_800;

/// Idempotent SQLite projection keying bounded comparisons by `(run, operation_id)`.
pub(crate) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS bounded_comparisons_v1(
    run TEXT NOT NULL REFERENCES runs,
    operation_id TEXT NOT NULL,
    selection_id TEXT NOT NULL,
    trial_id TEXT NOT NULL,
    selection_revision_sha256 TEXT NOT NULL,
    preview_digest_sha256 TEXT NOT NULL,
    request_sha256 TEXT NOT NULL,
    brief_id TEXT NOT NULL,
    brief_proof_sha256 TEXT NOT NULL,
    seq INTEGER NOT NULL,
    PRIMARY KEY(run, operation_id)
);";

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
enum ExecutionMode {
    CheckpointContinuation,
    MatchedSeedRerun,
    AblationRerun,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct BriefRef {
    brief_id: String,
    proof_sha256: String,
    blob_relative_path: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Args {
    operation_id: String,
    selection_id: String,
    trial_id: String,
    selection_revision_sha256: String,
    preview_digest_sha256: String,
    metric: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    confirmation_metric: Option<String>,
    unit: String,
    execution_mode: ExecutionMode,
    restore_semantics: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    expected_restore_semantics: Option<String>,
    max_trials: u32,
    trial_count: u32,
    max_wall_seconds: u64,
    estimated_wall_seconds: u64,
    max_cost_usd_micros: u64,
    estimated_cost_usd_micros: u64,
    brief_ref: BriefRef,
}

#[derive(Serialize)]
struct BoundsReceipt {
    max_trials: u32,
    trial_count: u32,
    max_wall_seconds: u64,
    estimated_wall_seconds: u64,
    max_cost_usd_micros: u64,
    estimated_cost_usd_micros: u64,
}

#[derive(Serialize)]
struct ComparisonReceipt<'a> {
    operation_id: &'a str,
    selection_id: &'a str,
    run_id: &'a str,
    trial_id: &'a str,
    selection_revision_sha256: &'a str,
    preview_digest_sha256: &'a str,
    metric: &'a str,
    unit: &'a str,
    execution_mode: ExecutionMode,
    restore_semantics: &'a str,
    bounds: BoundsReceipt,
    brief_ref: &'a BriefRef,
    seq: i64,
    replayed: bool,
}

fn valid_relative_path(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 512
        && !value.starts_with(['/', '\\', '~'])
        && !value.contains('\\')
        && !value.bytes().any(|b| b < 32 || b == 127)
        && value.split('/').all(|seg| !matches!(seg, "" | "." | ".."))
}

fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for byte in digest {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn valid_args(args: &Args) -> bool {
    if !valid_slug(&args.operation_id)
        || !valid_slug(&args.selection_id)
        || !valid_slug(&args.trial_id)
        || !valid_sha256_hex(&args.selection_revision_sha256)
        || !valid_sha256_hex(&args.preview_digest_sha256)
        || !valid_slug(&args.metric)
        || args.unit.trim().is_empty()
        || args.unit.len() > 64
        || args.unit.bytes().any(|b| b < 32 || b == 127)
        || !valid_slug(&args.restore_semantics)
        || !valid_slug(&args.brief_ref.brief_id)
        || !valid_sha256_hex(&args.brief_ref.proof_sha256)
        || !valid_relative_path(&args.brief_ref.blob_relative_path)
    {
        return false;
    }
    if args
        .confirmation_metric
        .as_deref()
        .is_some_and(|cm| cm != args.metric)
    {
        return false;
    }
    if args.execution_mode == ExecutionMode::CheckpointContinuation
        && args.restore_semantics.eq_ignore_ascii_case("none")
    {
        return false;
    }
    if args
        .expected_restore_semantics
        .as_deref()
        .is_some_and(|exp| exp != args.restore_semantics)
    {
        return false;
    }
    (1..=MAX_TRIALS_CEILING).contains(&args.max_trials)
        && (1..=args.max_trials).contains(&args.trial_count)
        && (1..=MAX_WALL_SECONDS_CEILING).contains(&args.max_wall_seconds)
        && (1..=args.max_wall_seconds).contains(&args.estimated_wall_seconds)
        && args.estimated_cost_usd_micros <= args.max_cost_usd_micros
}

fn handler(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<Args>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !valid_args(&args) {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let request_sha = sha256_hex(canonical(&args)?.get().as_bytes());
    once(tx, step, call, |_| {
        let existing: Option<(String, i64)> = tx
            .query_row(
                "SELECT request_sha256, seq FROM bounded_comparisons_v1
                 WHERE run=?1 AND operation_id=?2",
                params![step.run, &args.operation_id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )
            .optional()?;
        let (seq, replayed) = if let Some((prior_sha, prior_seq)) = existing {
            if prior_sha != request_sha {
                return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
            }
            (prior_seq, true)
        } else {
            let seq = append_explicit(
                tx,
                step.run,
                COMPARISON_RECORDED_KIND,
                step.cause,
                &args,
                FactMetadata {
                    actor: ActorRef::Agent(step.actor),
                    cause: CauseRef::Turn(step.turn),
                    subject: SubjectId::Run(step.run),
                    turn: Some(step.turn),
                    kind_version: 1,
                },
            )?;
            tx.execute(
                "INSERT INTO bounded_comparisons_v1(
                    run, operation_id, selection_id, trial_id, selection_revision_sha256,
                    preview_digest_sha256, request_sha256, brief_id, brief_proof_sha256, seq
                 ) VALUES(?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
                params![
                    step.run,
                    &args.operation_id,
                    &args.selection_id,
                    &args.trial_id,
                    &args.selection_revision_sha256,
                    &args.preview_digest_sha256,
                    &request_sha,
                    &args.brief_ref.brief_id,
                    &args.brief_ref.proof_sha256,
                    seq,
                ],
            )?;
            (seq, false)
        };
        complete(&ComparisonReceipt {
            operation_id: &args.operation_id,
            selection_id: &args.selection_id,
            run_id: step.run,
            trial_id: &args.trial_id,
            selection_revision_sha256: &args.selection_revision_sha256,
            preview_digest_sha256: &args.preview_digest_sha256,
            metric: &args.metric,
            unit: &args.unit,
            execution_mode: args.execution_mode,
            restore_semantics: &args.restore_semantics,
            bounds: BoundsReceipt {
                max_trials: args.max_trials,
                trial_count: args.trial_count,
                max_wall_seconds: args.max_wall_seconds,
                estimated_wall_seconds: args.estimated_wall_seconds,
                max_cost_usd_micros: args.max_cost_usd_micros,
                estimated_cost_usd_micros: args.estimated_cost_usd_micros,
            },
            brief_ref: &args.brief_ref,
            seq,
            replayed,
        })
    })
}

/// Core lane tool registered in `agent_tools::LANE_TOOLS`.
pub(crate) const RUN_BOUNDED_COMPARISON: LaneTool = LaneTool {
    name: "run_bounded_comparison",
    description: "Commit a bounded matched comparison anchored to a selected failure or checkpoint revision with explicit trial, wall-time, and cost-micros caps, compatible restore semantics, metric parity, and its stored InsightBrief provenance reference.",
    parameters: SCHEMA_JSON,
    handler,
};

const SCHEMA_JSON: &str = r#"{"type":"object","additionalProperties":false,"required":["operation_id","selection_id","trial_id","selection_revision_sha256","preview_digest_sha256","metric","unit","execution_mode","restore_semantics","max_trials","trial_count","max_wall_seconds","estimated_wall_seconds","max_cost_usd_micros","estimated_cost_usd_micros","brief_ref"],"properties":{"operation_id":{"type":"string","minLength":1,"maxLength":128},"selection_id":{"type":"string","minLength":1,"maxLength":128},"trial_id":{"type":"string","minLength":1,"maxLength":128},"selection_revision_sha256":{"type":"string","minLength":64,"maxLength":64},"preview_digest_sha256":{"type":"string","minLength":64,"maxLength":64},"metric":{"type":"string","minLength":1,"maxLength":128},"confirmation_metric":{"type":"string","minLength":1,"maxLength":128},"unit":{"type":"string","minLength":1,"maxLength":64},"execution_mode":{"type":"string","enum":["checkpoint_continuation","matched_seed_rerun","ablation_rerun"]},"restore_semantics":{"type":"string","minLength":1,"maxLength":128},"expected_restore_semantics":{"type":"string","minLength":1,"maxLength":128},"max_trials":{"type":"integer","minimum":1,"maximum":256},"trial_count":{"type":"integer","minimum":1,"maximum":256},"max_wall_seconds":{"type":"integer","minimum":1,"maximum":604800},"estimated_wall_seconds":{"type":"integer","minimum":1,"maximum":604800},"max_cost_usd_micros":{"type":"integer","minimum":0},"estimated_cost_usd_micros":{"type":"integer","minimum":0},"brief_ref":{"type":"object","additionalProperties":false,"required":["brief_id","proof_sha256","blob_relative_path"],"properties":{"brief_id":{"type":"string","minLength":1,"maxLength":128},"proof_sha256":{"type":"string","minLength":64,"maxLength":64},"blob_relative_path":{"type":"string","minLength":1,"maxLength":512}}}}}"#;
