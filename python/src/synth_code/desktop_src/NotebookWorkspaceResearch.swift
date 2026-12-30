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
    choose(mode)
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

  /// Sends the note that was written in the capture field, once the store takes it.
  func capture() {
    guard let note = state.captureDraft, !holdAsked(.capture) else { return }
    request("capture", pageID: state.pageID, text: note)
  }

  @objc func quickCapture() {
    guard project != nil, !busy else { return }
    guard response != nil else {
      pendingQuickCapture = true
      setMode(.notebook)
      return
    }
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
        self.capture()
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
}
