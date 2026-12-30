// What a person does while the store answers and the open line is locked. All of it waits in one queue, in order.
import AppKit

enum NotebookHeldInput {
  case key(NSEvent)
  case text(NotebookHeldText)
  /// LOAD names the text whose typing an undo or a redo was meant for.
  case command(NSEvent, load: Int?)
  /// Lines that were pasted into the outline.
  case outline(NotebookHeldPaste)
  /// A key that changes the outline while a save after a pause runs.
  case step(Selector)
  case block(id: String, caret: NotebookCaretPlacement)
  /// The person went on to the day, or to a new page.
  case today, newPage
  /// The note of the capture field, or the name of a page, was finished.
  case capture, title

  /// It belongs to the line, and goes with it.
  var isOfLine: Bool {
    switch self {
    case .key, .text, .command, .outline, .step, .block: true
    case .today, .newPage, .capture, .title: false
    }
  }

  /// It writes in the open line, and leaves it the open line.
  var isTyping: Bool {
    switch self {
    case .key(let event): Self.writes(event) || event.characters == "\u{7f}"
    case .text: true
    case .command(_, let load): load != nil
    case .outline, .step, .block, .today, .newPage, .capture, .title: false
    }
  }

  /// EVENT gives characters, and no command.
  static func writes(_ event: NSEvent) -> Bool {
    let characters = event.characters ?? ""
    return event.modifierFlags.isDisjoint(with: [.command, .control]) && !characters.isEmpty && characters.allSatisfy(isText)
  }

  /// Not a control character, and not one of the names that AppKit gives to arrows and function keys.
  static func isText(_ character: Character) -> Bool {
    character.unicodeScalars.allSatisfy { $0.properties.generalCategory != .control && !(0xF700...0xF8FF).contains($0.value) }
  }
}

/// Text that came without a key while the line was locked.
enum NotebookHeldText {
  /// Spoken, chosen from the symbols, or put together by an input method. PLACE is where it was to go, if it named one.
  case typed(String, place: NotebookHeldPlace?)
  /// A word that an input method still puts together.
  case word(String)
  case pasted(NotebookHeldPaste)

  /// It comes from the input method.
  var isSaid: Bool { if case .pasted = self { false } else { true } }

  var words: NotebookWords {
    switch self {
    case .typed(let words, _), .word(let words): NotebookWords(typed: words)
    case .pasted(let paste): paste.words
    }
  }
}

/// A range of the open text. It means nothing in any other text.
struct NotebookHeldPlace {
  let range: NSRange
  let load: Int
  let text: String
}

/// What a pasteboard held when the person pasted, with the name of the words' writers. Later copies do not change it.
@MainActor
final class NotebookHeldPaste {
  let board = NSPasteboard.withUniqueName()
  let words: NotebookWords

  init(_ source: NSPasteboard) {
    words = NotebookClipboard.read(source) ?? NotebookWords(typed: source.string(forType: .string) ?? "")
    let items = (source.pasteboardItems ?? []).map { item in
      let copy = NSPasteboardItem()
      for type in item.types { item.data(forType: type).map { _ = copy.setData($0, forType: type) } }
      return copy
    }
    board.clearContents()
    board.writeObjects(items)
  }

  isolated deinit { board.releaseGlobally() }
}
