// SUB-868. Where the caret goes next, the keys that change the outline, and what a person does while the store answers.
import AppKit

enum NotebookTextLine: Equatable { case first, last }

enum NotebookCaretPlacement: Equatable {
  case start
  case end
  case preserve
  /// A place in the text, in UTF-16 units.
  case at(Int)
  /// As far along a line as the caret was in the block it comes from.
  case column(CGFloat, line: NotebookTextLine)
}

/// The column that Up and Down keep over shorter lines, as long as the caret stands where they put it.
struct NotebookCaretColumn {
  let x: CGFloat
  let blockID: String?
  let location: Int
}

/// A change to the open block's place in the outline. The names are those of the bridge's actions.
enum NotebookOutlineStep: String {
  case indent
  case outdent
  case join
}

/// What a person did while the store still answered. It happens afterwards, in the same order.
enum NotebookHeldInput {
  case key(NSEvent)
  case command(NSEvent)
  /// A key that changes the outline while a save after a pause runs.
  case step(Selector)
  case block(id: String, caret: NotebookCaretPlacement)
  /// The person went on to the day, or to a new page.
  case today, newPage
}

@MainActor
extension NotebookWorkspace {
  // MARK: Caret

  func editorVisualLineEdge() -> (onFirst: Bool, onLast: Bool) {
    let nsText = editor.string as NSString
    let length = nsText.length
    if length == 0 { return (true, true) }
    let location = min(length, max(0, editor.selectedRange().location))

    if let layoutManager = editor.layoutManager, let container = editor.textContainer,
      container.containerSize.width > 1
    {
      layoutManager.ensureLayout(for: container)
      let glyphCount = layoutManager.numberOfGlyphs
      if glyphCount > 0 {
        var firstGlyphs = NSRange(location: 0, length: 0)
        _ = layoutManager.lineFragmentRect(forGlyphAt: 0, effectiveRange: &firstGlyphs)
        var lastGlyphs = NSRange(location: 0, length: 0)
        _ = layoutManager.lineFragmentRect(forGlyphAt: glyphCount - 1, effectiveRange: &lastGlyphs)
        let hasExtraLine = layoutManager.extraLineFragmentRect.height > 0

        if location == length {
          if hasExtraLine {
            return (false, true)
          }
          let singleLine = firstGlyphs.location == lastGlyphs.location
            && firstGlyphs.length == lastGlyphs.length
          return (singleLine, true)
        }

        let glyphIndex = min(glyphCount - 1, layoutManager.glyphIndexForCharacter(at: location))
        var currentGlyphs = NSRange(location: 0, length: 0)
        _ = layoutManager.lineFragmentRect(forGlyphAt: glyphIndex, effectiveRange: &currentGlyphs)
        let onFirst = currentGlyphs.location == firstGlyphs.location
        let onLast = !hasExtraLine && currentGlyphs.location == lastGlyphs.location
        return (onFirst, onLast)
      }
    }

    let before = nsText.substring(to: location)
    let after = nsText.substring(from: location)
    return (!before.contains("\n"), !after.contains("\n"))
  }

  private func caretX(at location: Int) -> CGFloat {
    guard let manager = editor.layoutManager, let container = editor.textContainer else { return 0 }
    manager.ensureLayout(for: container)
    let length = (editor.string as NSString).length
    guard manager.numberOfGlyphs > 0 else { return 0 }
    if location >= length {
      if manager.extraLineFragmentRect.height > 0 { return manager.extraLineFragmentUsedRect.minX }
      let last = NSRange(location: manager.numberOfGlyphs - 1, length: 1)
      return manager.boundingRect(forGlyphRange: last, in: container).maxX
    }
    let glyph = manager.glyphIndexForCharacter(at: location)
    return manager.lineFragmentRect(forGlyphAt: glyph, effectiveRange: nil).minX
      + manager.location(forGlyphAt: glyph).x
  }

  func caretColumn() -> CGFloat {
    let location = editor.selectedRange().location
    if let column = caretMemory, column.blockID == state.blockID, column.location == location {
      return column.x
    }
    return caretX(at: location)
  }

  private func offset(x: CGFloat, line: NotebookTextLine) -> Int {
    let length = (editor.string as NSString).length
    guard let manager = editor.layoutManager, let container = editor.textContainer, length > 0 else { return 0 }
    manager.ensureLayout(for: container)
    if line == .last, manager.extraLineFragmentRect.height > 0 { return length }
    var glyphs = NSRange()
    let glyph = line == .first ? 0 : manager.numberOfGlyphs - 1
    let rect = manager.lineFragmentRect(forGlyphAt: glyph, effectiveRange: &glyphs)
    let end = NSMaxRange(manager.characterRange(forGlyphRange: glyphs, actualGlyphRange: nil))
    var part: CGFloat = 0
    let index = manager.characterIndex(
      for: NSPoint(x: x, y: rect.midY), in: container, fractionOfDistanceBetweenInsertionPoints: &part)
    // The end of a line that goes on belongs to the next one.
    let limit = end < length || manager.extraLineFragmentRect.height > 0 ? end - 1 : length
    let place = min(limit, part > 0.5 ? index + 1 : index)
    guard place < length else { return length }
    return (editor.string as NSString).rangeOfComposedCharacterSequence(at: place).location
  }

  /// Called when the open block stands in its row, because a column needs the row's width.
  func placeCaret(_ caret: NotebookCaretPlacement) {
    let length = (editor.string as NSString).length
    let location: Int
    switch caret {
    case .start: location = 0
    case .end: location = length
    case .preserve: location = min(length, max(0, state.selectionLocation))
    case .at(let place): location = min(length, max(0, place))
    case .column(let x, let line): location = offset(x: x, line: line)
    }
    editor.setSelectedRange(NSRange(location: location, length: 0))
    editor.scrollRangeToVisible(editor.selectedRange())
    guard case .column(let x, _) = caret else { return }
    caretMemory = NotebookCaretColumn(x: x, blockID: state.blockID, location: location)
  }

  /// The place in a block's text that was pressed, or its start when the table chose the row by itself.
  func pressedCaret(row: Int, at point: NSPoint?) -> NotebookCaretPlacement {
    guard let point,
      let cell = table.view(atColumn: 0, row: row, makeIfNecessary: false) as? NotebookCanvasRow,
      let place = cell.caret(at: cell.convert(point, from: table))
    else { return .start }
    return .at(place)
  }

  // MARK: Outline keys

  /// Backspace at the start of a block: its text goes to the end of the block shown above it.
  func joinAbove() -> Bool {
    guard editor.selectedRange() == NSRange(location: 0, length: 0) else { return false }
    let open = state.blockID.flatMap { id in visibleBlocks.firstIndex { $0.id == id } }
    let row = open ?? visibleBlocks.count
    guard visibleBlocks.indices.contains(row - 1) else { return true }
    let above = visibleBlocks[row - 1]
    guard let open else {
      if state.dirty { pendingStep = .join; sendDraft() }
      else { switchToBlock(above, focus: true, caret: .end) }
      return true
    }
    if visibleBlocks[open].question {
      status.stringValue = "Question kept"
      return true
    }
    if state.dirty, !editor.string.isEmpty {
      pendingStep = .join
      sendDraft()
      return true
    }
    request(
      NotebookOutlineStep.join.rawValue, pageID: state.pageID, blockID: state.blockID,
      text: editor.string, suffix: above.id)
    return true
  }

  /// Whether BLOCK can go one step in or out. Where it cannot, Tab does nothing, as in any outline.
  func canNest(_ block: NotebookBlock, _ step: NotebookOutlineStep) -> Bool {
    guard block.id != zoomID else { return false }
    guard step == .indent else { return block.parentID != nil && block.parentID != zoomID }
    let above = (response?.blocks ?? []).prefix { $0.id != block.id }
    return above.contains { $0.parentID == block.parentID }
  }

  func nest(_ step: NotebookOutlineStep) {
    let blocks = response?.blocks ?? []
    guard let block = blocks.first(where: { $0.id == state.blockID }) else {
      // The new line is no block yet. Tab makes it the last child of the block it follows.
      guard step == .indent, zoomID == nil, state.pageID != nil,
        let parent = blocks.last(where: { $0.parentID == nil })
      else { return }
      if state.saving != nil {
        pendingStep = step
        sendDraft()
        return
      }
      request("append", pageID: state.pageID, blockID: parent.id, text: editor.string)
      return
    }
    guard canNest(block, step) else { return }
    if state.dirty {
      pendingStep = step
      sendDraft()
    } else {
      request(step.rawValue, pageID: state.pageID, blockID: block.id)
    }
  }

  // MARK: Input while the store answers

  /// True when INPUT waits for the answer.
  func hold(_ input: NotebookHeldInput) -> Bool {
    guard busy else { return false }
    held.append(input)
    keepWaiting()
    return true
  }

  func holdCommand(_ event: NSEvent) -> Bool {
    let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
    let holder = window?.firstResponder
    guard busy, holder === editor || holder === table && matches == nil, flags == [.command] || flags == [.command, .shift],
      let key = event.charactersIgnoringModifiers?.lowercased(), ["s", "z", "x", "c", "v", "a", "n"].contains(key)
    else { return false }
    return hold(.command(event))
  }

  /// A step in the outline waits for a save that runs, because the open block may get its identity from it.
  func holdStep(_ selector: Selector) -> Bool {
    guard saving.token != nil else { return false }
    let joins = [#selector(NSResponder.deleteBackward(_:)), #selector(NSResponder.deleteWordBackward(_:))]
    let steps = [
      #selector(NSResponder.insertNewline(_:)), #selector(NSResponder.insertTab(_:)),
      #selector(NSResponder.insertBacktab(_:)),
    ]
    let atStart = editor.selectedRange() == NSRange(location: 0, length: 0)
    guard steps.contains(selector) || Self.lineSteps.contains(selector) || atStart && joins.contains(selector) else { return false }
    busy = true
    held.append(.step(selector))
    refreshControls()
    return true
  }

  func holdPress(_ point: NSPoint) -> Bool {
    guard busy, matches == nil else { return false }
    let row = table.row(at: point)
    guard visibleBlocks.indices.contains(row) else { return false }
    return hold(.block(id: visibleBlocks[row].id, caret: pressedCaret(row: row, at: point)))
  }
}
