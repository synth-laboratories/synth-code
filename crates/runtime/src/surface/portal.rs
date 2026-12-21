//! Run-scoped portal authority. A committed revision is also the mutation receipt.
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};
use anyhow::{Result, ensure};
use engine_core::portal::{Document, Input, Page, identifier};
use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior, params};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

pub(super) const SCHEMA: &str = "
CREATE TABLE IF NOT EXISTS portal_observations(
 run TEXT,name TEXT,host TEXT,rev INTEGER,page TEXT,mount TEXT,epoch INTEGER,metrics TEXT,PRIMARY KEY(run,name,host));
CREATE TABLE IF NOT EXISTS portal_turns(run TEXT,turn TEXT,PRIMARY KEY(run,turn));
CREATE TABLE IF NOT EXISTS portal_versions(
 run TEXT, name TEXT, rev INTEGER, mutation TEXT, fingerprint TEXT, digest TEXT,
 body TEXT, writer TEXT, PRIMARY KEY(run,name,rev), UNIQUE(run,mutation));
CREATE TABLE IF NOT EXISTS portal_pins(
 run TEXT,name TEXT,rev INTEGER,digest TEXT,PRIMARY KEY(run,name,rev));
CREATE TABLE IF NOT EXISTS portal_cursors(
 run TEXT,name TEXT,mount TEXT,page TEXT,epoch INTEGER,PRIMARY KEY(run,name,mount));";
const MAX_BYTES: usize = 24576;

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Request {
    pub request: Action,
}
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
pub enum Action {
    Simulate {
        name: String,
        base: u32,
        page: String,
        index: usize,
        input: Input,
    },
    Report {
        name: String,
        rev: u32,
        page: String,
        host: String,
        mount: String,
        epoch: u32,
        metrics: Metrics,
    },
    Feedback {
        name: String,
    },
    List,
    Pin {
        #[serde(default)]
        remove: bool,
        name: String,
        rev: u32,
    },
    Project {
        name: String,
        rev: u32,
        pages: Vec<String>,
    },
    Inspect {
        name: String,
        rev: Option<u32>,
    },
    Frame {
        name: String,
        mount: String,
        rev: Option<u32>,
    },
    Select {
        name: String,
        mount: String,
        page: String,
        base: u32,
        epoch: u32,
    },
    Edit {
        name: String,
        base: u32,
        mutation: String,
        change: Change,
    },
}
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum Change {
    Interact {
        page: String,
        index: usize,
        input: Input,
    },
    Put {
        document: Document,
    },
    Patch {
        page: Page,
    },
    Restore {
        rev: u32,
    },
    Fork {
        source: String,
        rev: u32,
    },
}
fn hash(data: &str) -> String {
    format!("{:x}", Sha256::digest(data.as_bytes()))
}
fn read(
    tx: &Transaction,
    run: &str,
    name: &str,
    rev: Option<u32>,
) -> Result<Option<(u32, String, Document)>> {
    let row = tx
        .query_row(
            "SELECT rev,digest,body FROM portal_versions
         WHERE run=?1 AND name=?2 AND (?3 IS NULL OR rev=?3)
         ORDER BY rev DESC LIMIT 1",
            params![run, name, rev],
            |r| {
                Ok((
                    r.get::<_, u32>(0)?,
                    r.get::<_, String>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    let Some((rev, digest, body)) = row else {
        return Ok(None);
    };
    ensure!(
        body.len() <= MAX_BYTES && hash(&body) == digest,
        "portal_integrity"
    );
    let doc: Document = serde_json::from_str(&body)?;
    ensure!(doc.valid(), "portal_schema");
    Ok(Some((rev, digest, doc)))
}
fn list(tx: &Transaction, run: &str, agent: bool) -> Result<Value> {
    let mut query = tx.prepare(
        "SELECT v.name,v.rev,json_extract(v.body,'$.title'),v.digest,v.writer,
    (SELECT group_concat(p.rev) FROM portal_pins p WHERE p.run=v.run AND p.name=v.name)
    FROM portal_versions v WHERE v.run=? AND (?=0 OR v.name GLOB 'agent-*')
    AND v.rev=(SELECT max(h.rev) FROM portal_versions h WHERE h.run=v.run AND h.name=v.name)
    ORDER BY v.name LIMIT 64",
    )?;
    let rows = query
        .query_map(params![run, agent], |row| {
            let pins = row.get::<_, Option<String>>(5)?;
            let pins = pins
                .as_deref()
                .unwrap_or_default()
                .split(',')
                .filter_map(|s| s.parse::<u32>().ok())
                .collect::<Vec<_>>();
            Ok(json!({
                "name": row.get::<_,String>(0)?,
                "revision": row.get::<_,u32>(1)?,
                "title": row.get::<_,String>(2)?,
                "digest": row.get::<_,String>(3)?,
                "writer": row.get::<_,String>(4)?,
                "pins": if agent {Vec::new()} else {pins}
            }))
        })?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    Ok(json!({
        "schema":"synth.portal/1", "items":rows, "max_bytes":MAX_BYTES,
        "max_pages":64,"blocks":["text","code","table","metric","graph","calc","slider","choice","form"]
    }))
}

fn edit(tx: &Transaction, run: &str, action: &Action, agent: bool) -> Result<Value> {
    let Action::Edit {
        name,
        base,
        mutation,
        change,
    } = action
    else {
        anyhow::bail!("portal_operation")
    };
    if !identifier(mutation) {
        return Ok(json!({"error":"invalid_mutation"}));
    }
    if !agent && name.starts_with("agent-") && !matches!(change, Change::Interact { .. }) {
        return Ok(json!({"error":"fork_agent_draft_first"}));
    }
    let writer = if agent { "agent" } else { "owner" };
    let fingerprint = hash(&serde_json::to_string(&(writer, action))?);
    let prior = tx
        .query_row(
            "SELECT fingerprint,rev,digest FROM portal_versions WHERE run=? AND mutation=?",
            params![run, mutation],
            |r| {
                Ok((
                    r.get::<_, String>(0)?,
                    r.get::<_, u32>(1)?,
                    r.get::<_, String>(2)?,
                ))
            },
        )
        .optional()?;
    if let Some((saved, rev, digest)) = prior {
        if saved != fingerprint {
            return Ok(json!({"error":"mutation_conflict"}));
        }
        return Ok(json!({"revision":rev,"digest":digest}));
    }
    let current = read(tx, run, name, None)?;
    let head = current.as_ref().map_or(0, |v| v.0);
    if *base != head {
        return Ok(json!({"error":"stale_revision","revision":head}));
    }
    if head >= 256
        || (head == 0
            && tx.query_row(
                "SELECT count(*) FROM portal_versions WHERE run=? AND rev=1",
                [run],
                |r| r.get::<_, u32>(0),
            )? >= 64)
    {
        return Ok(json!({"error":"library_full"}));
    }
    let doc = match change {
        Change::Put { document } => document.clone(),
        Change::Interact { page, index, input } => {
            let Some((_, _, mut doc)) = current else {
                return Ok(json!({"error":"missing_document"}));
            };
            if !doc.interact(page, *index, input) {
                return Ok(json!({"error":"invalid_input"}));
            }
            doc
        }
        Change::Patch { page } => {
            let Some((_, _, mut doc)) = current else {
                return Ok(json!({"error":"missing_document"}));
            };
            if !doc.replace(page.clone()) {
                return Ok(json!({"error":"missing_page"}));
            }
            doc
        }
        Change::Restore { rev } | Change::Fork { rev, .. } => {
            let source = if let Change::Fork { source, .. } = change {
                if agent || head != 0 {
                    return Ok(json!({"error":"fork_denied"}));
                }
                source
            } else {
                name
            };
            let Some((_, _, doc)) = read(tx, run, source, Some(*rev))? else {
                return Ok(json!({"error":"missing_revision"}));
            };
            doc
        }
    };
    let body = serde_json::to_string(&doc)?;
    if body.len() > MAX_BYTES || !doc.valid() {
        return Ok(json!({"error":"invalid_document"}));
    }
    let digest = hash(&body);
    let rev = head + 1;
    tx.execute(
        "INSERT INTO portal_versions VALUES(?,?,?,?,?,?,?,?)",
        params![run, name, rev, mutation, fingerprint, digest, body, writer],
    )?;
    Ok(json!({"revision":rev,"digest":digest}))
}
fn render(page: &Page) -> Result<Vec<engine_core::portal::Block>> {
    page.blocks
        .iter()
        .map(|b| b.render(&page.blocks))
        .collect::<Option<Vec<_>>>()
        .ok_or_else(|| anyhow::anyhow!("portal_invalid_program"))
}
impl Request {
    pub(crate) fn read_only(&self) -> bool {
        matches!(
            self.request,
            Action::Simulate { .. }
                | Action::Feedback { .. }
                | Action::List
                | Action::Frame { .. }
                | Action::Inspect { .. }
                | Action::Project { .. }
        )
    }
}
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Metrics {
    width: u16,
    height: u16,
    clipped: bool,
    blocks: u16,
}

fn cursor(tx: &Transaction, run: &str) -> Result<i64> {
    Ok(tx.query_row(
        "SELECT coalesce(max(seq),0) FROM events WHERE run=?",
        [run],
        |r| r.get(0),
    )?)
}

/// Publish only invalidations. Subscriber snapshots are authorized separately.
pub(super) fn apply(
    tx: &Transaction,
    run: &str,
    action: Action,
    author: Option<(i64, FactMetadata<'_>)>,
) -> Result<Value> {
    let notice = match &action {
        Action::Edit { name, .. } => Some(json!({"name":name,"change":"document"})),
        Action::Select { name, mount, .. } => {
            Some(json!({"name":name,"change":"selection","mount":mount}))
        }
        _ => None,
    };
    let before = tx.total_changes();
    let is_frame = matches!(action, Action::Frame { .. });
    let mut result = reduce(tx, run, action, author.is_some())?;
    if let Some(mut payload) = notice
        && tx.total_changes() != before
    {
        payload["revision"] = result["revision"].clone();
        let (cause, metadata) = match author {
            Some(context) => context,
            None => (
                cursor(tx, run)?,
                FactMetadata {
                    actor: ActorRef::Owner,
                    cause: CauseRef::System("portal"),
                    subject: SubjectId::Run(run),
                    turn: None,
                    kind_version: 1,
                },
            ),
        };
        crate::journal::append_explicit(tx, run, "portal.changed", cause, payload, metadata)?;
    }
    if is_frame {
        result["through"] = json!(cursor(tx, run)?);
    }
    Ok(result)
}

fn reduce(tx: &Transaction, run: &str, action: Action, agent: bool) -> Result<Value> {
    use Action::*;
    let name = match &action {
        List => return list(tx, run, agent),
        Simulate { name, .. }
        | Report { name, .. }
        | Feedback { name }
        | Project { name, .. }
        | Pin { name, .. }
        | Inspect { name, .. }
        | Edit { name, .. }
        | Frame { name, .. }
        | Select { name, .. } => name,
    };
    if !identifier(name) || (agent && !name.starts_with("agent-")) {
        return Ok(json!({"error":"invalid_name"}));
    }
    let (mount, rev) = match &action {
        List => return list(tx, run, agent),
        Simulate { .. } | Feedback { .. } | Report { .. } => ("", None),
        Project { rev, .. } | Pin { rev, .. } => ("", Some(*rev)),
        Edit { .. } => return edit(tx, run, &action, agent),
        Inspect { rev, .. } => ("", *rev),
        Frame { mount, rev, .. } => (mount.as_str(), *rev),
        Select { mount, .. } => (mount.as_str(), None),
    };
    let Some((revision, digest, document)) = read(tx, run, name, rev)? else {
        return Ok(json!({"error":"missing_revision"}));
    };
    match &action {
        Simulate {
            page,
            index,
            input,
            base,
            ..
        } => {
            if *base != revision {
                return Ok(json!({"error":"stale_revision"}));
            }
            let mut preview = document;
            if !preview.interact(page, *index, input) {
                return Ok(json!({"error":"invalid_input"}));
            }
            let selected = preview
                .pages
                .iter()
                .find(|p| p.id == *page)
                .ok_or_else(|| anyhow::anyhow!("portal_simulation"))?;
            return Ok(json!({"revision":revision,"preview":render(selected)?}));
        }
        Report {
            host,
            rev,
            page,
            metrics,
            mount,
            epoch,
            ..
        } => {
            let (selected, current_epoch) = selection(tx, run, name, mount)?;
            let current = document
                .pages
                .iter()
                .find(|p| p.id == selected)
                .unwrap_or(&document.pages[0]);
            if agent
                || !identifier(mount)
                || mount.starts_with("agent-")
                || current_epoch != *epoch
                || current.id != *page
                || metrics.width == 0
                || metrics.height == 0
                || !matches!(host.as_str(), "rex" | "swift" | "web")
                || *rev != revision
                || current.blocks.len() != usize::from(metrics.blocks)
            {
                return Ok(json!({"error":"invalid_report"}));
            }
            tx.execute(
                "INSERT OR REPLACE INTO portal_observations VALUES(?,?,?,?,?,?,?,?)",
                params![
                    run,
                    name,
                    host,
                    revision,
                    page,
                    mount,
                    epoch,
                    serde_json::to_string(metrics)?
                ],
            )?;
            return Ok(json!({"revision":revision}));
        }
        Feedback { .. } => {
            let mut q = tx.prepare(
                "SELECT o.host,o.page,o.metrics FROM portal_observations o
            LEFT JOIN portal_cursors c USING(run,name,mount)
            WHERE o.run=? AND o.name=? AND o.rev=? AND o.epoch=coalesce(c.epoch,0) ORDER BY o.host",
            )?;
            let mut rows = q.query(params![run, name, revision])?;
            let mut reports = Vec::new();
            while let Some(row) = rows.next()? {
                let metrics: Metrics = serde_json::from_str(&row.get::<_, String>(2)?)?;
                reports.push(json!({"host":row.get::<_,String>(0)?,"page":row.get::<_,String>(1)?,"metrics":metrics}));
            }
            return Ok(json!({"revision":revision,"reports":reports}));
        }
        _ => {}
    }
    if let Project { pages, .. } = &action {
        if pages.is_empty() || pages.len() > document.pages.len() {
            return Ok(json!({"error":"invalid_projection"}));
        }
        let mut public = Vec::new();
        for (i, id) in pages.iter().enumerate() {
            let Some(page) = document.pages.iter().find(|p| p.id == *id) else {
                return Ok(json!({"error":"missing_page"}));
            };
            if pages[..i].contains(id) {
                return Ok(json!({"error":"duplicate_page"}));
            }
            let blocks = render(page)?;
            public.push(json!({"name":page.name,"blocks":blocks}));
        }
        return Ok(json!({"pages":public,"revision":revision,"digest":digest}));
    }
    if let Pin { remove, .. } = &action {
        if agent {
            return Ok(json!({"error":"owner_only"}));
        }
        let sql = if *remove {
            "DELETE FROM portal_pins WHERE run=? AND name=? AND rev=? AND digest=?"
        } else {
            "INSERT OR IGNORE INTO portal_pins SELECT ?1,?2,?3,?4
             WHERE (SELECT count(*) FROM portal_pins WHERE run=?1 AND name=?2)<32"
        };
        tx.execute(sql, params![run, name, revision, digest])?;
        if !*remove
            && !tx.query_row(
                "SELECT EXISTS(SELECT 1 FROM portal_pins WHERE run=? AND name=? AND rev=?)",
                params![run, name, revision],
                |row| row.get::<_, bool>(0),
            )?
        {
            return Ok(json!({"error":"pin_limit"}));
        }
        return Ok(json!({"revision":revision,"digest":digest}));
    }
    if matches!(action, Inspect { .. }) {
        return Ok(json!({"revision":revision,"digest":digest,"document":document}));
    }
    mount_frame(
        tx,
        run,
        &action,
        agent,
        (name, mount),
        (revision, digest, document),
    )
}

fn selection(tx: &Transaction, run: &str, name: &str, mount: &str) -> Result<(String, u32)> {
    Ok(tx
        .query_row(
            "SELECT page,epoch FROM portal_cursors WHERE run=? AND name=? AND mount=?",
            params![run, name, mount],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, u32>(1)?)),
        )
        .optional()?
        .unwrap_or_default())
}

fn mount_frame(
    tx: &Transaction,
    run: &str,
    action: &Action,
    agent: bool,
    (name, mount): (&str, &str),
    (revision, digest, document): (u32, String, Document),
) -> Result<Value> {
    use Action::Select;
    if !identifier(mount)
        || (agent && !mount.starts_with("agent-"))
        || (!agent && mount.starts_with("agent-"))
    {
        return Ok(json!({"error":"invalid_mount"}));
    }
    let (selected, epoch) = selection(tx, run, name, mount)?;
    if let Select {
        page,
        base,
        epoch: expected,
        ..
    } = action
    {
        if *base != revision || epoch != *expected {
            return Ok(json!({"error":"stale_cursor"}));
        }
        if !document.pages.iter().any(|p| p.id == *page) {
            return Ok(json!({"error":"missing_page"}));
        }
        if epoch == 0
            && tx.query_row(
                "SELECT count(*) FROM portal_cursors WHERE run=? AND name=?",
                params![run, name],
                |r| r.get::<_, u32>(0),
            )? >= 128
        {
            return Ok(json!({"error":"mount_limit"}));
        }
        let Some(next) = epoch.checked_add(1) else {
            return Ok(json!({"error":"cursor_limit"}));
        };
        tx.execute(
            "INSERT OR REPLACE INTO portal_cursors VALUES(?,?,?,?,?)",
            params![run, name, mount, page, next],
        )?;
        return Ok(json!({"revision":revision,"epoch":next,"page":page}));
    }
    let pages = &document.pages;
    let index = pages.iter().position(|p| p.id == selected).unwrap_or(0);
    let blocks = render(&pages[index])?;
    Ok(json!({
        "title":document.title, "digest":digest, "revision":revision,
        "index":index, "epoch":epoch, "blocks":blocks,
        "names":pages.iter().map(|p|&p.name).collect::<Vec<_>>(),
        "ids":pages.iter().map(|p|&p.id).collect::<Vec<_>>()
    }))
}

pub(super) fn write(
    db: &mut Connection,
    run: &str,
    req: Request,
) -> Result<crate::journal_reply::CommandReply> {
    let behavior = if req.read_only() {
        TransactionBehavior::Deferred
    } else {
        TransactionBehavior::Immediate
    };
    let tx = db.transaction_with_behavior(behavior)?;
    let result = apply(&tx, run, req.request, None)?;
    tx.commit()?;
    crate::journal_reply::CommandReply::encoded(&result)
}
