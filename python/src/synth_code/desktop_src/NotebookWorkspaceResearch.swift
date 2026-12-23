// SUB-867 through SUB-869, SUB-1145. Local research controls, non-blocking prompts, and beside navigation.
import AppKit

@MainActor
extension NotebookWorkspace {
  @objc func today() {
    guard !busy, !editor.hasMarkedText(), settled({ [weak self] in self?.today() }) else { return }
    request("today")
  }

  func getInspector() -> NSView? { inspectorView }

  func switchMode(_ raw: String) {
    guard let mode = NotebookMode(rawValue: raw.lowercased()) else { return }
    setMode(mode)
  }

  func setPendingCount(_ count: Int) {
    inboxButton.waiting = max(0, count)
  }

  func showNotice(_ message: String) {
    status.stringValue = message
    needsLayout = true  // A narrow window gives an empty status no room.
  }

  @objc func openInbox() { onResearchAction?("inbox", currentSelection) }

  func openBeside(pageID: String, blockID: String? = nil) {
    guard !busy, project != nil else { return }
    request("beside", pageID: pageID, navigateTo: blockID)
  }

  func closeBeside() {
    besideView.isHidden = true
    state.beside = nil
    needsLayout = true
    remember()
  }

  @objc func quickCapture() {
    guard project != nil, !busy else { return }
    guard response != nil else {
      pendingQuickCapture = true
      setMode(.notebook)
      return
    }
    let currentPageID = state.pageID
    let controller = NotebookTextPromptController(
      title: "Capture to Today",
      initialValue: state.captureDraft ?? "",
      placeholder: "Research note",
      accessibilityLabel: "Daily note",
      confirmTitle: "Capture",
      width: 340,
      onSubmit: { [weak self] value in
        guard let self else { return }
        self.dismissPrompts()
        self.state.captureDraft = value
        self.remember()
        self.request("capture", pageID: currentPageID, text: value)
      },
      onCancel: { [weak self] in
        self?.dismissPrompts()
      })
    presentPopoverPrompt(controller, anchor: captureButton)
  }

  func startQuestion() {
    guard !busy, response != nil else { return }
    if state.dirty {
      guard !editor.string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
        showNotice("Question text missing")
        return
      }
      pendingQuestionDetails = true
      request(
        state.blockID == nil ? "append" : "edit", pageID: state.pageID,
        blockID: state.blockID, text: editor.string)
      return
    }
    guard state.blockID != nil else {
      showNotice("Question text missing")
      write()
      return
    }
    editQuestionDetails()
  }

  func editQuestionDetails() {
    guard !busy, !state.dirty, let blockID = state.blockID, let pageID = state.pageID else { return }
    let details = response?.blocks.first { $0.id == blockID }?.questionDetails
    let draft = state.questionDraft?.blockID == blockID ? state.questionDraft?.fields : nil
    let subtitle = details.map {
      [$0.status?.capitalized, $0.author].compactMap { $0 }.joined(separator: " · ")
    }
    let fields: [(String, String, [String])] = [
      ("assumptions", "Assumptions", draft?["assumptions"] ?? details?.assumptions ?? []),
      ("subquestions", "Subquestions", draft?["subquestions"] ?? details?.subquestions ?? []),
      (
        "possible_answers", "Possible answers",
        draft?["possible_answers"] ?? details?.possible_answers ?? []
      ),
      (
        "contrary_evidence", "Contrary evidence",
        draft?["contrary_evidence"] ?? details?.contrary_evidence ?? []
      ),
      (
        "change_conditions", "What would change the conclusion",
        draft?["change_conditions"] ?? details?.change_conditions ?? []
      ),
    ]
    let controller = NotebookQuestionSheetController(
      title: details == nil ? "Research question" : "Question details",
      subtitle: subtitle,
      fields: fields,
      onSave: { [weak self] payload in
        guard let self else { return }
        self.dismissPrompts()
        do {
          let bytes = try JSONEncoder().encode(payload)
          guard let text = String(data: bytes, encoding: .utf8) else {
            self.showNotice("Question details unavailable")
            return
          }
          self.state.questionDraft = NotebookQuestionDraft(blockID: blockID, fields: payload)
          self.remember()
          self.request("question-details", pageID: pageID, blockID: blockID, text: text)
        } catch {
          self.showNotice("Question details unavailable")
        }
      },
      onCancel: { [weak self] in
        self?.dismissPrompts()
      })
    presentSheetPrompt(controller)
  }

  func textView(
    _ textView: NSTextView,
    shouldChangeTextIn affectedCharRange: NSRange,
    replacementString: String?
  ) -> Bool {
    guard textView === editor, replacementString?.hasPrefix("/") == true, affectedCharRange.length == 0,
      !editor.hasMarkedText(), !editor.pastes, window != nil,
      let at = Range(affectedCharRange, in: editor.string)
    else { return true }
    let prefix = editor.string[..<at.lowerBound]
    guard prefix.last?.isWhitespace ?? true else { return true }
    slashAnchor = NSRange(location: affectedCharRange.location, length: 1)
    DispatchQueue.main.async { [weak self] in self?.showInsertMenu() }
    return true
  }

  /// The slash and the word after it, up to the caret. A slash with a word is only one when nothing else is in the line,
  /// so a path in a sentence is text.
  private func slashWord() -> (place: NSRange, word: String)? {
    guard let start = slashAnchor?.location else { return nil }
    let caret = editor.selectedRange()
    guard caret.length == 0, caret.location > start else { return nil }
    let place = NSRange(location: start, length: caret.location - start)
    guard let span = Range(place, in: editor.string), editor.string[span].hasPrefix("/"),
      place.length == 1 || editor.string[span] == editor.string[...]
    else { return nil }
    return (place, String(editor.string[span].dropFirst()))
  }

  /// Offers what begins with the word after the slash. Keys that came all at once have written it already.
  private func showInsertMenu() {
    defer { slashAnchor = nil }
    guard let (place, word) = slashWord() else { return }
    slashAnchor = place
    let menu = NSMenu()
    for (title, action) in [
      ("Page link", "[["), ("Block reference", "(("), ("Embed", "{{embed: (("),
      ("Question", "question"), ("Ask an agent", "ask"), ("Source", "source"),
      ("Evidence", "evidence"), ("Python cell", "experiment"), ("Lean", "theory"),
      ("Paper", "paper"),
    ] {
      let item = NSMenuItem(title: title, action: #selector(insertAction(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = action
      menu.addItem(item)
    }
    if let templates = response?.templates, !templates.isEmpty {
      let choices = NSMenu()
      for template in templates {
        let item = NSMenuItem(title: template.name, action: #selector(insertTemplate(_:)), keyEquivalent: "")
        item.target = self
        item.representedObject = template.id
        choices.addItem(item)
      }
      let item = NSMenuItem(title: "Template", action: nil, keyEquivalent: "")
      item.submenu = choices
      menu.addItem(item)
    }
    for item in menu.items where !word.isEmpty && !item.title.lowercased().hasPrefix(word.lowercased()) { menu.removeItem(item) }
    guard menu.numberOfItems > 0 else { return }
    let rect = editor.firstRect(forCharacterRange: place, actualRange: nil)
    let line = editor.window.map { editor.convert($0.convertFromScreen(rect), from: nil) }
    open(menu, by: line ?? NSRect(x: 8, y: 8, width: 0, height: 0), in: editor)
  }

  /// The lines go after the open one, which is saved first, or where the new line stands.
  @objc private func insertTemplate(_ sender: NSMenuItem) {
    guard let template = sender.representedObject as? String, let anchor = slashAnchor,
      let range = Range(anchor, in: editor.string), editor.string[range].hasPrefix("/")
    else { return }
    editor.insertText("", replacementRange: anchor)
    afterSave { [weak self] in
      guard let self else { return }
      self.request(
        "template", pageID: self.state.pageID, blockID: self.state.blockID ?? self.zoomID, text: template,
        suffix: self.state.blockID == nil ? "inside" : nil)
    }
  }

  @objc private func insertAction(_ sender: NSMenuItem) {
    guard let action = sender.representedObject as? String, let anchor = slashAnchor,
      let range = Range(anchor, in: editor.string), editor.string[range].hasPrefix("/")
    else { return }
    let literal = ["[[", "((", "{{embed: (("].contains(action)
    editor.insertText(literal ? action : "", replacementRange: anchor)
    // The opening of a link offers its own list.
    if action == "question" { startQuestion() }
    else if !literal { onResearchAction?(action, ownSelection) }
  }
}
