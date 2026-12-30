// SUB-867. Texts put aside: discarded, given up for another version, or left when their page went.
import AppKit

struct NotebookKeptText: Codable, Equatable {
  let text: String
  let page: String?
  var at: Double = 0
  /// What of it was copied, and from where.
  var copied: NotebookDraftWords?

  /// One line for a menu: the page and how the text begins.
  var shown: String {
    let words = text.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    let start = words.count > 60 ? words.prefix(60) + "…" : words[...]
    return (page.map { NotebookDay.shown($0, .short) + "  ·  " } ?? "") + start
  }
}

extension NotebookViewState {
  /// The newest first. Version 0.0.6 has one text, so it gets all of them in one. A text it put there itself is taken too.
  var putAside: [NotebookKeptText] {
    get {
      let texts = recoveredDrafts ?? []
      guard let one = recoveredDraft, !one.isEmpty, one != Self.inOne(texts) else { return texts }
      return [NotebookKeptText(text: one, page: nil)] + texts.filter { $0.text != one }
    }
    set { (recoveredDraft, recoveredDrafts) = newValue.isEmpty ? (nil, nil) : (Self.inOne(newValue), newValue) }
  }

  private static func inOne(_ texts: [NotebookKeptText]) -> String { texts.map(\.text).joined(separator: "\n") }

  /// Nothing is kept of an empty text, and one that is there already is not kept twice.
  mutating func keep(_ kept: NotebookKeptText) {
    guard !kept.text.allSatisfy(\.isWhitespace) else { return }
    var texts = putAside
    if let place = texts.firstIndex(where: { $0.text == kept.text }) {
      if texts[place].at >= kept.at { return }
      texts.remove(at: place)
    }
    texts.insert(kept, at: texts.firstIndex { $0.at <= kept.at } ?? texts.count)
    putAside = texts
  }
}

@MainActor
extension NotebookWorkspace {
  /// Reads what this Mac kept for the project. What cannot be read is kept aside, and the page says so once it is there.
  func restoreState(_ key: String) -> Bool {
    if let data = defaults.data(forKey: key), let read = try? JSONDecoder().decode(NotebookViewState.self, from: data) {
      state = read
      putWaitingAside()
      return true
    }
    unread = defaults.setAside(forKey: key)
    return false
  }

  func putAside(_ text: String) {
    let name = response?.pageTitle ?? (heading.stringValue.isEmpty ? nil : heading.stringValue)
    state.keep(NotebookKeptText(text: text, page: name, at: Date().timeIntervalSince1970,
      copied: editor.string == text ? lineTaken() : nil))
  }

  /// TEXT comes back as a line of its own, and is not kept any more.
  func recoverDraft(_ text: String) {
    guard !state.dirty, response != nil, !busy else {
      status.stringValue = state.dirty ? "Unsaved block" : "Notebook busy"
      return
    }
    append()
    editor.string = text
    state.copied = state.putAside.first { $0.text == text }?.copied
    textDidChange(Notification(name: NSText.didChangeNotification, object: editor))
    if state.draft == text { dropDraft(text) }
  }

  func dropDraft(_ text: String) {
    state.putAside.removeAll { $0.text == text }
    remember()
  }
}
