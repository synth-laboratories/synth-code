// The paper beside the workspace: how the two share the width, and the share a person chose.
import AppKit

extension NotebookController: NSSplitViewDelegate {
  func setPDFPaneVisible(_ visible: Bool) {
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    pdf.isHidden = !visible
    if !visible { workspace.frame = documentSplit.bounds }
    documentSplit.adjustSubviews()
    // The divider is a layer of its own, and AppKit moves it only in a layout pass.
    documentSplit.needsLayout = true
    documentSplitUpdating = wasUpdating
    if visible {
      applyDocumentSplitRatio()
    }
  }

  func applyDocumentSplitRatio() {
    guard !pdf.isHidden else { return }
    let width = documentSplit.bounds.width
    let height = documentSplit.bounds.height
    guard width > 0, height > 0 else { return }
    let divider = documentSplit.dividerThickness
    guard let lead = NotebookSplitGeometry.leadLength(
      extent: width,
      divider: divider,
      ratio: workspace.effectiveDocumentSplitFraction,
      fallback: NotebookSplitGeometry.defaultDocumentRatio,
      minLeading: 260,
      minTrailing: 240)
    else { return }
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    workspace.frame = NSRect(x: 0, y: 0, width: lead, height: height)
    pdf.frame = NSRect(
      x: lead + divider, y: 0, width: max(0, width - lead - divider), height: height)
    documentSplit.setPosition(lead, ofDividerAt: 0)
    documentSplitUpdating = wasUpdating
  }

  func splitView(_ splitView: NSSplitView, canCollapseSubview subview: NSView) -> Bool {
    false
  }

  func splitView(_ splitView: NSSplitView, shouldHideDividerAt dividerIndex: Int) -> Bool {
    splitView === documentSplit && pdf.isHidden
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMinCoordinate proposedMinimumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard splitView === documentSplit,
      let bounds = NotebookSplitGeometry.coordinateBounds(
        extent: splitView.bounds.width,
        divider: splitView.dividerThickness,
        minLeading: 260,
        minTrailing: 240)
    else { return proposedMinimumPosition }
    return max(proposedMinimumPosition, bounds.min)
  }

  func splitView(
    _ splitView: NSSplitView,
    constrainMaxCoordinate proposedMaximumPosition: CGFloat,
    ofSubviewAt dividerIndex: Int
  ) -> CGFloat {
    guard splitView === documentSplit,
      let bounds = NotebookSplitGeometry.coordinateBounds(
        extent: splitView.bounds.width,
        divider: splitView.dividerThickness,
        minLeading: 260,
        minTrailing: 240)
    else { return proposedMaximumPosition }
    return min(proposedMaximumPosition, bounds.max)
  }

  func splitView(_ splitView: NSSplitView, resizeSubviewsWithOldSize oldSize: NSSize) {
    guard splitView === documentSplit else {
      splitView.adjustSubviews()
      return
    }
    let width = splitView.bounds.width
    let height = splitView.bounds.height
    guard width > 0, height > 0 else { return }
    let wasUpdating = documentSplitUpdating
    documentSplitUpdating = true
    defer { documentSplitUpdating = wasUpdating }
    if pdf.isHidden {
      workspace.frame = splitView.bounds
      return
    }
    let divider = splitView.dividerThickness
    guard let lead = NotebookSplitGeometry.leadLength(
      extent: width,
      divider: divider,
      ratio: workspace.effectiveDocumentSplitFraction,
      fallback: NotebookSplitGeometry.defaultDocumentRatio,
      minLeading: 260,
      minTrailing: 240)
    else { return }
    workspace.frame = NSRect(x: 0, y: 0, width: lead, height: height)
    pdf.frame = NSRect(
      x: lead + divider, y: 0, width: max(0, width - lead - divider), height: height)
  }

  func splitViewDidResizeSubviews(_ notification: Notification) {
    guard let splitView = notification.object as? NSSplitView,
      splitView === documentSplit,
      !documentSplitUpdating,
      !pdf.isHidden
    else { return }
    let width = splitView.bounds.width
    let usable = width - splitView.dividerThickness
    guard width > 0, usable > 0 else { return }
    let ratio = NotebookSplitGeometry.clampRatio(
      Double(workspace.frame.width / usable),
      fallback: NotebookSplitGeometry.defaultDocumentRatio)
    workspace.setDocumentSplitFraction(ratio)
  }
}
