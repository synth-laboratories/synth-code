// SUB-1145. Seamless block switching, visual-line navigation, multi-select bulk ops, and drag reorder.
import AppKit

enum NotebookBlockTarget: Equatable {
  case block(id: String, caret: NotebookCaretPlacement)
  case newBlock
}

struct NotebookBulkOp: Equatable {
  let action: String
  let blockID: String?
  let text: String?
  let suffix: String?
  var html: String? = nil
  var origins = NotebookTextOrigins()

  init(action: String, blockID: String?, text: String? = nil, suffix: String? = nil) {
    self.action = action
    self.blockID = blockID
    self.text = text
    self.suffix = suffix
  }
}

enum NotebookOutlinePaste {
  static let maxBytes = 524_288
  private static let maxDepth = 64
  /// A list that was typed has a space after its mark. TextEdit and Word put a tab there.
  private static let bulletPrefixes = ["- ", "* ", "+ "]
    + ["•", "◦", "▪", "⁃"].flatMap { [$0 + " ", $0 + "\t"] }

  private struct ParsedLine {
    let indent: Int
    let body: String
    let isBullet: Bool
  }

  private static func parseLines(_ raw: String) -> [ParsedLine] {
    let normalized = raw.replacingOccurrences(of: "\r\n", with: "\n")
      .replacingOccurrences(of: "\r", with: "\n")
    var result: [ParsedLine] = []
    for line in normalized.split(separator: "\n", omittingEmptySubsequences: false) {
      let trimmed = line.trimmingCharacters(in: .whitespaces)
      guard !trimmed.isEmpty else { continue }
      var indent = 0
      var index = line.startIndex
      while index < line.endIndex {
        let ch = line[index]
        if ch == "\t" {
          indent += 4
        } else if ch == " " {
          indent += 1
        } else {
          break
        }
        index = line.index(after: index)
      }
      var body = String(line[index...]).trimmingCharacters(in: .whitespaces)
      var isBullet = false
      for prefix in bulletPrefixes where body.hasPrefix(prefix) {
        body = String(body.dropFirst(prefix.count)).trimmingCharacters(in: .whitespaces)
        isBullet = true
        break
      }
      guard !body.isEmpty else { continue }
      result.append(ParsedLine(indent: indent, body: body, isBullet: isBullet))
    }
    return result
  }

  /// The HTML of a copied list. Its levels are there when the plain text has them on one. Its head says nothing of them.
  static func list(on pasteboard: NSPasteboard) -> String? {
    guard let html = pasteboard.string(forType: .html),
      html.range(of: #"<li[\s>]|mso-list:|MsoList"#, options: [.regularExpression, .caseInsensitive]) != nil
    else { return nil }
    let start = html.range(of: #"<body[\s>]"#, options: [.regularExpression, .caseInsensitive])?.lowerBound
    return String(html[(start ?? html.startIndex)...])
  }

  private static func isNumberedListItem(_ body: String) -> Bool {
    guard let first = body.first, first.isNumber else { return false }
    var idx = body.startIndex
    while idx < body.endIndex && body[idx].isNumber {
      idx = body.index(after: idx)
    }
    guard idx < body.endIndex, body[idx] == "." || body[idx] == ")" else { return false }
    let next = body.index(after: idx)
    return next < body.endIndex && body[next] == " "
  }

  static func shouldRouteAsOutline(
    _ raw: String,
    editorText: String,
    selectedRange: NSRange,
    list: String? = nil
  ) -> Bool {
    let lines = parseLines(raw)
    guard lines.count >= 2 else { return false }
    if list != nil { return true }
    let minIndent = lines.map(\.indent).min() ?? 0
    let hasStructure = lines.contains {
      $0.isBullet || $0.indent > minIndent || isNumberedListItem($0.body)
    }
    if hasStructure { return true }
    if editorText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return true }
    let totalLength = (editorText as NSString).length
    let atStart = selectedRange.location == 0
    let atEnd = selectedRange.location + selectedRange.length >= totalLength
    return atStart || atEnd
  }

  static func normalize(_ raw: String) -> String? {
    let whole = raw.replacingOccurrences(of: "\r\n", with: "\n")
    if NotebookTypedBlocks.holds(whole) { return whole }
    let lines = parseLines(raw)
    guard !lines.isEmpty else { return nil }
    var indentStack: [Int] = []
    var output: [String] = []
    output.reserveCapacity(lines.count)
    for item in lines {
      if indentStack.isEmpty {
        indentStack = [item.indent]
      } else {
        while indentStack.count > 1 && item.indent < indentStack.last! {
          indentStack.removeLast()
        }
        if item.indent > indentStack.last! {
          indentStack.append(item.indent)
        }
      }
      let depth = min(maxDepth, indentStack.count - 1)
      let tabs = depth > 0 ? String(repeating: "\t", count: depth) : ""
      output.append(tabs + item.body)
    }
    return output.joined(separator: "\n")
  }
}

@MainActor
final class NotebookOutlineTableView: NSTableView {
  var onKeyDown: ((NSEvent) -> Bool)?
  /// Takes a press while the store answers. Otherwise the table follows it.
  var onPress: ((NSPoint) -> Bool)?
  /// The menu of a line.
  var onMenu: ((Int) -> NSMenu?)?

  override func menu(for event: NSEvent) -> NSMenu? {
    onMenu?(row(at: convert(event.locationInWindow, from: nil))) ?? super.menu(for: event)
  }

  /// Where the mouse went down, while the table follows it.
  private(set) var pressed: NSPoint?

  override func mouseDown(with event: NSEvent) {
    let point = convert(event.locationInWindow, from: nil)
    if onPress?(point) == true { return }
    pressing(point) { super.mouseDown(with: event) }
  }

  func pressing(_ point: NSPoint, _ step: () -> Void) {
    pressed = point
    defer { pressed = nil }
    step()
  }

  override func keyDown(with event: NSEvent) {
    if onKeyDown?(event) == true { return }
    super.keyDown(with: event)
  }
}

@MainActor
extension NotebookWorkspace {
  static let blockDragType = NSPasteboard.PasteboardType("ai.usesynth.code.notebook.block-id")

  var isMultiSelect: Bool { selectedBlockIDs.count > 1 }

  func textView(_ textView: NSTextView, doCommandBy commandSelector: Selector) -> Bool {
    guard textView === editor, !editor.hasMarkedText(), !busy, draftConflict == nil,
      response != nil, matches == nil
    else { return false }

    if handleAutocompleteCommand(commandSelector) { return true }
    if holdStep(commandSelector) { return true }
    if let view = NotebookLineView(commandSelector) {
      apply(view)
      return true
    }
    if Self.lineSteps.contains(commandSelector) {
      moveLines(commandSelector == #selector(moveLineUp(_:)) ? .up : .down)
      return true
    }

    if commandSelector == #selector(NSResponder.moveUpAndModifySelection(_:)) {
      return extendMultiSelection(delta: -1)
    }
    if commandSelector == #selector(NSResponder.moveDownAndModifySelection(_:)) {
      return extendMultiSelection(delta: 1)
    }

    if commandSelector == #selector(NSResponder.moveUp(_:)) {
      guard editor.selectedRange().length == 0, editorVisualLineEdge().onFirst else { return false }
      let currentIndex: Int?
      if let blockID = state.blockID {
        currentIndex = visibleBlocks.firstIndex(where: { $0.id == blockID })
      } else {
        currentIndex = visibleBlocks.count
      }
      guard let index = currentIndex, index > 0, visibleBlocks.indices.contains(index - 1) else {
        return false
      }
      switchToBlock(visibleBlocks[index - 1], focus: true, caret: .column(caretColumn(), line: .last))
      return true
    }

    if commandSelector == #selector(NSResponder.moveDown(_:)) {
      guard editor.selectedRange().length == 0, editorVisualLineEdge().onLast else { return false }
      guard let blockID = state.blockID,
        let index = visibleBlocks.firstIndex(where: { $0.id == blockID }),
        visibleBlocks.indices.contains(index + 1)
      else { return false }
      switchToBlock(visibleBlocks[index + 1], focus: true, caret: .column(caretColumn(), line: .first))
      return true
    }

    if commandSelector == #selector(NSResponder.deleteBackward(_:))
      || commandSelector == #selector(NSResponder.deleteWordBackward(_:))
    {
      return joinAbove()
    }

    if commandSelector == #selector(NSResponder.insertNewline(_:)) {
      if NotebookTypedBlocks.keepsReturn(editor.string, caret: editor.selectedRange().location) { return false }
      guard let block = state.blockID else {
        if state.dirty { advanceAfterSave = true; save() }
        return true
      }
      let selection = editor.selectedRange()
      guard selection.length == 0, let range = Range(selection, in: editor.string) else {
        return false
      }
      let value = editor.string
      request(
        "split",
        pageID: state.pageID,
        blockID: block,
        text: String(value[..<range.lowerBound]),
        suffix: String(value[range.upperBound...]))
      return true
    }

    if commandSelector == #selector(NSResponder.insertTab(_:)) {
      if NotebookTypedBlocks.inCode(editor.string, caret: editor.selectedRange().location) {
        editor.insertText("    ", replacementRange: editor.selectedRange())
        return true
      }
      nest(.indent)
      return true
    }
    if commandSelector == #selector(NSResponder.insertBacktab(_:)) {
      nest(.outdent)
      return true
    }
    return false
  }

  /// The text is back as it was, so the one on disk is shown. Undo ends first: a new text ends its history, and an undo
  /// whose history goes away under it never ends.
  private func takeCurrent() {
    guard editor.typing.isUndoing || editor.typing.isRedoing else { resolveDraft(.current); return }
    DispatchQueue.main.async { [weak self] in
      if let self, !self.state.dirty, self.draftConflict != nil { self.takeCurrent() }
    }
  }

  func textDidChange(_ notification: Notification) {
    guard !updating else { return }
    lineChanged()
    remember()
    if !busy, matches == nil, draftConflict == nil,
      status.stringValue != "Notebook view state unavailable"
    {
      status.stringValue = ""
      showSaveState()
    }
    if !state.dirty, draftConflict != nil { takeCurrent() }
    learnReferences()
    applyReferencedHighlightsToEditor()
    tintEditor()
    fitRow()
    refreshControls()
    updateInlineAutocomplete()
    planSave()
  }

  /// Gives the open row the height of its text.
  func fitRow() {
    guard table.selectedRow >= 0, !editor.hasMarkedText() else { return }
    NSAnimationContext.runAnimationGroup { context in
      context.duration = 0
      table.noteHeightOfRows(withIndexesChanged: IndexSet(integer: table.selectedRow))
    }
  }

  func textViewDidChangeSelection(_ notification: Notification) { remember() }

  @objc func append() {
    if !busy { settleStray() }
    guard !state.dirty, !busy, response != nil else { return }
    selectedBlockIDs.removeAll()
    saving.stretch = nil
    state.blockID = nil
    editor.string = ""
    state.original = ""
    state.draft = ""
    state.selectionLocation = 0
    state.selectionLength = 0
    refreshOutline(focus: true)
    remember()
    refreshControls()
  }

  func appendOrCommit() {
    guard !busy, response != nil else { return }
    if draftConflict != nil { compareDraft(); return }
    selectedBlockIDs.removeAll()
    if state.dirty {
      guard onRequest != nil else {
        status.stringValue = "Unsaved block"
        return
      }
      pendingSwitch = .newBlock
      pendingSwitchFocus = true
      sendDraft()
      return
    }
    append()
  }

  @objc func save() {
    guard state.dirty, response != nil else { return }
    if draftConflict != nil { compareDraft(); return }
    readsAfterSave = pendingStep == nil && !advanceAfterSave
    sendDraft()
  }

  @objc func promote() { startQuestion() }

  @objc func discard() {
    if draftConflict != nil { compareDraft(); return }
    if state.dirty { putAside(state.draft) }
    editor.string = state.original
    // A save can still be on its way. Its answer puts another line under this text, whose writers are known now.
    _ = openLine()
    remember()
    if needsLoad { loadIfNeeded() }
    refreshControls()
  }

  func switchToBlock(_ block: NotebookBlock, focus: Bool, caret: NotebookCaretPlacement = .start) {
    guard !busy else { return }
    settleStray()
    if draftConflict != nil {
      compareDraft()
      return
    }
    if state.blockID == block.id && !isMultiSelect {
      refreshOutline(focus: focus)
      placeCaret(caret)
      remember()
      refreshControls()
      return
    }
    if state.dirty {
      guard onRequest != nil else {
        status.stringValue = "Unsaved block"
        return
      }
      selectedBlockIDs.removeAll()
      pendingSwitch = .block(id: block.id, caret: caret)
      pendingSwitchFocus = focus
      sendDraft()
      // A press on another row takes the keyboard from the text. The next keys wait for the block they are meant for.
      if focus { write() }
      return
    }
    activateBlock(block, focus: focus, caret: caret)
  }

  func activateBlock(_ block: NotebookBlock, focus: Bool, caret: NotebookCaretPlacement) {
    dismissAutocomplete()
    selectedBlockIDs.removeAll()
    powerState.selectionAnchorBlockID = block.id
    powerState.selectionFocusBlockID = block.id
    updating = true
    saving.stretch = nil
    state.blockID = block.id
    state.original = block.text
    state.draft = block.text
    editor.string = block.text
    updating = false
    refreshOutline(focus: focus)
    applyReferencedHighlightsToEditor()
    placeCaret(caret)
    remember()
    refreshControls()
  }

  func selectBlocks(_ ids: [String]) {
    guard !busy, matches == nil, response != nil else { return }
    if draftConflict != nil { compareDraft(); return }
    let visibleIDSet = Set(visibleBlocks.map(\.id))
    let valid = ids.filter { visibleIDSet.contains($0) }
    if valid.isEmpty {
      clearMultiSelection(focusPrimary: false)
      return
    }
    if valid.count == 1, let single = visibleBlocks.first(where: { $0.id == valid[0] }) {
      switchToBlock(single, focus: true, caret: .start)
      return
    }
    if state.dirty {
      guard onRequest != nil else {
        status.stringValue = "Unsaved block"
        return
      }
      pendingMultiSelect = valid
      sendDraft()
      return
    }
    applyMultiSelection(valid)
  }

  func applyMultiSelection(_ ids: [String]) {
    let validSet = Set(ids)
    let matchedRows = visibleBlocks.enumerated().compactMap { index, block in
      validSet.contains(block.id) ? index : nil
    }
    guard matchedRows.count > 1 else {
      selectedBlockIDs.removeAll()
      if let first = matchedRows.first, visibleBlocks.indices.contains(first) {
        activateBlock(visibleBlocks[first], focus: true, caret: .start)
      }
      return
    }
    selectedBlockIDs = Set(matchedRows.map { visibleBlocks[$0].id })
    if let firstID = matchedRows.first.map({ visibleBlocks[$0].id }) {
      state.blockID = firstID
      state.original = visibleBlocks[matchedRows[0]].text
      state.draft = state.original
      updating = true
      editor.string = state.original
      updating = false
    }
    editorScroll.removeFromSuperview()
    refreshOutline(focus: false, scroll: false)
    window?.makeFirstResponder(table)
    status.stringValue = "\(selectedBlockIDs.count) selected"
    updateCaption()
    refreshControls()
  }

  func clearMultiSelection(focusPrimary: Bool = true) {
    guard !selectedBlockIDs.isEmpty else { return }
    selectedBlockIDs.removeAll()
    if let blockID = state.blockID, let block = visibleBlocks.first(where: { $0.id == blockID }) {
      activateBlock(block, focus: focusPrimary, caret: .start)
    } else {
      refreshOutline(focus: focusPrimary, scroll: false)
      updateCaption()
      refreshControls()
    }
    if status.stringValue.hasSuffix(" selected") { status.stringValue = "" }
  }

  func topLevelSelectedBlocks() -> [NotebookBlock] {
    let blocks = response?.blocks ?? []
    let parents = Dictionary(uniqueKeysWithValues: blocks.map { ($0.id, $0.parentID) })
    func hasSelectedAncestor(_ id: String) -> Bool {
      var cursor = parents[id] ?? nil
      var seen = Set<String>()
      while let parent = cursor, seen.insert(parent).inserted {
        if selectedBlockIDs.contains(parent) { return true }
        cursor = parents[parent] ?? nil
      }
      return false
    }
    return visibleBlocks.filter { selectedBlockIDs.contains($0.id) && !hasSelectedAncestor($0.id) }
  }

  func bulkIndent() {
    guard !busy, !state.dirty, draftConflict == nil, matches == nil, !selectedBlockIDs.isEmpty else {
      return
    }
    let eligible = topLevelSelectedBlocks().filter { canNest($0, .indent) }
    guard !eligible.isEmpty, let encoded = Self.encodeBlockIDs(eligible.map(\.id)) else { return }
    runBulkOps(
      [NotebookBulkOp(action: "bulk-indent", blockID: nil, text: encoded)],
      keepSelection: true)
  }

  func bulkOutdent() {
    guard !busy, !state.dirty, draftConflict == nil, matches == nil, !selectedBlockIDs.isEmpty else {
      return
    }
    let eligible = topLevelSelectedBlocks().filter { canNest($0, .outdent) }
    guard !eligible.isEmpty, let encoded = Self.encodeBlockIDs(eligible.map(\.id)) else { return }
    runBulkOps(
      [NotebookBulkOp(action: "bulk-outdent", blockID: nil, text: encoded)],
      keepSelection: true)
  }

  func bulkDelete(confirmed: Bool = false) {
    guard !busy, !state.dirty, draftConflict == nil, matches == nil, !selectedBlockIDs.isEmpty else {
      return
    }
    let roots = topLevelSelectedBlocks()
    guard !roots.isEmpty else { return }
    if !confirmed {
      confirmDeleteBlocks(roots.map(\.id))
      return
    }
    guard let encoded = Self.encodeBlockIDs(roots.map(\.id)) else { return }
    runBulkOps(
      [NotebookBulkOp(action: "bulk-delete", blockID: nil, text: encoded)],
      keepSelection: false)
  }

  func runBulkOps(_ ops: [NotebookBulkOp], keepSelection: Bool) {
    guard !ops.isEmpty, !busy else { return }
    pendingBulkOps = ops
    preserveSelectionAfterBulk = keepSelection
    dispatchNextBulkOp()
  }

  func dispatchNextBulkOp() {
    guard !pendingBulkOps.isEmpty, !busy else { return }
    let next = pendingBulkOps.removeFirst()
    if next.action == "paste", state.pageID == nil {
      status.stringValue = "Page unavailable"
      return
    }
    request(
      next.action,
      pageID: state.pageID,
      blockID: next.blockID,
      text: next.text,
      suffix: next.suffix,
      html: next.html,
      origins: next.origins)
  }

  func handleEditorPaste(_ pasteboard: NSPasteboard) -> Bool {
    guard !editor.hasMarkedText(), matches == nil, !isMultiSelect, response != nil else {
      return false
    }
    guard let raw = pasteboard.string(forType: .string),
      !NotebookTypedBlocks.inCode(editor.string, caret: editor.selectedRange().location)
    else { return false }
    let list = NotebookOutlinePaste.list(on: pasteboard)
    guard
      NotebookOutlinePaste.shouldRouteAsOutline(
        raw, editorText: editor.string, selectedRange: editor.selectedRange(), list: list)
    else { return false }
    _ = pasteOutline(raw, list: list, words: NotebookClipboard.read(pasteboard))
    return true
  }

  @discardableResult
  func pasteOutlineFromPasteboard(_ pasteboard: NSPasteboard, forceOutline: Bool) -> Bool {
    guard !editor.hasMarkedText(), matches == nil, response != nil else { return false }
    guard let raw = pasteboard.string(forType: .string) else { return false }
    if !forceOutline
      && !NotebookOutlinePaste.shouldRouteAsOutline(
        raw, editorText: editor.string, selectedRange: editor.selectedRange())
    {
      return false
    }
    return pasteOutline(
      raw, list: NotebookOutlinePaste.list(on: pasteboard), words: NotebookClipboard.read(pasteboard))
  }

  @discardableResult
  func pasteOutline(_ raw: String, list: String? = nil, words: NotebookWords? = nil) -> Bool {
    guard response != nil, matches == nil else { return false }
    if draftConflict != nil {
      status.stringValue = Self.comparing
      compareDraft()
      return true
    }
    guard !busy else {
      status.stringValue = "Working…"
      return true
    }
    guard raw.utf8.count < NotebookOutlinePaste.maxBytes,
      let normalized = NotebookOutlinePaste.normalize(raw),
      normalized.utf8.count < NotebookOutlinePaste.maxBytes
    else {
      status.stringValue = raw.utf8.count >= NotebookOutlinePaste.maxBytes ? "Paste too large" : ""
      return raw.utf8.count >= NotebookOutlinePaste.maxBytes
    }
    var paste = NotebookBulkOp(action: "paste", blockID: nil, text: normalized)
    if let words { paste.origins = NotebookTextOrigins(words.found(in: normalized)) }
    // The words go before their levels when both do not fit in one request.
    if let list, list.utf8.count + raw.utf8.count < NotebookOutlinePaste.maxBytes { paste.html = list }
    if state.dirty {
      if state.blockID == nil
        && editor.string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
      {
        updating = true
        editor.string = ""
        state.draft = ""
        updating = false
      } else {
        guard onRequest != nil else {
          status.stringValue = "Unsaved block"
          return true
        }
        selectedBlockIDs.removeAll()
        pendingBulkOps = [paste]
        preserveSelectionAfterBulk = false
        sendDraft()
        return true
      }
    }
    if let page = state.pageID {
      selectedBlockIDs.removeAll()
      request("paste", pageID: page, text: normalized, html: paste.html, origins: paste.origins)
      return true
    }
    if let title = response?.pageTitle, !title.isEmpty {
      guard onRequest != nil else {
        status.stringValue = "Page unavailable"
        return true
      }
      selectedBlockIDs.removeAll()
      pendingBulkOps = [paste]
      preserveSelectionAfterBulk = false
      request("page-create", text: title)
      return true
    }
    status.stringValue = "Page unavailable"
    return true
  }

  func handleOutlineTableKey(_ event: NSEvent) -> Bool {
    guard matches == nil else { return false }
    // After a click the table has the keyboard until the block is open.
    if hold(.key(event)) { return true }
    if let step = Self.lineStep(event) { return textView(editor, doCommandBy: step) }
    let mods = Self.heldModifiers(event)
    if mods == [.shift], event.keyCode == 126 { return extendMultiSelection(delta: -1) }
    if mods == [.shift], event.keyCode == 125 { return extendMultiSelection(delta: 1) }
    guard isMultiSelect else { return writesOn(event) }
    switch event.keyCode {
    case 8 where mods == [.command]:
      return copySelectedBlocksAsMarkdown()
    case 6 where mods == [.command]:
      restoreRevision(undo: true)
      return true
    case 6 where mods == [.command, .shift]:
      restoreRevision(undo: false)
      return true
    case 48:
      if mods == [.shift] {
        bulkOutdent()
        return true
      }
      if mods.isEmpty {
        bulkIndent()
        return true
      }
    case 51, 117:
      if mods.isEmpty {
        bulkDelete(confirmed: false)
        return true
      }
    case 53:
      clearMultiSelection(focusPrimary: true)
      return true
    default:
      break
    }
    return false
  }

  func visibleSubtreeEnd(for row: Int) -> Int {
    guard visibleBlocks.indices.contains(row) else { return row }
    let depth = blockDepth[visibleBlocks[row].id] ?? 0
    var end = row + 1
    while end < visibleBlocks.count && (blockDepth[visibleBlocks[end].id] ?? 0) > depth {
      end += 1
    }
    return end
  }

  func planMove(blockID: String, toRow rawRow: Int) -> [NotebookBulkOp]? {
    guard let sourceRow = visibleBlocks.firstIndex(where: { $0.id == blockID }) else { return nil }
    let sourceBlock = visibleBlocks[sourceRow]
    let sourceParent = sourceBlock.parentID
    let sourceEnd = visibleSubtreeEnd(for: sourceRow)
    let row = min(rawRow, visibleBlocks.count)

    // Reject dropping inside own subtree or immediately adjacent (no-op).
    if row >= sourceRow && row <= sourceEnd { return nil }

    // If nested under a visible parent, confine drop row to that parent's child range.
    if let parentID = sourceParent,
      let parentRow = visibleBlocks.firstIndex(where: { $0.id == parentID })
    {
      let parentEnd = visibleSubtreeEnd(for: parentRow)
      if row < parentRow + 1 || row > parentEnd { return nil }
    }

    let siblings = visibleBlocks.enumerated().filter { $0.element.parentID == sourceParent }
    guard siblings.count > 1,
      let sourceSibIndex = siblings.firstIndex(where: { $0.element.id == blockID })
    else { return nil }

    let lastSibEnd = visibleSubtreeEnd(for: siblings[siblings.count - 1].offset)
    var slot: Int?
    for (idx, entry) in siblings.enumerated() {
      if row == entry.offset {
        slot = idx
        break
      }
    }
    if slot == nil && row == lastSibEnd {
      slot = siblings.count
    }
    guard let targetSlot = slot else { return nil }
    if targetSlot == sourceSibIndex || targetSlot == sourceSibIndex + 1 { return nil }

    if targetSlot == 0 {
      return [
        NotebookBulkOp(
          action: "move-block",
          blockID: blockID,
          text: siblings[0].element.id,
          suffix: "before")
      ]
    }

    let afterID = siblings[targetSlot - 1].element.id
    guard afterID != blockID else { return nil }
    return [
      NotebookBulkOp(action: "move-block", blockID: blockID, text: afterID, suffix: "after")
    ]
  }

  @discardableResult
  func reorderBlock(blockID: String, toRow rawRow: Int) -> Bool {
    guard !busy, draftConflict == nil, matches == nil else { return false }
    guard let ops = planMove(blockID: blockID, toRow: rawRow), !ops.isEmpty else { return false }
    selectedBlockIDs.removeAll()
    pendingBulkFocusBlockID = blockID
    if state.dirty {
      guard onRequest != nil else { return false }
      pendingBulkOps = ops
      preserveSelectionAfterBulk = false
      sendDraft()
      return true
    }
    runBulkOps(ops, keepSelection: false)
    return true
  }
}

@MainActor
extension NotebookWorkspace {
  /// One line is open, so it can be asked about or made a question. A save or a reading in between does not change that.
  var offersLine: Bool {
    response != nil && (state.blockID != nil || state.dirty || !state.draft.isEmpty) && !isMultiSelect && matches == nil && titling == nil
  }
}

@MainActor
extension NotebookBlockTextView {
  override func copy(_ sender: Any?) {
    if let workspace = delegate as? NotebookWorkspace, workspace.copySelectedTextRegion() {
      return
    }
    super.copy(sender)
  }
}

@MainActor
extension NotebookWorkspace {
  static let referenceInChatTitle = "Reference in chat"

  func selectedTextRegion() -> NotebookTextRegion? {
    guard response != nil, matches == nil, titling == nil, !isMultiSelect,
      let pageID = state.pageID, !pageID.isEmpty,
      let blockID = state.blockID, !blockID.isEmpty
    else { return nil }
    let range = editor.selectedRange()
    let full = editor.string as NSString
    guard range.length > 0, range.location >= 0, range.location + range.length <= full.length else {
      return nil
    }
    let selected = full.substring(with: range)
    guard !selected.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
    let pageTitle = response?.pageTitle.map { NotebookDay.shown($0, .long) } ?? heading.stringValue
    return NotebookTextRegion(
      pageID: pageID,
      pageTitle: pageTitle,
      blockID: blockID,
      location: range.location,
      length: range.length,
      text: selected
    )
  }

  @discardableResult
  func copySelectedTextRegion() -> Bool {
    guard let region = selectedTextRegion() else { return false }
    let full = editor.string as NSString
    let range = editor.selectedRange()
    guard range.location >= 0, range.location + range.length <= full.length else { return false }
    let plain = full.substring(with: range)
    return NotebookTextRegionPasteboard.write(region, plainText: plain, to: editor.pasteboardProvider())
  }

  func editorContextMenu(over menu: NSMenu) -> NSMenu {
    let resolved = chatMenu(over: menu)
    guard (host ?? self).onQuoteTextRegion != nil, selectedTextRegion() != nil else {
      return resolved
    }
    let item = NSMenuItem(
      title: Self.referenceInChatTitle,
      action: #selector(referenceSelectedTextRegion),
      keyEquivalent: ""
    )
    item.target = self
    resolved.insertItem(item, at: 0)
    return resolved
  }

  @objc func referenceSelectedTextRegion() {
    guard let region = selectedTextRegion() else { return }
    (host ?? self).onQuoteTextRegion?(region)
  }

  func referencedRegions(forBlockID blockID: String) -> [NotebookTextRegion] {
    guard let pageID = state.pageID, !pageID.isEmpty else { return [] }
    return (host ?? self).referencedTextRegions.filter {
      $0.pageID == pageID && $0.blockID == blockID
    }
  }

  func setReferencedTextRegions(_ regions: [NotebookTextRegion]) {
    let root = host ?? self
    root.referencedTextRegions = regions
    for page in root.family {
      page.applyReferencedHighlightsToEditor()
      page.applyReferencedHighlightsToVisibleRows()
    }
  }

  func applyReferencedHighlightsToEditor() {
    guard let storage = editor.textStorage else { return }
    let total = storage.length
    let matching = state.blockID.map { referencedRegions(forBlockID: $0) } ?? []
    guard !matching.isEmpty || hasAppliedEditorRegionHighlights else { return }
    let fullRange = NSRange(location: 0, length: total)
    storage.beginEditing()
    if total > 0 {
      storage.removeAttribute(.backgroundColor, range: fullRange)
      storage.removeAttribute(.underlineStyle, range: fullRange)
      storage.removeAttribute(.underlineColor, range: fullRange)
      if !matching.isEmpty {
        let attrs = NotebookTextRegionHighlight.attributes
        for region in matching {
          guard let range = NotebookTextRegionHighlight.clampedRange(
            location: region.location,
            length: region.length,
            totalLength: total
          ) else { continue }
          storage.addAttributes(attrs, range: range)
        }
      }
    }
    storage.endEditing()
    hasAppliedEditorRegionHighlights = !matching.isEmpty && total > 0
    editor.typingAttributes = [
      .font: editor.font ?? Self.font(false),
      .foregroundColor: Self.text,
    ]
    editor.needsDisplay = true
  }

  func applyReferencedHighlightsToVisibleRows() {
    guard matches == nil else { return }
    table.enumerateAvailableRowViews { [weak self] rowView, _ in
      guard let self,
        let cell = rowView.view(atColumn: 0) as? NotebookCanvasRow,
        let blockID = cell.configuredBlockID
      else { return }
      cell.applyReferencedTextRegions(self.referencedRegions(forBlockID: blockID))
    }
  }

  func syncReferencedHighlightsAfterResponse() {
    DispatchQueue.main.async { [weak self] in
      guard let self else { return }
      self.applyReferencedHighlightsToEditor()
      self.applyReferencedHighlightsToVisibleRows()
      if let pending = self.pendingRevealTextRegion, pending.pageID == self.state.pageID {
        self.pendingRevealTextRegion = nil
        self.revealTextRegionOnCurrentPage(pending)
      }
    }
  }

  func revealTextRegion(_ region: NotebookTextRegion) {
    if let host {
      host.revealTextRegion(region)
      return
    }
    if mode == .agents {
      setMode(.split)
    }
    if state.pageID == region.pageID {
      pendingRevealTextRegion = nil
      revealTextRegionOnCurrentPage(region)
      return
    }
    if let pane = besideView.pane(of: region.pageID) {
      pendingRevealTextRegion = nil
      besideView.reveal(region.pageID)
      pane.page.revealTextRegionOnCurrentPage(region)
      return
    }
    pendingRevealTextRegion = region
    navigate(pageID: region.pageID, blockID: region.blockID)
  }

  func revealTextRegionOnCurrentPage(_ region: NotebookTextRegion) {
    guard state.pageID == region.pageID, let blocks = response?.blocks else { return }
    if matches != nil { clearResults() }
    guard let targetBlock = blocks.first(where: { $0.id == region.blockID }) else { return }
    var needsReload = false
    if zoomID != nil, !visibleBlocks.contains(where: { $0.id == region.blockID }) {
      zoomID = nil
      needsReload = true
    }
    let parents = Dictionary(uniqueKeysWithValues: blocks.map { ($0.id, $0.parentID) })
    var cursor = parents[region.blockID] ?? nil
    while let ancestor = cursor {
      if revealed.insert(ancestor).inserted { needsReload = true }
      cursor = parents[ancestor] ?? nil
    }
    if needsReload {
      refreshOutline(focus: false, scroll: false)
    }
    guard let row = visibleBlocks.firstIndex(where: { $0.id == region.blockID }) else { return }
    table.scrollRowToVisible(row)
    if state.blockID == targetBlock.id || !state.dirty {
      switchToBlock(targetBlock, focus: true, caret: .start)
      applyReferencedHighlightsToEditor()
      let total = (editor.string as NSString).length
      if let clamped = NotebookTextRegionHighlight.clampedRange(
        location: region.location,
        length: region.length,
        totalLength: total
      ) {
        editor.setSelectedRange(clamped)
        editor.scrollRangeToVisible(clamped)
        if editor.window != nil {
          editor.showFindIndicator(for: clamped)
        }
      }
      return
    }
    if let cell = table.view(atColumn: 0, row: row, makeIfNecessary: false) as? NotebookCanvasRow {
      cell.applyReferencedTextRegions(referencedRegions(forBlockID: targetBlock.id))
      cell.pulseReferencedHighlight()
    }
  }
}
