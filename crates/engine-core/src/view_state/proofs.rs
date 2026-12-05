use super::*;

#[kani::proof]
// One change and the at-most-15-byte lifecycle comparisons use no heap-backed layout.
#[kani::unwind(32)]
fn p13_guarded_refusal_table() {
    let stale: bool = kani::any();
    let pending: bool = kani::any();
    let insufficient: bool = kani::any();
    let (change, invariant, protected) = match (kani::any::<bool>(), kani::any::<bool>()) {
        (true, _) => (
            Change::SetComposerVisibility { visible: false },
            Refusal::ComposerHidden,
            true,
        ),
        (false, true) => (
            Change::SetApprovalVisibility { visible: false },
            Refusal::ApprovalHidden,
            true,
        ),
        (false, false) => (
            Change::Focus {
                target: Focus::Composer,
            },
            Refusal::ApprovalFocus,
            pending,
        ),
    };
    let current = 1;
    let expected = if stale { 0 } else { current };
    let grant = if insufficient {
        Grant::Observe
    } else {
        Grant::Arrange
    };
    let changes = [change];
    let required = change_grant(&changes);
    assert_eq!(required, Grant::Arrange);
    let mut applied = 0;
    let mut committed = current;
    let result = with_staged_revision(
        current,
        grant,
        required,
        ViewRevisionChange::StageWrite { expected },
        |staged| {
            apply_guarded_changes(&changes, pending, |_| {
                applied += 1;
                Ok(())
            })?;
            committed = staged
                .advance(ViewRevisionChange::CommitWrite)?
                .base_revision();
            Ok(())
        },
    );
    if insufficient {
        assert_eq!(
            result,
            Err(Refusal::Grant {
                required,
                actual: grant
            })
        );
    } else if stale {
        assert_eq!(result, Err(Refusal::Revision { current, expected }));
    } else if protected {
        assert_eq!(result, Err(invariant));
    } else {
        assert_eq!(result, Ok(()));
    }
    if insufficient || stale || protected {
        assert_eq!(applied, 0);
        assert_eq!(committed, current);
    } else {
        assert_eq!(applied, 1);
        assert_eq!(committed, current + 1);
    }
}

#[kani::proof]
// The longest phase/action string in the view transition table is "discard_preview"
// (15 bytes). Bound CBMC's byte-wise comparison, with unwinding assertions enabled.
#[kani::unwind(32)]
fn preview_never_acquires_write_custody() {
    let revision = i64::from(kani::any::<u8>());
    let state = ViewRevision::Committed { revision };
    let preview = state.advance(ViewRevisionChange::Preview { expected: revision });
    assert!(preview.is_ok());
    if let Ok(preview) = preview {
        assert!(preview.advance(ViewRevisionChange::CommitWrite).is_err());
        assert!(preview.advance(ViewRevisionChange::CommitUndo).is_err());
        assert_eq!(
            preview.advance(ViewRevisionChange::DiscardPreview),
            Ok(state)
        );
    }
}
