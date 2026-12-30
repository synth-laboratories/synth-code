//! What the person decided about this project, where the runtime has to hold it (SUB-1533).
//!
//! Actor: any agent. Operation: use the network from a command or script, or open a file outside the
//! project. Resource: this computer's network and files. Authority: the person, with `/security`.
//!
//! `python/synth_code/project_rules.py` writes the list and gives it the same meaning: the rule of a
//! folder, those around it and those inside it, and the strictest wins. It is read again for each use.
//! A list that cannot be read closes everything. The label of a project and the stopped companies hold in the
//! adapter, where a request is made (`model_access.py`). The label of one file holds in `off_limits`, which
//! closes it, and in `session_label`, which keeps it with the session that read it.
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};

use engine_core::limits::PROJECT_RULES_BYTES_MAX;
use serde::{Deserialize, Serialize};

use crate::credential_files::own_folders;

const SCHEMA: &str = "synth-project-rules/v1";
const LIST: &str = "project-rules.json";

/// What commands and scripts may reach; more is stricter.
#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, Ord, PartialEq, PartialOrd)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Network {
    /// No rule: any site, after a card that a mode or a standing approval can answer.
    #[default]
    Any,
    /// Listed sites; the whole network with the person's own card.
    Listed,
    /// The person's own card each time.
    Ask,
    None,
}

/// Who may get a text; more is stricter.
#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, Ord, PartialEq, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Label {
    #[default]
    Public,
    Private,
    NoTraining,
    Secret,
}

impl Label {
    /// A file from this label on goes to no model that is not on this Mac, and none is set up.
    pub(crate) const CLOSED: Self = Self::NoTraining;

    /// What a project with this label is called.
    pub(crate) const fn of_project(self) -> &'static str {
        match self {
            Self::Public => "Public",
            Self::Private => "Private",
            Self::NoTraining => "No training",
            Self::Secret => "Local only",
        }
    }

    pub(crate) const fn words(self) -> &'static str {
        match self {
            Self::Public => "public",
            Self::Private => "private",
            Self::NoTraining => "do not train",
            Self::Secret => "secret",
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Listed {
    schema: String,
    projects: Vec<Row>,
}

/// A row from before a setting existed has the meaning it had then.
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Row {
    pub(crate) project: PathBuf,
    pub(crate) label: Label,
    pub(crate) stopped: BTreeSet<String>,
    #[serde(rename = "since")]
    _since: String,
    #[serde(default)]
    network: Network,
    #[serde(default)]
    project_only: bool,
    /// Files and folders with their own label, by real path.
    #[serde(default)]
    files: BTreeMap<PathBuf, Label>,
}

/// The strictest of the rules that reach one project.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(crate) struct Rules {
    pub(crate) label: Label,
    pub(crate) network: Network,
    /// Everything outside the project is off limits.
    pub(crate) project_only: bool,
}

/// The rules that reach PROJECT, or why the list says nothing.
pub(crate) fn of(project: &Path) -> Result<Rules, String> {
    rules_in(&own_folders(), project)
}

/// Every file and folder with its own label, in any project, or why the list says nothing.
pub(crate) fn files() -> Result<Vec<(PathBuf, Label)>, String> {
    Ok(rows_in(&own_folders())?.into_iter().flat_map(|row| row.files).collect())
}

/// The projects with a rule of their own that is stricter than PROJECT's, also those inside it: closed to a session of
/// PROJECT. PROJECT follows the rules of the folders around it, so none of those is here.
pub(crate) fn stricter_projects(project: &Path) -> Result<Vec<(PathBuf, Label)>, String> {
    stricter_in(&own_folders(), project)
}

fn stricter_in(own: &[PathBuf], project: &Path) -> Result<Vec<(PathBuf, Label)>, String> {
    let here = place(project)?;
    let rows = rows_in(own)?;
    let around = |row: &&Row| here.starts_with(folded(&row.project));
    // A folder that the person said nothing about is private.
    let unset = if rows.iter().any(|row| folded(&row.project) == here) { Label::Public } else { Label::Private };
    let mine = rows.iter().filter(around).map(|row| row.label).fold(unset, Label::max);
    Ok(rows.into_iter().filter(|row| row.label > mine).map(|row| (row.project, row.label)).collect())
}

/// The strictest own label of PATH and the folders around it.
pub(crate) fn label_of(path: &Path) -> Result<Label, String> {
    Ok(files()?.iter().filter(|(file, _)| crate::off_limits::lies_in(path, file)).map(|(_, label)| *label).max().unwrap_or_default())
}

/// Whether PATH has a stricter label than PROJECT.
pub(crate) fn stricter_than_project(path: &Path, project: &Path) -> Result<bool, String> {
    let label = label_of(path)?;
    Ok(label > Label::Public && label > of(project)?.label)
}

/// Every row of the lists in the folders OWN, or why a list says nothing.
pub(crate) fn rows_in(own: &[PathBuf]) -> Result<Vec<Row>, String> {
    let mut rows = Vec::new();
    for list in own.iter().map(|own| own.join(LIST)) {
        rows.extend(read(&list).map_err(|fault| {
            format!("the rules of the person's projects cannot be read ({fault}), so nothing is opened: {}", list.display())
        })?);
    }
    Ok(rows)
}

fn rules_in(own: &[PathBuf], project: &Path) -> Result<Rules, String> {
    let here = place(project)?;
    let mut rules = Rules::default();
    let mut own_label: Option<Label> = None;
    for row in rows_in(own)? {
        let there = folded(&row.project);
        if here.starts_with(&there) || there.starts_with(&here) {
            own_label = if here == there { Some(own_label.unwrap_or_default().max(row.label)) } else { own_label };
            rules.label = rules.label.max(row.label);
            rules.network = rules.network.max(row.network);
            rules.project_only |= row.project_only;
        }
    }
    // A folder that the person said nothing about is private.
    rules.label = rules.label.max(own_label.unwrap_or(Label::Private));
    Ok(rules)
}

/// PROJECT as the rules name it. A folder that is not there is judged by its name, as in Python.
fn place(project: &Path) -> Result<PathBuf, String> {
    let real = project.canonicalize().or_else(|_| std::path::absolute(project));
    Ok(folded(&real.map_err(|error| format!("the project has no path: {error}"))?))
}

fn folded(path: &Path) -> PathBuf {
    PathBuf::from(path.to_string_lossy().to_lowercase())
}

fn read(list: &Path) -> Result<Vec<Row>, &'static str> {
    let Some(text) = crate::off_limits::text_of(list, PROJECT_RULES_BYTES_MAX)? else { return Ok(Vec::new()) };
    let listed: Listed = serde_json::from_str(&text).map_err(|_| "its fields are not valid")?;
    if listed.schema != SCHEMA || listed.projects.iter().any(|row| !row.project.is_absolute() || row.files.keys().any(|file| !file.is_absolute())) {
        return Err("its fields are not valid");
    }
    Ok(listed.projects)
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::expect_used)]
mod tests {
    use super::{LIST, Label, Network, Rules, rules_in, stricter_in};
    use std::path::PathBuf;

    #[test]
    fn a_stricter_project_is_closed_also_inside_and_one_around_never() {
        let root = std::env::temp_dir().join(format!("stricter-projects-{}", std::process::id()));
        for folder in ["own", "Work/inner/deep", "Other", "Open"] {
            std::fs::create_dir_all(root.join(folder)).expect("folder");
        }
        let root = root.canonicalize().expect("real");
        let own = [root.join("own")];
        let write = |rows: &[(&str, &str)]| {
            let rows: Vec<String> = rows.iter().map(|(name, label)| {
                format!(r#"{{"project":"{}","label":"{label}","stopped":[],"since":"x"}}"#, root.join(name).display())
            }).collect();
            std::fs::write(own[0].join(LIST), format!(r#"{{"schema":"synth-project-rules/v1","projects":[{}]}}"#, rows.join(",")))
                .expect("list");
        };
        let closed = |name: &str| -> Vec<String> {
            let found = stricter_in(&own, &root.join(name)).expect("rules");
            found.iter().map(|(path, _)| path.strip_prefix(&root).expect("inside").display().to_string()).collect()
        };
        write(&[("Work", "private"), ("Work/inner", "secret"), ("Other", "no_training"), ("Open", "public")]);
        assert_eq!(closed("Work"), ["Work/inner", "Other"]);
        assert_eq!(closed("Open"), ["Work", "Work/inner", "Other"]);
        assert_eq!(closed("unset"), ["Work/inner", "Other"]);
        assert_eq!(closed("Other"), ["Work/inner"]);
        assert_eq!(closed("Work/inner/deep"), Vec::<String>::new());
        write(&[("Work", "secret"), ("Work/inner", "public"), ("Other", "secret")]);
        assert_eq!(closed("Work/inner"), Vec::<String>::new(), "the rule around holds in it");
        std::fs::write(own[0].join(LIST), "{").expect("list");
        assert!(stricter_in(&own, &root.join("Work")).is_err());
        drop(std::fs::remove_dir_all(&root));
    }

    #[test]
    fn the_strictest_rule_holds_an_old_row_keeps_its_meaning_and_a_damaged_list_opens_nothing() {
        let root = std::env::temp_dir().join(format!("project-rules-{}", std::process::id()));
        std::fs::create_dir_all(root.join("own")).expect("folder");
        std::fs::create_dir_all(root.join("Work/inner")).expect("folder");
        std::fs::create_dir_all(root.join("Work2")).expect("folder");
        let root = root.canonicalize().expect("real");
        let own: [PathBuf; 2] = [root.join("own"), root.join("never-made")];
        let rules = |name: &str| rules_in(&own, &root.join(name));
        let row = |name: &str, more: &str| {
            format!(r#"{{"project":"{}","label":"no_training","stopped":[],"since":"x"{more}}}"#, root.join(name).display())
        };
        let write = |rows: &[String]| {
            std::fs::write(own[0].join(LIST), format!(r#"{{"schema":"synth-project-rules/v1","projects":[{}]}}"#, rows.join(",")))
                .expect("list");
        };
        let unset = Rules { label: Label::Private, ..Rules::default() };
        assert_eq!(rules("Work"), Ok(unset));
        write(&[row("Work", "")]);
        assert_eq!(rules("Work"), Ok(Rules { label: Label::NoTraining, ..unset }));
        write(&[row("Work", r#","network":"ask","project_only":true"#), row("Work/inner", r#","network":"none","project_only":false"#)]);
        let strictest = Rules { label: Label::NoTraining, network: Network::None, project_only: true };
        assert_eq!((rules("Work"), rules("Work/inner")), (Ok(strictest), Ok(strictest)));
        assert_eq!(rules("Work2"), Ok(unset));
        for damaged in ["", "[]", r#","network":"open""#, r#","project_only":"yes""#, r#","colour":"red""#, r#","files":{"a.txt":"secret"}"#, r#","files":{"/a":"open"}"#] {
            if damaged.starts_with(',') { write(&[row("Work2", damaged)]) } else { std::fs::write(own[0].join(LIST), damaged).expect("list") }
            assert!(rules("Work").is_err(), "{damaged}");
        }
        drop(std::fs::remove_dir_all(&root));
    }
}
