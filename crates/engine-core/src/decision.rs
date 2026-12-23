//! Replay accepts only valid transitions. Fresh decisions describe work for the shell.

mod state;

pub use state::{Entity, State};

use crate::lifecycle::{
    AdapterId, AgentStatus, CompositionChange, Effect as EffectState, EffectChange, EntityId,
    EntityKind, InputChange, JobChange, LifecycleError, NodeChange, OperationId, RunChange,
    Timestamp, ToolChange, Turn, TurnChange, WakeChange,
};
use crate::ports::{AdapterCommand, AdapterFrame};
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Open {
    Turn { context: EntityId },
    Tool { turn: EntityId },
    Input,
    Effect,
    Node { status: AgentStatus },
    Wake { at: Timestamp },
    Job,
    Composition { step: EntityId },
    Run,
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Change {
    Turn(TurnChange),
    Tool(ToolChange),
    Input(InputChange),
    Effect(EffectChange),
    Node(NodeChange),
    Wake(WakeChange),
    Job(JobChange),
    Composition(CompositionChange),
    Run(RunChange),
}

#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Fact {
    Opened { id: EntityId, initial: Open },
    Changed { id: EntityId, change: Change },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Input {
    Propose(Fact),
    AdapterFrame(AdapterFrame),
    StopDeadline { turn: EntityId, at: Timestamp },
    RecoverEffect { effect: EntityId },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Effect {
    Spawn {
        turn: EntityId,
    },
    Send {
        adapter: AdapterId,
        command: AdapterCommand,
    },
    Kill {
        adapter: AdapterId,
        turn: EntityId,
    },
    Dispatch {
        effect: EntityId,
        operation: OperationId,
    },
    Lookup {
        effect: EntityId,
        operation: OperationId,
    },
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum Wake {
    StopDeadline { turn: EntityId, at: Timestamp },
    Scheduled { wake: EntityId, at: Timestamp },
}

/// Append all facts atomically before executing effects or registering wakes. Replay calls
/// `apply` alone. Recovery submits an explicit input backed by fresh shell observations.
#[derive(Clone, Debug, Default, Eq, PartialEq)]
pub struct Decision {
    pub facts: Vec<Fact>,
    pub effects: Vec<Effect>,
    pub wakes: Vec<Wake>,
}

#[derive(Clone, Debug, Eq, PartialEq, thiserror::Error)]
pub enum CoreError {
    #[error("{kind:?} {id:?} is already open")]
    Duplicate { kind: EntityKind, id: EntityId },
    #[error("{kind:?} {id:?} does not exist")]
    Missing { kind: EntityKind, id: EntityId },
    #[error("{kind:?} {id:?} refuses {action} from {from}")]
    InvalidState {
        kind: EntityKind,
        id: EntityId,
        action: &'static str,
        from: &'static str,
    },
    #[error("turn {turn:?} still has {count} open tools; expected zero")]
    OpenTools { turn: EntityId, count: usize },
    #[error("{kind:?} {id:?} transition failed")]
    Lifecycle {
        kind: EntityKind,
        id: EntityId,
        #[source]
        source: LifecycleError,
    },
    #[error("tool {tool:?} was started without a corresponding open-tool entry for turn {turn:?}")]
    InconsistentToolIndex { tool: EntityId, turn: EntityId },
}

pub fn apply(state: &State, fact: &Fact) -> Result<State, CoreError> {
    let mut updated = state.clone();
    updated.apply(fact)?;
    Ok(updated)
}

pub fn decide(state: &State, input: &Input) -> Result<Decision, CoreError> {
    match input {
        Input::Propose(fact) => decide_fact(state, fact),
        Input::AdapterFrame(frame) => match frame {
            AdapterFrame::Finished { turn, outcome } => decide_fact(
                state,
                &Fact::Changed {
                    id: turn.clone(),
                    change: Change::Turn(TurnChange::Finish { outcome: *outcome }),
                },
            ),
            AdapterFrame::ToolOpened { turn, tool } => decide_fact(
                state,
                &Fact::Opened {
                    id: tool.clone(),
                    initial: Open::Tool { turn: turn.clone() },
                },
            ),
        },
        Input::StopDeadline { turn, at } => stop_deadline(state, turn, *at),
        Input::RecoverEffect { effect } => recover_effect(state, effect),
    }
}

fn decide_fact(state: &State, fact: &Fact) -> Result<Decision, CoreError> {
    // The same validation gates both the append proposal and replay.
    state.validate(fact)?;
    let mut decision = Decision {
        facts: vec![fact.clone()],
        ..Decision::default()
    };
    match fact {
        Fact::Opened {
            id,
            initial: Open::Turn { .. },
        } => {
            decision.effects.push(Effect::Spawn { turn: id.clone() });
        }
        Fact::Opened {
            id,
            initial: Open::Wake { at },
        } => {
            decision.wakes.push(Wake::Scheduled {
                wake: id.clone(),
                at: *at,
            });
        }
        Fact::Changed {
            id,
            change: Change::Turn(TurnChange::Start { adapter }),
        } => {
            if let Entity::Turn(Turn::Reserved { context }) = state.require(EntityKind::Turn, id)? {
                decision.effects.push(Effect::Send {
                    adapter: adapter.clone(),
                    command: AdapterCommand::Start {
                        turn: id.clone(),
                        context: context.clone(),
                    },
                });
            }
        }
        Fact::Changed {
            id,
            change: Change::Turn(TurnChange::Stop { deadline, .. }),
        } => {
            if let Entity::Turn(Turn::Running { adapter }) = state.require(EntityKind::Turn, id)? {
                decision.effects.push(Effect::Send {
                    adapter: adapter.clone(),
                    command: AdapterCommand::Stop { turn: id.clone() },
                });
                decision.wakes.push(Wake::StopDeadline {
                    turn: id.clone(),
                    at: *deadline,
                });
            }
        }
        Fact::Changed {
            id,
            change: Change::Effect(EffectChange::Dispatch { operation, .. }),
        } => {
            decision.effects.push(Effect::Dispatch {
                effect: id.clone(),
                operation: operation.clone(),
            });
        }
        Fact::Changed {
            id,
            change: Change::Effect(EffectChange::MarkInDoubt { operation }),
        } => {
            decision.effects.push(Effect::Lookup {
                effect: id.clone(),
                operation: operation.clone(),
            });
        }
        _ => {}
    }
    Ok(decision)
}

fn stop_deadline(state: &State, turn: &EntityId, at: Timestamp) -> Result<Decision, CoreError> {
    let current = state.require(EntityKind::Turn, turn)?;
    let Entity::Turn(Turn::Stopping {
        adapter, deadline, ..
    }) = current
    else {
        return Err(CoreError::InvalidState {
            kind: EntityKind::Turn,
            id: turn.clone(),
            action: "stop_deadline",
            from: current.phase(),
        });
    };
    if at < *deadline {
        return Err(CoreError::Lifecycle {
            kind: EntityKind::Turn,
            id: turn.clone(),
            source: LifecycleError::BeforeDeadline {
                at,
                minimum: *deadline,
            },
        });
    }
    Ok(Decision {
        effects: vec![Effect::Kill {
            adapter: adapter.clone(),
            turn: turn.clone(),
        }],
        ..Decision::default()
    })
}

fn recover_effect(state: &State, effect: &EntityId) -> Result<Decision, CoreError> {
    let current = state.require(EntityKind::Effect, effect)?;
    let operation = match current {
        Entity::Effect(
            EffectState::Dispatching { operation } | EffectState::InDoubt { operation },
        ) => operation,
        _ => {
            return Err(CoreError::InvalidState {
                kind: EntityKind::Effect,
                id: effect.clone(),
                action: "recover",
                from: current.phase(),
            });
        }
    };
    Ok(Decision {
        effects: vec![Effect::Lookup {
            effect: effect.clone(),
            operation: operation.clone(),
        }],
        ..Decision::default()
    })
}
