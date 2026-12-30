//! Run-scoped reads for the terminal's status, roles, checkpoints and pending edits.

use crate::agent_tools_legacy::MonitorState;
use crate::profiles::Profile;
use crate::topology::NodePhase;
use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{EffectPhase, Input};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::{Deserialize, Serialize};

const ITEMS_MAX: usize = 1000;

#[derive(Serialize)]
pub(crate) struct OwnerView {
    runs: Vec<String>,
    cursor: u64,
    phase: String,
    profile_revision: Option<String>,
    profile: Option<Profile>,
    checkpoint: Option<Checkpoint>,
    /// Available only to an owner preparing a new local checkpoint. Ordinary reads
    /// and replays neither expand the model context nor start inference.
    #[serde(skip_serializing_if = "Option::is_none")]
    checkpoint_source: Option<CheckpointSource>,
    context_usage: ContextUsage,
    /// The docs each role's latest turn was built from (`turn_context_docs`), core first.
    context_docs: Vec<ContextDoc>,
    /// The journal documents (skill pins, Tanha standards, Pressure preferences, research) a turn reads now.
    context_documents: Vec<crate::documents::ContextDocument>,
    /// Side-agent roster and owner-visible settings for this run's edition.
    side_agents: Vec<SideAgent>,
    side_activity: Vec<crate::state_view::SideActivity>,
    automation: crate::state_view::Automation,
    provider_pauses: Vec<crate::state_view::ProviderPause>,
    /// The delegation limits and doc that govern core's subagents (`[temper.roles.core|subagent]`).
    subagents: SubagentPolicy,
    /// The compiled guide catalog (`crate::guides`) and which guides this run read (SYN-6628).
    guides: Vec<GuideEntry>,
    /// Every bundled pack's activation state (`crate::pack_activation`) and its guide (SYN-6628).
    plugins: Vec<PluginEntry>,
    nodes: Vec<Node>,
    pending_effects: Vec<PendingEffect>,
    /// Standing approvals (SUB-583) and beta grants (SYN-6659) in force for this run, oldest first.
    approval_grants: Vec<crate::approval_grants::ActiveGrant>,
    /// The one folder outside the project that the person lets this run write in.
    extra_folder: Option<crate::extra_folder::FolderView>,
    /// The box that the session runs in; null for a session on the Mac.
    agent_box: Option<crate::agent_box::session::BoxView>,
}

#[derive(Serialize)]
struct Checkpoint {
    id: String,
    through: u64,
    summary: String,
    seq: u64,
}

#[derive(Serialize)]
struct Node {
    id: String,
    parent: String,
    class: String,
    state: String,
}

#[derive(Serialize)]
struct SideAgent {
    name: String,
    /// Named absence: the workspace and shipped config leave `enabled` unset.
    enabled: Option<bool>,
    effort: Option<String>,
    signals: Vec<String>,
    context_doc: Option<String>,
    playbook: Option<String>,
    heartbeat: Option<String>,
    budget_share: Option<f64>,
    /// The set keys above the runtime parses but does not enforce yet (`temper_config::KEYS`).
    planned: Vec<&'static str>,
}

#[derive(Serialize)]
struct SubagentPolicy {
    /// Subagents core may have open at once.
    max_concurrent: u64,
    /// Subagents core may delegate per run; named absence: no per-run cap.
    max_per_run: Option<u64>,
    /// Turns a subagent takes before it must report back.
    max_turns: Option<u32>,
    /// Subagents a subagent may open; 0 while nested delegation is off.
    nested_concurrent: u64,
    context_doc: Option<String>,
}

fn subagent_policy(db: &Connection, run: &str) -> Result<SubagentPolicy> {
    use crate::temper_config::RoleClass;
    let config = crate::temper_config::load(db)?;
    let core = crate::capacity::effective_core_delegation(db, run, config.delegation(RoleClass::Core)?)?;
    let nested = config.delegation(RoleClass::Subagent)?;
    Ok(SubagentPolicy {
        max_concurrent: core.concurrent,
        max_per_run: core.per_run,
        max_turns: nested.max_turns,
        nested_concurrent: nested.concurrent,
        context_doc: config.subagent_doc().map(str::to_owned),
    })
}

fn public_side_agents(
    db: &Connection,
    run: &str,
    profile: Option<&Profile>,
) -> Result<Vec<SideAgent>> {
    use crate::profile_agents::{Cadence, PromptSource, RoleClass, store};
    use crate::wakes::{Condition, policy};

    let Some(profile) = profile.filter(|profile| profile.subagents_enabled()) else {
        return Ok(Vec::new());
    };
    let agents = match store::active(db, run)? {
        Some(version) => version.agents,
        None => policy::initial_agents(profile)?,
    };
    agents
        .into_iter()
        .filter(|agent| agent.role == RoleClass::Side)
        .map(|agent| {
            let mut signals: Vec<String> = policy::conditions(&agent, 0)?
                .into_iter()
                .filter(|(_, condition)| matches!(condition, Condition::Signal { .. }))
                .filter_map(|(key, _)| {
                    key.strip_prefix(policy::SIGNAL_KEY_PREFIX).map(str::to_owned)
                })
                .collect();
            // Graded evidence uses advice-keyed wakes instead of a persistent role wake.
            if agent.wake.signals.iter().any(|signal| signal.0 == "grade.recorded") {
                signals.push("grade.recorded".to_owned());
            }
            let playbook = match agent.prompt {
                PromptSource::Document { id } => Some(id),
                PromptSource::Inline { .. } => None,
            };
            Ok(SideAgent {
                name: agent.name,
                enabled: Some(agent.enabled),
                effort: None,
                signals,
                context_doc: None,
                playbook,
                heartbeat: match agent.wake.cadence {
                    Cadence::None => None,
                    Cadence::Every { seconds } => Some(format!("{seconds}s")),
                },
                budget_share: None,
                planned: Vec::new(),
            })
        })
        .collect()
}

fn beta_side_agents(db: &Connection) -> Result<Vec<SideAgent>> {
    use crate::temper_config::{KEYS, KeyStatus};
    let planned = |key: &'static str, set: bool| {
        let status = KEYS.iter().find(|(name, _)| name.strip_prefix("roles.") == Some(key));
        (set && matches!(status, Some((_, KeyStatus::Planned)))).then_some(key)
    };
    let config = crate::temper_config::load(db)?;
    Ok(config
        .side_roles(crate::edition::EDITION)
        .map(|(name, role)| SideAgent {
            name: name.to_owned(),
            enabled: role.enabled,
            effort: role.effort.clone(),
            signals: role.signals.clone().unwrap_or_default(),
            context_doc: role.context_doc.clone(),
            playbook: role.playbook.clone(),
            heartbeat: role.heartbeat.clone(),
            budget_share: role.budget_share,
            planned: [
                planned("enabled", role.enabled.is_some()),
                planned("effort", role.effort.is_some()),
                planned("signals", role.signals.is_some()),
                planned("heartbeat", role.heartbeat.is_some()),
                planned("budget_share", role.budget_share.is_some()),
            ]
            .into_iter()
            .flatten()
            .collect(),
        })
        .collect())
}

#[derive(Serialize)]
struct GuideEntry {
    name: &'static str,
    pack: &'static str,
    path: &'static str,
    bytes: u64,
    sha256: String,
    description: String,
    /// `agent` (in core's guide index, served by `read_guide`) or `operator` (owner surfaces
    /// only); `null` when the guide declares none, which is treated as operator-only.
    audience: Option<crate::guides::Audience>,
    /// The core tools an agent guide tells core to call.
    tools: Vec<&'static str>,
    /// `read_guide` delivered it to a turn of this run (a recorded `guide` row in state `read`).
    read: bool,
}

/// The shipped guides, in catalog order, each marked when any turn of `run` read it.
fn guides(db: &Connection, run: &str) -> Result<Vec<GuideEntry>> {
    let read = db
        .prepare("SELECT DISTINCT path FROM turn_context_docs WHERE run=?1 AND kind=?2 AND state=?3")?
        .query_map(
            params![
                run,
                crate::turn_context::docs::DocKind::Guide.as_str(),
                crate::turn_context::docs::DocState::Read.as_str()
            ],
            |row| row.get::<_, String>(0),
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(crate::guides::catalog()
        .map(|guide| GuideEntry {
            name: guide.name,
            pack: guide.pack,
            path: guide.path,
            bytes: guide.bytes(),
            sha256: guide.sha256(),
            description: guide.description(),
            audience: guide.audience(),
            tools: guide.tools(),
            read: read.iter().any(|path| path == guide.path),
        })
        .collect())
}

/// A bundled pack's activation, from the latest committed `synth-plugin-<pack>.json` setting.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
enum PluginState {
    /// Enabled and its backend environment is materialized and sealed.
    Ready,
    /// Owner approved an inline adapter that needs no separate backend environment.
    OwnerApproved,
    /// Enabled, but its backend environment is missing or unsealed.
    EnvironmentMissing,
    /// No committed enable: the owner must approve `enable_pack` (or `plugins enable`).
    Off,
    /// The compiled edition or release scope does not offer the pack.
    EditionUnavailable,
    /// The pack has no backend environment and no pack setting (`core`, `jobs`, `subagents`, ...).
    NotEnableable,
}

#[derive(Serialize)]
struct PluginEntry {
    name: &'static str,
    state: PluginState,
    /// The pack's own guide in the catalog (`read_guide(name)`), when it ships one.
    guide: Option<&'static str>,
    /// Guides the pack ships, its own and its skills'.
    guides: Vec<&'static str>,
}

/// Every bundled pack the compiled edition knows (enableable, public bundled, or shipping a
/// guide), sorted by name.
fn plugin_states(db: &Connection, run: &str) -> Result<Vec<PluginEntry>> {
    use crate::pack_activation::{self, PackEligibility};
    let mut names: Vec<&'static str> = pack_activation::ENABLEABLE_PACKS
        .iter()
        .chain(crate::edition::PUBLIC_BUNDLED_PACKS)
        .copied()
        .chain(crate::guides::catalog().map(|guide| guide.pack))
        .collect();
    names.sort_unstable();
    names.dedup();
    names
        .into_iter()
        .map(|pack| {
            let state = match (
                pack_activation::owner_inline_approval(db, run, pack)?,
                pack_activation::eligibility(run, pack),
            ) {
                (Some(true), _) => PluginState::OwnerApproved,
                (Some(false), _) => PluginState::Off,
                (None, PackEligibility::Unknown) => PluginState::NotEnableable,
                (None, PackEligibility::EditionUnavailable) => PluginState::EditionUnavailable,
                (None, PackEligibility::Admitted) if !pack_activation::is_enabled(db, run, pack)? => PluginState::Off,
                (None, PackEligibility::Admitted) if pack_activation::is_ready(db, run, pack)? => PluginState::Ready,
                (None, PackEligibility::Admitted) => PluginState::EnvironmentMissing,
            };
            let shipped: Vec<&'static str> =
                crate::guides::catalog().filter(|guide| guide.pack == pack).map(|guide| guide.name).collect();
            Ok(PluginEntry { name: pack, state, guide: shipped.iter().copied().find(|name| *name == pack), guides: shipped })
        })
        .collect()
}

#[derive(Serialize)]
struct ContextDoc {
    role: String,
    kind: String,
    path: Option<String>,
    origin: Option<String>,
    /// `used`, or the recorded absence code (`context_doc_missing`, ...).
    state: String,
    bytes: Option<u64>,
    /// The `agent.playbook` revision a playbook used.
    revision: Option<i64>,
}

/// The recorded docs of each role's most recent turn, in context order, core first.
fn context_docs(db: &Connection, run: &str) -> Result<Vec<ContextDoc>> {
    let docs = db
        .prepare(
            "WITH latest AS (
                SELECT role,turn FROM turn_context_docs WHERE run=?1 AND rowid IN (
                    SELECT max(rowid) FROM turn_context_docs WHERE run=?1 GROUP BY role))
             SELECT d.role,d.kind,d.path,d.origin,d.state,length(b.body),p.revision
             FROM turn_context_docs d
             JOIN latest l ON l.role=d.role AND l.turn=d.turn
             LEFT JOIN blobs b ON b.sha256=d.sha256
             LEFT JOIN turn_context_playbooks p
               ON p.run=d.run AND p.turn=d.turn AND d.kind='playbook' AND d.state=?3
             WHERE d.run=?1 ORDER BY d.role<>'core',d.role,d.ord LIMIT ?2",
        )?
        .query_map(params![run, ITEMS_MAX + 1, crate::turn_context::docs::DocState::Used.as_str()], |row| {
            Ok(ContextDoc {
                role: row.get(0)?,
                kind: row.get(1)?,
                path: row.get(2)?,
                origin: row.get(3)?,
                state: row.get(4)?,
                bytes: row.get(5)?,
                revision: row.get(6)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ensure!(docs.len() <= ITEMS_MAX, "owner_view_context_docs_limit");
    Ok(docs)
}

#[derive(Serialize)]
struct ContextUsage {
    #[serde(skip_serializing_if = "Option::is_none")]
    compaction: Option<crate::step_context::Meter>,
    reserved_context_bytes: Option<u64>,
    last_report: Option<ContextReport>,
    /// The answer after `last_report` whose use nobody reported, as when it was cut off.
    unreported: Option<UnreportedAnswer>,
}

#[derive(Serialize)]
struct UnreportedAnswer {
    seq: u64,
    outcome: Option<String>,
}

#[derive(Serialize)]
struct ContextReport {
    seq: u64,
    input_tokens: Option<u64>,
    cached_tokens: Option<u64>,
    output_tokens: Option<u64>,
    reasoning_tokens: Option<u64>,
}

fn reported_tokens(row: &Row<'_>, column: usize) -> rusqlite::Result<Option<u64>> {
    Ok(row
        .get::<_, Option<String>>(column)?
        .and_then(|encoded| encoded.parse().ok()))
}

fn context_usage(db: &Connection, run: &str) -> Result<ContextUsage> {
    let reserved_context_bytes = db
        .query_row(
            "SELECT json_extract(payload,'$.context_ref.bytes') FROM events
             WHERE run=?1 AND kind='turn.reserved' AND json_extract(payload,'$.role')='core'
             ORDER BY seq DESC LIMIT 1",
            [run],
            |row| row.get(0),
        )
        .optional()?
        .flatten();
    let last_report = db
        .query_row(
            "WITH turns_report AS (
                SELECT seq,json_extract(payload,'$.usage') AS usage FROM events
                WHERE run=?1 AND kind='turn.finished'
                  AND json_extract(payload,'$.role')='core'
                  AND json_type(payload,'$.usage')='object'
                ORDER BY seq DESC LIMIT 1
             ), steps_report AS (
                SELECT s.answered_seq AS seq,json_extract(s.receipt,'$.usage') AS usage
                FROM turn_steps s JOIN turns t ON t.run=s.run AND t.id=s.turn
                WHERE s.run=?1 AND t.role='core' AND s.answered_seq IS NOT NULL
                  AND json_type(s.receipt,'$.usage')='object'
                ORDER BY s.answered_seq DESC LIMIT 1
             )
             SELECT seq,
                    usage -> '$.input_tokens',
                    usage -> '$.input_tokens_details.cached_tokens',
                    usage -> '$.output_tokens',
                    usage -> '$.output_tokens_details.reasoning_tokens'
             FROM (SELECT * FROM turns_report UNION ALL SELECT * FROM steps_report)
             ORDER BY seq DESC LIMIT 1",
            [run],
            |row| {
                Ok(ContextReport {
                    seq: row.get(0)?,
                    input_tokens: reported_tokens(row, 1)?,
                    cached_tokens: reported_tokens(row, 2)?,
                    output_tokens: reported_tokens(row, 3)?,
                    reasoning_tokens: reported_tokens(row, 4)?,
                })
            },
        )
        .optional()?;
    let unreported = unreported_answer(db, run)?
        .filter(|answer| last_report.as_ref().is_none_or(|report| answer.seq > report.seq));
    Ok(ContextUsage {
        compaction: crate::step_context::meter(db, run)?,
        reserved_context_bytes,
        last_report,
        unreported,
    })
}

/// Core's newest ended turn, when its last request has no count. A refused turn asked nothing.
fn unreported_answer(db: &Connection, run: &str) -> Result<Option<UnreportedAnswer>> {
    let newest = db
        .query_row(
            "SELECT seq,json_extract(payload,'$.outcome.kind'),
                    json_type(payload,'$.usage')='object' OR json_type(payload,'$.usage_ref')='object'
                    OR json_extract(payload,'$.completed_step_usage.failed_attempt_usage')=?2
             FROM events WHERE run=?1 AND kind='turn.finished' AND json_extract(payload,'$.role')='core'
             ORDER BY seq DESC LIMIT 1",
            params![run, crate::turn_settlement::FailedAttemptUsage::RetainedInCompletedSteps.as_str()],
            |row| {
                let answer = UnreportedAnswer { seq: row.get(0)?, outcome: row.get(1)? };
                Ok((answer, row.get::<_, Option<bool>>(2)?.unwrap_or(false)))
            },
        )
        .optional()?;
    Ok(newest.and_then(|(answer, counted)| {
        (!counted && answer.outcome.as_deref() != Some("refused")).then_some(answer)
    }))
}

#[derive(Serialize)]
struct CheckpointSource {
    provider: &'static str,
    model: String,
    session_label: crate::project_rules::Label,
    read_projects: std::collections::BTreeSet<std::path::PathBuf>,
    objective: crate::agent_tools::plan::Snapshot,
}

fn checkpoint_source(db: &Connection, run: &str, profile: Option<&Profile>) -> Result<Option<CheckpointSource>> {
    const PROVIDER: &str = "on-device";
    // A checkpoint must never add a new destination for the run or spend an
    // API balance. Lab sessions have a narrower package-specific consent.
    if profile.is_none_or(|p| p.core.id() != PROVIDER)
        || crate::agent_box::session::lab_package(db, run)?.is_some()
    {
        return Ok(None);
    }
    let Some(model) = crate::models::selected(db, run, "core", PROVIDER)? else {
        return Ok(None);
    };
    Ok(Some(CheckpointSource {
        provider: PROVIDER,
        model,
        session_label: crate::session_label::current(db, run)?,
        read_projects: crate::read_projects::of(db, run)?,
        objective: crate::agent_tools::plan::latest(db, run)?,
    }))
}

pub(crate) fn read(
    db: &Connection,
    run: &str,
    checkpoint_id: Option<&str>,
) -> Result<crate::journal_reply::CommandReply> {
    let (cursor, phase) = db.query_row(
        "SELECT (SELECT MAX(seq) FROM events WHERE run=?1),phase FROM run_state WHERE run=?1",
        [run],
        |row| Ok((row.get(0)?, row.get(1)?)),
    )?;
    let profile = db
        .query_row(
            "SELECT rev,config FROM profiles WHERE run=? ORDER BY seq DESC LIMIT 1",
            [run],
            |row| Ok((row.get::<_, String>(0)?, row.get::<_, String>(1)?)),
        )
        .optional()?;
    let (profile_revision, profile) = match profile {
        Some((rev, raw)) => (
            Some(rev),
            Some(crate::role_migration::profile(&raw).context("invalid_stored_profile")?),
        ),
        None => (None, None),
    };
    let plugins = profile.as_ref().and_then(|profile| profile.plugins.as_deref());
    let context_documents = crate::documents::turn_context(db, run, plugins)?
        .iter()
        .map(crate::documents::ContextDocument::from)
        .collect();
    let checkpoint = db
        .query_row(
            &format!(
                "{} WHERE c.run=?1 AND (?2 IS NULL OR c.id=?2) ORDER BY c.seq DESC LIMIT 1",
                crate::stream::CHECKPOINT_READ
            ),
            params![run, checkpoint_id],
            |row| {
                Ok(Checkpoint {
                    id: row.get(0)?,
                    through: row.get(1)?,
                    summary: row.get(2)?,
                    seq: row.get(3)?,
                })
            },
        )
        .optional()?;
    let runs = db
        .prepare("SELECT run FROM runs ORDER BY rowid DESC LIMIT ?")?
        .query_map([ITEMS_MAX + 1], |row| row.get(0))?
        .collect::<rusqlite::Result<Vec<String>>>()?;
    let nodes = db
        .prepare(
            "SELECT n.id,n.parent,json_extract(e.payload,'$.class'),n.state FROM nodes n
         JOIN events e ON e.run=n.run AND e.seq=n.opened
         WHERE n.run=? AND e.kind='node.opened' ORDER BY n.opened LIMIT ?",
        )?
        .query_map(params![run, ITEMS_MAX + 1], |row| {
            Ok(Node {
                id: row.get(0)?,
                parent: row.get(1)?,
                class: row.get(2)?,
                state: row.get(3)?,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let side_agents = match crate::edition::EDITION {
        crate::edition::Edition::Public => public_side_agents(db, run, profile.as_ref())?,
        crate::edition::Edition::Beta => beta_side_agents(db)?,
    };
    let pending_effects = pending(db, run)?;
    ensure!(runs.len() <= ITEMS_MAX, "owner_view_runs_limit");
    ensure!(nodes.len() <= ITEMS_MAX, "owner_view_nodes_limit");
    let (side_activity, automation) = crate::state_view::agent_snapshot(db, run, cursor)?;
    let checkpoint_source = if checkpoint_id.is_some() && checkpoint.is_none() {
        checkpoint_source(db, run, profile.as_ref())?
    } else {
        None
    };
    Ok(crate::journal_reply::CommandReply::from(OwnerView {
        runs,
        cursor,
        phase,
        profile_revision,
        profile,
        checkpoint,
        checkpoint_source,
        context_usage: context_usage(db, run)?,
        context_docs: context_docs(db, run)?,
        context_documents,
        side_agents,
        side_activity,
        automation,
        provider_pauses: crate::state_view::provider_pauses(db, run)?,
        subagents: subagent_policy(db, run)?,
        guides: guides(db, run)?,
        plugins: plugin_states(db, run)?,
        nodes,
        pending_effects,
        approval_grants: crate::approval_grants::active(run)?,
        extra_folder: crate::extra_folder::view(db, run)?,
        agent_box: crate::agent_box::session::view(db, run)?,
    }))
}

/// One file effect awaiting the owner, in journal (proposal) order.
#[derive(Serialize)]
pub(crate) struct PendingEffect {
    effect_id: String,
    digest: String,
    /// The step call's tool name, or `owner_edit` / `turn_edit` when no step call proposed it.
    tool: String,
    path: String,
    action: crate::files::Action,
    /// Whether a standing approval may decide this card, or why only the owner may (SUB-583).
    standing: crate::approval_grants::standing::Standing,
    /// Only the person answers it: no mode and no standing approval does, whatever a client is set to.
    persons_alone: bool,
    /// The agent that asked and the agents above it: whom a standing approval on this card covers.
    asker: crate::approval_grants::holder::Asker,
    /// What the reviewer said of this action. It decides nothing.
    advice: Option<crate::auto_approve::Advice>,
    bytes: u64,
    phase: String,
    proposed_seq: u64,
    proposed_at: Option<String>,
    run: String,
    turn: Option<String>,
    step: Option<u32>,
    call_id: Option<String>,
}

fn pending(db: &Connection, run: &str) -> Result<Vec<PendingEffect>> {
    let rows = db
        .prepare(
            "SELECT e.id,e.digest,e.name,f.action,length(CAST(e.body AS BLOB)),e.phase,
                    d.origin_seq,t.at,COALESCE(c.turn,d.turn),
                    COALESCE(c.name,CASE WHEN d.turn IS NULL THEN 'owner_edit' ELSE 'turn_edit' END),
                    c.step,c.call_id
             FROM effects e JOIN file_actions f USING(run,id) JOIN effect_delivery d USING(run,id)
             LEFT JOIN event_time t ON t.run=e.run AND t.seq=d.origin_seq
             LEFT JOIN turn_step_calls c ON c.run=e.run AND c.effect_id=e.id
             WHERE e.run=?1 AND e.phase IN (?3,?4) ORDER BY d.origin_seq LIMIT ?2",
        )?
        .query_map(
            params![
                run,
                ITEMS_MAX + 1,
                EffectPhase::Proposed.as_str(),
                EffectPhase::Approved.as_str()
            ],
            |row| {
                Ok((
                    row.get::<_, String>(0)?,
                    row.get::<_, String>(1)?,
                    row.get::<_, String>(2)?,
                    row.get::<_, String>(3)?,
                    row.get::<_, u64>(4)?,
                    row.get::<_, String>(5)?,
                    row.get::<_, u64>(6)?,
                    row.get::<_, Option<String>>(7)?,
                    row.get::<_, Option<String>>(8)?,
                    row.get::<_, String>(9)?,
                    row.get::<_, Option<u32>>(10)?,
                    row.get::<_, Option<String>>(11)?,
                ))
            },
        )?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    ensure!(rows.len() <= ITEMS_MAX, "owner_view_effects_limit");
    rows.into_iter()
        .map(
            |(
                effect_id,
                digest,
                path,
                action,
                bytes,
                phase,
                proposed_seq,
                proposed_at,
                turn,
                tool,
                step,
                call_id,
            )| {
                let asker = crate::approval_grants::holder::of(db, run, &effect_id)?;
                Ok(PendingEffect {
                    standing: crate::approval_grants::standing::of(db, run, &effect_id, &asker)?,
                    // A card that cannot be read is left to the person; the rest of the view still shows.
                    persons_alone: crate::effect_delivery::persons_alone(db, run, &effect_id).unwrap_or(true),
                    asker,
                    advice: crate::auto_approve::advice(db, run, &effect_id, &digest)?,
                    effect_id,
                    digest,
                    tool,
                    path,
                    action: serde_json::from_str(&action).context("invalid_stored_action")?,
                    bytes,
                    phase,
                    proposed_seq,
                    proposed_at,
                    run: run.to_owned(),
                    turn,
                    step,
                    call_id,
                })
            },
        )
        .collect()
}

/// Largest decision page `approvals.list` serves.
pub(crate) const APPROVALS_PAGE_MAX: u64 = engine_core::limits::APPROVALS_PAGE_MAX;

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Decision {
    Approved,
    Denied,
    Deferred,
}

/// One owner (or cancellation) decision on a file effect.
#[derive(Serialize)]
pub(crate) struct DecisionEntry {
    seq: u64,
    effect_id: String,
    decision: Decision,
    actor: String,
    at: Option<String>,
    digest: Option<String>,
    path: Option<String>,
    cancelled_by: Option<String>,
    /// The revoked plugin that ended the turn, when a revoke did.
    plugin: Option<String>,
    effect_state: Option<EffectDecisionState>,
}

/// Current delivery state of the effect referenced by a decision. The cursor
/// names the latest effect transition, which can postdate the decision.
#[derive(Serialize)]
struct EffectDecisionState {
    phase: String,
    seq: u64,
    reason: Option<String>,
}

/// Pending effects plus a page of decisions, read straight from the journal.
#[derive(Serialize)]
pub(crate) struct ApprovalsList {
    run: String,
    pending: Vec<PendingEffect>,
    decisions: Vec<DecisionEntry>,
    next_after: Option<u64>,
}

/// `approvals.list`: works for any run in the journal, attached or not. Without
/// `after` it returns the most recent `limit` decisions; with `after` the next
/// `limit` decisions whose seq is greater. Decisions are always in journal order.
/// The effect state on each row is live. Decision paging uses the decision sequence.
pub(crate) fn approvals_list(
    db: &Connection,
    run: &str,
    after: Option<u64>,
    limit: u64,
) -> Result<ApprovalsList> {
    ensure!(
        (1..=APPROVALS_PAGE_MAX).contains(&limit),
        crate::domain_refusal::DomainRefusalCode::InvalidPageLimit.range(
            Some(run),
            "approvals_limit",
            1,
            APPROVALS_PAGE_MAX,
            limit
        )
    );
    let pending = pending(db, run)?;
    // Old facts predate actor/at/digest/path; fall back to event_time and the effect row.
    let sql = "SELECT ev.seq,json_extract(ev.payload,'$.effect'),ev.kind,
                      COALESCE(json_extract(ev.payload,'$.actor'),
                               CASE WHEN json_extract(ev.payload,'$.cancelled_by') IS NULL
                                    THEN 'local_owner' ELSE 'engine' END),
                      COALESCE(json_extract(ev.payload,'$.at'),t.at),
                      COALESCE(json_extract(ev.payload,'$.digest'),e.digest),
                      COALESCE(json_extract(ev.payload,'$.path'),e.name),
                      json_extract(ev.payload,'$.cancelled_by'),
                      e.phase,e.cursor,
                      substr(COALESCE(json_extract(latest.payload,'$.refusal.code'),
                                      json_extract(latest.payload,'$.detail'),
                                      json_extract(latest.payload,'$.fault')),1,256),
                      json_extract(ev.payload,'$.plugin')
               FROM events ev
               LEFT JOIN event_time t ON t.run=ev.run AND t.seq=ev.seq
               LEFT JOIN effects e ON e.run=ev.run AND e.id=json_extract(ev.payload,'$.effect')
               LEFT JOIN events latest ON latest.run=e.run AND latest.seq=e.cursor
               WHERE ev.run=?1 AND ev.kind IN ('effect.approved','effect.denied','effect.deferred')";
    let ordered = match after {
        Some(_) => format!("{sql} AND ev.seq>?2 ORDER BY ev.seq LIMIT ?3"),
        None => format!(
            "SELECT * FROM ({sql} AND ?2 IS NULL ORDER BY ev.seq DESC LIMIT ?3) ORDER BY 1"
        ),
    };
    let decisions = db
        .prepare(&ordered)?
        .query_map(params![run, after, limit], |row| {
            let kind: String = row.get(2)?;
            let phase: Option<String> = row.get(8)?;
            let state = |phase| Ok::<_, rusqlite::Error>(EffectDecisionState { phase, seq: row.get(9)?, reason: row.get(10)? });
            let effect_state = phase.map(state).transpose()?;
            Ok(DecisionEntry {
                seq: row.get(0)?,
                effect_id: row.get(1)?,
                decision: match kind.as_str() {
                    "effect.approved" => Decision::Approved,
                    "effect.deferred" => Decision::Deferred,
                    _ => Decision::Denied,
                },
                actor: row.get(3)?,
                at: row.get(4)?,
                digest: row.get(5)?,
                path: row.get(6)?,
                cancelled_by: row.get(7)?,
                plugin: row.get(11)?,
                effect_state,
            })
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let next_after = match (after, decisions.last()) {
        (Some(_), Some(last)) if decisions.len() as u64 == limit => Some(last.seq),
        _ => None,
    };
    Ok(ApprovalsList {
        run: run.to_owned(),
        pending,
        decisions,
        next_after,
    })
}

#[derive(Deserialize)]
struct MonitorSnapshot {
    watch: Vec<String>,
    state: Option<MonitorState>,
}

pub(crate) fn monitor_settled(
    db: &Connection,
    run: &str,
    event: &crate::history_contract::DurableEvent,
) -> Result<bool> {
    let status = event
        .payload
        .get("status")
        .with_context(|| format!("monitor_status_required: run={run}, seq={}", event.seq))?;
    let Some(status) = status.decode::<Option<MonitorSnapshot>>()? else {
        return Ok(false);
    };
    if status.watch.is_empty() {
        return Ok(
            status.state.context("monitor_state_required")?.as_str() == MonitorState::Done.as_str()
        );
    }
    Ok(db.query_row(
        "SELECT NOT EXISTS (
             SELECT 1 FROM json_each(?2) AS watched
             LEFT JOIN nodes n ON n.run=?1 AND n.id=watched.value
             WHERE n.state IS NULL OR n.state=?3
         )",
        params![
            run,
            serde_json::to_string(&status.watch)?,
            NodePhase::Open.as_str(),
        ],
        |row| row.get(0),
    )?)
}

#[derive(Serialize)]
pub(crate) struct InputResult {
    input: crate::input_queue::InputReceipt,
    result: Option<Box<serde_json::value::RawValue>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) attempt_state: Option<crate::turn_live::LiveRetryStatus>,
}

impl InputResult {
    pub(crate) const fn has_result(&self) -> bool {
        self.result.is_some()
    }

    pub(crate) fn admitted_turn(&self) -> Option<&str> {
        match &self.input.outcome {
            Input::Admitted { turn } => Some(turn.0.as_str()),
            _ => None,
        }
    }
}

/// Read the exact compact completion receipt persisted by the turn settlement. For a message that waits
/// out a provider pause it is the receipt of the turn that met the pause: who waits here learns why.
pub(crate) fn input_result(db: &Connection, run: &str, id: &str) -> Result<InputResult> {
    let input = crate::input_queue::get(db, run, id)?;
    let Input::Admitted { turn } = &input.outcome else {
        let met_pause: Option<String> = if input.outcome == Input::Queued {
            db.query_row(
                "SELECT result FROM turns WHERE run=? AND role=? AND cause=? ORDER BY rowid DESC LIMIT 1",
                params![run, input.target.0, input.message_seq],
                |row| row.get(0),
            )
            .optional()?
        } else {
            None
        };
        return Ok(InputResult {
            input,
            result: met_pause.map(serde_json::value::RawValue::from_string).transpose()?,
            attempt_state: None,
        });
    };
    let saved: Option<String> = db
        .query_row(
            "SELECT result FROM turns WHERE run=? AND id=? AND role=? AND cause=?",
            params![run, turn.0, input.target.0, input.message_seq],
            |row| row.get(0),
        )
        .context("admitted_input_turn_binding_missing")?;
    let result = saved
        .map(serde_json::value::RawValue::from_string)
        .transpose()?;
    Ok(InputResult {
        input,
        result,
        attempt_state: None,
    })
}
