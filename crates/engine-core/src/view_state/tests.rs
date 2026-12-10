use super::*;

#[test]
fn p13_stale_writes_and_protected_region_changes_are_atomic() -> Result<(), Refusal> {
    let original = ViewState::default();
    let valid = Manage::Apply {
        expected_revision: 0,
        changes: vec![Change::SetTiling {
            tiling: Tiling::Compact,
        }],
    };
    let next = original.decide(&valid, Grant::Arrange, &RunId::fixture(), false, None)?;
    assert_eq!(next.revision, 1);
    assert_eq!(next.layout.tiling, Tiling::Compact);
    assert_eq!(
        next.decide(&valid, Grant::Arrange, &RunId::fixture(), false, None),
        Err(Refusal::Revision {
            current: 1,
            expected: 0
        })
    );

    for (change, refusal) in [
        (
            Change::SetComposerVisibility { visible: false },
            Refusal::ComposerHidden,
        ),
        (
            Change::SetApprovalVisibility { visible: false },
            Refusal::ApprovalHidden,
        ),
        (
            Change::Focus {
                target: Focus::Composer,
            },
            Refusal::ApprovalFocus,
        ),
    ] {
        let operation = Manage::Apply {
            expected_revision: 1,
            changes: vec![
                Change::SetTiling {
                    tiling: Tiling::Balanced,
                },
                change,
            ],
        };
        assert_eq!(
            next.decide(&operation, Grant::Arrange, &RunId::fixture(), true, None),
            Err(refusal)
        );
        assert_eq!(next.layout.tiling, Tiling::Compact);
    }
    Ok(())
}

#[test]
fn p13_full_layout_refusal_matrix() {
    let state = ViewState {
        revision: 1,
        ..ViewState::default()
    };
    let original = state.clone();
    let run = RunId::fixture();

    for stale in [false, true] {
        for pending in [false, true] {
            let cases = [
                (
                    Change::SetComposerVisibility { visible: false },
                    Refusal::ComposerHidden,
                    true,
                ),
                (
                    Change::SetApprovalVisibility { visible: false },
                    Refusal::ApprovalHidden,
                    true,
                ),
                (
                    Change::Focus {
                        target: Focus::Composer,
                    },
                    Refusal::ApprovalFocus,
                    pending,
                ),
            ];
            for (change, protected_refusal, protected) in cases {
                let expected_revision = if stale { 0 } else { 1 };
                let operation = Manage::Apply {
                    expected_revision,
                    changes: vec![change],
                };
                let expected = if stale {
                    Err(Refusal::Revision {
                        current: 1,
                        expected: 0,
                    })
                } else if protected {
                    Err(protected_refusal)
                } else {
                    Ok(ViewState {
                        revision: 2,
                        layout: Layout {
                            focus: Focus::Composer,
                            ..original.layout.clone()
                        },
                    })
                };
                assert_eq!(
                    state.decide(&operation, Grant::Arrange, &run, pending, None),
                    expected,
                    "stale={stale}, pending={pending}, operation={operation:?}",
                );
                assert_eq!(state, original);
            }
        }
    }
}

#[test]
fn p13_permissions_cas_and_batch_failures_keep_their_order() {
    let original = ViewState::default();
    let missing = Change::Unmount {
        id: MountId("missing".into()),
    };
    let protected = Change::SetComposerVisibility { visible: false };
    let write = |expected_revision, changes| Manage::Apply {
        expected_revision,
        changes,
    };
    let decide =
        |operation, grant| original.decide(operation, grant, &RunId::fixture(), true, None);

    let stale = write(1, vec![missing.clone(), protected.clone()]);
    assert_eq!(
        decide(&stale, Grant::Observe),
        Err(Refusal::Grant {
            required: Grant::Arrange,
            actual: Grant::Observe
        }),
    );
    assert_eq!(
        decide(&stale, Grant::Arrange),
        Err(Refusal::Revision {
            current: 0,
            expected: 1
        }),
    );
    let missing_first = write(0, vec![missing.clone(), protected.clone()]);
    let protected_first = write(0, vec![protected, missing]);
    assert_eq!(
        decide(&missing_first, Grant::Arrange),
        Err(Refusal::MissingMount),
    );
    assert_eq!(
        decide(&protected_first, Grant::Arrange),
        Err(Refusal::ComposerHidden),
    );
    assert_eq!(original, ViewState::default());
}

#[test]
fn p13_tiers_cannot_self_grant_or_undo_the_renderer() -> Result<(), Box<dyn std::error::Error>> {
    let original = ViewState::default();
    let operation = Manage::HotSwap {
        expected_revision: 0,
        renderer: "beta".to_owned().try_into()?,
    };
    assert_eq!(
        original.decide(&operation, Grant::Author, &RunId::fixture(), false, None),
        Err(Refusal::Grant {
            required: Grant::HotSwap,
            actual: Grant::Author
        })
    );
    let current = original.decide(&operation, Grant::HotSwap, &RunId::fixture(), false, None)?;
    let undo = Manage::Undo {
        expected_revision: 1,
    };
    assert_eq!(
        current.decide(
            &undo,
            Grant::Arrange,
            &RunId::fixture(),
            false,
            Some(&original.layout)
        ),
        Err(Refusal::Grant {
            required: Grant::HotSwap,
            actual: Grant::Arrange
        })
    );
    let restored = current.decide(
        &undo,
        Grant::HotSwap,
        &RunId::fixture(),
        false,
        Some(&original.layout),
    )?;
    assert_eq!(
        restored,
        ViewState {
            revision: 2,
            layout: original.layout
        }
    );
    Ok(())
}

#[test]
fn p13_cursor_only_accepts_a_mounted_emitter() -> Result<(), Box<dyn std::error::Error>> {
    let current = ViewState::default();
    let channel = "agent.selected".to_owned().try_into()?;
    let key = "node-1".to_owned().try_into()?;
    let select = Change::SelectCursor { channel, key };
    let denied = Manage::Apply {
        expected_revision: 0,
        changes: vec![select.clone()],
    };
    assert_eq!(
        current.decide(&denied, Grant::Arrange, &RunId::fixture(), false, None),
        Err(Refusal::UnknownCursor)
    );
    let Change::SelectCursor { channel, .. } = &select else {
        unreachable!()
    };
    let mount = Mount {
        id: "dock".to_owned().try_into()?,
        source_id: "engine.nodes".to_owned().try_into()?,
        view_id: "dock".to_owned().try_into()?,
        slot: Slot::RightBottom,
        density: Density::Standard,
        full_rows: None,
        review_criterion: None,
        review_checks: None,
        emits: Some(CursorBinding {
            channel: channel.clone(),
        }),
        consumes: None,
        mounted_by: None,
        comparison: None,
    };
    let applied = current.decide(
        &Manage::Apply {
            expected_revision: 0,
            changes: vec![
                Change::Mount {
                    mount: mount.clone(),
                },
                select,
            ],
        },
        Grant::Arrange,
        &RunId::fixture(),
        false,
        None,
    )?;
    assert_eq!(applied.layout.cursors.len(), 1);
    let unmount = Manage::Apply {
        expected_revision: 1,
        changes: vec![Change::Unmount { id: mount.id }],
    };
    assert!(
        applied
            .decide(&unmount, Grant::Arrange, &RunId::fixture(), false, None)?
            .layout
            .cursors
            .is_empty()
    );
    Ok(())
}

#[test]
fn grouping_is_run_scoped_and_owner_expansion_is_protected()
-> Result<(), Box<dyn std::error::Error>> {
    let run = RunId::fixture();
    let sibling: RunId = "sibling".to_owned().try_into()?;
    let group_id: GroupId = "delegation".to_owned().try_into()?;
    let operation = Manage::Apply {
        expected_revision: 0,
        changes: vec![Change::GroupActivity {
            group_id: group_id.clone(),
            turn: "first-turn".to_owned().try_into()?,
            tool_id: "agent:first-turn:delegate".to_owned().try_into()?,
            include_descendants: true,
        }],
    };
    let current = ViewState::default().decide(&operation, Grant::Arrange, &run, false, None)?;
    assert_eq!(current.layout.activity_groups.len(), 1);
    assert!(!current.layout.activity_groups[0].expanded());
    let expand = Manage::Apply {
        expected_revision: 1,
        changes: vec![Change::SetActivityExpanded {
            group_id: group_id.clone(),
            expanded: true,
        }],
    };
    assert_eq!(
        current.decide(&expand, Grant::Arrange, &run, false, None),
        Err(Refusal::Grant {
            required: Grant::Owner,
            actual: Grant::Arrange
        })
    );
    let expanded = current.decide(&expand, Grant::Owner, &run, false, None)?;
    assert!(expanded.layout.activity_groups[0].expanded());
    let ungroup = Manage::Apply {
        expected_revision: 2,
        changes: vec![Change::UngroupActivity { group_id }],
    };
    assert_eq!(
        expanded.decide(&ungroup, Grant::Arrange, &sibling, false, None),
        Err(Refusal::UnknownGroup)
    );
    assert_eq!(
        expanded.decide(&ungroup, Grant::Arrange, &run, false, None),
        Err(Refusal::Grant {
            required: Grant::Owner,
            actual: Grant::Arrange
        })
    );
    assert!(
        expanded
            .decide(&ungroup, Grant::Owner, &run, false, None)?
            .layout
            .activity_groups
            .is_empty()
    );
    assert_eq!(
        expanded.decide(&expand, Grant::Owner, &run, false, None),
        Err(Refusal::Revision {
            current: 2,
            expected: 1
        })
    );
    Ok(())
}

#[test]
fn routine_activity_selects_distinct_tools_and_undo_restores_visibility()
-> Result<(), Box<dyn std::error::Error>> {
    let run = RunId::fixture();
    let turn: TurnId = "core-1".to_owned().try_into()?;
    let group_id: GroupId = "routine".to_owned().try_into()?;
    let first: ToolId = "item-a".to_owned().try_into()?;
    let second: ToolId = "item-b".to_owned().try_into()?;
    let change = |tool_ids| Change::GroupTools {
        group_id: group_id.clone(),
        turn: turn.clone(),
        tool_ids,
    };
    let apply = |expected_revision, change| Manage::Apply {
        expected_revision,
        changes: vec![change],
    };
    let current = ViewState::default();
    assert!(matches!(
        current.decide(
            &apply(0, change(vec![first.clone()])),
            Grant::Arrange,
            &run,
            false,
            None
        ),
        Err(Refusal::RoutineToolCount { actual: 1, .. })
    ));
    assert_eq!(
        current.decide(
            &apply(0, change(vec![first.clone(), first.clone()])),
            Grant::Arrange,
            &run,
            false,
            None
        ),
        Err(Refusal::GroupConflict)
    );
    let grouped = current.decide(
        &apply(0, change(vec![first.clone(), second.clone()])),
        Grant::Arrange,
        &run,
        false,
        None,
    )?;
    assert!(matches!(&grouped.layout.activity_groups[..],
        [ActivityGroup::Routine { tool_ids, expanded: false, .. }] if tool_ids == &vec![first.clone(), second.clone()]));
    let undone = grouped.decide(
        &Manage::Undo {
            expected_revision: 1,
        },
        Grant::Arrange,
        &run,
        false,
        Some(&current.layout),
    )?;
    assert!(undone.layout.activity_groups.is_empty());
    assert_eq!(undone.revision, 2);
    Ok(())
}

#[test]
fn review_criterion_is_bounded_single_line_text() -> Result<(), Box<dyn std::error::Error>> {
    let rule = "Preserve each incumbent achievement.";
    let valid = ReviewCriterion::try_from(rule.to_owned())?;
    assert_eq!(valid.0, rule);
    for invalid in ["".to_owned(), "  ".to_owned(), "a\nb".to_owned(), "a".repeat(257)] {
        assert!(ReviewCriterion::try_from(invalid).is_err());
    }
    assert!(ReviewCriterion::try_from("λ".repeat(128)).is_ok());
    assert!(ReviewCriterion::try_from("λ".repeat(129)).is_err());
    Ok(())
}
