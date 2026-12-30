// Text that is written while the store answers. It is on the disk of this Mac from the first key, it goes into its own
// page when the answer is there, and it is put aside when that page goes first.
import AppKit

@MainActor
extension NotebookWorkspace {
  /// The text of the keys that wait, as it would stand in one line after the other.
  private var waitingWords: NotebookWords {
    var text = NotebookWords(typed: "")
    func add(_ words: String) { text.append(NotebookWords(typed: words)) }
    for input in held {
      if case .text(let held) = input { text.append(held.words) }
      if case .outline(let paste) = input { text.append(paste.words) }
      guard case .key(let event) = input, event.modifierFlags.isDisjoint(with: [.command, .control]) else { continue }
      for character in event.characters ?? "" {
        switch character {
        case "\r", "\u{3}": add("\n")
        case "\u{7f}": text = text.part(NSRange(location: 0, length: String(text.text.dropLast()).utf16.count))
        default: if NotebookHeldInput.isText(character) { add(String(character)) }
        }
      }
    }
    return text
  }

  /// Writes down what waits now, or that nothing does.
  func keepWaiting() {
    let text = waitingWords.text
    showStray(text)
    guard state.waiting ?? "" != text else { return }
    state.waiting = text.isEmpty ? nil : text
    remember()
  }

  /// The page goes, or the app that had these keys ended. No answer finds their line any more.
  func putWaitingAside() {
    let words = waitingWords
    if let reason = saving.stray, status.stringValue.hasPrefix(reason) { status.stringValue = resting }
    (held, saving.stray) = ([], nil)
    editor.forgetWord()
    guard let text = state.waiting else { return }
    state.waiting = nil
    // The app that ended wrote down the text alone.
    keepAside(text, words.text == text && !words.isPlain ? words.taken().draft : nil)
  }

  func keepAside(_ text: String, _ copied: NotebookDraftWords? = nil) {
    let name = state.tabs?.first { $0.pageID == state.pageID }?.title
    state.keep(NotebookKeptText(text: text, page: name, at: Date().timeIntervalSince1970, copied: copied))
    remember()
  }

  /// The step that waited is not made, so what was typed after it has no line. Where the person went after that stays.
  func dropLine() {
    let rest = held.filter { !$0.isOfLine }
    // Some of what waited may be written by now.
    keepWaiting()
    putWaitingAside()
    held = rest
  }

  /// The line that was to come was not made, and REASON says why. The keys that wait for it stay together.
  func stray(_ reason: String) {
    saving.stray = reason
    editor.announce(reason)
    refreshControls()
    keepWaiting()
  }

  /// The line is locked, so the words stand behind the reason. Of a long text the end is in sight.
  private func showStray(_ words: String) {
    guard let reason = saving.stray else { return }
    let shown = words.split(whereSeparator: \.isNewline).joined(separator: " ").suffix(200)
    status.stringValue = shown.isEmpty ? reason : reason + " · " + shown
  }

  static let comparing = "Block changed · Compare draft"

  /// What the page says when nothing else is to be said.
  private var resting: String { draftConflict == nil ? "" : Self.comparing }

  private func note(_ state: String) {
    let end = ProcessInfo.processInfo.systemUptime + 3
    (saving.notice, saving.noticeEnd, status.stringValue) = (state, end, state)
    editor.announce(state)
    DispatchQueue.main.asyncAfter(deadline: .now() + 3) { [weak self] in
      guard let self, self.saving.noticeEnd == end else { return }
      self.saving.notice = nil
      if self.status.stringValue == state { self.status.stringValue = self.resting }
    }
  }

  /// The person does something else than typing on, so the words that found no line are put aside.
  func settleStray() {
    guard saving.strays else { return }
    let hasWords = !waitingWords.text.allSatisfy(\.isWhitespace)
    dropLine()
    if hasWords { note("Text kept") }
    refreshControls()
  }

  /// EVENT goes on with the words that found no line. Return and Delete do so only behind some.
  func goesOn(_ event: NSEvent) -> Bool {
    NotebookHeldInput.writes(event) || !held.isEmpty && ["\r", "\u{3}", "\u{7f}"].contains(event.characters)
  }

  func replayHeldInput() {
    if saving.strays, !busy {
      let words = held.prefix { if case .key(let event) = $0 { goesOn(event) } else { $0.isTyping } }
      if words.count == held.count { return keepWaiting() }
      // What the person did after them is done.
      let rest = held.dropFirst(words.count)
      held = Array(words)
      settleStray()
      held += rest
    }
    var wroteHere = false
    while !busy, !held.isEmpty {
      if !hasPlace(for: held[0]) {
        dropLine()
        continue
      }
      let input = held.removeFirst()
      // A word that is still put together belongs to the keys after it, and to nothing else.
      if case .key = input {} else { editor.finishWord() }
      saving.replaying = 0
      defer {
        saving.replaying = nil
        editor.typing.endEvent()
      }
      switch input {
      case .key(let event):
        if hasKeyboard { window?.firstResponder?.keyDown(with: event) } else { write(event); wroteHere = true }
      case .text(let text):
        if let field { field.insertText(text.words.text, replacementRange: NSRange(location: NSNotFound, length: 0)) }
        else { editor.write(text) }
        if !hasKeyboard { wroteHere = true }
      case .outline(let paste): pasteOutlineFromPasteboard(paste.board, forceOutline: true)
      case .command(let event, let load):
        // It was meant for this page. Without the keyboard it would act on another.
        guard hasKeyboard else { continue }
        // The typing that a step was to take back is gone with its text. No other step is taken for it.
        if let load, load != editor.load { status.stringValue = "Block changed"; continue }
        if !performKeyEquivalent(with: event) { NSApp.mainMenu?.performKeyEquivalent(with: event) }
      case .step(let selector):
        editor.doCommand(by: selector)
      case .block(let id, let caret):
        guard let block = visibleBlocks.first(where: { $0.id == id }) else { continue }
        editor.breakUndoCoalescing()
        switchToBlock(block, focus: hasKeyboard, caret: caret)
      case .today: today()
      case .newPage:
        newPage()
        // What follows is the name of the page, and never a part of the line.
        if titling == nil, !busy { dropLine() }
      case .capture: capture()
      case .title: commitTitle()
      }
    }
    keepWaiting()
    if wroteHere, !busy {
      refreshOutline(focus: false, scroll: false)
      saveDraft()
    }
    if !busy { wordEnded() }
  }

  /// The name of the page or the search has the keyboard.
  private var field: NSTextView? {
    let text = window?.firstResponder as? NSTextView
    return hasKeyboard && text !== editor ? text : nil
  }

  /// Whether INPUT can be written now. Results or chosen lines take no words, and nor does a line that is gone.
  private func hasPlace(for input: NotebookHeldInput) -> Bool {
    let isOpen = response != nil && matches == nil && !isMultiSelect && (hasKeyboard || draftConflict == nil)
    switch input {
    case .key(let event):
      guard hasKeyboard else { return isOpen && waitsPlainly }
      return isOpen || field != nil || !NotebookHeldInput.writes(event)
    case .text: return isOpen || field != nil
    case .outline: return isOpen
    case .command, .step, .block, .today, .newPage, .capture, .title: return true
    }
  }

  /// The keyboard is in this page, not in the conversation or in a page beside.
  private var hasKeyboard: Bool {
    guard mode != .agents, let focus = window?.firstResponder as? NSView else { return false }
    return focus.isDescendant(of: notebookContent)
  }

  /// The person writes in the conversation, in Split.
  var talking: Bool { (window?.firstResponder as? NSView)?.isDescendant(of: agents) == true }

  /// False when the keyboard is in the conversation or in a page beside, and an answer would take it from there.
  var mayTakeKeyboard: Bool {
    guard answering, let window, let focus = window.firstResponder, focus !== window else { return !answering || mode != .agents }
    return hasKeyboard
  }

  /// The keys that wait are characters and can be written one by one. With an arrow among them, or with a language whose
  /// keys are put together to words, only the field that had them could.
  private var waitsPlainly: Bool {
    let source = editor.inputContext?.selectedKeyboardInputSource
    guard source.map({ $0.hasPrefix("com.apple.keylayout.") }) ?? true else { return false }
    return held.allSatisfy { input in
      guard case .key(let event) = input else { return true }
      let characters = event.characters ?? ""
      return !characters.isEmpty && characters.allSatisfy { NotebookHeldInput.isText($0) || "\r\t\u{3}\u{19}\u{7f}".contains($0) }
    }
  }

  /// Types EVENT into the open line while the keyboard is elsewhere, and leaves it there.
  private func write(_ event: NSEvent) {
    guard event.modifierFlags.isDisjoint(with: [.command, .control]) else { return }
    for character in event.characters ?? "" {
      switch character {
      case "\r", "\u{3}": editor.doCommand(by: #selector(NSResponder.insertNewline(_:)))
      case "\t": editor.doCommand(by: #selector(NSResponder.insertTab(_:)))
      case "\u{19}": editor.doCommand(by: #selector(NSResponder.insertBacktab(_:)))
      case "\u{7f}": editor.doCommand(by: #selector(NSResponder.deleteBackward(_:)))
      default: if NotebookHeldInput.isText(character) { editor.insertText(String(character), replacementRange: NSRange(location: NSNotFound, length: 0)) }
      }
    }
  }

  // MARK: A word that an input method puts together

  /// The open word ended. What waited for it happens now: a save that was asked for, or the page being read.
  func wordEnded() {
    guard !busy, !editor.hasMarkedText(), saving.afterWord != .init() else { return }
    let waited = saving.afterWord
    saving.afterWord = .init()
    if waited.saves {
      if state.dirty { sendDraft() } else { runPostApplyContinuations(after: state.blockID == nil ? "append" : "edit") }
    }
    if waited.reads { reload() }
  }

  /// The answer of a reading that nobody asked for came while a word was open. It is not laid under that word: the page is
  /// free again, and is read once more when the word ended. False when something else waits for the answer.
  func passesOver() -> Bool {
    guard saving.rereads, editor.hasMarkedText(), saving.again == nil, held.isEmpty else { return false }
    (requestToken, busy, saving.rereads) = (nil, false, false)
    saving.afterWord.reads = true
    refreshControls()
    planSave()
    return true
  }
}
