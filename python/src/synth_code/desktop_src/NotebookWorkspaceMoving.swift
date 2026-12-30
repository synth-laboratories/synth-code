// SUB-868. Command-Shift-Up and Command-Shift-Down move the open line, or the selected lines, with all that is in them.
import AppKit

@MainActor
extension NotebookWorkspace {
  enum LineWay { case up, down }

  static let lineSteps: [Selector] = [#selector(moveLineUp(_:)), #selector(moveLineDown(_:))]

  /// The modifiers a person holds. An arrow key brings two of its own.
  static func heldModifiers(_ event: NSEvent) -> NSEvent.ModifierFlags {
    event.modifierFlags.intersection(.deviceIndependentFlagsMask).subtracting([.numericPad, .function, .capsLock])
  }

  static func lineStep(_ event: NSEvent) -> Selector? {
    guard heldModifiers(event) == [.command, .shift] else { return nil }
    switch event.keyCode {
    case 126: return #selector(moveLineUp(_:))
    case 125: return #selector(moveLineDown(_:))
    default: return nil
    }
  }

  @objc func moveLineUp(_ sender: Any?) { moveLines(.up) }
  @objc func moveLineDown(_ sender: Any?) { moveLines(.down) }

  /// A key of the editor that is not typing: it waits for the store, or it moves the line.
  func takesKey(_ event: NSEvent) -> Bool {
    if saving.strays, !busy, !goesOn(event) { settleStray() }
    // The keys of a word that is being put together belong to the input method.
    if !editor.hasMarkedText(), hold(.key(event)) { return true }
    guard let step = Self.lineStep(event), !editor.hasMarkedText() else { return false }
    editor.doCommand(by: step)
    return true
  }

  /// One change of the outline, so one undo takes it back. The caret and the selection stay with the lines.
  func moveLines(_ way: LineWay) {
    guard !busy, draftConflict == nil, matches == nil, response != nil, !editor.hasMarkedText() else { return }
    if isMultiSelect {
      let lines = topLevelSelectedBlocks()
      guard let place = place(for: lines, way), let encoded = Self.encodeBlockIDs(lines.map(\.id)) else { return }
      runBulkOps(
        [NotebookBulkOp(action: "bulk-move", blockID: place.target, text: encoded, suffix: place.position)],
        keepSelection: true)
      return
    }
    dismissAutocomplete()
    let line = response?.blocks.first { $0.id == state.blockID }
    let place = line.flatMap { self.place(for: [$0], way) }
    // A new line has its place only when it is saved.
    if state.dirty, line == nil || place != nil {
      afterSave { [weak self] in self?.moveLines(way) }
    } else if let line, let place {
      request("move-block", pageID: state.pageID, blockID: line.id, text: place.target, suffix: place.position)
    }
  }

  /// Over the line next to LINES, which have one parent. At the end of its parent a line goes on to the parent next to
  /// it and keeps its depth. Nil where there is none, and nothing leaves the block that is shown alone.
  private func place(for lines: [NotebookBlock], _ way: LineWay) -> (target: String, position: String)? {
    let blocks = response?.blocks ?? []
    func inside(_ parent: String?) -> [NotebookBlock] { blocks.filter { $0.parentID == parent } }
    func next(to block: NotebookBlock) -> NotebookBlock? {
      let row = inside(block.parentID)
      guard let index = row.firstIndex(where: { $0.id == block.id }) else { return nil }
      let other = way == .up ? index - 1 : index + 1
      return row.indices.contains(other) ? row[other] : nil
    }
    guard let first = lines.first, let edge = way == .up ? first : lines.last,
      lines.allSatisfy({ $0.parentID == first.parentID && $0.id != zoomID })
    else { return nil }
    if let other = next(to: edge) { return (other.id, way == .up ? "before" : "after") }
    guard first.parentID != zoomID, let parent = blocks.first(where: { $0.id == first.parentID }),
      let other = next(to: parent)
    else { return nil }
    if way == .up, let last = inside(other.id).last { return (last.id, "after") }
    return (other.id, "child")
  }
}
