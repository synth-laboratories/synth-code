//! What the person set with `/auto-approve` for one project, and whether its window is open now.
use std::path::{Path, PathBuf};

use anyhow::Result;
use engine_core::limits::PROJECT_RULES_BYTES_MAX;
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};

use crate::credential_files::{own_folders, same_place};
use crate::edition::{EDITION, Edition};

const SCHEMA: &str = "synth-auto-approve/v1";
pub(super) const LIST: &str = "auto-approve.json";

/// The list that `/auto-approve` keeps. Python reads which reviewer it names.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Listed {
    schema: String,
    projects: Vec<Row>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Row {
    project: PathBuf,
    mode: Mode,
    #[serde(rename = "reviewer")]
    _reviewer: serde::de::IgnoredAny,
    since: String,
    until: Option<String>,
}

#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
enum Mode {
    Advice,
    Low,
}

/// From when to when the reviewer may let low-risk actions run.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
pub(super) struct Window {
    pub(super) since: String,
    pub(super) until: String,
}

impl Window {
    /// The times are absolute, so a restart opens nothing again, and a clock that was put back opens nothing either.
    pub(super) fn open(&self, db: &Connection) -> Result<bool> {
        let open: Option<bool> = db.query_row(
            "SELECT julianday('now')>=julianday(?1) AND julianday('now')<julianday(?2) AND julianday(?2)-julianday(?1)<=1.0",
            params![self.since, self.until],
            |row| row.get(0),
        )?;
        Ok(open == Some(true))
    }
}

/// A project without a row has it off. Without a window the answers are advice.
#[derive(Clone, Debug, Eq, PartialEq)]
pub(super) struct Setting {
    /// Only actions from after this are reviewed.
    pub(super) since: String,
    pub(super) window: Option<Window>,
}

/// The project that a runtime works in, and the person's settings folders.
#[derive(Clone)]
pub(crate) struct Place {
    pub(super) own: Vec<PathBuf>,
    pub(super) workspace: PathBuf,
    pub(super) edition: Edition,
}

impl Place {
    pub(crate) fn here() -> std::io::Result<Self> {
        Ok(Self { own: own_folders(), workspace: std::env::current_dir()?, edition: EDITION })
    }

    /// `None` when it is off, and when a list cannot be read.
    pub(super) fn setting(&self) -> Option<Setting> {
        let mut found = None;
        for folder in &self.own {
            let Some(text) = crate::off_limits::text_of(&folder.join(LIST), PROJECT_RULES_BYTES_MAX).ok()? else { continue };
            let listed: Listed = serde_json::from_str(&text).ok().filter(|listed: &Listed| listed.schema == SCHEMA)?;
            for row in listed.projects {
                if same_place(&row.project, Path::new(&self.workspace)) {
                    found = Some(row.setting(self.edition)?);
                }
            }
        }
        found
    }
}

impl Row {
    /// The public edition has only the advice. A list that another edition wrote opens no window in it.
    fn setting(self, edition: Edition) -> Option<Setting> {
        let window = match (self.mode, self.until) {
            (Mode::Advice, None) => None,
            (Mode::Low, Some(_)) if edition == Edition::Public => None,
            (Mode::Low, Some(until)) => Some(Window { since: self.since.clone(), until }),
            (Mode::Advice, Some(_)) | (Mode::Low, None) => return None,
        };
        Some(Setting { since: self.since, window })
    }
}
