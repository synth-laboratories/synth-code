//! Whether one model may get a project's text: the reading half of `python/synth_code/model_access.py` (SUB-1521).
//!
//! Actor: an agent, by its model requests. Operation: show it text of another project of the person. Resource: that text.
//! Authority: the person's rule and standing yes in that other project. The adapter checks each request again.
//!
//! The companies behind a route come from the same list as in Python. A route that is not on it is trusted least.
use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::LazyLock;

use serde::Deserialize;

const TRUST: &str = include_str!("../schema/route_trust.json");
const ALLOWED: &str = "model-access.json";
const ALLOWED_SCHEMA: &str = "synth-model-access/v1";
const UNKNOWN: &str = "unknown";

#[derive(Default, Deserialize)]
struct Trust {
    companies: Vec<Company>,
    routes: Vec<Listed>,
}

#[derive(Deserialize)]
struct Company {
    id: String,
    security: String,
    training: String,
}

#[derive(Deserialize)]
struct Listed {
    provider: String,
    model: Option<String>,
    companies: Vec<String>,
}

/// A list that cannot be read names no route, so each one is trusted least.
static LIST: LazyLock<Trust> = LazyLock::new(|| serde_json::from_str(TRUST).unwrap_or_default());

/// A provider and a model, with every company behind it.
#[derive(Clone, Debug)]
pub(crate) struct Route {
    provider: String,
    model: String,
    companies: BTreeSet<String>,
}

impl Route {
    pub(crate) fn new(provider: &str, model: &str) -> Self {
        let named = |wanted: Option<&str>| {
            LIST.routes.iter().find(|row| row.provider == provider && row.model.as_deref() == wanted)
        };
        let companies = named(Some(model)).or_else(|| named(None))
            .map_or_else(|| BTreeSet::from([UNKNOWN.to_owned()]), |row| row.companies.iter().cloned().collect());
        Self { provider: provider.to_owned(), model: model.to_owned(), companies }
    }

    /// Whether private text may go there without a question.
    fn open_to_all(&self) -> bool {
        self.companies.iter().all(|id| {
            LIST.companies.iter().any(|company| {
                company.id == *id && company.security == "high" && company.training == "assumed"
            })
        })
    }

    /// Whether the person stopped a company behind it, or may have.
    pub(crate) fn stopped_by(&self, stopped: &BTreeSet<String>) -> bool {
        !stopped.is_empty() && (self.companies.contains(UNKNOWN) || !self.companies.is_disjoint(stopped))
    }
}

/// The routes of the agents that RUN has now. What one of them reads reaches the others.
pub(crate) fn of_run(db: &rusqlite::Connection, run: &str) -> anyhow::Result<Vec<Route>> {
    let configured: bool = db.query_row("SELECT EXISTS(SELECT 1 FROM profiles WHERE run=?)", [run], |row| row.get(0))?;
    if !configured {
        return Ok(vec![Route::new(UNKNOWN, UNKNOWN)]);
    }
    let (_, profile) = crate::profiles::load_active(db, run)?;
    let snapshot = crate::models::snapshot(db, run, Some(&profile))?;
    Ok(snapshot.targets.iter().map(|target| { let (provider, model) = target.route(); Route::new(provider, model) }).collect())
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Allowed {
    schema: String,
    allowed: Vec<Yes>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Yes {
    project: PathBuf,
    provider: String,
    model: String,
    companies: BTreeSet<String>,
    #[serde(rename = "since")]
    _since: String,
}

/// Every standing yes that the person gave to a model.
pub(crate) struct Answers(Vec<Yes>);

impl Answers {
    /// Those in FOLDERS, Synth Code's own. A list that says nothing allows nothing.
    pub(crate) fn read(folders: &[PathBuf]) -> Self {
        let rows = folders.iter().filter_map(|folder| {
            let listed: Allowed = serde_json::from_slice(&std::fs::read(folder.join(ALLOWED)).ok()?).ok()?;
            (listed.schema == ALLOWED_SCHEMA).then_some(listed.allowed)
        });
        Self(rows.flatten().collect())
    }

    /// Whether ROUTE may get private text of PROJECT.
    pub(crate) fn open(&self, project: &Path, route: &Route) -> bool {
        let real = std::fs::canonicalize(project).unwrap_or_else(|_| project.to_owned());
        route.open_to_all() || self.0.iter().any(|yes| {
            yes.project == real && yes.provider == route.provider && yes.model == route.model
                && yes.companies.is_superset(&route.companies)
        })
    }
}
