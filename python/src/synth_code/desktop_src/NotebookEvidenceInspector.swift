#if SYNTH_NOTEBOOK
import AppKit

/// A private view of a Core comparison. No script, file path or URL from an agent is executed.
@MainActor
final class NotebookEvidenceInspector: NSView, NSTextFieldDelegate {
  typealias Read = (Destination, EvidenceSource) async throws -> EvidenceSample
  typealias Send = (Destination, EvidenceRequest) async throws -> Object
  let access: NotebookViewAccess
  var read: Read?
  private var checkedRead: Read? { read.map { access.checked($0) } }
  private var rules = NotebookViewRules()
  private var viewport = EvidenceViewport()
  var send: Send?
  var available: ((Destination) -> Bool)?
  var allowLocalPreview: () -> Bool = { true }
  var openOnSelection: () -> Bool = { false }
  var onThreadLayout: ((Destination?) -> Void)?
  var onShow: ((Bool) -> Void)?
  var onNotice: ((String) -> Void)?
  var onCount: ((Int) -> Void)?
  var onAnswer: ((String) -> Void)?
  var attachSelection: ((Destination, DraftAttachment) -> Void)?
  var replyStatus: [String: String] = [:] {
    didSet { if oldValue != replyStatus, !damaged, book.current != nil { refreshHeader() } }
  }
  private let root: URL
  var profileChanged: (() -> Void)?
  private var accountKey = ""
  var onChooseThread: ((Destination) -> Void)?
  var isKnownThread: ((Destination) -> Bool)?
  var onReviewThread: (() -> Void)?
  private let inbox = NotebookInboxPresentation()
  var readInbox: (([Destination]) async throws -> [String: EvidenceInbox.Page])?
  private var requestedThread: (thread: Destination, item: EvidenceInbox.Entry, page: EvidenceInbox.Page?,
                                grant: NotebookViewAccess.Snapshot, time: Date)?
  private var owner: Destination?
  private var store: EvidenceStore?
  private var book = EvidenceBook()
  private var base = EvidenceBook()
  private var saveFailed = false
  // Preserve edits in memory if the owner's disk is full when a different thread opens.
  private var parked = [URL: (base: EvidenceBook, changed: EvidenceBook)]()
  private var sample: EvidenceSample?
  private var loading: Task<Void, Never>?
  private var foreground = UUID()
  private var sending = Set<String>()
  private var verifying = Set<URL>()
  private var damaged = false
  private var saving: Timer?
  private var last = [EvidenceSource]()
  private let heading = NSTextField(labelWithString: "Evidence")
  private let activity = NSProgressIndicator()
  private let summary = NSTextField(wrappingLabelWithString: "")
  private let message = NSTextField(wrappingLabelWithString: "")
  private let question = NSTextField()
  private let picker = NSPopUpButton()
  private let pairs = NotebookEvidenceRows(frame: .zero)
  private lazy var close = Button("Close evidence") { [weak self] in self?.show(false) }
  private lazy var exclude = Button("Exclude") { [weak self] in self?.toggleExcluded() }
  private lazy var compare = Button("Compare") { [weak self] in self?.compareLatest() }
  private lazy var review = Button("Review") { [weak self] in self?.reviewSend() }
  private lazy var history = Button("Receipts") { [weak self] in self?.showReceipts() }
  private lazy var more = Button("Results") { [weak self] in self?.showResults() }
  private lazy var retry = Button("Reload") { [weak self] in self?.loadCurrent() }

  init(root: URL) {
    self.root = root
    access = NotebookViewAccess(root: root)
    super.init(frame: .zero)
    identifier = NSUserInterfaceItemIdentifier("research.evidence")
    setAccessibilityLabel("Research evidence")
    controls.install(in: self, select: #selector(selectResult))
    applyRules()
    pairs.onEvent = { [weak self] in self?.pairEvent($0) }
  }

  private lazy var controls = NotebookEvidenceDisplay.Controls(
    heading: heading, activity: activity, summary: summary, message: message, picker: picker,
    pairs: pairs, question: question, close: close, exclude: exclude, compare: compare,
    review: review, history: history, more: more, retry: retry
  )

  required init?(coder: NSCoder) { nil }
  override var isFlipped: Bool { true }

  override func draw(_ rect: NSRect) { controls.draw(rect, in: self) }

  override func layout() {
    super.layout()
    controls.place(in: bounds)
  }

  var profile: String { accountKey }
  var deliveryStatus: String {
    if !DraftKeeper.isAllowed { return "History disabled" }
    if damaged { return "Unavailable" }
    if let pending = book.pending { return sending.contains(pending.operation) ? "Sending" : "Delivery unconfirmed" }
    return book.sources.isEmpty ? "No results" : "\(book.unread.count) unread"
  }

  func activeSource(for route: Destination) -> EvidenceSource? {
    guard DraftKeeper.isAllowed, route == owner, !damaged, access.current.readResults else { return nil }
    return book.current?.source
  }

  var savedTrial: PoolingTrial? { book.boundary }
  var savedCitation: EvidenceCitation? { book.citation }

  func saveCitation(_ citation: EvidenceCitation, for thread: Destination, profile: String) throws {
    guard owner == thread, accountKey == profile, citation.valid else { throw EvidenceError.unavailable }
    let previous = book.citation
    book.citation = citation
    do { try commit() } catch { book.citation = previous; throw error }
  }

  func retainedForReview(_ thread: Destination) -> ContextEvidence? {
    guard owner == thread else { return nil }
    guard !damaged else { return .unavailable }
    guard let draft = book.current else { return nil }
    guard DraftKeeper.isAllowed, flush(), let store, book.current == draft, let saved = try? store.read(),
          saved == book else { return .unavailable }
    return NotebookEvidenceDisplay.context(store, book, draft)
  }

  /// Quote the inspected version without adding the private follow-up or reading a newer result.
  func comparisonFile(for thread: Destination) -> DraftAttachment? {
    guard DraftKeeper.isAllowed, owner == thread, !damaged, let draft = book.current, let sample else { return nil }
    guard access.current.preparesComparison else { return nil }
    return NotebookEvidenceDisplay.attachment(displayed(draft), sample)
  }

  func saveTrial(_ trial: PoolingTrial, for thread: Destination) throws {
    guard owner == thread, trial.valid else { throw EvidenceError.unavailable }
    let previous = book.boundary
    book.boundary = trial
    do { try commit() } catch { book.boundary = previous; throw error }
  }

  private func displayed(_ draft: EvidenceDraft) -> EvidenceDraft {
    viewport.display(draft, remembering: rules.rememberFilters)
  }

  func applyRules() {
    let before = rules
    rules = access.current
    question.isEditable = rules.prepareReply
    pairs.allowAttachment = rules.preparesComparison
    if !rules.readResults {
      requestedThread = nil
      inbox.cancel()
      flush()
      if opened { onShow?(false) }
      resetSample()
      return
    }
    if before.rememberFilters != rules.rememberFilters {
      viewport = EvidenceViewport()
      redrawRows()
    }
    if opened { refreshHeader() }
  }

  var hasResults: Bool { !book.sources.isEmpty || damaged }
  var opened: Bool { superview != nil && !isHiddenOrHasHiddenAncestor }

  func receive(_ destination: Destination?, _ sources: [EvidenceSource], account: String,
               reported: [String: EvidenceEstimate] = [:]) {
    if account != accountKey || !DraftKeeper.isAllowed {
      requestedThread = nil
      inbox.cancel()
      replyStatus = [:]
    }
    if accountKey != account {
      accountKey = account
      profileChanged?()
    }
    let next = destination.map { EvidenceStore(root: root, account: account, thread: $0.place) }
    let changed = store?.url != next?.url || owner != destination
    if !DraftKeeper.isAllowed {
      parked.removeAll()
      saving?.invalidate()
      saving = nil
      if superview != nil { onShow?(false) }
      store = nil
      owner = nil
      book = EvidenceBook()
      base = book
      saveFailed = false
      resetSample()
      question.stringValue = ""
      loading?.cancel()
      foreground = UUID()
      onCount?(0)
      return
    }
    if changed {
      if !flush(), let store { parked[store.url] = (base, book) }
      if superview != nil { onShow?(false) }
      foreground = UUID()
      loading?.cancel()
      owner = destination
      onThreadLayout?(destination)
      store = next
      book = EvidenceBook()
      base = book
      saveFailed = false
      damaged = false
      last = []
      resetSample()
      question.stringValue = ""
      onCount?(0)
      guard let next, DraftKeeper.isAllowed else { return }
      if let unsaved = parked.removeValue(forKey: next.url) {
        book = unsaved.changed
        base = unsaved.base
        persist()
      } else {
        do {
          book = try next.read()
          base = book
        } catch { damaged = true; fail(error); return }
      }
    }
    guard destination != nil, DraftKeeper.isAllowed, !damaged else { return }
    let revised = reported.contains { book.estimates?[$0.key] != $0.value }
    guard changed || last != sources || revised else { return }
    let first = book.active == nil
    let count = book.sources.count
    do {
      try book.observe(sources, reported: reported)
      if count != book.sources.count || revised { persist() }
      last = sources
      if let request = requestedThread, let destination {
        requestedThread = nil
        if request.thread == destination, Date().timeIntervalSince(request.time) < 30,
           (try? access.requireRead(matching: request.grant)) != nil {
          openInboxItem(request.item, on: destination, page: request.page)
          return
        }
      }
      let automatic = allowLocalPreview() && access.current.opensResults
      let selecting = changed && (book.visible || openOnSelection())
      if automatic && (first || selecting), book.current != nil { show(true) }
      else { refreshHeader() }
    } catch { fail(error) }
  }

  func showInbox(in view: NSView, listing: @escaping () -> EvidenceInbox.Listing?) {
    guard DraftKeeper.isAllowed else { fail(EvidenceError.privateMode); return }
    guard let grant = try? access.requireRead() else { fail(EvidenceError.access); return }
    guard flush(), view.window?.attachedSheet == nil else { return }
    let profile = accountKey
    inbox.show(in: view, root: root, profile: profile, read: readInbox, listing: listing,
      active: { [weak self] in
        guard let self, accountKey == profile else { return false }
        return (try? access.requireRead(matching: grant)) != nil
      }) { [weak self] selection, thread, page in
      guard let self, self.isKnownThread?(thread) == true else { return }
      if self.owner == thread { self.openInboxItem(selection, on: thread, page: page); return }
      self.requestedThread = (thread, selection, page, grant, Date())
      self.onChooseThread?(thread)
    }
  }

  private func openInboxItem(_ item: EvidenceInbox.Entry, on thread: Destination, page: EvidenceInbox.Page?) {
    guard owner == thread, DraftKeeper.isAllowed, item.thread == thread.place else { return }
    guard let source = item.source else {
      if opened { show(false) }
      onReviewThread?()
      return
    }
    // The selected thread alone may adopt the checked summaries. Opening the inbox never marks a result read.
    if let page {
      do { try page.apply(to: &book) }
      catch { if !book.sources.contains(source) { fail(error); return } }
    }
    guard book.sources.contains(source) else { fail(EvidenceError.changed); return }
    explore(source, in: thread)
    guard book.current?.source == source, opened else { return }
    switch item.intent {
    case .outbox:
      if book.pending?.draft.source == source { reviewSend() }
    case .resume: window?.makeFirstResponder(question)
    case .recovered: showResults()
    case .thread, .result: break
    }
  }

  func savedCharts(in route: Destination) -> (NotebookViewAccess.Snapshot, [EvidenceChartHistory])? {
    guard owner == route, DraftKeeper.isAllowed, !damaged, let charts = book.charts,
          let grant = try? access.requireRead() else { return nil }
    return (grant, charts.filter { !$0.archived })
  }

  /// A transcript action always refers to the exact event on its own card.
  func explore(_ source: EvidenceSource, in destination: Destination, chart: UUID? = nil) {
    applyRules()
    guard rules.readResults else { fail(EvidenceError.access); return }
    guard owner == destination, DraftKeeper.isAllowed, !damaged, flush() else { return }
    var previous = book
    do {
      if let chart {
        guard let store else { throw EvidenceError.unavailable }
        try reconcile(store.read())
        previous = book
        guard let history = book.chart(for: source), history.revision == chart, !history.archived,
              history.current?.source == source else { throw EvidenceError.conflict }
      }
      try book.select(source)
      book.visible = true
      try commit()
      onShow?(true)
      loadCurrent(chart: chart)
    } catch { book = previous; fail(error) }
  }

  func show(_ open: Bool) {
    if open && !hasResults { return }
    if open {
      applyRules()
      guard rules.readResults else { fail(EvidenceError.access); return }
    }
    book.visible = open
    if !damaged { persist() }
    onShow?(open)
    if open { loadCurrent() }
    else { cancelLoading(); flush() }
  }

  @discardableResult
  func flush() -> Bool {
    guard saving != nil || saveFailed else { return true }
    saving?.invalidate()
    saving = nil
    persist()
    return !saveFailed
  }

  func prepareToQuit() -> Bool {
    guard DraftKeeper.isAllowed else { return true }
    return flush() && parked.isEmpty
  }

  private func commit() throws {
    guard let store, !damaged else { throw EvidenceError.damaged }
    guard DraftKeeper.isAllowed else { throw EvidenceError.privateMode }
    if book != base {
      do { book = try store.save(book) }
      catch EvidenceError.conflict {
        // A reservation always requires a fresh review if another writer arrived first.
        let latest = try store.read()
        accept(try store.save(book.rebased(from: base, onto: latest, keepSelection: opened)))
      }
      base = book
    }
    saveFailed = false
  }

  private func persist() {
    do { try commit() } catch { saveFailed = true; fail(error) }
  }

  private func changed() {
    guard saving == nil else { return }
    let timer = Timer(timeInterval: 0.3, repeats: false) { [weak self] _ in
      MainActor.assumeIsolated { _ = self?.flush() }
    }
    RunLoop.main.add(timer, forMode: .common)
    saving = timer
  }

  private func fail(_ error: Error) {
    let reason = (error as? EvidenceError)?.rawValue ?? "Evidence unavailable"
    message.stringValue = reason
    message.toolTip = reason
    retry.isHidden = damaged
    compare.isHidden = true
    if !opened { onNotice?(reason) }
    needsLayout = true
  }

  private func cancelLoading() {
    foreground = UUID()
    loading?.cancel()
    loading = nil
    activity.stopAnimation(nil)
  }

  private func resetSample() {
    cancelLoading()
    sample = nil
    pairs.clear()
    viewport = EvidenceViewport()
    summary.stringValue = ""
    summary.toolTip = nil
    summary.setAccessibilityHelp(nil)
    message.stringValue = ""
    exclude.isEnabled = false
    exclude.title = "Exclude"
    review.isEnabled = false
    compare.isEnabled = true
    retry.isHidden = true
    compare.isHidden = true
  }

  private func loadCurrent(chart: UUID? = nil) {
    resetSample()
    guard !damaged, let draft = book.current, let owner, let read = checkedRead else { fail(EvidenceError.unavailable); return }
    foreground = UUID()
    let token = foreground
    let source = draft.source
    question.stringValue = draft.question
    heading.stringValue = "Building explorer"
    summary.stringValue = "Checking \(source.count) pairs · event \(source.sequence)\nLocal command output"
    activity.startAnimation(nil)
    refreshHeader()
    loading = Task { [weak self] in
      defer {
        if let self, self.foreground == token {
          self.activity.stopAnimation(nil)
          self.loading = nil
        }
      }
      do {
        let sample = try await read(owner, source)
        guard let self, !Task.isCancelled, foreground == token, book.current?.source == sample.source else { return }
        try book.estimates?[source.id]?.verify(sample)
        let checked = book.estimates?[source.id] == nil ? "Counts matched" : "Saved totals matched"
        summary.stringValue = "\(source.count) unique pairs · \(checked)\nRendering comparison"
        await Task.yield()
        guard !Task.isCancelled, foreground == token, book.current?.source == source, opened else { return }
        self.sample = sample
        heading.stringValue = "Pair explorer"
        book.markRead(source)
        persist()
        redrawRows()
        refreshHeader()
        if let chart, book.chart(for: source)?.revision == chart { showChart(sample, matching: chart) }
      } catch {
        guard let self, !Task.isCancelled, foreground == token else { return }
        heading.stringValue = "Evidence"
        summary.stringValue = "Comparison unavailable"
        fail(error)
      }
    }
  }

  private func refreshHeader() {
    let unread = book.unread.count
    onCount?(unread)
    more.title = unread == 0 ? "Results" : "\(unread) unread"
    more.setAccessibilityLabel(more.title)
    picker.removeAllItems()
    for source in book.sources.reversed() { picker.addItem(withTitle: source.label) }
    if let source = book.current?.source { picker.selectItem(withTitle: source.label) }
    let newer = book.newest
    let pending = book.pending
    compare.isHidden = book.latestCompatible == nil
    retry.isHidden = true
    let checking = store.map { verifying.contains($0.url) } ?? false
    let status = checking ? "Verifying evidence" : book.status(sending: sending, replies: replyStatus)
    let recovery = (book.recovered ?? []).isEmpty ? nil : "Recovered drafts"
    let alert = newer.map { "New evidence · #\($0.sequence)" }
    message.stringValue = [status ?? recovery, alert].compactMap { $0 }.joined(separator: "\n")
    if saveFailed { message.stringValue = "Draft unsaved" }
    message.toolTip = message.stringValue
    history.isEnabled = !book.receipts.isEmpty
    review.title = pending.map { "Outbox #\($0.draft.source.sequence)" }
      ?? (book.matchingReceipt == nil ? "Review" : "Receipt")
    review.setAccessibilityLabel(review.title)
    let canReview = rules.preparesComparison || (pending == nil && book.matchingReceipt != nil)
    review.isEnabled = canReview && !checking && (pending.map { !sending.contains($0.operation) } ?? (sample != nil))
    needsLayout = true
  }

  private func redrawRows() {
    guard let draft = book.current, let sample else { return }
    do {
      let totals = try sample.measure(draft)
      let delta = ResearchComparison.format(totals.delta, signed: true)
      let kept = "\(totals.retained) / \(draft.source.count) retained"
      summary.stringValue = "\(kept)   ·   Δ \(delta)\n" + totals.summary(draft.source)
        + "\n\(totals.higher) higher   \(totals.lower) lower   \(draft.excluded.count) excluded"
      let verified = book.estimates?[draft.source.id] == nil ? "Counts matched" : "Saved totals matched"
      summary.toolTip = summary.stringValue + "\n\(draft.source.count) unique pairs · \(verified)"
      summary.setAccessibilityHelp(summary.toolTip)
      pairs.present(sample, draft: displayed(draft), history: book.chart(for: draft.source))
      updateSelection()
      needsLayout = true
    } catch { fail(error) }
  }

  private func pairEvent(_ event: NotebookEvidenceRows.Event) {
    guard let sample, sample.source == book.current?.source else { return }
    switch event {
    case .pick(let id):
      guard sample.rows.contains(where: { $0.id == id }) else { return }
      let visible = pairs.contains(id)
      edit {
        $0.selected = id
        if !visible { $0.filter = .all; $0.topRow = nil }
      }
      if !visible { viewport = EvidenceViewport(); redrawRows() }
      if let draft = book.current { pairs.reflectSelection(draft) }
      updateSelection()
    case .anchor(let id):
      edit { draft in viewport.move(to: id, in: &draft, remembering: rules.rememberFilters) }
    case .filter(let selected):
      viewport.choose(selected)
      edit { $0.filter = rules.rememberFilters ? selected : .all; $0.topRow = nil }
      redrawRows()
    case .chart: showChart(sample)
    case .attach:
      guard let owner, book.current?.selected != nil, flush(), let file = comparisonFile(for: owner) else { return }
      attachSelection?(owner, file)
    }
  }

  private func showChart(_ sample: EvidenceSample, matching revision: UUID? = nil) {
    guard let window, let owner, let store, let read = checkedRead, opened, flush() else { return }
    let epoch = foreground
    do {
      let grant = try access.requireRead()
      try NotebookEvidenceChartPanel.present(in: window, sample: sample, matching: revision,
        read: { try await read(owner, $0) },
        snapshot: { [weak self] in
          guard let self, self.foreground == epoch, self.opened, self.owner == owner,
                self.store?.url == store.url, DraftKeeper.isAllowed else { throw EvidenceError.access }
          _ = try self.access.requireRead(matching: grant)
          try self.reconcile(store.read())
          guard self.book.current?.source == sample.source else { throw EvidenceError.conflict }
          return self.book
        }, save: { [weak self] prior, next in
          guard let self else { throw EvidenceError.access }
          try self.reconcile(store.saveChart(next, replacing: prior))
          self.pairs.updateChart(self.book.chart(for: sample.source))
        })
    } catch { fail(error) }
  }

  private func updateSelection() {
    let selected = book.current?.selected
    exclude.isEnabled = selected.map(pairs.contains) == true
    exclude.title = selected.flatMap { book.current?.excluded.contains($0) } == true ? "Include" : "Exclude"
  }

  private func edit(_ change: (inout EvidenceDraft) -> Void) {
    guard var draft = book.current else { return }
    change(&draft)
    let affectsSend = !book.receipts.isEmpty && !draft.sameMessage(as: book.current)
    let previouslySent = affectsSend && book.matchingReceipt != nil
    do {
      try book.update(draft)
      if affectsSend && (book.matchingReceipt != nil) != previouslySent { refreshHeader() }
      changed()
    } catch { fail(error) }
  }

  func controlTextDidChange(_ notification: Notification) {
    guard let draft = book.current else { return }
    let text = question.stringValue
    guard rules.prepareReply else { question.stringValue = draft.question; return }
    guard text.utf8.count <= 40_960, !text.utf8.contains(0) else {
      question.stringValue = draft.question
      fail(EvidenceError.question)
      return
    }
    edit { $0.question = text }
  }

  private func toggleExcluded() {
    guard let draft = book.current, let id = draft.selected else { return }
    if !draft.excluded.contains(id) && draft.excluded.count + 1 == draft.source.count {
      fail(EvidenceError.empty)
      return
    }
    edit { if !$0.excluded.insert(id).inserted { $0.excluded.remove(id) } }
    redrawRows()
  }

  @objc private func selectResult() {
    let index = picker.indexOfSelectedItem
    guard book.sources.indices.contains(index) else { return }
    choose(book.sources[book.sources.count - 1 - index])
  }

  private func choose(_ source: EvidenceSource, copy: EvidenceSample? = nil) {
    let before = book
    do {
      try book.select(source, copying: copy)
      try commit()
      loadCurrent()
    } catch { book = before; refreshHeader(); fail(error) }
  }

  private func compareLatest() {
    guard let latest = book.newest ?? book.latestCompatible, let read = checkedRead, let owner, let draft = book.current,
          let window, window.attachedSheet == nil, let current = sample, compare.isEnabled, flush() else { return }
    guard let grant = try? access.requireRead() else { fail(EvidenceError.access); return }
    let token = foreground
    compare.isEnabled = false
    Task { [weak self] in
      defer { if self?.foreground == token { self?.compare.isEnabled = true } }
      do {
        let next = try await read(owner, latest)
        guard let self, foreground == token, opened, window.attachedSheet == nil, book.current == draft,
              next.source == latest else { return }
        let comparison = try EvidenceVersionReview(book: book, current: current, proposed: next)
        let alert = NotebookEvidenceDisplay.changes(comparison)
        alert.buttons[1].isEnabled = comparison.savedCopy != nil || access.current.preparesComparison
        alert.beginSheetModal(for: window) { [weak self] response in
          guard let self, self.foreground == token, self.owner == owner,
                (try? self.access.requireRead(matching: grant)) != nil,
                response == .alertFirstButtonReturn || response == .alertSecondButtonReturn else { return }
          self.decide(response == .alertFirstButtonReturn ? .keep : .copy, comparison)
        }
      } catch { if self?.foreground == token { self?.fail(error) } }
    }
  }

  private func decide(_ choice: EvidenceVersionReview.Choice, _ comparison: EvidenceVersionReview) {
    guard DraftKeeper.isAllowed, let store, opened, flush() else { return }
    let permission = access.current
    guard permission.readResults, choice != .copy || comparison.savedCopy != nil || permission.prepareReply
    else { fail(EvidenceError.access); return }
    do {
      let disk = try store.read()
      if disk != base {
        let reviewed = disk.drafts[comparison.original.draft.source.id] == comparison.original.draft
          && disk.drafts[comparison.proposed.source.id] == comparison.savedCopy
        try reconcile(disk)
        guard reviewed else { throw EvidenceError.conflict }
      }
      guard flush() else { return }
      let next = try comparison.applying(choice, to: book)
      // Neither branch may overwrite a draft that changed after review.
      if next != base { book = try store.save(next); base = book }
      if choice == .copy { loadCurrent() } else { refreshHeader() }
    } catch {
      refreshHeader()
      fail(error)
    }
  }

  private func showResults() {
    NotebookEvidenceDisplay.results(book, in: more, target: self,
      recovery: #selector(reviewRecovery(_:)), select: #selector(selectFromMenu(_:)))
  }

  @objc private func reviewRecovery(_ item: NSMenuItem) {
    guard let copy = item.representedObject as? EvidenceDraft, let window else { return }
    let token = foreground
    let alert = NotebookEvidenceDisplay.detail(copy.source.label, copy.question)
    alert.addButton(withTitle: "Restore draft")
    alert.addButton(withTitle: "Cancel")
    alert.beginSheetModal(for: window) { [weak self] response in
      guard let self, response == .alertFirstButtonReturn, self.foreground == token else { return }
      let before = self.book
      do {
        try self.book.restore(copy)
        try self.commit()
        self.loadCurrent()
      } catch { self.book = before; self.fail(error) }
    }
  }

  @objc private func selectFromMenu(_ item: NSMenuItem) {
    if let source = item.representedObject as? EvidenceSource { choose(source) }
  }

  private func reviewSend() {
    guard let window, let owner, let draft = book.current else { return }
    if book.pending == nil, let receipt = book.matchingReceipt { presentReceipt(receipt); return }
    guard let grant = try? access.requireRead(), grant.rules.preparesComparison else { fail(EvidenceError.access); return }
    let token = foreground
    do {
      let request: EvidenceRequest
      if let pending = book.pending { request = pending }
      else if let sample { request = try EvidenceRequest(draft: draft, sample: sample) }
      else { throw EvidenceError.unavailable }
      guard question.stringValue.utf8.elementsEqual(draft.question.utf8) else { throw EvidenceError.question }
      let alert = NotebookEvidenceDisplay.review(request, retry: book.pending != nil)
      alert.beginSheetModal(for: window) { [weak self] result in
        guard result == .alertSecondButtonReturn, let self, self.foreground == token,
              self.owner == owner, self.opened, (try? self.access.requireRead(matching: grant)) != nil else { return }
        self.dispatch(owner, request, grant, token)
      }
    } catch { fail(error) }
  }

  private func accept(_ merged: EvidenceBook) {
    let prior = book.current
    book = merged
    guard opened, let prior, let draft = book.current, draft.source == prior.source, draft != prior else { return }
    viewport.retain(prior, after: draft)
    if draft.sameMessage(as: prior) { return }
    if !draft.question.utf8.elementsEqual(question.stringValue.utf8) { question.stringValue = draft.question }
    if sample?.source == draft.source { redrawRows() }
    refreshHeader()
  }

  /// Integrate a concurrent receipt without replacing an in-memory edit or moving the table.
  private func reconcile(_ saved: EvidenceBook) throws {
    guard saved != base else { return }
    let merged = try book.rebased(from: base, onto: saved, keepSelection: opened)
    base = saved
    accept(merged)
    if book == base { saveFailed = false }
    else { changed() }
  }

  private func dispatch(_ target: Destination, _ request: EvidenceRequest, _ grant: NotebookViewAccess.Snapshot, _ token: UUID) {
    guard grant.rules.preparesComparison else { fail(EvidenceError.access); return }
    guard let send, let store, let read = checkedRead, !sending.contains(request.operation),
          !verifying.contains(store.url) else { return }
    guard available?(target) == true else { fail(EvidenceError.offline); return }
    guard flush() else { return }
    let expected = book.estimates?[request.draft.source.id]
    let retrying = book.pending == request
    verifying.insert(store.url)
    refreshHeader()
    Task { [weak self] in
      guard let self else { return }
      var failure: Error?
      defer {
        verifying.remove(store.url)
        sending.remove(request.operation)
        if self.store?.url == store.url {
          refreshHeader()
          if let failure { fail(failure) }
        }
      }
      do {
        // Reading evidence may fail or outlive a thread switch. No new outbox entry exists yet.
        let verified = try await read(target, request.draft.source)
        try expected?.verify(verified)
        _ = try request.replay(on: verified)
        _ = try access.requireRead(matching: grant)
        guard foreground == token, self.store?.url == store.url, self.owner == target, DraftKeeper.isAllowed,
              available?(target) == true else { throw EvidenceError.offline }
        guard flush() else { throw EvidenceError.conflict }
        let lease = try store.claimDelivery()
        defer { try? lease.close() }
        let latest = try store.read()
        if latest != base {
          try reconcile(latest)
          if latest.receipts.contains(where: { $0.request == request }) { return }
          throw EvidenceError.conflict
        }
        if !retrying {
          let before = book
          do {
            try book.reserve(request)
            try commit()
          } catch { book = before; throw error }
        }
        guard book.pending == request else { throw EvidenceError.pending }
        verifying.remove(store.url)
        sending.insert(request.operation)
        refreshHeader()
        let reply = try await send(target, request)
        guard DraftKeeper.isAllowed, let operation = reply["operation"] as? String,
              operation == request.operation, let sequence = strictInt(reply["seq"]),
              let recipient = reply["recipient"] as? String else { throw EvidenceError.pending }
        let saved = try store.acknowledge(request, sequence: sequence, recipient: recipient)
        if self.store?.url == store.url { try reconcile(saved) }
      } catch {
        failure = error
      }
    }
  }

  private func showReceipts() {
    NotebookEvidenceDisplay.history(book, in: history, target: self, select: #selector(openReceipt(_:)))
  }

  @objc private func openReceipt(_ item: NSMenuItem) {
    guard let receipt = item.representedObject as? EvidenceReceipt else { return }
    presentReceipt(receipt)
  }

  private func presentReceipt(_ receipt: EvidenceReceipt) {
    guard let window, window.attachedSheet == nil, let read = checkedRead, let owner, book.receipts.contains(receipt) else { return }
    guard let grant = try? access.requireRead() else { fail(EvidenceError.access); return }
    let token = foreground
    NotebookEvidenceDisplay.present(receipt, answered: replyStatus[receipt.request.operation] == "Answered",
      owner: owner, window: window, read: read,
      active: { [weak self] in
        guard let self, foreground == token, self.owner == owner, DraftKeeper.isAllowed else { return false }
        return (try? access.requireRead(matching: grant)) != nil
      },
      answer: { [weak self] in self?.onAnswer?(receipt.request.operation) },
      open: { [weak self] in self?.choose(receipt.request.draft.source) },
      failed: { [weak self] in self?.fail($0) })
  }
}
#endif
