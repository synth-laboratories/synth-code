// Code, a table or an image in a block that is read. The store says where each part stands (notebook_page_blocks.py), and
// here it is only drawn: nothing of a note is read as HTML, and an image comes from the project or not at all.
import AppKit

/// One part of a block. Its places count the block's own text as UTF-16.
struct NotebookPart: Codable, Equatable {
  enum Kind: String, Codable { case words, code, table, image }
  enum Align: String, Codable {
    case left, center, right
    var text: NSTextAlignment { self == .center ? .center : self == .right ? .right : .left }
  }

  let kind: Kind
  let start: Int
  let end: Int
  var language: String? = nil
  var from: Int? = nil
  var to: Int? = nil
  var align: [Align]? = nil
  /// The start and the end of each cell. The first row is the head.
  var rows: [[[Int]]]? = nil
  var alt: String? = nil
  var path: String? = nil
  var refusal: String? = nil
  /// How much of the part is drawn, when that is not all.
  var limited: String? = nil
}

extension NotebookBlock {
  /// Its columns and spaces matter, so it is written in letters of one width.
  var alignsText: Bool { parts?.contains { $0.kind == .code || $0.kind == .table } == true }
}

/// The images of the pages. One is asked for once, and again after the page is read anew.
@MainActor
final class NotebookPageImages {
  enum Shown {
    case coming
    case image(NSImage)
    case refused(String)
  }
  static let unavailable = "Image not loaded"

  /// Asks the project for the image at a path.
  var load: ((String, @escaping (Shown) -> Void) -> Void)?
  var onLoaded: (() -> Void)?
  private var known: [String: Shown] = [:]
  private var asked: Set<String> = []
  private var project = UUID()

  func shown(_ path: String) -> Shown {
    if let load, asked.insert(path).inserted {
      let asker = project
      load(path) { [weak self] answer in
        guard let self, self.project == asker else { return }
        self.known[path] = answer
        self.onLoaded?()
      }
    }
    return known[path] ?? (load == nil ? .refused(Self.unavailable) : .coming)
  }

  /// The files may have changed. An image stays in sight until the new one is there.
  func renew() { asked = [] }

  /// Another project has other files at the same paths.
  func forget() {
    project = UUID()
    known = [:]
    asked = []
  }

  /// Asks for the images of the project that WORKSPACE shows through SUBMIT, which runs an action of the notebook.
  func ask(
    for workspace: NotebookWorkspace,
    submit: @escaping (String, [String: Any], @escaping (Result<[String: Any], Error>) -> Void) -> Void
  ) {
    load = { [weak workspace] path, reply in
      guard let workspace, let project = workspace.project, let id = workspace.state.projectID
      else { return reply(.refused(Self.unavailable)) }
      submit(project, ["action": "files/image", "params": ["path": path], "project_id": id]) { answer in
        reply((try? answer.get()).map(Self.read) ?? .refused(Self.unavailable))
      }
    }
  }

  /// The answer of `files/image`.
  static func read(_ answer: [String: Any]) -> Shown {
    if let refusal = answer["refusal"] as? String { return .refused(refusal) }
    guard let text = answer["base64"] as? String, let data = Data(base64Encoded: text), let image = NSImage(data: data),
      let width = answer["width"] as? Int, let height = answer["height"] as? Int, width > 0, height > 0
    else { return .refused(unavailable) }
    image.size = NSSize(width: width, height: height)
    return .image(image)
  }
}

@MainActor
struct NotebookPartsText {
  private static let maxImage = NSSize(width: 640, height: 400)
  private static let small = NSFont.systemFont(ofSize: 11, weight: .medium)
  static let code = NSFont.monospacedSystemFont(ofSize: 13, weight: .regular)

  let block: NotebookBlock
  let images: NotebookPageImages
  let width: CGFloat
  var authors: NotebookAuthors? = nil

  /// The block as it is read, or nil when it holds words only.
  static func drawn(
    _ block: NotebookBlock?, images: NotebookPageImages?, width: CGFloat, authors: NotebookAuthors? = nil
  ) -> NSAttributedString? {
    guard let block, let parts = block.parts, let images else { return nil }
    let text = NotebookPartsText(block: block, images: images, width: width, authors: authors)
    let whole = NSMutableAttributedString()
    for part in parts {
      if whole.length > 0 { Self.endLine(whole) }
      switch part.kind {
      case .words: whole.append(text.words(part))
      case .code: whole.append(text.code(part))
      case .table: whole.append(text.table(part))
      case .image: whole.append(text.image(part))
      }
      if let limited = part.limited {
        Self.endLine(whole)
        whole.append(Self.note(limited, color: NotebookWorkspace.warn))
      }
    }
    return whole
  }

  /// The line end belongs to the paragraph before it, with the box that is drawn around it.
  private static func endLine(_ text: NSMutableAttributedString) {
    text.append(NSAttributedString(string: "\n", attributes: text.attributes(at: text.length - 1, effectiveRange: nil)))
    // The end of a cell is as wide as the cell, and nobody wrote it.
    for key in NotebookAuthorTint.keys { text.removeAttribute(key, range: NSRange(location: text.length - 1, length: 1)) }
  }

  private static func note(_ words: String, color: NSColor) -> NSAttributedString {
    NSAttributedString(string: words, attributes: [
      .font: small, .foregroundColor: color, .paragraphStyle: NotebookLineSpace.style,
    ])
  }

  private func piece(_ start: Int, _ end: Int) -> String {
    let source = block.text as NSString
    guard 0 <= start, start <= end, end <= source.length else { return "" }
    return source.substring(with: NSRange(location: start, length: end - start))
  }

  /// The text between two places, with its marks, formulas and links. A paragraph needs one character to be drawn.
  private func inline(_ start: Int, _ end: Int, question: Bool) -> NSMutableAttributedString {
    let words = piece(start, end)
    return NSMutableAttributedString(attributedString: NotebookInlineFormatter.attributedString(
      for: words.isEmpty ? "\u{200B}" : words, links: (block.links ?? []).map { $0.moved(by: -start) }, macros: block.macros ?? [], question: question,
      tint: words.isEmpty ? nil : authors.map { NotebookAuthorTint(authors: $0, from: start) }))
  }

  private func words(_ part: NotebookPart) -> NSAttributedString {
    NotebookLineSpace.spaced(inline(part.start, part.end, question: block.question))
  }

  private static func box(_ box: NSTextBlock, padding: NSSize) -> NSTextBlock {
    for edge in [NSRectEdge.minX, .maxX] { box.setWidth(padding.width, type: .absoluteValueType, for: .padding, edge: edge) }
    for edge in [NSRectEdge.minY, .maxY] { box.setWidth(padding.height, type: .absoluteValueType, for: .padding, edge: edge) }
    box.setWidth(1, type: .absoluteValueType, for: .border)
    box.setBorderColor(.separatorColor)
    return box
  }

  private func code(_ part: NotebookPart) -> NSAttributedString {
    let box = Self.box(NSTextBlock(), padding: NSSize(width: 8, height: 5))
    // Without a width of its own the box is as narrow as one letter.
    box.setContentWidth(max(1, width - 22), type: .absoluteValueType)
    box.backgroundColor = NotebookInlineFormatter.codeBackground
    let style = NSMutableParagraphStyle()
    style.textBlocks = [box]
    style.lineSpacing = NotebookLineSpace.between
    style.lineBreakMode = .byCharWrapping
    style.tabStops = []
    style.defaultTabInterval = 4 * Self.code.maximumAdvancement.width
    let whole = NSMutableAttributedString()
    if let language = part.language, !language.isEmpty {
      whole.append(NSAttributedString(string: language + "\n", attributes: [
        .font: Self.small, .foregroundColor: NotebookWorkspace.quiet,
      ]))
    }
    let words = piece(part.from ?? 0, part.to ?? 0)
    let head = whole.length
    whole.append(NSAttributedString(string: words.isEmpty ? "\u{200B}" : words, attributes: [
      .font: Self.code, .foregroundColor: NotebookWorkspace.text,
    ]))
    if let authors, !words.isEmpty {
      NotebookAuthorTint(authors: authors).mark(
        whole, at: NSRange(location: head, length: whole.length - head), source: words, start: part.from ?? 0)
    }
    whole.addAttribute(.paragraphStyle, value: style, range: NSRange(location: 0, length: whole.length))
    return whole
  }

  private func table(_ part: NotebookPart) -> NSAttributedString {
    let (rows, align) = (part.rows ?? [], part.align ?? [])
    let grid = NSTextTable()
    grid.numberOfColumns = align.count
    grid.collapsesBorders = true
    grid.setContentWidth(max(1, width - 4), type: .absoluteValueType)
    let whole = NSMutableAttributedString()
    for (row, cells) in rows.enumerated() {
      for (column, cell) in cells.enumerated() where cell.count == 2 && column < align.count {
        if whole.length > 0 { Self.endLine(whole) }
        let words = inline(cell[0], cell[1], question: row == 0)
        words.mutableString.replaceOccurrences(
          of: "\\|", with: "|", range: NSRange(location: 0, length: words.length))
        let style = NSMutableParagraphStyle()
        style.alignment = align[column].text
        style.textBlocks = [Self.box(
          NSTextTableBlock(table: grid, startingRow: row, rowSpan: 1, startingColumn: column, columnSpan: 1),
          padding: NSSize(width: 7, height: 3))]
        words.addAttribute(.paragraphStyle, value: style, range: NSRange(location: 0, length: words.length))
        whole.append(words)
      }
    }
    return whole
  }

  private func image(_ part: NotebookPart) -> NSAttributedString {
    let path = part.path ?? "", name = part.alt.flatMap { $0.isEmpty ? nil : $0 } ?? path
    let shown = part.refusal.map(NotebookPageImages.Shown.refused) ?? images.shown(path)
    switch shown {
    case .coming: return Self.note(name, color: NotebookWorkspace.quiet)
    case .refused(let reason):
      let whole = NSMutableAttributedString(attributedString: Self.note(name + "\n", color: NotebookWorkspace.text))
      whole.append(Self.note(reason, color: NotebookWorkspace.warn))
      return whole
    case .image(let image):
      let most = NSSize(width: max(1, min(width, Self.maxImage.width)), height: Self.maxImage.height)
      let scale = min(1, most.width / image.size.width, most.height / image.size.height)
      let mark = NSTextAttachment()
      mark.image = image
      mark.bounds = NSRect(x: 0, y: 0, width: image.size.width * scale, height: image.size.height * scale)
      return NotebookLineSpace.spaced(NSAttributedString(attachment: mark))
    }
  }
}

/// Draws a block with parts. A label does not draw the boxes of a text.
@MainActor
final class NotebookPartsView: NSView {
  /// How much wider a row is than the width its height was measured for.
  static let slack: CGFloat = 25
  var lines: NotebookRowLines? { didSet { needsDisplay = true } }
  override var isFlipped: Bool { true }
  override func draw(_ dirtyRect: NSRect) { lines?.draw(in: dirtyRect) }
}

/// What the keys do in a block with code or a table, by the fences of `Fence` in notebook_page_blocks.py.
enum NotebookTypedBlocks {
  private static let rule = #"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$"#

  private static func opening(_ line: Substring) -> (mark: Character, size: Int)? {
    let body = line.drop { $0 == " " }
    guard line.count - body.count <= 3, let mark = body.first, mark == "`" || mark == "~" else { return nil }
    let size = body.prefix { $0 == mark }.count
    guard size >= 3, mark == "~" || !body.dropFirst(size).contains("`") else { return nil }
    return (mark, size)
  }

  /// How many characters stand before the closing fence in LINE.
  private static func closing(_ line: Substring, _ open: (mark: Character, size: Int)) -> Int? {
    var body = line
    while body.last?.isWhitespace == true { body.removeLast() }
    let size = body.reversed().prefix { $0 == open.mark }.count
    let before = body.dropLast(size)
    guard size >= open.size, before.allSatisfy(\.isWhitespace) || (open.mark == "`" && !before.contains("`")) else { return nil }
    return before.utf16.count
  }

  /// Whether what is typed at CARET, in UTF-16, is code.
  static func inCode(_ text: String, caret: Int) -> Bool {
    var open: (mark: Character, size: Int)?
    var at = 0
    for line in text.split(separator: "\n", omittingEmptySubsequences: false) {
      let end = at + line.utf16.count
      if let fence = open {
        if let mark = closing(line, fence) {
          if caret <= at + mark { return true }
          open = nil
        }
      } else if let fence = opening(line) {
        if caret < end { return false }
        open = fence
      }
      if caret <= end { return open != nil }
      at = end + 1
    }
    return open != nil
  }

  /// Whether TEXT ends in code: between fences, or after a single mark of code in its last line.
  static func endsInCode(_ text: String) -> Bool {
    if inCode(text, caret: text.utf16.count) { return true }
    let line = text.split(separator: "\n", omittingEmptySubsequences: false).last ?? ""
    return opening(line) == nil && line.filter { $0 == "`" }.count % 2 == 1
  }

  /// Return makes a new line in code and in a table, and a new block in any other text.
  static func keepsReturn(_ text: String, caret: Int) -> Bool {
    if inCode(text, caret: caret) { return true }
    let source = text as NSString
    guard caret <= source.length else { return false }
    let line = source.substring(with: source.lineRange(for: NSRange(location: caret, length: 0)))
    return line.drop { $0 == " " }.first == "|"
  }

  /// Whether TEXT starts with code or a table, which a mark before it would end.
  static func begins(_ text: String) -> Bool {
    let lines = text.split(separator: "\n", maxSplits: 2, omittingEmptySubsequences: false).prefix(2)
    guard let first = lines.first else { return false }
    return holds(String(first)) || first.contains("|") && holds(lines.joined(separator: "\n"))
  }

  /// Whether RAW has code or a table, whose lines and spaces are pasted as they are.
  static func holds(_ raw: String) -> Bool {
    var last: Substring = ""
    for line in raw.split(separator: "\n", omittingEmptySubsequences: false) {
      let body = line.drop { "\t -*+".contains($0) }
      if opening(body) != nil || last.contains("|") && line.contains("-") && line.contains("|")
        && line.range(of: rule, options: .regularExpression) != nil { return true }
      last = line
    }
    return false
  }
}
