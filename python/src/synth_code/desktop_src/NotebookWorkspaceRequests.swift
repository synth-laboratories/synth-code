// SUB-867 / SUB-1145. Revision-fenced outline request dispatch and response application.
import AppKit

@MainActor
extension NotebookWorkspace {
  func request(
    _ action: String,
    pageID: String? = nil,
    blockID: String? = nil,
    text: String? = nil,
    suffix: String? = nil,
    navigateTo: String? = nil,
    html: String? = nil
  ) {
    guard let project, let onRequest, !busy else { return }
    if passes(action, pageID: pageID, blockID: blockID, text: text, navigateTo: navigateTo) { return }
    if host != nil, action == "page-from-link", suffix == nil, let blockID, let text {
      pendingLink = NotebookPendingLink(blockID: blockID, token: text, beside: false, creates: false)
      request(action, pageID: pageID, blockID: blockID, text: text, suffix: "beside")
      return
    }
    if ["today", "page", "history"].contains(action), !titleSettled(leavingFor: pageID, block: navigateTo) { return }
    if draftConflict != nil,
      !["page", "today", "history", "search", "links", "backlinks"].contains(action)
    {
      compareDraft()
      return
    }
    if saving.token != nil {
      busy = true
      saving.waiting = { [weak self] in
        self?.request(action, pageID: pageID, blockID: blockID, text: text, suffix: suffix, navigateTo: navigateTo, html: html)
      }
      refreshControls()
      return
    }
    let changes = !Self.reads.contains(action)
    if changes, asksFirst(before: action, note: text, { [weak self] in
      self?.request(action, pageID: pageID, blockID: blockID, text: text, suffix: suffix, navigateTo: navigateTo, html: html)
    }) { return }
    let currentGeneration = generation
    let token = UUID()
    requestToken = token
    busy = true
    // A quick answer needs no word.
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.2) { [weak self] in
      if self?.requestToken == token { self?.status.stringValue = "Working…" }
    }
    refreshControls()
    let actualAction =
      action == "history"
      ? "page"
      : ["undo", "redo"].contains(action) ? "restore" : action
    let change = changes ? UUID().uuidString : nil
    if action == "page-delete" { noteDeletion(of: pageID, change: change) }
    let payload = NotebookRequest(
      action: actualAction,
      project: project,
      projectID: state.projectID,
      revision: state.revision,
      pageID: pageID,
      blockID: blockID,
      text: text,
      suffix: suffix,
      after: revisionMade(by: action),
      change: change,
      asked: ["page", "today"].contains(actualAction) ? unanswered : nil,
      html: html)
    // Found again if the page or the app goes before the answer, so that the line is not written twice.
    let sends = text == editor.string && (action == "append" && state.blockID == nil || action == "edit" && blockID == state.blockID)
    if sends {
      (state.saving, state.savingUnder) = (text, action == "append" ? blockID : nil)
    }
    if let change {
      let moves = ["split", "join"].contains(action) && blockID == state.blockID
      state.sent = NotebookSentChange(
        id: change, action: action, text: sends || moves ? editor.string : nil, into: action == "join" ? suffix : nil,
        note: ["capture", "capture-at"].contains(action) ? text : nil)
      remember()
    }
    onRequest(payload) { [weak self] result in
      DispatchQueue.main.async {
        guard let self, self.generation == currentGeneration,
          self.requestToken == token
        else { return }
        self.requestToken = nil
        self.busy = false
        self.answering = true
        defer { self.answering = false }
        switch result {
        case .failure(let error):
          let inDoubt = changes && NotebookBridge.Failure.isInDoubt(error)
          if changes, !inDoubt { self.state.sent = nil }
          if sends, !inDoubt { self.state.saving = nil }
          if NotebookBridge.Failure.isStale(error), self.sendAgain(after: action, {
            self.request(action, pageID: pageID, blockID: blockID, text: text, suffix: suffix, navigateTo: navigateTo, html: html)
          }) { return }
          if !Self.keepsLine.contains(action) { self.dropLine() }
          self.clearPendingContinuations()
          self.status.stringValue = error.localizedDescription
          self.stepChanged(action, error)
          self.closingTab = nil
          if let host = self.host, action == "page",
            case NotebookBridge.Failure.refused("missing_outline_target") = error
          {
            host.lost(self)
            return
          }
          if case NotebookBridge.Failure.refused("missing_outline_target") = error,
            action == "page", self.response == nil || ["undo", "redo", "page-delete"].contains(self.state.sent?.action ?? "")
          {
            if self.state.dirty { self.putAside(self.state.draft) }
            self.state.blockID = nil
            self.state.original = ""
            self.state.draft = ""
            self.request("today")
            return
          }
          // The person sees the page as it is now before it can be deleted.
          if inDoubt || action == "page-delete" && NotebookBridge.Failure.isStale(error) {
            if self.state.dirty, ["append", "edit", "split", "join"].contains(action) {
              self.saving.failure = error.localizedDescription
              self.saving.last = ProcessInfo.processInfo.systemUptime
            } else {
              self.saving.unmade = error.localizedDescription
            }
            self.reload()
            return
          }
          if self.state.dirty, !["today", "page"].contains(action) {
            if NotebookBridge.Failure.isStale(error) { self.reload(); return }
            if ["append", "edit", "split", "join"].contains(action) {
              self.saving.failure = error.localizedDescription
              self.saving.last = ProcessInfo.processInfo.systemUptime
              self.planSave()
            }
          }
          if action == "today" || action == "page" {
            self.needsLoad = true
            // The page a person chose meanwhile needs this one first, and would ask for it for ever.
            if self.response == nil || pageID == self.state.pageID { self.pendingNavigation = nil }
          }
          if self.state.dirty && self.matches == nil {
            self.refreshOutline(focus: true, scroll: false)
          }
        case .success(let value):
          if changes { self.state.sent = nil }
          self.apply(value, action: action, navigateTo: navigateTo)
        }
        self.refreshControls()
        self.runPostApplyContinuations(after: action)
        self.replayHeldInput()
      }
    }
  }

  /// These change nothing in the project.
  private static let reads: Set<String> = ["today", "page", "history", "search", "links", "backlinks", "complete"]

  /// Whether these are made or not, the person goes on writing in the same line.
  private static let keepsLine: Set<String> = [
    "collapse", "expand", "indent", "outdent", "move", "move-block", "complete", "undo", "redo",
  ]

  func clearPendingContinuations() {
    if titling != nil {
      titling?.waits = false
      pendingNavigation = nil
      pendingToday = false
    }
    pendingQuestionDetails = false
    saving.next = nil
    saving.again = nil
    advanceAfterSave = false
    pendingStep = nil
    readsAfterSave = false
    pendingLink = nil
    pendingSwitch = nil
    pendingMultiSelect = nil
    pendingBulkOps.removeAll()
    pendingBulkFocusBlockID = nil
    preserveSelectionAfterBulk = false
  }

  func runPostApplyContinuations(after action: String) {
    if let again = saving.again, ["today", "page"].contains(action) {
      if draftConflict == nil { again() } else { clearPendingContinuations() }
      return
    }
    saving.again = nil
    let reads = readsAfterSave && ["append", "edit"].contains(action)
    readsAfterSave = false
    if let next = saving.next, ["append", "edit"].contains(action) {
      saving.next = nil
      next()
      return
    }
    if ["append", "edit", "page-from-link"].contains(action), followPendingLink() { return }
    if !pendingBulkOps.isEmpty {
      dispatchNextBulkOp()
      return
    }
    if let focusID = pendingBulkFocusBlockID {
      pendingBulkFocusBlockID = nil
      preserveSelectionAfterBulk = false
      if let block = response?.blocks.first(where: { $0.id == focusID }) {
        activateBlock(block, focus: true, caret: .start)
      }
      return
    }
    if preserveSelectionAfterBulk {
      preserveSelectionAfterBulk = false
      let existing = Set((response?.blocks ?? []).map(\.id))
      selectedBlockIDs = selectedBlockIDs.intersection(existing)
      if isMultiSelect {
        editorScroll.removeFromSuperview()
        refreshOutline(focus: false, scroll: false)
        if mayTakeKeyboard { window?.makeFirstResponder(table) }
        status.stringValue = "\(selectedBlockIDs.count) selected"
        updateCaption()
        refreshControls()
      } else {
        selectedBlockIDs.removeAll()
      }
      return
    }
    if let multi = pendingMultiSelect, ["append", "edit"].contains(action) {
      pendingMultiSelect = nil
      applyMultiSelection(multi)
      return
    }
    if let target = pendingSwitch, ["append", "edit"].contains(action) {
      pendingSwitch = nil
      let focus = pendingSwitchFocus
      switch target {
      case .newBlock:
        append()
      case .block(let id, let caret):
        if let block = response?.blocks.first(where: { $0.id == id }) {
          activateBlock(block, focus: focus, caret: caret)
        }
      }
      return
    }
    if let step = pendingStep, ["append", "edit"].contains(action) {
      pendingStep = nil
      if step == .join { _ = joinAbove() } else { nest(step) }
      return
    }
    if reads { read() }
    if advanceAfterSave && action == "append" {
      advanceAfterSave = false
      append()
    }
    if pendingQuestionDetails && ["append", "edit"].contains(action) {
      pendingQuestionDetails = false
      editQuestionDetails()
    }
    if titling?.waits == true {
      titling?.waits = false
      commitTitle()
      return
    }
    if pendingToday {
      pendingToday = false
      today()
      return
    }
    if pendingQuickCapture && response != nil {
      pendingQuickCapture = false
      quickCapture()
    }
    if let target = pendingNavigation {
      pendingNavigation = nil
      navigate(pageID: target.0, blockID: target.1)
    }
  }

  func visit(_ page: String, block: String?) {
    navigation = Array(navigation.prefix(navigationPosition + 1))
    navigation.append((page, block))
    navigation = Array(navigation.suffix(128))
    navigationPosition = navigation.count - 1
  }

  func showPages(_ value: NotebookResponse) {
    let wasUpdating = updating
    updating = true
    defer { updating = wasUpdating }
    projectTitle.stringValue = value.projectTitle ?? "Notebook"
    pagesButton.removeAllItems()
    for page in value.pages ?? [] {
      let item = NSMenuItem(title: NotebookDay.shown(page.title, .short), action: nil, keyEquivalent: "")
      item.representedObject = page.id
      pagesButton.menu?.addItem(item)
    }
    pageTable.reloadData()
    if let index = (value.pages ?? []).firstIndex(where: { $0.id == value.pageID }) {
      pagesButton.selectItem(at: index)
      pageTable.selectRowIndexes(IndexSet(integer: index), byExtendingSelection: false)
    } else {
      pageTable.deselectAll(nil)
    }
    refreshHeading()
    markPlace()
  }

  private func apply(_ value: NotebookResponse, action: String, navigateTo: String?) {
    if let expected = state.projectID, expected != value.projectID {
      response = nil
      status.stringValue = "Notebook identity changed"
      return
    }
    if let host, value.pageID != state.pageID {
      recordStep(action, from: state.revision, to: value.revision, on: state.pageID, next: value.pageID)
      host.lost(self)
      host.reload()
      return
    }
    if action == "complete" {
      guard value.revision == state.revision else {
        status.stringValue = "Notebook changed on disk"
        return
      }
      status.stringValue = ""
      refreshControls()
      guard let results = value.matches, !results.isEmpty else {
        status.stringValue = "No matching references"
        return
      }
      showCompletions(results)
      return
    }
    if ["search", "links", "backlinks"].contains(action) {
      selectedBlockIDs.removeAll()
      endTitle()
      matches = value.matches ?? []
      resultsTitle = Self.resultsTitle(action, query: search.stringValue)
      if action == "search", state.dirty, !search.stringValue.isEmpty {
        let query = search.stringValue
        if state.draft.localizedCaseInsensitiveContains(query) {
          matches?.insert(
            NotebookMatch(
              pageID: state.pageID ?? "",
              blockID: state.blockID,
              title: "Unsubmitted draft",
              excerpt: String(state.draft.prefix(240)),
              state: "draft"),
            at: 0)
        }
      }
      updating = true
      table.reloadData()
      if matches?.isEmpty == false {
        table.selectRowIndexes(IndexSet(integer: 0), byExtendingSelection: false)
        table.scrollRowToVisible(0)
      } else {
        table.deselectAll(nil)
      }
      updating = false
      if !talking { window?.makeFirstResponder(table) }
      status.stringValue = ""
      refreshHeading()
      markPlace()
      updateTabs()
      updateCaption()
      needsLayout = true
      return
    }
    updating = true
    // The first line of a day makes the page of that day, which is the page already open.
    let turned = state.pageID != value.pageID && !["append", "capture", "capture-at", "template"].contains(action)
    let (before, left) = (state.revision, state.pageID)
    if ["today", "page"].contains(action) { settleSave(value) }
    switchPage(value, action: action)
    // The page that was left with a save in doubt says here whether it was written.
    if ["today", "page"].contains(action) { settleSave(value) }
    closingTab = nil
    let hadDraft = state.dirty
    let open = state.blockID
    let mutation = [
      "append", "edit", "promote", "split", "indent", "outdent", "page-create", "page-from-link",
      "page-rename", "collapse", "expand", "merge", "join", "paste", "move", "move-block", "delete",
      "bulk-indent", "bulk-outdent", "bulk-delete", "bulk-move", "question-details", "capture", "undo", "redo",
      "template", "page-delete", "page-restore", "capture-at",
    ].contains(action)
    let latest = value.blocks.first(where: { $0.id == state.blockID })
    let comparing =
      hadDraft && (!mutation || turned || action == "capture") && state.blockID != nil
      && state.revision != value.revision && latest?.text != state.original && latest?.text != state.draft
    draftConflict = comparing ? value : nil
    if !comparing, !mutation, let target = navigateTo, hadDraft, target != state.blockID {
      openBeside(pageID: value.pageID ?? "", blockID: target)
    }
    if action == "capture" { state.captureDraft = nil }
    if action == "question-details" { state.questionDraft = nil }
    if mutation { recordStep(action, from: before, to: value.revision, on: left, next: value.pageID) }
    if let page = value.pageID, action != "history", action != "capture",
      navigationPosition < 0 || navigation[navigationPosition].0 != page || navigateTo != nil
    {
      visit(page, block: navigateTo)
    }
    if state.pageID != value.pageID {
      zoomID = nil
      selectedBlockIDs.removeAll()
    }
    if !preserveSelectionAfterBulk && pendingBulkOps.isEmpty {
      selectedBlockIDs.removeAll()
    } else {
      let existing = Set(value.blocks.map(\.id))
      selectedBlockIDs = selectedBlockIDs.intersection(existing)
    }
    updating = true
    // A name is typed while the text of the page before it is still being saved or read again.
    let titled = turned || ["page-create", "page-rename"].contains(action) ? titling : nil
    if titled != nil { endTitle() }
    response = value
    matches = nil
    showPages(value)
    updating = true
    state.projectID = value.projectID
    if !comparing { state.revision = value.revision }
    state.pageID = value.pageID
    if action == "append" { state.blockID = value.focusBlockID ?? value.blocks.last?.id }
    // The block a person writes in keeps its caret when it is nested or restored.
    if let focus = value.focusBlockID, focus != state.blockID, action != "capture" || !hadDraft {
      state.blockID = focus
      let text = value.blocks.first(where: { $0.id == focus })?.text ?? ""
      state.selectionLocation = action == "join" ? (text as NSString).length - (editor.string as NSString).length : 0
      state.selectionLength = 0
    }
    if let navigateTo, !hadDraft {
      state.blockID = navigateTo
      zoomID = nil
    }
    revealed = []
    if let block = state.blockID {
      let parents = Dictionary(uniqueKeysWithValues: value.blocks.map { ($0.id, $0.parentID) })
      var cursor: String? = parents[block] ?? nil
      while let id = cursor, revealed.insert(id).inserted {
        cursor = parents[id] ?? nil
      }
    }
    let selected = value.blocks.first { $0.id == state.blockID }
    if mutation, state.saving != nil || saving.failure != nil {
      state.saving = nil
      saving.failure = nil
    }
    // A page that is read again with the same text leaves the text, and the undo of it, alone.
    let same = !mutation && !turned && selected?.id == open && selected?.text == editor.string
    if same { state.original = editor.string }
    if !same, !hadDraft || (mutation && !turned && action != "capture") {
      state.blockID = selected?.id
      state.original = selected?.text ?? ""
      state.draft = state.original
      editor.string = state.draft
    }
    // Another page is read first. Its new line, and a draft left there, take the keyboard at once.
    let held = window?.firstResponder === editor
    let reads = turned && state.blockID != nil && !state.dirty
    let named = titled != nil && (action == "page-create" || titled?.fromEditor == true)
    let shouldFocusEditor = !isMultiSelect && !reads
      && (["split", "indent", "outdent", "join", "template"].contains(action) || held || named || turned && action == "page-from-link")
    if turned { saving.failure = nil }
    if reads { writing = false }
    refreshOutline(focus: shouldFocusEditor)
    if !shouldFocusEditor, mayTakeKeyboard, reads && held || titled != nil { window?.makeFirstResponder(table) }
    updateCaption()
    restoreSelection()
    if !mutation && navigateTo == nil { restoreOutlineOffset() }
    updating = false
    status.stringValue =
      comparing ? "Block changed · Compare draft" : unread ? "Saved view state unreadable · Kept aside" : saving.unmade ?? (mutation && readsAfterSave ? "Saved" : "")
    saving.unmade = nil
    unread = unread && comparing
    remember()
    // A draft that was left in its tab, or by the last run of the app, is saved like one just written.
    if hadDraft { planSave() }
    if readyProjectID != value.projectID, let project {
      readyProjectID = value.projectID
      onProjectReady?(project, value.projectID)
      restoreBeside()
    }
  }
}
