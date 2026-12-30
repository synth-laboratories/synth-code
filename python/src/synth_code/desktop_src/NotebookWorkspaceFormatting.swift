// SUB-1145. Pure AppKit inline Markdown, math, and link styling for inactive outline rows.
import AppKit

enum NotebookFormula {
  case drawn(NSAttributedString)
  /// Its picture is on the way, and the rows are drawn again when it is there.
  case coming
  /// It only defines macros, so it is small and muted, as it was written.
  case definition
  /// It cannot be typeset, so it is shown as it was written, with the reason on hover.
  case source(reason: String?)
}

/// A formula of a text, by the UTF-16 offsets where it starts and ends.
struct NotebookFormulaPlace {
  let start: Int, end: Int
  let shown: NotebookFormula
}

/// What the page asks about formulas. MACROS are the earlier lines of the page that define what the text uses. The app's one reader answers. The notebook builds without it, and
/// then every text stands as it was written.
@MainActor
struct NotebookFormulaReading {
  var places: (_ text: String, _ macros: [String]) -> [NotebookFormulaPlace] = { _, _ in [] }
  /// The text with each formula in words, for VoiceOver.
  var spoken: (_ text: String, _ macros: [String]) -> String = { text, _ in text }
  /// The text with each formula in one line of plain text, for a tooltip.
  var plain: (_ text: String) -> String = { $0 }
  /// A text that was cut, without a formula that lost its end.
  var whole: (_ cut: String) -> String = { $0 }
}

/// The box at the start of a line, as `notebook_line_marks.line_task` reads it. Any other spelling is text.
struct NotebookLineTask: Equatable {
  private static let forms = (open: "{{[[TODO]]}}", done: "{{[[DONE]]}}")
  /// How far the drawn box reaches under the line it stands on.
  static let sink: CGFloat = 2.5
  let done: Bool
  /// The line without its box.
  let words: String

  init?(_ text: String) {
    done = text.hasPrefix(Self.forms.done)
    guard done || text.hasPrefix(Self.forms.open) else { return nil }
    let rest = text.dropFirst(Self.forms.open.count)
    words = String(rest.first == " " ? rest.dropFirst() : rest)
  }

  /// TEXT with an open box, or without the box it has.
  static func marked(_ text: String) -> String { NotebookLineTask(text)?.words ?? forms.open + " " + text }

  /// TEXT with its box in the other state. Nothing else of it changes.
  static func turned(_ text: String) -> String? {
    guard let task = NotebookLineTask(text) else { return nil }
    return (task.done ? forms.open : forms.done) + text.dropFirst(forms.open.count)
  }

  @MainActor var picture: NSAttributedString {
    let mark = NSTextAttachment()
    mark.image = NSImage(systemSymbolName: done ? "checkmark.square.fill" : "square", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 14, weight: .regular)
        .applying(.init(paletteColors: done ? [NotebookWorkspace.onInk, NotebookWorkspace.ink] : [NotebookWorkspace.quiet])))
    mark.bounds = NSRect(x: 0, y: -Self.sink, width: 15, height: 15)
    let drawn = NSMutableAttributedString(attachment: mark)
    drawn.append(NSAttributedString(string: "\u{2002}"))
    drawn.addAttribute(.font, value: NotebookWorkspace.font(false), range: NSRange(location: 0, length: drawn.length))
    return drawn
  }
}

/// `# `, `## ` or `### ` before the words of a line, after its box when it has one. The rest of the block is text.
struct NotebookLineHeading: Equatable {
  private static let mark = "# "
  private static let sizes: [CGFloat] = [20, 17, 15]
  let level: Int
  /// The line without the mark.
  let words: String

  init?(_ text: String) {
    let signs = text.prefix { $0 == "#" }.count
    guard (1...Self.sizes.count).contains(signs), text.dropFirst(signs).first == " " else { return nil }
    (level, words) = (signs, String(text.dropFirst(signs + 1)))
  }

  var size: CGFloat { Self.sizes[level - 1] }

  /// TEXT as a heading, or without the mark it has.
  static func turned(_ text: String) -> String {
    let words = NotebookLineTask(text)?.words ?? text
    return text.dropLast(words.count) + (NotebookLineHeading(words)?.words ?? mark + words)
  }

  /// Gives the first line of DRAWN the size of the heading.
  @MainActor func size(_ drawn: NSMutableAttributedString) {
    let line = (drawn.string as NSString).lineRange(for: NSRange(location: 0, length: 0))
    drawn.enumerateAttribute(.font, in: line) { value, range, _ in
      guard let font = value as? NSFont, let larger = NSFont(descriptor: font.fontDescriptor, size: size) else { return }
      drawn.addAttribute(.font, value: NSFontManager.shared.convert(larger, toHaveTrait: .boldFontMask), range: range)
    }
  }
}

@MainActor
enum NotebookInlineFormatter {
  static var formulas = NotebookFormulaReading()
  /// The tallest formula in a list whose rows are all of one height.
  private static let listed: CGFloat = 19

  static var codeBackground: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(calibratedWhite: 1.0, alpha: 0.10)
        : NSColor(calibratedWhite: 0.0, alpha: 0.06)
    }
  }

  static var linkBackground: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(srgbRed: 0.447, green: 0.831, blue: 0.718, alpha: 0.14)
        : NSColor(srgbRed: 0, green: 0.412, blue: 0.345, alpha: 0.08)
    }
  }

  static var refBackground: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(calibratedWhite: 1.0, alpha: 0.09)
        : NSColor(calibratedWhite: 0.0, alpha: 0.055)
    }
  }

  static var tagBackground: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(srgbRed: 0.447, green: 0.831, blue: 0.718, alpha: 0.12)
        : NSColor(srgbRed: 0, green: 0.412, blue: 0.345, alpha: 0.07)
    }
  }

  private static func boldFont(for question: Bool) -> NSFont {
    .systemFont(ofSize: 14, weight: question ? .heavy : .bold)
  }

  private static func italicFont(for question: Bool) -> NSFont {
    let base = NotebookWorkspace.font(question)
    return NSFontManager.shared.convert(base, toHaveTrait: .italicFontMask)
  }

  private static func mathFont(for question: Bool) -> NSFont {
    let base = NotebookWorkspace.font(question)
    if let serif = base.fontDescriptor.withDesign(.serif) {
      let italic = serif.withSymbolicTraits(.italic)
      if let font = NSFont(descriptor: italic, size: 15) {
        return font
      }
    }
    return NSFont(name: "Georgia-Italic", size: 15) ?? italicFont(for: question)
  }

  /// How the name of a page stands in a text.
  private enum PageForm {
    case brackets, tag, key
  }

  /// A page link: its name in color between quiet brackets. A tag keeps its sign, and a key its colon. A block reference: the words of that block.
  private static func drawn(
    _ link: NotebookLink, number: Int, question: Bool, form: PageForm = .brackets
  ) -> NSAttributedString {
    let quiet: [NSAttributedString.Key: Any] = [
      .font: NotebookWorkspace.font(question), .foregroundColor: NotebookWorkspace.quiet,
    ]
    let words: NSMutableAttributedString
    if link.kind == .page {
      let active = link.lead != .nowhere
      var name: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 14, weight: question ? .bold : form == .key ? .semibold : .medium),
        .foregroundColor: active ? NotebookWorkspace.ink : NotebookWorkspace.quiet,
      ]
      switch form {
      case .brackets:
        var bracketAttrs = quiet
        if active {
          bracketAttrs[.foregroundColor] = NotebookWorkspace.quiet.withAlphaComponent(0.75)
          bracketAttrs[.backgroundColor] = linkBackground
          name[.backgroundColor] = linkBackground
          name[.underlineColor] = NotebookWorkspace.ink.withAlphaComponent(link.state == .missing ? 0.30 : 0.34)
          name[.underlineStyle] = link.state == .missing
            ? (NSUnderlineStyle.single.rawValue | NSUnderlineStyle.patternDot.rawValue)
            : NSUnderlineStyle.single.rawValue
        }
        words = NSMutableAttributedString(string: "[[", attributes: bracketAttrs)
        words.append(styled(link.label, name, question: question))
        words.append(NSAttributedString(string: "]]", attributes: bracketAttrs))
      case .tag:
        if active { name[.backgroundColor] = tagBackground }
        words = NSMutableAttributedString(string: "#" + link.label, attributes: name)
      case .key:
        if active { name[.backgroundColor] = refBackground }
        words = NSMutableAttributedString(string: link.label + ":", attributes: name)
      }
    } else if link.lead == .nowhere {
      words = NSMutableAttributedString(string: link.label, attributes: quiet)
    } else {
      words = NSMutableAttributedString(attributedString: attributedString(for: link.label, question: question))
      words.addAttributes([
        .foregroundColor: NotebookWorkspace.ink,
        .backgroundColor: refBackground,
        .underlineColor: NotebookWorkspace.ink.withAlphaComponent(0.72),
        .underlineStyle: NSUnderlineStyle.single.rawValue | NSUnderlineStyle.patternDot.rawValue,
      ], range: NSRange(location: 0, length: words.length))
    }
    if link.lead != .nowhere {
      words.addAttribute(.notebookLink, value: number, range: NSRange(location: 0, length: words.length))
    }
    return words
  }

  private static func drawn(_ formula: NotebookFormula, source: String, question: Bool) -> NSAttributedString {
    var attributes: [NSAttributedString.Key: Any] = [.font: mathFont(for: question)]
    switch formula {
    case .drawn(let picture): return picture
    case .coming: attributes[.foregroundColor] = NSColor.clear
    case .definition:
      attributes[.font] = NSFont.monospacedSystemFont(ofSize: 11, weight: .regular)
      attributes[.foregroundColor] = NotebookWorkspace.quiet
    case .source(let reason):
      attributes[.foregroundColor] = NotebookWorkspace.text
      attributes[.backgroundColor] = codeBackground
      attributes[.toolTip] = reason
    }
    return NSAttributedString(string: source, attributes: attributes)
  }

  /// TEXT in one style, with its formulas drawn.
  private static func styled(_ text: String, _ attributes: [NSAttributedString.Key: Any], question: Bool) -> NSAttributedString {
    let result = NSMutableAttributedString(string: text, attributes: attributes)
    for place in formulas.places(text, []).reversed() {
      let range = NSRange(location: place.start, length: place.end - place.start)
      let source = (text as NSString).substring(with: range)
      result.replaceCharacters(in: range, with: drawn(place.shown, source: source, question: question))
    }
    return result
  }

  /// TEXT for one row of a list: in one line, without a formula that was cut, and none taller than the row.
  static func listed(_ text: String) -> NSAttributedString {
    let line = NSMutableAttributedString(attributedString: attributedString(
      for: formulas.whole(text).replacingOccurrences(of: "\n", with: " "), question: false))
    line.enumerateAttribute(.attachment, in: NSRange(location: 0, length: line.length)) { value, _, _ in
      guard let formula = value as? NSTextAttachment, formula.bounds.height > listed else { return }
      let fit = listed / formula.bounds.height
      formula.bounds = NSRect(x: 0, y: formula.bounds.minY * fit, width: formula.bounds.width * fit, height: listed)
    }
    return line
  }

  /// Why the formulas that LINE shows as source have no picture.
  static func refusals(in line: NSAttributedString) -> String? {
    var found = [String]()
    line.enumerateAttribute(.toolTip, in: NSRange(location: 0, length: line.length)) { value, _, _ in
      if let reason = value as? String, !found.contains(reason) { found.append(reason) }
    }
    return found.isEmpty ? nil : found.joined(separator: "\n")
  }

  /// The links of a text by the character they start at. A link that does not fit the text is left out.
  private static func places(_ links: [NotebookLink], in chars: [Character]) -> [Int: (number: Int, end: Int)] {
    guard !links.isEmpty else { return [:] }
    let indexes = characters(of: chars)
    var places: [Int: (number: Int, end: Int)] = [:]
    for (number, link) in links.enumerated() {
      guard let start = indexes[link.start], let end = indexes[link.end], start < end else { continue }
      places[start] = (number, end)
    }
    return places
  }

  /// The character that starts at each UTF-16 offset.
  private static func characters(of chars: [Character]) -> [Int: Int] {
    var indexes = [Int: Int](minimumCapacity: chars.count + 1)
    var offset = 0
    for (index, ch) in chars.enumerated() {
      indexes[offset] = index
      offset += ch.utf16.count
    }
    indexes[offset] = chars.count
    return indexes
  }

  /// The formulas of TEXT by the character they start at.
  private static func formulas(in text: String, _ macros: [String], _ chars: [Character]) -> [Int: (shown: NotebookFormula, end: Int)] {
    let found = formulas.places(text, macros)
    guard !found.isEmpty else { return [:] }
    let indexes = characters(of: chars)
    var places: [Int: (shown: NotebookFormula, end: Int)] = [:]
    for place in found {
      guard let start = indexes[place.start], let end = indexes[place.end], start < end else { continue }
      places[start] = (place.shown, end)
    }
    return places
  }

  static func attributedString(
    for text: String, links: [NotebookLink] = [], macros: [String] = [], question: Bool, tint: NotebookAuthorTint? = nil
  ) -> NSAttributedString {
    let baseFont = NotebookWorkspace.font(question)
    let plainAttrs: [NSAttributedString.Key: Any] = [
      .font: baseFont,
      .foregroundColor: NotebookWorkspace.text,
    ]
    guard !text.isEmpty else { return NSAttributedString(string: "", attributes: plainAttrs) }

    let linkAttrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.systemFont(ofSize: 14, weight: question ? .bold : .medium),
      .foregroundColor: NotebookWorkspace.ink,
    ]
    let boldAttrs: [NSAttributedString.Key: Any] = [
      .font: boldFont(for: question),
      .foregroundColor: NotebookWorkspace.text,
    ]
    let italicAttrs: [NSAttributedString.Key: Any] = [
      .font: italicFont(for: question),
      .foregroundColor: NotebookWorkspace.text,
    ]
    let codeAttrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.monospacedSystemFont(ofSize: 13, weight: .regular),
      .foregroundColor: NotebookWorkspace.text,
      .backgroundColor: codeBackground,
    ]

    let chars = Array(text)
    let count = chars.count
    let output = NSMutableAttributedString()
    let places = places(links, in: chars)
    let formulas = formulas(in: text, macros, chars)
    /// Emphasis is looked for outside of formulas.
    var prose = chars
    for (start, formula) in formulas { for at in start..<formula.end { prose[at] = "x" } }
    var plainStart = 0
    var index = 0
    let offsets = tint == nil ? [] : chars.reduce(into: [0]) { $0.append($0[$0.count - 1] + $1.utf16.count) }

    /// Adds PIECE, which stands for the characters from START to END.
    func put(_ piece: NSAttributedString, _ start: Int, _ end: Int) {
      output.append(piece)
      tint?.mark(output, at: NSRange(location: output.length - piece.length, length: piece.length),
        source: String(chars[start..<end]), start: offsets[start])
    }

    /// Bold or slanted text, with its links.
    func emphasis(from start: Int, to end: Int, _ attributes: [NSAttributedString.Key: Any]) {
      var at = start
      for next in start..<end where next >= at {
        guard let place = places[next], place.end <= end else { continue }
        let tag = next > at && chars[next - 1] == "#" && links[place.number].kind == .page
        let start = tag ? next - 1 : next
        put(styled(String(chars[at..<start]), attributes, question: question), at, start)
        put(drawn(links[place.number], number: place.number, question: question, form: tag ? .tag : .brackets), start, place.end)
        at = place.end
      }
      put(styled(String(chars[at..<end]), attributes, question: question), at, end)
    }

    func flushPlain(upTo end: Int) {
      guard end > plainStart else { return }
      put(NSAttributedString(string: String(chars[plainStart..<end]), attributes: plainAttrs), plainStart, end)
      plainStart = end
    }

    if let task = NotebookLineTask(text) {
      index = count - task.words.count
      put(task.picture, 0, index)
      plainStart = index
    }
    let heading = NotebookLineHeading(String(chars[index...]))
    if let heading {
      index = count - heading.words.count
      plainStart = index
    }

    while index < count {
      let ch = chars[index]

      if ch == "#", let place = places[index + 1], links[place.number].kind == .page {
        flushPlain(upTo: index)
        put(drawn(links[place.number], number: place.number, question: question, form: .tag), index, place.end)
        index = place.end
        plainStart = index
        continue
      }

      if let place = places[index] {
        flushPlain(upTo: index)
        let key = index == 0 && links[place.number].kind == .page && chars[place.end...].starts(with: "::")
        let end = place.end + (key ? 2 : 0)
        put(drawn(links[place.number], number: place.number, question: question, form: key ? .key : .brackets), index, end)
        index = end
        plainStart = index
        continue
      }

      // 1. Inline code: `...`
      if ch == "`", let close = findSingleClose(chars, from: index + 1, delimiter: "`") {
        flushPlain(upTo: index)
        let inner = String(chars[(index + 1)..<close])
        put(NSAttributedString(string: inner, attributes: codeAttrs), index + 1, close)
        index = close + 1
        plainStart = index
        continue
      }

      // 2. Wiki page link in a text whose links are not known: [[...]]
      if ch == "[", index + 1 < count, chars[index + 1] == "[",
        let close = findDoubleClose(chars, from: index + 2, first: "]", second: "]")
      {
        flushPlain(upTo: index)
        let inner = String(chars[(index + 2)..<close])
        let bracketAttrs: [NSAttributedString.Key: Any] = [
          .font: baseFont,
          .foregroundColor: NotebookWorkspace.quiet,
          .backgroundColor: linkBackground,
        ]
        var labelAttrs = linkAttrs
        labelAttrs[.backgroundColor] = linkBackground
        labelAttrs[.underlineColor] = NotebookWorkspace.ink.withAlphaComponent(0.32)
        labelAttrs[.underlineStyle] = NSUnderlineStyle.single.rawValue
        let piece = NSMutableAttributedString(string: "[[", attributes: bracketAttrs)
        piece.append(NSAttributedString(string: inner, attributes: labelAttrs))
        piece.append(NSAttributedString(string: "]]", attributes: bracketAttrs))
        put(piece, index, close + 2)
        index = close + 2
        plainStart = index
        continue
      }

      // 3. Block reference: ((...))
      if ch == "(", index + 1 < count, chars[index + 1] == "(",
        let close = findDoubleClose(chars, from: index + 2, first: ")", second: ")")
      {
        flushPlain(upTo: index)
        let token = String(chars[index..<(close + 2)])
        var refAttrs = linkAttrs
        refAttrs[.backgroundColor] = refBackground
        refAttrs[.underlineColor] = NotebookWorkspace.ink.withAlphaComponent(0.65)
        refAttrs[.underlineStyle] = NSUnderlineStyle.single.rawValue | NSUnderlineStyle.patternDot.rawValue
        put(NSAttributedString(string: token, attributes: refAttrs), index, close + 2)
        index = close + 2
        plainStart = index
        continue
      }

      // 4. A formula, as the app's one reader finds it.
      if let formula = formulas[index] {
        flushPlain(upTo: index)
        put(drawn(formula.shown, source: String(chars[index..<formula.end]), question: question), index, formula.end)
        index = formula.end
        plainStart = index
        continue
      }

      // 5. Bold: **...**
      if ch == "*", index + 1 < count, chars[index + 1] == "*",
        index + 2 < count, !isBoundarySpace(chars[index + 2]), chars[index + 2] != "*",
        let close = findEmphDoubleClose(prose, from: index + 2)
      {
        flushPlain(upTo: index)
        emphasis(from: index + 2, to: close, boldAttrs)
        index = close + 2
        plainStart = index
        continue
      }

      // 6. Italic: *...*
      if ch == "*", index + 1 < count, chars[index + 1] != "*", !isBoundarySpace(chars[index + 1]),
        let close = findItalicClose(prose, from: index + 1)
      {
        flushPlain(upTo: index)
        emphasis(from: index + 1, to: close, italicAttrs)
        index = close + 1
        plainStart = index
        continue
      }

      index += 1
    }

    flushPlain(upTo: count)
    heading?.size(output)
    return output
  }

  private static func isBoundarySpace(_ ch: Character) -> Bool {
    ch == " " || ch == "\t" || ch == "\n" || ch == "\r"
  }

  private static func findSingleClose(_ chars: [Character], from start: Int, delimiter: Character) -> Int? {
    var i = start
    while i < chars.count {
      if chars[i] == "\n" { return nil }
      if chars[i] == delimiter {
        return i > start ? i : nil
      }
      i += 1
    }
    return nil
  }

  private static func findDoubleClose(
    _ chars: [Character],
    from start: Int,
    first: Character,
    second: Character
  ) -> Int? {
    var i = start
    while i + 1 < chars.count {
      if chars[i] == "\n" { return nil }
      if chars[i] == first && chars[i + 1] == second {
        return i > start ? i : nil
      }
      i += 1
    }
    return nil
  }

  private static func findEmphDoubleClose(_ chars: [Character], from start: Int) -> Int? {
    var i = start
    while i + 1 < chars.count {
      if chars[i] == "\n" { return nil }
      if chars[i] == "*" && chars[i + 1] == "*" {
        return i > start && !isBoundarySpace(chars[i - 1]) ? i : nil
      }
      i += 1
    }
    return nil
  }

  private static func findItalicClose(_ chars: [Character], from start: Int) -> Int? {
    var i = start
    while i < chars.count {
      if chars[i] == "\n" { return nil }
      if chars[i] == "*" {
        if i + 1 < chars.count && chars[i + 1] == "*" {
          i += 2
          continue
        }
        return i > start && !isBoundarySpace(chars[i - 1]) ? i : nil
      }
      i += 1
    }
    return nil
  }
}
