// The commands of the Mac's text that change it without a key of its own: what the cut keys take and put
// back, and two signs that change places.
import AppKit

/// How words came into the text.
enum NotebookTextArrival {
  /// By a key, as composed text, or as plain text that was pasted.
  case typed
  /// By a command of the app or a correction of the system, which can keep some of the words that were there.
  case rewritten
  /// Two signs that were there, in the other order.
  case moved
  /// What the cut keys took.
  case yanked
}

/// What the cut keys took last, in any text of the app. AppKit keeps the words itself, sometimes of several cuts in
/// one, and gives them back without their writers.
@MainActor
enum NotebookCutKeys {
  private static var cuts: [NotebookWords] = []
  private static let mostCuts = 64

  static func keep(_ words: NotebookWords) {
    cuts = cuts.suffix(mostCuts - 1) + [words.taken()]
  }

  /// The writers of TEXT when the last cuts are that text. Otherwise nobody knows where it is from.
  static func words(of text: String) -> NotebookWords {
    var found = NotebookWords(typed: "")
    for cut in cuts.reversed() where found.text.utf16.count < text.utf16.count {
      var whole = cut
      whole.append(found)
      found = whole
      if found.text == text { return found }
    }
    return NotebookWords(text, by: .notRecorded, from: .elsewhere)
  }
}

extension NotebookBlockTextView {
  private func cuts(_ command: () -> Void) {
    isCutting = true
    defer { isCutting = false }
    command()
  }

  override func deleteToEndOfLine(_ sender: Any?) { cuts { super.deleteToEndOfLine(sender) } }
  override func deleteToBeginningOfLine(_ sender: Any?) { cuts { super.deleteToBeginningOfLine(sender) } }
  override func deleteToEndOfParagraph(_ sender: Any?) { cuts { super.deleteToEndOfParagraph(sender) } }
  override func deleteToBeginningOfParagraph(_ sender: Any?) { cuts { super.deleteToBeginningOfParagraph(sender) } }
  override func deleteToMark(_ sender: Any?) { cuts { super.deleteToMark(sender) } }

  override func yank(_ sender: Any?) { arrives(as: .yanked) { super.yank(sender) } }
  @objc(yankAndSelect:) func yankAndSelect(_ sender: Any?) {
    let start = selectedRange().location
    yank(sender)
    setSelectedRange(NSRange(location: start, length: max(0, selectedRange().location - start)))
  }

  override func transpose(_ sender: Any?) { arrives(as: .moved) { super.transpose(sender) } }
}

extension NotebookWords {
  /// These two signs as TEXT, in the other order, each with its writer. Of any other text nobody knows them.
  func moved(to text: String) -> NotebookWords {
    let signs = Array(self.text)
    guard signs.count == 2, text == String([signs[1], signs[0]]) else {
      return NotebookWords(text, by: .notRecorded, from: .elsewhere)
    }
    let place = signs[0].utf16.count
    var found = part(NSRange(location: place, length: signs[1].utf16.count)).taken()
    found.append(part(NSRange(location: 0, length: place)).taken())
    return found
  }
}
