//! A checkpoint can narrow the approved directories to a list of pinned files.
//! Listing enumerates the authorized manifest, never siblings in the directory.
use super::images::Shown;
use super::*;
use crate::tool_registry::{
    FunctionTool, StepContext, ToolDispatch, ToolRefusalCode, complete, refused,
};
use std::ffi::CString;
use std::fs::File;
use std::io::Read;
use std::os::unix::fs::MetadataExt;

const MAX_FILE: u64 = 2_097_152;
const MAX_TEXT: usize = 16_384;
pub(super) const READ: &str = "advisor_read";
pub(crate) const NAMES: [&str; 3] = ["advisor_list", READ, "advisor_count"];
const SCHEMA: &str = r#"{"type":"object","properties":{"root":{"type":"integer","minimum":0,"maximum":7},"path":{"type":"string","maxLength":240}},"required":["root","path"],"additionalProperties":false}"#;
const DESCRIPTIONS: [&str; 3] = [
    "List files approved for this checkpoint under one root. Use an empty relative path for all approved files.",
    "Read approved UTF-8 text, or view an approved PNG, at the exact checkpoint revision. The result says when an image was not viewed.",
    "Count bytes and verify the digest of one approved relative file at this checkpoint.",
];

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Root {
    path: String,
    device: u64,
    inode: u64,
}

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Pin {
    root: usize,
    path: String,
    pub(super) sha256: String,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Query {
    root: usize,
    path: String,
}

fn valid_path(path: &str) -> Result<()> {
    ensure!(
        !path.is_empty() && path.len() <= 240 && !path.chars().any(char::is_control),
        "invalid_path"
    );
    ensure!(!path.starts_with('/'), "outside_root");
    for part in path.split('/') {
        ensure!(part != "..", "parent_traversal");
        ensure!(!part.is_empty() && !part.starts_with('.'), "hidden_path");
    }
    ensure!(
        crate::credential_files::credential_file(path).is_none(),
        "credential_file"
    );
    Ok(())
}

fn open(parent: &File, name: &str, directory: bool) -> Result<File> {
    let name = CString::new(name)?;
    let flags = libc::O_RDONLY | libc::O_NONBLOCK | if directory { libc::O_DIRECTORY } else { 0 };
    crate::files::open_at(parent, &name, flags).map_err(|error| {
        let code = match error.raw_os_error() {
            Some(libc::ELOOP | libc::ENOTDIR) => "symlink_or_not_directory",
            Some(libc::ENOENT) => "missing",
            Some(libc::EACCES | libc::EPERM) => "inaccessible",
            _ => "unavailable",
        };
        anyhow::anyhow!(code)
    })
}

impl Root {
    pub(super) fn open(&self) -> Result<File> {
        ensure!(
            self.path.starts_with('/')
                && self.path.len() <= 4096
                && crate::credential_files::credential_file(&self.path).is_none(),
            "invalid_root"
        );
        let mut dir = File::open("/")?;
        for part in self.path[1..].split('/') {
            ensure!(!matches!(part, "" | "." | ".."), "invalid_root");
            dir = open(&dir, part, true)?;
        }
        let metadata = dir.metadata()?;
        ensure!(
            metadata.is_dir() && self.device == metadata.dev() && self.inode == metadata.ino(),
            "root_changed"
        );
        Ok(dir)
    }

    fn bytes(&self, pin: &Pin) -> Result<Vec<u8>> {
        valid_path(&pin.path)?;
        ensure!(
            crate::credential_files::credential_file(&format!("{}/{}", self.path, pin.path))
                .is_none(),
            "credential_file"
        );
        let mut file = self.open()?;
        let mut parts = pin.path.split('/').peekable();
        while let Some(name) = parts.next() {
            file = open(&file, name, parts.peek().is_some())?;
        }
        let meta = file.metadata()?;
        ensure!(
            meta.is_file() && meta.nlink() == 1 && meta.dev() == self.device,
            "regular_file_required"
        );
        ensure!(meta.len() <= MAX_FILE, "file_too_large");
        let mut data = Vec::new();
        file.take(MAX_FILE + 1).read_to_end(&mut data)?;
        ensure!(
            (data.len() as u64) == meta.len() && digest(&data) == pin.sha256,
            "content_changed"
        );
        Ok(data)
    }
}

fn invalid(failed_check: &'static str) -> crate::fault::Refusal {
    crate::domain_refusal::DomainRefusalCode::AdvisorEvidenceInvalid.required(None, failed_check)
}

pub(super) fn manifest(roots: &[Root], files: &[Pin], count: u32, tree: &str) -> Result<()> {
    ensure!(
        files.len() <= 64 && count as usize == files.len(),
        invalid("manifest_count")
    );
    let mut previous = None;
    for pin in files {
        valid_path(&pin.path).map_err(|error| error.context(invalid("manifest_path")))?;
        ensure!(
            pin.root < roots.len() && hex_digest(&pin.sha256),
            invalid("manifest_root")
        );
        let key = (pin.root, pin.path.as_str());
        ensure!(
            previous.is_none_or(|prior| prior < key),
            invalid("manifest_order")
        );
        previous = Some(key);
    }
    ensure!(
        digest(&serde_json::to_vec(files)?) == tree,
        invalid("manifest_digest")
    );
    Ok(())
}

pub(crate) fn offer(
    tx: &Transaction<'_>,
    run: &str,
    turn: &str,
    actor: &str,
    tools: &mut Vec<FunctionTool>,
) -> Result<()> {
    if actor != "advisor" {
        return Ok(());
    }
    let Some(a) = lookup(tx, run)? else {
        return Ok(());
    };
    tools.retain(|tool| tool.name == "notify_user");
    if a.revoked.is_some()
        || paused(tx, run)?
        || owner_lease(tx, run, &a).is_err()
        || a.binding.roots.is_empty()
        || !delivery::current(tx, run, turn, a.position)?
    {
        return Ok(());
    }
    let effective = crate::agent_tools::side_tools(tx, run, actor)?;
    if a.binding.questions && effective.iter().any(|name| name == question::NAME) {
        tools.push(question::definition()?);
    }
    tools.extend(definitions()?.into_iter().filter(|tool| effective.iter().any(|name| name == tool.name)));
    Ok(())
}

pub(super) fn definitions() -> Result<Vec<FunctionTool>> {
    NAMES.into_iter().zip(DESCRIPTIONS).map(|(name, description)| Ok(FunctionTool {
        kind: "function",
        name,
        description,
        parameters: serde_json::from_str(SCHEMA)?,
        strict: true,
    })).collect()
}

struct Inspected {
    evidence: Value,
    content: Value,
    /// The PNG the model is shown.
    attached: Option<Vec<u8>>,
}

fn inspect(
    root: &Root,
    files: &[Pin],
    query: &Query,
    name: &str,
    shown: impl FnOnce(usize) -> Result<Shown>,
) -> Result<Inspected> {
    if name == "advisor_list" {
        root.open()?;
        if !query.path.is_empty() {
            valid_path(&query.path)?;
        }
        let prefix = format!("{}/", query.path);
        let visible: Vec<&Pin> = files
            .iter()
            .filter(|p| {
                p.root == query.root && (query.path.is_empty() || p.path.starts_with(&prefix))
            })
            .collect();
        let bytes = serde_json::to_vec(&visible)?;
        return Ok(Inspected {
            evidence: json!({"kind":"manifest","sha256":digest(&bytes),"bytes":bytes.len()}),
            content: json!(visible),
            attached: None,
        });
    }
    valid_path(&query.path)?;
    let pin = files
        .iter()
        .find(|p| p.root == query.root && p.path == query.path)
        .context("file_not_granted")?;
    let bytes = root.bytes(pin)?;
    let mut evidence = json!({"kind":"file","sha256":pin.sha256,"bytes":bytes.len()});
    if name == "advisor_count" {
        return Ok(Inspected {
            evidence,
            content: json!({"bytes":bytes.len()}),
            attached: None,
        });
    }
    if !bytes.starts_with(super::png::SIGNATURE) {
        ensure!(bytes.len() <= MAX_TEXT, "text_too_large");
        let content = json!(std::str::from_utf8(&bytes).context("unsupported_encoding")?);
        return Ok(Inspected {
            evidence,
            content,
            attached: None,
        });
    }
    let (width, height) = super::png::size(&bytes)?;
    let shown = shown(bytes.len())?;
    evidence["kind"] = json!("png");
    evidence["image"] = json!(shown);
    Ok(Inspected {
        evidence,
        content: json!({"image":shown,"width":width,"height":height}),
        attached: (shown == Shown::Attached).then_some(bytes),
    })
}

pub(crate) fn dispatch_read(
    tx: &Transaction<'_>,
    step: &StepContext<'_>,
    name: &str,
    args: &str,
) -> Result<Option<ToolDispatch>> {
    if step.actor != "advisor" {
        return Ok(None);
    }
    let Some(a) = lookup(tx, step.run)? else {
        return Ok(None);
    };
    let denied = || Some(refused(ToolRefusalCode::ToolNotGranted));
    if a.revoked.is_some()
        || paused(tx, step.run)?
        || check_profile(tx, step.run, &a.binding).is_err()
        || !delivery::current(tx, step.run, step.turn, a.position)?
        || !guidance::current(tx, step.run, step.turn)?
    {
        return Ok(denied());
    }
    let Ok(_lease) = owner_lease(tx, step.run, &a) else {
        return Ok(denied());
    };
    if name == "notify_user" {
        return Ok(None);
    }
    if (!NAMES.contains(&name) && name != question::NAME)
        || !crate::agent_tools::side_tools(tx, step.run, step.actor)?
            .iter()
            .any(|t| t == name)
    {
        return Ok(denied());
    }
    if name == question::NAME {
        return Ok(Some(question::dispatch(tx, step, &a, args)?));
    }
    let Ok(query) = serde_json::from_str::<Query>(args) else {
        return Ok(Some(refused(ToolRefusalCode::ToolArgumentsInvalid)));
    };
    let raw: String = tx.query_row(
        "SELECT input FROM angel_events WHERE run=? AND turn=?",
        params![step.run, step.turn],
        |r| r.get(0),
    )?;
    let event: delivery::Milestone = serde_json::from_str(&raw)?;
    let result = a
        .binding
        .roots
        .get(query.root)
        .context("outside_root")
        .and_then(|root| {
            inspect(root, &event.files, &query, name, |bytes| {
                super::images::decide(tx, step.run, step.turn, &a.binding, bytes)
            })
        });
    let Inspected {
        evidence: mut pin,
        content,
        attached,
    } = match result {
        Ok(inspected) => inspected,
        Err(error) => {
            let reason = error.to_string();
            let code = if reason.len() <= 48
                && reason.bytes().all(|b| b.is_ascii_lowercase() || b == b'_')
            {
                reason.as_str()
            } else {
                "read_failed"
            };
            let seq = fact(
                tx,
                step.run,
                "advisor.evidence",
                json!({"turn":step.turn,"status":"refused",
                "reason":code,"tool":name,"root":query.root,"generation":a.generation}),
            )?;
            return Ok(Some(complete(
                &json!({"status":"refused","code":code,"seq":seq}),
            )?));
        }
    };
    pin["path"] = json!(query.path);
    pin["root"] = json!(query.root);
    pin["revision"] = json!(event.revision);
    pin["tool"] = json!(name);
    let seq = fact(
        tx,
        step.run,
        "advisor.evidence",
        json!({"turn":step.turn,"status":"read",
        "reference":pin,"generation":a.generation}),
    )?;
    pin["seq"] = json!(seq);
    if let Some(png) = attached {
        crate::blobs::put(tx, step.run, &png)?;
    }
    tx.execute(
        "INSERT INTO angel_reads VALUES(?,?,?,?)",
        params![step.run, step.turn, seq, pin.to_string()],
    )?;
    Ok(Some(complete(
        &json!({"status":"read","reference":pin,"content":content}),
    )?))
}

/// Owner readback accepts only two journal ids. It cannot enlarge a grant or
/// turn a list/count receipt into a text read. Acknowledgement leaves the
/// original read inspectable until the checkpoint or permission changes.
pub(super) fn citation(
    tx: &Transaction<'_>,
    run: &str,
    generation: &str,
    message: i64,
    read_seq: i64,
) -> Result<Value> {
    let authority = active(tx, run, generation)?;
    let (input, raw, turn): (String, String, String) = tx
        .query_row(
            "SELECT e.input, r.evidence, m.turn FROM angel_messages m
         JOIN angel_events e ON e.run=m.run AND e.turn=m.turn
         JOIN angel_reads r ON r.run=m.run AND r.turn=m.turn AND r.seq<m.seq
         WHERE m.run=? AND m.seq=? AND r.seq=? AND e.position=? AND e.outcome='queued'",
            params![run, message, read_seq, authority.position],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .optional()?
        .context("advisor_citation_unavailable")?;
    ensure!(
        guidance::current(tx, run, &turn)?,
        "advisor_citation_unavailable"
    );
    let event: delivery::Milestone = serde_json::from_str(&input)?;
    let reference: Value = serde_json::from_str(&raw)?;
    let name = reference["tool"]
        .as_str()
        .context("advisor_citation_invalid")?;
    let query = Query {
        root: reference["root"]
            .as_u64()
            .context("advisor_citation_invalid")?
            .try_into()?,
        path: reference["path"]
            .as_str()
            .context("advisor_citation_invalid")?
            .to_owned(),
    };
    ensure!(
        reference["seq"] == read_seq
            && reference["revision"] == event.revision
            && NAMES.contains(&name)
            && crate::agent_tools::side_tools(tx, run, "advisor")?
                .iter()
                .any(|tool| tool == name),
        "advisor_citation_changed"
    );
    let root = authority
        .binding
        .roots
        .get(query.root)
        .context("outside_root")?;
    // What the Advisor was shown is history: use the recorded decision, not a new one.
    let recorded = |_| {
        serde_json::from_value(reference["image"].clone()).context("advisor_citation_invalid")
    };
    let Inspected {
        evidence: mut resolved,
        content,
        ..
    } = inspect(root, &event.files, &query, name, recorded)?;
    resolved["seq"] = json!(read_seq);
    resolved["tool"] = json!(name);
    resolved["root"] = json!(query.root);
    resolved["path"] = json!(query.path);
    resolved["revision"] = json!(event.revision);
    ensure!(resolved == reference, "advisor_citation_changed");
    Ok(json!({"message":message,"reference":reference,"content":content}))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::side_angel::tests::{RUN, fixture};

    /// The seeded roster grants the evidence tools, so only the missing binding withholds them.
    #[test]
    fn a_run_without_a_binding_gets_no_evidence_tool_and_keeps_its_own() -> Result<()> {
        let (_journal, mut db, _) = fixture(240)?;
        let tx = db.transaction()?;
        crate::wakes::policy::seed(&tx, RUN)?;
        let granted = crate::agent_tools::side_tools(&tx, RUN, "advisor")?;
        for name in NAMES {
            ensure!(
                granted.iter().any(|tool| tool == name),
                "{name}: {granted:?}"
            );
        }
        let mut tools = vec![question::definition()?];
        offer(&tx, RUN, "turn", "advisor", &mut tools)?;
        assert_eq!(
            tools.iter().map(|tool| tool.name).collect::<Vec<_>>(),
            [question::NAME]
        );
        Ok(())
    }
}
