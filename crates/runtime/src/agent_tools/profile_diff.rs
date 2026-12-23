//! The approval card's profile diff: one changed field of one agent entry.
//!
//! Wire shape (pinned by `agent_profile_proposal.json`): `{entry, field, before, after}`, where
//! `field` names which agent-entry field changed and so which types `before`/`after` carry.

use serde::{Deserialize, Serialize};

use crate::profile_agents::{AgentEntry, AgentGrants, ContextRecipe, MonitorTemplate, PromptSource, RoleClass, WakePolicy, store::AgentRevision};

/// One changed field of one agent entry, as the approval card shows it.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) struct ProfileDiff {
    /// The agent the change targets; `*` for set-wide changes (rollback).
    pub(crate) entry: String,
    #[serde(flatten)]
    pub(crate) change: FieldChange,
}

/// What changed, tagged on the wire by `field`.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "field", rename_all = "snake_case")]
pub(crate) enum FieldChange {
    Enabled(Revised<bool>),
    Role(Revised<RoleClass>),
    Prompt(Revised<PromptSource>),
    Tools(Revised<Vec<String>>),
    Wake(Revised<WakePolicy>),
    Context(Revised<ContextRecipe>),
    Grants(Revised<AgentGrants>),
    /// The agent's `monitor_templates` list (SYN-6427).
    MonitorTemplates(Revised<Vec<MonitorTemplate>>),
    /// A whole entry added or removed.
    Entry(EntryChange),
    /// A rollback's version step.
    Version { before: i64, after: i64 },
    /// A rollback's agent names, before and after.
    Agents { before: Vec<String>, after: Vec<String> },
    /// A playbook edit (SYN-6432): the item or revision each side names, and the lines only it has.
    Playbook { before: PlaybookLines, after: PlaybookLines }, // lane:playbook
}

/// A revised entry field. `before` is `null` when the named agent is not in the applied set.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) struct Revised<T> {
    pub(crate) before: Option<T>,
    pub(crate) after: T,
}

/// One side of a playbook edit: what it names (`heuristics.h3`, `revision 4`) and its own lines.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) struct PlaybookLines {
    pub(crate) item: String,
    pub(crate) lines: Vec<String>,
}

/// The side of an entry change that has no entry; `null` on the wire.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub(crate) struct NoEntry;

/// An added entry shows the whole entry; a removed one shows its name (`null` when the named
/// agent is not in the applied set).
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(untagged)]
pub(crate) enum EntryChange {
    Added { before: NoEntry, after: Box<AgentEntry> },
    Removed { before: Option<String>, after: NoEntry },
}

impl FieldChange {
    /// The change `revision` makes to `entry` (`None`: the agent is not in the applied set).
    pub(crate) fn revised(entry: Option<&AgentEntry>, revision: &AgentRevision) -> Self {
        fn change<T>(entry: Option<&AgentEntry>, read: impl FnOnce(&AgentEntry) -> T, after: T) -> Revised<T> {
            Revised { before: entry.map(read), after }
        }
        match revision.clone() {
            AgentRevision::Enabled(after) => Self::Enabled(change(entry, |e| e.enabled, after)),
            AgentRevision::Role(after) => Self::Role(change(entry, |e| e.role, after)),
            AgentRevision::Prompt(after) => Self::Prompt(change(entry, |e| e.prompt.clone(), after)),
            AgentRevision::Tools(after) => Self::Tools(change(entry, |e| e.tools.clone(), after)),
            AgentRevision::Wake(after) => Self::Wake(change(entry, |e| e.wake.clone(), after)),
            AgentRevision::Context(after) => Self::Context(change(entry, |e| e.context.clone(), after)),
            AgentRevision::Grants(after) => Self::Grants(change(entry, |e| e.grants.clone(), after)),
            AgentRevision::MonitorTemplates(after) => {
                Self::MonitorTemplates(change(entry, |e| e.monitor_templates.clone(), after))
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[derive(Deserialize, Serialize)]
    struct Proposal {
        tool: String,
        actor: String,
        arguments: Box<serde_json::value::RawValue>,
        diff: Vec<ProfileDiff>,
    }

    /// The pinned card fixture decodes into the typed diff and re-encodes byte-for-byte.
    #[test]
    fn fixture_round_trips() -> anyhow::Result<()> {
        let fixture = include_str!("agent_profile_proposal.json").trim_end();
        let proposal: Proposal = serde_json::from_str(fixture)?;
        assert_eq!(
            proposal.diff,
            vec![ProfileDiff {
                entry: "advisor".into(),
                change: FieldChange::Tools(Revised {
                    before: Some(vec!["read_journal".into()]),
                    after: vec!["notify_user".into()],
                }),
            }]
        );
        assert_eq!(serde_json::to_string_pretty(&proposal)?, fixture);
        Ok(())
    }

    /// Every arm keeps the `{entry, field, before, after}` wire shape, including `null` sides.
    #[test]
    fn arms_round_trip() -> anyhow::Result<()> {
        let cases = [
            r#"{"entry":"a","field":"enabled","before":null,"after":true}"#,
            r#"{"entry":"a","field":"entry","before":"a","after":null}"#,
            r#"{"entry":"a","field":"entry","before":null,"after":null}"#,
            r#"{"entry":"*","field":"version","before":3,"after":2}"#,
            r#"{"entry":"*","field":"agents","before":["a","b"],"after":["a"]}"#,
            r#"{"entry":"a","field":"monitor_templates","before":[],"after":[{"launch":"hillclimb","id":"{target}-x","spec":{"k":1}}]}"#,
        ];
        for case in cases {
            let diff: ProfileDiff = serde_json::from_str(case)?;
            assert_eq!(serde_json::to_string(&diff)?, case);
        }
        Ok(())
    }
}
