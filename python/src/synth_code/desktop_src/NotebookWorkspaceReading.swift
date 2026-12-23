// The open block shows its source while a person writes in it. Otherwise it is read like every other block.
import AppKit

@MainActor
final class NotebookBlockTextView: NSTextView {
  var pasteboardProvider: () -> NSPasteboard = { .general }
  var onPaste: ((NSPasteboard) -> Bool)?
  var onLeave: (() -> Void)?
  var onMenu: ((NSMenu) -> NSMenu)?

  override func menu(for event: NSEvent) -> NSMenu? {
    let menu = super.menu(for: event) ?? NSMenu()
    return onMenu?(menu) ?? menu
  }

  /// Undo of what is typed in the open block. Another text in the editor starts another history.
  let typing = UndoManager()
  override var undoManager: UndoManager? { typing }
  override var string: String {
    didSet {
      typing.removeAllActions()
      redrawTokens()
    }
  }
  /// The references in the text, shown as words.
  let references = NotebookReferenceTokens()

  /// Takes a key while the store answers.
  var onHeldKey: ((NSEvent) -> Bool)?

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
    pastes = true
    defer { pastes = false }
    let pasteboard = pasteboardProvider()
    if onPaste?(pasteboard) == true { return }
    if pasteboard === NSPasteboard.general {
      super.paste(sender)
    } else if let text = pasteboard.string(forType: .string) {
      insertText(text, replacementRange: selectedRange())
    }
  }

  override func resignFirstResponder() -> Bool {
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
      self.saveDraft()
      self.read()
    }
  }

  @objc func tablePressed() {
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
