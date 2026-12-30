//! A small live view that stands in the conversation at one tool step: what it shows, never its points.
//!
//! The journal keeps each definition and its revisions as the `inline_view` action of `agent.ui.changed`.
//! Its data come from the registered Glyph source it names ([`super::inline_data`]). It grants nothing.

use engine_core::limits::{INLINE_FIELD_BYTES_MAX, INLINE_FIELDS_MAX, INLINE_LINES_MAX, INLINE_VIEWS_LIVE_MAX};
use rusqlite::{Connection, params};
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};

use super::agent_ui::label;
use crate::effect_refusal::{EffectRefusal, bounded_cause};
use anyhow::Result;

/// What a view draws. The Python and Swift clients hold the same list.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum InlineKind {
    /// Two fields: how much is done, and how much there is.
    Progress,
    /// The last value of each field.
    Metric,
    /// Each field over time.
    Line,
    /// The last values of the fields, by length on one scale.
    Bars,
    /// Each field with its last, lowest and highest value.
    Table,
}

/// The tool step that a view belongs to.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct Anchor {
    pub(super) turn: String,
    pub(super) tool: String,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct InlineSpec {
    pub(super) source: String,
    pub(super) kind: InlineKind,
    pub(super) title: String,
    pub(super) fields: Vec<String>,
    /// `None` in what an agent sends: the step that makes the view.
    pub(super) anchor: Option<Anchor>,
}

impl InlineSpec {
    /// The rule that the definition breaks, by the name of its field.
    pub(super) fn broken(&self) -> Option<&'static str> {
        let count = self.fields.len();
        let counted = match self.kind {
            InlineKind::Progress => count == 2,
            InlineKind::Metric | InlineKind::Line => (1..=INLINE_LINES_MAX).contains(&count),
            InlineKind::Bars => (1..=INLINE_FIELDS_MAX).contains(&count),
            // An empty list is every metric of the source.
            InlineKind::Table => count <= INLINE_FIELDS_MAX,
        };
        if !label(&self.title) {
            Some("view.title takes one line of up to 160 bytes")
        } else if !counted {
            Some("view.fields: progress takes [done, total], metric and line 1 to 3, bars 1 to 12, table 0 to 12")
        } else if !self.fields.iter().all(|name| label(name) && name.len() <= INLINE_FIELD_BYTES_MAX) {
            Some("view.fields takes metric names")
        } else if self.fields.iter().collect::<BTreeSet<_>>().len() != count {
            Some("view.fields names each metric once")
        } else {
            None
        }
    }
}

pub(super) fn refusal(cause: &str) -> EffectRefusal {
    EffectRefusal {
        code: "inline_view_malformed".to_owned(),
        stage: "inline_view_check".to_owned(),
        cause: bounded_cause(cause),
    }
}

/// One view as the journal holds it now.
#[derive(Clone, Debug)]
pub(super) struct Defined {
    pub(super) spec: InlineSpec,
    /// The event that wrote this definition.
    pub(super) revision: i64,
    pub(super) shown: bool,
}

/// The part of `agent.ui.changed` that a view's definition is in.
#[derive(Deserialize)]
#[serde(tag = "action", rename_all = "snake_case")]
enum Written {
    InlineView { id: String, view: Option<InlineSpec> },
    InlineShown { id: String, shown: bool },
}

/// Whether the person sees a view whole or as its one line, and the newest definition of each view that is there.
pub(super) struct Definitions {
    pub(super) views: BTreeMap<String, Defined>,
    /// Views that the runtime makes itself have no definition here, but the person can close them too.
    pub(super) closed: BTreeSet<String>,
}

pub(super) fn definitions(db: &Connection, run: &str) -> Result<Definitions> {
    let mut statement = db.prepare_cached(
        "SELECT seq,payload FROM events WHERE run=? AND kind='agent.ui.changed'
         AND json_extract(payload,'$.action') IN ('inline_view','inline_shown') ORDER BY seq",
    )?;
    let mut rows = statement.query(params![run])?;
    let mut found = Definitions { views: BTreeMap::new(), closed: BTreeSet::new() };
    while let Some(row) = rows.next()? {
        let revision: i64 = row.get(0)?;
        match serde_json::from_str(&row.get::<_, String>(1)?)? {
            Written::InlineView { id, view: Some(spec) } => {
                let shown = !found.closed.contains(&id);
                found.views.insert(id, Defined { spec, revision, shown });
            }
            Written::InlineView { id, view: None } => {
                found.views.remove(&id);
                found.closed.remove(&id);
            }
            Written::InlineShown { id, shown } => {
                if shown { found.closed.remove(&id); } else { found.closed.insert(id.clone()); }
                if let Some(view) = found.views.get_mut(&id) { view.shown = shown; }
            }
        }
    }
    Ok(found)
}

pub(super) fn source_registered(db: &Connection, run: &str, source: &str) -> Result<bool> {
    Ok(db.query_row(
        "SELECT EXISTS(SELECT 1 FROM glyph_sources WHERE run=? AND stream=?)", params![run, source], |row| row.get(0),
    )?)
}

/// Whether one more view would keep more of them moving than a conversation may have.
pub(super) fn too_many_live(db: &Connection, run: &str, id: &str) -> Result<bool> {
    let mut live = 0;
    for (name, view) in definitions(db, run)?.views {
        if name != id && super::inline_data::moving(db, run, &view.spec.source)? {
            live += 1;
        }
    }
    Ok(live >= INLINE_VIEWS_LIVE_MAX)
}

/// A source that a view can name, with the metrics it has sent.
#[derive(Serialize)]
pub(super) struct DataSource {
    id: String,
    fields: Vec<String>,
}

pub(super) fn sources(db: &Connection, run: &str) -> Result<Vec<DataSource>> {
    let ids = db
        .prepare_cached("SELECT stream FROM glyph_sources WHERE run=? ORDER BY seq DESC LIMIT 32")?
        .query_map([run], |row| row.get::<_, String>(0))?
        .collect::<rusqlite::Result<Vec<_>>>()?;
    let mut names = db.prepare_cached("SELECT name FROM glyph_windows WHERE run=? AND stream=? ORDER BY name")?;
    ids.into_iter().map(|id| {
        let fields = names.query_map(params![run, id], |row| row.get(0))?.collect::<rusqlite::Result<_>>()?;
        Ok(DataSource { id, fields })
    }).collect()
}
