// SUB-868. Words of the conversation that are dragged onto a page become one line there, where they are dropped.
import AppKit

/// The place of a new line. Without a block it is the end of the page.
struct NotebookDropPlace: Equatable {
  let blockID: String?
  let position: String?
}

@MainActor
extension NotebookWorkspace {
  /// TYPE marks words of the conversation on a pasteboard. Other text is not taken by the outline.
  func acceptAnswers(of type: NSPasteboard.PasteboardType) {
    answerType = type
    for page in family { page.registerDrops() }
  }

  func registerDrops() {
    table.registerForDraggedTypes([Self.blockDragType] + [(host ?? self).answerType].compactMap { $0 })
  }

  func droppedAnswer(_ pasteboard: NSPasteboard) -> String? {
    guard let type = (host ?? self).answerType,
      let text = pasteboard.string(forType: type)?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty
    else { return nil }
    return text
  }

  /// Where a line dropped at ROW goes. A subtree shown alone keeps it.
  func answerPlace(row: Int, _ operation: NSTableView.DropOperation) -> NotebookDropPlace {
    if visibleBlocks.indices.contains(row) {
      let block = visibleBlocks[row]
      let inside = operation == .on || block.id == zoomID
      return NotebookDropPlace(blockID: block.id, position: inside ? "child" : "before")
    }
    if let last = visibleBlocks.last(where: { $0.parentID == zoomID }) {
      return NotebookDropPlace(blockID: last.id, position: "after")
    }
    return NotebookDropPlace(blockID: zoomID, position: zoomID == nil ? nil : "child")
  }

  /// Writes TEXT once. The open line is saved first; when that fails nothing is written.
  func dropAnswer(
    _ text: String, words: NotebookWords?, row: Int, _ operation: NSTableView.DropOperation
  ) -> Bool {
    guard !busy, matches == nil, draftConflict == nil, titling == nil, response != nil else { return false }
    let place = answerPlace(row: row, operation)
    // Nobody is named for words that the app does not know.
    let origins = words.map { NotebookTextOrigins($0.found(in: text)) } ?? .init()
    selectedBlockIDs.removeAll()
    afterSave { [weak self] in
      guard let self else { return }
      self.request("capture-at", pageID: self.state.pageID, blockID: place.blockID, text: text, suffix: place.position,
        origins: origins)
    }
    return true
  }
}
