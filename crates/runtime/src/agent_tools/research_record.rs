//! SYN-6638: `research_record_*` Advisor lane tools backed by `python -m synth_code.research_record_tools`.
//!
//! Gating: `agent_tools::granted` strips these tools whenever the `memory` feature is unavailable
//! or disabled for the run (matching `memory::memory_enabled`), and `dispatch_tool` repeats that
//! check as defense in depth. Arguments are bounded to [`MAX_ARGS_BYTES`] and sent via stdin
//! (`--args-json -`) to avoid argv exposure or `ARG_MAX` failures. Store paths are validated with
//! `O_NOFOLLOW | O_CLOEXEC` containment under `$SYNTH_CODE_HOME/memory/projects/<repo_key>/research-record`
//! before spawning. Subprocess stdout and lifetime are strictly bounded via [`crate::child_deadline`],
//! with unconditional kill+reap on deadline, oversize output, or I/O error.

use std::ffi::OsString;
use std::io::{ErrorKind, Write};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use anyhow::Result;
use rusqlite::Transaction;
use serde::Deserialize;
use serde_json::value::RawValue;

use super::{LaneTool, memory, once};
use crate::child_deadline::{Exit, Output, read_output, wait_exit};
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with};
use crate::turn_context::research_record::{StoreErrorKind, is_valid_slug, resolve_store};

/// Matches `python/synth_code/research_record_tools.py` `_b["max_cli_args_bytes"]`.
pub(crate) const MAX_ARGS_BYTES: usize = 131_072;
const MAX_OUTPUT_BYTES: usize = 131_072;
const SUBPROCESS_TIMEOUT: Duration = Duration::from_secs(10);

pub(crate) const TOOL_NAMES: &[&str] = &[
    "research_record_append",
    "research_record_query",
    "research_record_withdraw",
    "research_record_verify_citations",
    "research_record_summary",
    "result_walkthrough_compile_and_file",
    "result_walkthrough_read",
];

pub(crate) fn is_tool(name: &str) -> bool {
    TOOL_NAMES.contains(&name)
}

#[cfg(test)]
pub(crate) struct TestCommand {
    pub(crate) program: OsString,
    pub(crate) prefix_args: Vec<OsString>,
    pub(crate) envs: Vec<(OsString, OsString)>,
    pub(crate) timeout: Duration,
}

#[cfg(test)]
thread_local! {
    /// Overrides the provider interpreter invocation in unit tests.
    pub(crate) static TEST_COMMAND: std::cell::RefCell<Option<TestCommand>> = const { std::cell::RefCell::new(None) };
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CliReply {
    ok: bool,
    tool: String,
    result: Option<Box<RawValue>>,
    error: Option<CliError>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CliError {
    code: String,
    detail: String,
}

fn is_mutating(tool_name: &str) -> bool {
    matches!(
        tool_name,
        "research_record_append" | "research_record_withdraw" | "result_walkthrough_compile_and_file"
    )
}

fn valid_arguments_json(raw: &str) -> bool {
    if raw.len() > MAX_ARGS_BYTES {
        return false;
    }
    if raw.chars().any(|ch| {
        let code = ch as u32;
        (code < 32 || code == 127) && !matches!(ch, '\n' | '\r' | '\t')
    }) {
        return false;
    }
    serde_json::from_str::<std::collections::BTreeMap<String, Box<RawValue>>>(raw).is_ok()
}

fn record_refused(code: &str, stage: &str, cause: &str) -> ToolDispatch {
    refused_with(
        ToolRefusalCode::ResearchRecordRefused,
        EffectRefusal { code: code.to_owned(), stage: stage.to_owned(), cause: bounded_cause(cause) },
    )
}

fn kill_and_reap(child: &mut Child) -> Option<std::io::Error> {
    let kill_err = match child.kill() {
        Ok(()) => None,
        Err(error) if error.kind() == ErrorKind::InvalidInput => None,
        Err(error) => Some(error),
    };
    child.wait().err().or(kill_err)
}

fn build_command(
    store_dir: &std::path::Path,
    workspace_dir: &std::path::Path,
    tool: &str,
    project: &str,
    session: &str,
    role: &str,
) -> Option<(Command, Duration)> {
    let tail = [
        OsString::from("call"),
        OsString::from("--store"),
        store_dir.as_os_str().to_owned(),
        OsString::from("--workspace"),
        workspace_dir.as_os_str().to_owned(),
        OsString::from("--tool"),
        OsString::from(tool),
        OsString::from("--project"),
        OsString::from(project),
        OsString::from("--session"),
        OsString::from(session),
        OsString::from("--role"),
        OsString::from(role),
        OsString::from("--args-json"),
        OsString::from("-"),
    ];
    #[cfg(test)]
    if let Some(configured) = TEST_COMMAND.with(|cell| {
        cell.borrow().as_ref().map(|cmd| (cmd.program.clone(), cmd.prefix_args.clone(), cmd.envs.clone(), cmd.timeout))
    }) {
        let mut command = Command::new(configured.0);
        command.args(configured.1).args(&tail);
        for (key, value) in configured.2 {
            command.env(key, value);
        }
        return Some((command, configured.3));
    }
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").filter(|value| !value.is_empty())?;
    let mut command = Command::new(python);
    command.args(["-I", "-m", "synth_code.research_record_tools"]).args(&tail);
    Some((command, SUBPROCESS_TIMEOUT))
}

fn run_cli(
    mut command: Command,
    timeout: Duration,
    tool_name: &str,
    arguments: &str,
) -> Result<ToolDispatch> {
    command.stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null());
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => {
            eprintln!("research_record_tool_spawn_failed tool={tool_name} error={error}");
            return Ok(refused_with(
                ToolRefusalCode::ToolUnavailable,
                EffectRefusal {
                    code: "research_record_spawn_failed".to_owned(),
                    stage: tool_name.to_owned(),
                    cause: bounded_cause(&error.to_string()),
                },
            ));
        }
    };
    let Some(stdin) = child.stdin.take() else {
        let _ = kill_and_reap(&mut child);
        return Ok(record_refused("research_record_io_error", tool_name, "missing_child_stdin"));
    };
    let Some(stdout) = child.stdout.take() else {
        drop(stdin);
        let _ = kill_and_reap(&mut child);
        return Ok(record_refused("research_record_io_error", tool_name, "missing_child_stdout"));
    };
    let payload = arguments.as_bytes().to_vec();
    let writer = match std::thread::Builder::new().name("research-record-stdin".into()).spawn(move || {
        let mut pipe = stdin;
        pipe.write_all(&payload)?;
        pipe.flush()
    }) {
        Ok(handle) => handle,
        Err(error) => {
            drop(stdout);
            let _ = kill_and_reap(&mut child);
            return Ok(record_refused("research_record_io_error", tool_name, &format!("stdin_thread:{error}")));
        }
    };
    let deadline = Instant::now() + timeout;
    let outcome = match read_output(stdout, MAX_OUTPUT_BYTES, deadline) {
        Ok(Output::Complete(bytes)) => match wait_exit(&child, deadline) {
            Ok(Exit::Exited) => match child.wait() {
                Ok(status) => Ok((status, bytes)),
                Err(error) => Err(("research_record_io_error", format!("wait:{error}"))),
            },
            Ok(Exit::DeadlinePassed) => Err((
                "research_record_timeout",
                timeout_cause(tool_name, timeout),
            )),
            Err(error) => Err(("research_record_io_error", format!("wait_exit:{error}"))),
        },
        Ok(Output::Oversize) => Err((
            "research_record_output_oversize",
            format!("stdout exceeded {MAX_OUTPUT_BYTES} bytes"),
        )),
        Ok(Output::DeadlinePassed) => Err((
            "research_record_timeout",
            timeout_cause(tool_name, timeout),
        )),
        Err(error) => Err(("research_record_io_error", format!("read_output:{error}"))),
    };
    let (status, bytes) = match outcome {
        Ok(completed) => completed,
        Err((code, mut cause)) => {
            if let Some(cleanup) = kill_and_reap(&mut child) {
                cause.push_str(&format!("; cleanup_error={cleanup}"));
            }
            let _ = writer.join();
            eprintln!("research_record_tool_refused tool={tool_name} code={code} cause={cause}");
            return Ok(record_refused(code, tool_name, &cause));
        }
    };
    let write_error = match writer.join() {
        Ok(Ok(())) => None,
        Ok(Err(error)) if error.kind() == ErrorKind::BrokenPipe => None,
        Ok(Err(error)) => Some(format!("stdin_write:{error}")),
        Err(_) => Some("stdin_writer_panicked".to_owned()),
    };
    if let Ok(reply) = serde_json::from_slice::<CliReply>(&bytes) {
        if status.success() && reply.ok && reply.tool == tool_name && reply.error.is_none() {
            if let Some(result) = reply.result {
                if let Some(error) = write_error {
                    eprintln!("research_record_tool_refused tool={tool_name} code=research_record_io_error cause={error}");
                    return Ok(record_refused("research_record_io_error", tool_name, &error));
                }
                return complete(&result);
            }
        } else if !reply.ok && reply.result.is_none() {
            if let Some(error) = reply.error {
                return Ok(record_refused(&error.code, tool_name, &error.detail));
            }
        }
    }
    let cause = write_error.unwrap_or_else(|| format!("malformed_or_failed_reply exit={:?}", status.code()));
    let code = if status.success() {
        "research_record_malformed_reply"
    } else {
        "research_record_subprocess_failed"
    };
    eprintln!("research_record_tool_refused tool={tool_name} code={code} cause={cause}");
    Ok(record_refused(code, tool_name, &cause))
}

fn timeout_cause(tool_name: &str, timeout: Duration) -> String {
    if is_mutating(tool_name) {
        format!(
            "subprocess exceeded {}ms; mutation outcome in doubt; retry with the same idempotency_key",
            timeout.as_millis()
        )
    } else {
        format!("subprocess exceeded {}ms", timeout.as_millis())
    }
}

fn dispatch_tool(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if !is_tool(call.name) {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    if !crate::edition::run_offers(tx, step.run, crate::edition::EditionFeature::Subagents)? {
        return Ok(refused(ToolRefusalCode::ToolNotGranted));
    }
    if !memory::memory_enabled(tx, step.run)? {
        return Ok(refused(ToolRefusalCode::MemoryPackDisabled));
    }
    if !valid_arguments_json(call.arguments) || !is_valid_slug(step.run) || !is_valid_slug(step.actor) {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    }
    let (store, _) = match resolve_store(tx) {
        Ok(resolved) => resolved,
        Err(error) if error.kind == StoreErrorKind::UnboundWorkspace => {
            return Ok(refused(ToolRefusalCode::RunOutOfScope));
        }
        Err(error) => {
            eprintln!(
                "research_record_store_refused run={} tool={} code={} detail={}",
                step.run,
                call.name,
                error.code(),
                error.detail
            );
            return Ok(record_refused(error.code(), "store_open", &error.detail));
        }
    };
    once(tx, step, call, |_| {
        let Some((command, timeout)) = build_command(&store.dir, &store.workspace_dir, call.name, &store.project_id, step.run, step.actor) else {
            return Ok(refused_with(
                ToolRefusalCode::ToolUnavailable,
                EffectRefusal {
                    code: "provider_python_missing".to_owned(),
                    stage: call.name.to_owned(),
                    cause: "SYNTH_CODE_PROVIDER_PYTHON is not set".to_owned(),
                },
            ));
        };
        run_cli(command, timeout, call.name, call.arguments)
    })
}

pub(crate) const APPEND: LaneTool = LaneTool {
    name: "research_record_append",
    description: "Append a cited substantive entry to the durable research record. contradicts names the entry IDs this entry disproves.",
    parameters: APPEND_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const QUERY: LaneTool = LaneTool {
    name: "research_record_query",
    description: "Deterministically query research record entries across sessions within a byte budget.",
    parameters: QUERY_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const WITHDRAW: LaneTool = LaneTool {
    name: "research_record_withdraw",
    description: "Append a non-destructive withdrawal tombstone referencing an existing entry.",
    parameters: WITHDRAW_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const VERIFY_CITATIONS: LaneTool = LaneTool {
    name: "research_record_verify_citations",
    description: "Verify cited entry IDs exist, match digests, remain active, match build provenance, and match pinned artifact hashes.",
    parameters: VERIFY_CITATIONS_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const SUMMARY: LaneTool = LaneTool {
    name: "research_record_summary",
    description: "Summarize counts, sessions, and log digest for the research record.",
    parameters: SUMMARY_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const WALKTHROUGH_COMPILE_AND_FILE: LaneTool = LaneTool {
    name: "result_walkthrough_compile_and_file",
    description: "Validate, compile, render, and idempotently file a finished-result walk-through.",
    parameters: WALKTHROUGH_COMPILE_AND_FILE_SCHEMA,
    handler: dispatch_tool,
};

pub(crate) const WALKTHROUGH_READ: LaneTool = LaneTool {
    name: "result_walkthrough_read",
    description: "Reopen a persisted structured result walk-through by entry ID, digest, or document reference with SHA-256 verification.",
    parameters: WALKTHROUGH_READ_SCHEMA,
    handler: dispatch_tool,
};

const APPEND_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"required":["kind","title","claim","citations"],"properties":{"kind":{"type":"string","enum":["hypothesis","finding","decision","dead_end","standard_note","walkthrough"]},"title":{"type":"string"},"claim":{"type":"string"},"citations":{"type":"array","minItems":1,"items":{"type":"object","additionalProperties":false,"required":["run_id","artifact_ref"],"properties":{"run_id":{"type":"string"},"artifact_ref":{"type":"string"},"trial_id":{"type":["string","null"]},"revision":{"type":["string","null"]},"artifact_sha256":{"type":["string","null"]},"excerpt_hash":{"type":["string","null"]}}}},"tags":{"type":"array","items":{"type":"string"}},"entities":{"type":"array","items":{"type":"string"}},"evidence_status":{"type":["string","null"],"enum":["untested","one_run","paired","replicated",null]},"supersedes_entry_id":{"type":["string","null"]},"contradicts":{"type":"array","items":{"type":"string"}},"idempotency_key":{"type":["string","null"]},"build":{"type":"object","additionalProperties":false,"properties":{"commit_sha":{"type":["string","null"]},"wheel_sha256":{"type":["string","null"]}}}}}"#;

const QUERY_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"properties":{"session_id":{"type":["string","null"]},"exclude_session_id":{"type":["string","null"]},"all_projects":{"type":"boolean"},"kinds":{"type":"array","items":{"type":"string","enum":["hypothesis","finding","decision","dead_end","standard_note","walkthrough","withdrawal"]}},"tags":{"type":"array","items":{"type":"string"}},"entities":{"type":"array","items":{"type":"string"}},"run_ids":{"type":"array","items":{"type":"string"}},"text_query":{"type":"string"},"include_withdrawn":{"type":"boolean"},"include_superseded":{"type":"boolean"},"limit":{"type":"integer","minimum":1},"max_bytes":{"type":"integer","minimum":1},"include_brief":{"type":"boolean"},"brief_max_bytes":{"type":"integer","minimum":1}}}"#;

const WITHDRAW_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"required":["entry_id","reason"],"properties":{"entry_id":{"type":"string"},"reason":{"type":"string"},"citations":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["run_id","artifact_ref"],"properties":{"run_id":{"type":"string"},"artifact_ref":{"type":"string"},"trial_id":{"type":["string","null"]},"revision":{"type":["string","null"]},"artifact_sha256":{"type":["string","null"]},"excerpt_hash":{"type":["string","null"]}}}},"idempotency_key":{"type":["string","null"]},"build":{"type":"object","additionalProperties":false,"properties":{"commit_sha":{"type":["string","null"]},"wheel_sha256":{"type":["string","null"]}}}}}"#;

const VERIFY_CITATIONS_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"required":["cited_entry_ids"],"properties":{"cited_entry_ids":{"type":"array","items":{"type":"string"}},"expected_digests":{"type":["object","null"],"additionalProperties":{"type":"string"}},"current_build":{"type":"object","additionalProperties":false,"properties":{"commit_sha":{"type":["string","null"]},"wheel_sha256":{"type":["string","null"]}}}}}"#;

const SUMMARY_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"properties":{"all_projects":{"type":"boolean"}}}"#;

const WALKTHROUGH_COMPILE_AND_FILE_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"required":["walkthrough"],"properties":{"walkthrough":{"type":"object","additionalProperties":false,"required":["run_id","title","run_summary","metrics","key_artifacts","anomalies_or_failures","open_questions","recommended_next_action"],"properties":{"run_id":{"type":"string"},"title":{"type":"string"},"run_summary":{"type":"object","additionalProperties":false,"required":["text","citation_ref_ids"],"properties":{"text":{"type":"string"},"citation_ref_ids":{"type":"array","items":{"type":"string"},"minItems":1}}},"metrics":{"type":"array","minItems":1,"items":{"type":"object"}},"key_artifacts":{"type":"array","minItems":1,"items":{"type":"object"}},"anomalies_or_failures":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["text","citation_ref_ids"],"properties":{"text":{"type":"string"},"citation_ref_ids":{"type":"array","items":{"type":"string"},"minItems":1}}}},"anomalies_none_ref_ids":{"type":"array","items":{"type":"string"}},"ruled_out":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["text","citation_ref_ids"],"properties":{"text":{"type":"string"},"citation_ref_ids":{"type":"array","items":{"type":"string"},"minItems":1}}}},"open_questions":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["text","citation_ref_ids"],"properties":{"text":{"type":"string"},"citation_ref_ids":{"type":"array","items":{"type":"string"},"minItems":1}}}},"open_questions_none_ref_ids":{"type":"array","items":{"type":"string"}},"recommended_next_action":{"type":"object","additionalProperties":false,"required":["text","citation_ref_ids"],"properties":{"text":{"type":"string"},"citation_ref_ids":{"type":"array","items":{"type":"string"},"minItems":1}}},"evidence_status":{"type":"string","enum":["untested","one_run","paired","replicated"]},"build":{"type":"object","additionalProperties":false,"properties":{"commit_sha":{"type":["string","null"]},"wheel_sha256":{"type":["string","null"]}}},"cost_usd_micros":{"type":["integer","null"],"minimum":0},"socratic_check":{"type":["object","null"]},"source_brief_id":{"type":["string","null"]},"source_brief_proof_sha256":{"type":["string","null"]},"tags":{"type":"array","items":{"type":"string"}},"entities":{"type":"array","items":{"type":"string"}}}},"supersedes_entry_id":{"type":["string","null"]},"idempotency_key":{"type":["string","null"]},"include_markdown":{"type":"boolean"}}}"#;

const WALKTHROUGH_READ_SCHEMA: &str = r#"{"type":"object","additionalProperties":false,"properties":{"entry_id":{"type":["string","null"]},"walkthrough_digest_sha256":{"type":["string","null"]},"document_ref":{"type":["string","null"]},"all_projects":{"type":"boolean"},"include_markdown":{"type":"boolean"}}}"#;

#[cfg(test)]
#[path = "research_record_tests.rs"]
mod tests;
