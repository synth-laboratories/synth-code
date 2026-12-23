// Two writers capture expected revisions independently. Preview, approval,
// resize, and commit are distinct actions; validation uses commit-time state.
module ui_layout_cas {
  type Proposal = {expected: int, edit: str}
  type View = {
    revision: int, expanded: bool, undo: List[bool], narrow: bool,
    composer: bool, approvals: bool, approvalsVisible: bool, focus: str
  }
  type Layout = {
    revision: int, expanded: bool, undo: List[bool], approvals: bool,
    narrow: bool, composer: bool, approvalsVisible: bool, focus: str,
    pending: int -> Proposal, staleRefusal: bool, staleWrite: bool, denied: bool,
    justRefusedStale: bool, beforeStaleRefusal: View
  }

  var layout: Layout
  pure val emptyProposal = {expected: 0, edit: "none"}

  pure def viewOf(state: Layout): View = {
    revision: state.revision, expanded: state.expanded, undo: state.undo, narrow: state.narrow,
    composer: state.composer, approvals: state.approvals, approvalsVisible: state.approvalsVisible,
    focus: state.focus
  }

  pure val initialView: View = {
    revision: 0, expanded: false, undo: [], narrow: false, composer: true,
    approvals: false, approvalsVisible: true, focus: "composer"
  }

  action init = layout' = {
    revision: initialView.revision, expanded: initialView.expanded, undo: initialView.undo,
    narrow: initialView.narrow, composer: initialView.composer, approvals: initialView.approvals,
    approvalsVisible: initialView.approvalsVisible, focus: initialView.focus,
    pending: Map(1 -> emptyProposal, 2 -> emptyProposal),
    staleRefusal: false, staleWrite: false, denied: false, justRefusedStale: false,
    beforeStaleRefusal: initialView
  }

  action preview(writer: int, edit: str): bool = all {
    layout.pending.get(writer).edit == "none",
    layout' = {
      ...layout, pending: layout.pending.put(writer, {expected: layout.revision, edit: edit})
    }
  }

  action requestApproval = all {
    not(layout.approvals),
    layout' = { ...layout, approvals: true, focus: "approval", justRefusedStale: false }
  }

  action resolveApproval = all {
    layout.approvals,
    layout' = { ...layout, approvals: false, focus: "composer", justRefusedStale: false }
  }

  action resize = layout' = {
    ...layout,
    narrow: not(layout.narrow),
    justRefusedStale: false,
    focus: if (not(layout.narrow) and layout.focus == "side") "composer" else layout.focus
  }

  action commit(writer: int): bool = all {
    val proposal = layout.pending.get(writer)
    val remaining = layout.pending.put(writer, emptyProposal)
    val stale = proposal.expected != layout.revision
    val forbidden = or {
      proposal.edit == "hide_composer",
      proposal.edit == "cover_approval",
      proposal.edit == "focus_side" and
        (layout.approvals or layout.narrow or not(layout.expanded)),
      proposal.edit == "undo" and layout.undo.length() == 0
    }
    all {
      proposal.edit != "none",
      if (stale)
        layout' = {
          ...layout, pending: remaining, staleRefusal: true,
          justRefusedStale: true, beforeStaleRefusal: viewOf(layout)
        }
      else if (forbidden)
        layout' = { ...layout, pending: remaining, denied: true }
      else all {
        layout.revision < 3,
        val expanded =
          if (proposal.edit == "undo") layout.undo.nth(layout.undo.length() - 1)
          else if (proposal.edit == "arrange") not(layout.expanded)
          else layout.expanded
        layout' = {
          ...layout,
          revision: layout.revision + 1,
          expanded: expanded,
          undo: if (proposal.edit == "undo") layout.undo.slice(0, layout.undo.length() - 1)
                else layout.undo.append(layout.expanded),
          composer: layout.composer and proposal.edit != "hide_composer",
          approvalsVisible: layout.approvalsVisible and proposal.edit != "cover_approval",
          focus: if (proposal.edit == "focus_side") "side"
                 else if (layout.focus == "side" and not(expanded)) "composer" else layout.focus,
          pending: remaining,
          staleWrite: layout.staleWrite or stale,
          justRefusedStale: false
        }
      }
    }
  }

  action step = any {
    nondet writer = Set(1, 2).oneOf()
    nondet edit = Set("arrange", "undo", "focus_side", "hide_composer", "cover_approval").oneOf()
    preview(writer, edit),
    nondet writer = Set(1, 2).oneOf()
    commit(writer),
    requestApproval,
    resolveApproval,
    resize,
    layout' = layout
  }

  val protectedSurface = all {
    layout.composer,
    layout.approvalsVisible,
    layout.approvals implies layout.focus == "approval",
    layout.focus == "side" implies (layout.expanded and not(layout.narrow))
  }
  val cas = all {
    not(layout.staleWrite),
    layout.justRefusedStale implies viewOf(layout) == layout.beforeStaleRefusal
  }
  val concurrentWriterRefused = layout.staleRefusal and layout.revision > 0
  val unsafeProposalRefused = layout.denied and layout.approvals
}
