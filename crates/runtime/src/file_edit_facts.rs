//! File generation effects use a separate identity from the resulting file delivery.

use crate::{
    journal::append_explicit,
    run_facts::{ActorRef, CauseRef, FactMetadata, SubjectId},
};
use anyhow::{Context, Result};
use rusqlite::Transaction;
use serde::{Deserialize, Serialize};
use serde_json::json;

pub(crate) const PROPOSED: &str = "effect.proposed";

#[derive(Clone, Copy, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum EffectKind {
    FileEdit,
    #[serde(other)]
    Other,
}

#[derive(Deserialize)]
struct ProposalLink {
    kind: Option<EffectKind>,
    effect: Option<String>,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum GenerationFault {
    InvalidGeneratedFile,
}

pub(crate) fn request_effect(kind: &str, payload: &str) -> Result<Option<String>> {
    if kind != PROPOSED {
        return Ok(None);
    }
    let link: ProposalLink = serde_json::from_str(payload)?;
    if link.kind == Some(EffectKind::FileEdit) {
        return Ok(Some(link.effect.context("file_edit_effect_identity")?));
    }
    Ok(None)
}

fn generation_identity(id: &str) -> String {
    // The colon namespaces edit generation outside the public delivery ID grammar.
    format!("file-edit:{id}")
}

pub(crate) struct EditProposal<'a> {
    pub id: &'a str,
    pub target: &'a str,
    pub before: Option<&'a str>,
    pub instruction: &'a str,
    pub create: bool,
}

pub(crate) fn propose(
    tx: &Transaction<'_>,
    run: &str,
    cause: i64,
    proposal: EditProposal<'_>,
) -> Result<i64> {
    let effect = generation_identity(proposal.id);
    append_explicit(
        tx,
        run,
        PROPOSED,
        cause,
        json!({"kind":EffectKind::FileEdit,"effect":effect,"id":proposal.id,"target":proposal.target,
            "before":proposal.before,"summary":proposal.instruction,"create":proposal.create}),
        FactMetadata {
            actor: ActorRef::Owner,
            cause: CauseRef::System("file_edit_requested"),
            subject: SubjectId::Effect(&effect),
            turn: None,
            kind_version: 1,
        },
    )
}

pub(crate) fn refuse_generated_file(
    tx: &Transaction<'_>,
    run: &str,
    id: &str,
    terminal: i64,
    detail: &str,
) -> Result<()> {
    let effect = generation_identity(id);
    append_explicit(
        tx,
        run,
        "effect.refused",
        terminal,
        json!({"kind":EffectKind::FileEdit,"effect":effect,"id":id,
            "fault":GenerationFault::InvalidGeneratedFile,"detail":detail}),
        FactMetadata {
            actor: ActorRef::Engine,
            cause: CauseRef::Turn(id),
            subject: SubjectId::Effect(&effect),
            turn: Some(id),
            kind_version: 1,
        },
    )?;
    Ok(())
}
