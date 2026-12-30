//! Core lane tools for inspecting and launching isolated outside boxed agents (`box_agent_status`,
//! `box_agent_launch`).
//!
//! `box_agent_status` is read-only and reports any `outside_agents` row for the run alongside honest
//! host readiness checks (supported agents, `synth-code-box:proof-v1` presence, owner-approval gate).
//! `box_agent_launch` validates `{agent, model, task}` and proposes an owner-only approval effect
//! (`Action::BoxAgentLaunch`, `Standing::UsesKey` — never auto-approved by YOLO or `/auto-allow`).
//! On owner approval, `prepare_launch` verifies prerequisites off the journal writer thread,
//! `commit_launch` claims the `outside_agents` row inside `Settlement::commit`, and the spawned
//! `"outside-agent"` thread runs the existing `--network none` [`perform`] pipeline and posts the
//! final [`settle`] back to the journal writer.

use std::{
    cell::RefCell,
    collections::BTreeMap,
    io::{Read, Write},
    path::{Path, PathBuf},
    process::{Command as Process, Stdio},
    sync::{Arc, Mutex, PoisonError},
    time::{Duration, Instant},
};

use anyhow::Result;
use engine_core::limits::{BOX_CHECK_WAIT_SECONDS, MCP_CARD_TEXT_BYTES_MAX};
use rusqlite::{Connection, OptionalExtension, Transaction};
use serde::{Deserialize, Serialize};
use serde_json::{
    json,
    value::{RawValue, to_raw_value},
};

use super::{
    BoxedAgent, Job, Leaving, Live, Outcome, Summary, all, claim_tx, host, perform, settle,
    view,
};
use crate::{
    agent_box::{
        BoxImage, BoxRefusal, Stop,
        docker::DockerBoxes,
        docker_cli::{self, Ended, end as end_process, wait},
        package::Package,
        session::default_image,
    },
    agent_tools::LaneTool,
    effect_delivery::{ProposalOrigin, file_authority::ApplyFailure},
    effect_refusal::{EffectRefusal, bounded_cause},
    files::Action,
    journal::ProposalInput,
    security_change::refused_delivery,
    tool_registry::{
        StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id, refused_with,
    },
};

pub(crate) const STATUS_TOOL: &str = "box_agent_status";
pub(crate) const LAUNCH_TOOL: &str = "box_agent_launch";
pub(crate) const PROOF_IMAGE: &str = "synth-code-box:proof-v1";
const SUPPORTED_AGENTS: [&str; 3] = ["codex", "mirror", "grok-build"];
const APPROVAL_NOTE: &str = "Launching a boxed agent requires owner approval via box_agent_launch (never auto-approved by YOLO or /auto-allow).";

const PREREQ_SCRIPT: &str = r#"import json, os, sys
from pathlib import Path
from synth_code.agent_program import ProgramRefused
from synth_code.key_refusal import KeyRefused
from synth_code.key_rule import KeyRule
from synth_code.key_store import StoreFailed, keychain
from synth_code.off_limits import own_folders
from synth_code.outside_agent import PlanInvalid
from synth_code.outside_agent_host import PROGRAMS, plan_of

req = json.load(sys.stdin)
try:
    plan = plan_of(req["agent"], req["image"], req["model"])
except (PlanInvalid, ProgramRefused) as err:
    print(json.dumps({"ok": False, "code": "box_plan_invalid", "cause": str(err)}))
    raise SystemExit(0)
try:
    KeyRule.here(Path(req["workspace"]), Path.home()).may_ask(plan.grant)
except KeyRefused as err:
    print(json.dumps({"ok": False, "code": "box_key_rule_refused", "cause": f"{plan.name} cannot work in this project: {err.detail}"}))
    raise SystemExit(0)
try:
    if not keychain().holds(plan.grant.service.id):
        print(json.dumps({"ok": False, "code": "box_api_key_missing", "cause": f"No {plan.grant.service.name} key is kept. Add one in a terminal: synth-code command-keys add {plan.grant.service.id}"}))
        raise SystemExit(0)
except StoreFailed as err:
    print(json.dumps({"ok": False, "code": "box_key_store_failed", "cause": str(err)}))
    raise SystemExit(0)
programs_dir = own_folders(Path.home(), os.environ)[-1] / PROGRAMS
if not plan.program.here(programs_dir):
    print(json.dumps({"ok": False, "code": "box_program_missing", "cause": f"Program {plan.program.id} {plan.program.version} is not downloaded on this computer. Run /box agent to download it first."}))
    raise SystemExit(0)
print(json.dumps({"ok": True, "plan": plan.shown()}))
"#;

pub(crate) const STATUS: LaneTool = LaneTool {
    name: STATUS_TOOL,
    description: "Inspect the current or last isolated boxed outside-agent run (codex, mirror, grok-build) and check honest host readiness including whether synth-code-box:proof-v1 is present in Docker. Read-only.",
    parameters: r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#,
    handler: status_handler,
};

pub(crate) const LAUNCH: LaneTool = LaneTool {
    name: LAUNCH_TOOL,
    description: "Propose launching an isolated --network none boxed outside agent (codex, mirror, or grok-build) on a copy of the project workspace for one task. Always creates an owner-only approval card (never auto-approved by YOLO or /auto-allow). Use box_agent_status first to check readiness.",
    parameters: LAUNCH_SCHEMA,
    handler: launch_handler,
};

const LAUNCH_SCHEMA: &str = r#"{
    "type": "object",
    "properties": {
        "agent": {
            "type": "string",
            "enum": ["codex", "mirror", "grok-build"],
            "description": "Boxed outside agent to launch in an isolated --network none container."
        },
        "model": {
            "type": "string",
            "description": "Single model ID for the chosen agent (letters, digits, '.', '_', '-', up to 100 chars)."
        },
        "task": {
            "type": "string",
            "description": "Self-contained task prompt for the boxed agent (non-empty UTF-8, up to 8192 bytes)."
        }
    },
    "required": ["agent", "model", "task"],
    "additionalProperties": false
}"#;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct StatusArgs {}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct LaunchArgs {
    agent: String,
    model: String,
    task: String,
}

#[derive(Debug, Serialize)]
struct StatusRun {
    state: &'static str,
    agent: String,
    model: String,
    said: String,
    fault: Option<String>,
    changes: Option<Summary>,
}

#[derive(Debug, Serialize)]
struct StatusOutput {
    run: Option<StatusRun>,
    supported_agents: [&'static str; 3],
    proof_image: &'static str,
    proof_image_present: bool,
    proof_image_digest: Option<String>,
    docker_available: bool,
    docker_error: Option<String>,
    requires_owner_approval: bool,
    note: &'static str,
}

/// Digest-bound approval card body for `Action::BoxAgentLaunch`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct BoxAgentLaunchCard {
    pub(crate) tool: String,
    pub(crate) approval: String,
    pub(crate) agent: String,
    pub(crate) model: String,
    pub(crate) task: String,
    pub(crate) workspace: PathBuf,
    pub(crate) summary: String,
}

#[derive(Debug, Serialize)]
struct LaunchReceipt {
    state: &'static str,
    agent: String,
    model: String,
    package: PathBuf,
    image: String,
}

#[derive(Deserialize)]
struct PrereqReply {
    ok: bool,
    plan: Option<String>,
    code: Option<String>,
    cause: Option<String>,
}

/// Posts a short closure onto the journal writer thread (set around `effect_worker` execution).
pub(crate) type WriterPost = Arc<dyn Fn(Box<dyn FnOnce(&mut Connection) -> bool + Send>) + Send + Sync>;

thread_local! {
    static WRITER_POST: RefCell<Option<WriterPost>> = const { RefCell::new(None) };
}

struct PostGuard(Option<WriterPost>);

impl Drop for PostGuard {
    fn drop(&mut self) {
        let previous = self.0.take();
        WRITER_POST.with(|cell| {
            *cell.borrow_mut() = previous;
        });
    }
}

/// Scopes `post` for the duration of `f` so an approved `box_agent_launch` can settle asynchronously.
pub(crate) fn with_writer_post<R>(post: WriterPost, f: impl FnOnce() -> R) -> R {
    let previous = WRITER_POST.with(|cell| cell.borrow_mut().replace(post));
    let _guard = PostGuard(previous);
    f()
}

struct PreparedLaunch {
    job: Job,
    package: Package,
    image: BoxImage,
    state: PathBuf,
    settler: Option<WriterPost>,
}

/// Claimed launch ready to spawn immediately after `Settlement::commit` persists `box.agent_started`.
pub(crate) struct ReadyLaunch {
    run: String,
    prepared: PreparedLaunch,
    leaving: Leaving,
}

impl ReadyLaunch {
    pub(crate) fn spawn(self) {
        let Self { run, prepared, leaving } = self;
        let agent = prepared.job.agent.clone();
        let state = prepared.state;
        let image = prepared.image;
        let job = prepared.job;
        let package = prepared.package;
        let settler = prepared.settler;
        let live = leaving.live.clone();
        let spawned = std::thread::Builder::new().name("outside-agent".to_owned()).spawn(move || {
            let outcome = perform(&state, &run, image, (&job, package), &live.stop, host)
                .unwrap_or_else(Outcome::from);
            if let Some(post) = settler {
                post(Box::new(move |db| {
                    let ok = match settle(db, &run, &agent, &outcome) {
                        Ok(()) => true,
                        Err(error) => {
                            eprintln!("outside_agent_not_settled: {error:#}");
                            false
                        }
                    };
                    // Drop after settlement commits so no client observes a gap.
                    drop(leaving);
                    ok
                }));
            } else {
                drop(leaving);
            }
        });
        if let Err(error) = spawned {
            eprintln!("outside_agent_thread_failed: {error}");
        }
    }
}

fn prepared_map() -> std::sync::MutexGuard<'static, BTreeMap<(String, String), PreparedLaunch>> {
    static PREPARED: Mutex<BTreeMap<(String, String), PreparedLaunch>> = Mutex::new(BTreeMap::new());
    PREPARED.lock().unwrap_or_else(PoisonError::into_inner)
}

pub(crate) fn discard_prepared(run: &str, effect: &str) {
    prepared_map().remove(&(run.to_owned(), effect.to_owned()));
}

fn invalid_args(cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal {
        code: "box_agent_arguments_invalid".to_owned(),
        stage: LAUNCH_TOOL.to_owned(),
        cause: bounded_cause(cause.as_ref()),
    }
}

fn launch_refusal(code: &str, cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal {
        code: code.to_owned(),
        stage: LAUNCH_TOOL.to_owned(),
        cause: bounded_cause(cause.as_ref()),
    }
}

fn valid_model(model: &str) -> bool {
    let bytes = model.as_bytes();
    let Some((&first, rest)) = bytes.split_first() else {
        return false;
    };
    bytes.len() <= 100
        && first.is_ascii_alphanumeric()
        && rest.iter().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

fn validated_card(raw: &str, workspace: PathBuf) -> Result<BoxAgentLaunchCard, EffectRefusal> {
    let args: LaunchArgs =
        serde_json::from_str(raw).map_err(|err| invalid_args(format!("schema: {err}")))?;
    let agent = BoxedAgent::parse(args.agent.trim())
        .map_err(|refusal| invalid_args(refusal.cause))?;
    let model = args.model.trim();
    if !valid_model(model) {
        return Err(invalid_args(
            "model must match [A-Za-z0-9][A-Za-z0-9._-]{0,99}",
        ));
    }
    let task = args.task.trim();
    if task.is_empty() || task.contains('\0') || task.len() > MCP_CARD_TEXT_BYTES_MAX {
        return Err(invalid_args(format!(
            "task must be non-empty UTF-8 up to {MCP_CARD_TEXT_BYTES_MAX} bytes"
        )));
    }
    let program = agent.program();
    let summary = format!(
        "Launch {} ({model}) in an isolated --network none box",
        program.display_name
    );
    let card = BoxAgentLaunchCard {
        tool: LAUNCH_TOOL.to_owned(),
        approval: "uses_key".to_owned(),
        agent: program.id.to_owned(),
        model: model.to_owned(),
        task: task.to_owned(),
        workspace,
        summary,
    };
    let encoded_len = serde_json::to_string_pretty(&card).map_or(usize::MAX, |text| text.len());
    if encoded_len > engine_core::limits::GENERATED_FILE_BYTES_MAX {
        return Err(invalid_args(format!(
            "encoded launch card exceeds {} bytes",
            engine_core::limits::GENERATED_FILE_BYTES_MAX
        )));
    }
    Ok(card)
}

fn status_payload(db: &Connection, run: &str, probe: docker_cli::ImageProbe) -> Result<StatusOutput> {
    let seen = view(db, run)?.map(|agent_view| StatusRun {
        state: agent_view.state.as_str(),
        agent: agent_view.agent,
        model: agent_view.model,
        said: agent_view.said,
        fault: agent_view.fault,
        changes: agent_view.changes,
    });
    Ok(StatusOutput {
        run: seen,
        supported_agents: SUPPORTED_AGENTS,
        proof_image: PROOF_IMAGE,
        proof_image_present: probe.digest.is_some(),
        proof_image_digest: probe.digest,
        docker_available: probe.docker_available,
        docker_error: probe.error,
        requires_owner_approval: true,
        note: APPROVAL_NOTE,
    })
}

fn status_handler(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    if serde_json::from_str::<StatusArgs>(call.arguments).is_err() {
        return Ok(refused_with(
            ToolRefusalCode::ToolArgumentsInvalid,
            EffectRefusal {
                code: "box_agent_arguments_invalid".to_owned(),
                stage: STATUS_TOOL.to_owned(),
                cause: "box_agent_status takes no arguments".to_owned(),
            },
        ));
    }
    let probe = docker_cli::probe_image(PROOF_IMAGE, Duration::from_secs(BOX_CHECK_WAIT_SECONDS));
    complete(&status_payload(tx, step.run, probe)?)
}

fn launch_handler(
    tx: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
) -> Result<ToolDispatch> {
    let workspace: Option<String> = tx
        .query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))
        .optional()?;
    let Some(workspace) = workspace.filter(|path| !path.trim().is_empty()) else {
        return Ok(refused_with(
            ToolRefusalCode::BoxRefused,
            launch_refusal("box_workspace_missing", "no project workspace is bound to this run"),
        ));
    };
    let card = match validated_card(call.arguments, PathBuf::from(workspace)) {
        Ok(card) => card,
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    };
    let digest_id = effect_id(step.identity, step.step, call.call_id);
    let effect = format!("box-agent-launch-{}", &digest_id[..32]);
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
            action: Action::BoxAgentLaunch,
            before: None,
            name: format!("{effect}.json"),
            effect,
            content: serde_json::to_string_pretty(&card)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

fn check_python_prereqs(
    python: &std::ffi::OsStr,
    agent: &str,
    image: &str,
    model: &str,
    workspace: &Path,
) -> Result<String, EffectRefusal> {
    let mut child = Process::new(python)
        .args(["-I", "-c", PREREQ_SCRIPT])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| launch_refusal("box_python_failed", format!("could not run Synth Code's Python: {error}")))?;
    let payload = json!({
        "agent": agent,
        "image": image,
        "model": model,
        "workspace": workspace,
    });
    if let Some(mut stdin) = child.stdin.take() {
        let encoded = serde_json::to_vec(&payload)
            .map_err(|error| launch_refusal("box_python_failed", error.to_string()))?;
        if let Err(error) = stdin.write_all(&encoded) {
            end_process(&mut child);
            return Err(launch_refusal("box_python_failed", format!("could not send launch check: {error}")));
        }
    }
    let deadline = Instant::now() + Duration::from_secs(BOX_CHECK_WAIT_SECONDS);
    let ended = wait(&mut child, deadline, &Stop::default())
        .map_err(|error| launch_refusal("box_python_failed", error.to_string()))?;
    match ended {
        Ended::Exited(status) => {
            let mut stdout = Vec::new();
            let mut stderr = Vec::new();
            if let Some(out) = child.stdout.take() {
                let _ = out.take(65_536).read_to_end(&mut stdout);
            }
            if let Some(err) = child.stderr.take() {
                let _ = err.take(16_384).read_to_end(&mut stderr);
            }
            if !status.success() {
                let detail = String::from_utf8_lossy(&stderr);
                let msg = if detail.trim().is_empty() {
                    format!("launch prerequisite check exited with {status}")
                } else {
                    detail.trim().to_owned()
                };
                return Err(launch_refusal("box_prereq_failed", msg));
            }
            let reply: PrereqReply = serde_json::from_slice(&stdout).map_err(|error| {
                launch_refusal("box_prereq_invalid", format!("prerequisite check returned unreadable JSON: {error}"))
            })?;
            if reply.ok {
                reply.plan.ok_or_else(|| launch_refusal("box_prereq_invalid", "prerequisite check omitted plan digest"))
            } else {
                Err(launch_refusal(
                    reply.code.as_deref().unwrap_or("box_prereq_refused"),
                    reply.cause.as_deref().unwrap_or("boxed agent prerequisite missing"),
                ))
            }
        }
        Ended::TimedOut => Err(launch_refusal("box_prereq_timeout", "boxed agent prerequisite check timed out")),
        Ended::Stopped => Err(launch_refusal("box_stopped", "stopped")),
    }
}

/// Worker-side preparation for an owner-approved `Action::BoxAgentLaunch` effect.
/// Verifies every prerequisite before touching `outside_agents` or starting Docker.
pub(crate) fn prepare_launch(
    run: &str,
    effect: &str,
    body: &str,
    state: Option<&Path>,
) -> Result<Box<RawValue>, ApplyFailure> {
    let card: BoxAgentLaunchCard = serde_json::from_str(body)
        .map_err(|err| refused_delivery(launch_refusal("box_card_invalid", format!("invalid card: {err}"))))?;
    let agent = BoxedAgent::parse(&card.agent)
        .map_err(|refusal| refused_delivery(refusal.into()))?;
    if !valid_model(&card.model)
        || card.task.trim().is_empty()
        || card.task.contains('\0')
        || card.task.len() > MCP_CARD_TEXT_BYTES_MAX
    {
        return Err(refused_delivery(invalid_args("card model or task failed validation")));
    }
    let state = state.ok_or_else(|| {
        refused_delivery(launch_refusal("box_state_missing", "runtime state directory is unavailable"))
    })?;
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").ok_or_else(|| {
        refused_delivery(launch_refusal(
            "box_python_missing",
            "SYNTH_CODE_PROVIDER_PYTHON is not set; cannot launch boxed agent",
        ))
    })?;
    if all().contains_key(run) {
        return Err(refused_delivery(launch_refusal(
            "box_busy",
            "an outside agent works in this session already. Stop it first",
        )));
    }
    let probe = docker_cli::probe_image(PROOF_IMAGE, Duration::from_secs(BOX_CHECK_WAIT_SECONDS));
    if !probe.docker_available {
        return Err(refused_delivery(launch_refusal(
            "box_docker_unreachable",
            probe.error.as_deref().unwrap_or("Docker is not available on this host"),
        )));
    }
    let resolved_image = match probe.digest {
        Some(digest) => BoxImage::parse(&digest).map_err(|refusal| refused_delivery(refusal.into()))?,
        None if agent == BoxedAgent::Codex => {
            let own = default_image().map_err(|refusal| refused_delivery(refusal.into()))?;
            BoxImage::own(own).map_err(|refusal| refused_delivery(refusal.into()))?
        }
        None => {
            return Err(refused_delivery(launch_refusal(
                "box_proof_image_missing",
                format!(
                    "proof sandbox image {PROOF_IMAGE} is not present on this host; build it with scripts/build_proof_sandbox.sh"
                ),
            )));
        }
    };
    let boxes = DockerBoxes::find(state).map_err(|refusal| refused_delivery(refusal.into()))?;
    let (pinned_image, _) = boxes
        .image(&resolved_image, &Stop::default())
        .map_err(|refusal| refused_delivery(refusal.into()))?;
    let workspace = card.workspace.canonicalize().map_err(|error| {
        refused_delivery(launch_refusal(
            "box_workspace_missing",
            format!("the project folder cannot be read: {error}"),
        ))
    })?;
    let plan = check_python_prereqs(&python, &card.agent, pinned_image.as_str(), &card.model, &workspace)
        .map_err(refused_delivery)?;
    let package = Package::of(&workspace, None).map_err(|refusal| refused_delivery(refusal.into()))?;
    let image_str = pinned_image.as_str().to_owned();
    let job = Job {
        agent: card.agent.clone(),
        model: card.model.clone(),
        task: card.task,
        plan,
        image: image_str.clone(),
        workspace: workspace.clone(),
    };
    let settler = WRITER_POST.with(|cell| cell.borrow().clone());
    prepared_map().insert(
        (run.to_owned(), effect.to_owned()),
        PreparedLaunch { job, package, image: pinned_image, state: state.to_path_buf(), settler },
    );
    let receipt = LaunchReceipt {
        state: "working",
        agent: card.agent,
        model: card.model,
        package: workspace,
        image: image_str,
    };
    to_raw_value(&receipt).map_err(|error| ApplyFailure::InDoubt(error.into()))
}

/// Journal-transaction claim for a prepared `Action::BoxAgentLaunch` inside `Settlement::commit`.
pub(crate) fn commit_launch(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
) -> Result<Result<ReadyLaunch, BoxRefusal>> {
    let Some(prepared) = prepared_map().remove(&(run.to_owned(), effect.to_owned())) else {
        return Ok(Err(super::started("prepared boxed agent launch is missing")));
    };
    let live = Arc::new(Live::default());
    {
        let mut running = all();
        if running.contains_key(run) {
            return Ok(Err(BoxRefusal::new(
                super::BoxFault::Busy,
                super::BoxStage::Prepare,
                "an outside agent works in this session already. Stop it first",
            )));
        }
        running.insert(run.to_owned(), live.clone());
    }
    let leaving = Leaving { run: run.to_owned(), live };
    match claim_tx(tx, run, &prepared.job)? {
        Ok(()) => Ok(Ok(ReadyLaunch { run: run.to_owned(), prepared, leaving })),
        Err(refusal) => Ok(Err(refusal)),
    }
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::*;
    use anyhow::Context;
    use crate::effect_delivery;
    use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
    use crate::tool_registry::ToolRefusalCode;

    const RUN: &str = "box-core-tools";

    fn fixture() -> Result<(PathBuf, Connection)> {
        let nonce = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos();
        let dir = std::env::temp_dir().join(format!("sc-box-core-{}-{nonce}", std::process::id()));
        std::fs::create_dir_all(dir.join("workspace"))?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let workspace = dir.join("workspace");
        tx.execute("INSERT OR REPLACE INTO binding VALUES(1,?)", [workspace.to_str().context("utf8")?])?;
        crate::journal::append_explicit(
            &tx,
            RUN,
            "run.started",
            0,
            json!({}),
            FactMetadata {
                actor: ActorRef::Owner,
                cause: CauseRef::System("test"),
                subject: SubjectId::Run(RUN),
                turn: None,
                kind_version: 1,
            },
        )?;
        tx.commit()?;
        Ok((dir, db))
    }

    #[test]
    fn box_agent_status_reports_readiness_and_run_state() -> Result<()> {
        let (dir, mut db) = fixture()?;
        let result = (|| -> Result<()> {
            let empty_probe = docker_cli::ImageProbe {
                docker_available: false,
                digest: None,
                error: Some("Docker is not installed on this host".to_owned()),
            };
            let initial = serde_json::to_value(status_payload(&db, RUN, empty_probe)?)?;
            assert!(initial["run"].is_null());
            assert_eq!(initial["supported_agents"], json!(["codex", "mirror", "grok-build"]));
            assert_eq!(initial["proof_image"], PROOF_IMAGE);
            assert_eq!(initial["proof_image_present"], false);
            assert_eq!(initial["docker_available"], false);
            assert_eq!(initial["requires_owner_approval"], true);
            assert!(initial["note"].as_str().is_some_and(|n| n.contains("owner approval")));

            let job = Job {
                agent: "mirror".to_owned(),
                model: "Beam-501B-A23B".to_owned(),
                task: "verify theorem".to_owned(),
                plan: "p".to_owned(),
                image: format!("sha256:{}", "0".repeat(64)),
                workspace: dir.join("workspace"),
            };
            assert!(super::super::claim(&mut db, RUN, &job)?.is_ok());
            super::super::settle(
                &mut db,
                RUN,
                "mirror",
                &Outcome {
                    answer: super::super::Answer { said: "done".to_owned(), fault: None },
                    changes: Some(Summary { files: 1, bytes: 42, refused: 0 }),
                },
            )?;
            let ready_probe = docker_cli::ImageProbe {
                docker_available: true,
                digest: Some(format!("sha256:{}", "a".repeat(64))),
                error: None,
            };
            let finished = serde_json::to_value(status_payload(&db, RUN, ready_probe)?)?;
            assert_eq!(finished["proof_image_present"], true);
            assert_eq!(finished["docker_available"], true);
            assert_eq!(finished["run"]["state"], "finished");
            assert_eq!(finished["run"]["agent"], "mirror");
            assert_eq!(finished["run"]["model"], "Beam-501B-A23B");
            assert_eq!(finished["run"]["said"], "done");
            assert!(finished["run"]["fault"].is_null());
            assert_eq!(finished["run"]["changes"]["files"], 1);
            Ok(())
        })();
        drop(std::fs::remove_dir_all(&dir));
        result
    }

    #[test]
    fn box_agent_launch_validates_inputs_and_refuses_unknown_agents() {
        let ws = PathBuf::from("/tmp/ws");
        for agent in ["codex", "mirror", "grok-build"] {
            let raw = json!({"agent": agent, "model": "model-1.0_a", "task": "check proofs"}).to_string();
            let card = validated_card(&raw, ws.clone()).expect("valid launch");
            assert_eq!(card.agent, agent);
            assert_eq!(card.model, "model-1.0_a");
            assert_eq!(card.task, "check proofs");
        }
        for bad_raw in [
            json!({"agent": "", "model": "m", "task": "t"}).to_string(),
            json!({"agent": "claude", "model": "m", "task": "t"}).to_string(),
            json!({"agent": "grok", "model": "m", "task": "t"}).to_string(),
            json!({"agent": "../codex", "model": "m", "task": "t"}).to_string(),
            json!({"agent": "codex", "model": "", "task": "t"}).to_string(),
            json!({"agent": "codex", "model": "-bad", "task": "t"}).to_string(),
            json!({"agent": "codex", "model": "has space", "task": "t"}).to_string(),
            json!({"agent": "codex", "model": "a".repeat(101), "task": "t"}).to_string(),
            json!({"agent": "codex", "model": "m", "task": "   "}).to_string(),
            json!({"agent": "codex", "model": "m", "task": "a\0b"}).to_string(),
            json!({"agent": "codex", "model": "m", "task": "x".repeat(MCP_CARD_TEXT_BYTES_MAX + 1)}).to_string(),
            json!({"agent": "codex", "model": "m", "task": "t", "extra": true}).to_string(),
        ] {
            let err = validated_card(&bad_raw, ws.clone()).expect_err("invalid launch must refuse");
            assert_eq!(err.code, "box_agent_arguments_invalid", "raw={bad_raw}");
        }
    }

    #[test]
    fn box_agent_launch_requires_owner_approval_and_blocks_yolo() -> Result<()> {
        let (dir, mut db) = fixture()?;
        let result = (|| -> Result<()> {
            let tx = db.transaction()?;
            let cause: i64 = tx.query_row("SELECT max(seq) FROM events WHERE run=?", [RUN], |r| r.get(0))?;
            let step = StepContext { run: RUN, identity: "j/box/t", step: 1, turn: "t", actor: "core", cause };

            let bad_call = ToolCall {
                call_id: "c-bad",
                name: LAUNCH_TOOL,
                arguments: r#"{"agent":"claude","model":"m","task":"t"}"#,
            };
            let refused = launch_handler(&tx, &step, &bad_call)?;
            assert!(matches!(refused, ToolDispatch::RefusedWith { code: ToolRefusalCode::ToolArgumentsInvalid, .. }));

            let ok_call = ToolCall {
                call_id: "c-ok",
                name: LAUNCH_TOOL,
                arguments: r#"{"agent":"codex","model":"gpt-5.4","task":"review crate"}"#,
            };
            let ToolDispatch::AwaitingApproval { effect_id, .. } = launch_handler(&tx, &step, &ok_call)? else {
                anyhow::bail!("box_agent_launch must propose an approval card");
            };
            assert!(
                effect_delivery::persons_alone(&tx, RUN, &effect_id)?,
                "Action::BoxAgentLaunch must always require the owner's own decision"
            );
            #[cfg(not(feature = "public-edition"))]
            assert!(
                !effect_delivery::approve_yolo(&tx, RUN, &effect_id)?,
                "Action::BoxAgentLaunch must never be auto-approved by YOLO policy"
            );
            tx.commit()?;
            let core_tools = crate::agent_tools::granted(&db.transaction()?, RUN, "core")?;
            assert!(core_tools.iter().any(|t| t == STATUS_TOOL));
            assert!(core_tools.iter().any(|t| t == LAUNCH_TOOL));
            Ok(())
        })();
        drop(std::fs::remove_dir_all(&dir));
        result
    }

    #[test]
    fn prepare_launch_refuses_cleanly_when_card_invalid_or_python_missing() {
        let err = prepare_launch(RUN, "eff-bad", "not json", Some(Path::new("/tmp")))
            .expect_err("bad card must refuse");
        assert!(format!("{err:?}").contains("box_card_invalid"));
        let raw = r#"{"agent":"codex","model":"gpt-5.4","task":"check"}"#;
        let card = validated_card(raw, PathBuf::from("/tmp")).expect("valid card");
        let body = serde_json::to_string(&card).expect("serialize");
        let err = prepare_launch(RUN, "eff-no-state", &body, None).expect_err("missing state must refuse");
        assert!(format!("{err:?}").contains("box_state_missing"));
    }
}
