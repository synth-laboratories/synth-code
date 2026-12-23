// Text that is typed while the store answers. It is on the disk of this Mac from the first key, it goes into its own
// page when the answer is there, and it is put aside when that page goes first.
import AppKit

@MainActor
extension NotebookWorkspace {
  /// The text of the keys that wait, as it would stand in one line after the other.
  private var waitingText: String {
    var text = ""
    for case .key(let event) in held where event.modifierFlags.isDisjoint(with: [.command, .control]) {
      for character in event.characters ?? "" {
        switch character {
        case "\r", "\u{3}": text.append("\n")
        case "\u{7f}": _ = text.popLast()
        default: if Self.isText(character) { text.append(character) }
        }
      }
    }
    return text
  }

  /// Not a control character, and not one of the names that AppKit gives to arrows and function keys.
  private static func isText(_ character: Character) -> Bool {
    character.unicodeScalars.allSatisfy { $0.properties.generalCategory != .control && !(0xF700...0xF8FF).contains($0.value) }
  }

  /// Writes down what waits now, or that nothing does.
  func keepWaiting() {
    let text = waitingText
    guard state.waiting ?? "" != text else { return }
    state.waiting = text.isEmpty ? nil : text
    remember()
  }

  /// The page goes, or the app that had these keys ended. No answer finds their line any more.
  func putWaitingAside() {
    held = []
    guard let text = state.waiting else { return }
    state.waiting = nil
    let name = state.tabs?.first { $0.pageID == state.pageID }?.title
    state.keep(NotebookKeptText(text: text, page: name, at: Date().timeIntervalSince1970))
    remember()
  }

  /// The step that waited is not made, so what was typed after it has no line. Where the person went after that stays.
  func dropLine() {
    let rest = held.filter { if case .today = $0 { true } else if case .newPage = $0 { true } else { false } }
    putWaitingAside()
    held = rest
  }

  func replayHeldInput() {
    var wroteHere = false
    while !busy, !held.isEmpty {
      if case .key = held[0], !hasKeyboard, !takesText || !waitsPlainly {
        dropLine()
        continue
      }
      switch held.removeFirst() {
      case .key(let event):
        if hasKeyboard { window?.firstResponder?.keyDown(with: event) } else { write(event); wroteHere = true }
      case .command(let event):
        // It was meant for this page. Without the keyboard it would act on another.
        guard hasKeyboard else { continue }
        if !performKeyEquivalent(with: event) { NSApp.mainMenu?.performKeyEquivalent(with: event) }
      case .step(let selector):
        editor.doCommand(by: selector)
      case .block(let id, let caret):
        guard let block = visibleBlocks.first(where: { $0.id == id }) else { continue }
        switchToBlock(block, focus: hasKeyboard, caret: caret)
      case .today: today()
      case .newPage: newPage()
      }
    }
    keepWaiting()
    if wroteHere, !busy {
      refreshOutline(focus: false, scroll: false)
      saveDraft()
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
      return !characters.isEmpty && characters.allSatisfy { Self.isText($0) || "\r\t\u{3}\u{19}\u{7f}".contains($0) }
    }
  }

  private var takesText: Bool { response != nil && matches == nil && draftConflict == nil && !isMultiSelect }

  /// Types EVENT into the open line while the keyboard is elsewhere, and leaves it there.
  private func write(_ event: NSEvent) {
    guard event.modifierFlags.isDisjoint(with: [.command, .control]) else { return }
    for character in event.characters ?? "" {
      switch character {
      case "\r", "\u{3}": editor.doCommand(by: #selector(NSResponder.insertNewline(_:)))
      case "\t": editor.doCommand(by: #selector(NSResponder.insertTab(_:)))
      case "\u{19}": editor.doCommand(by: #selector(NSResponder.insertBacktab(_:)))
      case "\u{7f}": editor.doCommand(by: #selector(NSResponder.deleteBackward(_:)))
      default: if Self.isText(character) { editor.insertText(String(character), replacementRange: editor.selectedRange()) }
      }
    }
  }
}
