//! Which reasoning effort a role's next request uses, and when a change reaches it (SUB-631).
//!
//! Owner rule: a change that keeps the provider's cached prefix applies at the next turn. Any
//! other change waits for the next successful context compaction (`step.checkpoint_applied`).
//!
//! The selection (`model_efforts`) is the owner's latest choice. The effort in use is the one the
//! role's last turn carried, from its `turn.reserved` fact or a later `settings.applied`. A held
//! change is the difference between the two, so it needs no state of its own: it survives a
//! restart, the latest choice wins, choosing the effort in use withdraws it, and a new model or
//! provider starts from its own selection.
use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};

use crate::{
    domain_refusal::DomainRefusalCode,
    journal::append_explicit,
    model_catalog::{ReasoningEffort, SupportState},
    model_lists::{self, OfferedEfforts},
    model_routes,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
    settings_boundary::{SETTINGS_APPLIED, SETTINGS_QUEUED},
    step_context::ContextPlan,
    step_loop::StepTurn,
    turn_steps::StepKey,
};

/// The effort of one turn's requests.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct TurnEffort {
    /// The effort the model works at.
    pub(crate) in_use: ReasoningEffort,
    /// The request's `reasoning.effort`. Changing it rewrites the cached prefix, so a route that
    /// accepts `configuration_update` keeps the first value and carries `in_use` as an update.
    pub(crate) request_level: ReasoningEffort,
}

impl TurnEffort {
    const fn same(effort: ReasoningEffort) -> Self {
        Self { in_use: effort, request_level: effort }
    }

    /// The `configuration_update` effort, when the request level differs from the effort in use.
    pub(crate) fn update(self) -> Option<ReasoningEffort> {
        (self.in_use != self.request_level).then_some(self.in_use)
    }
}

/// Why a turn carries the effort it does.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum EffortBasis {
    Chosen,
    RouteDefault,
    /// The owner chose another effort, which waits for a compaction.
    Held,
    /// The route's effort control is unsupported or unverified: requests carry none.
    NotOffered,
}

/// Why a change waits for a compaction.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum HoldReason {
    RouteRewritesPrefix,
    RouteUnverified,
}

/// When a chosen effort reaches the model.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(tag = "applies", rename_all = "snake_case")]
pub(crate) enum Applies {
    NextTurn,
    AfterCompaction { reason: HoldReason },
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
pub(crate) struct PendingEffort {
    pub(crate) effort: ReasoningEffort,
    #[serde(flatten)]
    pub(crate) applies: Applies,
}

/// The next turn's effort, as its `turn.reserved` fact records it.
#[derive(Clone, Copy, Debug, Serialize)]
pub(crate) struct ReservedEffort {
    pub(crate) effort: Option<ReasoningEffort>,
    request_effort: Option<ReasoningEffort>,
    effort_basis: EffortBasis,
    pending_effort: Option<PendingEffort>,
}

impl ReservedEffort {
    /// A turn whose requests carry no effort.
    pub(crate) const NOT_OFFERED: Self =
        Self { effort: None, request_effort: None, effort_basis: EffortBasis::NotOffered, pending_effort: None };
}

/// What a settings change did to the role's live context.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum SettingsOutcome {
    /// The role has no turn on this model, so its first one starts with the selection.
    NoThread,
    NextTurn,
    /// Held until the next compaction.
    Queued,
    /// The selection is what the role already uses. Any held change is withdrawn.
    Unchanged,
}

/// The effort a client shows for a role: the one in use, and a change that has not reached it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct EffortView {
    pub(crate) in_use: ReasoningEffort,
    pub(crate) pending: Option<PendingEffort>,
}

/// One role's requests on one model route.
#[derive(Clone, Copy)]
pub(crate) struct Target<'a> {
    pub(crate) run: &'a str,
    pub(crate) role: &'a str,
    pub(crate) provider: &'a str,
    pub(crate) model: &'a str,
}

struct Plan {
    next: TurnEffort,
    basis: EffortBasis,
    pending: Option<PendingEffort>,
    carried: Option<TurnEffort>,
}

/// The effort recorded for a turn, or `None` when it carried none.
#[derive(Deserialize)]
struct Recorded {
    model: Option<String>,
    effort: Option<ReasoningEffort>,
    #[serde(default)]
    request_effort: Option<ReasoningEffort>,
}

impl Recorded {
    /// Facts written before `request_effort` existed sent the effort at request level.
    fn turn_effort(&self) -> Option<TurnEffort> {
        self.effort.map(|in_use| TurnEffort { in_use, request_level: self.request_effort.unwrap_or(in_use) })
    }
}

/// The model and effort a turn was reserved with. They stay fixed for the turn, whatever the
/// owner selects while it runs or waits. No effort: its requests carry none.
pub(crate) fn reserved(db: &Connection, run: &str, reservation: i64) -> Result<(String, Option<TurnEffort>)> {
    let recorded = recorded(db, run, reservation)?;
    let effort = recorded.turn_effort();
    let model = recorded.model.ok_or_else(|| {
        DomainRefusalCode::ModelTargetProviderRequired.required(Some(run), "step_model_required")
    })?;
    Ok((model, effort))
}

fn recorded(db: &Connection, run: &str, seq: i64) -> Result<Recorded> {
    let payload: String =
        db.query_row("SELECT payload FROM events WHERE run=? AND seq=?", params![run, seq], |row| row.get(0))?;
    serde_json::from_str(&payload).with_context(|| format!("effort_record_invalid: {run}#{seq}"))
}

/// The reservation and provider of the role's last turn.
fn last_turn(db: &Connection, target: Target<'_>) -> Result<Option<(i64, String)>> {
    Ok(db
        .query_row(
            "SELECT j.seq,j.provider FROM jobs j JOIN turns t USING(run,id)
             WHERE t.run=? AND t.role=? ORDER BY j.seq DESC LIMIT 1",
            params![target.run, target.role],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?)
}

/// The effort of the role's last turn on this route, after any change applied since.
fn carried(db: &Connection, target: Target<'_>) -> Result<Option<TurnEffort>> {
    let Some((reservation, provider)) = last_turn(db, target)? else { return Ok(None) };
    let turn = recorded(db, target.run, reservation)?;
    if provider != target.provider || turn.model.as_deref() != Some(target.model) {
        return Ok(None);
    }
    let applied: Option<i64> = db
        .query_row(
            "SELECT seq FROM events WHERE run=? AND kind=? AND seq>? AND json_extract(payload,'$.role')=?
             ORDER BY seq DESC LIMIT 1",
            params![target.run, SETTINGS_APPLIED, reservation, target.role],
            |row| row.get(0),
        )
        .optional()?;
    match applied {
        Some(seq) => {
            let change = recorded(db, target.run, seq)?;
            Ok(if change.model.as_deref() == Some(target.model) { change.turn_effort() } else { turn.turn_effort() })
        }
        None => Ok(turn.turn_effort()),
    }
}

/// How a changed effort would reach this route. `None` for a model the route list does not name.
fn change_state(target: Target<'_>) -> SupportState {
    model_routes::model(target.provider, target.model)
        .map_or(SupportState::Unknown, |route| route.cache_preserving_effort_change.state)
}

/// Only a role that uses tools runs long enough to compact. A side step answers from a context
/// built for that turn, so it has no prefix to keep.
fn compacts(db: &Connection, target: Target<'_>) -> Result<bool> {
    Ok(crate::step_surface::run_step_role(db, target.run, target.role)?.uses_tools())
}

fn plan(db: &Connection, target: Target<'_>, selected: Option<&str>) -> Result<Option<Plan>> {
    let OfferedEfforts::Offered { levels, default } =
        model_lists::efforts(db, target.run, target.provider, target.model)?
    else {
        return Ok(None);
    };
    // A level the account's list has dropped since it was chosen is never sent.
    let chosen = selected.map(parse).transpose()?.filter(|level| levels.contains(level));
    let (requested, basis) = match (chosen, default) {
        (Some(effort), _) => (effort, EffortBasis::Chosen),
        (None, Some(default)) => (default, EffortBasis::RouteDefault),
        (None, None) => return Ok(None),
    };
    let carried = carried(db, target)?;
    let apply = |next| Plan { next, basis, pending: None, carried };
    let Some(last) = carried else { return Ok(Some(apply(TurnEffort::same(requested)))) };
    if last.in_use == requested {
        return Ok(Some(apply(last)));
    }
    if !levels.contains(&last.in_use) {
        return Ok(Some(apply(TurnEffort::same(requested))));
    }
    let reason = match change_state(target) {
        SupportState::Supported => return Ok(Some(apply(TurnEffort { in_use: requested, ..last }))),
        SupportState::Unsupported => HoldReason::RouteRewritesPrefix,
        SupportState::Unknown => HoldReason::RouteUnverified,
    };
    if !compacts(db, target)? {
        return Ok(Some(apply(TurnEffort::same(requested))));
    }
    let pending = PendingEffort { effort: requested, applies: Applies::AfterCompaction { reason } };
    Ok(Some(Plan { next: last, basis: EffortBasis::Held, pending: Some(pending), carried }))
}

fn parse(effort: &str) -> Result<ReasoningEffort> {
    ReasoningEffort::from_wire(effort).with_context(|| format!("stored_reasoning_effort_unknown: {effort}"))
}

/// The effort the role's next turn is reserved with.
pub(crate) fn reserve(db: &Connection, target: Target<'_>, selected: Option<&str>) -> Result<ReservedEffort> {
    Ok(match plan(db, target, selected)? {
        Some(plan) => ReservedEffort {
            effort: Some(plan.next.in_use),
            request_effort: Some(plan.next.request_level),
            effort_basis: plan.basis,
            pending_effort: plan.pending,
        },
        None => ReservedEffort::NOT_OFFERED,
    })
}

/// What a client shows for the role now. A running turn keeps the effort it started with.
/// `None` when the route offers no effort.
pub(crate) fn view(db: &Connection, target: Target<'_>, selected: Option<&str>) -> Result<Option<EffortView>> {
    let Some(plan) = plan(db, target, selected)? else { return Ok(None) };
    if let Some(running) = plan.carried
        && plan.pending.is_none()
        && running.in_use != plan.next.in_use
        && turn_active(db, target)?
    {
        let pending = PendingEffort { effort: plan.next.in_use, applies: Applies::NextTurn };
        return Ok(Some(EffortView { in_use: running.in_use, pending: Some(pending) }));
    }
    Ok(Some(EffortView { in_use: plan.next.in_use, pending: plan.pending }))
}

fn turn_active(db: &Connection, target: Target<'_>) -> Result<bool> {
    Ok(db.query_row(
        &format!(
            "SELECT EXISTS(SELECT 1 FROM jobs j JOIN turns t USING(run,id)
             WHERE j.run=? AND t.role=? AND j.phase IN ({}))",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ),
        params![target.run, target.role],
        |row| row.get(0),
    )?)
}

/// What the committed selection does to the role's live context.
pub(crate) fn outcome(db: &Connection, target: Target<'_>, selected: Option<&str>) -> Result<SettingsOutcome> {
    Ok(match plan(db, target, selected)? {
        Some(Plan { pending: Some(_), .. }) => SettingsOutcome::Queued,
        Some(Plan { carried: Some(last), next, .. }) if last.in_use == next.in_use => SettingsOutcome::Unchanged,
        Some(Plan { carried: Some(_), .. }) => SettingsOutcome::NextTurn,
        Some(Plan { carried: None, .. }) | None => SettingsOutcome::NoThread,
    })
}

#[derive(Serialize)]
struct Queued<'a> {
    role: &'a str,
    provider: &'a str,
    model: &'a str,
    #[serde(flatten)]
    pending: PendingEffort,
    effort_in_use: ReasoningEffort,
}

/// Journal that a chosen effort waits. Facts only: `plan` decides from the selection.
pub(crate) fn record_held(tx: &Transaction<'_>, target: Target<'_>, cause: i64, selected: Option<&str>) -> Result<()> {
    let Some(Plan { pending: Some(pending), next, .. }) = plan(tx, target, selected)? else { return Ok(()) };
    append_explicit(
        tx,
        target.run,
        SETTINGS_QUEUED,
        cause,
        Queued { role: target.role, provider: target.provider, model: target.model, pending, effort_in_use: next.in_use },
        metadata(target.role, None),
    )?;
    Ok(())
}

fn metadata<'a>(role: &'a str, turn: Option<&'a str>) -> FactMetadata<'a> {
    FactMetadata {
        actor: ActorRef::Engine,
        cause: CauseRef::System("effort_policy"),
        subject: SubjectId::Node(role),
        turn,
        kind_version: 1,
    }
}

/// The boundary a held effort applied at.
#[derive(Clone, Copy, Serialize)]
#[serde(rename_all = "snake_case")]
enum Boundary {
    Compaction,
    /// The owner forced it with `set_settings_apply`.
    ApplyNow,
}

#[derive(Serialize)]
struct Applied<'a> {
    role: &'a str,
    provider: &'a str,
    model: &'a str,
    effort: ReasoningEffort,
    request_effort: ReasoningEffort,
    previous_effort: ReasoningEffort,
    boundary: Boundary,
    /// The first step that carries the effort, for a change applied inside a turn.
    #[serde(skip_serializing_if = "Option::is_none")]
    from_step: Option<u32>,
}

/// Past a boundary the prefix is rebuilt, so an unverified route takes the change at request level.
fn after_boundary(target: Target<'_>, last: TurnEffort, requested: ReasoningEffort) -> TurnEffort {
    match change_state(target) {
        SupportState::Supported => TurnEffort { in_use: requested, ..last },
        SupportState::Unsupported | SupportState::Unknown => TurnEffort::same(requested),
    }
}

fn append_applied(
    tx: &Transaction<'_>,
    target: Target<'_>,
    cause: i64,
    (last, next): (TurnEffort, TurnEffort),
    at: Option<&StepKey<'_>>,
) -> Result<i64> {
    let fact = Applied {
        role: target.role,
        provider: target.provider,
        model: target.model,
        effort: next.in_use,
        request_effort: next.request_level,
        previous_effort: last.in_use,
        boundary: if at.is_some() { Boundary::Compaction } else { Boundary::ApplyNow },
        from_step: at.map(|key| key.step),
    };
    append_explicit(tx, target.run, SETTINGS_APPLIED, cause, fact, metadata(target.role, at.map(|key| key.turn)))
}

/// The owner forced the boundary: the role's next turn carries the held effort.
pub(crate) fn apply_now(tx: &Transaction<'_>, target: Target<'_>, selected: Option<&str>) -> Result<Option<i64>> {
    let Some(Plan { pending: Some(pending), next, .. }) = plan(tx, target, selected)? else { return Ok(None) };
    let (cause, _) = last_turn(tx, target)?.context("held_effort_without_turn")?;
    let applied = after_boundary(target, next, pending.effort);
    append_applied(tx, target, cause, (next, applied), None).map(Some)
}

/// The effort of `key.step`. The first request built from a checkpoint takes the owner's latest
/// choice and journals it with that request, so a resend rebuilds the same bytes. Every other
/// step keeps the effort before it.
pub(crate) fn step_effort(
    tx: &Transaction<'_>,
    key: &StepKey<'_>,
    turn: &StepTurn<'_>,
    context: &ContextPlan,
) -> Result<Option<TurnEffort>> {
    let Some(reserved) = turn.effort else { return Ok(None) };
    let target = Target { run: turn.run, role: turn.actor, provider: turn.provider.id(), model: turn.model };
    let applied: Option<i64> = tx
        .query_row(
            "SELECT e.seq FROM events e JOIN fact_metadata m USING(run,seq)
             WHERE e.run=? AND m.turn=? AND e.kind=? AND json_extract(e.payload,'$.from_step')<=?
             ORDER BY e.seq DESC LIMIT 1",
            params![key.run, key.turn, SETTINGS_APPLIED, key.step],
            |row| row.get(0),
        )
        .optional()?;
    let current = match applied {
        Some(seq) => recorded(tx, key.run, seq)?.turn_effort().unwrap_or(reserved),
        None => reserved,
    };
    if context.checkpoint.is_none() || context.base != key.step || requested(tx, key)? {
        return Ok(Some(current));
    }
    let Some(chosen) = chosen(tx, target)? else { return Ok(Some(current)) };
    if chosen == current.in_use {
        return Ok(Some(current));
    }
    let next = after_boundary(target, current, chosen);
    append_applied(tx, target, turn.cause, (current, next), Some(key))?;
    Ok(Some(next))
}

fn requested(tx: &Transaction<'_>, key: &StepKey<'_>) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turn_steps WHERE run=? AND turn=? AND step=?)",
        params![key.run, key.turn, key.step],
        |row| row.get(0),
    )?)
}

/// The role's latest choice for this route. `None` when the role now points at another provider
/// or model: that selection waits for the next turn.
fn chosen(tx: &Transaction<'_>, target: Target<'_>) -> Result<Option<ReasoningEffort>> {
    let (_, profile) = crate::profiles::load_active(tx, target.run)?;
    if profile.assignment(tx, target.run, target.role)?.0 != target.provider {
        return Ok(None);
    }
    let binding = crate::models::resolve_binding(tx, target.run, target.role, target.provider)?;
    if binding.model.as_deref() != Some(target.model) {
        return Ok(None);
    }
    let OfferedEfforts::Offered { levels, default } =
        model_lists::efforts(tx, target.run, target.provider, target.model)?
    else {
        return Ok(None);
    };
    let chosen = binding.effort.as_deref().map(parse).transpose()?.filter(|level| levels.contains(level));
    Ok(chosen.or(default))
}

#[cfg(test)]
#[path = "effort_policy_tests.rs"]
mod tests;
