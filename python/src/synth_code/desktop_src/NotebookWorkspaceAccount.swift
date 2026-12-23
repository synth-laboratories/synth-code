// The account and the usage ring stand in one place of the window in all three modes.
import AppKit

/// The coding view owns both controls. They stand at the foot of the side bar, or beside its button while it is away.
@MainActor
final class NotebookAccountPlace {
  private static let side: CGFloat = 34
  private(set) var controls: (account: NSView, usage: NSView)?
  /// The room the side bar leaves at its foot.
  var foot: CGFloat { controls == nil ? 0 : 47 }

  func hold(_ controls: (account: NSView, usage: NSView), in workspace: NotebookWorkspace) {
    self.controls = controls
    for view in [controls.account, controls.usage] {
      workspace.addSubview(view)
      view.isHidden = false
    }
    workspace.projectTree.foot = foot
    workspace.needsLayout = true
  }

  /// Places both, and answers with the width they take in the top bar from START on.
  func place(under tree: NSView, bar: CGFloat, start: CGFloat) -> CGFloat {
    guard let controls else { return 0 }
    let side = Self.side
    guard tree.isHidden else {
      controls.account.frame = NSRect(x: 8, y: 7, width: max(side, tree.frame.width - side - 24), height: 33)
      controls.usage.frame = NSRect(x: tree.frame.width - side - 10, y: 7, width: side, height: 33)
      return 0
    }
    controls.account.frame = NSRect(x: start, y: bar, width: side, height: 28)
    controls.usage.frame = NSRect(x: start + side, y: bar, width: side, height: 28)
    return 2 * side
  }
}
