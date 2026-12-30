//! Role turn reservation, provider selection, and context assembly.
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::Job as JobLifecycle;
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};

use crate::advice::{
    facts::{WakeOrigin, wake_origin},
    jobs,
};
use crate::domain_refusal::DomainRefusalCode;
use crate::fault::{EngineFault, FaultCode, FaultIds, Stage};
use crate::journal::identifier;
use crate::models;
pub use crate::profiles::Profile;
use crate::profiles::WorkspacePermissions;
use crate::reservation::{Details, Reservation};
use crate::turn_context::{Delivered, TurnCause};

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum TurnReservation {
    Dispatch(Box<ProviderDispatch>),
    Saved(Box<RawValue>),
}

#[derive(Deserialize, Serialize)]
pub(crate) struct ProviderDispatch {
    /// The compiled edition; the adapter withholds multi-agent tools and guides in `public`.
    #[serde(skip_deserializing)]
    edition: crate::edition::Edition,
    activity_updates: bool,
    active_nodes: crate::topology::ActiveNodes,
    active_sources: Vec<crate::provider_session::SourceGrant>,
    agent_tools: bool,
    workspace_write: bool,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    delegated_write: Option<bool>,
    provider: DispatchProvider,
    role: String,
    model: Option<String>,
    effort: Option<String>,
    service_tier: Option<String>,
    thread: Option<String>,
    provider_thread_binding: Option<models::ThreadBinding>,
    context: String,
    /// The byte of `context` where what the turn must do begins (`turn_context::Delivered`).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    ask_at: Option<usize>,
    service: Option<Box<RawValue>>,
    /// `<run>/<role>/<turn>/<revision>`: the single-shot turn address adapters parse.
    /// Stepped (Inkling) turns use `StepKey::identity` (`<journal>/<run>/<turn>`).
    identity: String,
    /// `<journal>/<run>/<role>/<turn>/<revision>`: the single-shot Shoal request identity,
    /// the one source of its `Idempotency-Key` and `prompt_cache_key` (see `request_identity`).
    request_identity: String,
}

/// `<journal>/<identity>`: a single-shot turn's Shoal request identity. `identity` repeats
/// across state directories (run names, engine turn ids), so the journal's `step_namespace`
/// prefix keeps two journals' turns from sharing a Gateway idempotency or cache key.
pub(crate) fn request_identity(db: &Connection, identity: &str) -> Result<String> {
    Ok(format!("{}/{identity}", crate::turn_steps::journal_namespace(db)?))
}

/// Providers whose adapters host dynamic agent tools. None do in this
/// release; dispatch and the agent-tool gate both read this one list.
pub(crate) const AGENT_TOOL_PROVIDERS: &[&str] = &[];

#[derive(Clone, Copy, Debug, Deserialize, Hash, PartialEq, Eq, Serialize)]
pub(crate) enum DispatchProvider {
    /// Legacy reader: receipts recorded before the retired provider was
    /// removed stay readable and renderable. Never assigned, never dispatched.
    #[serde(rename = "codex")]
    Retired,
    #[serde(rename = "inkling-2-mini")]
    Inkling,
    #[serde(rename = "chatgpt-subscription")]
    ChatGptSubscription,
    #[serde(rename = "morph-subscription")]
    MorphSubscription,
    #[serde(rename = "reflection-subscription")]
    ReflectionSubscription,
    #[serde(rename = "on-device")]
    OnDevice,
    #[serde(rename = "synth-swarms")]
    Swarms,
}

impl DispatchProvider {
    pub(crate) fn from_assignment(provider: &str) -> Result<Self> {
        match provider {
            "codex" => Err(DomainRefusalCode::ProviderRetired
                .required(None, "assigned_provider_dispatchable")
                .into()),
            "inkling-2-mini" => Ok(Self::Inkling),
            "chatgpt-subscription" => Ok(Self::ChatGptSubscription),
            "morph-subscription" => Ok(Self::MorphSubscription),
            "reflection-subscription" => Ok(Self::ReflectionSubscription),
            "on-device" => Ok(Self::OnDevice),
            "synth-swarms" => {
                crate::edition::require(None, crate::edition::EditionFeature::Swarms)?;
                Ok(Self::Swarms)
            }
            _ => anyhow::bail!("invalid_assigned_provider: {provider}"),
        }
    }

    pub(crate) const fn is_stepped(self) -> bool {
        !matches!(self, Self::Retired | Self::Swarms)
    }

    /// Whether the service finds the answer or the running call of a step by its key, so that asking
    /// again cannot start (and charge) a second one. No subscription endpoint promises that.
    pub(crate) const fn finds_steps_by_key(self) -> bool {
        !matches!(self, Self::ChatGptSubscription | Self::MorphSubscription | Self::ReflectionSubscription)
    }

    pub(crate) const fn id(self) -> &'static str {
        match self {
            Self::Retired => "codex",
            Self::Inkling => "inkling-2-mini",
            Self::ChatGptSubscription => "chatgpt-subscription",
            Self::MorphSubscription => "morph-subscription",
            Self::ReflectionSubscription => "reflection-subscription",
            Self::OnDevice => "on-device",
            Self::Swarms => "synth-swarms",
        }
    }
}

impl ProviderDispatch {
    pub(crate) const fn provider(&self) -> DispatchProvider {
        self.provider
    }

    /// The dispatched node role (`core`, `side`, or a subagent node id).
    pub(crate) fn role(&self) -> &str {
        &self.role
    }

    /// The rendered turn context the adapter receives as instructions.
    pub(crate) fn context(&self) -> &str {
        &self.context
    }

    pub(crate) const fn ask_at(&self) -> Option<usize> {
        self.ask_at
    }

    pub(crate) fn session_binding(&self) -> crate::provider_session::SessionBinding {
        crate::provider_session::SessionBinding::new(
            self.role.clone(),
            self.model.clone(),
            self.thread.clone(),
            self.workspace_write,
            self.delegated_write.unwrap_or_default(),
            self.agent_tools,
            self.active_sources.clone(),
        )
    }
}

pub(crate) fn turn(
    db: &mut Connection,
    run: &str,
    id: &str,
    role: &str,
    cause: i64,
) -> Result<TurnReservation> {
    ensure!(
        identifier(id) && identifier(role),
        DomainRefusalCode::InvalidTurnIdentity
            .required(Some(run), "turn_and_role_identifiers_valid")
            .with_turn(id)
    );
    let tx = db.transaction()?;
    let result = reserve(&tx, run, id, role, cause, None)?;
    tx.commit()?;
    Ok(result)
}

/// Names Core's workspace root in its dispatch context.
pub(crate) const WORKSPACE_ROOT_HEADING: &str = "Workspace root (relative tool paths resolve here; \
\"this workspace\" or \"here\" in a request means this directory):";

/// The runtime's workspace: its working directory, canonical. File tools resolve relative
/// paths against it (`files::resolve_external`). `None` when it cannot be read, and then the
/// context simply does not name it.
fn workspace_root() -> Option<String> {
    std::fs::canonicalize(".").ok()?.to_str().map(str::to_owned)
}

pub(crate) fn reserve(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    role: &str,
    cause: i64,
    queued_text: Option<&str>,
) -> Result<TurnReservation> {
    if let Some((prior, prior_cause, result)) = tx
        .query_row(
            "SELECT role,cause,result FROM turns WHERE run=? AND id=?",
            params![run, id],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, i64>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .optional()?
    {
        ensure!(
            prior_cause == cause,
            DomainRefusalCode::TurnIdentityConflict
                .signed(Some(run), "turn_cause_eq", prior_cause, cause)
                .with_turn(id)
        );
        ensure!(
            prior == role,
            DomainRefusalCode::TurnIdentityConflict
                .required(Some(run), "turn_role_matches")
                .with_turn(id)
        );
        return match result {
            Some(raw) => Ok(TurnReservation::Saved(RawValue::from_string(raw)?)),
            None => {
                let phase: Option<String> = tx
                    .query_row(
                        "SELECT phase FROM jobs WHERE run=? AND id=?",
                        params![run, id],
                        |row| row.get(0),
                    )
                    .optional()?;
                #[derive(Serialize)]
                struct SavedTurn<'a> {
                    outcome: &'a str,
                    id: &'a str,
                }
                Ok(TurnReservation::Saved(to_raw_value(&SavedTurn {
                    outcome: phase.as_deref().unwrap_or("unknown"),
                    id,
                })?))
            }
        };
    }
    let (rev, profile) = crate::profiles::load_active(tx, run)?;
    let (kind, payload): (String, String) = tx
        .query_row(
            "SELECT kind,payload FROM events WHERE run=? AND seq=?",
            params![run, cause],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?
        .ok_or_else(|| {
            DomainRefusalCode::TurnCauseRequired
                .required(Some(run), "turn_cause_exists")
                .with_turn(id)
        })?;
    let file_edit = crate::file_edit_facts::request_effect(&kind, &payload)?.is_some();
    // Only Core works in a box. Another agent, or an edit of the Mac's own file, would work outside it.
    let in_box = crate::agent_box::session::boxed(tx, run)?;
    ensure!(
        !in_box || (role == "core" && !file_edit),
        DomainRefusalCode::BoxCoreOnly.required(Some(run), "turn_works_in_the_box").with_turn(id)
    );
    // An advice turn's queued input carries no text: its prompt is built from the wake.
    if crate::input_queue::owns_turn(tx, run, id, cause)?
        && !crate::advice::delivery::owns_turn(tx, run, id, cause)?
    {
        ensure!(queued_text.is_some(), "input_turn_managed_by_queue");
    }
    // The direct Advisor input queue still uses its legacy "side" address.
    let model_role = if role == "side" && crate::profile_agents::store::active(tx, run)?
        .is_some_and(|set| set.agents.iter().any(|a| a.name == "advisor" && a.enabled)) {
        "advisor"
    } else { role };
    let (provider, goal) = profile.assignment(tx, run, model_role)?;
    ensure!(
        !crate::accounts::holds(tx, run, role, provider, crate::accounts::StartedBy::Fact(cause))?,
        DomainRefusalCode::ProviderPaused
            .required(Some(run), "provider_available")
            .with_turn(id)
    );
    let active_role_turns: u64 = tx.query_row(
        &format!(
            "SELECT count(*) FROM jobs j JOIN turns t USING(run,id)
         WHERE j.run=? AND t.role=? AND j.phase IN ({})",
            crate::turn_lifecycle::ACTIVE_JOB_PHASES_SQL
        ),
        params![run, role],
        |row| row.get(0),
    )?;
    ensure!(
        active_role_turns == 0,
        DomainRefusalCode::RoleBusy
            .limit(Some(run), "active_role_turns_eq", 0, active_role_turns)
            .with_turn(id)
    );
    // Delegations and ordinary workers leave reserved slots for Core and monitor wakes (SYN-6598).
    let wake_origin = wake_origin(&kind, &payload)?;
    let slot_class = slot_class_for(role, &kind, wake_origin);
    let base_limits = crate::temper_config::load(tx)?.limits();
    let worker_limit: u32 = crate::capacity::effective_worker_limits(tx, base_limits)?.worker_limit_for(slot_class);
    let active_workers: u32 = tx.query_row(
        &format!("SELECT count(*) FROM jobs WHERE phase IN ({})", crate::turn_lifecycle::WORKER_JOB_PHASES_SQL),
        [],
        |row| row.get(0),
    )?;
    if active_workers >= worker_limit {
        return Err(crate::fault::Refusal::capacity(worker_limit, active_workers, run, id).into());
    }
    let direct_manager = crate::side_angel::manager::guard_dispatch(tx, run, id, role)?;
    let mut resolved = models::resolve_binding(tx, run, model_role, provider)?;
    let agent_tools = AGENT_TOOL_PROVIDERS.contains(&provider);
    let active_sources = Vec::new();
    let compaction =
        crate::compaction::prepare(tx, run, role, provider, resolved.model.as_deref(), cause)?;
    if compaction.is_some() {
        // A queued model or effort change took effect at this boundary.
        resolved = models::resolve_binding(tx, run, model_role, provider)?;
    }
    let effort = match resolved.model.as_deref() {
        Some(model) => {
            let target = crate::effort_policy::Target { run, role, provider, model };
            crate::effort_policy::reserve(tx, target, resolved.effort.as_deref())?
        }
        None => crate::effort_policy::ReservedEffort::NOT_OFFERED,
    };
    let model = resolved.model;
    if role == "core"
        && let Some(id) = model.as_deref()
        && let Some(refusal) = crate::model_catalog::core_refusal(tx, run, provider, id)?
    {
        return Err(refusal.into());
    }
    let service_tier = models::service_tier(tx, run, role, provider, model.as_deref())?;
    let (thread, mut thread_binding) = models::bind_thread(
        tx,
        run,
        role,
        provider,
        model.as_deref(),
        agent_tools,
        &active_sources,
    )?;
    if compaction.is_some() {
        thread_binding = Some(models::ThreadBinding::Compacted);
    }
    let selected_edit: Option<i64> = tx
        .query_row(
            "SELECT seq FROM edit_inputs WHERE run=? AND id=?",
            params![run, id],
            |row| row.get(0),
        )
        .optional()?;
    if selected_edit.is_some() || file_edit {
        ensure!(
            selected_edit == Some(cause) && role == "core",
            DomainRefusalCode::EditTurnIdentityConflict
                .required(Some(run), "edit_turn_reservation_matches")
                .with_turn(id)
        );
    }
    let module_wake = matches!(
        wake_origin,
        Some(
            WakeOrigin::Machine | WakeOrigin::Message | WakeOrigin::Monitor | WakeOrigin::Delegated
        )
    );
    if module_wake {
        if wake_origin == Some(WakeOrigin::Message) {
            crate::messaging::check_wake(tx, run, role, &payload)?;
        }
        ensure!(
            tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM module_jobs \
                 WHERE run=?1 AND id=?2 AND role=?3 AND cause=?4 AND state=?5)",
                params![run, id, role, cause, JobLifecycle::Ready.phase()],
                |row| row.get::<_, bool>(0),
            )?,
            DomainRefusalCode::MachineReservationRequired
                .required(Some(run), "machine_reservation_ready")
                .with_turn(id)
        );
    } else {
        ensure!(
            (!id.starts_with("machine-") && !id.starts_with("wake-") && !id.starts_with("node-"))
                || wake_origin == Some(WakeOrigin::Advice),
            DomainRefusalCode::ReservedTurnIdentity
                .required(Some(run), "turn_identity_unreserved")
                .with_turn(id)
        );
    }
    let swarm_request = if role == "swarm-dispatch" {
        crate::edition::require(Some(run), crate::edition::EditionFeature::Swarms)?;
        Some(swarm_request(&kind, &payload, run, id)?)
    } else {
        None
    };
    let service = swarm_request.map(RawValue::from_string).transpose()?;
    // A bound review has its own explicit input. Never augment that input with
    // workspace memory, recent exchanges, unrelated checkpoints or inbox data.
    let paired = direct_manager || (role == "advisor" && kind == "advisor.checkpoint"
        && crate::side_angel::owns_turn(tx, run, id)?);
    let memory = if paired || in_box { Vec::new() } else {
        crate::documents::turn_context(tx, run, profile.plugins.as_deref())?
    };
    let node = crate::node_actor::NodeActor { run, id: role };
    let mail = if paired { Vec::new() } else { node.pending(tx)? };
    let checkpoint = if paired { None } else { crate::stream::latest_checkpoint(tx, run)? };
    let checkpoint_context = serde_json::to_string(&checkpoint)?;
    // Journal state stands inline as reference data, and what the turn must do ends the message.
    // Turns are not threaded: owner and woken turns carry the role's recent exchanges inline.
    // Timer ticks are not conversational follow-ups. Keep memory, inbox and
    // checkpoints, but do not feed a settled direct question back as an assignment.
    let heartbeat = queued_text.is_some() && profile.subagents_enabled()
        && crate::turn_context::side_heartbeat(role, &kind, &payload)?;
    let conversation = if paired || heartbeat { crate::turn_conversation::Conversation::default() } else {
        crate::turn_conversation::recent(tx, run, role, cause)?
    };
    // A wake or notice the engine queued to Core is not an owner request (dspy-live-1209c).
    let owner_input = queued_text.is_some() && crate::input_queue::owner_submitted(tx, run, cause)?;
    let turn_cause = match (queued_text, wake_origin) {
        (Some(text), _) if file_edit => TurnCause::FileEdit { text },
        (Some(request), _) if role == "core" && owner_input => {
            TurnCause::OwnerRequest { run, cause, request, conversation: &conversation }
        }
        (Some(text), _) if role == "core" => TurnCause::EngineInput { text, conversation: &conversation },
        (Some(notice), _) if heartbeat => TurnCause::SideHeartbeat { notice },
        (Some(text), _) => TurnCause::QueuedInput { text, conversation: &conversation },
        (None, Some(origin)) => {
            TurnCause::Wake { origin, payload: &payload, conversation: &conversation }
        }
        (None, None) => TurnCause::Event { kind: &kind, payload: &payload },
    };
    let crate::turn_context::Opening { lead: mut context, history, ask } =
        crate::turn_context::opening(role, &goal, &turn_cause)?;
    // What is the same in every turn comes first: a model server reuses equal text only from the start.
    // Core is told where its workspace is: "this workspace" in a request means it, not a
    // directory the request happens to name (dspy-live-1209c wrote into the key's repo).
    if role == "core" && !in_box {
        context.push_str("\nFor monitor notifications, wait for the owner's wake and pass the owning monitor.fired journal seq as monitor_fact_seq to queue_to. Reuse prior deliveries for the same occurrence.\nA refused delegation leaves required independent review outstanding. Withhold signoff until that review succeeds. Side-agent advice cannot replace an assigned reviewer.\nTrack dependencies and approval outcomes per artifact. Complete independent work separately. Never report an unattempted write as denied or publish a dependent result with missing inputs.");
        if let Some(root) = workspace_root() {
            context.push_str(&format!("\n{WORKSPACE_ROOT_HEADING} {root}"));
        }
    }
    context.push_str(&format!(
        "\n\n{history} Checkpoint {checkpoint_context}. Delivered messages {}. Memory documents: {}",
        serde_json::to_string(&mail)?,
        serde_json::to_string(&memory)?
    ));
    if role == "core" && !paired && !file_edit && !in_box {
        crate::agent_tools::plan::append_context(tx, run, &mut context)?;
    }
    let core_notice = role == "core" && (queued_text.is_some() || wake_origin == Some(WakeOrigin::Monitor));
    if (owner_input || core_notice) && !paired && !file_edit
        && let Some(begun) = crate::turn_conversation::shared::before_pause::of(tx, run, role, cause)?
    {
        context.push_str(&begun);
    }
    if role == "core" && (owner_input || core_notice) && !paired && !file_edit
        && let Some(done) = crate::turn_conversation::shared::failed_turns::before(tx, run, cause)?
    {
        context.push_str(&done);
    }
    if role == "core" && kind == crate::wakes::WAKE_FIRED
        && let Some(result) = crate::command_wake::context(tx, run, cause)?
    {
        context.push_str(&result);
    }
    if role != "core"
        && owner_input
        && !paired
        && crate::messaging::is_side_agent(tx, run, role)?
        && let Some(said) = crate::turn_conversation::shared::core_for_side(tx, run, cause)?
    {
        context.push_str(&said);
    }
    if kind == "input.received"
        && role != "core"
        && profile.subagents_enabled()
        && queued_text.is_some()
        && let Some(supplemental) = crate::side_judge::direct_request_context(tx, run, role, cause)?
    {
        context.push_str("\nSide-agent context for the owner's request: ");
        context.push_str(&supplemental.to_string());
    }
    if profile.subagents_enabled() && !paired && !file_edit {
        crate::side_judge::research_context(tx, run, role, owner_input, [&goal, &ask], &mut context)?;
    }
    if matches!(turn_cause, TurnCause::OwnerRequest { .. } | TurnCause::EngineInput { .. }) {
        let completed = crate::delegation::recent_completed_results(tx, run, role)?;
        if !completed.is_empty() {
            context.push_str("\nCompleted subagent results from this run (historical data; no new assignment): ");
            context.push_str(&serde_json::to_string(&completed)?);
        }
    }
    if role == "core" && !file_edit && let Some(advice) = node.last_answered_advice(tx)? {
        context.push_str("\nPrior Advisor recommendation already received by Core (historical evidence; no new message): ");
        context.push_str(&serde_json::to_string(&advice)?);
    }
    if role == "core" && !file_edit && let Some(said) = crate::turn_conversation::shared::side_for_core(tx, run)? {
        context.push_str(&said);
    }
    if role == "core" && !file_edit
        && let Some(failed) = crate::turn_conversation::shared::failed_reviews::for_core(tx, run)?
    {
        context.push_str(&failed);
    }
    if !paired && thread.is_none()
        && let Some(recap) = crate::compaction::recap(tx, run, role)?
    {
        context.push_str("\nCompacted context ");
        context.push_str(&serde_json::to_string(&recap)?);
    }
    // A side-agent wake, delegated turn, or digest-bound edit cannot inherit
    // the workspace write grant from a directly requested core turn.
    // Public edition never grants workspace_write, even if a stored profile row sets YOLO.
    let workspace_write = !in_box
        && cfg!(not(feature = "public-edition"))
        && profile.permissions == Some(WorkspacePermissions::Yolo)
        && role == "core"
        && matches!(kind.as_str(), "input.received" | "user.message");
    let mut cohort = None;
    let delivered = if paired {
        Delivered { text: queued_text.context("advisor_checkpoint_required")?.to_owned(), ask_at: None }
    } else if file_edit {
        ensure!(
            role == "core",
            DomainRefusalCode::CoreEditRequired
                .required(Some(run), "edit_uses_core_role")
                .with_turn(id)
        );
        let original: String = tx.query_row(
            "SELECT original FROM edit_inputs WHERE run=? AND seq=?",
            params![run, cause],
            |row| row.get(0),
        )?;
        Delivered::new(
            format!("{context}\nOriginal file as a JSON string: {}", serde_json::to_string(&original)?),
            &format!("{ask}\n\nThe owner requests an edit to the one named target. Return exactly one JSON object with a string field content holding the entire new UTF-8 file. No markdown fences."),
        )
    } else if wake_origin == Some(WakeOrigin::Advice) {
        let begun = Delivered::new(context, &ask);
        // It only adds to the end: what the review must do.
        let (text, snap) =
            crate::advice::wake_delivery(tx, run, id, role, cause, &rev, &payload, &begun.text)?;
        cohort = snap;
        Delivered { text, ..begun }
    } else {
        Delivered::new(context, &ask)
    };
    let context_ref = crate::blobs::put(tx, run, delivered.text.as_bytes())?;
    let active_turn = crate::turn_lifecycle::start(run, id, &context_ref.sha256)?;
    let seq = Reservation {
        run,
        id,
        node: role,
        provider,
        cause_seq: cause,
        cause_kind: &kind,
        cause_payload: &payload,
    }
    .append(
        tx,
        Details {
            workspace_write,
            model: model.as_deref(),
            effort,
            service_tier: service_tier.as_deref(),
            profile: &rev,
            context_ref: &context_ref,
            ask_at: delivered.ask_at,
            cohort: cohort.as_ref(),
            documents: &memory,
            thread: thread.as_deref(),
            provider_thread_binding: thread_binding.as_ref(),
            active_sources: &active_sources,
            checkpoint: checkpoint.as_ref().map(|checkpoint| checkpoint.reference()),
            inbox: &mail,
        },
    )?;
    if module_wake {
        jobs::start(tx, jobs::Queue::Module, run, id, cause, seq)?;
    }
    crate::advice::reserve(tx, run, id, cause, seq)?;
    node.consume(tx, seq, &mail)?;
    let adapter_fault = |cause: &'static str| {
        EngineFault::new(
            "daemon",
            Stage::Adapter,
            FaultCode::AdapterStart,
            cause,
            FaultIds::turn(run, id),
        )
    };
    let executable = std::env::var("SYNTH_CODE_PROVIDER_PYTHON")
        .map_err(|_| adapter_fault("provider_interpreter_required"))?;
    ensure!(
        std::path::Path::new(&executable).is_absolute(),
        adapter_fault("provider_interpreter_must_be_absolute")
    );
    tx.execute(
        "INSERT INTO turns VALUES(?,?,?,?,NULL)",
        params![run, id, role, cause],
    )?;
    tx.execute(
        "INSERT INTO jobs VALUES(?,?,?,?,?,?)",
        params![run, id, seq, rev, provider, active_turn.phase()],
    )?;
    crate::topology::turn_started(tx, run, role, id, seq)?;
    let active_nodes = crate::topology::active_nodes(tx, run, Some(role))?;
    let identity = format!("{run}/{role}/{id}/{rev}");
    Ok(TurnReservation::Dispatch(Box::new(ProviderDispatch {
        edition: crate::edition::EDITION,
        activity_updates: true,
        active_nodes,
        active_sources,
        agent_tools,
        workspace_write,
        delegated_write: None,
        provider: DispatchProvider::from_assignment(provider)?,
        role: role.into(),
        model,
        effort: effort.effort.map(|level| level.as_str().to_owned()),
        service_tier,
        thread,
        provider_thread_binding: thread_binding,
        context: delivered.text,
        ask_at: delivered.ask_at,
        service,
        request_identity: request_identity(tx, &identity)?,
        identity,
    })))
}

#[cfg(test)]
pub(crate) fn valid_swarm_ceiling(raw: Option<&str>) -> bool {
    swarm_ceiling_cents(raw).is_some_and(|cents| (1..=500).contains(&cents))
}

#[derive(Deserialize)]
struct SwarmFact<'a> {
    source: Option<String>,
    kind: Option<String>,
    #[serde(borrow)]
    payload: Option<&'a RawValue>,
}

#[derive(Deserialize)]
struct SwarmFactPayload {
    #[serde(default, deserialize_with = "swarm_text")]
    summary: Option<String>,
}

#[derive(Deserialize)]
struct SwarmInput {
    #[serde(default, deserialize_with = "swarm_text")]
    ceiling: Option<String>,
    #[serde(default, deserialize_with = "swarm_text")]
    question: Option<String>,
}

fn swarm_text<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> std::result::Result<Option<String>, D::Error> {
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Field {
        Text(String),
        Other(serde::de::IgnoredAny),
    }
    Ok(match Field::deserialize(deserializer)? {
        Field::Text(text) => Some(text),
        Field::Other(_) => None,
    })
}

fn swarm_request(kind: &str, payload: &str, run: &str, id: &str) -> Result<String> {
    let missing_cause = || {
        DomainRefusalCode::ExplicitSwarmRequestRequired
            .required(Some(run), "swarms_request_cause")
            .with_turn(id)
    };
    ensure!(kind == "source.fact", missing_cause());
    let envelope: SwarmFact<'_> = serde_json::from_str(payload)?;
    ensure!(
        envelope.source.as_deref() == Some("native-swarms")
            && envelope.kind.as_deref() == Some(crate::surface::native::SWARM_REQUEST),
        missing_cause()
    );
    let invalid_request = || {
        DomainRefusalCode::InvalidSwarmRequest
            .required(Some(run), "swarm_request_schema")
            .with_turn(id)
    };
    let fields = envelope.payload.ok_or_else(invalid_request)?;
    let fact: SwarmFactPayload =
        serde_json::from_str(fields.get()).map_err(|_| invalid_request())?;
    let summary = fact.summary.ok_or_else(invalid_request)?;
    let service: SwarmInput = serde_json::from_str(&summary).map_err(|_| invalid_request())?;
    let ceiling_code = DomainRefusalCode::InvalidSwarmCeiling;
    let ceiling = swarm_ceiling_cents(service.ceiling.as_deref()).ok_or_else(|| {
        ceiling_code
            .required(Some(run), "swarm_ceiling_decimal_format")
            .with_turn(id)
    })?;
    ensure!(
        (1..=500).contains(&ceiling),
        ceiling_code
            .range(Some(run), "swarm_ceiling_cents", 1, 500, ceiling)
            .with_turn(id)
    );
    let question_code = DomainRefusalCode::InvalidQuestion;
    let question = service.question.ok_or_else(|| {
        question_code
            .required(Some(run), "swarm_question_string")
            .with_turn(id)
    })?;
    let bytes = question.len() as u64;
    ensure!(
        (1..=1200).contains(&bytes),
        question_code
            .range(Some(run), "swarm_question_bytes", 1, 1200, bytes)
            .with_turn(id)
    );
    Ok(summary)
}

fn swarm_ceiling_cents(raw: Option<&str>) -> Option<u64> {
    let (dollars, cents) = raw?.split_once('.')?;
    if cents.len() != 2
        || !cents.bytes().all(|byte| byte.is_ascii_digit())
        || dollars.is_empty()
        || !dollars.bytes().all(|byte| byte.is_ascii_digit())
        || (dollars.len() > 1 && dollars.starts_with('0'))
    {
        return None;
    }
    dollars
        .parse::<u64>()
        .ok()?
        .checked_mul(100)?
        .checked_add(cents.parse().ok()?)
}

/// Map a turn's role and cause event to its worker-slot reservation class (SYN-6598).
/// One authoritative source shared by `roles::reserve` and `step_settle::claim_resume`.
pub(crate) fn slot_class_for(
    role: &str,
    kind: &str,
    origin: Option<WakeOrigin>,
) -> crate::temper_config::SlotClass {
    if role == "core" {
        crate::temper_config::SlotClass::Core
    } else if origin == Some(WakeOrigin::Monitor) || kind == "monitor.fired" {
        crate::temper_config::SlotClass::Monitor
    } else {
        crate::temper_config::SlotClass::Worker
    }
}

/// Resolve the worker-slot class of an already-reserved turn from its `turns` and `events` rows.
pub(crate) fn turn_slot_class(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
) -> Result<crate::temper_config::SlotClass> {
    let row: Option<(String, i64)> = tx
        .query_row(
            "SELECT role, cause FROM turns WHERE run=?1 AND id=?2",
            params![run, turn],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((role, cause)) = row else {
        return Ok(crate::temper_config::SlotClass::Worker);
    };
    if role == "core" {
        return Ok(crate::temper_config::SlotClass::Core);
    }
    let event: Option<(String, String)> = tx
        .query_row(
            "SELECT kind, payload FROM events WHERE run=?1 AND seq=?2",
            params![run, cause],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    let Some((kind, payload)) = event else {
        return Ok(crate::temper_config::SlotClass::Worker);
    };
    let origin = wake_origin(&kind, &payload)?;
    Ok(slot_class_for(&role, &kind, origin))
}

#[cfg(all(test, feature = "public-edition"))]
mod edition_tests {
    use crate::edition::{EditionFeature, assert_refused};

    #[test]
    fn swarms_provider_is_refused() {
        match super::DispatchProvider::from_assignment("synth-swarms") {
            Ok(provider) => panic!("public edition admitted {provider:?}"),
            Err(error) => assert_refused(&error, EditionFeature::Swarms),
        }
        assert!(super::DispatchProvider::from_assignment("codex").is_err());
    }
}
