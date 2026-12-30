//! The tools of a session in a box. They replace every other tool, and each works in the box alone.
//!
//! Actor: Core of a boxed session. Operation: run a command; read, write, edit, list or search
//! files. Resource: the box's own copy of the package. Authority: the person's yes when the box
//! started, so nothing here asks again: a box has no network, and nothing leaves it but its patch.
//!
//! A call is journaled, then done between journal phases like a call of the MCP host. After a call
//! that can change files, the changes are kept in the state folder ([`super::saved`]).
use std::{path::Path, time::Duration};

use anyhow::{Context, Result};
use engine_core::limits::{BOX_LISTED_FILES_MAX, SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX};
use rusqlite::{Connection, Transaction, params};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use sha2::{Digest, Sha256};

use super::{
    AgentBox, BoxCommand, BoxEnding, BoxFault, BoxPath, BoxRefusal, BoxStage, Capture, Stop,
    saved::{Saved, Summary},
    session::{boxed, contents, note_changes, with_box},
};
use crate::{
    effect_refusal::{EffectRefusal, bounded_cause},
    step_loop::StepJournal,
    tool_registry::{FunctionTool, StepContext, ToolCall, ToolDispatch, ToolRefusalCode, complete, refused_with},
    turn_steps::{CallState, StepKey, record_call_settled},
};

const CORE: &str = "core";
/// How much of one text a tool gives to the model. The rest is named and can be asked for.
const PAGE_BYTES: usize = crate::command_result::PAGE_BYTES;
const LOOK_AGAIN: Duration = Duration::from_millis(50);

struct Tool {
    name: &'static str,
    description: &'static str,
    parameters: &'static str,
    read: fn(&str) -> serde_json::Result<Request>,
}

const TOOLS: [Tool; 6] = [
    Tool {
        name: "box_command",
        description: "Run one command in the box and wait for it. argv is the program and its arguments; for a shell line use [\"/bin/sh\",\"-c\",LINE]. cwd is a folder in the package, or null for its root. The box has no network. Nothing the command starts runs on after it. Long output is cut in the middle: write it to a file and read that instead.",
        parameters: r#"{"type":"object","properties":{"argv":{"type":"array","items":{"type":"string"},"minItems":1},"cwd":{"type":["string","null"]},"timeout_seconds":{"type":"integer","minimum":1,"maximum":1800}},"required":["argv","cwd","timeout_seconds"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::Command),
    },
    Tool {
        name: "box_read",
        description: "Read one text file of the box. path is relative to the package's root. offset is a byte offset, 0 for the start; next_offset says where to go on and is null at the end.",
        parameters: r#"{"type":"object","properties":{"path":{"type":"string"},"offset":{"type":"integer","minimum":0}},"required":["path","offset"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::Read),
    },
    Tool {
        name: "box_write",
        description: "Create or replace one file of the box with content. Folders on the way are made.",
        parameters: r#"{"type":"object","properties":{"path":{"type":"string"},"content":{"type":"string"}},"required":["path","content"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::Write),
    },
    Tool {
        name: "box_edit",
        description: "Change one place in a text file of the box. old_text must stand in the file exactly once, with its spaces and line ends; new_text takes its place.",
        parameters: r#"{"type":"object","properties":{"path":{"type":"string"},"old_text":{"type":"string"},"new_text":{"type":"string"}},"required":["path","old_text","new_text"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::Edit),
    },
    Tool {
        name: "box_search",
        description: "Find the lines that hold text exactly, in the text files of the box. folder is a folder in the package, or null for all of it.",
        parameters: r#"{"type":"object","properties":{"text":{"type":"string"},"folder":{"type":["string","null"]}},"required":["text","folder"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::Search),
    },
    Tool {
        name: "box_list",
        description: "List the files of the box with their sizes. folder is a folder in the package, or null for all of it.",
        parameters: r#"{"type":"object","properties":{"folder":{"type":["string","null"]}},"required":["folder"],"additionalProperties":false}"#,
        read: |text| read(text).map(Request::List),
    },
];

fn read<T: DeserializeOwned>(text: &str) -> serde_json::Result<T> {
    serde_json::from_str(text)
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct CommandArgs {
    argv: Vec<String>,
    cwd: Option<String>,
    timeout_seconds: u64,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ReadArgs {
    path: String,
    offset: usize,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct WriteArgs {
    path: String,
    content: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct EditArgs {
    path: String,
    old_text: String,
    new_text: String,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct SearchArgs {
    text: String,
    folder: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct ListArgs {
    folder: Option<String>,
}

#[derive(Clone, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
enum Request {
    Command(CommandArgs),
    Read(ReadArgs),
    Write(WriteArgs),
    Edit(EditArgs),
    Search(SearchArgs),
    List(ListArgs),
}

/// The tools of ACTOR in RUN, when RUN runs in a box: all of them, or none for another actor than Core.
pub(crate) fn definitions(db: &Connection, run: &str, actor: &str) -> Result<Option<Vec<FunctionTool>>> {
    if !boxed(db, run)? {
        return Ok(None);
    }
    if actor != CORE {
        return Ok(Some(Vec::new()));
    }
    TOOLS
        .iter()
        .map(|tool| {
            let parameters = serde_json::from_str(tool.parameters).with_context(|| format!("tool_schema_invalid tool={}", tool.name))?;
            Ok(FunctionTool { kind: "function", name: tool.name, description: tool.description, parameters, strict: true })
        })
        .collect::<Result<_>>()
        .map(Some)
}

/// Take a call of a boxed session. `None` when the session does not run in a box; then nothing here applies.
pub(crate) fn dispatch(tx: &Transaction<'_>, step: &StepContext<'_>, call: &ToolCall<'_>) -> Result<Option<ToolDispatch>> {
    if !boxed(tx, step.run)? {
        return Ok(None);
    }
    let Some(tool) = TOOLS.iter().find(|tool| tool.name == call.name && step.actor == CORE) else {
        let cause = format!("{} works on the user's computer, and this session runs in a box. Use the box_ tools", call.name);
        let refusal = EffectRefusal { code: "tool_not_in_box".to_owned(), stage: "tool_dispatch".to_owned(), cause: bounded_cause(&cause) };
        return Ok(Some(refused_with(ToolRefusalCode::ToolNotInBox, refusal)));
    };
    let Ok(request) = (tool.read)(call.arguments) else {
        return Ok(Some(crate::tool_registry::refused(ToolRefusalCode::ToolArgumentsInvalid)));
    };
    if let Some(refusal) = crate::session_label::before_box(tx, step, contents(tx, step.run)?)? {
        return Ok(Some(refused_with(ToolRefusalCode::Domain(crate::domain_refusal::DomainRefusalCode::OffLimits), refusal)));
    }
    let request = serde_json::to_string(&request)?;
    tx.execute(
        "INSERT INTO boxed_calls VALUES(?,?,?,?,?) ON CONFLICT DO NOTHING",
        params![step.run, step.turn, step.step, call.call_id, request],
    )?;
    Ok(Some(ToolDispatch::AwaitingHost { digest: format!("{:x}", Sha256::digest(request.as_bytes())) }))
}

/// The calls of KEY that wait for [`run_step`], in call order.
pub(crate) fn waiting(tx: &Transaction<'_>, key: &StepKey<'_>) -> Result<Vec<String>> {
    Ok(tx
        .prepare_cached(
            "SELECT r.call_id FROM boxed_calls r JOIN turn_step_calls c USING(run,turn,step,call_id)
             WHERE r.run=?1 AND r.turn=?2 AND r.step=?3 AND c.state=?4 ORDER BY c.ordinal",
        )?
        .query_map(params![key.run, key.turn, key.step, CallState::Pending.as_str()], |row| row.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// Do every waiting call of the step in the box and settle it. CANCELLED ends the call that runs.
pub(crate) async fn run_step<J: StepJournal>(journal: &J, run: &str, turn: &str, step: u32, cancelled: &(dyn Fn() -> bool + Sync)) -> Result<()> {
    let (of, owned_turn) = (run.to_owned(), turn.to_owned());
    let (state, calls) = journal
        .transact(move |db| {
            let tx = db.transaction()?;
            let key = StepKey { run: &of, turn: &owned_turn, step };
            let mut found = Vec::new();
            for call in waiting(&tx, &key)? {
                let request: String = tx.query_row(
                    "SELECT request FROM boxed_calls WHERE run=? AND turn=? AND step=? AND call_id=?",
                    params![key.run, key.turn, key.step, call],
                    |row| row.get(0),
                )?;
                found.push((call, serde_json::from_str::<Request>(&request).context("agent_box_request")?));
            }
            // A session with no box needs no folder for one.
            let state = (!found.is_empty()).then(|| crate::research_actions::state_directory(&tx)).transpose()?;
            Ok((state, found))
        })
        .await?;
    let Some(state) = state else { return Ok(()) };
    for (call, request) in calls {
        if cancelled() {
            return Ok(());
        }
        let stop = Stop::default();
        let (of, state, held) = (run.to_owned(), state.clone(), stop.clone());
        let mut work = tokio::task::spawn_blocking(move || perform(&of, &state, &request, &held));
        let done = loop {
            tokio::select! {
                done = &mut work => break done.context("agent_box_call_task")?,
                () = tokio::time::sleep(LOOK_AGAIN) => if cancelled() { stop.stop() },
            }
        };
        let (of, turn) = (run.to_owned(), turn.to_owned());
        journal
            .transact(move |db| {
                let tx = db.transaction()?;
                let key = StepKey { run: &of, turn: &turn, step };
                let settled = match done {
                    Ok((output, kept)) => {
                        if let Some(kept) = kept {
                            note_changes(&tx, &of, &kept)?;
                        }
                        complete(&output)?
                    }
                    Err(refusal) => refused_with(ToolRefusalCode::BoxRefused, refusal.into()),
                };
                record_call_settled(&tx, &key, &call, &settled.settled_output().context("agent_box_call_unsettled")?)?;
                tx.commit()?;
                Ok(())
            })
            .await?;
    }
    Ok(())
}

#[derive(Serialize)]
#[serde(untagged)]
enum Output {
    Command { ending: BoxEnding, stdout: Page, stderr: Page, #[serde(flatten)] kept: Kept },
    Read { path: String, file_bytes: usize, content: String, next_offset: Option<usize> },
    Written { path: String, bytes: usize, #[serde(flatten)] kept: Kept },
    Found { lines: Vec<Line>, cut: bool },
    Listed { files: Vec<File>, total: usize },
}

/// Empty when the changes were kept. The model must know when they were not.
#[derive(Default, Serialize)]
struct Kept {
    #[serde(skip_serializing_if = "Option::is_none")]
    changes_not_kept: Option<String>,
}

#[derive(Serialize)]
struct Page {
    text: String,
    bytes: u64,
    /// Bytes between the start and the end that `text` does not hold.
    #[serde(skip_serializing_if = "is_zero")]
    left_out: u64,
}

#[expect(clippy::trivially_copy_pass_by_ref, reason = "serde gives a reference")]
fn is_zero(value: &u64) -> bool {
    *value == 0
}

#[derive(Serialize)]
struct Line {
    path: String,
    line: u64,
    text: String,
}

#[derive(Serialize)]
struct File {
    path: String,
    bytes: u64,
}

/// The start and the end of an output: a failure is mostly told at the end.
fn page(capture: &Capture) -> Page {
    let whole = &capture.bytes;
    if whole.len() <= PAGE_BYTES {
        return Page { text: capture.text(), bytes: capture.total, left_out: capture.total - whole.len() as u64 };
    }
    let (start, end) = (&whole[..PAGE_BYTES / 4], &whole[whole.len() - PAGE_BYTES * 3 / 4..]);
    let text = format!("{}\n[cut]\n{}", String::from_utf8_lossy(start), String::from_utf8_lossy(end));
    Page { text, bytes: capture.total, left_out: capture.total - (start.len() + end.len()) as u64 }
}

fn folder(named: Option<&String>) -> Result<Option<BoxPath>, BoxRefusal> {
    named.filter(|named| !matches!(named.as_str(), "" | ".")).map(|named| BoxPath::parse(named)).transpose()
}

/// Keep what the box changed. A call that worked stays done when that fails.
fn keep(open: &mut dyn AgentBox, state: &Path, run: &str) -> (Kept, Option<Summary>) {
    // Not the call's own stop: what a stopped command did is still kept.
    match open.patch(&Stop::default()).and_then(|patch| Saved::from(patch).keep(state, run)) {
        Ok(summary) => (Kept::default(), Some(summary)),
        Err(refusal) => (Kept { changes_not_kept: Some(refusal.to_string()) }, None),
    }
}

fn text_of(open: &mut dyn AgentBox, path: &BoxPath, stop: &Stop) -> Result<String, BoxRefusal> {
    String::from_utf8(open.read(path, stop)?)
        .map_err(|_| BoxRefusal::new(BoxFault::FileRefused, BoxStage::Files, &format!("{} is not UTF-8 text", path.as_str())))
}

fn perform(run: &str, state: &Path, request: &Request, stop: &Stop) -> Result<(Output, Option<Summary>), BoxRefusal> {
    let arguments = |cause: &str| BoxRefusal::new(BoxFault::PathInvalid, BoxStage::Files, cause);
    with_box(run, stop, |open| match request {
        Request::Command(args) => {
            if !(1..=SCRIPT_LAUNCH_TIMEOUT_SECONDS_MAX).contains(&args.timeout_seconds) || args.argv.is_empty() {
                return Err(BoxRefusal::new(BoxFault::PathInvalid, BoxStage::Command, "give a program and a time of 1 to 1800 seconds"));
            }
            let command = BoxCommand { argv: args.argv.clone(), cwd: folder(args.cwd.as_ref())?, timeout: Duration::from_secs(args.timeout_seconds) };
            let done = open.run(&command, stop)?;
            let (kept, summary) = keep(open, state, run);
            Ok((Output::Command { ending: done.ending, stdout: page(&done.stdout), stderr: page(&done.stderr), kept }, summary))
        }
        Request::Read(args) => {
            let path = BoxPath::parse(&args.path)?;
            let text = text_of(open, &path, stop)?;
            let start = (args.offset..=text.len()).find(|at| text.is_char_boundary(*at))
                .ok_or_else(|| arguments(&format!("{} holds {} bytes", args.path, text.len())))?;
            let end = text.floor_char_boundary(start + PAGE_BYTES);
            Ok((Output::Read { path: args.path.clone(), file_bytes: text.len(), content: text[start..end].to_owned(), next_offset: (end < text.len()).then_some(end) }, None))
        }
        Request::Write(args) => write(open, state, run, &args.path, &args.content, stop),
        Request::Edit(args) => {
            let text = text_of(open, &BoxPath::parse(&args.path)?, stop)?;
            let places = if args.old_text.is_empty() { 0 } else { text.matches(&args.old_text).count() };
            if places != 1 {
                return Err(arguments(&format!("old_text stands in {} {places} times; it must be exactly once", args.path)));
            }
            write(open, state, run, &args.path, &text.replacen(&args.old_text, &args.new_text, 1), stop)
        }
        Request::Search(args) => {
            if args.text.is_empty() {
                return Err(arguments("give the text to find"));
            }
            let found = open.search(&args.text, folder(args.folder.as_ref())?.as_ref(), stop)?;
            let mut room = PAGE_BYTES;
            let total = found.lines.len();
            let lines: Vec<Line> = found.lines.into_iter()
                .map_while(|found| {
                    let line = Line { path: found.path.as_str().to_owned(), line: found.line, text: found.text };
                    room = room.checked_sub(line.path.len() + line.text.len())?;
                    Some(line)
                })
                .collect();
            let cut = found.cut || lines.len() < total;
            Ok((Output::Found { lines, cut }, None))
        }
        Request::List(args) => {
            let listed = open.list(folder(args.folder.as_ref())?.as_ref(), stop)?;
            let total = listed.len();
            let files = listed.into_iter().take(BOX_LISTED_FILES_MAX).map(|file| File { path: file.path.as_str().to_owned(), bytes: file.bytes }).collect();
            Ok((Output::Listed { files, total }, None))
        }
    })
}

fn write(open: &mut dyn AgentBox, state: &Path, run: &str, path: &str, content: &str, stop: &Stop) -> Result<(Output, Option<Summary>), BoxRefusal> {
    open.write(&BoxPath::parse(path)?, content.as_bytes(), stop)?;
    let (kept, summary) = keep(open, state, run);
    Ok((Output::Written { path: path.to_owned(), bytes: content.len(), kept }, summary))
}
