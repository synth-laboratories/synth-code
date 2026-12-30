//! Which agents one standing approval covers (owner's decision of 23 December 2026).
//!
//! Permission goes up, never down. An approval given to a subagent also covers the agents above
//! it and, when that line reaches Core, every side agent. One given to Core covers Core and the
//! side agents. One given to a side agent covers that agent only. Agents at the same level do not
//! share. An agent whose place in the run is not known is never covered and sets no standing
//! approval. Model: `NeverDown` in `model/ApprovalGrants.tla`.

use crate::messaging::{names_side_agent, side_agent_kind};
use anyhow::Result;
use rusqlite::{Connection, OptionalExtension, params};
use serde::{Deserialize, Serialize};

const CORE: &str = "core";

/// Where an agent stands in its run.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, Eq, PartialEq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Level {
    /// Any agent opened below another one: a subagent, or a node of a swarm or a workflow.
    Subagent,
    Core,
    /// It stands beside Core: a side agent of the run's agent set, or one opened as a node.
    Side,
}

/// An agent with a known place: who asked for a card, and who holds the approval given on it.
#[derive(Clone, Debug, Deserialize, Serialize, Eq, PartialEq)]
pub(crate) struct Holder {
    /// The role its turns run as: `core`, a side agent's name, or its node.
    agent: String,
    level: Level,
    /// The agents above a subagent, nearest first, up to Core or to the first side agent on its
    /// line. Empty for the other levels. A node keeps the parent it was opened under.
    above: Vec<String>,
}

/// Who asked for a card.
#[derive(Clone, Debug, Serialize, Eq, PartialEq)]
#[serde(tag = "place", rename_all = "snake_case")]
pub(crate) enum Asker {
    Agent(Holder),
    /// No agent's turn proposed it, or the agent's place in the run is not known.
    Unplaced,
}

impl Asker {
    /// Core or an agent that stands beside it. A subagent may do less than Core.
    pub(super) fn is_core_or_beside(&self) -> bool {
        matches!(self, Self::Agent(agent) if agent.level != Level::Subagent)
    }
}

impl Holder {
    pub(crate) const fn level(&self) -> Level {
        self.level
    }

    /// Whether an approval that this agent holds also decides a card of `asker`.
    pub(super) fn covers(&self, asker: &Asker) -> bool {
        let Asker::Agent(asker) = asker else { return false };
        asker == self
            || match self.level {
                Level::Side => false,
                Level::Core => asker.level == Level::Side,
                Level::Subagent => {
                    self.above.contains(&asker.agent) || (asker.level == Level::Side && self.is_below_core())
                }
            }
    }

    fn is_below_core(&self) -> bool {
        self.above.iter().any(|agent| agent == CORE)
    }
}

/// The agent whose turn proposed `effect`.
pub(crate) fn of(db: &Connection, run: &str, effect: &str) -> Result<Asker> {
    let agent: Option<String> = db
        .query_row(
            "SELECT t.role FROM effect_delivery d JOIN turns t ON t.run=d.run AND t.id=d.turn
             WHERE d.run=?1 AND d.id=?2",
            params![run, effect],
            |row| row.get(0),
        )
        .optional()?;
    agent.map_or(Ok(Asker::Unplaced), |agent| place(db, run, agent))
}

/// What an agent is, before the line above it is read.
enum Kind {
    Core,
    Side,
    Below { parent: Option<String> },
}

/// `None` when the run holds no such agent, or when a turn does not say which one it is: a subagent
/// may be opened under a side agent's name.
fn kind(db: &Connection, run: &str, agent: &str) -> Result<Option<Kind>> {
    if agent == CORE {
        return Ok(Some(Kind::Core));
    }
    Ok(match (node(db, run, agent)?, names_side_agent(db, run, agent)?) {
        (Some(_), true) | (None, false) => None,
        (None, true) => Some(Kind::Side),
        (Some(node), false) if side_agent_kind(node.kind.as_deref()) => Some(Kind::Side),
        (Some(node), false) => Some(Kind::Below { parent: node.parent }),
    })
}

fn place(db: &Connection, run: &str, agent: String) -> Result<Asker> {
    let (level, above) = match kind(db, run, &agent)? {
        None => return Ok(Asker::Unplaced),
        Some(Kind::Core) => (Level::Core, Vec::new()),
        Some(Kind::Side) => (Level::Side, Vec::new()),
        Some(Kind::Below { parent }) => match line_above(db, run, &agent, parent)? {
            Some(above) => (Level::Subagent, above),
            None => return Ok(Asker::Unplaced),
        },
    };
    Ok(Asker::Agent(Holder { agent, level, above }))
}

/// The agents above `agent`, whose own parent is `parent`. The line ends at Core or at the first
/// side agent, also one that Core opened: nothing goes from there down to Core. `None` when the
/// record leads to neither: a parent is missing or not known, or the line runs in a circle.
fn line_above(db: &Connection, run: &str, agent: &str, parent: Option<String>) -> Result<Option<Vec<String>>> {
    let mut above = Vec::new();
    let mut next = parent;
    while let Some(parent) = next {
        if parent == agent || above.contains(&parent) {
            return Ok(None);
        }
        let found = kind(db, run, &parent)?;
        above.push(parent);
        next = match found {
            None => return Ok(None),
            Some(Kind::Core | Kind::Side) => return Ok(Some(above)),
            Some(Kind::Below { parent }) => parent,
        };
    }
    Ok(None)
}

struct Node {
    parent: Option<String>,
    kind: Option<String>,
}

fn node(db: &Connection, run: &str, id: &str) -> Result<Option<Node>> {
    Ok(db
        .query_row(
            "SELECT parent,json_extract(input,'$[1]') FROM nodes WHERE run=?1 AND id=?2",
            params![run, id],
            |row| Ok(Node { parent: row.get(0)?, kind: row.get(1)? }),
        )
        .optional()?)
}
