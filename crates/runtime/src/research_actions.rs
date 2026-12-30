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
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::{
    json,
    value::{RawValue, to_raw_value},
};
use sha2::{Digest, Sha256};

use crate::{
    approval_summary::{self, ApprovalSummary},
    child_deadline::{Output, read_output},
    domain_refusal::DomainRefusalCode,
    effect_delivery::{ProposalOrigin, file_authority::ApplyFailure},
    effect_refusal::EffectRefusal,
    files::Action,
    journal::ProposalInput,
    pack_activation::{self, PackEligibility},
    pack_offer::StandingAnswer,
    tool_registry::{
        FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id,
        refused, refused_with,
    },
    turn_steps::StepKey,
};

const LAUNCH: &str = "hillclimb_launch";
const MOUNT: &str = "glyph_mount";
const EVALUATE: &str = "workspace_evaluate";
const COMPARE: &str = "workspace_compare";
const ENABLE_PACK: &str = "enable_pack";
const SCRIPT: &str = crate::script_launch::TOOL;
const VIEW_SPEC: &str = "synth-code-view.toml";
const RECEIPT_BYTES_MAX: usize = engine_core::limits::RESEARCH_RECEIPT_BYTES_MAX;
const RESEARCH_DELIVER_TIMEOUT: Duration = Duration::from_secs(50);
// Foreground Hillclimb 0.3.0 Temper AR-swarm runs stay attached through settlement (SYN-6606).
const HILLCLIMB_DELIVER_TIMEOUT: Duration = Duration::from_secs(3660);
const ENABLE_PACK_DELIVER_TIMEOUT: Duration = Duration::from_secs(120);

/// The Python adapter that delivers ACTION: an approved command has its own launcher (SYN-6712).
fn adapter_module(action: &Action) -> &'static str {
    match action {
        Action::CommandRun => "synth_code.command_launch",
        _ => "synth_code.research_actions",
    }
}

fn deliver_timeout(action: &Action) -> Duration {
    match action {
        Action::EnablePack => ENABLE_PACK_DELIVER_TIMEOUT,
        Action::HillclimbLaunch => HILLCLIMB_DELIVER_TIMEOUT,
        _ => RESEARCH_DELIVER_TIMEOUT,
    }
}

const COMPARE_SCHEMA: &str = r#"{"type":"object","properties":{"handle":{"type":"string","pattern":"^pack-call-[a-f0-9]{32}$"}},"required":["handle"],"additionalProperties":false}"#;

const EVALUATE_SCHEMA: &str = r#"{
    "type":"object",
    "properties":{
        "evaluator_sha256":{"type":"string","description":"Full 64-character SHA-256 from read_file for evaluate.py."},
        "policy_sha256":{"type":"string","description":"Full 64-character SHA-256 from a read_file of policy.py after the latest approved edit."},
        "task_sha256":{"type":"string","description":"Full 64-character SHA-256 from read_file for task.json."}
    },
    "required":["evaluator_sha256","policy_sha256","task_sha256"],
    "additionalProperties":false
}"#;

const LAUNCH_SCHEMA: &str = r#"{"type":"object","properties":{"algorithm":{"enum":["gepa","ar-single","ar-swarm"]},"request":{"type":"string"},"request_sha256":{"type":"string"},"cost_usd_max":{"type":"string"},"review":{"type":"object","properties":{"run":{"type":"string"},"source":{"type":"string"},"event":{"type":"integer","minimum":1},"rows":{"type":"array","items":{"type":"string"},"minItems":1,"maxItems":4},"identity":{"type":"string"},"episode":{"type":"string"}},"required":["run","source","event","rows","identity","episode"],"additionalProperties":false}},"required":["algorithm","request","request_sha256","cost_usd_max"],"additionalProperties":false}"#;
const MOUNT_SCHEMA: &str = r#"{"type":"object","properties":{"request_sha256":{"type":"string"},"view_spec_sha256":{"type":"string"},"review_criterion":{"type":"string","maxLength":256,"description":"The researcher’s current-run decision rule to show beside the evidence."},"review_checks":{"type":"object","properties":{"positive_mean_gain":{"type":"boolean"},"preserve_achievement":{"type":"string","pattern":"^[A-Za-z0-9_.-]{1,96}$"},"positive_ci_lower_bound":{"type":"boolean"}},"required":["positive_mean_gain","preserve_achievement","positive_ci_lower_bound"],"additionalProperties":false}},"required":["request_sha256","view_spec_sha256"],"additionalProperties":false}"#;
const ENABLE_PACK_SCHEMA: &str = r#"{"type":"object","properties":{"pack":{"type":"string"},"again":{"type":["string","null"],"enum":["owner_asked","inputs_changed",null],"description":"null for a first offer. After the owner answered Later: why you ask again."}},"required":["pack","again"],"additionalProperties":false}"#;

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
        Action::WorkspaceCompare,
        Action::EnablePack,
        Action::ScriptLaunch,
    ]
    .into_iter()
    .map(|action| {
        let (pack, verb, approval) = identity(&action);
        let name = match (pack, verb) {
            ("hillclimb", "launch") => "hillclimb.launch",
            ("glyph", "mount") => "glyph.mount",
            ("workspace", "evaluate") => "workspace.evaluate",
            ("workspace", "compare") => "workspace.compare",
            ("script", "launch") => "script.launch",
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
        Action::WorkspaceCompare => ("workspace", "compare", "native_approval"),
        Action::EnablePack => ("pack", "enable", "native_approval"),
        Action::ScriptLaunch => ("script", "launch", "native_approval"),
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
        COMPARE => Some(Action::WorkspaceCompare),
        ENABLE_PACK => Some(Action::EnablePack),
        SCRIPT => Some(Action::ScriptLaunch),
        _ => None,
    }
}

pub(crate) fn definitions() -> Result<Vec<FunctionTool>> {
    [
        (crate::guides::TOOL, crate::guides::TOOL_DESCRIPTION, crate::guides::TOOL_SCHEMA),
        (ENABLE_PACK, "Request owner approval to enable a bundled pack and materialize its isolated backend environment (e.g. glyph, hillclimb, harbor, containers, pressure, tanha). Safe to call before glyph_mount or hillclimb_launch: completes immediately with already_enabled: true if already enabled and ready.", ENABLE_PACK_SCHEMA),
        (LAUNCH, "Request owner approval to launch the prepared Hillclimb request. Use ar-single or ar-swarm only when the user selects experimental autoresearch. Call enable_pack for hillclimb if not yet enabled, and first mount Glyph for the same request SHA-256. Read the original workspace request. The following filename is a private launch argument, not a workspace path. Pass request as `craftax-<first 16 lowercase hex chars of request_sha256>.toml`, the full 64-hex request_sha256, and maximum USD cap. For a follow-up from an inspected comparison, include its launch_evidence as review; the owner approval pins that episode to the request. For staging Craftax runs, set `shoal = \"staging\"` inside `[affordances.target.tasks.native_craftax]` (never top-level). Right after launch succeeds, unless monitor_list already shows monitors for the mounted `craftax-...` source (e.g. from Advisor), call monitor_create for `finished` and `failed` (`source: {\"type\":\"hillclimb\",\"run\":\"<source>\"}`, `every: {\"type\":\"on_commit\"}`, `expires: {\"type\":\"after_fire\"}`, `retention: \"run_scoped\"`) so you wake on settlement.", LAUNCH_SCHEMA),
        (COMPARE, "Request explicit owner approval for the exact local comparison the owner prepared from selected evidence. Pass only the prepared opaque handle. The supervisor checks its frozen worktree and evaluator, zero spend, paired counts and wall cap. Inspecting a result never runs it again.", COMPARE_SCHEMA),
        (EVALUATE, "Request owner approval to evaluate the current policy on the training split in an offline workspace sandbox. Use read_file for evaluate.py, policy.py and task.json. After an approved edit, read policy.py again and wait for its result before calling this tool. Copy the full SHA-256 values from the read results.", EVALUATE_SCHEMA),
        (MOUNT, "ONLY for launching a staged Hillclimb .toml request (requires both glyph and hillclimb enabled and ready). For local offline evals or already-registered Glyph sources, use workspace_evaluate, glyph_summarize, or queue_to(role=\"visualizer\", ...) instead. Request owner approval to mount Glyph for the staged request SHA-256 (any top-level workspace .toml matching request_sha256 is auto-staged; for staging Craftax runs set `shoal = \"staging\"` inside `[affordances.target.tasks.native_craftax]`). Call enable_pack for glyph and hillclimb if not yet enabled. First create synth-code-view.toml and read it back for its exact SHA-256. The panel waits for the approved launch.", MOUNT_SCHEMA),
        (SCRIPT, crate::script_launch::DESCRIPTION, crate::script_launch::SCHEMA),
        (crate::script_launch::CREDENTIAL_LIST, crate::script_launch::CREDENTIAL_LIST_DESCRIPTION, crate::script_launch::CREDENTIAL_LIST_SCHEMA),
        (crate::script_result::TOOL, crate::script_result::DESCRIPTION, crate::script_result::SCHEMA),
    ].into_iter().chain(crate::command_run::ADVERTISED.then_some((crate::command_run::TOOL, crate::command_run::DESCRIPTION, crate::command_run::SCHEMA))) // SYN-6712
    .chain(crate::command_run::ADVERTISED.then_some((crate::command_result::TOOL, crate::command_result::DESCRIPTION, crate::command_result::SCHEMA))) // SYN-6713
    .chain(crate::command_run::ADVERTISED.then_some((crate::grade_record::TOOL, crate::grade_record::DESCRIPTION, crate::grade_record::SCHEMA))) // SYN-6714
    .into_iter().map(|(name, description, schema)| Ok(FunctionTool {
        kind: "function", name, description, parameters: serde_json::from_str(schema)?, strict: true,
    })).collect()
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct EnablePackArgs {
    pack: String,
    #[serde(default)]
    again: Option<crate::pack_offer::AskAgain>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "kebab-case")]
enum LaunchAlgorithm {
    Gepa,
    ArSingle,
    ArSwarm,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct LaunchArgs {
    algorithm: LaunchAlgorithm,
    request: String,
    request_sha256: String,
    cost_usd_max: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    review: Option<ReviewEvidence>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReviewEvidence {
    run: String,
    source: String,
    event: i64,
    rows: Vec<String>,
    identity: String,
    episode: String,
}

impl ReviewEvidence {
    fn resolves(&self, db: &Connection, run: &str) -> Result<bool> {
        if self.run != run || self.event <= 0 || !(1..=4).contains(&self.rows.len())
            || self.episode.is_empty() || self.episode.len() > 256
            || self.rows.iter().chain([&self.identity]).any(|k| k.is_empty() || k.len() > 64)
        {
            return Ok(false);
        }
        let mut query = db.prepare(
            "SELECT payload FROM events WHERE run=? AND seq=? AND kind='source.fact'
             AND json_extract(payload,'$.source')=?",
        )?;
        let mut result = query.query(params![run, self.event, self.source])?;
        let Some(record) = result.next()? else { return Ok(false) };
        let fact: serde_json::Value = serde_json::from_str(&record.get::<_, String>(0)?)?;
        let mut path = self.rows.iter();
        if fact["plugin"] != "glyph" && path.next().map(String::as_str) != fact["kind"].as_str() {
            return Ok(false);
        }
        let rows = path.try_fold(&fact["payload"], |node, key| node.get(key));
        Ok(rows.and_then(|value| value.as_array()).is_some_and(|rows|
            rows.iter().filter(|row| row.get(&self.identity).and_then(|v| v.as_str())
                == Some(self.episode.as_str())).take(2).count() == 1))
    }
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct MountArgs {
    request_sha256: String,
    view_spec_sha256: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    review_criterion: Option<engine_core::view_state::ReviewCriterion>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    review_checks: Option<engine_core::view_state::PairedReviewChecks>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct EvaluateArgs {
    evaluator_sha256: String,
    policy_sha256: String,
    task_sha256: String,
}

pub(crate) fn hex_digest(input: &str, len: usize) -> bool {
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
            if !hex_digest(&args.request_sha256, 64)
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
            let inputs = [
                (approval_summary::EVALUATOR, &args.evaluator_sha256),
                (approval_summary::POLICY, &args.policy_sha256),
                (approval_summary::TASK, &args.task_sha256),
            ];
            if !inputs.iter().all(|(_, digest)| hex_digest(digest, 64)) {
                return Ok(None);
            }
            let mut task = String::new();
            for (path, digest) in inputs {
                let file = crate::files::read(path)?;
                ensure!(
                    file.sha256 == *digest,
                    DomainRefusalCode::TargetRevisionConflict
                        .required(None, "workspace_evaluation_input_revision_matches")
                );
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

pub(crate) fn scope_digest(workspace: &str, state: &Path, run: &str, pack: &str) -> Result<String> {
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
    match crate::pack_offer::standing_answer(tx, step.run, &args.pack, args.again)? {
        None => (),
        Some(StandingAnswer::Declined) => {
            return Ok(refused_with(
                ToolRefusalCode::PackOfferDeclined,
                EffectRefusal {
                    code: "pack_offer_declined".to_owned(),
                    stage: "enable".to_owned(),
                    cause: format!("the owner declined pack '{}'; go on without it", args.pack),
                },
            ));
        }
        Some(StandingAnswer::Later) => {
            return Ok(refused_with(
                ToolRefusalCode::PackOfferDeferred,
                EffectRefusal {
                    code: "pack_offer_deferred".to_owned(),
                    stage: "enable".to_owned(),
                    cause: format!("the owner answered Later to pack '{}'; go on without it", args.pack),
                },
            ));
        }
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

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CompareHandle {
    handle: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct CompareScope {
    request_sha256: String,
    operation: String,
    selection_revision: String,
    task_sha256: String,
    baseline_sha256: String,
    candidate_sha256: String,
    evaluator_sha256: String,
    development_pairs: u64,
    heldout_pairs: u64,
    max_trials: u64,
    max_wall_seconds: u64,
    max_cost_usd_micros: u64,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PreparedComparison {
    schema: String,
    scope: String,
    arguments: CompareScope,
}

fn propose_comparison(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    let Ok(CompareHandle { handle }) = serde_json::from_str(call.arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    if !handle
        .strip_prefix("pack-call-")
        .is_some_and(|id| hex_digest(id, 32))
    {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    // Only the owner Record command writes facts; normal model notes and source
    // publications cannot establish this authority.
    let fact_id = format!("compare-ready-{handle}");
    let retained: Option<(String, i64)> = tx
        .query_row(
            "SELECT input,seq FROM facts WHERE run=? AND id=? AND seq<?",
            params![step.run, fact_id, step.cause],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .optional()?;
    let Some((stored, authorization_event)) = retained else {
        return Ok(refused_with(
            ToolRefusalCode::ToolArgumentsInvalid,
            EffectRefusal {
                code: "comparison_handle_unavailable".to_owned(),
                stage: "prepare".to_owned(),
                cause: "Prepare the selected comparison in this session before asking Core to submit it.".to_owned(),
            },
        ));
    };
    let Ok((kind, selected_event, summary)) =
        serde_json::from_str::<(String, i64, String)>(&stored)
    else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let Ok(prepared) = serde_json::from_str::<PreparedComparison>(&summary) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| {
        row.get(0)
    })?;
    let scope = scope_digest(&workspace, &state_directory(tx)?, step.run, "workspace")?;
    let args = &prepared.arguments;
    let operation_bytes = serde_json::to_vec(&["workspace-compare", args.operation.as_str()])?;
    let digest = format!("{:x}", Sha256::digest(operation_bytes));
    let pairs = args.development_pairs.checked_add(args.heldout_pairs);
    if kind != "core.decision"
        || prepared.schema != "synth.workspace-comparison.prepared.v1"
        || prepared.scope != scope
        || handle != format!("pack-call-{}", &digest[..32])
        || selected_event <= 0
        || selected_event >= authorization_event
        || !crate::journal::identifier(&args.operation)
        || args.max_cost_usd_micros != 0
        || args.max_wall_seconds == 0
        || !pairs.is_some_and(|count| count <= args.max_trials)
        || args.development_pairs == 0
        || args.heldout_pairs == 0
        || ![
            &args.request_sha256,
            &args.selection_revision,
            &args.task_sha256,
            &args.baseline_sha256,
            &args.candidate_sha256,
            &args.evaluator_sha256,
        ]
        .iter()
        .all(|value| hex_digest(value, 64))
    {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let body = json!({
        "pack":"workspace","verb":"compare","approval":"native_approval","scope":scope,
        "arguments":args,"authorization_event":authorization_event,
    });
    let existing: Option<(String, String, String)> = tx
        .query_row(
            "SELECT body,digest,phase FROM effects WHERE run=? AND id=?",
            params![step.run, handle],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?;
    if let Some((original, digest, phase)) = existing {
        if serde_json::from_str::<serde_json::Value>(&original)? != body {
            return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
        }
        return complete(&json!({"effect":handle,"digest":digest,"phase":phase,"existing":true}));
    }
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn {
                id: step.turn,
                actor: step.actor,
            },
            action: Action::WorkspaceCompare,
            before: None,
            effect: handle,
            name: "bounded-comparison.json".to_owned(),
            content: serde_json::to_string(&body)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval {
        effect_id: receipt.effect,
        digest: receipt.digest,
    })
}

pub(crate) fn propose(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    action: Action,
) -> Result<ToolDispatch> {
    if action == Action::WorkspaceCompare {
        return propose_comparison(tx, step, call);
    }
    if action == Action::EnablePack {
        return propose_enable_pack(tx, step, call);
    }
    if action == Action::ScriptLaunch {
        return crate::script_launch::propose(tx, step, call);
    }
    let Some((mut arguments, summary)) = validated_arguments(&action, call.arguments)? else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let (pack, verb, approval) = identity(&action);
    if matches!(action, Action::GlyphMount | Action::HillclimbLaunch)
        && !pack_activation::is_ready(tx, step.run, pack)?
    {
        return Ok(pack_disabled_refusal(pack, verb));
    }
    if action == Action::GlyphMount && !pack_activation::is_ready(tx, step.run, "hillclimb")? {
        return Ok(pack_disabled_refusal("hillclimb", verb));
    }
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| {
        row.get(0)
    })?;
    let scope = scope_digest(&workspace, &state_directory(tx)?, step.run, pack)?;
    let id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("pack-call-{}", &id[..32]);
    // GlyphMount reserves a new producer before HillclimbLaunch. Apply the same
    // ownership fence before publishing a panel for a producer that cannot launch.
    let mut review = None;
    let request_digest = match action {
        Action::HillclimbLaunch => {
            let mut launch: LaunchArgs = serde_json::from_str(arguments.get())?;
            if let Some(evidence) = launch.review.take() {
                if !evidence.resolves(tx, step.run)? {
                    return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
                }
                review = Some(evidence);
                // The backend accepts only launch parameters. Bind the evidence in the approval envelope.
                arguments = to_raw_value(&launch)?;
            }
            Some(launch.request_sha256)
        }
        Action::GlyphMount => Some(serde_json::from_str::<MountArgs>(arguments.get())?.request_sha256),
        _ => None,
    };
    if let Some(digest) = request_digest {
        if conflicting_launch(tx, step.run, &effect, &digest, true)? {
            return Ok(refused_with(
                ToolRefusalCode::ResearchLaunchAlreadyExists,
                EffectRefusal {
                    code: "research_launch_already_exists".to_owned(),
                    stage: verb.to_owned(),
                    cause: "A launch already owns this request in this session. Inspect its receipt. For an intentional independent rerun, open a new Synth Code run with the unchanged request.".to_owned(),
                },
            ));
        }
    }
    let name = format!("{pack}-{verb}-{}.json", &id[..32]);
    let mut body =
        json!({"pack":pack, "verb":verb, "approval":approval, "scope":scope, "arguments":arguments});
    if let Some(review) = review {
        body["review"] = serde_json::to_value(review)?;
    }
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

/// Whether a launcher claimed `operation`'s directory, which it creates exclusively before it
/// starts anything. Read this after [`retained_output`]: unclaimed proves nothing was started.
pub(crate) fn launch_claimed(state: &Path, operation: &OperationId) -> Result<bool> {
    ensure!(hex_digest(&operation.0, 64), "invalid_research_operation");
    match std::fs::symlink_metadata(state.join("research-effects").join(&operation.0)) {
        Ok(_) => Ok(true),
        Err(error) if error.kind() == ErrorKind::NotFound => Ok(false),
        Err(error) => Err(error).context("read_research_effect_claim"),
    }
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
        .args(["-I", "-m", adapter_module(action), "deliver"])
        .arg(state)
        .args([run, effect, &operation.0])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::inherit())
        .spawn()
        .context("start_research_effect_adapter")
        .map_err(ApplyFailure::Refused)?;
    let timeout = deliver_timeout(action);
    let output = (|| -> Result<_> {
        let deadline = Instant::now() + timeout;
        let stdout = child
            .stdout
            .take()
            .context("research_effect_adapter_stdout")?;
        let output = match read_output(stdout, 4096, deadline)? {
            Output::Complete(output) => output,
            Output::DeadlinePassed => anyhow::bail!("research_effect_adapter_timeout"),
            Output::Oversize => anyhow::bail!("research_effect_adapter_reply_unavailable"),
        };
        ensure!(
            matches!(
                crate::child_deadline::wait_exit(&child, deadline)?,
                crate::child_deadline::Exit::Exited
            ),
            "research_effect_adapter_timeout"
        );
        Ok((child.wait()?, output))
    })();
    let (exit, output) = match output {
        Ok(reply) => reply,
        Err(error) => {
            let _ = child.kill();
            if let Err(cleanup) = child.wait() {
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
        let schema: serde_json::Value = serde_json::from_str(LAUNCH_SCHEMA)?;
        let exposed = &schema["properties"]["algorithm"]["enum"];
        assert_eq!(exposed, &json!(["gepa", "ar-single", "ar-swarm"]));
        for algorithm in ["gepa", "ar-single", "ar-swarm"] {
            args["algorithm"] = json!(algorithm);
            let (approved, _) = validated_arguments(&Action::HillclimbLaunch, &args.to_string())?
                .context("supported algorithm should bind the approved arguments")?;
            assert_eq!(serde_json::from_str::<serde_json::Value>(approved.get())?, args);
        }
        args["algorithm"] = json!("ar-unknown");
        assert!(validated_arguments(&Action::HillclimbLaunch, &args.to_string())?.is_none());
        args["algorithm"] = json!("gepa");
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
        assert_eq!(deliver_timeout(&Action::HillclimbLaunch), Duration::from_secs(3660));
        assert_eq!(deliver_timeout(&Action::EnablePack), Duration::from_secs(120));
        assert_eq!(deliver_timeout(&Action::GlyphMount), Duration::from_secs(50));
        assert_eq!(deliver_timeout(&Action::WorkspaceEvaluate), Duration::from_secs(50));
        Ok(())
    }
}
