// What a slash at the start of a word offers: links, a day, the marks of a line, the blocks of a page, and the panels.
import AppKit

/// The text that an insertion makes, and where the caret stands in it, in UTF-16.
struct NotebookInsertedText: Equatable {
  let text: String
  let caret: Int
}

/// A mark before the words of a line. It is set, or taken away when the line has it.
enum NotebookLineMarkKind: Equatable {
  case task, heading

  func turned(_ text: String) -> String {
    self == .task ? NotebookLineTask.marked(text) : NotebookLineHeading.turned(text)
  }
}

/// A part that stands on lines of its own.
enum NotebookBlockForm: Equatable {
  case code, table, image

  /// What is written, before and after the caret.
  private var pieces: (before: String, after: String) {
    switch self {
    case .code: return ("```", "\n\n```")
    case .table: return ("| A | B |\n| --- | --- |\n| ", " |  |")
    case .image: return ("![](", ")")
    }
  }

  /// TEXT with the part in place of PLACE.
  func put(into text: String, at place: Range<String.Index>) -> NotebookInsertedText {
    let (head, tail) = (text[..<place.lowerBound], text[place.upperBound...])
    let line = head.split(separator: "\n", omittingEmptySubsequences: false).last ?? ""
    let rest = tail.prefix { $0 != "\n" }
    let begins = line.allSatisfy(\.isWhitespace)
    let lead = String(begins ? head.dropLast(line.count) : head[...]) + (begins ? "" : "\n") + pieces.before
    let ends = rest.allSatisfy(\.isWhitespace)
    let trail = pieces.after + (ends ? "" : "\n") + (ends ? tail.dropFirst(rest.count) : tail[...])
    return NotebookInsertedText(text: lead + trail, caret: lead.utf16.count)
  }
}

enum NotebookInsertion: Equatable {
  /// The opening of a link, which offers its own list.
  case opening(String)
  case day(String), otherDay
  case mark(NotebookLineMarkKind)
  case block(NotebookBlockForm)
  case question
  /// A panel of the project, by the name of its action.
  case research(String)
  case template(String)
}

@MainActor
extension NotebookWorkspace {
  private static var insertions: [(title: String, insertion: NotebookInsertion)] {
    [
      ("Page link", .opening("[[")), ("Block reference", .opening("((")), ("Embed", .opening("{{embed: ((")),
      ("TODO", .mark(.task)), ("Heading", .mark(.heading)),
      ("Code block", .block(.code)), ("Table", .block(.table)), ("Image", .block(.image)),
      ("Question", .question), ("Ask an agent", .research("ask")), ("Source", .research("source")),
      ("Evidence", .research("evidence")), ("Python cell", .research("experiment")), ("Lean", .research("theory")),
      ("Paper", .research("paper")),
    ]
  }

  private static func days(_ now: Date = Date()) -> [(title: String, insertion: NotebookInsertion)] {
    [("Today", .day(NotebookDay.title(now))), ("Tomorrow", .day(NotebookDay.title(NotebookDay.tomorrow(now)))),
      ("Other date…", .otherDay)]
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
    let before = editor.string[..<at.lowerBound]
    guard before.last?.isWhitespace ?? true, !NotebookTypedBlocks.endsInCode(String(before)) else { return true }
    slashAnchor = NSRange(location: affectedCharRange.location, length: 1)
    DispatchQueue.main.async { [weak self] in self?.showInsertMenu() }
    return true
  }

  /// The slash and the word after it, up to the caret. A slash with a word is only one when nothing else is in the
  /// line, so a path in a sentence is text.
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

  private func item(_ title: String, _ insertion: NotebookInsertion) -> NSMenuItem {
    let item = NSMenuItem(title: title, action: #selector(takeInsertion(_:)), keyEquivalent: "")
    item.target = self
    item.representedObject = insertion
    return item
  }

  private func group(_ title: String, _ entries: [(title: String, insertion: NotebookInsertion)]) -> NSMenuItem {
    let group = NSMenuItem(title: title, action: nil, keyEquivalent: "")
    let menu = NSMenu()
    for entry in entries { menu.addItem(item(entry.title, entry.insertion)) }
    group.submenu = menu
    return group
  }

  /// Offers what begins with the word after the slash. Keys that came all at once have written it already.
  private func showInsertMenu() {
    defer { slashAnchor = nil }
    guard !editor.hasMarkedText(), let (place, word) = slashWord() else { return }
    slashAnchor = place
    let menu = NSMenu()
    let days = Self.days()
    let marks = !NotebookTypedBlocks.begins(editor.string)
    for entry in Self.insertions {
      if case .mark = entry.insertion, !marks { continue }
      menu.addItem(item(entry.title, entry.insertion))
    }
    menu.insertItem(group("Date", days), at: max(0, menu.indexOfItem(withTitle: "Code block")))
    if let templates = response?.templates, !templates.isEmpty {
      menu.addItem(group("Template", templates.map { ($0.name, .template($0.id)) }))
    }
    if !word.isEmpty {
      func begins(_ title: String) -> Bool { title.lowercased().hasPrefix(word.lowercased()) }
      for item in menu.items where !begins(item.title) { menu.removeItem(item) }
      for day in days where begins(day.title) { menu.addItem(item(day.title, day.insertion)) }
    }
    guard menu.numberOfItems > 0 else { return }
    let rect = editor.firstRect(forCharacterRange: place, actualRange: nil)
    let line = editor.window.map { editor.convert($0.convertFromScreen(rect), from: nil) }
    open(menu, by: line ?? NSRect(x: 8, y: 8, width: 0, height: 0), in: editor)
  }

  @objc private func takeInsertion(_ sender: NSMenuItem) {
    guard let insertion = sender.representedObject as? NotebookInsertion, let anchor = slashAnchor else { return }
    take(insertion, at: anchor)
  }

  /// Puts INSERTION in place of the slash at ANCHOR, as one step for undo.
  private func take(_ insertion: NotebookInsertion, at anchor: NSRange) {
    guard !editor.hasMarkedText(), let place = Range(anchor, in: editor.string), editor.string[place].hasPrefix("/")
    else { return }
    editor.breakUndoCoalescing()
    defer { editor.breakUndoCoalescing() }
    switch insertion {
    case .opening(let token): editor.insertText(token, replacementRange: anchor)
    case .day(let title): editor.insertText("[[" + title + "]]", replacementRange: anchor)
    case .otherDay: askDay(at: anchor)
    case .mark(let mark):
      let rest = editor.string.replacingCharacters(in: place, with: "")
      let text = mark.turned(rest)
      let caret = anchor.location + text.utf16.count - rest.utf16.count
      rewrite(NotebookInsertedText(text: text, caret: max(0, caret)))
    case .block(let form): rewrite(form.put(into: editor.string, at: place))
    case .question:
      editor.insertText("", replacementRange: anchor)
      startQuestion()
    case .research(let action):
      editor.insertText("", replacementRange: anchor)
      onResearchAction?(action, ownSelection)
    case .template(let template):
      editor.insertText("", replacementRange: anchor)
      insert(template: template)
    }
  }

  private func rewrite(_ line: NotebookInsertedText) {
    editor.insertText(line.text, replacementRange: NSRange(location: 0, length: editor.string.utf16.count))
    editor.setSelectedRange(NSRange(location: line.caret, length: 0))
  }

  /// The lines go after the open one, which is saved first, or where the new line stands.
  private func insert(template: String) {
    afterSave { [weak self] in
      guard let self else { return }
      self.request(
        "template", pageID: self.state.pageID, blockID: self.state.blockID ?? self.zoomID, text: template,
        suffix: self.state.blockID == nil ? "inside" : nil)
    }
  }

  /// Asks for a day. The slash stays until there is one, so Cancel leaves the line as it was typed.
  private func askDay(at anchor: NSRange) {
    let (line, page) = (state.blockID, state.pageID)
    let controller = NotebookTextPromptController(
      title: "Date", initialValue: "", placeholder: NotebookDay.shown(NotebookDay.title(Date()), .short),
      accessibilityLabel: "Date", confirmTitle: "Insert",
      onSubmit: { [weak self] typed in
        guard let self else { return }
        guard let day = NotebookDay.typed(typed) else { return self.showNotice("Not a date · " + typed) }
        self.dismissPrompts()
        self.showNotice("")
        guard self.state.pageID == page, line == nil || self.state.blockID == line else { return }
        self.write()
        self.take(.day(day), at: anchor)
      },
      onCancel: { [weak self] in
        self?.dismissPrompts()
        self?.write()
      })
    presentPopoverPrompt(controller, anchor: editor)
  }
}
