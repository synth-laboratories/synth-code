//! Owner-bound review mounts applied within the triggering journal transaction.
use super::{Machine, replay_workflow, require_one_review, validate};
use crate::domain_refusal::DomainRefusalCode;
use anyhow::{Result, ensure};
use rusqlite::{OptionalExtension, Transaction, params};
use serde_json::{json, value::RawValue};

/// Attach one review-only machine to future committed events in this workspace.
pub(crate) fn bind_workflow(
    tx: &Transaction,
    run: &str,
    workspace: &str,
    machine: &Machine,
    revision: &str,
    active: bool,
) -> Result<serde_json::Value> {
    use crate::edition::{EditionFeature, require};
    require(Some(run), EditionFeature::ReviewWorkflow)?;
    let bound: Option<String> = tx
        .query_row("SELECT target FROM binding WHERE id=1", [], |row| {
            row.get(0)
        })
        .optional()?;
    ensure!(
        bound.as_deref() == Some(workspace),
        DomainRefusalCode::WorkflowWorkspaceMismatch
            .required(Some(run), "saved_review_workspace_matches_owner_state")
    );
    require_one_review(run, machine)?;
    let code = DomainRefusalCode::InvalidMachine;
    ensure!(
        revision.len() == 64
            && revision.bytes().all(|b| b.is_ascii_hexdigit())
            && machine.requires.is_empty()
            && machine.transitions[0].from == machine.initial,
        code.required(
            Some(run),
            "saved_review_has_valid_revision_and_initial_trigger"
        )
    );
    validate(run, std::slice::from_ref(machine), None)?;
    let definition = serde_json::to_string(machine)?;
    let existing: Option<(String, String)> = tx
        .query_row(
            "SELECT revision,definition FROM workspace_workflow_bindings
             WHERE workspace=? AND name=?",
            params![workspace, machine.name],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    if let Some((stored_revision, stored_definition)) = existing {
        ensure!(
            stored_revision != revision || stored_definition == definition,
            code.required(Some(run), "saved_review_revision_definition_immutable")
        );
        ensure!(
            active || stored_revision == revision,
            code.required(Some(run), "saved_review_revision_matches_before_unbind")
        );
    } else {
        ensure!(
            active,
            code.required(Some(run), "saved_review_binding_exists")
        );
    }
    let count: u64 = tx.query_row(
        "SELECT count(*) FROM workspace_workflow_bindings WHERE workspace=? AND name<>?",
        params![workspace, machine.name],
        |row| row.get(0),
    )?;
    const MAX_SAVED_REVIEWS: u64 = 12;
    ensure!(
        count < MAX_SAVED_REVIEWS,
        DomainRefusalCode::MachineLimit.limit(
            Some(run),
            "saved_reviews_before_binding_lt",
            MAX_SAVED_REVIEWS,
            count,
        )
    );
    tx.execute(
        "INSERT INTO workspace_workflow_bindings VALUES(?,?,?,?,?)
         ON CONFLICT(workspace,name) DO UPDATE SET revision=excluded.revision,
            definition=excluded.definition,active=excluded.active",
        params![workspace, machine.name, revision, definition, active],
    )?;
    Ok(
        json!({"workspace": workspace, "machine": machine.name, "revision": revision, "active": active}),
    )
}

pub(super) fn fire_bound_reviews(
    tx: &Transaction,
    run: &str,
    kind: &str,
    event: i64,
    data: &RawValue,
) -> Result<()> {
    let bindings = tx
        .prepare(
            "SELECT revision,definition FROM workspace_workflow_bindings
         WHERE workspace=(SELECT target FROM binding WHERE id=1) AND active=1
           AND EXISTS(SELECT 1 FROM profiles WHERE run=?) ORDER BY name",
        )?
        .query_map([run], |row| {
            Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    for (revision, definition) in bindings {
        let machine: Machine = serde_json::from_str(&definition)?;
        let [rule] = machine.transitions.as_slice() else {
            anyhow::bail!("invalid_saved_review_binding");
        };
        if !rule.matches(tx, kind, &machine.initial, data)? {
            continue;
        }
        let count: u64 = tx.query_row(
            "SELECT count(*) FROM workflow_replays WHERE run=? AND revision=?",
            params![run, revision],
            |row| row.get(0),
        )?;
        if count < u64::from(machine.limit) {
            replay_workflow(tx, run, &machine, &revision, event)?;
        }
    }
    Ok(())
}
