//! lane:scriptlaunch (SYN-6629): Core's `script_launch` runs an agent-written Python script as a
//! confined background job, and `credential_list` finds credential names for it.
//!
//! `script_launch` is a research action with the same digest-bound owner approval as
//! `workspace_evaluate`, and the `hillclimb_launch` lifecycle: delivery
//! (`python/synth_code/script_launch.py`) snapshots the approved bytes, starts the confined
//! worker detached, and settles at once with a `started` receipt. At settle this module follows
//! the launch's own Glyph directory as the per-launch stream `<name>-<operation[:12]>` with the
//! short [`SCRIPT_LAUNCH_WINDOW_MS`] window, so Core's `finished`/`failed` monitors can be
//! created right after the receipt. Stream, job and path derive from the dispatch operation and
//! are checked against the receipt, never chosen by it.
//!
//! Credentials cross only by name: the proposal pins names and sources, the card shows whether
//! each value is present, and only delivery reads a value. No value enters the journal.
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::File,
    io::Read,
    path::{Path, PathBuf},
};

use anyhow::{Context, Result, ensure};
use engine_core::lifecycle::OperationId;
use engine_core::limits::{CREDENTIAL_LIST_NAMES_MAX, CREDENTIAL_LIST_PATHS_MAX, SCRIPT_LAUNCH_CREDENTIALS_MAX, SCRIPT_LAUNCH_DOTENV_BYTES_MAX, SCRIPT_LAUNCH_INPUTS_MAX, SCRIPT_LAUNCH_PACKAGE_CHARS_MAX, SCRIPT_LAUNCH_PACKAGES_MAX, SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX, SCRIPT_LAUNCH_WINDOW_MS};
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::{json, value::RawValue};
use sha2::{Digest, Sha256};

use crate::{
    domain_refusal::DomainRefusalCode,
    effect_delivery::ProposalOrigin,
    effect_refusal::EffectRefusal,
    files::Action,
    journal::ProposalInput,
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, effect_id, refused_with},
};

pub(crate) const TOOL: &str = "script_launch";
pub(crate) const CREDENTIAL_LIST: &str = "credential_list";
const PACK: &str = "script";
const VERB: &str = "launch";
const STAGE: &str = "launch";
const SCRIPT_BYTES_MAX: u64 = 8_388_608;
const NAME_CHARS_MAX: usize = 32;
const CREDENTIAL_CHARS_MAX: usize = 64;
const STREAM_SUFFIX_HEX: usize = 12;

pub(crate) const DESCRIPTION: &str = "Request owner approval to run an agent-written Python script as a confined background job. Write the script (and any input files) in the workspace first and pass each workspace-relative path with its exact SHA-256 from read_file; the approved bytes are snapshotted, never the live files. The script runs with Synth Code's Python (it can import synth_code.glyph_progress and synth_glyph), reads only its snapshot, writes only its Glyph directory (env SYNTH_CODE_GLYPH_DIR, run id env SYNTH_CODE_SCRIPT_RUN; OptimizerRun.launched(workload), dspy_callback.CompilationTrace(program=...) and gepa_ai_trace.OptimizationTrace(target=..., lever=..., valset_ids=...) adopt both when given no path) and its output directory (env SYNTH_CODE_OUTPUT_DIR, size-capped), and has a clean environment. Set network true only when the script itself must call an API. For API keys, call credential_list and pass names with their source; never read credential files with read_file. packages lists PyPI pins (name with optional ==, >= or < versions, e.g. \"dspy==3.5.1\"; no URLs, paths, extras or flags): the worker installs them on the host into a cached environment before the script starts, whatever network says. timeout_seconds is at most 1800. For short jobs, call script_result directly with the receipt stream. Do not create monitors for completed work. Only if the job is still running and you need a later wake, use monitor_create for missing finished and failed conditions on the receipt Glyph stream (on_commit, after_fire, run_scoped). Read script_result after the wake.";

pub(crate) const SCHEMA: &str = r#"{"type":"object","properties":{"name":{"type":"string","pattern":"^[a-z0-9][a-z0-9-]{0,31}$"},"script":{"type":"string"},"script_sha256":{"type":"string"},"inputs":{"type":"array","items":{"type":"object","properties":{"path":{"type":"string"},"sha256":{"type":"string"}},"required":["path","sha256"],"additionalProperties":false}},"timeout_seconds":{"type":"integer","minimum":1},"network":{"type":"boolean"},"credentials":{"type":"array","items":{"type":"object","properties":{"name":{"type":"string"},"source":{"anyOf":[{"type":"object","properties":{"type":{"type":"string","enum":["env"]}},"required":["type"],"additionalProperties":false},{"type":"object","properties":{"type":{"type":"string","enum":["dotenv"]},"path":{"type":"string"}},"required":["type","path"],"additionalProperties":false}]}},"required":["name","source"],"additionalProperties":false}},"packages":{"type":"array","items":{"type":"string"}}},"required":["name","script","script_sha256","inputs","timeout_seconds","network","credentials","packages"],"additionalProperties":false}"#;

pub(crate) const CREDENTIAL_LIST_DESCRIPTION: &str = "List credential NAMES available to script_launch, never values: provider-style variables (*_API_KEY, *_TOKEN, *_SECRET, *_BASE_URL) in the Synth Code daemon environment, every variable in the workspace root's .env and .env.* files (found automatically), and every variable in each extra absolute dotenv path you pass. Never use read_file on credential or .env files; pass the names and their source to script_launch.";
pub(crate) const CREDENTIAL_LIST_SCHEMA: &str = r#"{"type":"object","properties":{"dotenv_paths":{"type":"array","items":{"type":"string"}}},"additionalProperties":false}"#;

const SYSTEM_NAMES: [&str; 21] = [
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "PWD", "OLDPWD", "TMPDIR", "TEMP", "TMP", "TERM", "LANG",
    "LANGUAGE", "LC_ALL", "LC_CTYPE", "TZ", "DISPLAY", "EDITOR", "VISUAL", "PAGER", "SSH_AUTH_SOCK",
];
const RESERVED_PREFIXES: [&str; 6] = ["SYNTH_CODE_", "PYTHON", "LD_", "DYLD_", "LC_", "XDG_"];
const PROVIDER_SUFFIXES: [&str; 4] = ["_API_KEY", "_TOKEN", "_SECRET", "_BASE_URL"];

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Input {
    path: String,
    sha256: String,
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
enum CredentialSource {
    Env,
    Dotenv { path: PathBuf },
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct CredentialRef {
    name: String,
    source: CredentialSource,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct ScriptArgs {
    name: String,
    script: String,
    script_sha256: String,
    inputs: Vec<Input>,
    timeout_seconds: u64,
    network: bool,
    credentials: Vec<CredentialRef>,
    packages: Vec<String>,
}

fn refusal(code: &str, cause: impl Into<String>) -> EffectRefusal {
    EffectRefusal { code: code.to_owned(), stage: STAGE.to_owned(), cause: cause.into() }
}

fn invalid(cause: &str) -> EffectRefusal {
    refusal("script_arguments_invalid", cause)
}

fn launch_name(name: &str) -> bool {
    let mut bytes = name.bytes();
    name.len() <= NAME_CHARS_MAX
        && bytes.next().is_some_and(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
        && bytes.all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

fn relative_path(path: &str) -> bool {
    !path.is_empty()
        && !path.starts_with('/')
        && !path.contains(['\\', '\0'])
        && path.split('/').all(|part| !matches!(part, "" | "." | ".."))
}

fn hex64(input: &str) -> bool {
    input.len() == 64 && input.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

/// `None` when `name` may carry a credential; otherwise the typed refusal code.
pub(crate) fn credential_name_refusal(name: &str) -> Option<&'static str> {
    let mut bytes = name.bytes();
    let shaped = name.len() <= CREDENTIAL_CHARS_MAX
        && bytes.next().is_some_and(|b| b.is_ascii_uppercase())
        && bytes.all(|b| b.is_ascii_uppercase() || b.is_ascii_digit() || b == b'_');
    if !shaped {
        return Some("credential_name_invalid");
    }
    if SYSTEM_NAMES.contains(&name) || RESERVED_PREFIXES.iter().any(|prefix| name.starts_with(prefix)) {
        return Some("credential_name_refused");
    }
    None
}


/// A PEP 508 project name with optional `==`/`>=`/`<` pins; no URLs, paths, extras or flags.
fn package_requirement(requirement: &str) -> bool {
    let name_end = requirement.find(['=', '>', '<']).unwrap_or(requirement.len());
    let (name, specifiers) = requirement.split_at(name_end);
    let name_ok = !name.is_empty()
        && name.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
        && name.bytes().next().is_some_and(|b| b.is_ascii_alphanumeric())
        && name.bytes().last().is_some_and(|b| b.is_ascii_alphanumeric());
    name_ok
        && requirement.len() <= SCRIPT_LAUNCH_PACKAGE_CHARS_MAX
        && (specifiers.is_empty()
            || specifiers.split(',').all(|clause| {
                let version = ["==", ">=", "<"].iter().find_map(|op| clause.strip_prefix(op));
                version.is_some_and(|v| {
                    !v.is_empty() && v.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'*' | b'+' | b'!'))
                })
            }))
}

fn read_bounded(path: &Path, maximum: u64) -> Result<Vec<u8>> {
    let file = File::open(path)?;
    ensure!(file.metadata()?.is_file(), "regular_file_required");
    let mut data = Vec::new();
    file.take(maximum + 1).read_to_end(&mut data)?;
    ensure!(data.len() as u64 <= maximum, "file_too_large");
    Ok(data)
}

/// Each variable a dotenv file defines and whether its value is non-empty. Values are dropped.
fn dotenv_presence(path: &Path) -> Result<BTreeMap<String, bool>> {
    let data = read_bounded(path, SCRIPT_LAUNCH_DOTENV_BYTES_MAX as u64)?;
    let text = String::from_utf8_lossy(&data);
    let mut names = BTreeMap::new();
    for line in text.lines() {
        let line = line.trim_start();
        let line = line.strip_prefix("export ").unwrap_or(line);
        if line.starts_with('#') {
            continue;
        }
        let Some((name, value)) = line.split_once('=') else { continue };
        let name = name.trim();
        let mut bytes = name.bytes();
        let valid = bytes.next().is_some_and(|b| b.is_ascii_alphabetic() || b == b'_')
            && bytes.all(|b| b.is_ascii_alphanumeric() || b == b'_');
        if valid {
            let value = value.trim();
            let unquoted = value.trim_matches(|c| c == '"' || c == '\'');
            names.insert(name.to_owned(), !unquoted.is_empty());
        }
    }
    Ok(names)
}

/// The arguments this launch pins, or the typed refusal the call gets before any card.
fn validated(raw: &str, workspace: &Path) -> Result<ScriptArgs, EffectRefusal> {
    let args: ScriptArgs = serde_json::from_str(raw).map_err(|error| invalid(&format!("schema: {error}")))?;
    if !launch_name(&args.name) {
        return Err(invalid("name_pattern"));
    }
    if !relative_path(&args.script) || !args.script.ends_with(".py") || !hex64(&args.script_sha256) {
        return Err(invalid("script_path_or_sha256"));
    }
    if args.inputs.len() > SCRIPT_LAUNCH_INPUTS_MAX {
        return Err(invalid("inputs_count"));
    }
    let mut paths = BTreeSet::from([args.script.as_str()]);
    for input in &args.inputs {
        if !relative_path(&input.path) || !hex64(&input.sha256) || !paths.insert(input.path.as_str()) {
            return Err(invalid("input_path_or_sha256"));
        }
    }
    if !(1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&args.timeout_seconds) {
        return Err(invalid("timeout_seconds"));
    }
    if args.credentials.len() > SCRIPT_LAUNCH_CREDENTIALS_MAX {
        return Err(invalid("credentials_count"));
    }
    let mut names = BTreeSet::new();
    for credential in &args.credentials {
        if let Some(code) = credential_name_refusal(&credential.name) {
            return Err(refusal(code, credential.name.clone()));
        }
        if let CredentialSource::Dotenv { path } = &credential.source
            && !path.is_absolute()
        {
            return Err(invalid("dotenv_path_absolute"));
        }
        if !names.insert(credential.name.as_str()) {
            return Err(invalid("duplicate_credential"));
        }
    }
    if args.packages.len() > SCRIPT_LAUNCH_PACKAGES_MAX || !args.packages.iter().all(|p| package_requirement(p)) {
        return Err(invalid("package_requirement"));
    }
    // Delivery refuses a repeated pin too (script_launch.py), so no card shows an unlaunchable set.
    if args.packages.iter().collect::<BTreeSet<_>>().len() != args.packages.len() {
        return Err(invalid("duplicate_package"));
    }
    // The card pins bytes the owner can read now; delivery checks them again as it snapshots.
    let script = read_bounded(&workspace.join(&args.script), SCRIPT_BYTES_MAX)
        .map_err(|error| refusal("script_input_unreadable", format!("{}: {error}", args.script)))?;
    if format!("{:x}", Sha256::digest(&script)) != args.script_sha256 {
        return Err(refusal("script_input_revision_changed", args.script.clone()));
    }
    if let Some(refused) = crate::hidden_text::in_script(&args.script, &String::from_utf8_lossy(&script)) {
        return Err(refused);
    }
    for input in &args.inputs {
        let bytes = read_bounded(&workspace.join(&input.path), SCRIPT_BYTES_MAX)
            .map_err(|error| refusal("script_input_unreadable", format!("{}: {error}", input.path)))?;
        if format!("{:x}", Sha256::digest(&bytes)) != input.sha256 {
            return Err(refusal("script_input_revision_changed", input.path.clone()));
        }
    }
    Ok(args)
}

/// Whether each credential's value is present where the launch names it: the card's only view.
fn presence(args: &ScriptArgs) -> BTreeMap<&str, &'static str> {
    let mut files: BTreeMap<&Path, BTreeMap<String, bool>> = BTreeMap::new();
    args.credentials
        .iter()
        .map(|credential| {
            let present = match &credential.source {
                CredentialSource::Env => std::env::var_os(&credential.name).is_some_and(|v| !v.is_empty()),
                CredentialSource::Dotenv { path } => files
                    .entry(path)
                    .or_insert_with(|| dotenv_presence(path).unwrap_or_default())
                    .get(&credential.name)
                    .copied()
                    .unwrap_or(false),
            };
            (credential.name.as_str(), if present { "present" } else { "missing" })
        })
        .collect()
}

/// A launch naming a credential its source does not hold, refused before it reaches the owner:
/// the worker could only fail, so the card would cost an approval for nothing
/// (dspy-live-1209b: a relaunch switched a dotenv credential to `env`, where it was unset).
/// The cause names each missing credential and its source, never a value.
fn missing_credentials(args: &ScriptArgs, presence: &BTreeMap<&str, &'static str>) -> Option<EffectRefusal> {
    let missing: Vec<String> = args
        .credentials
        .iter()
        .filter(|credential| presence.get(credential.name.as_str()) != Some(&"present"))
        .map(|credential| match &credential.source {
            CredentialSource::Env => format!("{} (env: not set in the runtime's environment)", credential.name),
            CredentialSource::Dotenv { path } => format!("{} (dotenv {}: not in that file)", credential.name, path.display()),
        })
        .collect();
    (!missing.is_empty()).then(|| {
        refusal(
            "script_credential_missing",
            format!(
                "{}. Call {CREDENTIAL_LIST} to see where each name is set and name that source.",
                missing.join("; ")
            ),
        )
    })
}

/// Whether the script of a stored card gets the network, or packages that come over it.
pub(crate) fn uses_network(body: &str) -> Result<bool> {
    #[derive(Deserialize)]
    struct Stored {
        arguments: ScriptArgs,
    }
    let Stored { arguments } = serde_json::from_str(body)?;
    Ok(arguments.network || !arguments.packages.is_empty())
}

pub(crate) fn propose(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
    let args = match validated(call.arguments, Path::new(&workspace)) {
        Ok(args) => args,
        Err(refused) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refused)),
    };
    if (args.network || !args.packages.is_empty())
        && let Some(refused) = crate::command_run::network_closed(Some(Path::new(&workspace)))
    {
        return Ok(refused_with(ToolRefusalCode::Domain(DomainRefusalCode::NetworkClosed), refused));
    }
    let presence = presence(&args);
    if let Some(refused) = missing_credentials(&args, &presence) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refused));
    }
    let state = crate::research_actions::state_directory(tx)?;
    let scope = crate::research_actions::scope_digest(&workspace, &state, step.run, PACK)?;
    let id = effect_id(step.identity, step.step, call.call_id);
    let body = json!({
        "pack": PACK, "verb": VERB, "approval": "native_approval", "scope": scope,
        "arguments": args, "presence": presence,
    });
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::ScriptLaunch,
            before: None,
            effect: format!("pack-call-{}", &id[..32]),
            name: format!("{PACK}-{VERB}-{}.json", &id[..32]),
            content: serde_json::to_string_pretty(&body)?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

/// The stream one dispatch registers: the launch name and the operation's first hex digits.
#[cfg(test)]
pub(crate) fn stream_id(name: &str, operation: &OperationId) -> String {
    format!("{name}-{}", &operation.0[..STREAM_SUFFIX_HEX])
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Started {
    effect: String,
    status: String,
    job: String,
    stream: String,
    window_ms: u64,
    run_id: String,
}

/// At settle: check the started receipt against the dispatch and follow its Glyph directory.
pub(crate) fn record_launch(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    operation: &OperationId,
    output: &RawValue,
) -> Result<()> {
    let started: Started = serde_json::from_str(output.get()).context("script_launch_receipt_invalid")?;
    let name = started.stream.strip_suffix(&format!("-{}", &operation.0[..STREAM_SUFFIX_HEX]));
    ensure!(
        started.effect == effect
            && started.status == "started"
            && started.job == operation.0
            && started.window_ms == SCRIPT_LAUNCH_WINDOW_MS
            && started.run_id.len() == 36
            && name.is_some_and(launch_name),
        "script_launch_receipt_invalid"
    );
    let glyph = crate::research_actions::mounted_glyph_path(&crate::research_actions::state_directory(tx)?, operation)?;
    crate::glyph_bridge::register_op::follow_launched(tx, run, &started.stream, &glyph, SCRIPT_LAUNCH_WINDOW_MS)?;
    let cause: i64 = tx
        .query_row(
            "SELECT origin_seq FROM effect_delivery WHERE run=?1 AND id=?2",
            rusqlite::params![run, effect],
            |row| row.get(0),
        )
        .context("script_launch_effect_missing")?;
    crate::surface::native::record_script_launch(
        tx,
        run,
        cause,
        crate::surface::native::ScriptLaunchBinding {
            effect,
            operation_id: &operation.0,
            run_id: &started.run_id,
            stream: &started.stream,
            window_ms: started.window_ms,
        },
    )?;
    Ok(())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ListArgs {
    /// Extra absolute dotenv files beyond the workspace root's, which are always listed.
    #[serde(default)]
    dotenv_paths: Vec<PathBuf>,
}

/// The dotenv files `credential_list` finds without being told: regular `.env` and `.env.*`
/// files at the workspace root (no symlinks, no subdirectories), sorted, at most
/// `CREDENTIAL_LIST_PATHS_MAX`. Core has no directory listing, so this is how it finds a
/// project's credentials by name.
fn workspace_dotenvs(workspace: &Path) -> Vec<PathBuf> {
    let Ok(entries) = std::fs::read_dir(workspace) else { return Vec::new() };
    let mut found: Vec<PathBuf> = entries
        .filter_map(|entry| entry.ok())
        .filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_file()))
        .filter(|entry| entry.file_name().to_str().is_some_and(|name| name == ".env" || name.starts_with(".env.")))
        .map(|entry| entry.path())
        .collect();
    found.sort();
    found.truncate(CREDENTIAL_LIST_PATHS_MAX);
    found
}

fn capped(mut names: Vec<String>) -> serde_json::Value {
    let omitted = names.len().saturating_sub(CREDENTIAL_LIST_NAMES_MAX);
    names.truncate(CREDENTIAL_LIST_NAMES_MAX);
    json!({"names": names, "omitted": omitted})
}

/// `credential_list`: names and where they were found, never values or prefixes.
pub(crate) fn credential_list(tx: &Transaction, arguments: &str) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<ListArgs>(arguments) else {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, invalid("dotenv_paths")));
    };
    if args.dotenv_paths.len() > CREDENTIAL_LIST_PATHS_MAX || !args.dotenv_paths.iter().all(|p| p.is_absolute()) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, invalid("dotenv_paths_absolute")));
    }
    let workspace: String = tx.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0))?;
    let found = workspace_dotenvs(Path::new(&workspace));
    let mut paths: Vec<(PathBuf, bool)> = found.iter().map(|path| (path.clone(), true)).collect();
    paths.extend(args.dotenv_paths.into_iter().filter(|path| !found.contains(path)).map(|path| (path, false)));
    let mut env: Vec<String> = std::env::vars_os()
        .filter_map(|(name, _)| name.into_string().ok())
        .filter(|name| PROVIDER_SUFFIXES.iter().any(|suffix| name.ends_with(suffix)))
        .filter(|name| credential_name_refusal(name).is_none())
        .collect();
    env.sort();
    let dotenv: Vec<serde_json::Value> = paths
        .iter()
        .map(|(path, workspace)| match dotenv_presence(path) {
            Ok(names) => json!({"path": path, "workspace": workspace, "source": {"type": "dotenv", "path": path},
                "found": capped(names.into_keys().collect())}),
            Err(error) => json!({"path": path, "workspace": workspace,
                "refusal": {"code": "dotenv_unreadable", "cause": format!("{error}")}}),
        })
        .collect();
    complete(&json!({"env": {"source": {"type": "env"}, "found": capped(env)}, "dotenv": dotenv}))
}
