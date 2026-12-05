use super::{Change, CoreError, Fact, Open};
use crate::lifecycle::{
    Composition, Effect, EntityId, EntityKind, Input, Job, LifecycleError, Node, Run, Tool, Turn,
    TurnChange, Wake,
};
use std::collections::BTreeMap;
use std::collections::BTreeSet;

#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct State {
    entities: BTreeMap<EntityKind, BTreeMap<EntityId, Entity>>,
    open_tools: BTreeMap<EntityId, BTreeSet<EntityId>>,
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Entity {
    Turn(Turn),
    Tool(Tool),
    Input(Input),
    Effect(Effect),
    Node(Node),
    Wake(Wake),
    Job(Job),
    Composition(Composition),
    Run(Run),
}

impl State {
    pub fn get(&self, kind: EntityKind, id: &EntityId) -> Option<&Entity> {
        self.entities.get(&kind)?.get(id)
    }

    pub(super) fn require(&self, kind: EntityKind, id: &EntityId) -> Result<&Entity, CoreError> {
        self.get(kind, id).ok_or_else(|| CoreError::Missing {
            kind,
            id: id.clone(),
        })
    }

    /// Mutable replay for a shell that already owns its run state.
    pub fn apply(&mut self, fact: &Fact) -> Result<(), CoreError> {
        let (kind, id, next) = self.validate(fact)?;
        match &next {
            Entity::Tool(Tool::Started { turn }) => {
                self.open_tools
                    .entry(turn.clone())
                    .or_default()
                    .insert(id.clone());
            }
            Entity::Tool(Tool::Finished { turn, .. }) => self.remove_open_tool(turn, id)?,
            _ => {}
        }
        self.entities
            .entry(kind)
            .or_default()
            .insert(id.clone(), next);
        Ok(())
    }

    pub(super) fn validate<'fact>(
        &self,
        fact: &'fact Fact,
    ) -> Result<(EntityKind, &'fact EntityId, Entity), CoreError> {
        match fact {
            Fact::Opened { id, initial } => {
                let (kind, next) = Entity::open(initial);
                if self.get(kind, id).is_some() {
                    return Err(CoreError::Duplicate {
                        kind,
                        id: id.clone(),
                    });
                }
                if let Open::Tool { turn } = initial {
                    let turn_state = self.require(EntityKind::Turn, turn)?;
                    if !matches!(
                        turn_state,
                        Entity::Turn(Turn::Running { .. } | Turn::Stopping { .. })
                    ) {
                        return Err(CoreError::InvalidState {
                            kind: EntityKind::Turn,
                            id: turn.clone(),
                            action: "open_tool",
                            from: turn_state.phase(),
                        });
                    }
                }
                Ok((kind, id, next))
            }
            Fact::Changed { id, change } => {
                let kind = change.kind();
                let current = self.require(kind, id)?;
                let next = current
                    .advance(change)
                    .map_err(|source| CoreError::Lifecycle {
                        kind,
                        id: id.clone(),
                        source,
                    })?;
                if matches!(
                    change,
                    Change::Turn(TurnChange::Finish { .. } | TurnChange::ForceCancel { .. })
                ) && let Some(tools) = self.open_tools.get(id)
                {
                    return Err(CoreError::OpenTools {
                        turn: id.clone(),
                        count: tools.len(),
                    });
                }
                Ok((kind, id, next))
            }
        }
    }

    fn remove_open_tool(&mut self, turn: &EntityId, tool: &EntityId) -> Result<(), CoreError> {
        let Some(tools) = self.open_tools.get_mut(turn) else {
            return Err(CoreError::InconsistentToolIndex {
                tool: tool.clone(),
                turn: turn.clone(),
            });
        };
        if !tools.remove(tool) {
            return Err(CoreError::InconsistentToolIndex {
                tool: tool.clone(),
                turn: turn.clone(),
            });
        }
        if tools.is_empty() {
            self.open_tools.remove(turn);
        }
        Ok(())
    }
}

impl Entity {
    pub const fn phase(&self) -> &'static str {
        match self {
            Self::Turn(state) => state.phase(),
            Self::Tool(state) => state.phase(),
            Self::Input(state) => state.phase(),
            Self::Effect(state) => state.phase(),
            Self::Node(state) => state.phase(),
            Self::Wake(state) => state.phase(),
            Self::Job(state) => state.phase(),
            Self::Composition(state) => state.phase(),
            Self::Run(state) => state.phase(),
        }
    }

    fn open(initial: &Open) -> (EntityKind, Self) {
        match initial {
            Open::Turn { context } => (
                EntityKind::Turn,
                Self::Turn(Turn::Reserved {
                    context: context.clone(),
                }),
            ),
            Open::Tool { turn } => (
                EntityKind::Tool,
                Self::Tool(Tool::Started { turn: turn.clone() }),
            ),
            Open::Input => (EntityKind::Input, Self::Input(Input::Received)),
            Open::Effect => (EntityKind::Effect, Self::Effect(Effect::Proposed)),
            Open::Node { status } => (EntityKind::Node, Self::Node(Node::Open { status: *status })),
            Open::Wake { at } => (EntityKind::Wake, Self::Wake(Wake::Scheduled { at: *at })),
            Open::Job => (EntityKind::Job, Self::Job(Job::Ready)),
            Open::Composition { step } => (
                EntityKind::Composition,
                Self::Composition(Composition::Active { step: step.clone() }),
            ),
            Open::Run => (EntityKind::Run, Self::Run(Run::Active)),
        }
    }

    fn advance(&self, change: &Change) -> Result<Self, LifecycleError> {
        match (self, change) {
            (Self::Turn(state), Change::Turn(change)) => state.advance(change).map(Self::Turn),
            (Self::Tool(state), Change::Tool(change)) => state.advance(change).map(Self::Tool),
            (Self::Input(state), Change::Input(change)) => state.advance(change).map(Self::Input),
            (Self::Effect(state), Change::Effect(change)) => {
                state.advance(change).map(Self::Effect)
            }
            (Self::Node(state), Change::Node(change)) => state.advance(change).map(Self::Node),
            (Self::Wake(state), Change::Wake(change)) => state.advance(change).map(Self::Wake),
            (Self::Job(state), Change::Job(change)) => state.advance(change).map(Self::Job),
            (Self::Composition(state), Change::Composition(change)) => {
                state.advance(change).map(Self::Composition)
            }
            (Self::Run(state), Change::Run(change)) => state.advance(change).map(Self::Run),
            _ => unreachable!("an entity indexed by kind must match its change"),
        }
    }
}

impl Change {
    const fn kind(&self) -> EntityKind {
        match self {
            Self::Turn(_) => EntityKind::Turn,
            Self::Tool(_) => EntityKind::Tool,
            Self::Input(_) => EntityKind::Input,
            Self::Effect(_) => EntityKind::Effect,
            Self::Node(_) => EntityKind::Node,
            Self::Wake(_) => EntityKind::Wake,
            Self::Job(_) => EntityKind::Job,
            Self::Composition(_) => EntityKind::Composition,
            Self::Run(_) => EntityKind::Run,
        }
    }
}
