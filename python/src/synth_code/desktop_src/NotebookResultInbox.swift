import AppKit

/// Only an explicit choice may open a thread. Arrivals refresh the sheet without consuming a result.
@MainActor
final class NotebookResultInbox: NSView, NSTableViewDataSource, NSTableViewDelegate {
  private struct Position {
    let selected, top: EvidenceInbox.Entry?
    let offset: CGFloat
    let selectionVisible: Bool
  }

  private var inbox: EvidenceInbox
  private var names: [String: String]
  private var current: EvidenceInbox.Scope = .all
  private var positions = [EvidenceInbox.Scope: Position]()
  private var updating = false
  private var entries = [EvidenceInbox.Entry]()
  private let scope = NSSegmentedControl(labels: EvidenceInbox.Scope.allCases.map(\.rawValue),
                                         trackingMode: .selectOne, target: nil, action: nil)
  private let summary = NSTextField(labelWithString: "")
  private let list = NSScrollView()
  private let table = NSTableView()
  private let empty = NSTextField(labelWithString: "No saved results")
  private let openButton = NSButton()
  private let closeButton = NSButton()
  private let results = NSPopUpButton(frame: .zero, pullsDown: true)
  private(set) var chosen: EvidenceInbox.Entry?

  override var isFlipped: Bool { true }

  init(inbox: EvidenceInbox, names: [String: String], height: CGFloat) {
    self.inbox = inbox
    self.names = names
    super.init(frame: NSRect(x: 0, y: 0, width: 572, height: height))
    summary.font = .monospacedDigitSystemFont(ofSize: 14, weight: .semibold)
    summary.lineBreakMode = .byTruncatingTail
    updateSummary()
    scope.selectedSegment = 0
    scope.target = self
    scope.action = #selector(filterChanged)
    scope.setAccessibilityLabel("Result filter")
    scope.segmentDistribution = .fillProportionally
    for (id, title, width) in [("thread", "Thread", 164), ("event", "Result or request", 268), ("unread", "Unread", 60)] {
      let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier(id))
      column.title = title
      column.width = CGFloat(width)
      column.minWidth = 52
      column.resizingMask = id == "event" ? [.autoresizingMask] : []
      table.addTableColumn(column)
    }
    table.columnAutoresizingStyle = .lastColumnOnlyAutoresizingStyle
    table.allowsColumnReordering = false
    table.allowsMultipleSelection = false
    table.usesAlternatingRowBackgroundColors = true
    table.style = .plain
    table.intercellSpacing = NSSize(width: 6, height: 2)
    table.rowHeight = 27
    table.delegate = self
    table.dataSource = self
    table.target = self
    table.doubleAction = #selector(choose)
    table.setAccessibilityLabel("Saved experiments")
    list.hasVerticalScroller = true
    list.autohidesScrollers = true
    list.documentView = table
    empty.alignment = .center
    empty.textColor = .secondaryLabelColor
    for button in [openButton, closeButton] {
      button.bezelStyle = .rounded
      button.target = self
    }
    openButton.action = #selector(choose)
    openButton.keyEquivalent = "\r"
    closeButton.action = #selector(closeSheet)
    closeButton.title = "Close"
    closeButton.keyEquivalent = "\u{1b}"
    results.setAccessibilityIdentifier("experiments.unread.results")
    results.setAccessibilityLabel("Unread results")
    results.autoenablesItems = false
    openButton.setAccessibilityIdentifier("experiments.open")
    for view in [summary, scope, list, empty, results, openButton, closeButton] as [NSView] { addSubview(view) }
    showScope(.all)
  }
  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    let width = bounds.width - 32
    summary.frame = NSRect(x: 16, y: 12, width: width, height: 22)
    scope.frame = NSRect(x: 16, y: 42, width: width, height: 28)
    list.frame = NSRect(x: 16, y: 81, width: width, height: max(32, bounds.height - 139))
    empty.frame = NSRect(x: 16, y: list.frame.midY - 10, width: width, height: 20)
    results.frame = NSRect(x: 16, y: bounds.height - 44, width: max(120, bounds.width - 306), height: 31)
    closeButton.frame = NSRect(x: bounds.width - 264, y: bounds.height - 44, width: 92, height: 31)
    openButton.frame = NSRect(x: bounds.width - 170, y: bounds.height - 44, width: 154, height: 31)
  }

  @objc private func filterChanged() {
    let choices = EvidenceInbox.Scope.allCases
    guard choices.indices.contains(scope.selectedSegment) else { return }
    showScope(choices[scope.selectedSegment])
  }

  private func updateSummary() {
    let partial = inbox.incomplete ? " · Partial history" : ""
    let action = inbox.needsInput == 1 ? "needs input" : "need input"
    let unread = inbox.unread == 1 ? "unread result" : "unread results"
    summary.stringValue = "\(inbox.working) working · \(inbox.needsInput) \(action) · \(inbox.unread) \(unread)" + partial
    summary.toolTip = summary.stringValue
  }

  var selection: EvidenceInbox.Entry? {
    entries.indices.contains(table.selectedRow) ? entries[table.selectedRow] : nil
  }

  func refresh(_ next: EvidenceInbox, names: [String: String]) {
    guard chosen == nil, next != inbox || self.names != names else { return }
    inbox = next
    self.names = names
    updateSummary()
    showScope(current)
  }

  private func remember() {
    guard !entries.isEmpty else { return }
    // A missing journal may temporarily remove a result. Do not turn that into a new selection.
    if selection == nil, let previous = positions[current]?.selected, row(for: previous) == nil { return }
    let rect = table.visibleRect
    let first = table.rows(in: rect).location
    let top = entries.indices.contains(first) ? entries[first] : nil
    let offset = top == nil ? 0 : rect.minY - table.rect(ofRow: first).minY
    let visible = selection != nil && rect.intersects(table.rect(ofRow: table.selectedRow))
    positions[current] = Position(selected: selection, top: top, offset: offset, selectionVisible: visible)
  }

  private func row(for entry: EvidenceInbox.Entry) -> Int? {
    entries.firstIndex { $0.thread == entry.thread && $0.source == entry.source && $0.intent == entry.intent }
  }

  func showScope(_ selected: EvidenceInbox.Scope) {
    guard let index = EvidenceInbox.Scope.allCases.firstIndex(of: selected) else { return }
    remember()
    let saved = positions[selected]
    let preferred = saved?.selected ?? selection
    current = selected
    scope.selectedSegment = index
    entries = inbox.entries(selected, keeping: preferred)
    switch selected {
    case .all: empty.stringValue = "No saved results"
    case .review: empty.stringValue = "No requests for input"
    case .drafts: empty.stringValue = "No unfinished follow-ups"
    case .changed: empty.stringValue = "No unread changes in gap direction"
    }
    list.isHidden = entries.isEmpty
    empty.isHidden = !entries.isEmpty
    updating = true
    table.reloadData()
    table.deselectAll(nil)
    var target = preferred.flatMap { row(for: $0) }
    // A first visit may follow the same thread. Never redirect an old selection to a different version.
    if target == nil, saved == nil || (current == .all && preferred?.source == nil) {
      target = entries.firstIndex { $0.thread == preferred?.thread && $0.source == preferred?.source }
        ?? entries.firstIndex { $0.thread == preferred?.thread }
      if saved == nil && target == nil { target = entries.indices.first }
    }
    if let target { table.selectRowIndexes(IndexSet(integer: target), byExtendingSelection: false) }
    if let saved, let anchor = saved.top, let first = row(for: anchor) {
      let point = NSPoint(x: 0, y: table.rect(ofRow: first).minY + saved.offset)
      list.contentView.scroll(to: point)
      list.reflectScrolledClipView(list.contentView)
    }
    if let target, saved == nil || saved?.selectionVisible == true { table.scrollRowToVisible(target) }
    updating = false
    refreshAction()
  }

  private func refreshAction() {
    openButton.isEnabled = entries.indices.contains(table.selectedRow)
    openButton.title = openButton.isEnabled ? entries[table.selectedRow].action : "Open"
    results.removeAllItems()
    results.isHidden = true
    guard openButton.isEnabled else { return }
    let row = entries[table.selectedRow]
    let unread = inbox.unreadEntries(in: row.thread)
    guard !unread.isEmpty else { return }
    results.addItem(withTitle: "Unread results · \(unread.count)")
    for entry in unread {
      let choice = NSMenuItem(title: entry.caption, action: #selector(openResult(_:)), keyEquivalent: "")
      choice.target = self
      choice.representedObject = entry
      results.menu?.addItem(choice)
    }
    results.isHidden = false
  }

  @objc private func openResult(_ sender: NSMenuItem) {
    guard entries.indices.contains(table.selectedRow),
          let entry = sender.representedObject as? EvidenceInbox.Entry, entry.intent == .result,
          entry.thread == entries[table.selectedRow].thread, let source = entry.source,
          inbox.items.first(where: { $0.thread == entry.thread })?.unread.contains(source) == true else { return }
    chosen = entry
    closeSheet()
  }

  func numberOfRows(in tableView: NSTableView) -> Int { entries.count }

  func tableView(_ tableView: NSTableView, viewFor column: NSTableColumn?, row: Int) -> NSView? {
    guard let column, entries.indices.contains(row) else { return nil }
    let field = tableView.makeView(withIdentifier: column.identifier, owner: nil) as? NSTextField
      ?? NSTextField(labelWithString: "")
    field.identifier = column.identifier
    let entry = entries[row]
    let text: String
    switch column.identifier.rawValue {
    case "thread": text = names[entry.thread] ?? "Thread unavailable"
    case "unread": text = String(entry.count)
    default: text = entry.caption
    }
    field.stringValue = text
    field.font = .monospacedDigitSystemFont(ofSize: 13, weight: column.identifier.rawValue == "thread" ? .medium : .regular)
    field.lineBreakMode = .byTruncatingTail
    field.toolTip = text
    return field
  }

  func tableViewSelectionDidChange(_ notification: Notification) {
    if !updating { refreshAction() }
  }

  @objc private func choose() {
    guard entries.indices.contains(table.selectedRow) else { return }
    chosen = entries[table.selectedRow]
    closeSheet()
  }

  @objc private func closeSheet() {
    guard let window, let parent = window.sheetParent else { return }
    parent.endSheet(window, returnCode: chosen == nil ? .cancel : .OK)
  }
}

#if SYNTH_NOTEBOOK
extension EvidenceSource {
  init?(_ message: Desktop.Message) {
    guard let card = message.comparison, let seq = message.comparisonSequence else { return nil }
    self.init(sequence: seq, job: card.job, digest: card.stdoutSHA, metric: card.metric,
              baseline: card.baseline, candidate: card.candidate, count: card.count,
              higher: card.higher, lower: card.lower)
  }
}

extension EvidenceInbox {
  /// A journal read is usable only while the same set of desktop routes is still visible.
  struct Listing: Equatable {
    let threads: [Destination]
    let names: [String: String]
    let activity: [String: Activity]

    init(_ routes: [(String, Destination)], state: (Destination) -> String?) {
      var threads = [Destination]()
      var names = [String: String]()
      var activity = [String: Activity]()
      // One extra identity tells the sheet that the local history limit was reached.
      for (name, thread) in routes.prefix(EvidenceInbox.maxThreads + 1) where names[thread.place] == nil {
        threads.append(thread)
        names[thread.place] = name
        activity[thread.place] = state(thread).flatMap(Activity.init(rawValue:)) ?? .idle
      }
      self.threads = threads
      self.names = names
      self.activity = activity
    }
  }

  static func location(_ thread: Destination) -> [String: String] {
    var row = ["workspace": thread.workspace, "run": thread.run]
    if let state = thread.state { row["state"] = state }
    return row
  }

  /// Echo the whole location, including any separate state directory. Never trust array order alone.
  static func pages(_ reply: Object, for threads: [Destination]) throws -> [String: Page] {
    guard let rows = reply["comparisons"] as? [Object], rows.count == threads.count else {
      throw EvidenceError.unavailable
    }
    var remaining = perInbox
    var found = [String: Page]()
    for (thread, row) in zip(threads, rows) {
      guard let identity = row["thread"] as? [String: String], identity == location(thread),
            let observations = row["results"] as? [Object], observations.count <= min(remaining, perThread),
            JSONSerialization.isValidJSONObject(row),
            let bytes = try? JSONSerialization.data(withJSONObject: row),
            let page = try? JSONDecoder().decode(Page.self, from: bytes) else { continue }
      remaining -= page.results.count
      found[thread.place] = page
    }
    return found
  }
}

/// Keep one reader for the lifetime of the sheet. A profile switch invalidates every outstanding read and choice.
@MainActor
final class NotebookInboxPresentation {
  typealias Read = ([Destination]) async throws -> [String: EvidenceInbox.Page]
  typealias Choose = (EvidenceInbox.Entry, Destination, EvidenceInbox.Page?) -> Void

  private var inboxSheet: NSWindow?
  private var generation = UUID()
  private var reader: Task<Void, Never>?
  private var displayed: (EvidenceInbox.Listing, [String: EvidenceInbox.Page])?

  func cancel() {
    generation = UUID()
    reader?.cancel()
    reader = nil
    displayed = nil
    let sheet = inboxSheet
    inboxSheet = nil
    if let sheet { sheet.sheetParent?.endSheet(sheet, returnCode: .cancel) }
  }

  func show(in view: NSView, root: URL, profile: String, read: Read?,
            listing: @escaping () -> EvidenceInbox.Listing?, active: @escaping () -> Bool,
            chosen: @escaping Choose) {
    cancel()
    let token = generation
    reader = Task { [weak self, weak view] in
      var first = true
      while !Task.isCancelled {
        if !first {
          do { try await Task.sleep(for: ThreadWatch.pause) } catch { return }
        }
        first = false
        guard let self, generation == token else { return }
        guard let parent = view?.window, parent.attachedSheet === inboxSheet,
              active(), DraftKeeper.isAllowed, let routes = listing() else { cancel(); return }
        if inboxSheet != nil && (parent.isMiniaturized || !parent.isVisible) { continue }
        let asked = Array(routes.threads.lazy.filter { $0.port == nil }.prefix(ThreadWatch.most))
        let pages: [String: EvidenceInbox.Page] = asked.isEmpty ? [:] : (try? await read?(asked)) ?? [:]
        guard generation == token, !Task.isCancelled else { return }
        guard active(), DraftKeeper.isAllowed else { cancel(); return }
        // Saved books are read off the UI thread. Incomplete journals keep their partial-history label.
        let inbox = await Task.detached(priority: .utility) {
          EvidenceInbox(root: root, account: profile, threads: routes.threads.map(\.place),
                        activity: routes.activity, pages: pages)
        }.value
        guard generation == token, !Task.isCancelled else { return }
        guard active(), DraftKeeper.isAllowed, view?.window === parent, parent.attachedSheet === inboxSheet
        else { cancel(); return }
        if listing() == routes {
          display(inbox, routes: routes, pages: pages, parent: parent, active: active, chosen: chosen)
        }
      }
    }
  }

  private func display(_ inbox: EvidenceInbox, routes: EvidenceInbox.Listing, pages: [String: EvidenceInbox.Page],
                       parent: NSWindow, active: @escaping () -> Bool, chosen: @escaping Choose) {
    if let list = inboxSheet?.contentView as? NotebookResultInbox {
      // Never rebuild an open menu or replace the reader's page between a click and sheet completion.
      guard list.chosen == nil, RunLoop.main.currentMode != .eventTracking else { return }
      displayed = (routes, pages)
      list.refresh(inbox, names: routes.names)
      return
    }
    displayed = (routes, pages)
    let list = NotebookResultInbox(inbox: inbox, names: routes.names, height: min(465, max(236, parent.frame.height - 104)))
    let sheet = NSWindow(contentRect: list.frame, styleMask: [.titled], backing: .buffered, defer: false)
    sheet.title = "Experiments"
    sheet.contentView = list
    sheet.isReleasedWhenClosed = false
    sheet.autorecalculatesKeyViewLoop = true
    inboxSheet = sheet
    parent.beginSheet(sheet) { [weak self] response in
      guard let self, self.inboxSheet === sheet else { return }
      let visible = self.displayed
      self.inboxSheet = nil
      self.cancel()
      guard response == .OK, active(), DraftKeeper.isAllowed, let selection = list.chosen,
            let (routes, pages) = visible, let thread = routes.threads.first(where: { $0.place == selection.thread })
      else { return }
      chosen(selection, thread, pages[selection.thread])
    }
  }
}
#endif
