use serde::{Deserialize, Serialize};

use crate::files::Action;

pub const WIRE_VERSION: u64 = 2;
pub const MAX_FRAME_BYTES: usize = engine_core::limits::FRAME_BYTES_MAX;
pub const FRAME_TIMEOUT_MS: u64 = 3_000;
pub const WATCH_DEFAULT_MS: u64 = 5_000;
pub const WATCH_MAX_MS: u64 = 8_000;
pub const MAX_PAGE_EVENTS: u64 = engine_core::limits::PAGE_EVENTS_MAX;
pub const MAX_STEERING_OPERATIONS: u64 = engine_core::limits::STEERING_OPERATIONS_MAX;

/// Socket envelope for the multiplexed transport in Engine v2 §6.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WireRequest<C> {
    pub version: u64,
    pub id: Option<u64>,
    pub viewer: Option<String>,
    pub run: String,
    pub command: C,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum GatewayCommand {
    Initialize {
        client_version: String,
        capabilities: Vec<String>,
    },
    MacPanelHost { enabled: bool },
    Subscribe {
        after: u64,
        #[serde(default)]
        agent_ui: Option<crate::surface::agent_ui::Policy>,
    },
    #[serde(rename = "source.subscribe")]
    SourceSubscribe {
        after: u64,
        source: engine_core::view_state::SourceId,
        view_id: engine_core::view_state::ViewId,
    },
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub version: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub viewer: Option<String>,
    pub run: String,
    pub command: Command,
}

/// Identify one measured result in this run, never a path or caller-supplied scores.
#[derive(Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ResearchSample {
    pub seq: i64,
    pub job: String,
    pub stdout_sha256: String,
}

/// An input for the owner, and who wrote it.
#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct OwnerInput {
    #[serde(flatten)]
    pub submission: engine_core::input_queue::Submission,
    #[serde(default)]
    pub sender: crate::turn_settlement::steering::Author,
    /// An explicit owner action. Ordinary sends and saved goals never opt in.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub research_revision: Option<i64>,
    /// Optional for Run research only. Core resolves the exact IDs at admission.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub research_sample: Option<ResearchSample>,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Command {
    #[serde(rename = "job.launch.bind")]
    JobLaunchBind(crate::job_launch_custody::Bind),
    #[serde(rename = "job.launch.settle")]
    JobLaunchSettle(crate::job_launch_custody::Settle),
    #[serde(rename = "job.stop.refused")]
    JobStopRefused(crate::job_stop_refusal::StopRefused),
    #[serde(rename = "memory.record")]
    MemoryRecord(crate::memory_record::MemoryRecord),
    #[serde(rename = "plugin.access.revoked")]
    PluginAccessRevoked(crate::plugin_revocation::Revoked),
    #[serde(rename = "source.register")]
    SourceRegister(crate::surface::Registration),
    #[serde(rename = "glyph.register")]
    GlyphRegister(crate::glyph_bridge::register_op::Request), // lane:glyph2
    #[serde(rename = "glyph.view_intent.record")]
    GlyphViewIntentRecord(crate::glyph_bridge::view_intent_op::RecordRequest), // SYN-6551
    #[serde(rename = "glyph.view_intent.resolve")]
    GlyphViewIntentResolve(crate::glyph_bridge::view_intent_op::ResolveRequest), // SYN-6551
    #[serde(rename = "hillclimb.evidence.bind")]
    EvidenceBind(crate::agent_tools::evidence_bind_op::Request), // SYN-6492
    #[serde(rename = "memory.read.record")]
    MemoryReadRecord(crate::memory_read_op::Request), // SYN-6247
    #[serde(rename = "mcp.event.record")]
    McpEventRecord(crate::mcp_bridge::events::RecordRequest),
    SideAngel { request: Box<crate::side_angel::Request> },
    #[serde(rename = "source.fact")]
    SourceFact(crate::surface::SourceFact),
    #[serde(rename = "source.frame")]
    SourceFrame(crate::surface::FrameRequest),
    #[serde(rename = "source.health")]
    SourceHealth(crate::surface::HealthRequest),
    #[serde(rename = "source.viewer")]
    SourceViewer(crate::surface::ViewGrant),
    #[serde(rename = "source.events")]
    SourceEvents(crate::surface::SourceEvents),
    #[serde(rename = "source.snapshot")]
    SourceSnapshot(crate::surface::SourceLookup),
    Portal(crate::surface::portal::Request),
    UiManage(engine_core::view_state::Manage),
    AgentUiOwner(crate::surface::agent_ui::OwnerAction),
    RexOpenView {
        effect_id: String,
        source_id: engine_core::view_state::SourceId,
        view_id: engine_core::view_state::ViewId,
        session_id: String,
        parent_block_id: String,
        expected_label: String,
        #[serde(default)]
        revision: Option<u64>,
        #[serde(default)]
        trial: Option<String>,
    },
    RexLookupView {
        effect_id: String,
    },
    RexCloseView {
        effect_id: String,
    },
    Revise {
        edit: crate::documents::Revision,
    },
    /// The F2 side pane's playbook read (lane:playbook2).
    Playbook {
        agent: String,
    },
    Documents {
        scope: String,
        id: Option<String>,
        revision: Option<u32>,
        #[serde(default)]
        after: String,
    },
    ResolveProviderApproval {
        id: String,
        request: u64,
        decision: crate::provider_approval::Decision,
    },
    TurnLive {
        id: String,
        after: u64,
    },
    Cancel {
        id: String,
    },
    Steer {
        id: String,
        operation: String,
        message: String,
        #[serde(default)]
        sender: crate::turn_settlement::steering::Author,
    },
    SubmitInput(OwnerInput),
    GetInput {
        id: String,
    },
    GetInputResult {
        id: String,
    },
    WithdrawInput {
        id: String,
    },
    /// Give a waiting message to its agent now.
    GiveInput {
        id: String,
    },
    PutInputBlob {
        text: String,
    },
    Deny {
        effect: String,
        digest: String,
    },
    /// Later: the owner's third answer to a pack offer (`effect_delivery::defer`).
    Defer {
        effect: String,
        digest: String,
    },
    #[serde(rename = "monitor.control")]
    MonitorControl(crate::monitor_control::Control),
    #[serde(rename = "monitor.control_status")]
    MonitorControlStatus { subscription_id: String },
    #[serde(rename = "monitor.control_identity")]
    MonitorControlIdentity { monitor_id: String },
    #[serde(rename = "automation.list")]
    #[serde(deserialize_with = "empty_command")]
    AutomationList,
    #[serde(rename = "automation.control")]
    AutomationControl(crate::automations::Control),
    #[serde(rename = "automation.link")]
    AutomationLink(crate::automations::Link),
    /// Fire a scheduled wake immediately without adding a user-visible owner message.
    #[serde(rename = "wake.fire_now")]
    WakeFireNow {
        #[serde(default)]
        role: Option<String>,
        #[serde(default)]
        key: Option<String>,
    },
    BuildWakeAuthority {
        turn: String,
        revision: String,
    },
    OwnerView {
        checkpoint_id: Option<String>,
    },
    /// Pending effects plus a bounded page of approve/deny decisions for `run`.
    #[serde(rename = "approvals.list")]
    ApprovalsList {
        #[serde(default)]
        after: Option<u64>,
        limit: u64,
    },
    /// What the reviewer of waiting actions let run in the person's last window, and what waits, in every session.
    #[serde(rename = "auto_approve.report")]
    #[serde(deserialize_with = "empty_command")]
    AutoApproveReport,
    /// Whether each panel Core shows is live, finished, stale or unavailable.
    #[serde(rename = "panels.standing")]
    #[serde(deserialize_with = "empty_command")]
    PanelsStanding,
    /// The live views that stand in the conversation, each with its data.
    #[serde(rename = "inline.views")]
    #[serde(deserialize_with = "empty_command")]
    InlineViews,
    /// What the connected tools of the run answered, for the cards in the conversation.
    #[serde(rename = "mcp.results")]
    McpResults { before: Option<String>, limit: Option<usize> },
    /// The owner asks for another tool of the same server on the card of a result.
    #[serde(rename = "mcp.follow")]
    McpFollow(crate::mcp_bridge::follow::Follow),
    Snapshot {
        at: Option<u64>,
        before: Option<u64>,
    },
    #[serde(rename = "hillclimb.results")]
    HillclimbResults { producer_run: Option<String> },
    #[serde(rename = "nodes.active")]
    #[serde(deserialize_with = "empty_command")]
    ActiveNodes,
    #[serde(deserialize_with = "empty_command")]
    Resume,
    Acknowledge {
        notice: i64,
    },
    Events {
        after: u64,
        limit: Option<u64>,
    },
    /// Current owner goal and Core checklist. These operations never enqueue work.
    #[serde(deserialize_with = "empty_command")]
    Plan,
    SetGoal { goal: String, expected_revision: i64 },
    Checkpoint {
        id: String,
        through: i64,
        summary: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        apply_effort: Option<crate::settings_boundary::CompactTarget>,
    },
    Composition {
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        requires: Vec<crate::composition::Requirement>,
    },
    #[serde(rename = "workflow.replay")]
    ReplayWorkflow { machine: crate::composition::Machine, revision: String, event: i64 },
    #[serde(rename = "workflow.bind")]
    BindWorkflow { workspace: String, machine: crate::composition::Machine, revision: String, active: bool },
    #[serde(rename = "workflow.preview_trigger")]
    PreviewTrigger {
        machine: crate::composition::Machine,
        event: i64,
    },
    #[serde(rename = "hillclimb.campaign.revise")]
    HillclimbCampaign(crate::hillclimb::Campaign),
    #[serde(rename = "hillclimb.candidate.freeze")]
    HillclimbCandidate(crate::hillclimb::Candidate),
    #[serde(rename = "hillclimb.grade.record")]
    HillclimbGrade(crate::hillclimb::Grade),
    #[serde(rename = "core.intent.submit")]
    CoreIntent(crate::hillclimb::WakeIntent),
    #[serde(rename = "review.decision.open")]
    ReviewDecisionOpen(crate::handoff_decision::DecisionBinding),
    Watch {
        after: u64,
        limit: Option<u64>,
        wait_ms: Option<u64>,
    },
    Viewer {
        id: String,
        digest: String,
        #[serde(default)]
        revoke: bool,
    },
    End {
        id: String,
        cancel: bool,
    },
    Preview {
        effect: String,
    },
    CommandLog {
        job: String,
        stream: Option<crate::command_result::Stream>,
        offset: u64,
    },
    EditRequest {
        id: String,
        name: String,
        instruction: String,
        create: bool,
        expected: Option<String>,
        cause: Option<i64>,
    },
    ResumeProvider {
        provider: String,
    },
    Spawn {
        id: String,
        parent: String,
        kind: crate::topology::NodeKind,
        goal: String,
    },
    Close {
        id: String,
        cancel: bool,
        result: String,
    },
    Assess {
        id: String,
        constraint: i64,
        pair: crate::research::Pair,
    },
    Configure {
        #[serde(deserialize_with = "crate::role_migration::deserialize_profile")]
        profile: crate::profiles::Profile,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        expected_revision: Option<String>,
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        initial_side_models: Vec<crate::models::SideModelBinding>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        initial_core_model: Option<crate::models::InitialCoreModel>,
    },
    SetModel {
        #[serde(default)]
        bind_provider: bool,
        role: String,
        provider: crate::models::Provider,
        model: Option<String>,
        effort: Option<String>,
        #[serde(default)]
        mode: crate::model_catalog::ExecutionMode,
    },
    SetSettingsApply {
        role: String,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        compact: Option<crate::settings_boundary::CompactTarget>,
    },
    SetServiceTier {
        role: String,
        provider: crate::models::Provider,
        model: String,
        tier: String,
    },
    #[serde(rename = "model/list")]
    ModelList(crate::model_catalog::ModelListRequest),
    #[serde(rename = "model/inspect")]
    ModelInspect(crate::model_catalog::ModelInspectRequest),
    #[serde(rename = "model/select")]
    ModelSelect(crate::model_catalog::ModelSelectRequest),
    Turn {
        id: String,
        role: String,
        cause: i64,
    },
    ReadBlob {
        sha256: String,
        offset: u64,
        limit: u32,
    },
    #[serde(deserialize_with = "empty_command")]
    Describe,
    #[serde(deserialize_with = "empty_command")]
    Start,
    /// Go on from this run's settled conversation with Core in the new run `into`. This run is unchanged.
    Fork {
        into: String,
    },
    /// Owner only. Completed Core exchanges without tools, leases, pending input or side agents.
    #[serde(deserialize_with = "empty_command")]
    ProjectHistory,
    /// Install an uploaded transcript in an otherwise empty new run.
    ProjectContinue {
        sha256: String,
        pages: Vec<String>,
    },
    Trace {
        after: u64,
    },
    Read {
        name: String,
    },
    Propose {
        cause: Option<i64>,
        #[serde(default)]
        action: Action,
        before: Option<String>,
        effect: String,
        name: String,
        content: String,
    },
    Approve {
        effect: String,
        digest: String,
        /// Also approve later cards from this tool until the standing approval expires
        /// (SUB-583), or every later card for the rest of this process (SYN-6659, beta).
        #[serde(default)]
        scope: crate::approval_grants::ApprovalScope,
    },
    /// End one approval grant by its `approval.grant.set` sequence, or every grant for the run
    /// when `grant` is absent.
    ClearGrants {
        #[serde(default)]
        grant: Option<u64>,
    },
    /// The person gives this run one more folder to write in.
    FolderAdd {
        path: String,
    },
    /// The person takes it back.
    #[serde(deserialize_with = "empty_command")]
    FolderRemove,
    /// The folder of this run, checked now; null when there is none.
    #[serde(deserialize_with = "empty_command")]
    ExtraFolder,
    /// What a box for this session would get. The person reads it before [`Command::BoxStart`].
    BoxPlan {
        #[serde(default)]
        folder: Option<String>,
        #[serde(default)]
        image: Option<String>,
        /// In place of a folder: the digest of a package that the person approved file by file, or the start of it (`agent_box::approved`).
        #[serde(default)]
        approved: Option<String>,
    },
    /// The person starts a box for this session (`crate::agent_box::session`).
    BoxStart {
        #[serde(default)]
        folder: Option<String>,
        #[serde(default)]
        image: Option<String>,
        /// In place of a folder: the digest of a package that the person approved file by file, or the start of it (`agent_box::approved`).
        #[serde(default)]
        approved: Option<String>,
    },
    /// What the box changed, against the folder as it is now.
    #[serde(deserialize_with = "empty_command")]
    BoxChanges,
    /// Both sides of one of those changes.
    BoxChange {
        path: String,
    },
    /// What the package's own check command says of those changes (`agent_box::copy_back::check`).
    BoxCheck {
        shown: String,
    },
    /// The person copies those changes to the folder, exactly as `box_changes` showed them.
    BoxCopyBack {
        shown: String,
    },
    /// The person's step with another company's agent in a box of its own.
    BoxAgent(crate::agent_box::agent_run::AgentStep),
    Execute {
        effect: String,
    },
    Record {
        id: String,
        kind: Fact,
        cause: i64,
        summary: String,
    },
}

#[derive(Debug, Deserialize, Serialize)]
pub enum Fact {
    #[serde(rename = "research.attention")]
    Attention,
    #[serde(rename = "artifacts.publication")]
    Artifact,
    /// An org share of a published revision was granted (SYN-6284).
    #[serde(rename = "artifacts.share")]
    ArtifactShare,
    /// An org share of a published revision was revoked (SYN-6284).
    #[serde(rename = "artifacts.revoke")]
    ArtifactRevoke,
    #[serde(rename = "index.observation")]
    Index,
    #[serde(rename = "swarms.request")]
    SwarmRequest,
    #[serde(rename = "swarms.result")]
    SwarmResult,
    #[serde(rename = "pressure.correction")]
    Correction,
    #[serde(rename = "tanha.constraint")]
    Constraint,
    #[serde(rename = "experiment.observation")]
    Observation,
    #[serde(rename = "side.recommendation")]
    Recommendation,
    #[serde(rename = "core.decision")]
    Decision,
}

/// Serde ignores leftover fields for an internally tagged unit variant. Deserialize its
/// payload as an empty struct, preserving unit constructors and the existing wire shape.
fn empty_command<'de, D: serde::Deserializer<'de>>(input: D) -> Result<(), D::Error> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Empty {}
    Empty::deserialize(input).map(|_| ())
}

#[cfg(test)]
#[test]
fn unit_commands_take_only_the_wire_tag() {
    for op in [
        "automation.list",
        "auto_approve.report",
        "panels.standing",
        "inline.views",
        "nodes.active",
        "resume",
        "plan",
        "describe",
        "start",
        "project_history",
        "folder_remove",
        "extra_folder",
        "box_changes",
    ] {
        let frame = format!(r#"{{"op":"{op}"}}"#);
        let command = serde_json::from_str::<Command>(&frame).unwrap_or_else(|error| panic!("{op}: {error}"));
        assert_eq!(serde_json::to_string(&command).as_deref().ok(), Some(frame.as_str()));
        let extra = format!(r#"{{"op":"{op}","unknown":true}}"#);
        assert!(serde_json::from_str::<Command>(&extra).is_err(), "{op}");
    }
}
