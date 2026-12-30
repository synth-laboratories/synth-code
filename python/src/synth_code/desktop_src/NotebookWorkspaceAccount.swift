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

extension NotebookWorkspace {
  func prepareNavigationButtons() {
    treeButton.setAccessibilityLabel("Toggle project sidebar")
    newThreadButton.title = "New thread"
    newThreadButton.font = .systemFont(ofSize: 13, weight: .medium)
    newThreadButton.image = NSImage(systemSymbolName: "square.and.pencil", accessibilityDescription: nil)
    newThreadButton.target = self
    newThreadButton.action = #selector(newThreadFromBar)
    newThreadButton.toolTip = "New thread (⌘N)"
    newThreadButton.setAccessibilityLabel("New thread")
    newThreadButton.setAccessibilityIdentifier("workspace.new-thread")
    for button in [treeButton, newThreadButton] {
      button.isBordered = false
      button.contentTintColor = NotebookWorkspace.quiet
      button.isHidden = true
      addSubview(button)
    }
  }

  @objc private func newThreadFromBar() {
    guard !newThreadButton.isHiddenOrHasHiddenAncestor else { return }
    projectTree.onCommand?("new-thread", nil)
  }

  func layoutTopToolbar(width: CGFloat, height: CGFloat, compact: Bool) {
    let unified = projectTree.unifiedCodingMode
    chrome.isHidden = !unified
    for control: NSView in [modes, captureButton, inspectorButton] { control.isHidden = unified }
    inboxButton.isHidden = unified && inboxButton.waiting == 0
    if unified {
      chrome.frame = NSRect(x: 0, y: max(0, height - 54), width: width, height: 54)
      chrome.place(in: self)
      return
    }
    let yButton = max(0, height - 33)
    let yControl = max(0, height - 34)
    treeButton.isHidden = !treeEnabled
    treeButton.frame = NSRect(x: 12, y: yControl, width: 30, height: 28)

    let hidden = projectTree.isHidden
    let hint = hidden ? "Show project sidebar (⌘0)" : "Hide project sidebar (⌘0)"
    if treeButton.toolTip != hint { treeButton.toolTip = hint }

    let showNew = treeEnabled && hidden && projectTree.unifiedCodingMode && mode != .notebook
    let named = width >= 900
    let newWidth: CGFloat = named ? 104 : 30
    newThreadButton.isHidden = !showNew
    if showNew {
      newThreadButton.imagePosition = named ? .imageLeading : .imageOnly
      newThreadButton.frame = NSRect(x: 46, y: yControl, width: newWidth, height: 28)
    } else {
      newThreadButton.frame = .zero
    }
    let start: CGFloat = treeEnabled ? 46 + (showNew ? newWidth + 4 : 0) : 8
    let inboxX = start + 4 + account.place(under: projectTree, bar: yControl, start: start)
    let inboxW = inboxButton.width(compact: compact)
    inboxButton.frame = NSRect(x: inboxX, y: yButton, width: inboxW, height: 26)
    let leftEdge = inboxX + inboxW + 8

    // A mark alone in a narrow window, so the three views keep their names.
    let namedTools: CGFloat = compact ? 180 : 198
    let marked = width < 620 || width - leftEdge - namedTools < 250
    for button in [captureButton, inspectorButton] { button.imagePosition = marked ? .imageOnly : .noImage }
    let inspectorW: CGFloat = marked ? 34 : compact ? 82 : 90
    let captureW: CGFloat = marked ? 34 : compact ? 74 : 84
    let inspectorX = max(leftEdge, width - inspectorW - 10)
    let captureX = max(leftEdge, inspectorX - captureW - 6)
    inspectorButton.frame = NSRect(x: inspectorX, y: yButton, width: inspectorW, height: 26)
    captureButton.frame = NSRect(x: captureX, y: yButton, width: captureW, height: 26)

    let rightEdge = captureX - 8
    let availableCenter = max(0, rightEdge - leftEdge)
    let modeWidth = min(250, availableCenter)
    let centeredX = (width - modeWidth) * 0.5
    let modeX = min(max(leftEdge, centeredX), max(leftEdge, rightEdge - modeWidth))
    modes.frame = NSRect(x: modeX, y: yControl, width: modeWidth, height: 28)
  }
}

@MainActor
extension NotebookWorkspace {
  func focusTree() {
    guard treeEnabled, !editor.hasMarkedText() else { return }
    if projectTree.isHidden { toggleTree() }
    layoutSubtreeIfNeeded()
    projectTree.focusCurrent()
  }

  @objc func toggleTree() {
    guard treeEnabled else { return }
    if projectTree.isHidden {
      state.sidebarHidden = false
      treeOverlayRequested = true
    } else {
      state.sidebarHidden = !projectTree.isOverlay
      treeOverlayRequested = false
    }
    needsLayout = true
    syncLayoutCollapsePreferences()
    remember()
  }
}
