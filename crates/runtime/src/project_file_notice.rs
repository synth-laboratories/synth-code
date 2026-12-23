//! `project_file.refused`: a project file was not used, and why. One fact per run, file and
//! reason, so a client shows one line and not one per turn.
use anyhow::Result;
use rusqlite::{Transaction, params};
use serde::Serialize;

use crate::journal::append_explicit;
use crate::project_file::ProjectFileRefusal;
use crate::run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId};

pub(crate) const KIND: &str = "project_file.refused";

#[derive(Serialize)]
struct Refused<'a> {
    file: &'a str,
    code: ProjectFileRefusal,
}

/// The turn that would have used the file.
#[derive(Clone, Copy)]
pub(crate) struct Reader<'a> {
    pub(crate) run: &'a str,
    pub(crate) turn: Option<&'a str>,
    pub(crate) cause: i64,
}

pub(crate) fn record(tx: &Transaction, reader: Reader<'_>, file: &str, code: ProjectFileRefusal) -> Result<()> {
    let shown: bool = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM events WHERE run=?1 AND kind=?2
           AND json_extract(payload,'$.file')=?3 AND json_extract(payload,'$.code')=?4)",
        params![reader.run, KIND, file, code.as_str()],
        |row| row.get(0),
    )?;
    if shown {
        return Ok(());
    }
    append_explicit(
        tx,
        reader.run,
        KIND,
        reader.cause,
        Refused { file, code },
        FactMetadata {
            actor: ActorRef::Engine,
            cause: reader.turn.map_or(CauseRef::System("project_file"), CauseRef::Turn),
            subject: reader.turn.map_or(SubjectId::Run(reader.run), SubjectId::Turn),
            turn: reader.turn,
            kind_version: 1,
        },
    )?;
    Ok(())
}
