// Who wrote what on a page: the mark beside a line with an agent's text, and "Show authors".
// The store says it (docs/notebook-authorship.md). The rest is not recorded, and never counts as a person's.
import AppKit

enum NotebookWriter: String, Codable {
  case human, agent
  case notRecorded = "not_recorded"

  init(from decoder: Decoder) throws {
    self = Self(rawValue: try decoder.singleValueContainer().decode(String.self)) ?? .notRecorded
  }

  var label: String {
    switch self {
    case .human: "Human"
    case .agent: "Agent"
    case .notRecorded: "Not recorded"
    }
  }
}

enum NotebookLineAuthor: String, Codable {
  case human, agent, mixed
}

/// A stretch of a line's own text, in UTF-16 units, and who wrote it. The reference names a source of `authorship`.
struct NotebookAuthorRun: Codable, Equatable {
  var length: Int
  let by: NotebookWriter
  var reference: String? = nil
}

/// The runs of a whole text, in their order.
struct NotebookAuthors: Equatable {
  private(set) var runs: [NotebookAuthorRun] = []

  init(_ runs: [NotebookAuthorRun]) { runs.forEach { add($0) } }

  private mutating func add(_ run: NotebookAuthorRun) {
    guard run.length > 0 else { return }
    if let last = runs.last, (last.by, last.reference) == (run.by, run.reference) {
      runs[runs.count - 1].length += run.length
    } else { runs.append(run) }
  }

  var length: Int { runs.reduce(0) { $0 + $1.length } }

  /// The mark of the line, or nil when no agent wrote in it.
  var mark: NotebookAuthorMark? {
    guard runs.contains(where: { $0.by == .agent }) else { return nil }
    return runs.allSatisfy { $0.by == .agent } ? .agent : .mixed
  }

  /// The writers in words, each once.
  var spoken: String {
    let found = runs.map(\.by).reduce(into: [NotebookWriter]()) { if !$0.contains($1) { $0.append($1) } }
    return found.map(\.label).joined(separator: ", ")
  }

  /// The part of the runs in RANGE, with the place where each starts.
  func pieces(in range: NSRange) -> [(range: NSRange, run: NotebookAuthorRun)] {
    var at = 0, found: [(NSRange, NotebookAuthorRun)] = []
    for run in runs {
      let part = NSIntersectionRange(NSRange(location: at, length: run.length), range)
      if part.length > 0 { found.append((part, run)) }
      at += run.length
      if at >= range.upperBound { break }
    }
    return found
  }
}

/// The shape says which it is, and the color is that of the other signs.
enum NotebookAuthorMark {
  case agent, mixed

  var symbol: String { self == .agent ? "diamond.fill" : "diamond.lefthalf.filled" }
  var label: String { self == .agent ? "Agent text" : "Partly agent text" }
}

/// What a line's row shows of its writers. The words are marked only where the page shows authors.
struct NotebookLineAuthors {
  var mark: NotebookAuthorMark?
  var shown: NotebookAuthors?
}

/// The writers of a text whose own text starts at FROM in the line.
@MainActor
struct NotebookAuthorTint {
  let authors: NotebookAuthors
  var from = 0

  static let keys: [NSAttributedString.Key] = [.backgroundColor, .underlineStyle, .underlineColor]
  /// Opaque, because a label draws a ground twice.
  static let ground = NSColor(name: nil) { appearance in
    var ground = NotebookWorkspace.ink
    appearance.performAsCurrentDrawingAppearance {
      ground = NSColor.textBackgroundColor.usingColorSpace(.sRGB)?
        .blended(withFraction: 0.2, of: NotebookWorkspace.ink.usingColorSpace(.sRGB) ?? ground) ?? ground
    }
    return ground
  }

  /// An agent's words stand on a ground and on a line. Words that are not recorded stand on dots. A person's are plain.
  static func attributes(_ writer: NotebookWriter) -> [NSAttributedString.Key: Any] {
    switch writer {
    case .human: [:]
    case .agent: [
      .backgroundColor: ground, .underlineColor: NotebookWorkspace.ink,
      .underlineStyle: NSUnderlineStyle.single.rawValue,
    ]
    case .notRecorded: [
      .underlineColor: NotebookWorkspace.quiet,
      .underlineStyle: NSUnderlineStyle.single.rawValue | NSUnderlineStyle.patternDot.rawValue,
    ]
    }
  }

  /// Marks the words DRAWN at a place of WHOLE that stand for SOURCE, which starts at START of this text.
  func mark(_ whole: NSMutableAttributedString, at drawn: NSRange, source: String, start: Int) {
    let words = Array((whole.string as NSString).substring(with: drawn).utf16), text = Array(source.utf16)
    var head = 0, tail = 0
    let most = min(words.count, text.count)
    while head < most, words[head] == text[head] { head += 1 }
    while tail < most - head, words[words.count - 1 - tail] == text[text.count - 1 - tail] { tail += 1 }
    func exact(_ length: Int, drawn at: Int, source from: Int) {
      let place = self.from + start + from
      for (range, run) in authors.pieces(in: NSRange(location: place, length: length)) where run.by != .human {
        let marked = NSRange(location: drawn.location + at + range.location - place, length: range.length)
        whole.addAttributes(Self.attributes(run.by), range: marked)
      }
    }
    exact(head, drawn: 0, source: 0)
    exact(tail, drawn: words.count - tail, source: text.count - tail)
    // A formula, a box or a name in place of what was written is one sign for all of it.
    let middle = NSRange(location: drawn.location + head, length: words.count - head - tail)
    let source = NSRange(location: from + start + head, length: text.count - head - tail)
    let writers = authors.pieces(in: source).map(\.run.by)
    guard middle.length > 0, let writer = [NotebookWriter.agent, .notRecorded].first(where: writers.contains)
    else { return }
    whole.addAttributes(Self.attributes(writer), range: middle)
  }
}

/// What the owner's store knows of the text of agents on a page, and the older lines whose writers a review proves.
struct NotebookAuthorship: Codable {
  struct Line: Codable {
    let blockID: String
    let authors: [NotebookAuthorRun]
  }
  struct Source: Codable, Equatable {
    let reference: String
    let kind: String
    var agent: String?
    var conversation: String?
    var message: String?
    var accepted: String?
  }
  /// The kind of a source that is a message of a conversation in the app.
  static let message = "message"
  let lines: [Line]
  let sources: [Source]
}

/// What a page keeps about writers beside its answer from the store.
struct NotebookAuthorsView {
  /// Kept for the window, and off when it opens. The main page says it for the pages that it shows.
  var isShown = false
  /// The proven lines with the text they are about.
  var proven: [String: (text: String, authors: NotebookAuthors)] = [:]
  var sources: [String: NotebookAuthorship.Source] = [:]
  /// The page and its revision that they were last asked for.
  var asked: [String?] = []
  /// The open line. Nil while only a person writes in it and nothing asks.
  var line: NotebookOpenLine?
  var steps = NotebookLineSteps()
  private var base = 0
  var isTinted = false

  /// Each state of the open line in the store has a number of its own, for as long as the window is there.
  mutating func nextBase() -> Int {
    base += 1
    return base
  }
}

@MainActor
extension NotebookWorkspace {
  /// The code of the choice in the View menu and in Jump to.
  static let authorsCommand = "authors"
  var showsAuthors: Bool { (host ?? self).writers.isShown }

  func toggleAuthors() {
    let main = host ?? self
    main.writers.isShown.toggle()
    Self.markMenu(NSApp?.mainMenu, isShown: main.writers.isShown)
    main.redrawRows()
    for page in main.family {
      page.tintEditor()
      page.askAuthors()
    }
  }

  static func markMenu(_ menu: NSMenu?, isShown: Bool) {
    for item in (menu?.items ?? []).flatMap({ [$0] + ($0.submenu?.items ?? []) })
    where item.representedObject as? String == authorsCommand { item.state = isShown ? .on : .off }
  }

  /// Who wrote BLOCK. Without a record that fits its text it is not recorded.
  func authors(of block: NotebookBlock) -> NotebookAuthors {
    let length = block.text.utf16.count
    if block.author == .human { return NotebookAuthors([NotebookAuthorRun(length: length, by: .human)]) }
    if let runs = block.authors, runs.allSatisfy({ $0.length > 0 }) {
      let said = NotebookAuthors(runs)
      if said.length == length { return said }
    }
    if let proof = writers.proven[block.id], proof.text == block.text { return proof.authors }
    return NotebookAuthors([NotebookAuthorRun(length: length, by: .notRecorded)])
  }

  /// What the row of BLOCK shows. Nearly every line is a person's or not recorded, and costs nothing.
  func lineAuthors(_ block: NotebookBlock?) -> NotebookLineAuthors {
    guard let block, showsAuthors || block.authors != nil || writers.proven[block.id] != nil else { return .init() }
    let said = authors(of: block)
    return NotebookLineAuthors(mark: said.mark, shown: showsAuthors && !block.text.isEmpty ? said : nil)
  }

  /// Asks for the older lines whose writers a review proves, once for each revision, while authors are shown.
  func askAuthors() {
    guard showsAuthors, !isFarDay, let response, writers.asked != [response.pageID, response.revision],
      response.blocks.contains(where: { $0.author == nil && !$0.text.isEmpty })
    else { return }
    let asked = [response.pageID, response.revision]
    writers.asked = asked
    readAuthorship { [weak self] failure in
      if failure != nil, self?.writers.asked == asked { self?.writers.asked = [] }
    }
  }

  /// Reads the sources and the proven lines of the page. DONE gets the reason when they cannot be read.
  func readAuthorship(_ done: @escaping (_ failure: String?) -> Void) {
    guard let project, let onRequest, let response, let page = response.pageID else { return }
    let request = NotebookRequest(
      action: Self.authorsCommand, project: project, projectID: response.projectID, revision: nil, pageID: page,
      blockID: nil, text: nil)
    onRequest(request) { [weak self] result in
      DispatchQueue.main.async {
        guard let self, self.project == project, self.response?.pageID == page else { return }
        switch result {
        case .success(let answer):
          if let found = answer.authorship { self.take(found, of: answer.blocks) }
          done(answer.authorship == nil ? "Authors not reported" : nil)
        case .failure(let error): done(error.localizedDescription)
        }
      }
    }
  }

  func take(_ found: NotebookAuthorship, of blocks: [NotebookBlock]) {
    let texts = Dictionary(blocks.map { ($0.id, $0.text) }) { first, _ in first }
    writers.proven = found.lines.reduce(into: [:]) { proven, line in
      let said = NotebookAuthors(line.authors)
      if let text = texts[line.blockID], said.length == text.utf16.count { proven[line.blockID] = (text, said) }
    }
    writers.sources = Dictionary(found.sources.map { ($0.reference, $0) }) { first, _ in first }
    if !found.lines.isEmpty { redrawRows() }
    tintEditor()
  }

  // MARK: The open line

  /// Marks the words in the editor. They are no part of its text, of its undo or of what is saved.
  func tintEditor() {
    guard let manager = editor.layoutManager, showsAuthors || writers.isTinted, !editor.hasMarkedText() else { return }
    let all = NSRange(location: 0, length: (editor.string as NSString).length)
    for key in NotebookAuthorTint.keys {
      manager.removeTemporaryAttribute(key, forCharacterRange: all)
    }
    writers.isTinted = showsAuthors
    guard showsAuthors, response != nil else { return }
    for (range, run) in openLine().words.authors.pieces(in: all) where run.by != .human {
      manager.addTemporaryAttributes(NotebookAuthorTint.attributes(run.by), forCharacterRange: range)
    }
  }

  /// The open line was saved while a person writes on, and its row stays: only its mark is new.
  func refreshOpenMark() {
    guard matches == nil, let row = visibleBlocks.firstIndex(where: { $0.id == state.blockID }) else { return }
    let cell = table.view(atColumn: 0, row: row, makeIfNecessary: false) as? NotebookCanvasRow
    if cell?.show(lineAuthors(visibleBlocks[row])) == true { fitRow() }
    tintEditor()
  }
}
