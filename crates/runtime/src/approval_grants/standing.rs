//! Which cards a standing approval may decide in the owner's place (SUB-583).
//!
//! A standing approval names one tool, but a tool's cards differ. A card that spends, leaves
//! this device, touches a credential or changes what agents may do is always the owner's, and
//! so is any target the owner already refused in this run. `owner_view.pending_effects` carries
//! the answer, so every client offers the choice from this one rule.

use super::holder::Asker;
use super::project_files::{self, Written};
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

/// In every edition since the owner's decision of 23 December 2026 (SUB-583). A client that answers
/// over MCP still takes one card at a time in the public edition (`session_mcp.decide_effect`).
const OFFER: Offer = Offer::EveryEdition;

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
    /// It uses one of the person's keys, through the broker.
    UsesKey,
    /// It changes what agents may do or know later: a pack, an agent profile, a memory, an
    /// automation, the project's Synth Code settings, or a hook that runs outside the sandbox.
    ChangesAuthority,
    /// It writes outside the project, by its path or through a link.
    OutsideProject,
    /// It reads or compares exact content the owner picked.
    ExactContent,
    /// The owner refused this same target earlier in this run.
    OwnerRefused,
    /// It reads a folder that the person put off limits.
    OffLimits,
    /// The person does not watch the turn, and it has read private and untrusted text (`turn_marks`).
    Unattended,
    /// No agent with a known place in the run asked for it, so nobody could hold the approval.
    Unplaced,
    /// This edition has no standing approvals.
    EditionExcluded,
}

pub(super) const EDITION_CHECK: &str = "edition_allows_approval_grants";
pub(super) const PLACE_CHECK: &str = "asking_agent_has_a_known_place";

impl Standing {
    /// The failed check of a refused standing approval, or `None` when it is allowed.
    pub(super) const fn failed_check(self) -> Option<&'static str> {
        match self {
            Self::Allowed => None,
            Self::Spends => Some("card_spends_nothing"),
            Self::LeavesDevice => Some("card_stays_on_device"),
            Self::Credential => Some("card_writes_no_credential_file"),
            Self::UsesKey => Some("card_uses_no_key"),
            Self::ChangesAuthority => Some("card_changes_no_authority"),
            Self::OutsideProject => Some("card_writes_inside_the_project"),
            Self::ExactContent => Some("card_is_not_bound_to_exact_content"),
            Self::OwnerRefused => Some("target_not_refused_by_owner"),
            Self::OffLimits => Some("card_reads_nothing_off_limits"),
            Self::Unattended => Some("person_watches_the_turn"),
            Self::Unplaced => Some(PLACE_CHECK),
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
                if !scope.off_limits_reads.is_empty() {
                    Standing::OffLimits
                } else if !scope.keys.is_empty() {
                    Standing::UsesKey
                } else if scope.network != Network::Off {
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
            Action::HillclimbLaunch | Action::SwarmLaunch => Standing::Spends,
            Action::BoxAgentLaunch => Standing::UsesKey,
            // Keep an unreadable call in the pending list so it can be denied. It must never inherit a grant.
            Action::McpCall if crate::mcp_bridge::paid_index::may_charge(&self.body).unwrap_or(true) => Standing::Spends,
            Action::ScriptLaunch | Action::McpCall | Action::OutsideWrite => Standing::LeavesDevice,
            Action::EnablePack | Action::AgentProfile | Action::MemoryAdopt | Action::Automation | Action::ExpandCapacity | Action::SecurityChange => {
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
    fn exact_target(&self) -> Result<Target> {
        Ok(match self.action {
            Action::Create | Action::Replace => Target::File(self.name.clone()),
            Action::CommandRun => Target::Command(self.command()?.command.get().to_owned()),
            Action::MonitorProbe => Target::Command(
                serde_json::from_str::<ProbeScope>(&self.body).context("monitor_probe card body")?.command,
            ),
            _ => Target::Content(self.body.clone()),
        })
    }

    /// Normalize only for finding a denial. An approval must match the exact target.
    fn target(&self) -> Result<Target> {
        Ok(match self.action {
            Action::Create | Action::Replace => Target::File(normalize_file_target(&self.name)),
            Action::CommandRun => Target::Command(normalize_stored_command(self.command()?.command.get())),
            Action::MonitorProbe => Target::Command(normalize_command_target(
                &serde_json::from_str::<ProbeScope>(&self.body).context("monitor_probe card body")?.command,
            )),
            _ => Target::Content(self.body.clone()),
        })
    }
}

/// Normalize a file target path for `Standing::OwnerRefused` matching so trivial trailing-slash
/// or macOS case variants cannot bypass an explicit owner denial.
fn normalize_file_target(path: &str) -> String {
    let trimmed = path.trim_end_matches('/');
    let base = if trimmed.is_empty() && !path.is_empty() { "/" } else { trimmed };
    #[cfg(target_os = "macos")]
    {
        base.to_ascii_lowercase()
    }
    #[cfg(not(target_os = "macos"))]
    {
        base.to_owned()
    }
}

/// Collapse runs of ASCII whitespace in a command target so trivial spacing variants cannot
/// bypass an explicit owner denial.
fn normalize_command_target(command: &str) -> String {
    command.split_ascii_whitespace().collect::<Vec<_>>().join(" ")
}

/// Normalize a JSON-encoded `CommandRun` command payload after JSON decoding so escaped tabs,
/// newlines, or repeated spaces inside `"command"` (production `Command::Shell`) or `"shell"`
/// cannot bypass `Standing::OwnerRefused`, and JSON formatting whitespace is canonicalized.
fn normalize_stored_command(raw: &str) -> String {
    let Ok(mut value) = serde_json::from_str::<serde_json::Value>(raw) else {
        return normalize_command_target(raw);
    };
    if let Some(map) = value.as_object_mut() {
        for key in ["command", "shell"] {
            if let Some(serde_json::Value::String(text)) = map.get_mut(key) {
                *text = normalize_command_target(text);
            }
        }
    }
    serde_json::to_string(&value).unwrap_or_else(|_| normalize_command_target(raw))
}

#[derive(Debug, Eq, PartialEq)]
enum Target {
    File(String),
    Command(String),
    Content(String),
}

/// Whether a standing approval may decide the stored card `effect`, which `asker` asked for.
pub(crate) fn of(db: &Connection, run: &str, effect: &str, asker: &Asker) -> Result<Standing> {
    if !offered() {
        return Ok(Standing::EditionExcluded);
    }
    Ok(match by_card(db, run, effect, asker)? {
        // The other reasons say more about the card.
        Standing::Allowed | Standing::Spends | Standing::LeavesDevice
            if crate::turn_marks::needs_person(db, run, effect)? => Standing::Unattended,
        standing => standing,
    })
}

fn stored(db: &Connection, run: &str, effect: &str) -> Result<Card> {
    let (action, name, body) = db.query_row(
        "SELECT f.action,e.name,e.body FROM effects e JOIN file_actions f USING(run,id)
         WHERE e.run=?1 AND e.id=?2",
        params![run, effect],
        |row| Ok((row.get::<_, String>(0)?, row.get(1)?, row.get(2)?)),
    )?;
    Card::read(&action, name, body)
}

/// Read the stored operation even when the owner view reports an unattended turn instead of a price.
pub(super) fn index_purchase(db: &Connection, run: &str, effect: &str) -> Result<bool> {
    let card = stored(db, run, effect)?;
    Ok(card.action == Action::McpCall && crate::mcp_bridge::paid_index::may_charge(&card.body)?)
}

/// How far a card acts.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(crate) enum Reach {
    /// On this device and in the project, and nothing acts on it later without an agent.
    Here,
    /// It sends, or leaves something that acts later: a launch, a connected tool, a hook, a shared note, an automation.
    Outside,
    /// A program does that, and it can read more than the card says.
    Process,
}

pub(crate) fn reach(db: &Connection, run: &str, effect: &str) -> Result<Reach> {
    let card = stored(db, run, effect)?;
    let process = match card.action {
        Action::MonitorProbe | Action::GlyphMount | Action::WorkspaceEvaluate | Action::WorkspaceCompare
        | Action::PluginRead | Action::ReadExternal | Action::CountBytes => return Ok(Reach::Here),
        Action::McpCall | Action::HillclimbLaunch | Action::SwarmLaunch | Action::EnablePack | Action::AgentProfile
        | Action::MemoryAdopt | Action::Automation | Action::ExpandCapacity | Action::BoxAgentLaunch | Action::SecurityChange | Action::OutsideWrite => return Ok(Reach::Outside),
        Action::ScriptLaunch => return Ok(Reach::Process),
        Action::CommandRun => {
            let command = card.command()?;
            if command.network != Network::Off || !command.keys.is_empty() {
                return Ok(Reach::Process);
            }
            true
        }
        Action::Create | Action::Replace => false,
    };
    let queued = !card.written()?.is_empty()
        && (lands(db, &card)? != Written::Ordinary || crate::automations::store::one_can_send(db, run)?);
    Ok(match (queued, process) {
        (false, _) => Reach::Here,
        (true, true) => Reach::Process,
        (true, false) => Reach::Outside,
    })
}

fn by_card(db: &Connection, run: &str, effect: &str, asker: &Asker) -> Result<Standing> {
    let card = stored(db, run, effect)?;
    match card.by_kind()? {
        Standing::Allowed if *asker == Asker::Unplaced => Ok(Standing::Unplaced),
        Standing::Allowed => Ok(match lands(db, &card)? {
            Written::Authority => Standing::ChangesAuthority,
            Written::Outside => Standing::OutsideProject,
            Written::Ordinary if owner_refused(db, run, &card)? => Standing::OwnerRefused,
            Written::Ordinary => Standing::Allowed,
        }),
        standing => Ok(standing),
    }
}

/// Whether the command EFFECT may write a file that a build or a shell runs by itself. A path that cannot be read may be one.
pub(crate) fn may_write_build_file(db: &Connection, run: &str, effect: &str) -> Result<bool> {
    let card = stored(db, run, effect)?;
    if card.action != Action::CommandRun {
        return Ok(false);
    }
    let workspace: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    let Some(workspace) = workspace else { return Ok(true) };
    Ok(card.written()?.iter().any(|path| project_files::holds_build_file(Path::new(&workspace), path)))
}

/// Where the card's writes land; the one that needs the owner most speaks for the card.
fn lands(db: &Connection, card: &Card) -> Result<Written> {
    let paths = card.written()?;
    if paths.is_empty() {
        return Ok(Written::Ordinary);
    }
    let workspace: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    // Without a workspace there is no telling where a command's paths lead, and no file is written.
    let Some(workspace) = workspace else {
        return Ok(if card.action == Action::CommandRun { Written::Authority } else { Written::Ordinary });
    };
    let mut own = crate::credential_files::own_folders();
    own.push(crate::research_actions::state_directory(db)?);
    let mut lands = Written::Ordinary;
    for path in &paths {
        match project_files::written(Path::new(&workspace), path, &own) {
            Written::Authority => return Ok(Written::Authority),
            Written::Outside => lands = Written::Outside,
            Written::Ordinary => {}
        }
    }
    Ok(lands)
}

fn same_file(workspace: Option<&Path>, left: &str, right: &str) -> bool {
    left.trim_end_matches('/').to_lowercase() == right.trim_end_matches('/').to_lowercase()
        || workspace.is_some_and(|root| crate::credential_files::same_place(&root.join(left), &root.join(right)))
}

fn same_target(workspace: Option<&Path>, current: &Target, decided: &Target) -> bool {
    match (current, decided) {
        (Target::File(left), Target::File(right)) => same_file(workspace, left, right),
        (Target::Command(left), Target::Command(right)) => left.to_lowercase() == right.to_lowercase(),
        _ => current == decided,
    }
}

/// Whether the owner's latest decision on this card's target in this run was a refusal. A
/// cancelled, replaced or revoked card is no refusal: the owner did not decide it.
fn owner_refused(db: &Connection, run: &str, card: &Card) -> Result<bool> {
    let exact = card.exact_target()?;
    let target = card.target()?;
    let writes = card.written()?;
    let workspace: Option<String> =
        db.query_row("SELECT target FROM binding WHERE id=1", [], |row| row.get(0)).optional()?;
    let workspace = workspace.as_deref().map(Path::new);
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
        let denied = row.get::<_, String>(0)? == DENIED;
        if decided.exact_target()? == exact {
            return Ok(denied);
        }
        // An approval for another command cannot erase an earlier refusal of this write.
        if denied && (same_target(workspace, &target, &decided.target()?)
            || decided.written()?.iter().any(|old| writes.iter().any(|new| same_file(workspace, new, old))))
        {
            return Ok(true);
        }
    }
    Ok(false)
}

#[cfg(test)]
#[path = "standing_tests.rs"]
mod tests;

#[cfg(test)]
mod target_normalization_tests {
    use super::*;

    fn mk_card(action: Action, name: &str, body: &str) -> Card {
        Card { action, name: name.into(), body: body.into() }
    }

    #[test]
    fn file_and_command_targets_normalize_trailing_slash_case_and_whitespace() -> Result<()> {
        assert_eq!(
            mk_card(Action::Create, "src/app/", "a").target()?,
            mk_card(Action::Replace, "src/app", "b").target()?,
        );
        #[cfg(target_os = "macos")]
        assert_eq!(
            mk_card(Action::Create, "SRC/App.rs", "a").target()?,
            mk_card(Action::Replace, "src/app.rs/", "b").target()?,
        );
        let cmd_a = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{"shell":"rm   -rf\t out"},"writes":["out"],"network":"off"}"#,
        );
        let cmd_b = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{"shell":"rm -rf out"},"writes":["out"],"network":"off"}"#,
        );
        assert_eq!(cmd_a.target()?, cmd_b.target()?);

        let shell_a = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{"kind":"shell","command":"rm   -rf\t out\n"},"writes":["out"],"network":"off"}"#,
        );
        let shell_b = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{"kind":"shell","command":"rm -rf out"},"writes":["out"],"network":"off"}"#,
        );
        assert_eq!(shell_a.target()?, shell_b.target()?);

        let argv_a = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{ "kind": "argv", "argv": [ "make" ] },"writes":["out"],"network":"off"}"#,
        );
        let argv_b = mk_card(
            Action::CommandRun,
            "c.json",
            r#"{"command":{"kind":"argv","argv":["make"]},"writes":["out"],"network":"off"}"#,
        );
        assert_eq!(argv_a.target()?, argv_b.target()?);

        let probe_a = mk_card(Action::MonitorProbe, "p", r#"{"command":"python3   -m\t pytest   tests/"}"#);
        let probe_b = mk_card(Action::MonitorProbe, "p", r#"{"command":"python3 -m pytest tests/"}"#);
        assert_eq!(probe_a.target()?, probe_b.target()?);
        Ok(())
    }
}

#[cfg(test)]
#[test]
fn owner_denials_recognize_case_variants() {
    let file = |name: &str| Target::File(name.into());
    let command = |name: &str| Target::Command(name.into());
    assert!(same_target(None, &file("Data/Run"), &file("data/run")));
    assert!(same_target(
        None,
        &command("make Run"),
        &command("make run")
    ));
    assert!(!same_target(
        None,
        &command("make Run"),
        &command("make clean")
    ));
}

#[cfg(test)]
#[test]
fn owner_denial_survives_a_related_approval_until_an_exact_yes() -> Result<()> {
    let db = Connection::open_in_memory()?;
    db.execute_batch(
        "CREATE TABLE binding(id INTEGER, target TEXT);
         CREATE TABLE events(run TEXT, seq INTEGER, kind TEXT, payload TEXT);
         CREATE TABLE effects(run TEXT, id TEXT, name TEXT, body TEXT);
         CREATE TABLE file_actions(run TEXT, id TEXT, action TEXT);",
    )?;
    let decide = |seq: i64, kind: &str, path: &str| -> Result<()> {
        let id = seq.to_string();
        let payload = serde_json::json!({"effect": id, "actor": Decider::Owner.name()});
        db.execute("INSERT INTO events VALUES('run',?,?,?)", params![seq, kind, payload.to_string()])?;
        db.execute("INSERT INTO effects VALUES('run',?,?,'')", params![id, path])?;
        db.execute("INSERT INTO file_actions VALUES('run',?,?)", params![id, serde_json::to_string(&Action::Create)?])?;
        Ok(())
    };
    let file = Card { action: Action::Replace, name: "folder/out".into(), body: String::new() };
    let command = Card {
        action: Action::CommandRun,
        name: "command.json".into(),
        body: r#"{"command":{"argv":["make"]},"writes":["folder/out"],"network":"off"}"#.into(),
    };
    decide(1, DENIED, "folder/out")?;
    decide(2, APPROVED, "Folder/Out/")?;
    assert!(owner_refused(&db, "run", &file)?);
    assert!(owner_refused(&db, "run", &command)?);
    decide(3, APPROVED, "folder/out")?;
    assert!(!owner_refused(&db, "run", &file)?);
    Ok(())
}
