use engine_core::decision::{Change, CoreError, Effect, Entity, Open};
use engine_core::lifecycle::{
    AdapterId, Effect as EffectState, EffectChange, EntityKind, LifecycleError, OperationId,
    ToolChange, ToolOutcome, TurnChange, TurnOutcome,
};
use engine_core::{EntityId, Fact, Input, State, Timestamp, apply, decide};

#[test]
fn finish_requires_tool_settlement_and_replay_cannot_duplicate_it() -> Result<(), CoreError> {
    let turn = EntityId("turn".into());
    let tool = EntityId("tool".into());
    let reserve = Fact::Opened {
        id: turn.clone(),
        initial: Open::Turn {
            context: EntityId("context".into()),
        },
    };
    let start = Fact::Changed {
        id: turn.clone(),
        change: Change::Turn(TurnChange::Start {
            adapter: AdapterId("adapter".into()),
        }),
    };
    let start_tool = Fact::Opened {
        id: tool.clone(),
        initial: Open::Tool { turn: turn.clone() },
    };
    let finish_tool = Fact::Changed {
        id: tool,
        change: Change::Tool(ToolChange::Finish {
            outcome: ToolOutcome::Succeeded,
        }),
    };
    let finish = Fact::Changed {
        id: turn.clone(),
        change: Change::Turn(TurnChange::Finish {
            outcome: TurnOutcome::Completed,
        }),
    };

    let initial = State::default();
    let first = decide(&initial, &Input::Propose(reserve.clone()))?;
    assert_eq!(first.facts.as_slice(), std::slice::from_ref(&reserve));
    assert_eq!(first.effects, [Effect::Spawn { turn: turn.clone() }]);
    assert_eq!(initial.get(EntityKind::Turn, &turn), None);
    let mut state = apply(&initial, &reserve)?;
    state.apply(&start)?;
    state.apply(&start_tool)?;
    assert_eq!(
        decide(&state, &Input::Propose(finish.clone())),
        Err(CoreError::OpenTools {
            turn: turn.clone(),
            count: 1
        })
    );
    assert_eq!(
        state.apply(&finish),
        Err(CoreError::OpenTools {
            turn: turn.clone(),
            count: 1
        })
    );
    state.apply(&finish_tool)?;
    assert!(matches!(
        state.apply(&finish_tool),
        Err(CoreError::Lifecycle {
            source: LifecycleError::Transition(_),
            ..
        })
    ));
    state.apply(&finish)?;
    assert_eq!(
        state.get(EntityKind::Turn, &turn).map(Entity::phase),
        Some("finished")
    );
    assert!(matches!(
        state.apply(&finish),
        Err(CoreError::Lifecycle {
            source: LifecycleError::Transition(_),
            ..
        })
    ));
    Ok(())
}

#[test]
fn uncertain_effect_recovers_by_lookup_until_absence_is_proven() -> Result<(), CoreError> {
    let effect = EntityId("effect".into());
    let operation = OperationId("first-operation".into());
    let dispatch = EffectChange::Dispatch {
        at: Timestamp(2),
        lease_until: Timestamp(5),
        operation: operation.clone(),
    };
    let mut state = State::default();
    state.apply(&Fact::Opened {
        id: effect.clone(),
        initial: Open::Effect,
    })?;
    let change = |change| Fact::Changed {
        id: effect.clone(),
        change: Change::Effect(change),
    };
    state.apply(&change(EffectChange::Approve))?;
    state.apply(&change(EffectChange::Claim {
        at: Timestamp(1),
        lease_until: Timestamp(5),
    }))?;

    let planned = decide(&state, &Input::Propose(change(dispatch.clone())))?;
    assert_eq!(
        planned.effects,
        [Effect::Dispatch {
            effect: effect.clone(),
            operation: operation.clone()
        }]
    );
    for fact in &planned.facts {
        state.apply(fact)?;
    }
    state.apply(&change(EffectChange::MarkInDoubt {
        operation: operation.clone(),
    }))?;
    assert!(matches!(
        decide(&state, &Input::Propose(change(dispatch))),
        Err(CoreError::Lifecycle {
            source: LifecycleError::Transition(_),
            ..
        })
    ));
    let recovery = decide(
        &state,
        &Input::RecoverEffect {
            effect: effect.clone(),
        },
    )?;
    assert!(recovery.facts.is_empty());
    assert_eq!(
        recovery.effects,
        [Effect::Lookup {
            effect: effect.clone(),
            operation: operation.clone()
        }]
    );

    let stale = change(EffectChange::LookupDefinitelyAbsent {
        operation: OperationId("stale-operation".into()),
    });
    assert!(matches!(
        state.apply(&stale),
        Err(CoreError::Lifecycle {
            source: LifecycleError::StaleOperation { .. },
            ..
        })
    ));
    state.apply(&change(EffectChange::LookupDefinitelyAbsent { operation }))?;
    assert_eq!(
        state.get(EntityKind::Effect, &effect),
        Some(&Entity::Effect(EffectState::Approved))
    );
    Ok(())
}
