//! An owner moves a conversation between two project journals. The owner pipe transports only
//! settled dialogue. Permissions, approvals, jobs, provider threads and tool calls stay behind.
//! Incoming pages use the existing run-scoped blob upload. No path in the payload is opened.

use std::collections::BTreeSet;
use std::path::PathBuf;

use anyhow::{Result, ensure};
use engine_core::lifecycle::Input;
use engine_core::limits::{
    BLOB_UPLOAD_BYTES_MAX, PROJECT_HISTORY_BYTES_MAX, PROJECT_HISTORY_EXCHANGES_MAX,
    PROJECT_HISTORY_PAGES_MAX,
};
use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use super::{CARRIED, Carried, FORKED, Forked, Speaker, append, ended, facts, made, read, store};
use crate::agent_tools::plan;
use crate::budgets::LIMITS;
use crate::domain_refusal::DomainRefusalCode as Code;
use crate::journal_reply::CommandReply;
use crate::models::{self, Provider};
use crate::profiles::{self, WorkspacePermissions};
use crate::project_rules::Label;
use crate::side_digest::CORE_ROLE;
use crate::turn_conversation::{Earlier, Exchange, Prompt, Reply, own};

// A UTF-8 page may end three bytes early to leave a four-byte scalar intact.
const _: () = assert!(
    PROJECT_HISTORY_PAGES_MAX == PROJECT_HISTORY_BYTES_MAX.div_ceil(BLOB_UPLOAD_BYTES_MAX - 3)
);
const VERSION: u8 = 1;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Transfer {
    workspace: PathBuf,
    sha256: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Transcript {
    version: u8,
    source: String,
    workspace: PathBuf,
    through: i64,
    projects: BTreeSet<PathBuf>,
    label: Label,
    provider: Provider,
    model: Option<String>,
    effort: Option<String>,
    goal: Option<String>,
    lines: Vec<Line>,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct Line {
    speaker: Speaker,
    source_turn: String,
    outcome: Option<String>,
    text: Option<String>,
}

fn exchange_lines(exchange: Exchange, outcome: String) -> [Line; 2] {
    let (speaker, text) = match exchange.prompt {
        Prompt::Owner(text) => (Speaker::Owner, text),
        Prompt::Wake(goal) => (Speaker::Wake, goal),
        Prompt::Event(kind) => (Speaker::Event, kind),
    };
    let answer = match exchange.reply {
        Reply::Final(text) => Some(text),
        Reply::Silent | Reply::Unfinished => None,
    };
    [
        Line {
            speaker,
            source_turn: exchange.turn.clone(),
            outcome: None,
            text: Some(text),
        },
        Line {
            speaker: Speaker::Core,
            source_turn: exchange.turn,
            outcome: Some(outcome),
            text: answer,
        },
    ]
}

fn dialogue(tx: &Transaction<'_>, run: &str) -> Result<(i64, Vec<Line>)> {
    let mut lines = Vec::new();
    let mut through = 0;
    for fact in facts(tx, run, (2 * PROJECT_HISTORY_EXCHANGES_MAX + 1) as i64)?
        .into_iter()
        .rev()
    {
        let side: Carried = serde_json::from_str(&fact.payload)?;
        let text = side.text.map(|value| read(tx, run, value)).transpose()?;
        lines.push(Line {
            speaker: side.speaker,
            source_turn: side.source_turn,
            outcome: side.outcome,
            text,
        });
        through = fact.seq;
    }
    let busy = || Code::ProjectHistoryBusy.required(Some(run), "core_idle");
    let queued = tx.query_row(
        "SELECT EXISTS(SELECT 1 FROM input_queue WHERE run=? AND target=? AND status=?)",
        params![run, CORE_ROLE, Input::Queued.phase()],
        |row| row.get::<_, bool>(0),
    )?;
    ensure!(!queued, busy());
    for exchange in own(
        tx,
        run,
        CORE_ROLE,
        Earlier::All,
        0,
        (PROJECT_HISTORY_EXCHANGES_MAX + 1) as i64,
    )? {
        let (seq, outcome) = ended(tx, run, &exchange.turn)?.ok_or_else(busy)?;
        lines.extend(exchange_lines(exchange, outcome));
        through = through.max(seq);
    }
    ensure!(
        !lines.is_empty(),
        Code::ForkHistoryEmpty.required(Some(run), "settled_core_exchange_exists")
    );
    ensure!(
        lines.len() <= 2 * PROJECT_HISTORY_EXCHANGES_MAX,
        Code::ProjectHistoryLimit.required(Some(run), "conversation_exchanges")
    );
    Ok((through, lines))
}

/// One consistent snapshot. Side-agent cadence does not change the digest of a settled conversation.
pub(crate) fn history(db: &mut Connection, run: &str) -> Result<CommandReply> {
    let tx = db.transaction()?;
    let (_, profile) = profiles::load_active(&tx, run)?;
    let model = models::resolve_binding(&tx, run, CORE_ROLE, profile.core.id())?;
    let workspace = std::env::current_dir()?;
    let rules = crate::project_rules::of(&workspace)
        .map_err(|_| Code::ProjectHistoryInvalid.required(Some(run), "project_rules_readable"))?;
    let (through, lines) = dialogue(&tx, run)?;
    let archive = Transcript {
        version: VERSION,
        source: run.to_owned(),
        workspace,
        through,
        lines,
        label: crate::session_label::current(&tx, run)?.max(rules.label),
        projects: crate::read_projects::of(&tx, run)?,
        provider: profile.core,
        model: model.scope.and(model.model),
        effort: model.effort,
        goal: plan::pinned_goal(&tx, run)?,
    };
    let size = serde_json::to_vec(&archive)?.len();
    ensure!(
        size <= PROJECT_HISTORY_BYTES_MAX,
        Code::ProjectHistoryLimit.limit(
            Some(run),
            "conversation_bytes",
            PROJECT_HISTORY_BYTES_MAX as u64,
            size as u64
        )
    );
    CommandReply::encoded(&archive)
}

fn uploaded(tx: &Transaction<'_>, run: &str, digest: &str, pages: &[String]) -> Result<Transcript> {
    let invalid =
        || Code::ProjectHistoryInvalid.required(Some(run), "complete_uploaded_transcript");
    ensure!(
        !pages.is_empty() && pages.len() <= PROJECT_HISTORY_PAGES_MAX,
        invalid()
    );
    let mut bytes = Vec::new();
    let mut sizes =
        tx.prepare_cached("SELECT bytes FROM input_blob_uploads WHERE run=? AND sha256=?")?;
    for key in pages {
        let length = sizes
            .query_row(params![run, key], |row| row.get::<_, usize>(0))
            .optional()?
            .ok_or_else(invalid)?;
        ensure!(
            length <= BLOB_UPLOAD_BYTES_MAX && length <= PROJECT_HISTORY_BYTES_MAX - bytes.len(),
            invalid()
        );
        bytes.extend(crate::blobs::body(
            tx,
            run,
            key,
            length as u64,
            BLOB_UPLOAD_BYTES_MAX as u64,
        )?);
    }
    ensure!(format!("{:x}", Sha256::digest(&bytes)) == digest, invalid());
    Ok(serde_json::from_slice(&bytes).map_err(|_| invalid())?)
}

fn install_lines(tx: &Transaction<'_>, run: &str, lines: Vec<Line>) -> Result<()> {
    let invalid = || Code::ProjectHistoryInvalid.required(Some(run), "settled_dialogue");
    ensure!(
        (2..=2 * PROJECT_HISTORY_EXCHANGES_MAX).contains(&lines.len())
            && lines.len().is_multiple_of(2),
        invalid()
    );
    for pair in lines.chunks_exact(2) {
        ensure!(
            pair[0].speaker != Speaker::Core && pair[0].outcome.is_none() && pair[0].text.is_some(),
            invalid()
        );
        ensure!(
            pair[1].speaker == Speaker::Core && pair[1].outcome.is_some(),
            invalid()
        );
        ensure!(
            !pair[0].source_turn.is_empty() && pair[0].source_turn == pair[1].source_turn,
            invalid()
        );
    }
    for line in lines {
        ensure!(
            line.text
                .as_ref()
                .is_none_or(|s| s.len() <= LIMITS.text_bytes),
            invalid()
        );
        let text = line.text.map(|text| store(tx, run, text)).transpose()?;
        append(
            tx,
            run,
            CARRIED,
            &Carried {
                speaker: line.speaker,
                moved: true,
                source_turn: line.source_turn,
                outcome: line.outcome,
                text,
            },
        )?;
    }
    Ok(())
}

fn configure(
    tx: &Transaction<'_>,
    run: &str,
    provider: Provider,
    model: Option<String>,
    effort: Option<String>,
) -> Result<()> {
    let profile = profiles::Profile {
        protocol: 1,
        core: provider,
        side: provider,
        wake: "manual".to_owned(),
        permissions: Some(WorkspacePermissions::Manual),
        agents: None,
        subagents: None,
        advisor: None,
        attention: None,
        hillclimb_wake: None,
        plugins: None,
        machines: None,
        trace: None,
    };
    profiles::configure_in(tx, run, profile, None, Default::default())?;
    if let Some(model) = model {
        models::continue_core(tx, run, provider, &model, effort.as_deref())?;
    } else {
        ensure!(
            effort.is_none(),
            Code::ProjectHistoryInvalid.required(Some(run), "model_for_effort")
        );
    }
    Ok(())
}

/// The run has only run.started until all checks pass. A lost reply can be read back with the same digest.
pub(crate) fn receive(
    db: &mut Connection,
    run: &str,
    sha256: String,
    pages: Vec<String>,
) -> Result<Forked> {
    let tx = db.transaction()?;
    let conflict = || Code::IdentityConflict.required(Some(run), "move_target_empty");
    if let Some(copy) = made(&tx, run)? {
        ensure!(
            copy.transfer
                .as_ref()
                .is_some_and(|item| item.sha256 == sha256),
            conflict()
        );
        return Ok(copy);
    }
    let empty = tx.query_row("SELECT MAX(seq)=1 FROM events WHERE run=?", [run], |row| {
        row.get::<_, bool>(0)
    })?;
    ensure!(empty, conflict());
    let mut data = uploaded(&tx, run, &sha256, &pages)?;
    crate::journal::validate_run_id(&data.source)?;
    ensure!(
        data.version == VERSION
            && data.through > 0
            && data.workspace.is_absolute()
            && data.workspace != std::env::current_dir()?
            && data.source != run,
        Code::ProjectHistoryInvalid.required(Some(run), "separate_project")
    );
    data.projects.insert(data.workspace.clone());
    let fork = Forked {
        run: run.to_owned(),
        source: data.source,
        through: data.through,
        exchanges: data.lines.len() / 2,
        unfinished: 0,
        transfer: Some(Transfer {
            workspace: data.workspace,
            sha256,
        }),
    };
    install_lines(&tx, run, data.lines)?;
    append(&tx, run, FORKED, &fork)?;
    crate::session_label::raise(&tx, run, 1, data.label)?;
    crate::read_projects::note(&tx, run, data.projects)?;
    crate::turn_marks::imported(&tx, run)?;
    configure(&tx, run, data.provider, data.model, data.effort)?;
    if let Some(goal) = data.goal {
        plan::set_goal(&tx, run, &goal, 0)?;
    }
    // Staging pages cannot later be submitted as user input or consume the user's upload allowance.
    for page in pages {
        tx.execute(
            "DELETE FROM input_blob_uploads WHERE run=? AND sha256=?",
            params![run, page],
        )?;
    }
    tx.commit()?;
    Ok(fork)
}
