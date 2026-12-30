//! SYN-6712 (slice 1): Core's `command_run` proposes one shell command on an approval card.
//!
//! The card body is the effect's content, so the effect digest (`effect_delivery` intent
//! digest) binds every field the owner sees: the exact command, cwd, timeout, writable paths
//! and network setting. Approving with any other digest is refused
//! (`DomainRefusalCode::ApprovalDigestConflict`, `effect_delivery::approve`).
//!
//! Owner decisions (2026-12-10): writes only inside the workspace and only at the paths the card
//! names; binaries outside the workspace may run; network off unless the card says `on`, or
//! `listed` for the listed sites.
//! Owner decision (2026-12-11): a read-only command (`writes` empty, `network` off) needs no
//! card in either edition. The step loop approves it as actor `read_only_command`
//! ([`execute_read_only_in_turn`]) and it runs under the same confinement, which refuses
//! credential reads and every write but its private temp dir. Any other command still waits
//! for the owner.
//!
//! Execution (slice 2): delivery of an approved `Action::CommandRun` uses the research retained
//! effect root (`<state>/research-effects/<operation>`) and the Python adapter
//! `synth_code.command_launch` (`research_actions::deliver`), which re-reads the approved card
//! from the runtime, confines it (`script_sandbox::command_run_argv`: seatbelt / Bubblewrap,
//! reads anything but the user's credential locations, writes only the card's `writes` plus a
//! private temp dir, network per the card) and starts `command_supervisor` detached; the
//! supervisor owns the process group, kills it at the timeout and writes `exit.json`. The settle
//! checks the `started` receipt and follows the job's Glyph directory ([`record_started`]); the
//! supervisor's terminal row is the completion wake (slice 3).
use std::{
    collections::{BTreeMap, BTreeSet},
    io::Read,
    path::{Path, PathBuf},
};

use anyhow::{Context, Result, ensure};
use engine_core::limits::{SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX, SCRIPT_LAUNCH_WINDOW_MS};
use rusqlite::{OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;

use crate::{
    credential_read::Recipient,
    domain_refusal::DomainRefusalCode,
    effect_delivery::ProposalOrigin,
    effect_refusal::{EffectRefusal, bounded_cause},
    extra_folder::ExtraFolder,
    files::Action,
    journal::ProposalInput,
    tool_registry::{StepContext, ToolCall, ToolDispatch, ToolRefusalCode, effect_id, refused, refused_with},
};

pub(crate) const TOOL: &str = "command_run";
/// Code constant, not an env flag: Core is offered the tool on both editions (owner, 12-10).
pub(crate) const ADVERTISED: bool = true;
/// The file authority never writes a command effect; the command launcher delivers it.
pub(crate) const NOT_A_FILE_EFFECT: &str = "command_effect_requires_command_launcher";
const STAGE: &str = "propose";
const COMMAND_CHARS_MAX: usize = 4_096;
const ARGV_ITEMS_MAX: usize = 256;
const WRITES_MAX: usize = 32;
const PATH_CHARS_MAX: usize = 512;
const GRANTS_DIR: &str = ".synth-notebook";
const GRANTS_FILE: &str = "workspace-grants.json";
const GRANTS_SCHEMA: &str = "synth.workspace-grants.v1";
const GRANTS_FILE_BYTES_MAX: u64 = 1024 * 1024;
const LINKS_DIR: &str = "links";

/// Python 3.14 starts its pools through a named socket on Linux only.
#[cfg(target_os = "linux")]
macro_rules! python_pools {
    () => {
        "Process pools of Python 3.14 need the start method fork or spawn. "
    };
}
#[cfg(not(target_os = "linux"))]
macro_rules! python_pools {
    () => {
        ""
    };
}

pub(crate) const DESCRIPTION: &str = concat!(
    "Run one shell command as a confined background job. writes=[] with network=off is read-only and starts at once; any other command waits for the owner to approve its card, which shows every field. ",
    "Read files with read_file, not with a command. Group related filters or counts in one bounded command and print only what the decision needs. ",
    "Pass exactly one of argv (program and arguments, no shell) or command (one /bin/sh -c string); the other is null. cwd is workspace-relative (\".\" for the root). ",
    "The workspace is read-only outside writes. A program that makes working files needs an output folder: argv=[\"latexmk\",\"-pdf\",\"-outdir=build\",\"main.tex\"] with writes=[\"build\"]. ",
    "network is \"off\" unless the command itself must reach the network. Then prefer \"listed\": package registries, GitHub and the sites the person added, over HTTPS through a proxy. \"on\" reaches everything. A refused site is named in the output; say so and let the person add it. ",
    python_pools!(),
    "Short jobs include result (redacted stdout, stderr, exit status): use it. Call command_result only for a pending job or missing pages, and set no monitor for completed work. ",
    "Only if the job is still running and you need a later wake, use monitor_create for missing finished and failed conditions on the receipt Glyph stream (on_commit, after_fire, run_scoped). ",
    "Check the ending (completed, command_timeout or command_cancelled), exit status, stderr and expected output before reporting success. Skip grade_record when the evaluator records grades itself. ",
    "Install Python or npm packages with install and argv=null, command=null: Synth Code checks the names and writes the command, writes and network itself. ",
    "Example (a benchmark): {\"argv\":[\"zig\",\"build\",\"bench\"],\"command\":null,\"cwd\":\".\",\"timeout_seconds\":600,\"writes\":[\"zig-out\",\".zig-cache\"],\"network\":\"off\"}. ",
    "Code Mode: argv=[\"synth-js\", source], command=null runs JavaScript with top-level await in the same sandbox (Node 18+): text(value), await tools.read(path), await tools.write(path,string), await tools.run([program,...args]) for checked stdout; store(key,jsonValue) and load(key) need cwd=. and scratch in writes.",
);

pub(crate) const SCHEMA: &str = r#"{
    "type": "object",
    "properties": {
        "argv": {"type": ["array", "null"], "items": {"type": "string"}},
        "command": {"type": ["string", "null"]},
        "cwd": {"type": "string"},
        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 1800},
        "writes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Workspace-relative paths the command may write. Each is a literal file or folder name, not a pattern. For a program that chooses its own file names, list a folder and pass it to the program as its output folder. On Linux, missing entries are created as directories before the command starts. When an output must not exist at startup, list its dedicated parent directory in writes and pass a fresh child path to the program. For example, with cwd=\".\" and writes=[\"results\"], pass results/run-1 as the output path. Leave the child out of writes."
        },
        "advisor_message_seq": {"type": ["integer", "null"], "minimum": 1, "description": "The message sequence of the accepted Advisor recommendation this command tests, else null."},
        "network": {"type": "string", "enum": ["off", "listed", "on"]},
        "off_limits_reads": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "Only after a read was refused as off_limits and the task needs it: the absolute files or folders to read for this one command. Name the smallest part. The person sees them on the card and decides each time."
        },
        "keys": {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "The person's keys this command uses without seeing them: openai.ask, anthropic.ask, openrouter.ask, or for one GitHub repository github.read:owner/repo, github.issue:…, github.comment:…, github.pull:…. The usual variables (OPENAI_BASE_URL, OPENAI_API_KEY, GITHUB_API_URL, GITHUB_TOKEN and so on) then hold a local address and a stand-in key; use both. git and gh do not work this way. Needs network off or listed. The person decides each time."
        },
        "install": {
            "type": ["object", "null"],
            "properties": {
                "manager": {"type": "string", "enum": ["pip", "uv", "npm"]},
                "packages": {"type": "array", "items": {"type": "string"}, "description": "Names, with an exact version where it matters: requests==2.32.3, left-pad@1.3.0. Empty: exactly what uv.lock, package-lock.json or requirements.txt names."},
                "scripts": {"type": "boolean", "description": "Let the packages run their own install scripts. Only when an install without them does not work; the person decides."}
            },
            "required": ["manager", "packages", "scripts"],
            "additionalProperties": false,
            "description": "Install packages from PyPI or npm. Set argv and command to null and writes to []. pip installs into .venv in cwd. A name that does not exist is refused; a new name, or a version younger than three days, waits for the person."
        }
    },
    "required": ["argv", "command", "cwd", "timeout_seconds", "writes", "network"],
    "additionalProperties": false
}"#;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CommandArgs {
    // Journal attribution only. Never pass this field through to the shell or approval grant.
    advisor_message_seq: Option<i64>,
    argv: Option<Vec<String>>,
    command: Option<String>,
    cwd: String,
    timeout_seconds: u64,
    writes: Vec<String>,
    network: Network,
    off_limits_reads: Option<Vec<String>>,
    keys: Option<Vec<String>>,
    install: Option<crate::package_install::Install>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Network {
    Off,
    /// Only the listed sites, through a proxy outside the sandbox (`egress_proxy.py`, SUB-1525).
    Listed,
    On,
}

/// What runs: an exec'd argv, or one `/bin/sh -c` string. Shown verbatim on the card.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub(crate) enum Command {
    Argv { argv: Vec<String> },
    Shell { command: String },
}

/// The approval card: every field the owner sees, and nothing else, so the digest binds them.
#[derive(Clone, Debug, Serialize, PartialEq, Eq)]
pub(crate) struct CommandCard {
    pub(crate) tool: &'static str,
    pub(crate) approval: &'static str,
    pub(crate) command: Command,
    pub(crate) cwd: String,
    pub(crate) timeout_seconds: u64,
    pub(crate) writes: Vec<String>,
    pub(crate) network: Network,
    /// Set on a read-only command of a turn that a Manager message started (`core_manager`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) reach: Option<Reach>,
    /// Parts of the person's off-limits folders that this one command may read (`off_limits`).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(crate) off_limits_reads: Vec<String>,
    /// The model that gets what the command prints; set with `off_limits_reads`.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) sent_to: Option<Recipient>,
    /// The uses of the person's keys that this one command may make (`command_keys`).
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub(crate) keys: Vec<String>,
    /// What the check of an install found (`package_install.py` writes it, `install_card.py` reads it).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) install: Option<serde_json::Value>,
    /// The tool with which this command brings in packages that nothing checked (`install_command`).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(crate) unchecked_install: Option<String>,
}

/// How far a command may read. Absent means anything but the credential locations.
#[derive(Clone, Copy, Debug, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Reach {
    /// The project, the command's own folder, the system and installed tools.
    Project,
}

impl CommandCard {
    pub(crate) fn body(&self) -> Result<String> {
        Ok(serde_json::to_string_pretty(self)?)
    }

    /// A checked install: it reaches its registry alone.
    pub(crate) fn of_install(argv: Vec<String>, cwd: String, timeout_seconds: u64, writes: Vec<String>, install: serde_json::Value) -> Self {
        Self {
            tool: TOOL,
            approval: "native_approval",
            command: Command::Argv { argv },
            cwd,
            timeout_seconds,
            writes,
            network: Network::Listed,
            reach: None,
            off_limits_reads: Vec::new(),
            sent_to: None,
            keys: Vec::new(),
            install: Some(install),
            unchecked_install: None,
        }
    }
}

fn invalid(cause: impl AsRef<str>) -> EffectRefusal {
    EffectRefusal {
        code: "command_arguments_invalid".to_owned(),
        stage: STAGE.to_owned(),
        cause: bounded_cause(cause.as_ref()),
    }
}

/// Which of the two fields is wrong, and the call that is right. A model that reads only the rule repeats the call.
fn one_of_two(args: &CommandArgs) -> EffectRefusal {
    let null = |text: &Option<String>| text.as_deref() == Some("null");
    invalid(match (&args.argv, &args.command) {
        (Some(_), text) if null(text) => {
            r#"command is the text "null". Write the JSON null without quotes: {"argv":["ls"],"command":null}"#
        }
        (Some(_), _) => {
            r#"argv and command are both filled. Keep one and set the other to null: {"argv":["ls"],"command":null} or {"argv":null,"command":"ls | wc -l"}"#
        }
        _ => {
            r#"argv and command are both null. Fill one: {"argv":["ls"],"command":null} or {"argv":null,"command":"ls | wc -l"}"#
        }
    })
}

/// A lexical workspace-relative path: no absolute, `..`, `.`, empty part, backslash or NUL.
fn relative_path(path: &str) -> bool {
    !path.is_empty()
        && path.len() <= PATH_CHARS_MAX
        && !path.starts_with('/')
        && !path.contains(['\\', '\0'])
        && path.split('/').all(|part| !matches!(part, "" | "." | ".."))
}

/// What a shell reads as a pattern. Nothing expands `writes`, so such a path would grant one file of that exact name.
const PATTERN_CHARS: [char; 3] = ['*', '?', '['];

/// Refuse a path written as a pattern, before a card shows it. A real name can hold such a character
/// (`app/[id]/page.tsx`), so each part that has one must exist already.
pub(crate) fn literal_writes(workspace: Option<&Path>, writes: &[String]) -> Result<(), EffectRefusal> {
    let Some(path) = writes.iter().find(|path| is_pattern(workspace, path)) else { return Ok(()) };
    Err(EffectRefusal {
        code: "command_write_path_pattern".to_owned(),
        stage: STAGE.to_owned(),
        cause: bounded_cause(&format!(
            "writes takes literal paths, not patterns. List each file, or list a folder and pass it to the program as its output folder. Not found in the workspace: {path}"
        )),
    })
}

#[derive(Deserialize)]
struct WorkspaceGrantsManifest {
    schema: String,
    grants: BTreeMap<String, WorkspaceGrantEntry>,
}

#[derive(Deserialize)]
struct WorkspaceGrantEntry {
    path: String,
    mode: String,
}

fn valid_grant_alias(alias: &str) -> bool {
    let bytes = alias.as_bytes();
    bytes.len() <= 64
        && !alias.contains("..")
        && bytes.first().is_some_and(u8::is_ascii_alphanumeric)
        && bytes.iter().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-'))
}

/// Load explicitly `"rw"`-granted roots from `<workspace>/.synth-notebook/workspace-grants.json`.
/// Fails closed (returns an empty map) if the store directory or manifest is missing, a symlink,
/// oversized, world/group-accessible, invalid JSON, or mismatched against `links/<alias>`.
fn writable_grant_roots(real_root: &Path) -> BTreeMap<String, PathBuf> {
    let store_dir = real_root.join(GRANTS_DIR);
    let Ok(store_meta) = std::fs::symlink_metadata(&store_dir) else {
        return BTreeMap::new();
    };
    if store_meta.file_type().is_symlink() || !store_meta.is_dir() {
        return BTreeMap::new();
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if (store_meta.mode() & 0o022) != 0 {
            return BTreeMap::new();
        }
    }

    let links_dir = real_root.join(LINKS_DIR);
    let Ok(links_meta) = std::fs::symlink_metadata(&links_dir) else {
        return BTreeMap::new();
    };
    if links_meta.file_type().is_symlink() || !links_meta.is_dir() {
        return BTreeMap::new();
    }

    let manifest_path = store_dir.join(GRANTS_FILE);
    let mut open_options = std::fs::OpenOptions::new();
    open_options.read(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        open_options.custom_flags(libc::O_NOFOLLOW);
    }
    let Ok(file) = open_options.open(&manifest_path) else {
        return BTreeMap::new();
    };
    let Ok(meta) = file.metadata() else {
        return BTreeMap::new();
    };
    if !meta.is_file() || meta.len() > GRANTS_FILE_BYTES_MAX {
        return BTreeMap::new();
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        if (meta.mode() & 0o077) != 0 {
            return BTreeMap::new();
        }
    }

    let mut raw = Vec::new();
    if file.take(GRANTS_FILE_BYTES_MAX + 1).read_to_end(&mut raw).is_err() {
        return BTreeMap::new();
    }
    if !u64::try_from(raw.len()).is_ok_and(|len| len <= GRANTS_FILE_BYTES_MAX) {
        return BTreeMap::new();
    }
    let Ok(manifest) = serde_json::from_slice::<WorkspaceGrantsManifest>(&raw) else {
        return BTreeMap::new();
    };
    if manifest.schema != GRANTS_SCHEMA {
        return BTreeMap::new();
    }

    let mut verified = BTreeMap::new();
    for (alias, entry) in manifest.grants {
        if entry.mode != "rw" || !valid_grant_alias(&alias) || entry.path.contains('\0') {
            continue;
        }
        let link_path = links_dir.join(&alias);
        let Ok(link_meta) = std::fs::symlink_metadata(&link_path) else {
            continue;
        };
        if !link_meta.file_type().is_symlink() {
            continue;
        }
        let Ok(resolved_link) = link_path.canonicalize() else {
            continue;
        };
        if !resolved_link.is_dir() {
            continue;
        }
        let Ok(resolved_entry) = Path::new(&entry.path).canonicalize() else {
            continue;
        };
        if resolved_link != resolved_entry {
            continue;
        }
        if resolved_link == real_root || real_root.starts_with(&resolved_link) {
            continue;
        }
        verified.insert(alias, resolved_link);
    }
    verified
}

/// Refuse a write path that traverses a symlink escaping the bound workspace unless it crosses
/// a single explicitly `"rw"`-granted `links/<alias>` folder recorded in the owner-only private
/// manifest `.synth-notebook/workspace-grants.json`. `command_launch` resolves real paths and
/// Seatbelt/Bubblewrap confine writes inside the workspace (plus granted `"rw"` roots), so
/// failing fast at propose time avoids showing
/// an approval card that would fail at delivery.
pub(crate) fn contained_writes(workspace: Option<&Path>, writes: &[String]) -> Result<(), EffectRefusal> {
    let Some(root) = workspace else { return Ok(()) };
    let Ok(real_root) = root.canonicalize() else { return Ok(()) };
    if writes.is_empty() {
        return Ok(());
    }
    let writable_grants = writable_grant_roots(&real_root);
    let expected_links_dir = real_root.join(LINKS_DIR);
    // An absolute path is the person's extra folder, which `validated` checked.
    for path in writes.iter().filter(|path| !path.starts_with('/')) {
        let parts: Vec<&str> = path.split('/').collect();
        let mut boundary = real_root.clone();
        let mut current = real_root.clone();
        let mut used_grant = false;
        let mut grant_alias: Option<&str> = None;
        for (index, part) in parts.iter().enumerate() {
            let candidate = current.join(part);
            let Ok(meta) = candidate.symlink_metadata() else {
                break;
            };
            let Ok(resolved) = candidate.canonicalize() else {
                return Err(EffectRefusal {
                    code: "command_write_path_escapes_workspace".to_owned(),
                    stage: STAGE.to_owned(),
                    cause: bounded_cause(&format!(
                        "Write path {path} cannot be resolved inside the workspace. Granted symlinks under links/ are Read-only unless granted Read + Write in Agent Access."
                    )),
                });
            };
            if !resolved.starts_with(&boundary) {
                let is_links_hop = !used_grant
                    && index == 1
                    && parts.first() == Some(&LINKS_DIR)
                    && current == expected_links_dir
                    && meta.file_type().is_symlink();
                if is_links_hop {
                    if let Some(granted_root) = writable_grants.get(*part).filter(|root| resolved == **root) {
                        boundary = granted_root.clone();
                        used_grant = true;
                        grant_alias = Some(*part);
                        current = resolved;
                        continue;
                    }
                    return Err(EffectRefusal {
                        code: "command_write_path_escapes_workspace".to_owned(),
                        stage: STAGE.to_owned(),
                        cause: bounded_cause(&format!(
                            "Write path {path} targets granted folder '{part}' under links/, which is currently Read-only. Grant Read + Write in Agent Access to allow writes."
                        )),
                    });
                }
                if let Some(alias) = grant_alias {
                    return Err(EffectRefusal {
                        code: "command_write_path_escapes_workspace".to_owned(),
                        stage: STAGE.to_owned(),
                        cause: bounded_cause(&format!(
                            "Write path {path} traverses a symlink escaping granted folder '{alias}'."
                        )),
                    });
                }
                return Err(EffectRefusal {
                    code: "command_write_path_escapes_workspace".to_owned(),
                    stage: STAGE.to_owned(),
                    cause: bounded_cause(&format!(
                        "Write path {path} traverses a symlink outside the workspace (for example a /grant link under links/). Granted symlinks are Read-only unless granted Read + Write in Agent Access."
                    )),
                });
            }
            current = resolved;
        }
    }
    Ok(())
}

/// The refusal of a card with the network, or of packages, where the person's rule for the project gives none.
pub(crate) fn network_closed(workspace: Option<&Path>) -> Option<EffectRefusal> {
    let cause = match crate::project_rules::of(workspace.unwrap_or(Path::new("."))) {
        Ok(rules) if rules.network == crate::project_rules::Network::None => {
            "The person closed the network to every command and script in this project. Work without it. Only the person can change this, with /security".to_owned()
        }
        Ok(_) => return None,
        Err(cause) => cause,
    };
    Some(EffectRefusal { code: "network_closed".to_owned(), stage: STAGE.to_owned(), cause: bounded_cause(&cause) })
}

/// Why the command cannot start or write where the card says: the person put a folder off limits.
/// What it reads is closed by its sandbox.
pub(crate) fn off_limits(workspace: Option<&Path>, card: &CommandCard) -> Option<EffectRefusal> {
    let root = workspace.unwrap_or(Path::new("."));
    std::iter::once(&card.cwd).chain(&card.writes).find_map(|path| crate::off_limits::refused(&root.join(path)))
}

fn is_pattern(workspace: Option<&Path>, path: &str) -> bool {
    let Some(last) = path.rfind(PATTERN_CHARS) else { return false };
    let named = path[last..].find('/').map_or(path, |end| &path[..last + end]);
    !workspace.is_some_and(|root| root.join(named).symlink_metadata().is_ok())
}

fn command(args: &CommandArgs) -> Result<Command, EffectRefusal> {
    match (&args.argv, &args.command) {
        (Some(argv), None) => {
            let program = argv.first().ok_or_else(|| invalid("argv_empty"))?;
            if program.is_empty() || argv.len() > ARGV_ITEMS_MAX {
                return Err(invalid("argv_shape"));
            }
            if program == "synth-js" && (argv.len() != 2 || argv[1].trim().is_empty()) {
                return Err(invalid("code_mode_source"));
            }
            let chars: usize = argv.iter().map(String::len).sum();
            if chars > COMMAND_CHARS_MAX || argv.iter().any(|arg| arg.contains('\0')) {
                return Err(invalid("argv_bytes"));
            }
            Ok(Command::Argv { argv: argv.clone() })
        }
        (None, Some(text)) => {
            if text.trim().is_empty() || text.len() > COMMAND_CHARS_MAX || text.contains('\0') {
                return Err(invalid("command_text"));
            }
            Ok(Command::Shell { command: text.clone() })
        }
        _ => Err(one_of_two(args)),
    }
}

fn schema_cause(error: &str) -> String {
    let repair = if error.starts_with("duplicate field") { ". Write each field once" } else { "" };
    format!("schema: {error}{repair}")
}

/// The card this call pins, or the typed refusal the call gets before any card.
/// FOLDER is the person's extra folder, which `writes` and `cwd` may name by absolute path.
pub(crate) fn validated(raw: &str, folder: Option<&ExtraFolder>) -> Result<CommandCard, EffectRefusal> {
    let mut args: CommandArgs = serde_json::from_str(raw).map_err(|error| invalid(schema_cause(&error.to_string())))?;
    if args.advisor_message_seq.is_some_and(|seq| seq <= 0) {
        return Err(invalid("advisor_message_seq"));
    }
    if args.install.is_some() {
        return Err(invalid("install is a form of its own and does not go with a command"));
    }
    let command = command(&args)?;
    let cwd = match args.cwd.as_str() {
        "" | "." => ".".to_owned(),
        path if relative_path(path) => path.to_owned(),
        path => {
            if let Some(folder) = folder.filter(|_| path.starts_with('/')) {
                folder
                    .directory_named(path)
                    .map_err(|refused| invalid(format!("cwd_outside_workspace: {}", refused.cause)))?
            } else {
                return Err(invalid(format!(
                    "cwd_outside_workspace: give a path inside the workspace, relative to it, or \".\" for its root. Not {path}"
                )));
            }
        }
    };
    if !(1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&args.timeout_seconds) {
        return Err(invalid("timeout_seconds"));
    }
    if args.writes.len() > WRITES_MAX {
        return Err(invalid("writes_count"));
    }
    if let Some(folder) = folder {
        for path in args.writes.iter_mut().filter(|path| path.starts_with('/')) {
            *path = folder
                .named(path)
                .map_err(|refused| invalid(format!("write_path_outside_workspace: {}", refused.cause)))?;
        }
    }
    let mut seen = BTreeSet::new();
    for path in &args.writes {
        let in_folder = folder.is_some_and(|folder| Path::new(path).starts_with(folder.path()));
        if !in_folder && !relative_path(path) {
            return Err(invalid(format!(
                "write_path_outside_workspace: writes takes paths inside the workspace, relative to it, without \"..\" and not \".\". Not {path}"
            )));
        }
        if !seen.insert(path.as_str()) {
            return Err(invalid(format!("duplicate_write_path: {path}")));
        }
    }
    let off_limits_reads = args.off_limits_reads.unwrap_or_default();
    if off_limits_reads.len() > WRITES_MAX {
        return Err(invalid("off_limits_reads_count"));
    }
    let off_limits_reads = crate::off_limits::asked(&off_limits_reads).map_err(invalid)?;
    if !off_limits_reads.is_empty() && args.network != Network::Off {
        return Err(invalid("off_limits_reads needs network \"off\": read first, then use the network in another command"));
    }
    let keys = crate::command_keys::checked(args.keys.unwrap_or_default()).map_err(invalid)?;
    if !keys.is_empty() && (args.network == Network::On || !off_limits_reads.is_empty()) {
        return Err(invalid("keys needs network \"off\" or \"listed\", and no off_limits_reads"));
    }
    Ok(CommandCard {
        tool: TOOL,
        approval: "native_approval",
        command,
        cwd,
        timeout_seconds: args.timeout_seconds,
        writes: args.writes,
        network: args.network,
        reach: None,
        off_limits_reads,
        sent_to: None,
        keys,
        install: None,
        unchecked_install: None,
    })
}

/// The cwd and the timeout of a call in the `install` form, under the rules of every command.
fn install_form(raw: &str) -> Result<Option<(crate::package_install::Install, String, u64)>, EffectRefusal> {
    let mut args: CommandArgs = serde_json::from_str(raw).map_err(|error| invalid(schema_cause(&error.to_string())))?;
    let Some(install) = args.install.take() else { return Ok(None) };
    if args.argv.is_some() || args.command.is_some() || !args.writes.is_empty() || args.keys.is_some_and(|keys| !keys.is_empty()) {
        return Err(invalid("install stands alone: set argv, command and keys to null and writes to []"));
    }
    if !(1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&args.timeout_seconds) {
        return Err(invalid("timeout_seconds"));
    }
    match args.cwd.as_str() {
        "" | "." => Ok(Some((install, ".".to_owned(), args.timeout_seconds))),
        path if relative_path(path) => Ok(Some((install, args.cwd, args.timeout_seconds))),
        path => Err(invalid(format!("cwd_outside_workspace: an install needs a folder of the project. Not {path}"))),
    }
}

/// The fields of a stored card that rules and views read; the rest are ignored here.
#[derive(Deserialize)]
pub(crate) struct StoredCard {
    pub(crate) command: Box<RawValue>,
    pub(crate) writes: Vec<String>,
    pub(crate) network: Network,
    #[serde(default)]
    pub(crate) off_limits_reads: Vec<String>,
    #[serde(default)]
    pub(crate) keys: Vec<String>,
    #[serde(default)]
    pub(crate) install: Option<serde_json::Value>,
    #[serde(default)]
    pub(crate) unchecked_install: Option<String>,
}

impl StoredCard {
    pub(crate) fn read(body: &str) -> Result<Self> {
        serde_json::from_str(body).context("command_run card body")
    }
}

/// Whether a stored card (the effect body `propose` wrote) writes nothing and keeps the
/// network off, reads nothing off limits and uses no key: the owner's read-only rule (2026-12-11).
pub(crate) fn is_read_only(card: &str) -> Result<bool> {
    let card = StoredCard::read(card)?;
    Ok(card.writes.is_empty() && card.network == Network::Off && card.off_limits_reads.is_empty() && card.keys.is_empty())
}

/// Start approved read-only commands before the turn parks. The effect approval has
/// already committed, so a reattached turn can execute the same delivery.
pub(crate) async fn execute_read_only_in_turn<J: crate::step_loop::StepJournal>(
    journal: &J,
    run: &str,
    effect_ids: &[String],
    cancelled: &(dyn Fn() -> bool + Sync),
) -> Result<bool> {
    let owned_run = run.to_owned();
    let pending = effect_ids.to_vec();
    let approved = journal
        .transact(move |db| {
            let mut approved = Vec::new();
            for effect in pending {
                if crate::effect_delivery::read_only_command_approved(db, &owned_run, &effect)? {
                    approved.push(effect);
                }
            }
            Ok(approved)
        })
        .await?;
    for effect in &approved {
        if cancelled() {
            break;
        }
        journal.execute_effect(run, effect).await?;
    }
    Ok(!approved.is_empty())
}

/// Core and open delegated subagents may propose and read confined workspace commands.
/// Side agents never receive command tools.
pub(crate) fn actor_allowed(tx: &Transaction, run: &str, actor: &str) -> Result<bool> {
    if actor == "core" {
        return Ok(true);
    }
    if actor == "side" {
        return Ok(false);
    }
    let kind: Option<String> = tx
        .query_row(
            "SELECT json_extract(input,'$[1]') FROM nodes WHERE run=?1 AND id=?2 AND state=?3",
            params![run, actor, crate::topology::NodePhase::Open.as_str()],
            |row| row.get(0),
        )
        .optional()?;
    Ok(kind.as_deref() == Some("subagent"))
}

/// Command tool definitions offered to delegated subagents alongside their workspace tools.
pub(crate) fn subagent_definitions() -> Result<Vec<crate::tool_registry::FunctionTool>> {
    if !ADVERTISED {
        return Ok(Vec::new());
    }
    [
        (TOOL, DESCRIPTION, SCHEMA),
        (crate::command_result::TOOL, crate::command_result::DESCRIPTION, crate::command_result::SCHEMA),
    ]
    .into_iter()
    .map(|(name, description, schema)| {
        Ok(crate::tool_registry::FunctionTool {
            kind: "function",
            name,
            description,
            parameters: serde_json::from_str(schema)?,
            strict: true,
        })
    })
    .collect()
}

/// Propose the card. Core and open delegated subagents; every model-caused failure is a typed refusal.
pub(crate) fn propose(tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if !actor_allowed(tx, step.run, step.actor)? {
        return Ok(refused(ToolRefusalCode::UnknownTool));
    }
    match install_form(call.arguments) {
        Ok(Some((install, cwd, timeout_seconds))) => {
            return crate::package_install::dispatch(tx, step, call, install, cwd, timeout_seconds);
        }
        Ok(None) => {}
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    }
    let folder = crate::extra_folder::current(tx, step.run)?;
    let mut card = match validated(call.arguments, folder.as_ref()) {
        Ok(card) => card,
        Err(refusal) => return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal)),
    };
    let workspace = crate::monitors::store::bound_workspace(tx)?;
    if let Err(refusal) = literal_writes(workspace.as_deref(), &card.writes) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    if let Err(refusal) = contained_writes(workspace.as_deref(), &card.writes) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    if let Some(refused) = crate::package_install::plain(&mut card) {
        return Ok(refused);
    }
    let words: Vec<&str> = match &card.command {
        Command::Argv { argv } => argv.iter().map(String::as_str).collect(),
        Command::Shell { command } => vec![command],
    };
    if let Some(refusal) = crate::hidden_text::in_command(workspace.as_deref().unwrap_or(Path::new(".")), &words, &card.writes) {
        return Ok(refused_with(ToolRefusalCode::ToolArgumentsInvalid, refusal));
    }
    if let Some(refusal) = off_limits(workspace.as_deref(), &card) {
        return Ok(refused_with(ToolRefusalCode::Domain(DomainRefusalCode::OffLimits), refusal));
    }
    if card.network != Network::Off
        && let Some(refusal) = network_closed(workspace.as_deref())
    {
        return Ok(refused_with(ToolRefusalCode::Domain(DomainRefusalCode::NetworkClosed), refusal));
    }
    if let Some(path) = card.writes.iter().find(|path| crate::turn_context::security_md::reaches(workspace.as_deref(), Path::new(path))) {
        return Ok(refused_with(
            ToolRefusalCode::Domain(DomainRefusalCode::SecurityPreferencesProtected),
            invalid(format!("write_path_holds_security_preferences: only the user changes SECURITY.md. Name a narrower path than {path}, or tell the user what to write")),
        ));
    }
    if !card.off_limits_reads.is_empty() {
        // The person is asked only when the card can say who gets the text.
        card.sent_to = crate::credential_read::recipient(tx, step)?;
        if card.sent_to.is_none() {
            return Ok(refused_with(ToolRefusalCode::Domain(DomainRefusalCode::OffLimits), invalid("the model of this step is not known")));
        }
    }
    // A card the owner has to approve keeps the usual reach: they see the command and decide.
    if card.writes.is_empty()
        && card.network == Network::Off
        && card.off_limits_reads.is_empty()
        && card.keys.is_empty()
        && crate::wakes::core_manager::limits_reach(tx, step.run, step.turn)?
    {
        if card.cwd.starts_with('/') {
            let refusal = crate::wakes::core_manager::command_starts_outside(&card.cwd);
            return Ok(refused_with(ToolRefusalCode::ToolNotGranted, refusal));
        }
        card.reach = Some(Reach::Project);
    }
    let id = effect_id(step.identity, step.step, call.call_id);
    let receipt = crate::effect_delivery::propose(
        tx,
        step.run,
        ProposalInput {
            cause: step.cause,
            origin: ProposalOrigin::Turn { id: step.turn, actor: step.actor },
            action: Action::CommandRun,
            before: None,
            effect: format!("command-run-{}", &id[..32]),
            name: format!("command-run-{}.json", &id[..32]),
            content: card.body()?,
        },
    )?;
    Ok(ToolDispatch::AwaitingApproval { effect_id: receipt.effect, digest: receipt.digest })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Started {
    effect: String,
    status: String,
    job: String,
    timeout_seconds: u64,
    network: bool,
    stream: String,
    window_ms: u64,
    run_id: String,
}

/// The Glyph stream one command dispatch registers (`command_launch.stream_id`).
pub(crate) fn stream_id(operation: &engine_core::lifecycle::OperationId) -> String {
    stream_id_for_job(&operation.0)
}

/// Every command job's Glyph stream starts with this, then the operation's first hex characters.
pub(crate) const STREAM_PREFIX: &str = "command-";

/// Whether `stream` has the shape a launched command job registers.
pub(crate) fn is_job_stream(stream: &str) -> bool {
    stream.strip_prefix(STREAM_PREFIX).is_some_and(|id| {
        id.len() == engine_core::limits::COMMAND_STREAM_PREFIX_CHARS && id.bytes().all(|b| b.is_ascii_hexdigit())
    })
}

pub(crate) fn stream_id_for_job(job: &str) -> String {
    format!("{STREAM_PREFIX}{}", &job[..engine_core::limits::COMMAND_STREAM_PREFIX_CHARS])
}

/// At settle: the adapter's receipt names this effect and dispatch and says `started`.
pub(crate) fn check_started(effect: &str, operation: &engine_core::lifecycle::OperationId, output: &serde_json::value::RawValue) -> Result<Started> {
    let started: Started = serde_json::from_str(output.get()).context("command_run_receipt_invalid")?;
    ensure!(
        started.effect == effect
            && started.status == "started"
            && started.job == operation.0
            && (1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&started.timeout_seconds)
            && started.stream == stream_id(operation)
            && started.window_ms == SCRIPT_LAUNCH_WINDOW_MS
            && started.run_id.len() == 36,
        "command_run_receipt_invalid"
    );
    let _ = started.network; // shown on the card; the job's own record carries it
    Ok(started)
}

/// At settle: check the receipt and follow the job's Glyph directory as its stream, the way
/// `script_launch::record_launch` does, so the supervisor's terminal row (ending, exit status,
/// duration) wakes Core's `finished`/`failed` monitor once.
pub(crate) fn record_started(
    tx: &Transaction<'_>,
    run: &str,
    effect: &str,
    operation: &engine_core::lifecycle::OperationId,
    output: &serde_json::value::RawValue,
) -> Result<()> {
    let started = check_started(effect, operation, output)?;
    let glyph = crate::research_actions::mounted_glyph_path(&crate::research_actions::state_directory(tx)?, operation)?;
    crate::glyph_bridge::register_op::follow_launched(tx, run, &started.stream, &glyph, SCRIPT_LAUNCH_WINDOW_MS)
}

#[cfg(test)]
#[path = "command_run_tests.rs"]
mod tests;
