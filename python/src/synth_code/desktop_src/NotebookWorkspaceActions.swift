// SUB-867 through SUB-869, SUB-1145. Notebook navigation, non-blocking prompts, and edit commands.
import AppKit

@MainActor
extension NotebookWorkspace {
  @objc func modeControlChanged() {
    guard NotebookMode.allCases.indices.contains(modes.selectedSegment) else { return }
    choose(NotebookMode.allCases[modes.selectedSegment])
  }

  /// The person asks for a view. Agents is the way back to the thread, also from the Manager.
  func choose(_ view: NotebookMode) {
    setMode(view)
    if view == .agents { onAgentsChosen?() }
  }

  @objc func openProject() { onChooseProject?() }
  @objc func createProject() { onCreateProject?() }
  @objc func toggleInspector() { setInspectorVisible(!inspectorVisible) }
  @objc func ask() {
    if (host ?? self).onAddToChat != nil { addToChat(); return }
    takeInHand()
    afterSave { [weak self] in self?.onResearchAction?("ask", self?.ownSelection) }
  }

  func restoreSelection() {
    let count = (editor.string as NSString).length
    let location = min(count, max(0, state.selectionLocation))
    editor.setSelectedRange(
      NSRange(
        location: location,
        length: min(count - location, max(0, state.selectionLength))))
    editorScroll.contentView.scroll(to: NSPoint(x: 0, y: max(0, state.editorOffset)))
  }

  @objc func selectPage() {
    guard let title = pagesButton.selectedItem?.representedObject as? String else { return }
    navigate(pageID: title)
  }

  @objc func newPage() {
    saveDraft()
    beginTitle(.newPage)
  }

  func renamePage() {
    guard let pageID = state.pageID else { return }
    afterSave { [weak self] in self?.beginTitle(.rename(pageID: pageID)) }
  }

  func confirmDeleteBlocks(_ blockIDs: [String]) {
    guard !busy, !state.dirty, !blockIDs.isEmpty else { return }
    let title =
      blockIDs.count == 1
      ? "Delete block and subblocks?"
      : "Delete \(blockIDs.count) blocks?"
    let controller = NotebookConfirmPromptController(
      title: title,
      confirmTitle: "Delete",
      onConfirm: { [weak self] in
        guard let self else { return }
        self.dismissPrompts()
        if blockIDs.count == 1 {
          self.request("delete", pageID: self.state.pageID, blockID: blockIDs[0])
        } else if let encoded = Self.encodeBlockIDs(blockIDs) {
          self.runBulkOps(
            [NotebookBulkOp(action: "bulk-delete", blockID: nil, text: encoded)],
            keepSelection: false)
        }
      },
      onCancel: { [weak self] in
        self?.dismissPrompts()
      })
    presentPopoverPrompt(controller, anchor: moreButton)
  }

  @objc func goBack() {
    if matches != nil { clearResults(); return }
    guard navigationPosition > 0, !busy, settled({ [weak self] in self?.goBack() }) else { return }
    navigationPosition -= 1
    let target = navigation[navigationPosition]
    request("history", pageID: target.0, navigateTo: target.1)
  }

  @objc func goForward() {
    guard navigationPosition + 1 < navigation.count, !busy, settled({ [weak self] in self?.goForward() })
    else { return }
    navigationPosition += 1
    let target = navigation[navigationPosition]
    request("history", pageID: target.0, navigateTo: target.1)
  }

  @objc func openBlock() {
    if matches != nil {
      openMatch(table.selectedRow, beside: NSApp.currentEvent?.modifierFlags.contains(.shift) == true)
      return
    }
    guard !isMultiSelect, let block = state.blockID, matches == nil else { return }
    zoom(to: zoomID == block ? nil : block)
  }

  func promptSearch() {
    guard response != nil else { return }
    if !search.isHidden {
      window?.makeFirstResponder(search)
      return
    }
    let controller = NotebookTextPromptController(
      title: "Search notebook",
      initialValue: search.stringValue,
      placeholder: "Query",
      accessibilityLabel: "Search notebook",
      confirmTitle: "Search",
      width: 268,
      onSubmit: { [weak self] value in
        guard let self else { return }
        self.dismissPrompts()
        self.search.stringValue = value
        self.request("search", text: value)
      },
      onCancel: { [weak self] in
        self?.dismissPrompts()
      })
    presentPopoverPrompt(controller, anchor: moreButton)
  }

  func clearResults() {
    matches = nil
    search.stringValue = ""
    refreshHeading()
    markPlace()
    updateTabs()
    updateCaption()
    needsLayout = true
    refreshOutline(focus: true)
    status.stringValue = ""
    refreshControls()
    catchUp()
  }

  private func completionContext() -> (String, String, NSRange)? {
    let selection = editor.selectedRange()
    guard let at = Range(selection, in: editor.string) else { return nil }
    let preceding = String(editor.string[..<at.lowerBound])
    var best: (String, String, Int)?
    for (marker, kind, closing) in [("[[", "page", "]]"), ("((", "block", "))"), ("@", "reference", "")] {
      guard let markerRange = preceding.range(of: marker, options: .backwards) else { continue }
      let query = String(preceding[markerRange.upperBound...])
      if query.contains("\n") || (!closing.isEmpty && query.contains(closing)) { continue }
      let anchor = (preceding[..<markerRange.lowerBound] as NSString).length
      if let previous = best, anchor <= previous.2 { continue }
      best = (query, kind, anchor)
    }
    if let best {
      return (
        best.0, best.1,
        NSRange(location: best.2, length: selection.location - best.2 + selection.length)
      )
    }
    let word = preceding.split(whereSeparator: { $0.isWhitespace }).last.map(String.init) ?? ""
    let length = (word as NSString).length
    return (
      word, "reference", NSRange(location: selection.location - length, length: selection.length + length)
    )
  }

  /// A step in the typing of the open block, before a step in the saved outline.
  func undoTyping(_ possible: KeyPath<UndoManager, Bool>, _ step: (UndoManager) -> () -> Void) -> Bool {
    guard window?.firstResponder === editor, !editor.hasMarkedText() else { return false }
    // A step that waits is not passed over for one of the page.
    if editor.typing.waits { return true }
    guard editor.typing[keyPath: possible] else { return false }
    step(editor.typing)()
    return true
  }

  func completeReference() {
    guard let (query, kind, _) = completionContext() else { return }
    request("complete", text: query, suffix: kind)
  }

  func showCompletions(_ matches: [NotebookMatch]) {
    completionMatches = matches
    let menu = NSMenu()
    for (index, match) in matches.enumerated() {
      let item = NSMenuItem(
        title: match.title + " · " + match.excerpt.prefix(72),
        action: #selector(insertCompletion(_:)), keyEquivalent: "")
      item.target = self
      item.tag = index
      menu.addItem(item)
    }
    open(menu, by: NSRect(x: 8, y: editor.bounds.maxY - 40, width: 0, height: 24), in: editor)
  }

  @objc func insertCompletion(_ sender: NSMenuItem) {
    guard completionMatches.indices.contains(sender.tag) else { return }
    let match = completionMatches[sender.tag]
    let token =
      match.blockID.map { "((" + $0 + "))" } ?? "[[" + match.title + "|" + match.pageID + "]]"
    guard let (_, _, range) = completionContext(), let at = Range(range, in: editor.string) else {
      return
    }
    if let block = match.blockID { editor.learn([block: match.excerpt]) }
    let insideEmbed = editor.string[..<at.lowerBound].hasSuffix("{{embed: ")
    editor.insertText(token + (insideEmbed ? "}}" : ""), replacementRange: range)
  }

  func refreshControls() {
    let available = response != nil && !busy
    todayButton.isEnabled = project != nil && !busy
    search.isEnabled = available
    enableTable(available && (draftConflict == nil || matches != nil))
    appendButton.isEnabled = available && draftConflict == nil && titling == nil
    pagesButton.isEnabled = available
    pageTable.isEnabled = available
    newPageButton.isEnabled = available && draftConflict == nil
    askButton.isEnabled = available && (offersLine || offersChat)
    moreButton.isEnabled = available && titling == nil
    table.selectionHighlightStyle = matches == nil ? .none : .regular
    backButton.isEnabled = available && (matches != nil || navigationPosition > 0)
    backButton.setAccessibilityLabel(matches == nil ? "Previous notebook page" : "Close results")
    forwardButton.isEnabled = available && navigationPosition + 1 < navigation.count
    // A word that was begun before is finished in its place.
    editor.isEditable = response != nil && matches == nil && !isMultiSelect
      && (!busy && !saving.strays || editor.hasMarkedText())
    status.lineBreakMode = saving.strays ? .byTruncatingMiddle : .byTruncatingTail
    saveButton.title = draftConflict != nil ? "Compare" : saving.failure != nil ? "Retry" : "Save"
    saveButton.setAccessibilityLabel(draftConflict == nil ? "Save block" : "Compare draft")
    saveButton.isEnabled = available && state.dirty
    promoteButton.isEnabled = available && draftConflict == nil && offersLine
    captureButton.isEnabled = project != nil && !busy && draftConflict == nil
    discardButton.isEnabled = !busy && state.dirty
    refreshTools()
    if project == nil {
      status.stringValue = "No notebook selected"
    } else if matches == nil, !busy, draftConflict == nil, !isMultiSelect {
      showSaveState()
    }
  }
}
