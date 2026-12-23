// Core read-only plugin host.
use std::{io::Write, os::unix::process::CommandExt, path::Path, process::{Command, Stdio}, time::{Duration, Instant}};
use anyhow::{Result, anyhow, ensure};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json, value::RawValue};
use crate::child_deadline::{Exit, Output, read_output, wait_exit};
use crate::tool_registry::FunctionTool;

pub(crate) const DISCOVER: &str = "plugin_discover";
pub(crate) const READ: &str = "plugin_read";

pub(crate) fn definitions() -> Result<[FunctionTool; 2]> {
    Ok([
        FunctionTool {
            kind: "function", name: DISCOVER, strict: true,
            description: "Discover installed plugins with confined read-only tools. Each result supplies the exact source_path value required by plugin_read, or null for a tool with no workspace input.",
            parameters: serde_json::from_str(r#"{"type":"object","properties":{"query":{"type":"string"}},"required":["query"],"additionalProperties":false}"#)?,
        },
        FunctionTool {
            kind: "function", name: READ, strict: true,
            description: "Request owner approval for an exact read-only tool. Copy package, tool, install_identity, revision, and source_path from plugin_discover. Pass source_path as null when discovery returned null.",
            parameters: serde_json::from_str(r#"{"type":"object","properties":{"package":{"type":"string"},"tool":{"type":"string"},"install_identity":{"type":"string"},"revision":{"type":"string"},"source_path":{"type":["string","null"],"description":"Copy the exact source_path from plugin_discover."}},"required":["package","tool","install_identity","revision","source_path"],"additionalProperties":false}"#)?,
        },
    ])
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Discover {
    pub(crate) query: String,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Read {
    pub(crate) package: String,
    pub(crate) tool: String,
    install_identity: String,
    revision: String,
    #[serde(default, skip_serializing_if = "Option::is_none", deserialize_with = "present_source_path")]
    source_path: Option<Option<String>>,
    // Older pending journal requests used a JSON object string.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    arguments_json: Option<String>,
}

fn present_source_path<'de, D: serde::Deserializer<'de>>(deserializer: D) -> std::result::Result<Option<Option<String>>, D::Error> {
    Option::<String>::deserialize(deserializer).map(Some)
}

/// The tool row's target: `discover <query>` or `<package> · read · <file>` (no ids, no JSON).
pub(crate) fn transcript_target(name: &str, arguments: &str) -> String {
    match name {
        DISCOVER => match serde_json::from_str::<Discover>(arguments) {
            Ok(discover) => format!("discover {}", discover.query),
            Err(_) => name.to_owned(),
        },
        READ => match serde_json::from_str::<Read>(arguments) {
            Ok(read) => match read.source_path.flatten() {
                Some(file) => format!("{} · read · {file}", read.package),
                None => format!("{} · read", read.package),
            },
            Err(_) => name.to_owned(),
        },
        _ => name.to_owned(),
    }
}

impl Read {
    pub(crate) fn valid(&self) -> bool {
        identifier(&self.package) && identifier(&self.tool)
            && digest(&self.install_identity) && digest(&self.revision)
            && self.arguments().is_ok_and(|args| args.get().starts_with('{'))
    }

    pub(crate) fn arguments(&self) -> Result<Box<RawValue>> {
        let arguments: Value = match (&self.source_path, &self.arguments_json) {
            (Some(None), None) => json!({}),
            (Some(Some(path)), None) if path.len() <= 512 => json!({"source_path": path}),
            (None, Some(arguments)) if arguments.len() <= 8 * 1024 => serde_json::from_str(arguments)?,
            _ => return Err(anyhow!("plugin_arguments_invalid")),
        };
        Ok(serde_json::value::to_raw_value(&arguments)?)
    }

    pub(crate) fn matches(&self, binding: &Binding) -> bool {
        self.package == binding.package && self.tool == binding.tool
            && self.install_identity == binding.install_identity && self.revision == binding.revision
    }
}

fn identifier(value: &str) -> bool {
    !value.is_empty() && value.len() <= 128
        && value.bytes().all(|byte| byte.is_ascii_alphanumeric() || b"._:-".contains(&byte))
}

fn digest(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
}

#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize)]
pub(crate) struct Binding {
    pub(crate) package: String,
    pub(crate) install_identity: String,
    pub(crate) revision: String,
    pub(crate) tool: String,
    pub(crate) read_scope: Vec<String>,
}

impl Binding {
    pub(crate) fn allows_arguments(&self, arguments: &RawValue) -> bool {
        let Ok(Value::Object(values)) = serde_json::from_str(arguments.get()) else {
            return false;
        };
        match self.read_scope.as_slice() {
            [] => values.is_empty(),
            [path] => values.len() == 1 && values.get("source_path").and_then(Value::as_str) == Some(path.as_str()),
            _ => false,
        }
    }

    fn valid(&self) -> bool {
        identifier(&self.package) && identifier(&self.tool)
            && digest(&self.install_identity) && digest(&self.revision)
            && self.read_scope.len() <= 1
            && self.read_scope.iter().all(|path| {
                path.len() <= 512 && !path.chars().any(char::is_control)
                    && crate::files::validate_target(path, crate::domain_refusal::DomainRefusalCode::InvalidTarget, None).is_ok()
                    && crate::credential_files::credential_file(path).is_none()
            })
    }
}

#[derive(Debug, Deserialize, Serialize)]
pub(crate) struct Tool {
    #[serde(flatten)]
    pub(crate) binding: Binding,
    description: String,
}

impl Tool {
    pub(crate) fn discovery_output(&self) -> Value {
        json!({
            "package": self.binding.package,
            "tool": self.binding.tool,
            "install_identity": self.binding.install_identity,
            "revision": self.binding.revision,
            "read_scope": self.binding.read_scope,
            "source_path": self.binding.read_scope.first(),
            "description": self.description,
        })
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Catalog {
    ok: bool,
    tools: Vec<Tool>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Body {
    pub(crate) workspace: String,
    pub(crate) binding: Binding,
    pub(crate) arguments: Box<RawValue>,
    pub(crate) summary: Value,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CallReply {
    ok: bool,
    binding: Binding,
    output: Box<RawValue>,
}

pub(crate) fn discover(workspace: &Path, run: &str, query: &str) -> Result<Vec<Tool>> {
    let bytes = invoke(workspace, &json!({
        "op": "discover", "workspace": workspace, "run": run, "role": "core", "query": query,
    }))?;
    parse_catalog(&bytes)
}

fn parse_catalog(bytes: &[u8]) -> Result<Vec<Tool>> {
    let catalog: Catalog = serde_json::from_slice(bytes).map_err(|_| anyhow!("plugin_host_reply_invalid"))?;
    ensure!(catalog.ok && catalog.tools.len() <= 32, "plugin_catalog_refused");
    let mut seen = std::collections::HashSet::new();
    let mut tools = Vec::new();
    for tool in catalog.tools {
        if tool.binding.valid() && tool.description.len() <= 512 {
            ensure!(seen.insert((tool.binding.package.clone(), tool.binding.tool.clone())), "plugin_catalog_ambiguous");
            tools.push(tool);
        }
    }
    Ok(tools)
}

pub(crate) fn deliver(run: &str, body: &str) -> Result<Box<RawValue>> {
    let body: Body = serde_json::from_str(body).map_err(|_| anyhow!("plugin_approval_invalid"))?;
    ensure!(body.binding.valid() && body.binding.allows_arguments(&body.arguments), "plugin_approval_invalid");
    let bytes = invoke(Path::new(&body.workspace), &json!({
        "op": "call", "workspace": body.workspace, "run": run, "role": "core",
        "binding": body.binding, "arguments": body.arguments,
    }))?;
    parse_result(&bytes, &body.binding)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct FailedCall {
    ok: bool,
    code: String,
}

fn parse_result(bytes: &[u8], approved: &Binding) -> Result<Box<RawValue>> {
    if let Ok(failure) = serde_json::from_slice::<FailedCall>(bytes)
        && !failure.ok && failure.code == "plugin_grant_revoked"
    {
        return Err(crate::domain_refusal::DomainRefusalCode::PluginGrantRevoked
            .required(None, "active_plugin_binding_matches").into());
    }
    let reply: CallReply = serde_json::from_slice(bytes).map_err(|_| anyhow!("plugin_dispatch_refused"))?;
    ensure!(reply.ok && &reply.binding == approved, "plugin_binding_changed");
    Ok(reply.output)
}

fn invoke(workspace: &Path, request: &Value) -> Result<Vec<u8>> {
    ensure!(workspace.is_absolute(), "plugin_workspace_invalid");
    let python = std::env::var_os("SYNTH_CODE_PROVIDER_PYTHON").ok_or_else(|| anyhow!("plugin_host_unavailable"))?;
    ensure!(Path::new(&python).is_absolute(), "plugin_host_unavailable");
    let request = serde_json::to_vec(request)?;
    ensure!(request.len() <= 16 * 1024, "plugin_request_too_large");
    let mut command = Command::new(python);
    command.args(["-I", "-m", "synth_code.core_plugin_host"])
        .env_clear()
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    // The person's approvals of this project's packages lie in one of these two.
    for name in ["HOME", "SYNTH_CODE_HOME"] {
        if let Some(home) = std::env::var_os(name) {
            command.env(name, home);
        }
    }
    if let Some(temp) = std::env::var_os("TMPDIR").filter(|temp| Path::new(temp).is_absolute()) {
        command.env("TMPDIR", temp);
    }
    let mut child = command.process_group(0).spawn().map_err(|_| anyhow!("plugin_host_unavailable"))?;
    let deadline = Instant::now() + Duration::from_secs(15);
    let reply = (|| -> Result<_> {
        let mut input = child.stdin.take().ok_or_else(|| anyhow!("plugin_host_unavailable"))?;
        let (written, complete) = std::sync::mpsc::sync_channel(1);
        std::thread::Builder::new().name("plugin-host-input".into()).spawn(move || {
            let result = input.write_all(&request);
            drop(input);
            let _ = written.send(result);
        })?;
        let stdout = child.stdout.take().ok_or_else(|| anyhow!("plugin_host_unavailable"))?;
        let Output::Complete(bytes) = read_output(stdout, 64 * 1024, deadline)? else {
            return Err(anyhow!("plugin_host_reply_unavailable"));
        };
        ensure!(matches!(wait_exit(&child, deadline)?, Exit::Exited), "plugin_host_timeout");
        ensure!(matches!(complete.recv_timeout(deadline.saturating_duration_since(Instant::now())), Ok(Ok(()))), "plugin_host_input_failed");
        Ok(bytes)
    })();
    if reply.is_err() {
        if let Ok(pid) = i32::try_from(child.id()) {
            // SAFETY: the unreaped child is the leader of its own process group.
            unsafe { libc::kill(-pid, libc::SIGKILL) };
        }
    }
    let exit = child.wait().map_err(|_| anyhow!("plugin_host_failed"))?;
    ensure!(exit.success(), "plugin_host_failed");
    reply.map_err(|_| anyhow!("plugin_host_failed"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn catalog_accepts_exact_flattened_bindings_and_rejects_ambiguous_tools() -> Result<()> {
        let tool = json!({
            "package": "tables",
            "install_identity": "a".repeat(64),
            "revision": "b".repeat(64),
            "tool": "summarize",
            "read_scope": ["tables/data.json"],
            "description": "Summarize a table",
        });
        let encoded = serde_json::to_vec(&json!({"ok": true, "tools": [tool]}))?;
        let tools = parse_catalog(&encoded)?;
        assert_eq!(tools.len(), 1);
        assert_eq!(tools[0].binding.read_scope, ["tables/data.json"]);
        let duplicate = serde_json::to_vec(&json!({"ok": true, "tools": [tool, tool]}))?;
        assert!(parse_catalog(&duplicate).is_err());
        Ok(())
    }

    #[test]
    fn plugin_grant_revocation_is_typed_on_live_and_replayed_refusals() -> Result<()> {
        let approved = Binding {
            package: "tables".into(), install_identity: "a".repeat(64), revision: "b".repeat(64),
            tool: "summarize".into(), read_scope: vec!["tables/data.json".into()],
        };
        let Err(failure) = parse_result(br#"{"ok":false,"code":"plugin_grant_revoked"}"#, &approved)
        else {
            anyhow::bail!("revoked plugin result must fail closed");
        };
        let replay = crate::effect_refusal::refused_error(&failure.to_string());
        for error in [failure, replay] {
            let refusal = error
                .downcast_ref::<crate::fault::Refusal>()
                .ok_or_else(|| anyhow::anyhow!("typed revocation"))?;
            assert!(!refusal.retryable);
            let code = crate::tool_registry::effect_refusal_code(&error);
            assert_eq!(serde_json::to_value(code)?, "plugin_grant_revoked");
        }
        Ok(())
    }

    #[test]
    fn plugin_read_null_source_survives_journal_round_trip() -> Result<()> {
        let request = json!({
            "package": "tables", "tool": "summarize",
            "install_identity": "a".repeat(64), "revision": "b".repeat(64),
            "source_path": null,
        });
        let read: Read = serde_json::from_value(request.clone())?;
        assert!(read.valid());
        assert_eq!(serde_json::to_value(&read)?, request);
        assert_eq!(read.arguments()?.get(), "{}");
        let tool: Tool = serde_json::from_value(json!({
            "package": "tables", "tool": "summarize",
            "install_identity": "a".repeat(64), "revision": "b".repeat(64),
            "read_scope": [], "description": "Read sealed data",
        }))?;
        assert_eq!(tool.discovery_output().get("source_path"), Some(&Value::Null));
        assert!(tool.binding.allows_arguments(&read.arguments()?));
        Ok(())
    }

    #[test]
    fn plugin_scope_and_identity_must_match_approval() -> Result<()> {
        let approved = Binding {
            package: "tables".into(), install_identity: "a".repeat(64), revision: "b".repeat(64),
            tool: "summarize".into(), read_scope: vec!["tables/data.json".into()],
        };
        assert!(approved.valid());
        assert!(approved.allows_arguments(&serde_json::value::to_raw_value(&json!({"source_path": "tables/data.json"}))?));
        assert!(!approved.allows_arguments(&serde_json::value::to_raw_value(&json!({"source_path": "tables/elsewhere.json"}))?));
        let mut changed = approved.clone();
        changed.read_scope = vec!["../other.json".to_owned()];
        assert!(!changed.valid());
        let reply = |binding: &Binding| serde_json::to_vec(&json!({"ok": true, "binding": binding, "output": 3}));
        assert!(parse_result(&reply(&changed)?, &approved).is_err());
        changed = approved.clone();
        changed.install_identity = "c".repeat(64);
        assert!(parse_result(&reply(&changed)?, &approved).is_err());
        assert_eq!(parse_result(&reply(&approved)?, &approved)?.get(), "3");
        Ok(())
    }
}
