// A reference to a block or an embed of it, in the block a person writes in: its words, as one piece. The text keeps the reference as
// it is stored, so what is saved, copied, searched and undone never sees the words.
import AppKit

@MainActor
final class NotebookReferenceTokens: NSObject, @preconcurrency NSLayoutManagerDelegate {
  /// The link to a page. A name that more pages have needs the identity of its page.
  nonisolated static func link(_ title: String, _ id: String, shared: Bool) -> String {
    "[[" + title + (shared ? "|" + id : "") + "]]"
  }

  struct Token: Equatable {
    let range: NSRange
    let words: String
  }

  /// The longest words of a token. A person knows the block by its start.
  private static let longest = 48
  private static let pattern = try! NSRegularExpression(pattern: 
    #"\{\{embed:[^\S\n]*\(\(([^()\n]+)\)\)[^\S\n]*\}\}|\(\(([^()\n]+)\)\)"#)
  /// The words of each block that is referred to, by the reference between its brackets.
  private(set) var words: [String: String] = [:]
  /// The references whose words the store was asked for.
  var asked = Set<String>()

  /// True when a word is new or another one.
  func learn(_ more: [String: String]) -> Bool {
    let known = words
    for (reference, text) in more {
      let line = text.split(whereSeparator: \.isNewline).first.map(String.init) ?? ""
      let short = line.count > Self.longest ? line.prefix(Self.longest - 1).trimmingCharacters(in: .whitespaces) + "…" : line
      // A token is one word to a line of text. The spaces at its ends are its edges.
      let whole = short.replacingOccurrences(of: " ", with: "\u{A0}").replacingOccurrences(of: "-", with: "\u{2011}")
      words[reference] = short.isEmpty ? nil : "\u{A0}" + whole + "\u{A0}"
    }
    return words != known
  }

  /// Each reference of TEXT, with its place. That of an embed has the braces too.
  private static func references(in text: String) -> [(name: String, range: NSRange)] {
    guard text.contains("((") else { return [] }
    let source = text as NSString
    return pattern.matches(in: text, range: NSRange(location: 0, length: source.length)).map { match in
      let name = match.range(at: 1).location == NSNotFound ? match.range(at: 2) : match.range(at: 1)
      return (source.substring(with: name), match.range)
    }
  }

  func tokens(in text: String) -> [Token] {
    Self.references(in: text).compactMap { reference in
      words[reference.name].map { Token(range: reference.range, words: $0) }
    }
  }

  /// The references of TEXT whose words nobody has looked for yet.
  func unknown(in text: String) -> Set<String> {
    Set(Self.references(in: text).map(\.name)).filter { words[$0] == nil && !asked.contains($0) }
  }

  /// TEXT of a block in one line, as a reference to it reads. What it refers to itself is not known here.
  static func reading(_ text: String) -> String {
    let source = NSMutableString(string: text)
    for reference in references(in: text).reversed() { source.replaceCharacters(in: reference.range, with: "…") }
    return (source as String).split(whereSeparator: \.isWhitespace).joined(separator: " ")
  }

  static func attributes(_ font: NSFont?) -> [NSAttributedString.Key: Any] {
    [.font: font ?? NotebookWorkspace.font(false), .foregroundColor: NotebookWorkspace.ink]
  }

  /// The room words take in a line. A view that has no width yet still gives them some.
  static func size(_ words: String, _ font: NSFont?, in container: NSTextContainer) -> NSSize {
    let size = (words as NSString).size(withAttributes: attributes(font))
    return NSSize(
      width: max(1, min(ceil(size.width), container.size.width - 2 * container.lineFragmentPadding)), height: size.height)
  }

  private func token(startingAt index: Int, in manager: NSLayoutManager) -> Token? {
    tokens(in: manager.textStorage?.string ?? "").first { $0.range.location == index }
  }

  // The first character of a reference takes the room of the words, and the others take none.
  func layoutManager(
    _ manager: NSLayoutManager, shouldGenerateGlyphs glyphs: UnsafePointer<CGGlyph>,
    properties: UnsafePointer<NSLayoutManager.GlyphProperty>, characterIndexes: UnsafePointer<Int>, font: NSFont,
    forGlyphRange range: NSRange
  ) -> Int {
    let tokens = tokens(in: manager.textStorage?.string ?? "")
    guard !tokens.isEmpty else { return 0 }
    var changed = Array(UnsafeBufferPointer(start: properties, count: range.length))
    for at in changed.indices {
      guard let token = tokens.first(where: { $0.range.contains(characterIndexes[at]) }) else { continue }
      changed[at] = characterIndexes[at] == token.range.location ? .controlCharacter : .null
    }
    manager.setGlyphs(
      glyphs, properties: changed, characterIndexes: characterIndexes, font: font, forGlyphRange: range)
    return range.length
  }

  /// The line that is written in stands as far from the next as the lines that are read.
  func layoutManager(
    _ manager: NSLayoutManager, lineSpacingAfterGlyphAt glyph: Int, withProposedLineFragmentRect rect: NSRect
  ) -> CGFloat { NotebookLineSpace.between }

  func layoutManager(
    _ manager: NSLayoutManager, shouldUse action: NSLayoutManager.ControlCharacterAction,
    forControlCharacterAt index: Int
  ) -> NSLayoutManager.ControlCharacterAction {
    token(startingAt: index, in: manager) == nil ? action : .whitespace
  }

  func layoutManager(
    _ manager: NSLayoutManager, boundingBoxForControlGlyphAt glyph: Int, for container: NSTextContainer,
    proposedLineFragment line: NSRect, glyphPosition: NSPoint, characterIndex: Int
  ) -> NSRect {
    guard let token = token(startingAt: characterIndex, in: manager) else { return .zero }
    let width = Self.size(token.words, container.textView?.font, in: container).width
    return NSRect(x: glyphPosition.x, y: glyphPosition.y, width: width, height: line.height)
  }
}

extension NSRange {
  /// Strictly inside, where a caret would stand between two characters of the range.
  func holds(_ place: Int) -> Bool { place > location && place < upperBound }
}

@MainActor
extension NotebookBlockTextView {
  /// The text as it is seen.
  var shown: String {
    let text = NSMutableString(string: string)
    for token in references.tokens(in: string).reversed() {
      text.replaceCharacters(in: token.range, with: token.words)
    }
    return text as String
  }

  func learn(_ words: [String: String]) {
    layoutManager?.delegate = references
    if references.learn(words) { redrawTokens() }
  }

  func redrawTokens() {
    guard let manager = layoutManager, !references.words.isEmpty else { return }
    let all = NSRange(location: 0, length: (string as NSString).length)
    manager.invalidateGlyphs(forCharacterRange: all, changeInLength: 0, actualCharacterRange: nil)
    manager.invalidateLayout(forCharacterRange: all, actualCharacterRange: nil)
    needsDisplay = true
  }

  /// Where the words of a token stand in this view.
  func place(of token: NotebookReferenceTokens.Token) -> NSRect {
    guard let manager = layoutManager, let container = textContainer else { return .zero }
    manager.ensureLayout(for: container)
    let glyph = manager.glyphIndexForCharacter(at: token.range.location)
    let line = manager.lineFragmentRect(forGlyphAt: glyph, effectiveRange: nil)
    let start = manager.location(forGlyphAt: glyph)
    let size = NotebookReferenceTokens.size(token.words, font, in: container)
    return NSRect(
      x: textContainerOrigin.x + line.minX + start.x,
      y: textContainerOrigin.y + line.minY + start.y - (font?.ascender ?? 0),
      width: size.width, height: size.height)
  }

  func drawTokens() {
    for token in references.tokens(in: string) {
      let place = place(of: token)
      NotebookWorkspace.ink.withAlphaComponent(0.12).setFill()
      NSBezierPath(roundedRect: place, xRadius: 4, yRadius: 4).fill()
      (token.words as NSString).draw(
        with: place, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine],
        attributes: NotebookReferenceTokens.attributes(font))
    }
  }

  /// A caret never stands inside a token: it goes on the way it went, or to the nearer end.
  func outside(_ range: NSRange) -> NSRange {
    let tokens = references.tokens(in: string)
    let old = selectedRange()
    if range.length == 0 {
      guard let token = tokens.first(where: { $0.range.holds(range.location) })?.range else { return range }
      let forward = old.length == 0 && old.location == token.location
      let back = old.length == 0 && old.location == token.upperBound
      let nearer = range.location - token.location > token.upperBound - range.location
      return NSRange(location: forward || !back && nearer ? token.upperBound : token.location, length: 0)
    }
    var (start, end) = (range.location, range.upperBound)
    for token in tokens.map(\.range) {
      if token.holds(start) { start = start > old.location && old.length > 0 ? token.upperBound : token.location }
      if token.holds(end) { end = end < old.upperBound && old.length > 0 ? token.location : token.upperBound }
    }
    return NSRange(location: start, length: max(0, end - start))
  }

  /// Takes away the token at the caret. False when there is none.
  func deleteToken(before: Bool) -> Bool {
    let caret = selectedRange()
    guard caret.length == 0, let token = references.tokens(in: string).map(\.range).first(where: {
      (before ? $0.upperBound : $0.location) == caret.location
    }) else { return false }
    insertText("", replacementRange: token)
    return true
  }
}

@MainActor
extension NotebookWorkspace {
  /// Finds the words of references that were pasted or typed: on this page at once, elsewhere from the store.
  func learnReferences() {
    let unknown = editor.references.unknown(in: editor.string)
    guard !unknown.isEmpty, let project, let onRequest else { return }
    let open = generation
    for reference in unknown {
      let id = reference.trimmingCharacters(in: .whitespaces)
      if let block = response?.blocks.first(where: { $0.id == id }) {
        editor.learn([reference: NotebookReferenceTokens.reading(block.reading)])
        continue
      }
      editor.references.asked.insert(reference)
      onRequest(NotebookRequest(
        action: "complete", project: project, projectID: state.projectID, revision: state.revision, pageID: nil,
        blockID: state.blockID, text: id, suffix: "block")
      ) { [weak self] result in
        DispatchQueue.main.async {
          guard let self, self.generation == open else { return }
          guard case .success(let value) = result else {
            self.editor.references.asked.remove(reference)
            return
          }
          guard let match = value.matches?.first(where: { $0.blockID == id }) else { return }
          self.editor.learn([reference: NotebookReferenceTokens.reading(match.excerpt)])
          self.fitRow()
        }
      }
    }
  }
}

extension NotebookBlock {
  /// The words of the blocks this one refers to, by the reference in its text.
  var referenceWords: [(String, String)] {
    (links ?? []).compactMap { link in
      guard link.kind != .page, let token = link.token(in: text), let open = token.range(of: "(("),
        let close = token.range(of: "))", options: .backwards), open.upperBound < close.lowerBound
      else { return nil }
      return (String(token[open.upperBound..<close.lowerBound]), link.label)
    }
  }
}

// MARK: What VoiceOver reads

/// VoiceOver counts characters. A reference is its words to a person who hears the line too, so every place it asks
/// about is a place in the words, and every place it gets back as well.
@MainActor
extension NotebookBlockTextView {
  /// The same length as what is drawn, with the spaces and hyphens that are spoken as such.
  private var heard: String {
    shown.replacingOccurrences(of: "\u{A0}", with: " ").replacingOccurrences(of: "\u{2011}", with: "-")
  }

  /// PLACE in the text as heard for one in the text as stored, or the other way. A place in a token goes to its end.
  private func moved(_ place: Int, toStored: Bool, up: Bool) -> Int {
    var shift = 0
    for token in references.tokens(in: string) {
      let words = (token.words as NSString).length
      let start = token.range.location + (toStored ? shift : 0)
      if place <= start { break }
      if place < start + (toStored ? words : token.range.length) {
        return token.range.location + (toStored ? 0 : shift) + (up ? (toStored ? token.range.length : words) : 0)
      }
      shift += words - token.range.length
    }
    return place + (toStored ? -shift : shift)
  }

  private func moved(_ range: NSRange, toStored: Bool) -> NSRange {
    guard range.location != NSNotFound else { return range }
    let start = moved(range.location, toStored: toStored, up: false)
    return NSRange(
      location: start,
      length: range.length == 0 ? 0 : moved(range.upperBound, toStored: toStored, up: true) - start)
  }

  private func stored(_ range: NSRange) -> NSRange { moved(range, toStored: true) }
  private func heard(_ range: NSRange) -> NSRange { moved(range, toStored: false) }
  private func heard(at range: NSRange) -> NSRange? {
    let all = NSRange(location: 0, length: (heard as NSString).length)
    return range.location <= all.length ? NSIntersectionRange(range, all) : nil
  }

  override func accessibilityValue() -> String? { heard }
  override func accessibilityNumberOfCharacters() -> Int { (heard as NSString).length }
  override func accessibilityString(for range: NSRange) -> String? {
    heard(at: range).map { (heard as NSString).substring(with: $0) }
  }
  override func accessibilityAttributedString(for range: NSRange) -> NSAttributedString? {
    guard !references.tokens(in: string).isEmpty else { return super.accessibilityAttributedString(for: range) }
    return accessibilityString(for: range).map { NSAttributedString(string: $0) }
  }
  override func accessibilitySelectedText() -> String? { accessibilityString(for: heard(selectedRange())) }
  override func accessibilitySelectedTextRange() -> NSRange { heard(super.accessibilitySelectedTextRange()) }
  override func setAccessibilitySelectedTextRange(_ range: NSRange) {
    super.setAccessibilitySelectedTextRange(stored(range))
  }
  override func accessibilityVisibleCharacterRange() -> NSRange { heard(super.accessibilityVisibleCharacterRange()) }
  override func accessibilityLine(for index: Int) -> Int {
    super.accessibilityLine(for: moved(index, toStored: true, up: false))
  }
  override func accessibilityRange(forLine line: Int) -> NSRange { heard(super.accessibilityRange(forLine: line)) }
  override func accessibilityRange(for point: NSPoint) -> NSRange { heard(super.accessibilityRange(for: point)) }
  override func accessibilityRange(for index: Int) -> NSRange {
    let place = moved(index, toStored: true, up: false)
    guard references.tokens(in: string).contains(where: { $0.range.contains(place) }) else {
      return heard(super.accessibilityRange(for: place))
    }
    return (heard as NSString).rangeOfComposedCharacterSequence(at: index)
  }
  override func accessibilityFrame(for range: NSRange) -> NSRect { super.accessibilityFrame(for: stored(range)) }
}
