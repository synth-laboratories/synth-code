//! lane:bridge (SYN-6431): a settled `workspace_evaluate` run enters the run as data.
//!
//! The effect process writes the evaluation's scores as Glyph v2 `measurement` rows, one
//! producer per evaluation, under the run's evaluation Glyph directory ([`glyph_root`]).
//! At settle, in the delivery transaction, this module follows that directory as the Glyph
//! stream [`STREAM`] (the ticker journals its `glyph.event` facts) and records the typed
//! `workspace.evaluation.recorded` native fact. The first fact of a run registers the
//! built-in source `native-workspace` (`source.registered`), which is the launch the
//! Advisor's setup wake reads. The path is derived from the run, never chosen by output.
//!
//! A valid evaluation always settles (core gets its receipt). When its Glyph rows are missing
//! or the stream cannot be followed, the settle journals the typed fault
//! `workspace.evaluation.glyph_missing` instead of the recorded fact: the monitors see no row,
//! and the fault stays in the journal (the sim grader counts it). This is also how a new
//! runtime degrades with an older effect process that writes no rows.
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{EffectPhase, OperationId};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{json, value::RawValue};
use sha2::{Digest, Sha256};
use std::path::{Path, PathBuf};

use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use crate::surface::native::{WORKSPACE_EVALUATION, WORKSPACE_SCORE_SOURCE};

/// The Glyph stream every evaluation of a run writes: the same id as its native source.
pub(crate) const STREAM: &str = "native-workspace";
const EVALUATIONS_DIR: &str = "workspace-evaluations";
const GLYPH_DIR: &str = "glyph";
const PRODUCERS_DIR: &str = "producers";
/// The fault fact a settled evaluation journals when its scores cannot reach the stream.
pub(crate) const GLYPH_MISSING: &str = "workspace.evaluation.glyph_missing";
const FOLLOW_SAVEPOINT: &str = "workspace_evaluation_follow";

#[derive(Deserialize)]
struct Settled {
    effect: String,
    evaluation: Evaluation,
    /// Why the effect process wrote no rows, when it says (named absence: it wrote them, or is older).
    #[serde(default)]
    glyph_fault: Option<String>,
}

#[derive(Deserialize)]
struct Evaluation {
    policy_sha256: String,
    #[serde(default)]
    result: TrainingScore,
}

#[derive(Default, Deserialize)]
struct TrainingScore {
    mean_reward: Option<f64>,
    delta_vs_incumbent: Option<f64>,
}

/// Why a settled evaluation's scores did not reach the stream.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum GlyphFault {
    /// The evaluation's producer directory does not exist (the effect process wrote no rows).
    ProducerMissing,
    /// The bridge refused to follow the run's evaluation directory as the stream.
    StreamRefused,
}

/// The run's evaluation Glyph directory: `<state>/workspace-evaluations/<sha256(run)>/glyph`.
pub(crate) fn glyph_root(state: &Path, run: &str) -> PathBuf {
    let run_key = format!("{:x}", Sha256::digest(run.as_bytes()));
    state.join(EVALUATIONS_DIR).join(run_key).join(GLYPH_DIR)
}

/// Follow the run's evaluation stream and record the evaluation fact, or journal the fault.
pub(crate) fn record_evaluation(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    cause: i64,
    operation: &OperationId,
    output: &RawValue,
) -> Result<()> {
    let settled: Settled = serde_json::from_str(output.get()).context("workspace_evaluation_result_invalid")?;
    ensure!(settled.effect == effect, "workspace_evaluation_effect_mismatch");
    let root = glyph_root(&crate::research_actions::state_directory(tx)?, run);
    if !root.join(PRODUCERS_DIR).join(&operation.0).is_dir() {
        let detail = settled.glyph_fault.unwrap_or_else(|| "producer_directory_absent".to_owned());
        return fault(tx, run, effect, cause, operation, GlyphFault::ProducerMissing, &detail);
    }
    // The follow either commits whole or not at all; its refusal is the fault's detail.
    tx.execute(&format!("SAVEPOINT {FOLLOW_SAVEPOINT}"), [])?;
    match crate::glyph_bridge::register_op::follow_mounted(tx, run, STREAM, &root) {
        Ok(()) => {
            tx.execute(&format!("RELEASE {FOLLOW_SAVEPOINT}"), [])?;
        }
        Err(refused) => {
            // Propagate SQLite/storage failures instead of swallowing them into a domain refusal,
            // preserving transaction-abort semantics.
            if refused.chain().any(|cause| cause.is::<rusqlite::Error>()) {
                return Err(refused);
            }
            tx.execute(&format!("ROLLBACK TO {FOLLOW_SAVEPOINT}"), [])?;
            tx.execute(&format!("RELEASE {FOLLOW_SAVEPOINT}"), [])?;
            return fault(tx, run, effect, cause, operation, GlyphFault::StreamRefused, &format!("{refused:#}"));
        }
    }
    let recorded = crate::surface::native::append(
        tx,
        run,
        WORKSPACE_EVALUATION,
        cause,
        json!({
            "operation": operation.0, "effect": effect,
            "policy_sha256": settled.evaluation.policy_sha256, "stream": STREAM,
        }),
        ActorRef::Agent("core"),
        None,
    )?;
    let score = settled.evaluation.result;
    if let Some(mean_reward) = score.mean_reward {
        crate::surface::native::record_workspace_score(
            tx, run, recorded, &operation.0, mean_reward, score.delta_vs_incumbent,
        )?;
    }
    Ok(())
}

/// Preserve the last trial and project a separate score for the exact policy bytes just saved.
pub(crate) fn record_saved_policy(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    operation: &OperationId,
    content: &str,
) -> Result<()> {
    let prior: Option<String> = tx.query_row(
        "SELECT json_extract(e.payload,'$.payload') FROM surface_fact_heads h
         JOIN events e ON e.run=h.run AND e.seq=h.seq
         WHERE h.run=? AND h.source=? AND h.kind='state'",
        params![run, WORKSPACE_SCORE_SOURCE],
        |row| row.get(0),
    ).optional()?;
    let Some(prior) = prior else { return Ok(()); };
    let digest = format!("{:x}", Sha256::digest(content.as_bytes()));
    let matched: Option<String> = tx.query_row(
        "SELECT json_extract(f.output,'$.evaluation.result') FROM file_actions f
         JOIN effects e USING(run,id)
         WHERE e.run=? AND e.phase=? AND f.action=?
           AND json_extract(f.output,'$.evaluation.policy_sha256')=?
         ORDER BY e.cursor DESC LIMIT 1",
        params![run, EffectPhase::Succeeded.as_str(), serde_json::to_string(&crate::files::Action::WorkspaceEvaluate)?, digest],
        |row| row.get(0),
    ).optional()?.flatten();
    let score = matched.map(|raw| serde_json::from_str::<TrainingScore>(&raw)).transpose()?.unwrap_or_default();
    let mut state: serde_json::Value = serde_json::from_str(&prior)?;
    let metrics = state["metrics"].as_array_mut().context("workspace_score_metrics_missing")?;
    metrics.retain(|metric| !matches!(metric["name"].as_str(), Some("Saved policy reward" | "Saved policy delta")));
    metrics.push(json!({"name":"Saved policy reward", "value":score.mean_reward}));
    if let Some(delta) = score.delta_vs_incumbent {
        metrics.push(json!({"name":"Saved policy delta", "value":delta}));
    }
    crate::surface::native::record_workspace_score_state(
        tx, run, cause, &operation.0, ActorRef::Engine, state,
    )?;
    Ok(())
}

/// lane:advfail (SYN-6427): why an owner-approved evaluation settled without scores. Closed.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EvaluationFailure {
    /// The effect process (or delivery) refused the evaluation; `code` says which refusal.
    Refused,
}

/// Journal the typed `workspace.evaluation.failed` native fact on [`STREAM`] for an evaluation
/// that settled refused. Like the recorded fact, the first one of a run registers the source,
/// so a run whose first evaluation fails still launches the Advisor's setup. `code` is the
/// delivery's stable refusal code; `refusal` the adapter's typed refusal, when it sent one.
pub(crate) fn record_failure(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    cause: i64,
    operation: &OperationId,
    code: crate::tool_registry::ToolRefusalCode,
    refusal: Option<&crate::effect_refusal::EffectRefusal>,
) -> Result<()> {
    crate::surface::native::append(
        tx,
        run,
        crate::surface::native::WORKSPACE_EVALUATION_FAILED,
        cause,
        json!({
            "operation": operation.0, "effect": effect, "stream": STREAM,
            "cause": EvaluationFailure::Refused, "code": code, "refusal": refusal,
        }),
        ActorRef::Engine,
        None,
    )?;
    Ok(())
}

fn fault(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    cause: i64,
    operation: &OperationId,
    kind: GlyphFault,
    detail: &str,
) -> Result<()> {
    crate::journal::append_explicit(
        tx,
        run,
        GLYPH_MISSING,
        cause,
        json!({"effect": effect, "operation": operation.0, "stream": STREAM, "cause": kind, "detail": detail}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Effect(effect),
            subject: SubjectId::Effect(effect),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn record_evaluation_propagates_sqlite_error_and_records_domain_refusal() -> Result<()> {
        let nonce = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos();
        let dir = std::env::temp_dir().join(format!(
            "sc-research-eval-r23-{}-{nonce}",
            std::process::id()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let run = "eval-r23";
        db.execute("INSERT INTO runs(run) VALUES(?1)", [run])?;
        db.execute("INSERT INTO run_state(run,phase) VALUES(?1,'active')", [run])?;
        db.execute(
            "INSERT INTO events(run,seq,kind,cause,payload) VALUES(?1,1,'run.started',0,'{}')",
            [run],
        )?;

        let op = OperationId("op-1".to_owned());
        let producer_dir = glyph_root(&dir, run).join(PRODUCERS_DIR).join(&op.0);
        std::fs::create_dir_all(&producer_dir)?;
        let output = RawValue::from_string(
            json!({
                "effect": "eff-1",
                "evaluation": {
                    "policy_sha256": "deadbeef",
                    "result": { "mean_reward": 1.0 }
                }
            })
            .to_string(),
        )?;

        // SQLite errors from `follow_mounted` must propagate instead of becoming `GlyphFault::StreamRefused`.
        db.execute_batch(
            "CREATE TEMP TRIGGER fail_glyph_sources BEFORE INSERT ON glyph_sources
             BEGIN SELECT RAISE(ABORT, 'simulated_sqlite_failure'); END;",
        )?;
        {
            let tx = db.transaction()?;
            let err = record_evaluation(&tx, run, "eff-1", 1, &op, &output)
                .err()
                .context("sqlite failure must propagate")?;
            assert!(
                err.chain().any(|cause| cause.is::<rusqlite::Error>()),
                "expected rusqlite::Error in chain, got: {err:#}"
            );
        }
        let missing_after_sqlite_err: i64 = db.query_row(
            "SELECT count(*) FROM events WHERE run=?1 AND kind=?2",
            params![run, GLYPH_MISSING],
            |row| row.get(0),
        )?;
        assert_eq!(missing_after_sqlite_err, 0);

        // Domain refusals (e.g. `GlyphSourcePathConflict`) still roll back the savepoint and record `GLYPH_MISSING`.
        db.execute_batch("DROP TRIGGER temp.fail_glyph_sources;")?;
        let other = dir.join("other-glyph");
        std::fs::create_dir_all(&other)?;
        {
            let tx = db.transaction()?;
            tx.execute(
                "INSERT INTO glyph_sources(run,stream,endpoint,window_ms,stall_ms,seq,state)
                 VALUES(?1,?2,?3,1000,1000,1,'active')",
                params![run, STREAM, other.to_string_lossy()],
            )?;
            record_evaluation(&tx, run, "eff-1", 1, &op, &output)?;
            tx.commit()?;
        }
        let fault_cause: String = db.query_row(
            "SELECT json_extract(payload,'$.cause') FROM events WHERE run=?1 AND kind=?2 ORDER BY seq DESC LIMIT 1",
            params![run, GLYPH_MISSING],
            |row| row.get(0),
        )?;
        assert_eq!(fault_cause, "stream_refused");

        drop(db);
        let _ = std::fs::remove_dir_all(&dir);
        Ok(())
    }
}
