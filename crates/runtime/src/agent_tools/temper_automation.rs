//! Durable, approval-gated Temper automation agent tool (`temper_automation`, SUB-635..640).
//!
//! Reads and atomically persists `<workspace>/.synth/temper/automations.json` using the
//! canonical `synth.temper-session-store.v1` schema shared with TUI `F4` and Desktop.

use crate::effect_refusal::{EffectRefusal, bounded_cause};
use crate::tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused, refused_with};
use anyhow::Result;
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::value::RawValue;
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::ffi::{CStr, CString};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Component, Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

pub(crate) const TOOL_NAME: &str = "temper_automation";
pub(crate) const STORE_SCHEMA: &str = "synth.temper-session-store.v1";
pub(crate) const MACHINE_SCHEMA: &str = "synth.temper-machine.v1";

const STATES_MAX: usize = 64; const TRANSITIONS_MAX: usize = 256; const TRANSITION_LIMIT_CAP: u64 = 10_000;
const ID_CHARS_MAX: usize = 128; const LABEL_CHARS_MAX: usize = 160; const SUMMARY_CHARS_MAX: usize = 512;
const TRIGGERS_MAX: usize = 32; const LINKED_PANELS_MAX: usize = 32; const AUTOMATIONS_MAX: usize = 64;
const SPEC_BYTES_MAX: usize = 65_536; const CONCURRENCY_CAP_MAX: u64 = 64;

const TOOL_DESCRIPTION: &str = "Validate, preview, deploy, list, inspect, revise, pause, resume, or remove durable workspace Temper automations (.synth/temper/automations.json). Mutating actions require explicit owner approval_digest matching the validated spec_digest.";
const TOOL_SCHEMA: &str = r#"{"type":"object","properties":{"action":{"type":"string","enum":["validate_preview","deploy","list","inspect","revise","pause","resume","remove"]},"automation_id":{"type":["string","null"]},"spec_json":{"type":["string","null"]},"approval_digest":{"type":["string","null"]},"reason":{"type":["string","null"]},"workspace":{"type":["string","null"]}},"required":["action","automation_id","spec_json","approval_digest","reason","workspace"],"additionalProperties":false}"#;

pub(crate) fn definition() -> Result<FunctionTool> {
    Ok(FunctionTool {
        kind: "function", name: TOOL_NAME, description: TOOL_DESCRIPTION,
        parameters: serde_json::from_str(TOOL_SCHEMA)?, strict: true,
    })
}

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(untagged)]
enum JsonAtom {
    Null, Bool(bool), Int(i64), Float(f64), Str(String),
    Array(Vec<JsonAtom>), Map(BTreeMap<String, JsonAtom>),
}

fn def_one() -> u64 { 1 }
fn def_runs() -> u64 { 100 }
fn def_wall() -> u64 { 3600 }
fn def_schema() -> String { MACHINE_SCHEMA.to_owned() }
fn def_kind() -> String { "state_machine".to_owned() }
fn def_owner() -> String { "owner".to_owned() }
fn def_null() -> JsonAtom { JsonAtom::Null }
fn raw_arr() -> Box<RawValue> { RawValue::from_string("[]".to_owned()).unwrap_or_else(|_| unreachable!()) }
fn raw_obj() -> Box<RawValue> { RawValue::from_string("{}".to_owned()).unwrap_or_else(|_| unreachable!()) }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ComputeBudget {
    #[serde(default = "def_one")] max_concurrent: u64, #[serde(default = "def_runs")] max_runs: u64,
    #[serde(default = "def_wall")] max_wall_seconds: u64,
}
impl Default for ComputeBudget { fn default() -> Self { Self { max_concurrent: 1, max_runs: 100, max_wall_seconds: 3600 } } }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct TransitionLimit { #[serde(default)] max_per_state_visits: Option<u64>, max_transitions: u64 }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct StateSpec { #[serde(default)] description: String, name: String, #[serde(default)] terminal: bool }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct GuardSpec { field: String, op: String, #[serde(default = "def_null")] value: JsonAtom }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ActionSpec { kind: String, #[serde(default)] parameters: BTreeMap<String, JsonAtom>, target: String }

#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct TransitionSpec {
    action: ActionSpec, #[serde(default)] description: String, from_state: String,
    #[serde(default)] guard: Option<GuardSpec>, on_event: String, to_state: String,
}

/// Alphabetical fields match Python's `json.dumps(..., sort_keys=True, separators=(",", ":"))`.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct AutomationSpec {
    automation_id: String, #[serde(default)] compute_budget: ComputeBudget, #[serde(default)] grants: Vec<String>,
    initial_state: String, #[serde(default = "def_kind")] kind: String, label: String,
    #[serde(default)] limit: Option<TransitionLimit>, #[serde(default)] linked_panels: Vec<String>,
    #[serde(default = "def_owner")] owner_role: String, #[serde(default = "def_one")] revision: u64,
    #[serde(default = "def_schema")] schema_version: String, states: Vec<StateSpec>,
    #[serde(default)] target_summary: String, transitions: Vec<TransitionSpec>, #[serde(default)] trigger_summaries: Vec<String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct StateMachineRecord {
    spec: AutomationSpec, spec_digest: String, current_state: String, lifecycle: String,
    transition_count: u64, state_visits: BTreeMap<String, u64>, attempt_generation: u64, seq: u64,
    #[serde(default)] history: Vec<Box<RawValue>>, #[serde(default)] dedupe_keys: Vec<String>,
    #[serde(default)] paused_reason: Option<String>, #[serde(default)] failed_reason: Option<String>,
    #[serde(default)] last_event_at_ms: Option<u64>,
}

#[derive(Deserialize, Serialize)]
struct TemperSessionStore {
    schema_version: String, updated_at_ms: u64, #[serde(default)] machines: Vec<StateMachineRecord>,
    #[serde(default = "raw_arr")] streams: Box<RawValue>, #[serde(default = "raw_arr")] crons: Box<RawValue>,
    #[serde(default = "raw_arr")] cron_committed_dedupe_keys: Box<RawValue>, #[serde(default = "raw_arr")] dags: Box<RawValue>,
    #[serde(default = "raw_arr")] event_triggers: Box<RawValue>, #[serde(default = "raw_obj")] outputs: Box<RawValue>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct TemperAutomationArgs {
    action: String, #[serde(default)] automation_id: Option<String>, #[serde(default)] spec_json: Option<String>,
    #[serde(default)] approval_digest: Option<String>, #[serde(default)] reason: Option<String>, #[serde(default)] workspace: Option<String>,
}

#[derive(Serialize)]
struct ValidationSummary {
    automation_id: String, spec_digest: String, revision: u64, reachable_states: Vec<String>,
    terminal_states: Vec<String>, has_cycles: bool, grants: Vec<String>, requires_owner_consent: bool,
}

#[derive(Serialize)]
struct MachineSummary {
    automation_id: String, label: String, revision: u64, spec_digest: String,
    current_state: String, lifecycle: String, transition_count: u64, attempt_generation: u64,
}

#[derive(Serialize)]
struct ListOutput { schema_version: &'static str, automations: Vec<MachineSummary> }

fn fail(code: &str, cause: impl AsRef<str>) -> ToolDispatch {
    refused_with(ToolRefusalCode::TemperAutomationRefused, EffectRefusal { code: code.to_owned(), stage: TOOL_NAME.to_owned(), cause: bounded_cause(cause.as_ref()) })
}
fn now_ms() -> u64 { SystemTime::now().duration_since(UNIX_EPOCH).map_or(1, |d| u64::try_from(d.as_millis()).unwrap_or(u64::MAX).max(1)) }
fn valid_id(v: &str) -> bool {
    let t = v.trim();
    !t.is_empty() && t == v && t.len() <= ID_CHARS_MAX && t.bytes().all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_'|b'-'|b'.'|b':'))
}
fn valid_text(v: &str, allow_empty: bool, max: usize) -> bool {
    let t = v.trim();
    (allow_empty || !t.is_empty()) && t.chars().count() <= max && !v.chars().any(|c| c.is_control() && !matches!(c, '\n'|'\r'|'\t'))
}
fn valid_sha256(value: &str) -> bool { value.len() == 64 && value.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) }

fn required_grant(kind: &str) -> Option<Option<&'static str>> {
    match kind {
        "wake_agent" => Some(Some("wake_agent")), "send_message" => Some(Some("message_agent")),
        "update_panel" => Some(Some("update_panel")), "run_job" | "run_dag" => Some(Some("run_job")),
        "emit_event" => Some(Some("emit_event")), "notify_owner" => Some(Some("notify_owner")),
        "block" | "noop" => Some(None), _ => None,
    }
}

fn valid_grant(g: &str) -> bool {
    matches!(g, "read_journal"|"wake_agent"|"message_agent"|"update_panel"|"run_job"|"emit_event"|"notify_owner"|"workspace_read"|"workspace_write")
}

fn compute_spec_digest(spec: &AutomationSpec) -> Result<String> {
    let compact = serde_json::to_string(spec)?;
    let mut ascii = String::with_capacity(compact.len());
    for ch in compact.chars() {
        if ch.is_ascii() { ascii.push(ch); } else {
            let mut buf = [0u16; 2];
            for u in ch.encode_utf16(&mut buf) { ascii.push_str(&format!("\\u{u:04x}")); }
        }
    }
    Ok(format!("{:x}", Sha256::digest(ascii.as_bytes())))
}

fn has_cycle(states: &[String], outgoing: &BTreeMap<String, Vec<String>>) -> bool {
    let mut color: BTreeMap<&str, u8> = states.iter().map(|s| (s.as_str(), 0)).collect();
    fn dfs<'a>(n: &'a str, out: &'a BTreeMap<String, Vec<String>>, col: &mut BTreeMap<&'a str, u8>) -> bool {
        col.insert(n, 1);
        for nxt in out.get(n).into_iter().flatten() {
            match col.get(nxt.as_str()).copied().unwrap_or(0) {
                1 => return true, 0 if dfs(nxt.as_str(), out, col) => return true, _ => {}
            }
        }
        col.insert(n, 2);
        false
    }
    states.iter().any(|s| color.get(s.as_str()) == Some(&0) && dfs(s.as_str(), outgoing, &mut color))
}

fn parse_and_validate_spec(raw: &str) -> std::result::Result<(AutomationSpec, ValidationSummary), ToolDispatch> {
    if raw.len() > SPEC_BYTES_MAX { return Err(fail("spec_too_large", "spec_json exceeds maximum size")); }
    let mut spec: AutomationSpec = serde_json::from_str(raw).map_err(|e| fail("invalid_spec_json", format!("{e}")))?;
    if spec.schema_version != MACHINE_SCHEMA || spec.kind != "state_machine" || !valid_id(&spec.automation_id)
        || !valid_text(&spec.label, false, LABEL_CHARS_MAX) || !valid_id(&spec.owner_role)
        || !valid_text(&spec.target_summary, true, SUMMARY_CHARS_MAX) || spec.revision == 0
    {
        return Err(fail("invalid_spec_header", "invalid schema_version, id, label, kind, or revision"));
    }
    if spec.compute_budget.max_runs == 0 || spec.compute_budget.max_wall_seconds == 0
        || spec.compute_budget.max_concurrent == 0 || spec.compute_budget.max_concurrent > CONCURRENCY_CAP_MAX
    {
        return Err(fail("invalid_compute_budget", "compute_budget bounds out of range"));
    }
    if spec.trigger_summaries.len() > TRIGGERS_MAX || spec.trigger_summaries.iter().any(|t| !valid_text(t, false, SUMMARY_CHARS_MAX))
        || spec.linked_panels.len() > LINKED_PANELS_MAX || spec.linked_panels.iter().any(|p| !valid_id(p))
    {
        return Err(fail("invalid_spec_metadata", "triggers or linked_panels out of bounds"));
    }
    if let Some(lim) = &spec.limit
        && (lim.max_transitions == 0 || lim.max_transitions > TRANSITION_LIMIT_CAP
            || lim.max_per_state_visits.is_some_and(|v| v == 0 || v > lim.max_transitions))
    {
        return Err(fail("invalid_transition_limit", "transition limit out of bounds"));
    }
    if spec.states.len() < 2 || spec.states.len() > STATES_MAX || spec.transitions.len() > TRANSITIONS_MAX {
        return Err(fail("spec_bounds_exceeded", "states must be 2..=64 and transitions <= 256"));
    }
    let mut state_map = BTreeMap::new();
    let mut state_order = Vec::with_capacity(spec.states.len());
    for st in &spec.states {
        if !valid_id(&st.name) || !valid_text(&st.description, true, SUMMARY_CHARS_MAX) {
            return Err(fail("invalid_state", "invalid state name or description"));
        }
        if state_map.insert(st.name.clone(), st.terminal).is_some() {
            return Err(fail("duplicate_state", format!("duplicate state {}", st.name)));
        }
        state_order.push(st.name.clone());
    }
    if state_map.get(&spec.initial_state) != Some(&false) {
        return Err(fail("invalid_initial_state", "initial_state must exist and be non-terminal"));
    }
    let terminal_states: Vec<String> = spec.states.iter().filter(|s| s.terminal).map(|s| s.name.clone()).collect();
    if terminal_states.is_empty() { return Err(fail("missing_terminal_state", "terminal state required")); }
    let mut grants_set = BTreeSet::new();
    for g in &spec.grants {
        if !valid_grant(g) { return Err(fail("invalid_grant", format!("unknown grant {g}"))); }
        grants_set.insert(g.clone());
    }
    spec.grants = grants_set.iter().cloned().collect();
    let mut outgoing: BTreeMap<String, Vec<String>> = state_order.iter().map(|s| (s.clone(), Vec::new())).collect();
    let mut req_grants = BTreeSet::new();
    for tr in &spec.transitions {
        if !valid_id(&tr.on_event) || !valid_id(&tr.action.target) || !valid_text(&tr.description, true, SUMMARY_CHARS_MAX) {
            return Err(fail("invalid_transition", "invalid transition fields"));
        }
        if let Some(guard) = &tr.guard
            && (!valid_id(&guard.field) || !matches!(guard.op.as_str(), "eq"|"ne"|"gt"|"ge"|"lt"|"le"|"in"|"contains"|"exists"))
        {
            return Err(fail("invalid_guard", "invalid guard field or operator"));
        }
        let Some(&from_term) = state_map.get(&tr.from_state) else { return Err(fail("unknown_transition_source", "unknown from_state")); };
        if !state_map.contains_key(&tr.to_state) { return Err(fail("unknown_transition_target", "unknown to_state")); }
        if from_term { return Err(fail("terminal_state_has_outgoing_transition", "terminal state has outgoing edge")); }
        let Some(req) = required_grant(&tr.action.kind) else { return Err(fail("invalid_action_kind", "unknown action kind")); };
        if let Some(cap) = req { req_grants.insert(cap.to_owned()); }
        if let Some(targets) = outgoing.get_mut(&tr.from_state) { targets.push(tr.to_state.clone()); }
    }
    if !req_grants.is_subset(&grants_set) { return Err(fail("undeclared_action_capabilities", "missing required grants")); }
    let mut visited = BTreeSet::from([spec.initial_state.clone()]);
    let mut queue = VecDeque::from([spec.initial_state.clone()]);
    while let Some(cur) = queue.pop_front() {
        for nxt in outgoing.get(&cur).into_iter().flatten() {
            if visited.insert(nxt.clone()) { queue.push_back(nxt.clone()); }
        }
    }
    if visited.len() != state_map.len() { return Err(fail("unreachable_state", "unreachable state detected")); }
    if spec.states.iter().any(|s| !s.terminal && outgoing.get(&s.name).is_none_or(Vec::is_empty)) {
        return Err(fail("non_terminal_dead_end", "non-terminal state has no outgoing transition"));
    }
    let cycles = has_cycle(&state_order, &outgoing);
    if cycles && spec.limit.is_none() { return Err(fail("unbounded_cycle_hazard", "cycle requires explicit limit")); }
    let spec_digest = compute_spec_digest(&spec).map_err(|e| fail("spec_digest_failed", format!("{e}")))?;
    Ok((spec.clone(), ValidationSummary {
        automation_id: spec.automation_id, spec_digest, revision: spec.revision,
        reachable_states: state_order, terminal_states, has_cycles: cycles,
        grants: spec.grants, requires_owner_consent: true,
    }))
}

/// Resolve `<workspace>/.synth/temper/automations.json`, refusing cross-workspace paths and symlinks.
pub(crate) fn resolve_store_path(bound: &Path, requested: Option<&str>) -> std::result::Result<PathBuf, ToolDispatch> {
    let canonical_bound = fs::canonicalize(bound).map_err(|_| fail("workspace_unavailable", "cannot resolve workspace"))?;
    if let Some(raw) = requested {
        if raw.trim().is_empty() || raw.contains('\0')
            || Path::new(raw).components().any(|c| matches!(c, Component::ParentDir))
        {
            return Err(fail("cross_workspace_path_refused", "invalid or traversing workspace path"));
        }
        let resolved = fs::canonicalize(raw).map_err(|_| fail("cross_workspace_path_refused", "workspace does not exist"))?;
        if resolved != canonical_bound {
            return Err(fail("cross_workspace_path_refused", "requested workspace differs from bound workspace"));
        }
    }
    let synth_dir = canonical_bound.join(".synth");
    let temper_dir = synth_dir.join("temper");
    let store_path = temper_dir.join("automations.json");
    for check in [&synth_dir, &temper_dir, &store_path] {
        if fs::symlink_metadata(check).is_ok_and(|m| m.file_type().is_symlink()) {
            return Err(fail("symlink_store_refused", "Temper store path must not be a symlink"));
        }
    }
    Ok(store_path)
}

fn open_at(directory: &File, name: &CStr, flags: libc::c_int, mode: libc::c_uint) -> io::Result<File> {
    // Anchor lookup to this descriptor. The variadic mode uses C integer promotion.
    let descriptor = unsafe {
        libc::openat(directory.as_raw_fd(), name.as_ptr(), flags | libc::O_NOFOLLOW | libc::O_CLOEXEC, mode)
    };
    if descriptor < 0 {
        return Err(io::Error::last_os_error());
    }
    // Successful openat returns an owned descriptor.
    Ok(unsafe { File::from_raw_fd(descriptor) })
}

fn store_directory(path: &Path, create: bool) -> io::Result<File> {
    let workspace = path.ancestors().nth(3)
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "missing workspace"))?;
    let mut directory = OpenOptions::new().read(true)
        .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW).open(workspace)?;
    for name in [c".synth", c"temper"] {
        match open_at(&directory, name, libc::O_RDONLY | libc::O_DIRECTORY, 0) {
            Ok(child) => directory = child,
            Err(error) if create && error.kind() == io::ErrorKind::NotFound => {
                // Peers can create these directories before either one obtains the lock.
                if unsafe { libc::mkdirat(directory.as_raw_fd(), name.as_ptr(), 0o777) } < 0 {
                    let error = io::Error::last_os_error();
                    if error.kind() != io::ErrorKind::AlreadyExists {
                        return Err(error);
                    }
                }
                directory = open_at(&directory, name, libc::O_RDONLY | libc::O_DIRECTORY, 0)?;
            }
            Err(error) => return Err(error),
        }
    }
    Ok(directory)
}

fn empty_store() -> TemperSessionStore {
    TemperSessionStore {
        schema_version: STORE_SCHEMA.to_owned(), updated_at_ms: now_ms(), machines: Vec::new(),
        streams: raw_arr(), crons: raw_arr(), cron_committed_dedupe_keys: raw_arr(), dags: raw_arr(),
        event_triggers: raw_arr(), outputs: raw_obj(),
    }
}

fn load_store(path: &Path) -> std::result::Result<TemperSessionStore, ToolDispatch> {
    match store_directory(path, false) {
        Ok(directory) => load_store_at(&directory),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(empty_store()),
        Err(error) => Err(fail("store_read_failed", error.to_string())),
    }
}

fn load_store_at(directory: &File) -> std::result::Result<TemperSessionStore, ToolDispatch> {
    let mut file = match open_at(directory, c"automations.json", libc::O_RDONLY | libc::O_NONBLOCK, 0) {
        Ok(file) => file,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(empty_store()),
        Err(error) => return Err(fail("store_read_failed", error.to_string())),
    };
    if !file.metadata().map_err(|e| fail("store_read_failed", e.to_string()))?.is_file() {
        return Err(fail("store_read_failed", "Temper store must be a regular file"));
    }
    let mut bytes = Vec::new();
    file.read_to_end(&mut bytes).map_err(|e| fail("store_read_failed", e.to_string()))?;
    let store: TemperSessionStore = serde_json::from_slice(&bytes)
        .map_err(|e| fail("invalid_temper_store", e.to_string()))?;
    if store.schema_version != STORE_SCHEMA {
        return Err(fail("unsupported_temper_store_schema", "unexpected schema"));
    }
    Ok(store)
}

struct StoreWriter {
    directory: File,
    // Closing the descriptor releases custody. Leave the inode in place for other writers.
    _lock: File,
}

impl StoreWriter {
    fn acquire(path: &Path) -> std::result::Result<Self, ToolDispatch> {
        let directory = store_directory(path, true)
            .map_err(|e| fail("store_lock_failed", e.to_string()))?;
        let lock = open_at(
            &directory, c"automations.json.lock", libc::O_RDWR | libc::O_CREAT | libc::O_NONBLOCK, 0o600,
        ).map_err(|e| fail("store_lock_failed", e.to_string()))?;
        let metadata = lock.metadata().map_err(|e| fail("store_lock_failed", e.to_string()))?;
        if !metadata.is_file() || metadata.nlink() != 1 {
            return Err(fail("store_lock_failed", "Temper writer lock must be a private regular file"));
        }
        // This runs on the journal writer. Report contention without waiting on another process.
        if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::WouldBlock {
                return Err(fail("store_busy", "another writer holds the Temper store lock"));
            }
            return Err(fail("store_lock_failed", error.to_string()));
        }
        Ok(Self { directory, _lock: lock })
    }

    fn load(&self) -> std::result::Result<TemperSessionStore, ToolDispatch> {
        load_store_at(&self.directory)
    }

    fn save(&self, store: &mut TemperSessionStore) -> std::result::Result<(), ToolDispatch> {
        store.schema_version = STORE_SCHEMA.to_owned();
        store.updated_at_ms = now_ms();
        store.machines.sort_by(|a, b| a.spec.automation_id.cmp(&b.spec.automation_id));
        let encoded = serde_json::to_vec(store).map_err(|e| fail("store_write_failed", e.to_string()))?;
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH)
            .map_err(|e| fail("store_write_failed", e.to_string()))?.as_nanos();
        let temporary = CString::new(format!(".temper-{}-{timestamp}.tmp", std::process::id()))
            .map_err(|e| fail("store_write_failed", e.to_string()))?;
        let flags = libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL;
        let mut file = open_at(&self.directory, &temporary, flags, 0o600)
            .map_err(|e| fail("store_write_failed", e.to_string()))?;
        let directory = self.directory.as_raw_fd();
        let publish = file.write_all(&encoded).and_then(|()| file.sync_all()).and_then(|()| {
            // Same-directory rename lets readers observe either complete version.
            let result = unsafe {
                libc::renameat(directory, temporary.as_ptr(), directory, c"automations.json".as_ptr())
            };
            if result < 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        });
        if let Err(error) = publish {
            if unsafe { libc::unlinkat(directory, temporary.as_ptr(), 0) } < 0 {
                let cleanup = io::Error::last_os_error();
                return Err(fail("store_write_failed", format!("{error} (temporary-file cleanup: {cleanup})")));
            }
            return Err(fail("store_write_failed", error.to_string()));
        }
        Ok(())
    }
}

fn require_approval(expected: &str, supplied: Option<&str>) -> std::result::Result<(), ToolDispatch> {
    match supplied {
        None => Err(fail("owner_approval_required", format!("owner approval_digest={expected} required"))),
        Some(d) if valid_sha256(d) && d == expected => Ok(()),
        Some(_) => Err(fail("approval_digest_mismatch", format!("approval_digest must match {expected}"))),
    }
}

fn summarize(r: &StateMachineRecord) -> MachineSummary {
    MachineSummary {
        automation_id: r.spec.automation_id.clone(), label: r.spec.label.clone(), revision: r.spec.revision,
        spec_digest: r.spec_digest.clone(), current_state: r.current_state.clone(),
        lifecycle: r.lifecycle.clone(), transition_count: r.transition_count, attempt_generation: r.attempt_generation,
    }
}

pub(crate) fn dispatch(_tx: &Transaction, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<ToolDispatch> {
    if step.actor != "core" { return Ok(refused(ToolRefusalCode::ToolNotGranted)); }
    dispatch_in_workspace(&std::env::current_dir()?, call.arguments)
}

pub(crate) fn dispatch_in_workspace(workspace: &Path, arguments: &str) -> Result<ToolDispatch> {
    let Ok(args) = serde_json::from_str::<TemperAutomationArgs>(arguments) else {
        return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid));
    };
    let store_path = match resolve_store_path(workspace, args.workspace.as_deref()) { Ok(p) => p, Err(r) => return Ok(r) };
    match args.action.as_str() {
        "validate_preview" => {
            let Some(raw) = args.spec_json.as_deref() else { return Ok(fail("missing_spec_json", "spec_json required")); };
            match parse_and_validate_spec(raw) { Ok((_, s)) => complete(&s), Err(r) => Ok(r) }
        }
        "list" => match load_store(&store_path) {
            Ok(s) => complete(&ListOutput { schema_version: STORE_SCHEMA, automations: s.machines.iter().map(summarize).collect() }),
            Err(r) => Ok(r),
        },
        "inspect" => {
            let Some(id) = args.automation_id.as_deref().filter(|s| valid_id(s)) else { return Ok(fail("invalid_automation_id", "valid automation_id required")); };
            match load_store(&store_path) {
                Ok(s) => match s.machines.iter().find(|m| m.spec.automation_id == id) {
                    Some(rec) => complete(rec), None => Ok(fail("automation_not_found", format!("automation {id} not found"))),
                },
                Err(r) => Ok(r),
            }
        }
        "deploy" | "revise" => {
            let Some(raw) = args.spec_json.as_deref() else { return Ok(fail("missing_spec_json", "spec_json required")); };
            let (spec, summary) = match parse_and_validate_spec(raw) { Ok(p) => p, Err(r) => return Ok(r) };
            if let Err(r) = require_approval(&summary.spec_digest, args.approval_digest.as_deref()) { return Ok(r); }
            let writer = match StoreWriter::acquire(&store_path) { Ok(w) => w, Err(r) => return Ok(r) };
            let mut store = match writer.load() { Ok(s) => s, Err(r) => return Ok(r) };
            let existing = store.machines.iter().position(|m| m.spec.automation_id == spec.automation_id);
            let generation = match (args.action.as_str(), existing) {
                ("deploy", Some(_)) => return Ok(fail("automation_already_exists", "use revise for existing automation")),
                ("deploy", None) if store.machines.len() >= AUTOMATIONS_MAX => return Ok(fail("automation_limit_reached", "limit reached")),
                ("deploy", None) => 1,
                ("revise", None) => return Ok(fail("automation_not_found", "cannot revise unknown automation")),
                ("revise", Some(i)) if spec.revision <= store.machines[i].spec.revision => return Ok(fail("non_monotonic_revision", "revision must exceed active")),
                ("revise", Some(i)) => store.machines[i].attempt_generation.saturating_add(1),
                _ => 1,
            };
            let record = StateMachineRecord {
                current_state: spec.initial_state.clone(), spec_digest: summary.spec_digest.clone(),
                state_visits: BTreeMap::from([(spec.initial_state.clone(), 1)]), spec,
                lifecycle: "active".to_owned(), transition_count: 0, attempt_generation: generation,
                seq: 0, history: Vec::new(), dedupe_keys: Vec::new(), paused_reason: None,
                failed_reason: None, last_event_at_ms: Some(now_ms()),
            };
            if let Some(i) = existing { store.machines[i] = record.clone(); } else { store.machines.push(record.clone()); }
            if let Err(r) = writer.save(&mut store) { return Ok(r); }
            complete(&summarize(&record))
        }
        "pause" | "resume" | "remove" => {
            let Some(id) = args.automation_id.as_deref().filter(|s| valid_id(s)) else { return Ok(fail("invalid_automation_id", "valid automation_id required")); };
            let writer = match StoreWriter::acquire(&store_path) { Ok(w) => w, Err(r) => return Ok(r) };
            let mut store = match writer.load() { Ok(s) => s, Err(r) => return Ok(r) };
            let Some(i) = store.machines.iter().position(|m| m.spec.automation_id == id) else { return Ok(fail("automation_not_found", "not found")); };
            let digest = store.machines[i].spec_digest.clone();
            if let Err(r) = require_approval(&digest, args.approval_digest.as_deref()) { return Ok(r); }
            let ts = now_ms();
            let out = match args.action.as_str() {
                "pause" => {
                    let rec = &mut store.machines[i];
                    if rec.lifecycle != "active" { return Ok(fail("cannot_pause", "only active automations can pause")); }
                    rec.lifecycle = "paused".to_owned();
                    rec.paused_reason = Some(args.reason.unwrap_or_else(|| "owner_paused".to_owned()));
                    rec.last_event_at_ms = Some(ts);
                    summarize(rec)
                }
                "resume" => {
                    let rec = &mut store.machines[i];
                    if rec.lifecycle != "paused" { return Ok(fail("cannot_resume", "only paused automations can resume")); }
                    rec.lifecycle = "active".to_owned();
                    rec.paused_reason = None;
                    rec.attempt_generation = rec.attempt_generation.saturating_add(1);
                    rec.last_event_at_ms = Some(ts);
                    summarize(rec)
                }
                "remove" => summarize(&store.machines.remove(i)),
                _ => return Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
            };
            if let Err(r) = writer.save(&mut store) { return Ok(r); }
            complete(&out)
        }
        _ => Ok(refused(ToolRefusalCode::ToolArgumentsInvalid)),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[expect(clippy::disallowed_types, reason = "tests decode wire tool output JSON")]
    type WireJson = serde_json::Value;

    fn sample_spec(rev: u64) -> String {
        format!(
            r#"{{"automation_id":"watch-build","label":"Watch build","revision":{rev},"initial_state":"watching","states":[{{"name":"watching","terminal":false}},{{"name":"done","terminal":true}}],"transitions":[{{"from_state":"watching","to_state":"done","on_event":"build-done","action":{{"kind":"notify_owner","target":"owner","parameters":{{}}}}}}],"grants":["notify_owner"]}}"#
        )
    }

    fn test_workspace(label: &str, test: impl FnOnce(&Path) -> Result<()>) -> Result<()> {
        let timestamp = SystemTime::now().duration_since(UNIX_EPOCH)?.as_nanos();
        let path = std::env::temp_dir().join(format!("temper-{label}-{}-{timestamp}", std::process::id()));
        fs::create_dir(&path)?;
        let result = test(&path);
        let cleanup = fs::remove_dir_all(&path);
        result?;
        Ok(cleanup?)
    }

    fn deploy_request(revision: u64) -> Result<String> {
        let spec = sample_spec(revision);
        let (_, validation) = parse_and_validate_spec(&spec)
            .map_err(|_| anyhow::anyhow!("fixture spec rejected"))?;
        Ok(serde_json::json!({
            "action": "deploy", "spec_json": spec, "approval_digest": validation.spec_digest,
        }).to_string())
    }

    #[test]
    fn peer_flock_fences_both_mutation_paths_without_blocking_readers() -> Result<()> {
        test_workspace("shared-lock", |root| {
            let first = root.join("first");
            let second = root.join("second");
            fs::create_dir(&first)?;
            fs::create_dir(&second)?;
            let deploy = deploy_request(1)?;
            assert!(matches!(dispatch_in_workspace(&first, &deploy)?, ToolDispatch::Completed { .. }));
            let store = first.join(".synth/temper/automations.json");
            let lock_path = store.with_extension("json.lock");
            let peer = OpenOptions::new().read(true).write(true).open(&lock_path)?;
            let inode = peer.metadata()?.ino();
            assert_eq!(unsafe { libc::flock(peer.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) }, 0);
            let before = fs::read(&store)?;
            let (spec, validation) = parse_and_validate_spec(&sample_spec(1))
                .map_err(|_| anyhow::anyhow!("fixture spec rejected"))?;
            let pause = serde_json::json!({
                "action": "pause", "automation_id": spec.automation_id,
                "approval_digest": validation.spec_digest,
            }).to_string();
            let mut revise: WireJson = serde_json::from_str(&deploy_request(2)?)?;
            revise["action"] = serde_json::json!("revise");
            for request in [&pause, &revise.to_string()] {
                assert!(matches!(dispatch_in_workspace(&first, request)?,
                    ToolDispatch::RefusedWith { refusal, .. } if refusal.code == "store_busy"));
            }
            assert_eq!(fs::read(&store)?, before);
            for request in [
                r#"{"action":"list"}"#,
                r#"{"action":"inspect","automation_id":"watch-build"}"#,
            ] {
                assert!(matches!(dispatch_in_workspace(&first, request)?, ToolDispatch::Completed { .. }));
            }
            assert!(matches!(dispatch_in_workspace(&second, &deploy)?, ToolDispatch::Completed { .. }));

            let mut peer_store: WireJson = serde_json::from_slice(&before)?;
            peer_store["outputs"]["peer"] = serde_json::json!("retained");
            let temporary = store.with_extension("peer.tmp");
            fs::write(&temporary, serde_json::to_vec(&peer_store)?)?;
            fs::rename(temporary, &store)?;
            drop(peer);

            assert!(matches!(dispatch_in_workspace(&first, &pause)?, ToolDispatch::Completed { .. }));
            let saved: WireJson = serde_json::from_slice(&fs::read(&store)?)?;
            assert_eq!(saved["machines"][0]["lifecycle"], "paused");
            assert_eq!(saved["outputs"]["peer"], "retained");
            assert_eq!(fs::metadata(lock_path)?.ino(), inode);
            Ok(())
        })
    }

    #[test]
    fn refuses_a_symlinked_writer_lock_without_following_it() -> Result<()> {
        test_workspace("lock-symlink", |root| {
            let directory = root.join(".synth/temper");
            fs::create_dir_all(&directory)?;
            let unrelated = root.join("unrelated");
            fs::write(&unrelated, b"unchanged")?;
            std::os::unix::fs::symlink(&unrelated, directory.join("automations.json.lock"))?;
            assert!(matches!(dispatch_in_workspace(root, &deploy_request(1)?)?,
                ToolDispatch::RefusedWith { refusal, .. } if refusal.code == "store_lock_failed"));
            assert_eq!(fs::read(unrelated)?, b"unchanged");
            assert!(!directory.join("automations.json").exists());
            Ok(())
        })
    }

    #[test]
    fn lifecycle_and_fail_closed_validation() -> Result<()> {
        let dir = std::env::temp_dir().join(format!("temper-auto-test-{}-{}", std::process::id(), now_ms()));
        fs::create_dir_all(&dir)?;
        let res = (|| -> Result<()> {
            let ToolDispatch::Completed { output_json } = dispatch_in_workspace(&dir, &serde_json::json!({"action": "validate_preview", "spec_json": sample_spec(1)}).to_string())? else { anyhow::bail!("preview failed"); };
            let digest = serde_json::from_str::<WireJson>(&output_json)?["output"]["spec_digest"].as_str().ok_or_else(|| anyhow::anyhow!("missing digest"))?.to_owned();
            assert_eq!(digest.len(), 64);
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "deploy", "spec_json": sample_spec(1)}).to_string())?, ToolDispatch::RefusedWith { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "list", "workspace": "/tmp"}).to_string())?, ToolDispatch::RefusedWith { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "deploy", "spec_json": sample_spec(1), "approval_digest": digest}).to_string())?, ToolDispatch::Completed { .. }));
            assert!(dir.join(".synth/temper/automations.json").is_file());
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "inspect", "automation_id": "watch-build"}).to_string())?, ToolDispatch::Completed { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "list"}).to_string())?, ToolDispatch::Completed { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "pause", "automation_id": "watch-build", "approval_digest": digest}).to_string())?, ToolDispatch::Completed { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "resume", "automation_id": "watch-build", "approval_digest": digest}).to_string())?, ToolDispatch::Completed { .. }));
            let ToolDispatch::Completed { output_json: v2_out } = dispatch_in_workspace(&dir, &serde_json::json!({"action": "validate_preview", "spec_json": sample_spec(2)}).to_string())? else { anyhow::bail!("v2 preview failed"); };
            let d2 = serde_json::from_str::<WireJson>(&v2_out)?["output"]["spec_digest"].as_str().ok_or_else(|| anyhow::anyhow!("missing d2"))?.to_owned();
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "revise", "spec_json": sample_spec(2), "approval_digest": d2}).to_string())?, ToolDispatch::Completed { .. }));
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "remove", "automation_id": "watch-build", "approval_digest": d2}).to_string())?, ToolDispatch::Completed { .. }));
            let cyclic = r#"{"automation_id":"loop","label":"Loop","initial_state":"a","states":[{"name":"a","terminal":false},{"name":"done","terminal":true}],"transitions":[{"from_state":"a","to_state":"a","on_event":"tick","action":{"kind":"noop","target":"self"}},{"from_state":"a","to_state":"done","on_event":"stop","action":{"kind":"noop","target":"self"}}]}"#;
            assert!(matches!(dispatch_in_workspace(&dir, &serde_json::json!({"action": "validate_preview", "spec_json": cyclic}).to_string())?, ToolDispatch::RefusedWith { .. }));
            Ok(())
        })();
        let _ = fs::remove_dir_all(&dir);
        res
    }
}
