// SUB-868 / SUB-1145. The notebook outline uses stable IDs across row reuse, multi-select, and drag reorder.
import AppKit

struct NotebookTask: Decodable, Equatable {
  let blockID: String
  let threadID: String
  let turnID: String
  let title: String
  let state: String
  let analyst: String
  let instruction: String
  let answer: String?
  let pending: Int
  var badge: String? = nil
  var proposalID: String? = nil
  var referenceCount: Int? = nil
  var threadCount: Int? = nil
  var turnCount: Int? = nil
  /// When the agent began the answer that runs, in seconds since 1970.
  var startedAt: Double? = nil

  /// The state, and how long it has been that while an agent works.
  func standing(at now: Date) -> String {
    guard status == .running, let startedAt else { return status.rawValue }
    let seconds = max(0, Int(now.timeIntervalSince1970 - startedAt))
    let time = seconds < 60 ? "\(seconds)s"
      : seconds < 3600 ? "\(seconds / 60)m \(seconds % 60)s" : "\(seconds / 3600)h \(seconds / 60 % 60)m"
    return status.rawValue + " · " + time
  }

  /// Fork from the answered turn, or from the saved block while a turn has no answer.
  func forkParameters(blocks: [NotebookBlock]?, revision: String?) -> [String: Any]? {
    var params: [String: Any] = [
      "thread_id": threadID, "title": String(("Branch · " + title).prefix(220)), "analyst": analyst,
    ]
    if !turnID.isEmpty && answer != nil {
      params["turn_id"] = turnID
    } else if let block = blocks?.first(where: { $0.id == blockID }), let revision {
      params["selection"] = [
        "kind": "block", "target_id": block.id, "revision": revision, "excerpt": block.text,
      ]
    } else { return nil }
    return params
  }

  var status: NotebookTaskStatus {
    if let badge, let status = NotebookTaskStatus(rawValue: badge) { return status }
    if pending > 0 || proposalID != nil { return .needsReview }
    if ["Working", "Waiting"].contains(state) { return .running }
    return NotebookTaskStatus(rawValue: state) ?? .done
  }
}

/// The words of `InlineStatus` in notebook_inline_threads.py.
enum NotebookTaskStatus: String {
  case running = "Running"
  case paused = "Paused"
  case needsReview = "Needs review"
  case failed = "Failed"
  case cancelled = "Cancelled"
  case done = "Done"

  @MainActor var tint: NSColor {
    switch self {
    case .running, .done: return NotebookWorkspace.ink
    case .needsReview, .paused: return NotebookWorkspace.warn
    case .failed: return NotebookWorkspace.bad
    case .cancelled: return NotebookWorkspace.quiet
    }
  }
}

@MainActor
extension NotebookWorkspace {
  /// The notebook builds without the rest of the app, so it holds the app's text colors itself.
  nonisolated static let text = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 241/255, green: 244/255, blue: 246/255, alpha: 1)
      : NSColor(srgbRed: 32/255, green: 36/255, blue: 34/255, alpha: 1)
  }
  nonisolated static let quiet = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 178/255, green: 190/255, blue: 198/255, alpha: 1)
      : NSColor(srgbRed: 98/255, green: 108/255, blue: 105/255, alpha: 1)
  }
  nonisolated static let warn = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 0.941, green: 0.729, blue: 0.471, alpha: 1)
      : NSColor(srgbRed: 0.573, green: 0.337, blue: 0.067, alpha: 1)
  }
  nonisolated static let bad = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 1, green: 0.584, blue: 0.541, alpha: 1)
      : NSColor(srgbRed: 0.675, green: 0.224, blue: 0.184, alpha: 1)
  }
  /// The ground of a button that is on.
  nonisolated static let chosenGround = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 39/255, green: 63/255, blue: 59/255, alpha: 1)
      : NSColor(srgbRed: 228/255, green: 242/255, blue: 235/255, alpha: 1)
  }
  /// Text on a ground of `ink`.
  nonisolated static let onInk = NSColor(name: nil) { appearance in
    appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      ? NSColor(srgbRed: 0.059, green: 0.114, blue: 0.098, alpha: 1) : .white
  }

  static var ink: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(srgbRed: 136/255, green: 214/255, blue: 191/255, alpha: 1)
        : NSColor(srgbRed: 18/255, green: 100/255, blue: 82/255, alpha: 1)
    }
  }

  static var selectionGround: NSColor { ink.withAlphaComponent(0.10) }

  static func font(_ question: Bool) -> NSFont {
    .systemFont(ofSize: 14, weight: question ? .semibold : .regular)
  }

  static func sourceFont(_ block: NotebookBlock?) -> NSFont {
    block?.alignsText == true ? NotebookPartsText.code : font(block?.question == true)
  }

  func updateTasks(_ rows: [NotebookTask]) {
    let newTasks = Dictionary(uniqueKeysWithValues: rows.map { ($0.blockID, $0) })
    guard tasks != newTasks else { return }
    tasks = newTasks
    redrawRows()
    tellElapsed()
  }

  /// Keeps the time beside a running answer, once a second, and ends with the last one. Nothing else is drawn again.
  func tellElapsed() {
    elapsedTimer?.invalidate()
    elapsedTimer = nil
    guard tasks.values.contains(where: { $0.status == .running && $0.startedAt != nil }) else { return }
    let timer = Timer(timeInterval: 1, repeats: true) { [weak self] timer in
      let updated = MainActor.assumeIsolated {
        guard let self else { return false }
        for page in self.family { page.showElapsed() }
        return true
      }
      if !updated { timer.invalidate() }
    }
    RunLoop.main.add(timer, forMode: .common)
    elapsedTimer = timer
  }

  func showElapsed() {
    guard matches == nil else { return }
    for row in visibleBlocks.indices where tasks[visibleBlocks[row].id]?.startedAt != nil {
      (table.view(atColumn: 0, row: row, makeIfNecessary: false) as? NotebookCanvasRow)?.show(activity: activity(visibleBlocks[row]))
    }
  }

  /// Draws every row again and leaves the text being edited, its selection and the scroll place alone.
  func redrawRows() {
    for stack in stacks { stack.redraw() }
    if matches != nil { return table.reloadData() }
    guard response != nil, !editor.hasMarkedText() else { return }
    let selected = editor.selectedRange()
    let focus = window?.firstResponder === editor
    refreshOutline(focus: focus, scroll: false)
    editor.setSelectedRange(selected)
  }

  func indexBlocks() {
    let blocks = response?.blocks ?? []
    editor.learn(Dictionary(blocks.flatMap(\.referenceWords), uniquingKeysWith: { _, last in last }))
    var hidden = Set<String>()
    var inside = Set<String>()
    var depths: [String: Int] = [:]
    var parents = Set<String>()
    visibleBlocks = blocks.filter { block in
      if let parent = block.parentID {
        parents.insert(parent)
        depths[block.id] = (depths[parent] ?? 0) + 1
      }
      if zoomID == nil || block.id == zoomID || block.parentID.map({ inside.contains($0) }) == true
      {
        inside.insert(block.id)
      }
      if let parent = block.parentID, hidden.contains(parent) {
        hidden.insert(block.id)
        return false
      }
      if block.collapsed == true && !revealed.contains(block.id) && block.id != zoomID {
        hidden.insert(block.id)
      }
      return inside.contains(block.id)
    }
    blockDepth = depths
    branchIDs = parents
    // The journal guarantees parent-before-child order. Fold counts include already hidden grandchildren.
    var counts = [String: Int]()
    for block in blocks.reversed() {
      if let parent = block.parentID {
        let subtree = 1 + (counts[block.id] ?? 0)
        counts[parent, default: 0] += subtree
      }
    }
    descendantCounts = counts
    earlier.read(response)
  }

  func numberOfRows(in tableView: NSTableView) -> Int {
    if tableView === pageTable { return response?.pages?.count ?? 0 }
    if let matches { return matches.count }
    return visibleBlocks.count + (response == nil ? 0 : 1) + (showsReferences ? 1 : 0) + (showsEarlier ? 1 : 0)
  }

  /// The row under the new line, with the blocks that link to this page.
  private var showsReferences: Bool { response != nil && matches == nil && !references.isEmpty }
  private func isReferences(_ row: Int) -> Bool { showsReferences && row == visibleBlocks.count + 1 }

  private func indent(_ block: NotebookBlock?) -> CGFloat {
    let depth = block.flatMap { blockDepth[$0.id] } ?? 0
    let base = zoomID.flatMap { blockDepth[$0] } ?? 0
    return min(max(0, table.bounds.width * 0.35), CGFloat(max(0, depth - base)) * 21)
  }

  private func activity(_ block: NotebookBlock?) -> String? {
    guard let block else { return nil }
    if let task = tasks[block.id] {
      let badge = task.pending > 1 ? "\(task.pending) pending" : task.standing(at: Date())
      let extra = (task.threadCount ?? 1) > 1 ? "   ·   \(task.threadCount ?? 1) threads" : ""
      return badge + "   ·   " + task.title + extra
    }
    if block.question {
      let count = block.questionDetails?.assumptions.count ?? 0
      return "Open question" + (count == 0 ? "" : "  ·  " + String(count) + (count == 1 ? " assumption" : " assumptions"))
    }
    return nil
  }

  func tableView(_ tableView: NSTableView, rowViewForRow row: Int) -> NSTableRowView? {
    if tableView === table, row == earlierRow { return NotebookEarlierRow() }
    return tableView === pageTable || matches != nil ? RoundedSelectionRow() : nil
  }

  func tableView(_ tableView: NSTableView, heightOfRow row: Int) -> CGFloat {
    if tableView === pageTable { return 30 }
    if matches != nil { return 52 }
    if isReferences(row) { return NotebookReferencesRow.height(references.count) }
    if row == earlierRow { return max(1, daysView.fullHeight) }
    let block = visibleBlocks.indices.contains(row) ? visibleBlocks[row] : nil
    let active = showsSource(block)
    let side = NotebookCanvasRow.sideWidth(block, lineAuthors(block).mark, hidden: block.flatMap(foldBadgeText) != nil)
    let width = max(72, table.bounds.width - indent(block) - 66 - side)
    let height: CGFloat
    var most: CGFloat = 400
    if !active, let drawn = NotebookPartsText.drawn(block, images: images, width: width) {
      height = NotebookRowLines(drawn, width: width).height
      most = .greatestFiniteMagnitude
    } else if active {
      height = (editor.shown as NSString).boundingRect(
        with: NSSize(width: width, height: 420),
        options: [.usesLineFragmentOrigin, .usesFontLeading],
        attributes: [.font: Self.sourceFont(block), .paragraphStyle: NotebookLineSpace.style]
      ).height
    } else {
      let formatted = NotebookLineSpace.spaced(NotebookInlineFormatter.attributedString(
        for: block?.text ?? "", links: block?.links ?? [], macros: block?.macros ?? [], question: block?.question == true))
      height = formatted.boundingRect(
        with: NSSize(width: width, height: 420),
        options: [.usesLineFragmentOrigin, .usesFontLeading]
      ).height
    }
    let task = block.flatMap { tasks[$0.id] }
    let expanded = task.map { state.expandedTasks?.contains($0.blockID) == true } ?? false
    let notes = NotebookCanvasRow.taskHeight(task, expanded: expanded)
    return (activity(block) == nil && block?.standing == nil ? 0 : 25) + notes
      + max(NotebookLineSpace.row, min(most, ceil(height) + NotebookLineSpace.around))
  }

  func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView?
  {
    if tableView === pageTable {
      guard let pages = response?.pages, pages.indices.contains(row) else { return nil }
      return NotebookPageRow(page: pages[row])
    }
    if let matches, matches.indices.contains(row) {
      let match = matches[row]
      let result = NotebookResultRow(match: match)
      result.activate = { [weak self] beside in
        guard let self, self.matches?.indices.contains(row) == true, self.matches?[row] == match
        else { return }
        self.openMatch(row, beside: beside)
      }
      return result
    }
    if isReferences(row) {
      return NotebookReferencesRow(references) { [weak self] match, beside in
        if beside { self?.openBeside(pageID: match.pageID, blockID: match.blockID) }
        else { self?.navigate(pageID: match.pageID, blockID: match.blockID) }
      }
    }
    if row == earlierRow { return nil }
    let block = visibleBlocks.indices.contains(row) ? visibleBlocks[row] : nil
    let cell = NotebookCanvasRow(frame: .zero)
    let active = showsSource(block)
    let multiSelected = block.map { isMultiSelect && selectedBlockIDs.contains($0.id) } ?? false
    if active { editor.font = Self.sourceFont(block) }
    cell.configure(
      block: block,
      indent: indent(block),
      hasChildren: block.map { branchIDs.contains($0.id) } ?? false,
      folded: block.flatMap(foldBadgeText),
      editor: active ? editorScroll : nil,
      activity: activity(block),
      isZoomed: block != nil && block?.id == zoomID,
      isOpen: !isMultiSelect && block?.id == state.blockID,
      isMultiSelected: multiSelected,
      images: images,
      authors: lineAuthors(block))
    if active { tintEditor() }
    if let id = block?.id, let task = tasks[id] {
      cell.setTask(task, expanded: state.expandedTasks?.contains(id) == true)
      cell.inlineAction = { [weak self] action in
        guard let self else { return }
        self.onInlineTaskAction?(action, task)
      }
      cell.toggleTask = { [weak self] in
        guard let self, !self.busy, !self.editor.hasMarkedText() else { return }
        var expanded = self.state.expandedTasks ?? []
        if !expanded.insert(id).inserted { expanded.remove(id) }
        self.state.expandedTasks = expanded
        self.refreshOutline(focus: self.window?.firstResponder === self.editor, scroll: false)
        self.remember()
      }
    }
    cell.zoomRequest = { [weak self] in
      guard let self else { return }
      if let block {
        self.afterSave {
          self.select(block, focus: false)
          self.openBlock()
        }
      } else {
        self.appendOrCommit()
      }
    }
    if block != nil { cell.dot.onPull = { [weak self] in self?.table.mouseDown(with: $0) } }
    cell.foldRequest = { [weak self] in
      guard let self, let block, !self.busy, !self.editor.hasMarkedText() else { return }
      let closing = self.foldBadgeText(for: block) == nil
      self.afterSave { self.fold(block.id, closing) }
    }
    cell.tickRequest = { [weak self] in
      guard let self, let block, !self.busy else { return }
      self.afterSave { self.tick(block) }
    }
    cell.countRequest = { [weak self] in
      guard let self, let block, !self.busy else { return }
      self.afterSave { self.request("backlinks", pageID: self.state.pageID, blockID: block.id) }
    }
    cell.visitRequest = { [weak self] in
      guard let self, let block else { return }
      if let task = self.tasks[block.id] {
        self.onOpenThread?(task.threadID, task.turnID)
      } else if block.question && !self.state.dirty {
        self.select(block, focus: false)
        self.editQuestionDetails()
      }
    }
    cell.writerRequest = { [weak self, weak cell] in
      if let block { self?.showAuthors(of: block.id, from: cell?.writer) }
    }
    cell.standingRequest = { [weak self] in
      if let block { self?.openRecord(of: block) }
    }
    cell.linkRequest = { [weak self] number, beside in
      guard let self, let block else { return }
      self.follow(number, in: block.id, of: self.response, beside: beside)
    }
    return cell
  }

  func tableView(
    _ tableView: NSTableView,
    selectionIndexesForProposedSelection proposedSelectionIndexes: IndexSet
  ) -> IndexSet {
    guard tableView === table, matches == nil else { return proposedSelectionIndexes }
    if let last = proposedSelectionIndexes.last, last > visibleBlocks.count { return tableView.selectedRowIndexes }
    if proposedSelectionIndexes.count > 1 && proposedSelectionIndexes.contains(visibleBlocks.count) {
      var trimmed = proposedSelectionIndexes
      trimmed.remove(visibleBlocks.count)
      return trimmed
    }
    return proposedSelectionIndexes
  }

  func tableView(_ tableView: NSTableView, pasteboardWriterForRow row: Int) -> NSPasteboardWriting?
  {
    guard tableView === table, matches == nil, !busy, draftConflict == nil,
      visibleBlocks.indices.contains(row)
    else { return nil }
    let item = NSPasteboardItem()
    item.setString(visibleBlocks[row].id, forType: Self.blockDragType)
    return item
  }

  func tableView(
    _ tableView: NSTableView,
    validateDrop info: NSDraggingInfo,
    proposedRow row: Int,
    proposedDropOperation dropOperation: NSTableView.DropOperation
  ) -> NSDragOperation {
    let answer = droppedAnswer(info.draggingPasteboard) != nil
    guard tableView === table, matches == nil, !busy, draftConflict == nil, response != nil,
      answer || planDrop(draggedBlocks(info.draggingPasteboard), targetRow: row, dropOperation: dropOperation) != nil
    else { return [] }
    if dropOperation == .on, visibleBlocks.indices.contains(row) {
      tableView.setDropRow(row, dropOperation: .on)
    } else {
      tableView.setDropRow(min(row, visibleBlocks.count), dropOperation: .above)
    }
    return answer ? .copy : .move
  }

  func tableView(
    _ tableView: NSTableView,
    acceptDrop info: NSDraggingInfo,
    row: Int,
    dropOperation: NSTableView.DropOperation
  ) -> Bool {
    guard tableView === table, matches == nil, !busy, draftConflict == nil else { return false }
    if let answer = droppedAnswer(info.draggingPasteboard) {
      return dropAnswer(
        answer, words: NotebookClipboard.read(info.draggingPasteboard), row: row, dropOperation)
    }
    return dropBlocks(draggedBlocks(info.draggingPasteboard), toRow: row, dropOperation: dropOperation)
  }

  func refreshOutline(focus wanted: Bool, scroll: Bool = true) {
    let focus = wanted && mayTakeKeyboard
    let wasUpdating = updating
    updating = true
    if focus && !isMultiSelect { writing = true } else if window?.firstResponder !== editor { writing = false }
    if matches == nil, !showsSource(visibleBlocks.first { $0.id == state.blockID }) { editorScroll.removeFromSuperview() }
    table.reloadData()
    if isMultiSelect && matches == nil {
      let rows = IndexSet(
        visibleBlocks.enumerated().compactMap { index, block in
          selectedBlockIDs.contains(block.id) ? index : nil
        })
      table.selectRowIndexes(rows, byExtendingSelection: false)
    } else if let row = visibleBlocks.firstIndex(where: { $0.id == state.blockID })
      ?? (state.blockID == nil && matches == nil && response != nil ? visibleBlocks.count : nil)
    {
      table.selectRowIndexes(IndexSet(integer: row), byExtendingSelection: false)
      if scroll { table.scrollRowToVisible(row) }
      if let cell = table.view(atColumn: 0, row: row, makeIfNecessary: true),
        table.bounds.width > 0
      {
        cell.layoutSubtreeIfNeeded()
      }
    } else {
      table.deselectAll(nil)
    }
    updating = wasUpdating
    if host == nil { needsLayout = true }
    if focus && !isMultiSelect { window?.makeFirstResponder(editor) }
  }

  func select(_ block: NotebookBlock, focus: Bool) {
    switchToBlock(block, focus: focus, caret: .start)
  }

  func openMatch(_ row: Int, beside: Bool) {
    guard let matches, matches.indices.contains(row), !busy else { return }
    let match = matches[row]
    if match.state == "draft" { clearResults(); return }
    if match.state == NotebookLinkState.missing.rawValue, let block = match.blockID {
      clearResults()
      createPage(from: match.title, in: block, on: match.pageID, beside: beside)
      return
    }
    guard match.state == nil, !match.pageID.isEmpty else {
      status.stringValue = match.excerpt
      return
    }
    clearResults()
    if beside { openBeside(pageID: match.pageID, blockID: match.blockID) }
    else { navigate(pageID: match.pageID, blockID: match.blockID) }
  }

  func tableViewSelectionDidChange(_ notification: Notification) {
    guard !updating, !busy else { return }
    if notification.object as? NSTableView === pageTable {
      let row = pageTable.selectedRow
      guard let pages = response?.pages, pages.indices.contains(row) else { return }
      navigate(pageID: pages[row].id)
      return
    }
    if matches != nil { return }
    let indexes = table.selectedRowIndexes
    if indexes.count > 1 {
      let ids = indexes.compactMap { row in
        visibleBlocks.indices.contains(row) ? visibleBlocks[row].id : nil
      }
      selectBlocks(ids)
      return
    }
    let row = table.selectedRow
    if row == visibleBlocks.count {
      appendOrCommit()
    } else if visibleBlocks.indices.contains(row) {
      switchToBlock(visibleBlocks[row], focus: true, caret: pressedCaret(row: row, at: table.pressed))
    }
  }
}

/// A quiet symbol while nothing waits, and the filled mark with the count while something does. A native bezel loses its
/// color in a window behind another one, so the fill is drawn here.
@MainActor
final class NeedsYouButton: NSButton {
  private static let word = "Needs you"
  static let quietWidth: CGFloat = 30
  /// The width of what is shown. COMPACT is the narrow top bar.
  func width(compact: Bool) -> CGFloat { waiting == 0 ? Self.quietWidth : compact ? 104 : 114 }

  /// The notebook gives its buttons a bezel; this one has none.
  func rest() {
    isBordered = false
    contentTintColor = NotebookWorkspace.quiet
    image = NSImage(systemSymbolName: "tray", accessibilityDescription: nil)?.withSymbolConfiguration(.init(pointSize: 14, weight: .regular))
    waiting = 0
  }

  var waiting = 0 {
    didSet {
      title = waiting == 0 ? Self.word : "\(Self.word) \(min(999, waiting))"
      if waiting > 0 {
        attributedTitle = NSAttributedString(string: title, attributes: [
          .font: NSFont.monospacedDigitSystemFont(ofSize: 12, weight: .semibold), .foregroundColor: NotebookWorkspace.onInk,
        ])
      }
      imagePosition = waiting == 0 ? .imageOnly : .noImage
      toolTip = waiting == 0 ? Self.word : "\(Self.word), \(waiting) pending"
      setAccessibilityLabel(toolTip)
      needsDisplay = true
      if (waiting == 0) != (oldValue == 0) { superview?.needsLayout = true }
    }
  }

  override func draw(_ dirtyRect: NSRect) {
    guard waiting > 0 else { return super.draw(dirtyRect) }
    let ground = NSRect(x: 0, y: (bounds.height - 24) / 2, width: bounds.width, height: 24)
    NotebookWorkspace.ink.setFill()
    NSBezierPath(roundedRect: ground, xRadius: 6, yRadius: 6).fill()
    if isHighlighted {
      NSColor.black.withAlphaComponent(0.12).setFill()
      NSBezierPath(roundedRect: ground, xRadius: 6, yRadius: 6).fill()
    }
    let size = attributedTitle.size()
    attributedTitle.draw(at: NSPoint(x: (bounds.width - size.width) / 2, y: (bounds.height - size.height) / 2))
  }
}

/// A selected row of a list: the rounded ground of the side bar's selected page.
@MainActor
final class RoundedSelectionRow: NSTableRowView {
  override var interiorBackgroundStyle: NSView.BackgroundStyle { .normal }

  override func drawSelection(in dirtyRect: NSRect) {
    guard isSelected else { return }
    NotebookWorkspace.selectionGround.setFill()
    // A column may be wider than the list shows; the ground ends where the list does.
    NSBezierPath(roundedRect: bounds.intersection(visibleRect).insetBy(dx: 0, dy: 1), xRadius: 6, yRadius: 6).fill()
  }
}
