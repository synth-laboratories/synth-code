use crate::domain_refusal::DomainRefusalCode;
use crate::journal::identifier;
use crate::run_facts::ActorRef;
use crate::surface::native;
use anyhow::{Result, ensure};
use rusqlite::{Connection, OptionalExtension, Row, params};
use serde::{Deserialize, Serialize};
use serde_json::{json, value::RawValue};

#[derive(Debug, Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Revision {
    pub id: String,
    pub kind: String,
    pub scope: String,
    pub expected: u32,
    pub text: String,
    pub cause: i64,
    pub operation: String,
}

fn allowed(scope: &str, run: &str) -> bool {
    scope == "workspace" || scope == run
}

#[derive(Deserialize, Serialize)]
pub(crate) struct RevisionReceipt {
    document: String,
    scope: String,
    revision: u32,
    run: String,
    seq: i64,
}

pub(crate) fn revise(db: &mut Connection, run: &str, edit: Revision) -> Result<RevisionReceipt> {
    ensure!(
        identifier(&edit.id) && identifier(&edit.operation) && allowed(&edit.scope, run),
        DomainRefusalCode::DocumentScopeDenied.required(Some(run), "document_scope_granted")
    );
    ensure!(
        matches!(
            edit.kind.as_str(),
            "pressure.correction"
                | "pressure.decision"
                | "tanha.constraint"
                | "research.question"
                | "research.interpretation"
                | "experiment.observation"
                | "experiment.trial"
                | "research.thread"
                | "tanha.standard"
                | "tanha.contract"
                | "research.hypothesis"
                | "research.concern"
                | "skill.pin"
        ),
        DomainRefusalCode::UnknownDocumentKind.required(Some(run), "supported_document_kind")
    );
    DomainRefusalCode::InvalidDocumentText.text(Some(run), "document_text", &edit.text, 4096)?;
    let input = serde_json::to_string(&edit)?;
    let tx = db.transaction()?;
    if let Some((original, receipt)) = tx
        .query_row(
            "SELECT input,receipt FROM document_ops WHERE run=? AND id=?",
            params![run, edit.operation],
            |r| Ok((r.get::<_, String>(0)?, r.get::<_, String>(1)?)),
        )
        .optional()?
    {
        ensure!(
            input == original,
            DomainRefusalCode::DocumentOperationConflict
                .required(Some(run), "operation_matches_previous")
        );
        return Ok(serde_json::from_str(&receipt)?);
    }
    let capability = if edit.kind == "skill.pin" {
        "skills"
    } else {
        "memory"
    };
    ensure!(
        crate::profiles::enabled(&tx, run, capability)?,
        if capability == "skills" {
            DomainRefusalCode::PluginSkillsUnavailable.required(Some(run), "skills_plugin_enabled")
        } else {
            DomainRefusalCode::PluginMemoryUnavailable.required(Some(run), "memory_plugin_enabled")
        }
    );
    let experiment = if edit.kind == "experiment.trial" {
        crate::experiments::validate(&tx, run, &edit.text)?;
        // Retain the submitted representation, including optional field presence,
        // when projecting the validated experiment into the durable fact.
        Some(serde_json::from_str::<&RawValue>(&edit.text)?)
    } else {
        None
    };
    let previous:Option<(u32,String,String,i64)>=tx.query_row("SELECT rev,kind,run,seq FROM documents WHERE scope=? AND id=? ORDER BY rev DESC LIMIT 1",params![edit.scope,edit.id],|r|Ok((r.get(0)?,r.get(1)?,r.get(2)?,r.get(3)?))).optional()?;
    let current = previous.as_ref().map_or(0, |p| p.0);
    ensure!(
        edit.expected == current,
        DomainRefusalCode::DocumentRevisionConflict.limit(
            Some(run),
            "document_revision_eq",
            current.into(),
            edit.expected.into()
        )
    );
    if let Some((_, kind, _, _)) = &previous {
        ensure!(
            kind == &edit.kind,
            DomainRefusalCode::DocumentKindConflict.required(Some(run), "document_kind_matches")
        );
    }
    let rev = edit.expected.checked_add(1).ok_or_else(|| {
        DomainRefusalCode::DocumentRevisionExhausted.limit(
            Some(run),
            "document_revision_lt",
            u32::MAX.into(),
            edit.expected.into(),
        )
    })?;
    let source = previous.map(
        |(revision, _, source_run, seq)| json!({"run":source_run,"event":seq,"revision":revision}),
    );
    let seq = native::append(
        &tx,
        run,
        native::revise_kind(&edit.kind)?,
        edit.cause,
        json!({"operation":edit.operation,"document":edit.id,"scope":edit.scope,"revision":rev,
            "supersedes":source,"summary":edit.text,"author":"owner","experiment":experiment}),
        ActorRef::Owner,
        None,
    )?;
    tx.execute(
        "INSERT INTO documents VALUES(?,?,?,?,?,?,?)",
        params![edit.scope, edit.id, rev, edit.kind, edit.text, run, seq],
    )?;
    let receipt = RevisionReceipt {
        document: edit.id,
        scope: edit.scope,
        revision: rev,
        run: run.to_owned(),
        seq,
    };
    tx.execute(
        "INSERT INTO document_ops VALUES(?,?,?,?)",
        params![run, edit.operation, input, serde_json::to_string(&receipt)?],
    )?;
    tx.commit()?;
    Ok(receipt)
}

#[derive(Serialize)]
pub(crate) struct Document {
    scope: String,
    id: String,
    revision: i64,
    pub(crate) kind: String,
    pub(crate) text: String,
    run: String,
    event: i64,
}

impl Document {
    fn read(row: &Row<'_>) -> rusqlite::Result<Self> {
        Ok(Self {
            scope: row.get(0)?,
            id: row.get(1)?,
            revision: row.get(2)?,
            kind: row.get(3)?,
            text: row.get(4)?,
            run: row.get(5)?,
            event: row.get(6)?,
        })
    }
}

pub(crate) fn documents(
    db: &Connection,
    run: &str,
    scope: &str,
    id: Option<&str>,
    revision: Option<u32>,
    after: &str,
) -> Result<Vec<Document>> {
    ensure!(
        allowed(scope, run),
        DomainRefusalCode::DocumentScopeDenied.required(Some(run), "document_scope_granted")
    );
    ensure!(
        revision.is_none() || id.is_some(),
        DomainRefusalCode::DocumentIdentityRequired.required(Some(run), "document_id_provided")
    );
    let mut q=db.prepare("SELECT scope,id,rev,kind,body,run,seq FROM documents d WHERE scope=?1 AND (?2 IS NULL OR id=?2) AND id>?4 AND rev=coalesce(?3,(SELECT max(rev) FROM documents WHERE scope=d.scope AND id=d.id)) ORDER BY id LIMIT 32")?;
    let rows = q.query_map(params![scope, id, revision, after], Document::read)?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}

/// The journal documents a turn reads: [`context`] narrowed to the profile's plugins
/// (`skills` admits skill pins, `memory` the rest; no plugin list admits all) without unpinned skills.
/// The turn builder (`roles.rs`) and the owner's `/context` view (`history_views.rs`) share this.
pub(crate) fn turn_context(db: &Connection, run: &str, plugins: Option<&[String]>) -> Result<Vec<Document>> {
    let mut documents = context(db, run)?;
    documents.retain(|doc| {
        let plugin = if doc.kind == "skill.pin" { "skills" } else { "memory" };
        plugins.is_none_or(|plugins| plugins.iter().any(|p| p == plugin))
    });
    documents.retain(|doc| doc.kind != "skill.pin" || doc.text != "unpinned");
    Ok(documents)
}

/// One journal document as the owner sees it in `/context`: identity and the bytes the turn reads.
#[derive(Serialize)]
pub(crate) struct ContextDocument {
    scope: String,
    id: String,
    revision: i64,
    kind: String,
    bytes: usize,
}

impl From<&Document> for ContextDocument {
    fn from(doc: &Document) -> Self {
        Self {
            scope: doc.scope.clone(),
            id: doc.id.clone(),
            revision: doc.revision,
            kind: doc.kind.clone(),
            bytes: doc.text.len(),
        }
    }
}

pub(crate) fn context(db: &Connection, run: &str) -> Result<Vec<Document>> {
    let mut q=db.prepare("WITH current AS (SELECT scope,id,rev,kind,body,run,seq,rowid AS position,CASE WHEN kind='skill.pin' THEN 'skills' WHEN kind IN ('tanha.constraint','tanha.standard','tanha.contract') THEN 'standards' WHEN kind IN ('pressure.correction','pressure.decision') THEN 'preferences' ELSE 'research' END AS family FROM documents d WHERE scope IN ('workspace',?1) AND rev=(SELECT max(rev) FROM documents WHERE scope=d.scope AND id=d.id)), ranked AS (SELECT *,row_number() OVER(PARTITION BY family ORDER BY (scope=?1) DESC,position DESC) AS priority FROM current) SELECT scope,id,rev,kind,body,run,seq FROM ranked ORDER BY priority,position DESC LIMIT 12")?;
    let rows = q.query_map([run], |row| {
        let mut document = Document::read(row)?;
        document.text = document.text.chars().take(600).collect();
        Ok(document)
    })?;
    Ok(rows.collect::<rusqlite::Result<Vec<_>>>()?)
}
