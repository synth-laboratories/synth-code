// §13 P0-A. Multi-block Shift selection, Markdown copy, cross-parent drag drop, and inline autocomplete.
import AppKit

struct NotebookInlineAutocompleteTrigger: Equatable {
  let kind: String
  let start: Int
  let caret: Int
  let query: String
  let openToken: String
  let closeToken: String
}

enum NotebookInlineAutocomplete {
  static func detect(in text: String, caret: Int) -> NotebookInlineAutocompleteTrigger? {
    let ns = text as NSString
    guard caret >= 1, caret <= ns.length else { return nil }
    let before = ns.substring(to: caret)
    let specs: [(kind: String, open: String, close: String)] = [
      ("page", "[[", "]]"),
      ("block", "((", "))"),
    ]
    var best: NotebookInlineAutocompleteTrigger?
    for spec in specs {
      guard let marker = before.range(of: spec.open, options: .backwards) else { continue }
      let query = String(before[marker.upperBound...])
      if query.contains("\n") || query.contains(spec.close) || query.contains(spec.open) {
        continue
      }
      let start = (before[..<marker.lowerBound] as NSString).length
      if let prior = best, start <= prior.start { continue }
      best = NotebookInlineAutocompleteTrigger(
        kind: spec.kind,
        start: start,
        caret: caret,
        query: query,
        openToken: spec.open,
        closeToken: spec.close)
    }
    return best ?? tag(in: before) ?? mention(in: before)
  }

  static let tagSign = "#"
  private static let tagged = try! NSRegularExpression(pattern: #"(?<![^\s("',;*])#(?!\d+$)(\w[\w/.-]*)$"#)
  private static let bareName = try! NSRegularExpression(pattern: #"^(?!\d+$)\w+(?:[/.-]\w+)*$"#)

  /// `#` and the start of a name offers pages, as `[[` does. Not in code, and not in an address.
  private static func tag(in before: String) -> NotebookInlineAutocompleteTrigger? {
    let whole = NSRange(location: 0, length: (before as NSString).length)
    guard let found = tagged.firstMatch(in: before, range: whole) else { return nil }
    let word = before.split(whereSeparator: \.isWhitespace).last ?? ""
    guard !word.contains("://"), !word.contains("]("), !NotebookTypedBlocks.endsInCode(before) else { return nil }
    let name = found.range(at: 1)
    return NotebookInlineAutocompleteTrigger(
      kind: "page", start: name.location, caret: whole.length, query: (before as NSString).substring(with: name),
      openToken: tagSign, closeToken: "")
  }

  /// TITLE can follow `#` without brackets.
  static func isBare(_ title: String) -> Bool {
    bareName.firstMatch(in: title, range: NSRange(location: 0, length: (title as NSString).length)) != nil
  }

  /// Return takes MATCH for a tag only when it goes on with what was typed. A whole or a new name is kept as it is.
  static func completes(_ trigger: NotebookInlineAutocompleteTrigger, with match: NotebookMatch) -> Bool {
    let (title, typed) = (match.title.lowercased(), trigger.query.lowercased())
    return trigger.openToken != tagSign || title != typed && title.hasPrefix(typed)
  }

  /// `@` at the start of a word offers pages and blocks. An address has its `@` inside the word.
  private static func mention(in before: String) -> NotebookInlineAutocompleteTrigger? {
    guard let marker = before.range(of: "@", options: .backwards) else { return nil }
    let query = String(before[marker.upperBound...])
    guard before[..<marker.lowerBound].last?.isWhitespace ?? true, !query.contains("\n"),
      query.last?.isWhitespace != true
    else { return nil }
    return NotebookInlineAutocompleteTrigger(
      kind: "reference", start: (before[..<marker.lowerBound] as NSString).length,
      caret: (before as NSString).length, query: query, openToken: "@", closeToken: "")
  }

  static func replacementRange(in text: String, for trigger: NotebookInlineAutocompleteTrigger) -> NSRange {
    let ns = text as NSString
    var end = min(ns.length, trigger.caret)
    let closeLen = (trigger.closeToken as NSString).length
    if end + closeLen <= ns.length,
      ns.substring(with: NSRange(location: end, length: closeLen)) == trigger.closeToken
    {
      end += closeLen
    }
    let start = min(end, max(0, trigger.start))
    return NSRange(location: start, length: end - start)
  }
}

/// One row of the list after `[[`, `#`, `((` or `@`.
enum NotebookOffer: Equatable {
  case match(NotebookMatch)
  /// The page of this name, which is not there yet.
  case newPage(String)

  var title: String {
    switch self {
    case .match(let match):
      return match.excerpt != match.title && !match.excerpt.isEmpty
        ? match.title + " · " + String(match.excerpt.prefix(64)) : match.title
    case .newPage(let name): return "New page “" + name + "”"
    }
  }
}

@MainActor
final class NotebookAutocompletePopoverController: NSViewController {
  private let scroll = NSScrollView()
  private let stack = NSView()
  private var buttons: [NSButton] = []
  private static let shown = 10
  private(set) var offers: [NotebookOffer] = []
  private(set) var selectedIndex = 0
  var onSelect: ((NotebookOffer) -> Void)?

  var selected: NotebookOffer? { offers.indices.contains(selectedIndex) ? offers[selectedIndex] : nil }
  var selectedMatch: NotebookMatch? { if case .match(let match) = selected { match } else { nil } }
  var matches: [NotebookMatch] { offers.compactMap { if case .match(let match) = $0 { match } else { nil } } }

  override func loadView() {
    let container = NSView(frame: NSRect(x: 0, y: 0, width: 320, height: 180))
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.documentView = stack
    scroll.frame = container.bounds
    scroll.autoresizingMask = [.width, .height]
    container.addSubview(scroll)
    container.setAccessibilityLabel("Reference autocomplete")
    view = container
  }

  func update(matches next: [NotebookMatch], newPage: String? = nil) {
    offers = next.prefix(Self.shown).map { .match($0) } + (newPage.map { [.newPage($0)] } ?? [])
    selectedIndex = 0
    rebuild()
  }

  func moveSelection(delta: Int) {
    guard !offers.isEmpty else { return }
    selectedIndex = (selectedIndex + delta + offers.count) % offers.count
    rebuild()
  }

  private func rebuild() {
    _ = view
    buttons.removeAll(keepingCapacity: true)
    stack.subviews.forEach { $0.removeFromSuperview() }
    let rowHeight: CGFloat = 34
    let width: CGFloat = 312
    let totalHeight = max(rowHeight, CGFloat(offers.count) * rowHeight + 8)
    stack.frame = NSRect(x: 0, y: 0, width: width, height: totalHeight)
    for (idx, item) in offers.enumerated() {
      let y = totalHeight - CGFloat(idx + 1) * rowHeight - 4
      let isCurrent = idx == selectedIndex
      if isCurrent {
        let bg = NSView(frame: NSRect(x: 4, y: y + 1, width: width - 8, height: rowHeight - 2))
        bg.wantsLayer = true
        bg.layer?.cornerRadius = 6
        bg.layer?.backgroundColor = NotebookWorkspace.ink.withAlphaComponent(0.14).cgColor
        stack.addSubview(bg)
      }
      let btn = NSButton(title: item.title, target: self, action: #selector(pick(_:)))
      btn.isBordered = false
      btn.alignment = .left
      btn.lineBreakMode = .byTruncatingTail
      btn.font = .systemFont(ofSize: 12, weight: isCurrent ? .semibold : .regular)
      btn.contentTintColor = isCurrent ? NotebookWorkspace.ink : .labelColor
      btn.frame = NSRect(x: 10, y: y + 2, width: width - 20, height: rowHeight - 4)
      btn.tag = idx
      btn.setAccessibilityLabel(item.title)
      stack.addSubview(btn)
      buttons.append(btn)
    }
    let popoverHeight = min(220, max(44, totalHeight))
    preferredContentSize = NSSize(width: 320, height: popoverHeight)
    if buttons.indices.contains(selectedIndex) {
      buttons[selectedIndex].scrollToVisible(buttons[selectedIndex].frame)
    }
  }

  @objc private func pick(_ sender: NSButton) {
    guard offers.indices.contains(sender.tag) else { return }
    onSelect?(offers[sender.tag])
  }
}

@MainActor
struct NotebookPowerState {
  /// The table had the keyboard when it was turned off for a request.
  var tableHeld = false
  var selectionAnchorBlockID: String?
  var selectionFocusBlockID: String?
  var autocompleteTrigger: NotebookInlineAutocompleteTrigger?
  var autocompleteGeneration = UUID()
  var autocompletePopover: NSPopover?
  var autocompleteController: NotebookAutocompletePopoverController?
  var pendingModeViewportRestore = false
  var layoutProfileKey = "default"
  var layoutThread = "default"
  var rememberThreads = true
  var layoutPrefs = NotebookLayoutPreferences()
}

@MainActor
extension NotebookWorkspace {
  static func encodeBlockIDs(_ ids: [String]) -> String? {
    guard !ids.isEmpty, let data = try? JSONEncoder().encode(ids) else { return nil }
    return String(data: data, encoding: .utf8)
  }

  func dismissAutocomplete() {
    powerState.autocompleteTrigger = nil
    powerState.autocompleteGeneration = UUID()
    if let popover = powerState.autocompletePopover {
      powerState.autocompletePopover = nil
      popover.performClose(nil)
    }
    powerState.autocompleteController = nil
  }

  func updateInlineAutocomplete() {
    guard !updating, !editor.hasMarkedText(), matches == nil, !isMultiSelect,
      draftConflict == nil, response != nil, let project, let onRequest
    else {
      dismissAutocomplete()
      return
    }
    let range = editor.selectedRange()
    guard range.length == 0, !NotebookTypedBlocks.inCode(editor.string, caret: range.location),
      let trigger = NotebookInlineAutocomplete.detect(in: editor.string, caret: range.location)
    else {
      dismissAutocomplete()
      return
    }
    powerState.autocompleteTrigger = trigger
    let token = UUID()
    powerState.autocompleteGeneration = token
    let currentGen = generation
    let payload = NotebookRequest(
      action: "complete",
      project: project,
      projectID: state.projectID,
      revision: state.revision,
      pageID: state.pageID,
      blockID: state.blockID,
      text: trigger.query,
      suffix: trigger.kind)
    onRequest(payload) { [weak self] result in
      DispatchQueue.main.async {
        guard let self, self.generation == currentGen,
          self.powerState.autocompleteGeneration == token,
          self.powerState.autocompleteTrigger == trigger
        else { return }
        let newPage = trigger.closeToken == "]]" ? (try? result.get())?.newPage : nil
        guard case .success(let value) = result, let candidates = value.matches, !candidates.isEmpty || newPage != nil else {
          self.dismissAutocomplete()
          return
        }
        self.presentAutocomplete(candidates, newPage: newPage, trigger: trigger)
      }
    }
  }

  private func presentAutocomplete(
    _ candidates: [NotebookMatch], newPage: String?, trigger: NotebookInlineAutocompleteTrigger
  ) {
    let controller =
      powerState.autocompleteController ?? NotebookAutocompletePopoverController()
    controller.onSelect = { [weak self] offer in self?.accept(offer) }
    controller.update(matches: candidates, newPage: newPage)
    powerState.autocompleteController = controller
    guard let hostWindow = window, hostWindow.isVisible else { return }
    let popover: NSPopover
    if let existing = powerState.autocompletePopover, existing.isShown {
      popover = existing
      popover.contentSize = controller.preferredContentSize
    } else {
      popover = NSPopover()
      popover.behavior = .semitransient
      popover.animates = false
      popover.contentViewController = controller
      popover.contentSize = controller.preferredContentSize
      powerState.autocompletePopover = popover
      let charRange = NSRange(location: trigger.start, length: max(1, trigger.caret - trigger.start))
      let screenRect = editor.firstRect(forCharacterRange: charRange, actualRange: nil)
      let localRect = editor.convert(hostWindow.convertFromScreen(screenRect), from: nil)
      let anchor = localRect.isEmpty ? NSRect(x: 8, y: 8, width: 12, height: 18) : localRect
      popover.show(relativeTo: anchor, of: editor, preferredEdge: .maxY)
      hostWindow.makeFirstResponder(editor)
    }
  }

  func handleAutocompleteCommand(_ selector: Selector) -> Bool {
    guard let controller = powerState.autocompleteController, !controller.offers.isEmpty else {
      return false
    }
    if selector == #selector(NSResponder.moveDown(_:)) {
      controller.moveSelection(delta: 1)
      return true
    }
    if selector == #selector(NSResponder.moveUp(_:)) {
      controller.moveSelection(delta: -1)
      return true
    }
    if selector == #selector(NSResponder.insertNewline(_:))
      || selector == #selector(NSResponder.insertTab(_:))
    {
      if let match = controller.selectedMatch, let trigger = powerState.autocompleteTrigger,
        controller.selectedIndex == 0, !NotebookInlineAutocomplete.completes(trigger, with: match)
      {
        dismissAutocomplete()
        return false
      }
      if let offer = controller.selected { accept(offer) }
      return true
    }
    if selector == #selector(NSResponder.cancelOperation(_:)) {
      dismissAutocomplete()
      return true
    }
    return false
  }

  func accept(_ offer: NotebookOffer) {
    guard !editor.hasMarkedText() else { return }
    switch offer {
    case .match(let match): acceptInlineAutocomplete(match)
    case .newPage(let name): linkNewPage(name)
    }
  }

  func acceptInlineAutocomplete(_ match: NotebookMatch) {
    guard let trigger = powerState.autocompleteTrigger else { return }
    let replacement = NotebookInlineAutocomplete.replacementRange(in: editor.string, for: trigger)
    let token: String
    if let blockID = match.blockID {
      token = "((" + blockID + "))"
      editor.learn([blockID: NotebookReferenceTokens.reading(match.excerpt)])
    } else {
      let titleCount = (response?.pages ?? []).filter {
        $0.title.caseInsensitiveCompare(match.title) == .orderedSame
      }.count
      token =
        titleCount <= 1 && trigger.openToken == NotebookInlineAutocomplete.tagSign
          && NotebookInlineAutocomplete.isBare(match.title)
        ? match.title : NotebookReferenceTokens.link(match.title, match.pageID, shared: titleCount > 1)
    }
    dismissAutocomplete()
    let text = editor.string as NSString
    let embeds = text.substring(to: replacement.location).hasSuffix("{{embed: ")
      && !text.substring(from: NSMaxRange(replacement)).hasPrefix("}}")
    editor.insertText(token + (embeds ? "}}" : ""), replacementRange: replacement)
  }

  func extendMultiSelection(delta: Int) -> Bool {
    guard !busy, matches == nil, response != nil, !visibleBlocks.isEmpty else { return false }
    let anchorID = powerState.selectionAnchorBlockID ?? state.blockID ?? visibleBlocks[0].id
    let currentFocusID = powerState.selectionFocusBlockID ?? state.blockID ?? anchorID
    guard
      let anchorRow = visibleBlocks.firstIndex(where: { $0.id == anchorID }),
      let focusRow = visibleBlocks.firstIndex(where: { $0.id == currentFocusID })
    else { return false }
    let nextRow = max(0, min(visibleBlocks.count - 1, focusRow + (delta < 0 ? -1 : 1)))
    powerState.selectionAnchorBlockID = anchorID
    powerState.selectionFocusBlockID = visibleBlocks[nextRow].id
    let lo = min(anchorRow, nextRow)
    let hi = max(anchorRow, nextRow)
    let ids = visibleBlocks[lo...hi].map(\.id)
    dismissAutocomplete()
    selectBlocks(ids)
    return true
  }

  func formatSelectedBlocksMarkdown() -> NotebookWords {
    markdown(of: isMultiSelect ? selectedBlockIDs : state.blockID.map { [$0] } ?? [])
  }

  /// The blocks of TARGETSET with what is below them, as a list.
  func markdown(of targetSet: Set<String>) -> NotebookWords {
    let allBlocks = response?.blocks ?? []
    guard !targetSet.isEmpty else { return NotebookWords(typed: "") }
    let parents = Dictionary(uniqueKeysWithValues: allBlocks.map { ($0.id, $0.parentID) })
    func hasSelectedAncestor(_ id: String) -> Bool {
      var cursor = parents[id] ?? nil
      var seen = Set<String>()
      while let parent = cursor, seen.insert(parent).inserted {
        if targetSet.contains(parent) { return true }
        cursor = parents[parent] ?? nil
      }
      return false
    }
    let rootIDs = Set(allBlocks.filter { targetSet.contains($0.id) && !hasSelectedAncestor($0.id) }.map(\.id))
    var included: [NotebookBlock] = []
    var seen = Set<String>()
    var idx = 0
    while idx < allBlocks.count {
      let block = allBlocks[idx]
      if rootIDs.contains(block.id), seen.insert(block.id).inserted {
        let baseDepth = blockDepth[block.id] ?? 0
        included.append(block)
        var childIdx = idx + 1
        while childIdx < allBlocks.count, (blockDepth[allBlocks[childIdx].id] ?? 0) > baseDepth {
          if seen.insert(allBlocks[childIdx].id).inserted {
            included.append(allBlocks[childIdx])
          }
          childIdx += 1
        }
        idx = childIdx
      } else {
        idx += 1
      }
    }
    return markdownList(included)
  }

  func markdownList(_ included: [NotebookBlock]) -> NotebookWords {
    guard !included.isEmpty else { return NotebookWords(typed: "") }
    let minDepth = included.map { blockDepth[$0.id] ?? 0 }.min() ?? 0
    var whole = NotebookWords(typed: "")
    for block in included {
      let rel = max(0, (blockDepth[block.id] ?? 0) - minDepth)
      let line = words(of: block)
      var at = 0
      for (number, part) in block.text.components(separatedBy: "\n").enumerated() {
        let lead = String(repeating: "  ", count: rel) + (number == 0 ? "- " : "  ")
        whole.append(NotebookWords(typed: (whole.text.isEmpty ? "" : "\n") + lead))
        whole.append(line.part(NSRange(location: at, length: part.utf16.count)))
        at += part.utf16.count + 1
      }
    }
    return whole
  }

  @discardableResult
  func copySelectedBlocksAsMarkdown() -> Bool {
    let markdown = formatSelectedBlocksMarkdown()
    guard !markdown.text.isEmpty else { return false }
    NotebookClipboard.write(markdown, to: editor.pasteboardProvider())
    status.stringValue = "Copied"
    return true
  }

  func planDropMove(
    blockID: String,
    targetRow rawRow: Int,
    dropOperation: NSTableView.DropOperation
  ) -> NotebookBulkOp? {
    guard let sourceRow = visibleBlocks.firstIndex(where: { $0.id == blockID }) else { return nil }
    let sourceEnd = visibleSubtreeEnd(for: sourceRow)
    if dropOperation == .on {
      guard visibleBlocks.indices.contains(rawRow) else { return nil }
      if rawRow >= sourceRow && rawRow < sourceEnd { return nil }
      let target = visibleBlocks[rawRow]
      if visibleBlocks[sourceRow].parentID == target.id && rawRow + 1 == sourceRow { return nil }
      return NotebookBulkOp(
        action: "move-block", blockID: blockID, text: target.id, suffix: "child")
    }
    let row = min(max(0, rawRow), visibleBlocks.count)
    if row >= sourceRow && row <= sourceEnd { return nil }
    if row < visibleBlocks.count {
      let target = visibleBlocks[row]
      return NotebookBulkOp(
        action: "move-block", blockID: blockID, text: target.id, suffix: "before")
    }
    guard let lastRoot = visibleBlocks.last(where: { $0.parentID == nil }), lastRoot.id != blockID
    else { return nil }
    return NotebookBulkOp(
      action: "move-block", blockID: blockID, text: lastRoot.id, suffix: "after")
  }

  /// The blocks of a drag. A line of a selection stands for the whole selection, any other line for itself.
  func draggedBlocks(_ pasteboard: NSPasteboard) -> [String] {
    guard let id = pasteboard.string(forType: Self.blockDragType) else { return [] }
    return isMultiSelect && selectedBlockIDs.contains(id) ? topLevelSelectedBlocks().map(\.id) : [id]
  }

  /// One change that moves all of BLOCKIDS, or nil where they cannot go or already are.
  func planDrop(_ blockIDs: [String], targetRow rawRow: Int, dropOperation: NSTableView.DropOperation) -> NotebookBulkOp? {
    if blockIDs.count == 1 { return planDropMove(blockID: blockIDs[0], targetRow: rawRow, dropOperation: dropOperation) }
    let taken = blockIDs.compactMap { id in
      visibleBlocks.firstIndex { $0.id == id }.map { $0..<visibleSubtreeEnd(for: $0) }
    }
    guard let first = taken.first, let last = taken.last, taken.count == blockIDs.count,
      let encoded = Self.encodeBlockIDs(blockIDs)
    else { return nil }
    let parents = Set(taken.map { visibleBlocks[$0.lowerBound].parentID })
    let together = parents.count == 1 && zip(taken, taken.dropFirst()).allSatisfy { $0.upperBound == $1.lowerBound }
    func move(_ target: NotebookBlock, _ place: String) -> NotebookBulkOp {
      NotebookBulkOp(action: "bulk-move", blockID: target.id, text: encoded, suffix: place)
    }
    if dropOperation == .on {
      guard visibleBlocks.indices.contains(rawRow), !taken.contains(where: { $0.contains(rawRow) }) else { return nil }
      let target = visibleBlocks[rawRow]
      return together && parents == [target.id] && first.lowerBound == rawRow + 1 ? nil : move(target, "child")
    }
    let row = min(max(0, rawRow), visibleBlocks.count)
    if taken.contains(where: { row > $0.lowerBound && row < $0.upperBound }) { return nil }
    if together, row >= first.lowerBound, row <= last.upperBound { return nil }
    if visibleBlocks.indices.contains(row) { return move(visibleBlocks[row], "before") }
    return visibleBlocks.last { $0.parentID == nil }.map { move($0, "after") }
  }

  /// Drops the blocks of a drag. A selection moves as one change and stays selected.
  func dropBlocks(_ blockIDs: [String], toRow row: Int, dropOperation: NSTableView.DropOperation) -> Bool {
    if blockIDs.count == 1 { return reorderBlockDrop(blockID: blockIDs[0], toRow: row, dropOperation: dropOperation) }
    guard !busy, !state.dirty, draftConflict == nil, matches == nil,
      let op = planDrop(blockIDs, targetRow: row, dropOperation: dropOperation)
    else { return false }
    runBulkOps([op], keepSelection: true)
    return true
  }

  @discardableResult
  func reorderBlockDrop(
    blockID: String,
    toRow rawRow: Int,
    dropOperation: NSTableView.DropOperation
  ) -> Bool {
    guard !busy, draftConflict == nil, matches == nil else { return false }
    guard let op = planDropMove(blockID: blockID, targetRow: rawRow, dropOperation: dropOperation)
    else { return false }
    selectedBlockIDs.removeAll()
    pendingBulkFocusBlockID = blockID
    if state.dirty {
      guard onRequest != nil else { return false }
      pendingBulkOps = [op]
      preserveSelectionAfterBulk = false
      sendDraft()
      return true
    }
    runBulkOps([op], keepSelection: false)
    return true
  }
}
