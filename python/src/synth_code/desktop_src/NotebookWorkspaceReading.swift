// The open block shows its source while a person writes in it. Otherwise it is read like every other block.
import AppKit

@MainActor
final class NotebookBlockTextView: NSTextView {
  var pasteboardProvider: () -> NSPasteboard = { .general }
  /// VoiceOver says a state of the page once.
  var announce: (String) -> Void = { state in
    NSAccessibility.post(element: NSApp as Any, notification: .announcementRequested, userInfo: [
      .announcement: state, .priority: NSAccessibilityPriorityLevel.high.rawValue,
    ])
  }
  var onPaste: ((NSPasteboard) -> Bool)?
  var onLeave: (() -> Void)?
  var onMenu: ((NSMenu) -> NSMenu)?

  override func menu(for event: NSEvent) -> NSMenu? {
    let menu = super.menu(for: event) ?? NSMenu()
    return onMenu?(menu) ?? menu
  }

  /// Undo of what is typed in the open block. Another text in the editor starts another history.
  private(set) lazy var typing = NotebookTyping(of: self)
  override var undoManager: UndoManager? { typing }
  /// Counts the texts that were put in the editor, so that each has a name of its own.
  private(set) var load = 0

  override var string: String {
    didSet {
      load += 1
      changes = []
      typing.removeAllActions()
      redrawTokens()
    }
  }
  /// The words at RANGES with their writers.
  var onCopy: ((_ ranges: [NSRange]) -> NotebookWords?)?
  private var changes: [NotebookTextChange] = []
  /// The text before the first of them.
  private var unchanged = ""
  /// What is known of the words that come in now.
  private var incoming: NotebookWords?

  /// The changes since the last call, in the order they were made, and the text before them.
  func takeChanges() -> (before: String, made: [NotebookTextChange]) {
    defer { (changes, unchanged) = ([], "") }
    return (changes.isEmpty ? string : unchanged, changes)
  }

  override func shouldChangeText(inRanges ranges: [NSValue], replacementStrings strings: [String]?) -> Bool {
    guard super.shouldChangeText(inRanges: ranges, replacementStrings: strings) else { return false }
    if changes.isEmpty { unchanged = string }
    // The ranges are those of the text before the change, so the last comes first.
    for (range, words) in zip(ranges, strings ?? []).reversed() {
      if words.isEmpty, isCutting, let cut = onCopy?([range.rangeValue]) { NotebookCutKeys.keep(cut) }
      let source = words.isEmpty ? nil : arrival == .yanked ? NotebookCutKeys.words(of: words) : incoming
      changes.append(NotebookTextChange(range: range.rangeValue, words: words, source: source, arrival: arrival))
    }
    return true
  }

  /// How the words come that come now.
  private var arrival = NotebookTextArrival.rewritten
  /// The cut keys take what is deleted now.
  var isCutting = false

  func arrives(as way: NotebookTextArrival, _ command: () -> Void) {
    let before = arrival
    arrival = way
    defer { arrival = before }
    command()
  }

  /// A key and a paste write at the caret. A command writes in a range that it names.
  override func insertText(_ string: Any, replacementRange: NSRange) {
    let isAtCaret = replacementRange.location == NSNotFound
    guard isEditable else {
      let place = isAtCaret ? nil : NotebookHeldPlace(range: replacementRange, load: load, text: self.string)
      heldWord = nil
      onHeldText?(.typed(Self.plain(string), place: place))
      return
    }
    let way = arrival == .rewritten && isAtCaret ? .typed : arrival, hadWord = hasMarkedText()
    arrives(as: way) { super.insertText(string, replacementRange: replacementRange) }
    if hadWord { onWordEnd?() }
  }

  override func setMarkedText(_ string: Any, selectedRange: NSRange, replacementRange: NSRange) {
    guard isEditable else {
      let word = Self.plain(string)
      heldWord = word.isEmpty ? nil : word
      onHeldText?(.word(word))
      return
    }
    arrives(as: .typed) {
      super.setMarkedText(string, selectedRange: selectedRange, replacementRange: replacementRange)
    }
    if !hasMarkedText() { onWordEnd?() }
  }

  /// The word that an input method puts together while this text is locked.
  private var heldWord: String?

  func forgetWord() { heldWord = nil }

  /// The word stays as it is.
  override func unmarkText() {
    if let word = heldWord, !isEditable {
      heldWord = nil
      onHeldText?(.typed(word, place: nil))
      return
    }
    let hadWord = hasMarkedText()
    super.unmarkText()
    if hadWord { onWordEnd?() }
  }

  /// Ends the word that an input method puts together, and tells it so. What is written of it stays.
  func finishWord() {
    guard hasMarkedText() else { return }
    inputContext?.discardMarkedText()
    if hasMarkedText() { unmarkText() }
  }

  /// Called when no word is open any more.
  var onWordEnd: (() -> Void)?

  private static func plain(_ string: Any) -> String { (string as? NSAttributedString)?.string ?? string as? String ?? "" }

  override var writablePasteboardTypes: [NSPasteboard.PasteboardType] {
    super.writablePasteboardTypes + (selectedRange().length > 0 ? [NotebookClipboard.type] : [])
  }

  override func writeSelection(to pasteboard: NSPasteboard, type: NSPasteboard.PasteboardType) -> Bool {
    guard type == NotebookClipboard.type else { return super.writeSelection(to: pasteboard, type: type) }
    guard let words = onCopy?(selectedRanges.map(\.rangeValue)) else { return false }
    return pasteboard.setString(NotebookClipboard.keep(words), forType: type)
  }

  /// A drop. Where its words come from is not known, unless the app gave them.
  override func readSelection(from pasteboard: NSPasteboard, type: NSPasteboard.PasteboardType) -> Bool {
    guard !pastes else { return super.readSelection(from: pasteboard, type: type) }
    incoming = NotebookClipboard.read(pasteboard) ?? pasteboard.string(forType: .string).map {
      NotebookWords($0, by: .notRecorded, from: .elsewhere)
    }
    defer { incoming = nil }
    return super.readSelection(from: pasteboard, type: type)
  }

  /// The references in the text, shown as words.
  let references = NotebookReferenceTokens()

  /// Takes a key while the store answers.
  var onHeldKey: ((NSEvent) -> Bool)?
  /// Takes text that comes while this text is locked.
  var onHeldText: ((NotebookHeldText) -> Void)?

  private func isThere(_ place: NotebookHeldPlace) -> Bool { place.load == load && place.text == string }

  /// Writes TEXT, which waited. Its range counts only in the text it was named for.
  func write(_ text: NotebookHeldText) {
    let caret = NSRange(location: NSNotFound, length: 0)
    forgetWord()
    switch text {
    case .typed(let words, let place):
      insertText(words, replacementRange: place.flatMap { isThere($0) ? $0.range : nil } ?? caret)
    case .word(let word):
      setMarkedText(word, selectedRange: NSRange(location: word.utf16.count, length: 0), replacementRange: caret)
    case .pasted(let paste):
      let provider = pasteboardProvider
      pasteboardProvider = { paste.board }
      defer { pasteboardProvider = provider }
      // A paste is a step of its own, as AppKit has it.
      breakUndoCoalescing()
      self.paste(nil)
      breakUndoCoalescing()
    }
  }

  /// Called before a press in this text is followed.
  var onPress: (() -> Void)?

  override func mouseDown(with event: NSEvent) {
    onPress?()
    super.mouseDown(with: event)
  }

  override func keyDown(with event: NSEvent) {
    if onHeldKey?(event) == true { return }
    super.keyDown(with: event)
  }

  override func didChangeText() {
    redrawTokens()
    super.didChangeText()
  }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    drawTokens()
  }

  override func setSelectedRanges(
    _ ranges: [NSValue], affinity: NSSelectionAffinity, stillSelecting: Bool
  ) {
    super.setSelectedRanges(
      ranges.map { NSValue(range: outside($0.rangeValue)) }, affinity: affinity, stillSelecting: stillSelecting)
  }

  override func deleteBackward(_ sender: Any?) { if !deleteToken(before: true) { super.deleteBackward(sender) } }
  override func deleteWordBackward(_ sender: Any?) {
    if !deleteToken(before: true) { super.deleteWordBackward(sender) }
  }
  override func deleteForward(_ sender: Any?) { if !deleteToken(before: false) { super.deleteForward(sender) } }

  /// The text that comes in is not typed.
  private(set) var pastes = false

  override func paste(_ sender: Any?) {
    guard isEditable else { onHeldText?(.pasted(NotebookHeldPaste(pasteboardProvider()))); return }
    arrives(as: .typed) { pasted(sender) }
  }

  private func pasted(_ sender: Any?) {
    pastes = true
    defer { pastes = false }
    let pasteboard = pasteboardProvider()
    if onPaste?(pasteboard) == true { return }
    incoming = NotebookClipboard.read(pasteboard)
    defer { incoming = nil }
    if pasteboard === NSPasteboard.general {
      super.paste(sender)
    } else if let text = pasteboard.string(forType: .string) {
      insertText(text, replacementRange: selectedRange())
    }
  }

  override func resignFirstResponder() -> Bool {
    finishWord()
    guard super.resignFirstResponder() else { return false }
    onLeave?()
    return true
  }
}

@MainActor
extension NotebookWorkspace {
  /// A new line has only its source. A draft stays in sight until it is saved.
  func showsSource(_ block: NotebookBlock?) -> Bool {
    guard !isMultiSelect, block?.id == state.blockID else { return false }
    return block == nil || writing || state.dirty || draftConflict != nil
  }

  /// Gives the keyboard to the open block, which then shows its source with the caret where it was.
  func write() {
    guard !writing, !isMultiSelect, response != nil, matches == nil else {
      if mayTakeKeyboard { window?.makeFirstResponder(editor) }
      return
    }
    refreshOutline(focus: true, scroll: false)
  }

  /// Shows the open block as it is read. The keyboard stays with the outline, and the next key goes on writing.
  func read() {
    guard writing, !state.dirty, draftConflict == nil, !editor.hasMarkedText(), response != nil, matches == nil
    else { return }
    let held = window?.firstResponder === editor
    writing = false
    refreshOutline(focus: false, scroll: false)
    if held { window?.makeFirstResponder(table) }
  }

  /// The keyboard went to the conversation or to another field. A click in the outline settles by itself.
  func editorLostKeyboard() {
    DispatchQueue.main.async { [weak self] in
      guard let self, let holder = self.window?.firstResponder, holder !== self.editor, holder !== self.table
      else { return }
      self.settleStray()
      self.saveDraft()
      self.read()
    }
  }

  @objc func tablePressed() {
    settleStray()
    guard matches == nil, !busy, !isMultiSelect else { return }
    let row = table.clickedRow
    if row < 0 {
      read()
    } else if visibleBlocks.indices.contains(row), visibleBlocks[row].id == state.blockID, !writing {
      let caret = pressedCaret(row: row, at: table.pressed)
      write()
      if table.pressed != nil { placeCaret(caret) }
    }
  }

  /// A key pressed on the open block goes on writing in it.
  func writesOn(_ event: NSEvent) -> Bool {
    guard !writing, !isMultiSelect, state.blockID != nil, draftConflict == nil, event.keyCode != 53,
      event.modifierFlags.intersection([.command, .control]).isEmpty
    else { return false }
    write()
    guard window?.firstResponder === editor else { return false }
    editor.keyDown(with: event)
    return true
  }
}
