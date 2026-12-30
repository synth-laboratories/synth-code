// Where copied words come from. The pasteboard has the words, and for this app a random name beside them. What the name
// stands for stays in the app, so no other program can say who wrote something, or learn it.
import AppKit
import CryptoKit

/// The place that words were taken from, as the store reads it (docs/notebook-authorship.md).
struct NotebookOrigin: Codable, Equatable {
  enum Kind: String, Codable { case conversation, notebook, elsewhere }
  let kind: Kind
  var conversation: String?
  var message: String?
  var agent: String?
  var project: String?
  var revision: String?
  var block: String?
  var start: Int?
  var length: Int?

  static let elsewhere = NotebookOrigin(kind: .elsewhere)

  /// `notebook_connection_name_chars` of limits.toml: as much of a name as the store takes.
  static let maxName = 80

  static func cut(_ name: String) -> String {
    String(String.UnicodeScalarView(name.unicodeScalars.prefix(maxName)))
  }

  /// A short name for a conversation or a message: the store takes no long ones, and it says nothing by itself.
  static func name(_ text: String) -> String {
    SHA256.hash(data: Data(text.utf8)).prefix(16).map { String(format: "%02x", $0) }.joined()
  }

  /// The part of a line that starts AT units after this one.
  func part(_ at: Int, _ units: Int) -> NotebookOrigin {
    guard let start else { return self }
    var part = self
    (part.start, part.length) = (start + at, units)
    return part
  }

  /// Words that stood right after this one's in the same place.
  func goesOn(with next: NotebookOrigin) -> Bool {
    guard start != nil, let length else { return self == next }
    return next == part(length, next.length ?? 0)
  }
}

/// A stretch of a text that came from an origin, in UTF-16 units.
struct NotebookCopy: Codable, Equatable {
  let start: Int
  var length: Int
  var from: NotebookOrigin
}

/// The copies this run of the app made. A pasteboard holds only the name of one.
@MainActor
enum NotebookClipboard {
  static let type = NSPasteboard.PasteboardType("ai.usesynth.code.copied-words")
  private static let most = 32
  private static var kept: [(name: String, words: NotebookWords)] = []

  /// Keeps WORDS and gives the name for the pasteboard.
  static func keep(_ words: NotebookWords) -> String {
    let name = UUID().uuidString
    kept.append((name, words.taken()))
    kept.removeFirst(max(0, kept.count - most))
    return name
  }

  static func write(_ words: NotebookWords, to pasteboard: NSPasteboard) {
    pasteboard.clearContents()
    pasteboard.setString(words.text, forType: .string)
    pasteboard.setString(keep(words), forType: type)
  }

  /// Copies what a panel of the project shows. FROM is the place that the panel knows, if it knows one.
  static func write(_ text: String, from place: [String: Any]?, project: String, to pasteboard: NSPasteboard) {
    func name(_ key: String) -> String? {
      let name = place?[key] as? String
      return name?.contains { !$0.isWhitespace } == true ? name : nil
    }
    var words = NotebookWords(text, by: .notRecorded, from: .elsewhere)
    switch name("kind").flatMap(NotebookOrigin.Kind.init) {
    case .conversation:
      if let conversation = name("conversation"), let message = name("message"), let agent = name("agent") {
        words = NotebookWords(text, by: .agent, from: NotebookOrigin(
          kind: .conversation, conversation: conversation, message: message, agent: NotebookOrigin.cut(agent)))
      }
    case .notebook:
      // Lines of a page, each with its text. The store reads their writers, and believes nothing that is said here.
      guard let revision = name("revision"), let lines = place?["lines"] as? [[String: Any]] else { break }
      var source = NotebookWords(typed: "")
      for line in lines {
        guard let block = line["id"] as? String, let text = line["text"] as? String else { continue }
        source.append(NotebookWords(text + "\n", by: .notRecorded, from: NotebookOrigin(
          kind: .notebook, project: project, revision: revision, block: block, start: 0, length: text.utf16.count)))
      }
      words = source.found(in: text)
    case .elsewhere, nil: break
    }
    write(words, to: pasteboard)
  }

  /// What the app knows of the text on PASTEBOARD. Nil for text of another program. A name that the app does not know,
  /// or that stood for another text, says that the words came from somewhere, and not from where.
  static func read(_ pasteboard: NSPasteboard) -> NotebookWords? {
    guard let name = pasteboard.string(forType: type), let text = pasteboard.string(forType: .string) else { return nil }
    if let words = kept.last(where: { $0.name == name })?.words, words.text == text { return words }
    return NotebookWords(text, by: .notRecorded, from: .elsewhere)
  }
}

/// A change of the editor's text, as AppKit announces it before it is made.
struct NotebookTextChange {
  let range: NSRange
  let words: String
  /// What is known of words that were pasted or dropped.
  let source: NotebookWords?
  let arrival: NotebookTextArrival
}

/// The open line since it was read, and what became of it. It belongs to one text that was put in the editor, by its
/// number: two new lines have no other name.
struct NotebookOpenLine {
  let load: Int
  let block: String?
  /// The line in the store.
  let saved: NotebookWords
  /// The page that is shown has that line. Otherwise it is read again as soon as the page has it.
  let isShown: Bool
  private(set) var words: NotebookWords
  /// The state of the line in the store that its saved words are of. Another one after each save.
  let base: Int
  /// Counts the changes. The answer of a save is about the text with the number that was sent.
  private(set) var number = 0
  private var sent: Int?

  init(load: Int, block: String?, saved: NotebookWords, isShown: Bool, words: NotebookWords, base: Int) {
    (self.load, self.block, self.saved, self.words) = (load, block, saved, words)
    (self.isShown, self.base) = (isShown, base)
  }

  /// WORDS after a change of the text.
  mutating func write(_ words: NotebookWords) {
    self.words = words
    number += 1
  }

  mutating func send() { sent = number }
  /// It is the text that was sent, and nothing changed since.
  var isAsSent: Bool { sent == number }
}

extension NotebookBridge.Failure {
  /// The store does not take what was said of a text: what was copied, or what was typed. Nothing was written.
  static func isUnknownCopy(_ error: Error) -> Bool {
    guard case NotebookBridge.Failure.refused(let code) = error else { return false }
    return ["invalid_copied_text", "invalid_typed_text"].contains(code)
  }
}

/// What of a text was copied and what was typed, as a request carries it (docs/notebook-authorship.md). What it does not
/// name was in the line before.
struct NotebookTextOrigins: Equatable {
  var copied: String?
  var typed: String?

  init() {}

  init(_ words: NotebookWords) {
    let copies = words.copies
    copied = copies.isEmpty ? nil : Self.wire(copies)
    // More copies than the store takes end in one that covers what was typed between them, too.
    let rest = copies.count == NotebookWords.maxCopies ? copies.last : nil
    typed = Self.wire(words.typed.filter { part in rest.map { part[0] < $0.start || part[0] >= $0.start + $0.length } ?? true })
  }

  /// LENGTH units of which nobody knows the writer.
  init(unknown length: Int) {
    copied = length > 0 ? Self.wire([NotebookCopy(start: 0, length: length, from: .elsewhere)]) : nil
    typed = "[]"
  }

  private static func wire(_ value: some Encodable) -> String? {
    let encoder = JSONEncoder()
    encoder.outputFormatting = .withoutEscapingSlashes
    return (try? encoder.encode(value)).map { String(decoding: $0, as: UTF8.self) }
  }
}

extension NotebookRequest {
  /// The same change with none of the origins, for a store that takes no request as long as this one.
  var withoutOrigins: NotebookRequest {
    var plain = self
    let text = (text ?? "") + (action == "split" ? suffix ?? "" : "")
    let origins = NotebookTextOrigins(unknown: text.utf16.count)
    (plain.copied, plain.typed) = (origins.copied, origins.typed)
    return plain
  }
}

@MainActor
extension NotebookWorkspace {
  func followCopies() {
    followSteps()
    editor.onCopy = { [weak self] ranges in
      guard let self, self.response != nil else { return nil }
      let line = self.openLine()
      return ranges.enumerated().reduce(into: NotebookWords(typed: "")) { whole, item in
        if item.offset > 0 { whole.append(NotebookWords(typed: "\n")) }
        whole.append(line.words.part(item.element))
      }
    }
  }

  /// The record of the line that is open now, and never one of a line before it.
  private var currentLine: NotebookOpenLine? {
    guard let line = writers.line, line.load == editor.load, line.block == state.blockID,
      line.saved.text == state.original, line.isShown || !showsSaved(state.original, of: state.blockID)
    else { return nil }
    return line
  }

  /// The open line with its writers.
  func openLine() -> NotebookOpenLine {
    let text = editor.string
    var line = currentLine ?? readLine(text)
    if line.words.text != text {
      var words = line.words
      words.change(to: text)
      line.write(words)
    }
    writers.line = line
    return line
  }

  /// The open line over what the store has now, with TEXT as its draft.
  private func readLine(_ text: String) -> NotebookOpenLine {
    let saved = savedWords(state.original, of: state.blockID)
    var words = saved
    if let line = writers.line, line.load == editor.load, line.words.text == text {
      // The line under the open text is another one now. The words are who they were, each from where it was saved.
      if text != state.original || state.rewritten == true { words = line.words.taken() }
    } else if let kept = state.copied, let draft = NotebookWords(text, kept, over: saved) {
      words = draft
    } else {
      words.change(to: text)
    }
    return NotebookOpenLine(
      load: editor.load, block: state.blockID, saved: saved,
      isShown: showsSaved(state.original, of: state.blockID), words: words, base: writers.nextBase())
  }

  /// Another line is under the open text, which stays.
  func lineMoved() { show(openLine()) }

  private func showsSaved(_ text: String, of blockID: String?) -> Bool {
    guard let blockID else { return text.isEmpty }
    return response?.blocks.first { $0.id == blockID }?.text == text
  }

  private func savedWords(_ text: String, of blockID: String?) -> NotebookWords {
    guard showsSaved(text, of: blockID), let block = response?.blocks.first(where: { $0.id == blockID }) else {
      return text.isEmpty ? NotebookWords(typed: "") : NotebookWords(text, by: .notRecorded, from: .elsewhere).saved()
    }
    return words(of: block)
  }

  /// A saved line of the page, with its place in the revision that is shown.
  func words(of block: NotebookBlock) -> NotebookWords {
    let place = response.map {
      NotebookOrigin(
        kind: .notebook, project: $0.projectID, revision: $0.revision, block: block.id, start: 0, length: 0)
    }
    return NotebookWords(saved: block.text, authors(of: block), place: place)
  }

  /// The editor's text changed.
  func lineChanged() {
    let (before, changes) = editor.takeChanges()
    if editor.typing.isUndoing || editor.typing.isRedoing { return lineStepped(to: writers.steps.to) }
    var line = currentLine ?? readLine(before)
    line.write(Self.changed(line.words, by: changes, to: editor.string))
    show(line)
  }

  /// What the open line was when its text was BEFORE, as undo brings it back.
  func lineStep(of before: String) -> NotebookLineStep {
    let line = currentLine ?? readLine(before)
    return NotebookLineStep(line.words, base: line.base)
  }

  /// Undo or redo has put the text of STEP in the editor. Without a step that fits, nobody knows who wrote it.
  func lineStepped(to step: NotebookLineStep?) {
    let text = editor.string
    var line = currentLine ?? readLine(text)
    // While the store answers the text takes no change, and AppKit drops the step.
    if let step, !step.isOf(text), line.words.text == text { return }
    line.write(step?.words(of: text, base: line.base) ?? NotebookWords(text, by: .notRecorded, from: .elsewhere))
    show(line)
  }

  private func show(_ line: NotebookOpenLine) {
    writers.line = line
    state.copied = line.words.draft
    // The words can be those that are saved, of another writer.
    state.rewritten = line.words.text == state.original && line.words.authors != line.saved.authors ? true : nil
  }

  /// Drops what was kept of a draft that is none any more.
  func settleCopies() {
    if state.draft != state.original || currentLine == nil { state.rewritten = nil }
    if !state.dirty { state.copied = nil }
  }

  private static func changed(_ words: NotebookWords, by changes: [NotebookTextChange], to text: String) -> NotebookWords {
    var next = words
    for change in changes where change.range.upperBound <= next.text.utf16.count {
      guard let source = change.source else {
        switch change.arrival {
        case .typed: next.replace(change.range, with: NotebookWords(typed: change.words))
        case .moved: next.replace(change.range, with: next.part(change.range).moved(to: change.words))
        case .rewritten, .yanked: next.rewrite(change.words, in: change.range, by: .command)
        }
        continue
      }
      // AppKit may put a space before or after words that are dropped.
      let place = (change.words as NSString).range(of: source.text, options: .literal)
      var whole = NotebookWords(typed: change.words)
      if place.location == NSNotFound {
        whole = NotebookWords(change.words, by: .notRecorded, from: .elsewhere)
      } else {
        whole.replace(place, with: source)
      }
      next.replace(change.range, with: whole)
    }
    if next.text != text {
      next = words
      next.change(to: text)
    }
    return next
  }

  /// The text of the open line goes to the store. What is typed from now on is not in it.
  func lineSent() {
    var line = openLine()
    line.send()
    writers.line = line
  }

  /// The store has TEXT as the open line now. Words that changed since name the places they were taken from themselves.
  func lineKept(_ text: String) {
    guard let line = writers.line, line.load == editor.load else { state.copied = nil; return }
    let saved = savedWords(text, of: state.blockID)
    show(NotebookOpenLine(
      load: line.load, block: state.blockID, saved: saved, isShown: showsSaved(text, of: state.blockID),
      words: line.isAsSent ? saved : line.words.taken(), base: writers.nextBase()))
  }

  /// What the store is told of the open line: what was copied and what was typed since it was saved.
  func lineOrigins() -> NotebookTextOrigins {
    let line = openLine()
    guard !line.words.isFound(in: line.saved) else { return NotebookTextOrigins(line.words) }
    // Of two equal words one was taken away, and the store cannot see which. So each part says where it was.
    let taken = line.words.taken()
    return NotebookTextOrigins(taken.copies.count < NotebookWords.maxCopies ? taken : line.words)
  }

  /// The open text as it can stand in any line: each word names the place it was saved in, or was typed.
  func lineTaken() -> NotebookDraftWords { openLine().words.taken().draft }

  func copyFromPanel(_ message: [String: Any], project: String) {
    guard let text = message["text"] as? String, !text.isEmpty else { return }
    NotebookClipboard.write(
      text, from: message["from"] as? [String: Any], project: project, to: editor.pasteboardProvider())
  }

  /// The store does not take what was said of the line. The words are saved all the same: first without the places they were
  /// copied from, then with nobody named at all. False when nobody was.
  func disownCopies() -> Bool {
    guard var line = currentLine else { return false }
    var words = line.words
    if words.copies.contains(where: { $0.from != .elsewhere }) { words.disown() } else {
      words = NotebookWords(words.text, by: .notRecorded, from: .elsewhere)
    }
    guard words != line.words else { return false }
    line.write(words)
    show(line)
    return true
  }
}
