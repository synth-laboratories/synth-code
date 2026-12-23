//! Which cards a standing approval may decide in the owner's place (SUB-583).
//!
//! A standing approval names one tool, but a tool's cards differ. A card that spends, leaves
//! this device, touches a credential or changes what agents may do is always the owner's, and
//! so is any target the owner already refused in this run. `owner_view.pending_effects` carries
//! the answer, so every client offers the choice from this one rule.

use super::project_files;
use crate::command_run::{Network, StoredCard};
use crate::effect_delivery::decider::Decider;
use crate::files::Action;
use anyhow::{Context, Result};
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};
use std::path::Path;

const APPROVED: &str = "effect.approved";
const DENIED: &str = "effect.denied";

/// Which builds offer standing approvals.
#[derive(Clone, Copy)]
#[expect(dead_code, reason = "each build is made with one of the two")]
enum Offer {
    SourceEdition,
    EveryEdition,
}

/// Off in the public edition until the owner decides whether they belong there (SUB-583).
const OFFER: Offer = Offer::SourceEdition;

const fn offered() -> bool {
    match OFFER {
        Offer::SourceEdition => cfg!(not(feature = "public-edition")),
        Offer::EveryEdition => true,
    }
}

/// Whether a standing approval may decide a card, or the reason only the owner may.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Standing {
    Allowed,
    /// It spends money or quota under its own cap: each one is a separate spend.
    Spends,
    /// It can reach the network or another service, so it can publish.
    LeavesDevice,
    /// It writes a file that holds credentials.
    Credential,
    /// It changes what agents may do or know later: a pack, an agent profile, a memory, an
    /// automation, the project's Synth Code settings, or a hook that runs outside the sandbox.
    ChangesAuthority,
    /// It reads or compares exact content the owner picked.
    ExactContent,
    /// The owner refused this same target earlier in this run.
    OwnerRefused,
    /// This edition has no standing approvals.
    EditionExcluded,
}

pub(super) const EDITION_CHECK: &str = "edition_allows_approval_grants";

impl Standing {
    /// The failed check of a refused standing approval, or `None` when it is allowed.
    pub(super) const fn failed_check(self) -> Option<&'static str> {
        match self {
            Self::Allowed => None,
            Self::Spends => Some("card_spends_nothing"),
            Self::LeavesDevice => Some("card_stays_on_device"),
            Self::Credential => Some("card_writes_no_credential_file"),
            Self::ChangesAuthority => Some("card_changes_no_authority"),
            Self::ExactContent => Some("card_is_not_bound_to_exact_content"),
            Self::OwnerRefused => Some("target_not_refused_by_owner"),
            Self::EditionExcluded => Some(EDITION_CHECK),
        }
    }
}

#[derive(Deserialize)]
struct ProbeScope {
    command: String,
}

/// A stored card, as its proposal recorded it.
struct Card {
    action: Action,
    name: String,
    body: String,
}

impl Card {
    fn read(action: &str, name: String, body: String) -> Result<Self> {
        Ok(Self { action: serde_json::from_str(action).context("invalid_stored_action")?, name, body })
    }

    fn command(&self) -> Result<StoredCard> {
        StoredCard::read(&self.body)
    }

    fn by_kind(&self) -> Result<Standing> {
        Ok(match self.action {
            Action::Create | Action::Replace => {
                if crate::credential_files::credential_file(&self.name).is_some() {
                    Standing::Credential
                } else if project_files::names_authority(Path::new(&self.name)) {
                    Standing::ChangesAuthority
                } else {
                    Standing::Allowed
                }
            }
            Action::CommandRun => {
                let scope = self.command()?;
                if scope.network == Network::On {
                    Standing::LeavesDevice
                } else if scope.writes.iter().any(|path| crate::credential_files::credential_file(path).is_some()) {
                    Standing::Credential
                } else if scope.writes.iter().any(|path| project_files::names_authority(Path::new(path))) {
                    Standing::ChangesAuthority
                } else {
                    Standing::Allowed
                }
            }
            // Each runs offline in a read-only sandbox and shows its result locally.
            Action::MonitorProbe | Action::GlyphMount | Action::WorkspaceEvaluate => Standing::Allowed,
            Action::HillclimbLaunch => Standing::Spends,
            Action::ScriptLaunch | Action::McpCall => Standing::LeavesDevice,
            Action::EnablePack | Action::AgentProfile | Action::MemoryAdopt | Action::Automation => {
                Standing::ChangesAuthority
            }
            Action::WorkspaceCompare | Action::PluginRead | Action::ReadExternal | Action::CountBytes => {
                Standing::ExactContent
            }
        })
    }

    /// The workspace paths the card writes. Their names alone do not say what is written: a
    /// command's confinement follows links, and an ordinary name may be Synth Code's moved folder.
    fn written(&self) -> Result<Vec<String>> {
        Ok(match self.action {
            Action::CommandRun => self.command()?.writes,
            Action::Create | Action::Replace => vec![self.name.clone()],
            _ => Vec::new(),
        })
    }

    /// What the owner decided about: a file is its path whether created or replaced, a command
    /// is what it runs. Fields an agent can vary to ask again (timeout, folder) are left out.
    fn target(&self) -> Result<Target> {
        Ok(match self.action {
            Action::Create | Action::Replace => Target::File(self.name.clone()),
            Action::CommandRun => Target::Command(self.command()?.command.get().to_owned()),
            Action::MonitorProbe => Target::Command(
                serde_json::from_str::<ProbeScope>(&self.body).context("monitor_probe card body")?.command,
            ),
            _ => Target::Content(self.body.clone()),
        })
    }
}

#[derive(Debug, Eq, PartialEq)]
enum Target {
    File(String),
    Command(String),
    Content(String),
}

/// Whether a standing approval may decide the stored card `effect`.
pub(crate) fn of(db: &Connection, run: &str, effect: &str) -> Result<Standing> {
    if !offered() {
        return Ok(Standing::EditionExcluded);
    }
    let (action, name, body) = db.query_row(
        "SELECT f.action,e.name,e.body FROM effects e JOIN file_actions f USING(run,id)
         WHERE e.run=?1 AND e.id=?2",
        params![run, effect],
        |row| Ok((row.get::<_, String>(0)?, row.get(1)?, row.get(2)?)),
    )?;
    let card = Card::read(&action, name, body)?;
    match card.by_kind()? {
        Standing::Allowed if opens_authority(db, &card)? => Ok(Standing::ChangesAuthority),
        Standing::Allowed if owner_refused(db, run, &card)? => Ok(Standing::OwnerRefused),
        standing => Ok(standing),
    }
}

fn opens_authority(db: &Connection, card: &Card) -> Result<bool> {
    let written = card.written()?;
    if written.is_empty() {
        return Ok(false);
    }
    let workspace: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    // Without a workspace there is no telling where a command's paths lead, and no file is written.
    let Some(workspace) = workspace else { return Ok(card.action == Action::CommandRun) };
    let mut own = crate::credential_files::own_folders();
    own.push(crate::research_actions::state_directory(db)?);
    Ok(written.iter().any(|path| project_files::may_change_authority(Path::new(&workspace), path, &own)))
}

/// Whether the owner's latest decision on this card's target in this run was a refusal. A
/// cancelled, replaced or revoked card is no refusal: the owner did not decide it.
fn owner_refused(db: &Connection, run: &str, card: &Card) -> Result<bool> {
    let target = card.target()?;
    let mut statement = db.prepare_cached(
        "SELECT v.kind,f.action,e.name,e.body
         FROM events v JOIN effects e ON e.run=v.run AND e.id=json_extract(v.payload,'$.effect')
         JOIN file_actions f ON f.run=e.run AND f.id=e.id
         WHERE v.run=?1 AND v.kind IN (?2,?3) AND json_extract(v.payload,'$.actor')=?4
         ORDER BY v.seq DESC",
    )?;
    let mut rows = statement.query(params![run, APPROVED, DENIED, Decider::Owner.name()])?;
    while let Some(row) = rows.next()? {
        let decided = Card::read(&row.get::<_, String>(1)?, row.get(2)?, row.get(3)?)?;
        if decided.target()? == target {
            return Ok(row.get::<_, String>(0)? == DENIED);
        }
    }
    Ok(false)
}

#[cfg(test)]
#[path = "standing_tests.rs"]
mod tests;
