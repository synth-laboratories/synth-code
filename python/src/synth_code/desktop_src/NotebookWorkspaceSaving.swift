// SUB-868. How the open block's text reaches the project: after a pause, before a step that needs it, and on leaving.
import AppKit

struct NotebookAfterWord: Equatable {
  var saves = false, reads = false
}

/// A change that is sent again and again, because another program wrote each time before it came.
struct NotebookTries {
  let since: TimeInterval
  /// What the page was read as when the change was refused last.
  var revision: String?
  var count = 0

  /// The first try is at once.
  var pause: TimeInterval { count < 2 ? 0 : min(0.5, 0.05 * pow(2, Double(min(count, 8) - 2))) }
}

struct NotebookSaving {
  var pace = NotebookSavePace()
  var timer: DispatchWorkItem?
  /// Names the save that runs while the person writes on.
  var token: UUID?
  var last: TimeInterval = 0
  /// The block whose pauses are one step for undo.
  var stretch: String?
  /// How often this stretch was saved.
  var saves = 0
  /// What waits for the running save.
  var waiting: (() -> Void)?
  /// What the person asked for that needs the text saved.
  var next: (() -> Void)?
  /// Sends a change once more, after another writer changed the project first.
  var again: (() -> Void)? { didSet { if again == nil { (redo, tries, asked) = (nil, nil, nil) } } }
  var tries: NotebookTries?
  /// The action of what waits for the running save, or is sent once more.
  var asked: String?
  /// A split or a join without an answer. The page is read to find out where the held keys belong.
  var doubt: String?
  /// The line that the held keys are for was not made. They and the next ones stay together, and go into no other line.
  /// It says why.
  var stray: String?
  var strays: Bool { stray != nil }
  /// What the page says for a moment.
  var notice: String?
  /// When that ends.
  var noticeEnd: TimeInterval = 0
  /// Makes the change that runs anew from the page as it is then, where its text may be an older one.
  var redo: (() -> Void)?
  /// The last dropped words that the store has, though their answer was lost.
  var dropped: String?
  /// The request that runs reads the open page again, and nobody asked for another one.
  var rereads = false
  /// While what waited is made: where in the queue it goes if it has to wait once more.
  var replaying: Int?
  /// What waits until the input method has finished a word.
  var afterWord = NotebookAfterWord()
  /// Why the text is not in the project. It stays until a save succeeds.
  var failure: String?
  /// Why a change other than a text may not be made. The page says so when it was not.
  var unmade: String?
}

@MainActor
extension NotebookWorkspace {
  /// The open block's text needs a decision or another try. Otherwise it is saved by itself.
  var needsHand: Bool { draftConflict != nil || state.dirty && saving.failure != nil }

  func observeLeaving() {
    let center = NotificationCenter.default
    center.addObserver(self, selector: #selector(windowLeft(_:)), name: NSWindow.didResignKeyNotification, object: nil)
    center.addObserver(self, selector: #selector(appEnds), name: NSApplication.willTerminateNotification, object: nil)
  }

  @objc private func windowLeft(_ notification: Notification) {
    if notification.object as? NSWindow === window { saveDraft() }
  }

  @objc private func appEnds() {
    let end = Date(timeIntervalSinceNow: saving.pace.quitting)
    func wait(_ busy: () -> Bool) {
      while busy(), Date() < end { RunLoop.current.run(mode: .default, before: Date(timeIntervalSinceNow: 0.02)) }
    }
    wait { self.busy }
    saveDraft()
    wait { self.saving.token != nil }
  }

  /// Writes the open block as it stands, and the outline waits for it. A new line becomes the last block shown.
  func sendDraft() {
    // Half a word is not sent. The keyboard went elsewhere, or the word ends soon.
    if window?.firstResponder !== editor { editor.finishWord() }
    if editor.hasMarkedText() { saving.afterWord.saves = true; return }
    if saving.token != nil {
      busy = true
      saving.asked = "edit"
      saving.waiting = { [weak self] in self?.sendDraft() }
      refreshControls()
      return
    }
    // A save that never answered may have been written. The page says so before another one is sent.
    if state.saving != nil || state.sent != nil, saving.again == nil {
      let action = state.blockID == nil ? "append" : "edit"
      saving.again = { [weak self] in
        guard let self else { return }
        self.saving.again = nil
        self.state.sent = nil
        if self.state.dirty { self.sendDraft() } else { self.runPostApplyContinuations(after: action) }
      }
      reload()
      return
    }
    request(
      state.blockID == nil ? "append" : "edit",
      pageID: state.pageID,
      blockID: state.blockID ?? zoomID,
      text: editor.string)
  }

  /// Does NEXT when the open block is saved. If that fails the person stays, and the reason is shown.
  func afterSave(_ next: @escaping () -> Void) {
    guard state.dirty else { next(); return }
    if draftConflict != nil { compareDraft(); return }
    guard !busy, onRequest != nil else { return }
    saving.next = next
    sendDraft()
  }

  /// True when the page can be left now. Otherwise the text is saved first and AGAIN is called. A text that could not
  /// be saved stays in its tab, so it never keeps a person on a page.
  func settled(_ again: @escaping () -> Void) -> Bool {
    guard state.dirty, draftConflict == nil, saving.failure == nil else { return true }
    afterSave(again)
    return false
  }

  func planSave() {
    saving.timer?.cancel()
    guard state.dirty, response != nil else { return }
    let goesOn = saving.stretch != nil && saving.stretch == state.blockID
    let wait = saving.pace.wait(
      saves: saving.failure != nil ? 1 : goesOn ? saving.saves : 0, last: saving.last,
      now: ProcessInfo.processInfo.systemUptime)
    let work = DispatchWorkItem { [weak self] in self?.saveDraft() }
    saving.timer = work
    DispatchQueue.main.asyncAfter(deadline: .now() + wait, execute: work)
  }

  /// Saves while the person writes on. The caret, the view and the undo of typing stay as they are.
  func saveDraft() {
    saving.timer?.cancel()
    guard let project, let onRequest, saving.token == nil, state.dirty, response != nil, draftConflict == nil
    else { return }
    guard !busy, !editor.hasMarkedText() else { planSave(); return }
    if state.saving != nil || state.sent != nil { reload(); return }
    let (text, line, token, open) = (editor.string, state.blockID, UUID(), generation)
    saving.token = token
    saving.last = ProcessInfo.processInfo.systemUptime
    (state.saving, state.savingUnder) = (text, state.blockID == nil ? zoomID : nil)
    let sent = NotebookSentChange(id: UUID().uuidString, action: state.blockID == nil ? "append" : "edit", text: text, into: nil)
    state.sent = sent
    remember()
    lineSent()
    let origins = lineOrigins()
    onRequest(NotebookRequest(
      action: state.blockID == nil ? "append" : "edit", project: project, projectID: state.projectID,
      revision: state.revision, pageID: state.pageID, blockID: state.blockID ?? zoomID, text: text,
      change: sent.id, copied: origins.copied, typed: origins.typed)
    ) { [weak self] result in
      DispatchQueue.main.async {
        guard let self, self.generation == open, self.saving.token == token else { return }
        self.saving.token = nil
        self.busy = false
        switch result {
        case .success(let value):
          if self.state.blockID == line { self.keep(value, text: text) } else {
            // Another line is open. The answer is not about it.
            (self.state.saving, self.state.sent) = (nil, nil)
            self.reload()
          }
        case .failure(let error): self.keepDraft(error)
        }
        self.refreshControls()
        if let waiting = self.saving.waiting {
          self.saving.waiting = nil
          waiting()
        }
        self.replayHeldInput()
        self.planSave()
        if self.window?.firstResponder !== self.editor { self.read() }
      }
    }
  }

  private func keep(_ value: NotebookResponse, text: String) {
    guard value.projectID == state.projectID else {
      response = nil
      status.stringValue = "Notebook identity changed"
      return
    }
    let fresh = state.blockID == nil
    if let prior = state.revision, prior != value.revision {
      steps.add(from: prior, to: value.revision, on: [state.pageID, value.pageID],
        continues: !fresh && saving.stretch == state.blockID)
    }
    let (rows, sources, pages) = (response?.blocks ?? [], references, response?.pages)
    if fresh, state.pageID == nil { switchPage(value, action: "append") }
    (state.saving, state.sent) = (nil, nil)
    state.original = text
    state.revision = value.revision
    state.pageID = value.pageID
    if fresh { state.blockID = value.focusBlockID }
    saving.saves = fresh || saving.stretch != state.blockID ? 1 : saving.saves + 1
    saving.stretch = state.blockID
    saving.failure = nil
    response = value
    lineKept(text)
    if pages != value.pages { showPages(value) }
    if navigationPosition < 0, let page = value.pageID { visit(page, block: nil) }
    let others = { (blocks: [NotebookBlock]) in blocks.filter { $0.id != self.state.blockID } }
    if fresh || others(rows) != others(value.blocks) || sources != references { redrawRows() } else { refreshOpenMark() }
    updateCaption()
    remember()
  }

  /// The text stays where it is. A save without an answer may have been written, so the page is read before another.
  private func keepDraft(_ error: Error) {
    if NotebookBridge.Failure.isStale(error), let waiting = saving.waiting {
      // What waited for this save is done on the page as it is now.
      (state.saving, state.sent, saving.waiting) = (nil, nil, nil)
      saving.again = { [weak self] in
        self?.saving.again = nil
        waiting()
      }
      reload()
      return
    }
    // The step that waited for this save is not made, and what was typed after it has no line.
    if saving.waiting != nil, !keysStay(after: saving.asked) { dropLine() }
    if NotebookBridge.Failure.isUnknownCopy(error), disownCopies() {
      (state.saving, state.sent) = (nil, nil)
      return
    }
    saving.waiting = nil
    clearPendingContinuations()
    if NotebookBridge.Failure.isStale(error) {
      (state.saving, state.sent) = (nil, nil)
      reload()
    } else {
      saving.failure = error.localizedDescription
      if NotebookBridge.Failure.isInDoubt(error) { reload() } else { (state.saving, state.sent) = (nil, nil) }
    }
  }

  /// An agent wrote to the project in between. The page is read, and the person's change is made on it. That goes on as
  /// long as the notebook has a new revision each time, for a while.
  func sendAgain(after action: String, _ change: @escaping () -> Void) -> Bool {
    guard ["append", "edit", "link-new-page", "split", "join", "capture", "capture-at", "page-restore"].contains(action) else { return false }
    let now = ProcessInfo.processInfo.systemUptime
    var tries = saving.tries ?? NotebookTries(since: now)
    if tries.count > 0, tries.revision == state.revision || now - tries.since > saving.pace.again { return false }
    tries.revision = state.revision
    tries.count += 1
    saving.again = saving.redo ?? onPageAsRead(action, change)
    (saving.tries, saving.asked) = (tries, action)
    guard tries.pause > 0 else { reload(); return true }
    // The line stays locked in the pause, and the keys go on waiting.
    busy = true
    refreshControls()
    let open = generation
    DispatchQueue.main.asyncAfter(deadline: .now() + tries.pause) { [weak self] in
      guard let self, self.generation == open, self.saving.tries?.count == tries.count else { return }
      self.busy = false
      self.reload()
    }
    return true
  }

  /// CHANGE for a page that is read again first. Where the line has other words then, the step is made on those.
  private func onPageAsRead(_ action: String, _ change: @escaping () -> Void) -> () -> Void {
    let (line, text, caret) = (state.blockID, editor.string, editor.selectedRange().location)
    let row = visibleBlocks.firstIndex { $0.id == line } ?? 0
    let above = row > 0 ? visibleBlocks[row - 1].id : nil
    let writes = ["edit", "link-new-page", "split", "join"].contains(action)
    return { [weak self] in
      guard let self else { return }
      if ["append", "capture", "capture-at", "page-restore"].contains(action) || self.state.blockID == line && (!writes || self.editor.string == text) { change(); return }
      self.remake(action, line: line, above: above, atStart: caret == 0, atEnd: caret == (text as NSString).length)
    }
  }

  /// The line has other words now, and the person had none unsaved in it. The step is made on the new words.
  private func remake(_ action: String, line: String?, above: String?, atStart: Bool, atEnd: Bool) {
    let (page, text) = (state.pageID, editor.string)
    guard line != nil, state.blockID == line else { changedMeanwhile(); return }
    switch action {
    case "edit": request(action, pageID: page, blockID: line, text: text)
    case "join": request(action, pageID: page, blockID: line, text: text, suffix: above)
    case "split" where atEnd: request(action, pageID: page, blockID: line, text: text, suffix: "")
    case "split" where atStart: request(action, pageID: page, blockID: line, text: "", suffix: text)
    default:
      clearPendingContinuations()
      stray("Block changed")
    }
  }

  /// What the person pressed no longer fits the line, so nothing is written.
  func changedMeanwhile() {
    dropLine()
    clearPendingContinuations()
    status.stringValue = "Block changed"
  }

  func reload() {
    request(state.pageID == nil ? "today" : "page", pageID: state.pageID)
  }

  /// The names of the changes that this page and its tabs have no answer to.
  var unanswered: String? {
    let names = Set(([state.sent] + (state.tabs ?? []).map(\.sent)).compactMap { $0?.id })
    return names.isEmpty ? nil : names.sorted().prefix(64).joined(separator: ",")
  }

  /// A change whose answer was lost is found out about before ACTION is sent. CHANGE sends it, on the page as it is then.
  /// The same words dropped again are the same try. NOTE holds them.
  func asksFirst(before action: String, note: String? = nil, _ change: @escaping () -> Void) -> Bool {
    guard state.sent != nil else { return false }
    let again = onPageAsRead(action, change)
    let tried = action == "capture" && state.captureDraft != nil && state.captureDraft == state.sent?.note
    let dropped = action == "capture-at" && state.sent?.action == action && state.sent?.note == note ? state.sent?.id : nil
    saving.again = { [weak self] in
      self?.saving.again = nil
      self?.state.sent = nil
      if let dropped, self?.saving.dropped == dropped { return }
      // The same note is not made twice. Its text is gone from here when the store has it.
      if tried, self?.state.captureDraft == nil { return }
      again()
    }
    reload()
    return true
  }

  /// Finds out from the store whether the change that never answered was made.
  func settleSave(_ value: NotebookResponse) {
    guard state.sent != nil || state.saving != nil,
      state.pageID == nil ? value.today != false : value.pageID == state.pageID else { return }
    let sent = state.sent
    state.sent = nil
    if let sent, let outcome = value.outcomes?.first(where: { $0.id == sent.id }) {
      state.saving = nil
      if outcome.made { settle(sent, outcome, value) }
    } else {
      settleByText(value)
    }
  }

  /// SENT was made. It is a step for undo like any other, and the open line is where it would be with the answer.
  private func settle(_ sent: NotebookSentChange, _ outcome: NotebookOutcome, _ value: NotebookResponse) {
    let page = state.pageID
    if page == nil, value.pageID != nil {
      switchPage(value, action: "append")
      state.pageID = value.pageID
    }
    if let revision = outcome.revision { recordStep(sent.action, from: outcome.before, to: revision, on: page, next: state.pageID) }
    (saving.failure, saving.unmade) = (nil, nil)
    if sent.action == "capture", sent.note == nil || sent.note == state.captureDraft { state.captureDraft = nil }
    if sent.action == "question-details" { state.questionDraft = nil }
    if sent.action == "capture-at" { saving.dropped = sent.id }
    guard let text = sent.text else { return }
    // Words written after it stay a draft against what was sent.
    state.original = text
    let line = switch sent.action {
    case "append": outcome.addedBlockID
    case "split" where state.draft == text: outcome.addedBlockID
    case "join" where state.draft == text: sent.into
    default: state.blockID
    }
    if line != state.blockID, sent.action != "append" {
      let end = (value.blocks.first { $0.id == line }?.text ?? "") as NSString
      state.selectionLocation = sent.action == "join" ? max(0, end.length - (text as NSString).length) : 0
      state.selectionLength = 0
    }
    state.blockID = line
  }

  /// A save of an earlier version has no name, and a store that lost its record cannot say. The words are compared.
  private func settleByText(_ value: NotebookResponse) {
    guard let sent = state.saving else { return }
    state.saving = nil
    let written = state.blockID == nil
      ? value.blocks.last { $0.parentID == state.savingUnder } : value.blocks.first { $0.id == state.blockID }
    guard let written, written.text == sent, value.revision != state.revision else { return }
    if state.pageID == nil {
      switchPage(value, action: "append")
      state.pageID = value.pageID
    }
    state.blockID = written.id
    state.original = sent
    saving.failure = nil
  }

  /// The line over the page while a text is not saved. Writing itself needs no word.
  func showSaveState() {
    // The reason is for the text that was not saved. The next text has none yet.
    if !state.dirty { saving.failure = nil }
    if let failure = saving.failure, state.dirty {
      status.stringValue = "Not saved · " + failure
    } else if status.stringValue.hasPrefix("Not saved · ") || state.dirty && status.stringValue == "Saved" {
      status.stringValue = ""
    }
    if let notice = saving.notice, status.stringValue.isEmpty { status.stringValue = notice }
  }
}
