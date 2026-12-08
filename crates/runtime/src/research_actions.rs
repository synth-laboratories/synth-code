//! Temper research actions use the same digest-bound owner approval as file edits.

use std::{
    collections::BTreeMap,
    fs::File,
    io::{ErrorKind, Read},
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::{EffectPhase, OperationId};
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{
    json,
    value::{RawValue, to_raw_value},
};
use sha2::{Digest, Sha256};

use crate::{
    approval_summary::{self, ApprovalSummary},
    child_deadline::{Output, read_output},
    effect_delivery::{ProposalOrigin, file_authority::ApplyFailure},
    effect_refusal::EffectRefusal,
    files::Action,
    journal::ProposalInput,
    pack_activation::{self, PackEligibility},
    tool_registry::{
        FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id,
        refused, refused_with,
    },
    turn_steps::StepKey,
};

const LAUNCH: &str = "hillclimb_launch";
const MOUNT: &str = "glyph_mount";
const EVALUATE: &str = "workspace_evaluate";
const ENABLE_PACK: &str = "enable_pack";
const VIEW_SPEC: &str = "synth-code-view.toml";
const RECEIPT_BYTES_MAX: usize = engine_core::limits::RESEARCH_RECEIPT_BYTES_MAX;
const RESEARCH_DELIVER_TIMEOUT: Duration = Duration::from_secs(50);
const ENABLE_PACK_DELIVER_TIMEOUT: Duration = Duration::from_secs(120);

const EVALUATE_SCHEMA: &str = r#"{"type":"object","properties":{"evaluator_sha256":{"type":"string"},"policy_sha256":{"type":"string"},"task_sha256":{"type":"string"}},"required":["evaluator_sha256","policy_sha256","task_sha256"],"additionalProperties":false}"#;

const LAUNCH_SCHEMA: &str = r#"{"type":"object","properties":{"algorithm":{"enum":["gepa"]},"request":{"type":"string"},"request_sha256":{"type":"string"},"cost_usd_max":{"type":"string"}},"required":["algorithm","request","request_sha256","cost_usd_max"],"additionalProperties":false}"#;
const MOUNT_SCHEMA: &str = r#"{"type":"object","properties":{"request_sha256":{"type":"string"},"view_spec_sha256":{"type":"string"}},"required":["request_sha256","view_spec_sha256"],"additionalProperties":false}"#;
const ENABLE_PACK_SCHEMA: &str = r#"{"type":"object","properties":{"pack":{"type":"string"}},"required":["pack"],"additionalProperties":false}"#;

#[derive(Serialize)]
pub(crate) struct Capability {
    actor: &'static str,
    approval: &'static str,
}

pub(crate) type Capabilities = BTreeMap<&'static str, Capability>;

pub(crate) fn capabilities() -> Capabilities {
    [
        Action::HillclimbLaunch,
        Action::GlyphMount,
        Action::WorkspaceEvaluate,
        Action::EnablePack,
    ]
    .into_iter()
    .map(|action| {
        let (pack, verb, approval) = identity(&action);
        let name = match (pack, verb) {
            ("hillclimb", "launch") => "hillclimb.launch",
            ("glyph", "mount") => "glyph.mount",
            ("workspace", "evaluate") => "workspace.evaluate",
            _ => "pack.enable",
        };
        (
            name,
            Capability {
                actor: "core",
                approval,
            },
        )
    })
    .collect()
}

fn identity(action: &Action) -> (&'static str, &'static str, &'static str) {
    match action {
        Action::HillclimbLaunch => ("hillclimb", "launch", "paid_spend"),
        Action::GlyphMount => ("glyph", "mount", "native_approval"),
        Action::WorkspaceEvaluate => ("workspace", "evaluate", "native_approval"),
        Action::EnablePack => ("pack", "enable", "native_approval"),
        _ => unreachable!("only research actions have a pack approval"),
    }
}

pub(crate) fn is_core(tx: &Transaction, key: &StepKey<'_>) -> Result<bool> {
    Ok(tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM turns WHERE run=? AND id=? AND role='core')",
        params![key.run, key.turn],
        |row| row.get(0),
    )?)
}

pub(crate) fn for_tool(name: &str) -> Option<Action> {
    match name {
        LAUNCH => Some(Action::HillclimbLaunch),
        MOUNT => Some(Action::GlyphMount),
        EVALUATE => Some(Action::WorkspaceEvaluate),
        ENABLE_PACK => Some(Action::EnablePack),
        _ => None,
    }
}

const EMPTY_SCHEMA: &str =
    r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#;

pub(crate) fn skill(tool: &str) -> Option<(&'static str, &'static str)> {
    match tool {
        "glyph_views_skill" => Some((
            "glyph-views",
            include_str!("../../../python/src/synth_code_plugins/glyph/skills/glyph-views/SKILL.md"),
        )),
        "glyph_sources_skill" => Some((
            "glyph-sources",
            include_str!("../../../python/src/synth_code_plugins/glyph/skills/glyph-sources/SKILL.md"),
        )),
        _ => None,
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct SkillArgs {}

pub(crate) fn definitions() -> Result<Vec<FunctionTool>> {
    [
        ("glyph_views_skill", "Read the shipped Glyph view authoring skill before creating the view spec.", EMPTY_SCHEMA),
        ("glyph_sources_skill", "Read the shipped Glyph source skill before mounting a research panel.", EMPTY_SCHEMA),
        (ENABLE_PACK, "Request owner approval to enable a bundled pack and materialize its isolated backend environment (e.g. glyph, hillclimb, harbor, containers, pressure, tanha). Safe to call before glyph_mount or hillclimb_launch: completes immediately with already_enabled: true if already enabled and ready.", ENABLE_PACK_SCHEMA),
        (LAUNCH, "Request owner approval to launch the prepared GEPA Hillclimb request. Call enable_pack for hillclimb if not yet enabled, and first mount Glyph for the same request SHA-256. Pass request as `craftax-<first 16 lowercase hex chars of request_sha256>.toml`, the full 64-hex request_sha256, and maximum USD cap. For staging Craftax runs, set `shoal = \"staging\"` inside `[affordances.target.tasks.native_craftax]` (never top-level). Right after launch succeeds, unless monitor_list already shows monitors for the mounted `craftax-...` source (e.g. from Advisor), call monitor_create for `finished` and `failed` (`source: {\"type\":\"hillclimb\",\"run\":\"<source>\"}`, `every: {\"type\":\"on_commit\"}`, `expires: {\"type\":\"after_fire\"}`, `retention: \"run_scoped\"`) so you wake on settlement.", LAUNCH_SCHEMA),
        (EVALUATE, "Request owner approval to evaluate the current policy on the training split in an offline workspace sandbox. Read evaluate.py, policy.py and task.json and pass their SHA-256 values.", EVALUATE_SCHEMA),
        (MOUNT, "Before Hillclimb launch, request owner approval to mount Glyph for the staged request SHA-256 (any top-level workspace .toml matching request_sha256 is auto-staged; for staging Craftax runs set `shoal = \"staging\"` inside `[affordances.target.tasks.native_craftax]`). Call enable_pack for glyph (and hillclimb) if not yet enabled. First create synth-code-view.toml and read it back for its exact SHA-256. The panel waits for the approved launch.", MOUNT_SCHEMA),
    ].into_iter().map(|(name, description, schema)| Ok(FunctionTool {
        kind: "function", name, description, parameters: serde_json::from_str(schema)?, strict: true,
    })).collect()
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct EnablePackArgs {
    pack: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct LaunchArgs {
    algorithm: String,
    request: String,
    request_sha256: String,
    cost_usd_max: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct MountArgs {
    request_sha256: String,
    view_spec_sha256: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct EvaluateArgs {
    evaluator_sha256: String,
    policy_sha256: String,
    task_sha256: String,
}

fn hex_digest(input: &str, len: usize) -> bool {
    input.len() == len
        && input
            .bytes()
            .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

fn positive_usd(input: &str) -> bool {
    let (whole, fraction) = input
        .split_once('.')
        .map_or((input, None), |(whole, fraction)| (whole, Some(fraction)));
    let digits = |part: &str, max| {
        !part.is_empty() && part.len() <= max && part.bytes().all(|b| b.is_ascii_digit())
    };
    digits(whole, 9)
        && fraction.is_none_or(|part| digits(part, 6))
        && input.bytes().any(|byte| (b'1'..=b'9').contains(&byte))
}

/// The arguments the approval pins plus the typed summary the card shows first. Launch and
/// mount carry none: their exact approved body is compared at dispatch
/// (`plugin_commands.py` `exact_research_intent`), and the card derives their line instead.
type Validated = (Box<RawValue>, Option<ApprovalSummary>);

fn validated_arguments(action: &Action, raw: &str) -> Result<Option<Validated>> {
    match action {
        Action::HillclimbLaunch => {
            let Ok(args) = serde_json::from_str::<LaunchArgs>(raw) else {
                return Ok(None);
            };
            if args.algorithm != "gepa"
                || !hex_digest(&args.request_sha256, 64)
                || args.request != format!("craftax-{}.toml", &args.request_sha256[..16])
                || !positive_usd(&args.cost_usd_max)
            {
                return Ok(None);
            }
            Ok(Some((to_raw_value(&args)?, None)))
        }
        Action::GlyphMount => {
            let Ok(args) = serde_json::from_str::<MountArgs>(raw) else {
                return Ok(None);
            };
            if !hex_digest(&args.request_sha256, 64)
                || !hex_digest(&args.view_spec_sha256, 64)
                || crate::files::read(VIEW_SPEC)?.sha256 != args.view_spec_sha256
            {
                return Ok(None);
            }
            Ok(Some((to_raw_value(&args)?, None)))
        }
        Action::WorkspaceEvaluate => {
            let Ok(args) = serde_json::from_str::<EvaluateArgs>(raw) else {
                return Ok(None);
            };
            let mut task = String::new();
            for (path, digest) in [
                (approval_summary::EVALUATOR, &args.evaluator_sha256),
                (approval_summary::POLICY, &args.policy_sha256),
                (approval_summary::TASK, &args.task_sha256),
            ] {
                let file = crate::files::read(path)?;
                if !hex_digest(digest, 64) || file.sha256 != *digest {
                    return Ok(None);
                }
                if path == approval_summary::TASK {
                    task = file.content;
                }
            }
            // Seeds are counted from the same bytes whose digest the approval pins.
            Ok(Some((to_raw_value(&args)?, Some(approval_summary::evaluate(&task)))))
        }
        _ => anyhow::bail!("invalid_research_action"),
    }
}

pub(crate) fn state_directory(db: &Connection) -> Result<PathBuf> {
    let database = Path::new(db.path().context("research_effect_missing_database")?);
    Ok(database
        .parent()
        .context("research_effect_missing_state")?
        .to_path_buf())
}

fn scope_digest(workspace: &str, state: &Path, run: &str, pack: &str) -> Result<String> {
    use std::fmt::Write;
    // Match the pack host's compact JSON with Python's ensure_ascii encoding.
    let json = serde_json::to_string(&(workspace, state, run, pack))?;
    let mut encoded = String::with_capacity(json.len());
    for unit in json.encode_utf16() {
        if unit < 0x7f {
            encoded.push(char::from(unit as u8));
        } else {
            write!(&mut encoded, "\\u{unit:04x}")?;
        }
    }
    Ok(format!("{:x}", Sha256::digest(encoded)))
}

#[derive(Deserialize)]
struct LaunchBinding {
    arguments: LaunchArgs,
}

fn conflicting_launch(
    db: &Connection,
    run: &str,
    effect: &str,
    request_sha256: &str,
    proposed: bool,
) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM effects e JOIN file_actions f USING(run,id)
         WHERE e.run=?1 AND e.id<>?2 AND f.action=?3
         AND CASE WHEN json_valid(e.body) THEN json_extract(e.body, '$.arguments.request_sha256') END=?4
         AND (e.phase IN (?6,?7,?8,?9)
              OR (?5 AND e.phase IN (?10,?11))))",
        params![
            run,
            effect,
            serde_json::to_string(&Action::HillclimbLaunch)?,
            request_sha256,
            proposed,
            EffectPhase::Claimed.as_str(),
            EffectPhase::Dispatching.as_str(),
            EffectPhase::InDoubt.as_str(),
            EffectPhase::Succeeded.as_str(),
            EffectPhase::Proposed.as_str(),
            EffectPhase::Approved.as_str()
        ],
        |row| row.get(0),
    )?)
}

pub(crate) fn require_unique_launch(
    db: &Connection,
    run: &str,
    effect: &str,
    body: &str,
) -> Result<()> {
    let binding: LaunchBinding = serde_json::from_str(body)?;
    ensure!(
        !conflicting_launch(db, run, effect, &binding.arguments.request_sha256, false)?,
        crate::domain_refusal::DomainRefusalCode::IdentityConflict
            .required(Some(run), "unique_paid_launch_required")
    );
    Ok(())
}

fn propose_enable_pack(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<EnablePackArgs>(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    match pack_activation::eligibility(step.run, &args.pack) {
        PackEligibility::Admitted => (),
        PackEligibility::Unknown => {
            let supported = pack_activation::offered_packs().join(", ");
            return Ok(refused_with(
                ToolRefusalCode::PackUnknown,
                EffectRefusal {
                    code: "plugin_not_bundled".to_owned(),
                    stage: "enable".to_owned(),
                    cause: format!("unknown pack '{}'; supported packs: {supported}", args.pack),
                },
            ));
        }
        PackEligibility::EditionUnavailable => {
            return Ok(refused_with(
                ToolRefusalCode::PackUnavailable,
                EffectRefusal {
                    code: "edition_unavailable".to_owned(),
                    stage: "enable".to_owned(),
                    cause: format!("pack '{}' is not available in this edition", args.pack),
                },
            ));
        }
    }
    if pack_activation::is_ready(tx, step.run, &args.pack)? {
        return complete(&json!({
            "pack": args.pack,
            "enabled": true,
            "already_enabled": true,
        }));
    }
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| {
        row.get(0)
    })?;
    let scope = scope_digest(&workspace, &state_directory(tx)?, step.run, &args.pack)?;
    let id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("pack-setting-{}", &id[..32]);
    let name = format!("synth-plugin-{}.json", args.pack);
    let summary = ApprovalSummary::EnablePack {
        pack: args.pack.clone(),
    };
    let body = json!({
        "pack": args.pack,
        "verb": "enable",
        "approval": "native_approval",
        "scope": scope,
        "arguments": { "pack": args.pack },
        "summary": approval_summary::to_value(&summary)?,
    });
    let content = serde_json::to_string_pretty(&body)?;
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn {
                id: step.turn,
                actor: step.actor,
            },
            action: Action::EnablePack,
            before: None,
            effect,
            name,
            content,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval {
        effect_id: receipt.effect,
        digest: receipt.digest,
    })
}

pub(crate) fn pack_disabled_refusal(pack: &str, stage: &str) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::PackNotEnabled,
        EffectRefusal {
            code: "plugin_disabled".to_owned(),
            stage: stage.to_owned(),
            cause: format!(
                r#"pack '{pack}' is not enabled; call enable_pack({{"pack":"{pack}"}}) first"#
            ),
        },
    )
}

pub(crate) fn propose(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    action: Action,
) -> Result<ToolDispatch> {
    if action == Action::EnablePack {
        return propose_enable_pack(tx, step, call);
    }
    let Some((arguments, summary)) = validated_arguments(&action, call.arguments)? else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let (pack, verb, approval) = identity(&action);
    if matches!(action, Action::GlyphMount | Action::HillclimbLaunch)
        && !pack_activation::is_ready(tx, step.run, pack)?
    {
        return Ok(pack_disabled_refusal(pack, verb));
    }
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| {
        row.get(0)
    })?;
    let scope = scope_digest(&workspace, &state_directory(tx)?, step.run, pack)?;
    let id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("pack-call-{}", &id[..32]);
    if action == Action::HillclimbLaunch {
        let launch: LaunchArgs = serde_json::from_str(arguments.get())?;
        if conflicting_launch(tx, step.run, &effect, &launch.request_sha256, true)? {
            return Ok(refused(ToolRefusalCode::ResearchLaunchAlreadyExists));
        }
    }
    let name = format!("{pack}-{verb}-{}.json", &id[..32]);
    let mut body =
        json!({"pack":pack, "verb":verb, "approval":approval, "scope":scope, "arguments":arguments});
    if let Some(summary) = summary {
        body["summary"] = approval_summary::to_value(&summary)?;
    }
    let content = serde_json::to_string_pretty(&body)?;
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn {
                id: step.turn,
                actor: step.actor,
            },
            action,
            before: None,
            effect,
            name,
            content,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval {
        effect_id: receipt.effect,
        digest: receipt.digest,
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Mounted {
    run_id: String,
    source: String,
    view: String,
    layout_revision: u64,
    mounted_ms: u64,
    request_sha256: String,
    view_spec_sha256: String,
    /// Absent from a mount result an older daemon retained, before mounts named it.
    #[serde(default)]
    glyph_path: Option<PathBuf>,
}

/// Which Glyph path a mount follows (named absence for a pre-`glyph_path` mount result).
#[derive(Debug, PartialEq, Eq)]
enum MountedGlyph {
    /// The output named the dispatched effect's Glyph root, and it is followed.
    Reported(PathBuf),
    /// The output named no path; the dispatched effect's Glyph root exists and is followed.
    UnreportedFollowed(PathBuf),
    /// The output named no path and the dispatched effect wrote no Glyph root: nothing to follow.
    UnreportedAbsent,
}

impl MountedGlyph {
    /// Resolve the output's path against the dispatch-derived root; a named path must agree.
    fn resolve(reported: Option<&Path>, derived: PathBuf) -> Result<Self> {
        match reported {
            Some(reported) => {
                ensure!(same_file(reported, &derived), "glyph_mount_path_invalid");
                Ok(Self::Reported(derived))
            }
            None if derived.exists() => Ok(Self::UnreportedFollowed(derived)),
            None => Ok(Self::UnreportedAbsent),
        }
    }

    fn followed(&self) -> Option<&Path> {
        match self {
            Self::Reported(path) | Self::UnreportedFollowed(path) => Some(path),
            Self::UnreportedAbsent => None,
        }
    }
}

/// The producer's Glyph directory a mount dispatched as `operation` writes: the retained
/// effect root the journaled dispatch fact names, never a path the output chose.
pub(crate) fn mounted_glyph_path(state: &Path, operation: &OperationId) -> Result<PathBuf> {
    ensure!(hex_digest(&operation.0, 64), "invalid_research_operation");
    Ok(state.join("research-effects").join(&operation.0).join("glyph"))
}

/// Journal `view.mounted` and register the producer's Glyph path with the bridge, so the
/// ticker follows the mounted source as `glyph.event` facts.
pub(crate) fn record_mount(
    tx: &Transaction,
    run: &str,
    effect: &str,
    cause: i64,
    operation: &OperationId,
    output: &RawValue,
) -> Result<()> {
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

    let mounted: Mounted = serde_json::from_str(output.get())?;
    ensure!(mounted.view == "glyph-job", "glyph_mount_view_invalid");
    ensure!(
        mounted.run_id.len() == 36
            && mounted.run_id.as_bytes().get(14) == Some(&b'7')
            && mounted.run_id.split('-').map(str::len).eq([8, 4, 4, 4, 12])
            && mounted
                .run_id
                .split('-')
                .all(|part| hex_digest(part, part.len())),
        "glyph_mount_run_invalid"
    );
    ensure!(
        hex_digest(&mounted.request_sha256, 64),
        "glyph_mount_request_invalid"
    );
    ensure!(
        hex_digest(&mounted.view_spec_sha256, 64),
        "glyph_mount_spec_invalid"
    );
    let glyph = MountedGlyph::resolve(
        mounted.glyph_path.as_deref(),
        mounted_glyph_path(&state_directory(tx)?, operation)?,
    )?;
    let glyph_path = match glyph.followed() {
        Some(path) => {
            crate::glyph_bridge::register_op::follow_mounted(tx, run, &mounted.source, path)?;
            Some(path.to_str().context("glyph_mount_path_not_utf8")?)
        }
        None => None,
    };
    crate::journal::append_explicit(
        tx,
        run,
        "view.mounted",
        cause,
        json!({
            "plugin": "glyph", "effect": effect, "producer_run": mounted.run_id,
            "source": mounted.source, "view": mounted.view, "layout_revision": mounted.layout_revision,
            "mounted_ms": mounted.mounted_ms, "request_sha256": mounted.request_sha256,
            "spec_sha256": mounted.view_spec_sha256, "glyph_path": glyph_path,
        }),
        FactMetadata {
            actor: ActorRef::Agent("core"),
            cause: CauseRef::Effect(effect),
            subject: SubjectId::Effect(effect),
            turn: None,
            kind_version: 1,
        },
    )?;
    Ok(())
}

/// Both paths name one existing file system entry (the state root may be reached by a symlink).
fn same_file(left: &Path, right: &Path) -> bool {
    matches!((left.canonicalize(), right.canonicalize()), (Ok(a), Ok(b)) if a == b)
}

pub(crate) fn retained_output(
    state: &Path,
    operation: &OperationId,
) -> Result<Option<Box<RawValue>>> {
    ensure!(hex_digest(&operation.0, 64), "invalid_research_operation");
    let path = state
        .join("research-effects")
        .join(&operation.0)
        .join("result.json");
    let file = match File::open(path) {
        Ok(file) => file,
        Err(error) if error.kind() == ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error).context("open_research_effect_receipt"),
    };
    let mut bytes = Vec::new();
    file.take(RECEIPT_BYTES_MAX as u64 + 1)
        .read_to_end(&mut bytes)?;
    ensure!(
        bytes.len() <= RECEIPT_BYTES_MAX,
        "research_effect_receipt_oversize"
    );
    Ok(Some(
        serde_json::from_slice(&bytes).context("decode_research_effect_receipt")?,
    ))
}

pub(crate) fn deliver(
    state: &Path,
    run: &str,
    effect: &str,
    operation: &OperationId,
    action: &Action,
) -> Result<Box<RawValue>, ApplyFailure> {
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON")
        .context("research_effect_adapter_missing")
        .map_err(ApplyFailure::Refused)?;
    let mut child = Command::new(python)
        .args(["-I", "-m", "synth_code.research_actions", "deliver"])
        .arg(state)
        .args([run, effect, &operation.0])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .context("start_research_effect_adapter")
        .map_err(ApplyFailure::Refused)?;
    let timeout = if *action == Action::EnablePack {
        ENABLE_PACK_DELIVER_TIMEOUT
    } else {
        RESEARCH_DELIVER_TIMEOUT
    };
    let output = (|| -> Result<_> {
        let deadline = Instant::now() + timeout;
        ensure!(
            matches!(
                crate::child_deadline::wait_exit(&child, deadline)?,
                crate::child_deadline::Exit::Exited
            ),
            "research_effect_adapter_timeout"
        );
        let stdout = child
            .stdout
            .take()
            .context("research_effect_adapter_stdout")?;
        let Output::Complete(output) = read_output(stdout, 4096, deadline)? else {
            anyhow::bail!("research_effect_adapter_reply_unavailable");
        };
        Ok((child.wait()?, output))
    })();
    let (exit, output) = match output {
        Ok(reply) => reply,
        Err(error) => {
            if let Err(cleanup) = child.kill().and_then(|()| child.wait()) {
                return Err(ApplyFailure::InDoubt(
                    error.context(format!("research_adapter_cleanup: {cleanup}")),
                ));
            }
            return Err(ApplyFailure::InDoubt(error));
        }
    };
    if let Some(output) = retained_output(state, operation).map_err(ApplyFailure::InDoubt)? {
        return Ok(output);
    }
    let detail = String::from_utf8_lossy(&output).trim().to_owned();
    if exit.code() == Some(2) {
        let refusal = crate::effect_refusal::EffectRefusal::from_adapter(&detail);
        return Err(ApplyFailure::Refused(anyhow::Error::new(
            crate::effect_refusal::ResearchRefused { refusal, detail },
        )));
    }
    Err(ApplyFailure::InDoubt(anyhow::anyhow!(
        "research_effect_receipt_missing: {exit} {detail}"
    )))
}

#[cfg(test)]
#[path = "research_actions_tests.rs"]
mod enable_pack_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paid_launch_admission_fences_duplicate_requests() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE effects(run TEXT, id TEXT, body TEXT, phase TEXT);
             CREATE TABLE file_actions(run TEXT, id TEXT, action TEXT);",
        )?;
        let body = r#"{"arguments":{"algorithm":"gepa","request":"craftax-aaaaaaaaaaaaaaaa.toml","request_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","cost_usd_max":"0.05"}}"#;
        let digest = "a".repeat(64);
        db.execute(
            "INSERT INTO effects VALUES('run','effect-1',?1,'proposed')",
            [body],
        )?;
        db.execute(
            "INSERT INTO file_actions VALUES('run','effect-1',?1)",
            [serde_json::to_string(&Action::HillclimbLaunch)?],
        )?;
        assert!(!conflicting_launch(&db, "run", "effect-1", &digest, true)?);
        assert!(conflicting_launch(&db, "run", "effect-2", &digest, true)?);
        assert!(require_unique_launch(&db, "run", "effect-2", body).is_ok());
        for phase in ["claimed", "dispatching", "in_doubt", "succeeded"] {
            db.execute("UPDATE effects SET phase=?1", [phase])?;
            assert!(
                require_unique_launch(&db, "run", "effect-2", body).is_err(),
                "{phase}"
            );
            assert!(require_unique_launch(&db, "other-run", "effect-2", body).is_ok());
        }
        db.execute("UPDATE effects SET phase='refused'", [])?;
        assert!(!conflicting_launch(&db, "run", "effect-2", &digest, true)?);
        assert!(require_unique_launch(&db, "run", "effect-2", body).is_ok());
        Ok(())
    }

    /// A file effect's body is the file text (TOML, not JSON). The launch fence must skip it
    /// instead of failing the whole launch with SQLite's "malformed JSON" (live14-gepa5).
    #[test]
    fn launch_fence_skips_non_json_file_effect_bodies() -> Result<()> {
        let db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE effects(run TEXT, id TEXT, body TEXT, phase TEXT);
             CREATE TABLE file_actions(run TEXT, id TEXT, action TEXT);
             INSERT INTO effects VALUES('run','view-spec','name = \"Craftax GEPA\"','succeeded');",
        )?;
        db.execute(
            "INSERT INTO file_actions VALUES('run','view-spec',?1)",
            [serde_json::to_string(&Action::Create)?],
        )?;
        let body = r#"{"arguments":{"algorithm":"gepa","request":"craftax-aaaaaaaaaaaaaaaa.toml","request_sha256":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","cost_usd_max":"0.05"}}"#;
        assert!(!conflicting_launch(&db, "run", "launch", &"a".repeat(64), true)?);
        assert!(require_unique_launch(&db, "run", "launch", body).is_ok());
        Ok(())
    }

    #[test]
    fn research_actions_require_a_core_turn_and_pin_the_approval() -> Result<()> {
        let mut db = Connection::open_in_memory()?;
        db.execute_batch(
            "CREATE TABLE turns(run TEXT, id TEXT, role TEXT);
             INSERT INTO turns VALUES('run','core-turn','core'), ('run','other-turn','side');",
        )?;
        let tx = db.transaction()?;
        let key = |turn| StepKey {
            run: "run",
            turn,
            step: 0,
        };
        assert!(is_core(&tx, &key("core-turn"))?);
        assert!(!is_core(&tx, &key("other-turn"))?);

        let mut args = json!({"algorithm":"gepa", "request":"craftax-aaaaaaaaaaaaaaaa.toml",
            "request_sha256":"a".repeat(64), "cost_usd_max":"0.25"});
        assert!(validated_arguments(&Action::HillclimbLaunch, &args.to_string())?.is_some());
        args["cost_usd_max"] = json!("0.000000");
        assert!(validated_arguments(&Action::HillclimbLaunch, &args.to_string())?.is_none());
        args["cost_usd_max"] = json!("0.25");
        args["request"] = json!("../other.toml");
        assert!(validated_arguments(&Action::HillclimbLaunch, &args.to_string())?.is_none());

        let scope = scope_digest("/tmp/é路", Path::new("/s"), "r", "hillclimb")?;
        assert_eq!(
            scope,
            format!(
                "{:x}",
                Sha256::digest(br#"["/tmp/\u00e9\u8def","/s","r","hillclimb"]"#)
            )
        );
        Ok(())
    }
}
