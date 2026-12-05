//! The one Temper tool registry: Shoal function-tool definitions and their dispatch.
//!
//! Contract: `docs/engine-v2/TEMPER_TOOL_LOOP.md` section 3. Edition gating happens once, when
//! the registry is built. Workspace reads run directly against the bound workspace; writes become
//! effect proposals whose id is derived from `(identity, step, call_id)`, so a replayed step
//! proposes the same effect and never lands a write twice.
// The step loop in `turn_actor.rs` (lane L1b) is the first caller.
#![cfg_attr(not(test), allow(dead_code))]

use crate::domain_refusal::DomainRefusalCode;
use crate::effect_delivery::{DeliveryReceipt, ProposalOrigin};
use crate::fault::{Refusal, RefusalCode};
use crate::files::Action;
use crate::journal::ProposalInput;
use anyhow::{Context, Result};
use rusqlite::Transaction;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::value::{RawValue, to_raw_value};
use sha2::{Digest, Sha256};

/// Which tool families a registry advertises.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum ToolSurface {
    /// Public edition: workspace tools only.
    Workspace,
    /// Beta edition: workspace tools plus agent tools.
    WorkspaceAndAgent,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ToolKind {
    Workspace,
    Agent,
}

/// One registered tool.
struct ToolSpec {
    name: &'static str,
    description: &'static str,
    kind: ToolKind,
    /// JSON Schema text; `definitions` embeds it verbatim.
    parameters: &'static str,
}

/// A typed tool refusal; the model sees its code as the call's output.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum ToolRefusalCode {
    /// Arguments are not valid JSON for the tool's schema (unknown fields included).
    ToolArgumentsInvalid,
    /// The tool is advertised but this runtime cannot execute it yet.
    ToolUnavailable,
    /// The tool is not advertised by this registry.
    UnknownTool,
    /// The target exists but its bytes are not UTF-8 text.
    TargetNotUtf8,
    /// Delivery refused the approved operation without a recorded domain code.
    EffectDeliveryRefused,
    /// A workspace or effect refusal from the file or effect authority.
    #[serde(untagged)]
    Domain(DomainRefusalCode),
}

/// The registry's answer to one `function_call`.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ToolDispatch {
    /// The call settled now; `output_json` is the `function_call_output` payload.
    Completed { output_json: String },
    /// The call proposed an effect that waits for owner approval.
    AwaitingApproval { effect_id: String, digest: String },
    /// The call was refused; nothing was proposed or performed.
    Refused { code: ToolRefusalCode },
}

impl ToolDispatch {
    /// The `function_call_output` payload for a dispatch that settled immediately.
    pub(crate) fn settled_output(&self) -> Option<String> {
        match self {
            Self::Completed { output_json } => Some(output_json.clone()),
            Self::Refused { code } => Some(ToolOutput::Refused { code: *code }.encode()),
            Self::AwaitingApproval { .. } => None,
        }
    }
}

/// The `function_call_output` payload shape the model sees.
#[derive(Debug, Serialize)]
#[serde(tag = "status", rename_all = "snake_case")]
pub(crate) enum ToolOutput {
    Complete {
        #[serde(skip_serializing_if = "Option::is_none")]
        output: Option<Box<RawValue>>,
    },
    Denied,
    /// The effect's outcome is in doubt; delivery recovery owns the answer.
    Unknown,
    Refused {
        code: ToolRefusalCode,
    },
}

impl ToolOutput {
    pub(crate) fn encode(&self) -> String {
        serde_json::to_string(self).unwrap_or_else(|_| r#"{"status":"unknown"}"#.to_owned())
    }
}

/// Map a settled effect delivery to its `function_call_output`; `None` while still approved.
pub(crate) fn effect_output(receipt: &DeliveryReceipt) -> Result<Option<String>> {
    let output = match receipt {
        DeliveryReceipt::Approved { .. } => return Ok(None),
        DeliveryReceipt::Complete { output, .. } => ToolOutput::Complete {
            output: output.as_ref().map(to_raw_value).transpose()?,
        },
        DeliveryReceipt::Denied { .. } => ToolOutput::Denied,
        DeliveryReceipt::Unknown { .. } => ToolOutput::Unknown,
    };
    Ok(Some(output.encode()))
}

/// Keep the authority's typed code while the original error is still available.
pub(crate) fn effect_refusal_code(error: &anyhow::Error) -> ToolRefusalCode {
    domain_code(error).unwrap_or(ToolRefusalCode::EffectDeliveryRefused)
}

/// The step a call belongs to.
pub(crate) struct StepContext<'a> {
    pub(crate) run: &'a str,
    /// `<run>/<turn>`, the step loop's request identity.
    pub(crate) identity: &'a str,
    pub(crate) step: u32,
    pub(crate) turn: &'a str,
    pub(crate) actor: &'a str,
    /// The journal sequence of the `step.answered` fact that carried the call.
    pub(crate) cause: i64,
}

/// One `function_call` item from a step receipt.
pub(crate) struct ToolCall<'a> {
    pub(crate) call_id: &'a str,
    pub(crate) name: &'a str,
    pub(crate) arguments: &'a str,
}

/// `sha256(identity \x1f step \x1f call_id)`: a replayed step proposes the same effect.
pub(crate) fn effect_id(identity: &str, step: u32, call_id: &str) -> String {
    let mut hash = Sha256::new();
    hash.update(identity.as_bytes());
    hash.update([0x1f]);
    hash.update(step.to_string().as_bytes());
    hash.update([0x1f]);
    hash.update(call_id.as_bytes());
    format!("{:x}", hash.finalize())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PathArgs {
    path: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CreateArgs {
    path: String,
    content: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ReplaceArgs {
    path: String,
    content: String,
    before: String,
}

/// One Responses function-tool definition.
#[derive(Debug, Serialize)]
pub(crate) struct FunctionTool {
    #[serde(rename = "type")]
    kind: &'static str,
    pub(crate) name: &'static str,
    description: &'static str,
    parameters: &'static RawValue,
    strict: bool,
}

/// Edition-gated tool definitions and dispatch.
#[derive(Clone)]
pub(crate) struct ToolRegistry {
    tools: Vec<&'static ToolSpec>,
}

impl ToolRegistry {
    /// The registry the compiled edition offers.
    pub(crate) fn for_edition() -> Self {
        Self::new(ToolSurface::Workspace)
    }

    pub(crate) fn new(surface: ToolSurface) -> Self {
        let tools = TOOLS
            .iter()
            .filter(|tool| tool.kind == ToolKind::Workspace || surface == ToolSurface::WorkspaceAndAgent)
            .collect();
        Self { tools }
    }

    /// The Responses `tools[]` array.
    pub(crate) fn definitions(&self) -> Result<Vec<FunctionTool>> {
        self.tools
            .iter()
            .map(|tool| {
                Ok(FunctionTool {
                    kind: "function",
                    name: tool.name,
                    description: tool.description,
                    parameters: serde_json::from_str(tool.parameters)
                        .with_context(|| format!("tool_schema_invalid tool={}", tool.name))?,
                    strict: true,
                })
            })
            .collect()
    }

    /// Dispatch one call. `Err` is an engine fault; every model-caused failure is `Refused`.
    pub(crate) fn dispatch(
        &self,
        transaction: &Transaction,
        step: &StepContext<'_>,
        call: &ToolCall<'_>,
    ) -> Result<ToolDispatch> {
        let Some(tool) = self.tools.iter().find(|tool| tool.name == call.name) else {
            return Ok(refused(ToolRefusalCode::UnknownTool));
        };
        let outcome = match (tool.kind, tool.name) {
            (ToolKind::Agent, _) => return Ok(refused(ToolRefusalCode::ToolUnavailable)),
            (_, "read_file") => parse(call.arguments).map(|args: PathArgs| read_file(&args.path)),
            (_, "count_bytes") => {
                parse(call.arguments).map(|args: PathArgs| count_bytes(&args.path))
            }
            (_, "create_file") => parse(call.arguments).map(|args: CreateArgs| {
                propose(transaction, step, call, Action::Create, args.path, args.content, None)
            }),
            (_, "replace_file") => parse(call.arguments).map(|args: ReplaceArgs| {
                let ReplaceArgs { path, content, before } = args;
                propose(transaction, step, call, Action::Replace, path, content, Some(before))
            }),
            (_, name) => anyhow::bail!("tool_registry_missing_dispatch tool={name}"),
        };
        match outcome {
            Ok(result) => recover_refusal(result),
            Err(code) => Ok(refused(code)),
        }
    }
}

fn refused(code: ToolRefusalCode) -> ToolDispatch {
    ToolDispatch::Refused { code }
}

fn parse<T: DeserializeOwned>(arguments: &str) -> Result<T, ToolRefusalCode> {
    serde_json::from_str(arguments).map_err(|_| ToolRefusalCode::ToolArgumentsInvalid)
}

fn domain_code(error: &anyhow::Error) -> Option<ToolRefusalCode> {
    if error.downcast_ref::<std::string::FromUtf8Error>().is_some() {
        return Some(ToolRefusalCode::TargetNotUtf8);
    }
    match error.downcast_ref::<Refusal>()?.code {
        RefusalCode::Domain(code) => Some(ToolRefusalCode::Domain(code)),
        _ => None,
    }
}

/// Typed domain refusals become model-visible refusals; anything else stays an engine fault.
fn recover_refusal(result: Result<ToolDispatch>) -> Result<ToolDispatch> {
    result.or_else(|error| domain_code(&error).map(refused).ok_or(error))
}

#[derive(Serialize)]
struct ReadOutput<'a> {
    path: &'a str,
    sha256: String,
    content: String,
}

#[derive(Serialize)]
struct CountOutput<'a> {
    path: &'a str,
    bytes: usize,
    sha256: String,
}

fn complete(output: &impl Serialize) -> Result<ToolDispatch> {
    Ok(ToolDispatch::Completed {
        output_json: ToolOutput::Complete {
            output: Some(to_raw_value(output)?),
        }
        .encode(),
    })
}

fn read_file(path: &str) -> Result<ToolDispatch> {
    let file = crate::files::read(path)?;
    complete(&ReadOutput {
        path,
        sha256: file.sha256,
        content: file.content,
    })
}

fn count_bytes(path: &str) -> Result<ToolDispatch> {
    let file = crate::files::read(path)?;
    complete(&CountOutput {
        path,
        bytes: file.content.len(),
        sha256: file.sha256,
    })
}

fn propose(
    transaction: &Transaction,
    step: &StepContext<'_>,
    call: &ToolCall<'_>,
    action: Action,
    name: String,
    content: String,
    before: Option<String>,
) -> Result<ToolDispatch> {
    let effect = effect_id(step.identity, step.step, call.call_id);
    let receipt = crate::effect_delivery::propose(
        transaction,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn {
                id: step.turn,
                actor: step.actor,
            },
            action,
            before,
            effect,
            name,
            content,
        },
    )
    .context("tool_registry_propose")?;
    Ok(ToolDispatch::AwaitingApproval {
        effect_id: receipt.effect,
        digest: receipt.digest,
    })
}

const PATH_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"}},"required":["path"],"additionalProperties":false}"#;
const CREATE_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path","content"],"additionalProperties":false}"#;
const REPLACE_SCHEMA: &str = r#"{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"},"before":{"type":"string"}},"required":["path","content","before"],"additionalProperties":false}"#;
const DELEGATE_SCHEMA: &str = r#"{"type":"object","properties":{"assignments":{"type":"array","minItems":1,"maxItems":8,"items":{"type":"object","properties":{"id":{"type":"string"},"goal":{"type":"string"}},"required":["id","goal"],"additionalProperties":false}}},"required":["assignments"],"additionalProperties":false}"#;
const STATUS_SCHEMA: &str = r#"{"type":"object","properties":{"status":{"type":["object","null"],"properties":{"text":{"type":"string"},"state":{"enum":["running","waiting","done","blocked"]},"watch":{"type":"array","items":{"type":"string"}},"wake_on_settled":{"type":"boolean"}},"required":["text","state","watch","wake_on_settled"],"additionalProperties":false}},"required":["status"],"additionalProperties":false}"#;
const EMPTY_SCHEMA: &str = r#"{"type":"object","properties":{},"required":[],"additionalProperties":false}"#;
const VIEW_SCHEMA: &str = r#"{"type":"object","oneOf":[{"type":"object","properties":{"action":{"const":"observe"},"args":{"type":"object","properties":{"turn":{"type":"string"}},"required":[],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"group_activity"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"turn":{"type":"string"},"tool_id":{"type":"string"},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","turn","tool_id","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"group_tools"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"turn":{"type":"string"},"tool_ids":{"type":"array","items":{"type":"string"},"minItems":2,"maxItems":32,"uniqueItems":true},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","turn","tool_ids","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false},{"type":"object","properties":{"action":{"const":"ungroup_activity"},"args":{"type":"object","properties":{"group_id":{"type":"string"},"expected_revision":{"type":"integer","minimum":0}},"required":["group_id","expected_revision"],"additionalProperties":false}},"required":["action","args"],"additionalProperties":false}]}"#;

static TOOLS: [ToolSpec; 9] = [
    ToolSpec {
        name: "read_file",
        description: "Read a UTF-8 workspace file (at most 24 KiB). Returns its content and sha256 revision.",
        kind: ToolKind::Workspace,
        parameters: PATH_SCHEMA,
    },
    ToolSpec {
        name: "count_bytes",
        description: "Count the bytes of a UTF-8 workspace file (at most 24 KiB).",
        kind: ToolKind::Workspace,
        parameters: PATH_SCHEMA,
    },
    ToolSpec {
        name: "create_file",
        description: "Propose creating a new workspace file. The owner approves or denies it.",
        kind: ToolKind::Workspace,
        parameters: CREATE_SCHEMA,
    },
    ToolSpec {
        name: "replace_file",
        description: "Propose replacing a workspace file. before is the sha256 revision read_file returned.",
        kind: ToolKind::Workspace,
        parameters: REPLACE_SCHEMA,
    },
    ToolSpec {
        name: "delegate_subagents",
        description: "Queue named assignments and return their IDs immediately. Keep working after launch.",
        kind: ToolKind::Agent,
        parameters: DELEGATE_SCHEMA,
    },
    ToolSpec {
        name: "set_workflow_status",
        description: "Pin or update the monitor above the input. Set watch to the assignment IDs.",
        kind: ToolKind::Agent,
        parameters: STATUS_SCHEMA,
    },
    ToolSpec {
        name: "hide_monitor",
        description: "Hide the pinned monitor above the input and stop watching its assignments.",
        kind: ToolKind::Agent,
        parameters: EMPTY_SCHEMA,
    },
    ToolSpec {
        name: "open_side_agent_panel",
        description: "Open the read-only side-agent activity panel.",
        kind: ToolKind::Agent,
        parameters: EMPTY_SCHEMA,
    },
    ToolSpec {
        name: "ui_manage",
        description: "Observe the revision and exact eligible tool IDs for a Core turn. Group linked delegated activity or explicit completed routine tools. Use the observed revision as expected_revision.",
        kind: ToolKind::Agent,
        parameters: VIEW_SCHEMA,
    },
];

#[cfg(test)]
mod tests {
    use super::*;
    use crate::journal::append_test_fact;
    use rusqlite::Connection;
    use std::path::PathBuf;

    #[derive(Serialize)]
    struct Empty {}

    const RUN: &str = "tool-run";
    const IDENTITY: &str = "tool-run/turn-1";

    struct Journal {
        dir: PathBuf,
        db: Connection,
        cause: i64,
    }

    impl Drop for Journal {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.dir);
        }
    }

    fn journal(label: &str) -> Result<Journal> {
        let dir = std::env::temp_dir().join(format!(
            "tool-registry-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH)?.as_nanos()
        ));
        std::fs::create_dir_all(&dir)?;
        let mut db = crate::journal::open(&dir)?;
        let tx = db.transaction()?;
        tx.execute("INSERT INTO runs VALUES(?)", [RUN])?;
        tx.execute("INSERT INTO run_state VALUES(?,'active')", [RUN])?;
        let cause = append_test_fact(&tx, RUN, "run.started", 0, Empty {})?;
        tx.commit()?;
        Ok(Journal { dir, db, cause })
    }

    fn step(cause: i64) -> StepContext<'static> {
        StepContext {
            run: RUN,
            identity: IDENTITY,
            step: 0,
            turn: "turn-1",
            actor: "core",
            cause,
        }
    }

    fn call<'a>(name: &'a str, arguments: &'a str) -> ToolCall<'a> {
        ToolCall {
            call_id: "c1",
            name,
            arguments,
        }
    }

    fn dispatch(registry: &ToolRegistry, name: &str, arguments: &str) -> Result<ToolDispatch> {
        let mut journal = journal(name)?;
        let tx = journal.db.transaction()?;
        let result = registry.dispatch(&tx, &step(journal.cause), &call(name, arguments))?;
        tx.commit()?;
        Ok(result)
    }

    fn names(registry: &ToolRegistry) -> Result<Vec<&'static str>> {
        Ok(registry.definitions()?.iter().map(|tool| tool.name).collect())
    }

    #[test]
    fn definitions_golden_public_vs_beta() -> Result<()> {
        let public = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(names(&public)?, ["read_file", "count_bytes", "create_file", "replace_file"]);
        assert_eq!(
            serde_json::to_string(&public.definitions()?[3])?,
            concat!(
                r#"{"type":"function","name":"replace_file","description":"Propose replacing a workspace file. "#,
                r#"before is the sha256 revision read_file returned.","parameters":{"type":"object","properties":"#,
                r#"{"path":{"type":"string"},"content":{"type":"string"},"before":{"type":"string"}},"#,
                r#""required":["path","content","before"],"additionalProperties":false},"strict":true}"#
            )
        );
        let beta = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        assert_eq!(
            names(&beta)?,
            [
                "read_file", "count_bytes", "create_file", "replace_file", "delegate_subagents",
                "set_workflow_status", "hide_monitor", "open_side_agent_panel", "ui_manage",
            ]
        );
        for tool in beta.definitions()? {
            let encoded = serde_json::to_string(&tool)?;
            assert!(encoded.starts_with(r#"{"type":"function","#), "{encoded}");
            assert!(encoded.ends_with(r#","strict":true}"#), "{encoded}");
            assert!(tool.parameters.get().starts_with(r#"{"type":"object","#), "{encoded}");
        }
        assert_eq!(names(&ToolRegistry::for_edition())?.len(), 4);
        Ok(())
    }

    #[derive(Deserialize)]
    struct Envelope<T> {
        status: String,
        output: T,
    }

    #[derive(Deserialize)]
    struct ReadSeen {
        path: String,
        sha256: String,
        content: String,
    }

    #[derive(Deserialize)]
    struct CountSeen {
        bytes: usize,
        sha256: String,
    }

    #[test]
    fn read_file_and_count_bytes_complete() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let ToolDispatch::Completed { output_json } =
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml"}"#)?
        else {
            anyhow::bail!("read_file did not complete");
        };
        let read: Envelope<ReadSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(read.status, "complete");
        assert_eq!(read.output.path, "Cargo.toml");
        assert_eq!(read.output.sha256.len(), 64);
        let ToolDispatch::Completed { output_json } =
            dispatch(&registry, "count_bytes", r#"{"path":"Cargo.toml"}"#)?
        else {
            anyhow::bail!("count_bytes did not complete");
        };
        let count: Envelope<CountSeen> = serde_json::from_str(&output_json)?;
        assert_eq!(count.output.bytes, read.output.content.len());
        assert_eq!(count.output.sha256, read.output.sha256);
        Ok(())
    }

    #[test]
    fn workspace_reads_refuse_typed() -> Result<()> {
        let _cwd = crate::step_loop::tests::CWD
            .lock()
            .map_err(|_| anyhow::anyhow!("cwd_lock_poisoned"))?;
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let domain = |code| ToolDispatch::Refused { code: ToolRefusalCode::Domain(code) };
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"../escape.txt"}"#)?,
            domain(DomainRefusalCode::InvalidTarget)
        );
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"missing-tool-registry.txt"}"#)?,
            domain(DomainRefusalCode::TargetNotFound)
        );
        assert_eq!(
            dispatch(&registry, "count_bytes", r#"{"path":"src"}"#)?,
            domain(DomainRefusalCode::BoundedRegularFileRequired)
        );
        assert_eq!(
            dispatch(&registry, "read_file", r#"{"path":"Cargo.toml","extra":1}"#)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        assert_eq!(
            dispatch(&registry, "count_bytes", "not json")?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        Ok(())
    }

    #[test]
    fn create_file_proposes_call_id_effect_idempotently() -> Result<()> {
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("create")?;
        let context = step(journal.cause);
        let arguments = r#"{"path":"notes/new.txt","content":"hello"}"#;
        let tx = journal.db.transaction()?;
        let first = registry.dispatch(&tx, &context, &call("create_file", arguments))?;
        let ToolDispatch::AwaitingApproval { effect_id, .. } = &first else {
            anyhow::bail!("create_file did not propose: {first:?}");
        };
        assert_eq!(effect_id, &super::effect_id(IDENTITY, 0, "c1"));
        // A replayed step re-proposes the same effect: same id, no second proposal.
        assert_eq!(registry.dispatch(&tx, &context, &call("create_file", arguments))?, first);
        let proposals: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed'",
            [RUN],
            |row| row.get(0),
        )?;
        assert_eq!(proposals, 1);
        // The same call id with different intent is an identity conflict, not a second effect.
        assert_eq!(
            registry.dispatch(
                &tx,
                &context,
                &call("create_file", r#"{"path":"notes/new.txt","content":"changed"}"#)
            )?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::IdentityConflict)
            }
        );
        tx.commit()?;
        Ok(())
    }

    #[test]
    fn replace_file_requires_revision_and_proposes() -> Result<()> {
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(
            dispatch(&registry, "replace_file", r#"{"path":"a.txt","content":"x"}"#)?,
            refused(ToolRefusalCode::ToolArgumentsInvalid)
        );
        assert_eq!(
            dispatch(&registry, "replace_file", r#"{"path":"a.txt","content":"x","before":"zz"}"#)?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::InvalidRevision)
            }
        );
        let before = crate::files::read("Cargo.toml")?.sha256;
        let arguments = format!(r#"{{"path":"Cargo.toml","content":"x","before":"{before}"}}"#);
        assert!(matches!(
            dispatch(&registry, "replace_file", &arguments)?,
            ToolDispatch::AwaitingApproval { .. }
        ));
        let large = format!(r#"{{"path":"a.txt","content":"{}"}}"#, "x".repeat(24 * 1024 + 1));
        assert_eq!(
            dispatch(&registry, "create_file", &large)?,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::EditTooLarge)
            }
        );
        Ok(())
    }

    #[test]
    fn replace_file_stale_revision_refuses_without_proposal() -> Result<()> {
        let registry = ToolRegistry::new(ToolSurface::Workspace);
        let mut journal = journal("stale")?;
        let context = step(journal.cause);
        let stale = "0".repeat(64);
        let arguments = format!(r#"{{"path":"Cargo.toml","content":"x","before":"{stale}"}}"#);
        let tx = journal.db.transaction()?;
        let dispatched = registry.dispatch(&tx, &context, &call("replace_file", &arguments))?;
        assert_eq!(
            dispatched,
            ToolDispatch::Refused {
                code: ToolRefusalCode::Domain(DomainRefusalCode::TargetRevisionConflict)
            }
        );
        assert_eq!(
            dispatched.settled_output().as_deref(),
            Some(r#"{"status":"refused","code":"target_revision_conflict"}"#)
        );
        let proposals: i64 = tx.query_row(
            "SELECT COUNT(*) FROM events WHERE run=? AND kind='effect.proposed'",
            [RUN],
            |row| row.get(0),
        )?;
        assert_eq!(proposals, 0);
        Ok(())
    }

    #[test]
    fn unadvertised_and_agent_tools_refuse() -> Result<()> {
        let public = ToolRegistry::new(ToolSurface::Workspace);
        assert_eq!(
            dispatch(&public, "delegate_subagents", r#"{"assignments":[]}"#)?,
            refused(ToolRefusalCode::UnknownTool)
        );
        assert_eq!(dispatch(&public, "shell", "{}")?, refused(ToolRefusalCode::UnknownTool));
        let beta = ToolRegistry::new(ToolSurface::WorkspaceAndAgent);
        assert_eq!(
            dispatch(&beta, "hide_monitor", "{}")?,
            refused(ToolRefusalCode::ToolUnavailable)
        );
        assert_eq!(
            refused(ToolRefusalCode::UnknownTool).settled_output().as_deref(),
            Some(r#"{"status":"refused","code":"unknown_tool"}"#)
        );
        Ok(())
    }

    #[test]
    fn settled_effects_map_to_function_call_output() -> Result<()> {
        assert_eq!(
            effect_output(&DeliveryReceipt::Denied { seq: 4 })?.as_deref(),
            Some(r#"{"status":"denied"}"#)
        );
        assert_eq!(effect_output(&DeliveryReceipt::Approved { seq: 4 })?, None);
        assert_eq!(
            effect_output(&DeliveryReceipt::Complete { seq: 5, output: None })?.as_deref(),
            Some(r#"{"status":"complete"}"#)
        );
        let refusal: anyhow::Error =
            DomainRefusalCode::TargetRevisionConflict.required(Some(RUN), "target_revision_matches").into();
        assert_eq!(
            ToolOutput::Refused { code: effect_refusal_code(&refusal) }.encode(),
            r#"{"status":"refused","code":"target_revision_conflict"}"#
        );
        Ok(())
    }
}
