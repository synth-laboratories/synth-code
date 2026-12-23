// SUB-1145. Pure AppKit inline Markdown, math, and link styling for inactive outline rows.
import AppKit

enum NotebookFormula {
  case drawn(NSAttributedString)
  /// Its picture is on the way, and the rows are drawn again when it is there.
  case coming
  /// It cannot be typeset, so it is shown as it was written.
  case source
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

@MainActor
enum NotebookInlineFormatter {
  /// Typesets `$…$`. The notebook builds without the rest of the app, which fills this in.
  static var typeset: @MainActor (_ source: String) -> NotebookFormula = { _ in .source }

  private static var codeBackground: NSColor {
    NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        ? NSColor(calibratedWhite: 1.0, alpha: 0.10)
        : NSColor(calibratedWhite: 0.0, alpha: 0.06)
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
      let name: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 14, weight: question ? .bold : form == .key ? .semibold : .medium),
        .foregroundColor: link.lead == .nowhere ? NotebookWorkspace.quiet : NotebookWorkspace.ink,
      ]
      switch form {
      case .brackets:
        words = NSMutableAttributedString(string: "[[", attributes: quiet)
        words.append(NSAttributedString(string: link.label, attributes: name))
        words.append(NSAttributedString(string: "]]", attributes: quiet))
      case .tag: words = NSMutableAttributedString(string: "#" + link.label, attributes: name)
      case .key: words = NSMutableAttributedString(string: link.label + ":", attributes: name)
      }
    } else if link.lead == .nowhere {
      words = NSMutableAttributedString(string: link.label, attributes: quiet)
    } else {
      words = NSMutableAttributedString(attributedString: attributedString(for: link.label, question: question))
      words.addAttributes([
        .foregroundColor: NotebookWorkspace.ink, .underlineColor: NotebookWorkspace.ink,
        .underlineStyle: NSUnderlineStyle.single.rawValue | NSUnderlineStyle.patternDot.rawValue,
      ], range: NSRange(location: 0, length: words.length))
    }
    if link.lead != .nowhere {
      words.addAttribute(.notebookLink, value: number, range: NSRange(location: 0, length: words.length))
    }
    return words
  }

  /// The links of a text by the character they start at. A link that does not fit the text is left out.
  private static func places(_ links: [NotebookLink], in chars: [Character]) -> [Int: (number: Int, end: Int)] {
    guard !links.isEmpty else { return [:] }
    var indexes = [Int: Int](minimumCapacity: chars.count + 1)
    var offset = 0
    for (index, ch) in chars.enumerated() {
      indexes[offset] = index
      offset += ch.utf16.count
    }
    indexes[offset] = chars.count
    var places: [Int: (number: Int, end: Int)] = [:]
    for (number, link) in links.enumerated() {
      guard let start = indexes[link.start], let end = indexes[link.end], start < end else { continue }
      places[start] = (number, end)
    }
    return places
  }

  static func attributedString(for text: String, links: [NotebookLink] = [], question: Bool) -> NSAttributedString {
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
    let mathAttrs: [NSAttributedString.Key: Any] = [
      .font: mathFont(for: question),
      .foregroundColor: NotebookWorkspace.text,
      .backgroundColor: codeBackground,
    ]

    let chars = Array(text)
    let count = chars.count
    let output = NSMutableAttributedString()
    let places = places(links, in: chars)
    var plainStart = 0
    var index = 0

    /// Bold or slanted text, with its links.
    func emphasis(from start: Int, to end: Int, _ attributes: [NSAttributedString.Key: Any]) {
      var at = start
      for next in start..<end where next >= at {
        guard let place = places[next], place.end <= end else { continue }
        let tag = next > at && chars[next - 1] == "#" && links[place.number].kind == .page
        output.append(NSAttributedString(string: String(chars[at..<(tag ? next - 1 : next)]), attributes: attributes))
        output.append(drawn(links[place.number], number: place.number, question: question, form: tag ? .tag : .brackets))
        at = place.end
      }
      output.append(NSAttributedString(string: String(chars[at..<end]), attributes: attributes))
    }

    func flushPlain(upTo end: Int) {
      guard end > plainStart else { return }
      output.append(NSAttributedString(string: String(chars[plainStart..<end]), attributes: plainAttrs))
      plainStart = end
    }

    func formula(_ source: String) -> NSAttributedString {
      switch typeset(source) {
      case .drawn(let picture): return picture
      case .coming: return NSAttributedString(string: source, attributes: [.font: mathFont(for: question), .foregroundColor: NSColor.clear])
      case .source: return NSAttributedString(string: source, attributes: mathAttrs)
      }
    }

    if let task = NotebookLineTask(text) {
      output.append(task.picture)
      index = count - task.words.count
      plainStart = index
    }

    while index < count {
      let ch = chars[index]

      if ch == "#", let place = places[index + 1], links[place.number].kind == .page {
        flushPlain(upTo: index)
        output.append(drawn(links[place.number], number: place.number, question: question, form: .tag))
        index = place.end
        plainStart = index
        continue
      }

      if let place = places[index] {
        flushPlain(upTo: index)
        let key = index == 0 && links[place.number].kind == .page && chars[place.end...].starts(with: "::")
        output.append(drawn(links[place.number], number: place.number, question: question, form: key ? .key : .brackets))
        index = place.end + (key ? 2 : 0)
        plainStart = index
        continue
      }

      // 1. Inline code: `...`
      if ch == "`", let close = findSingleClose(chars, from: index + 1, delimiter: "`") {
        flushPlain(upTo: index)
        let inner = String(chars[(index + 1)..<close])
        output.append(NSAttributedString(string: inner, attributes: codeAttrs))
        index = close + 1
        plainStart = index
        continue
      }

      // 2. Wiki page link in a text whose links are not known: [[...]]
      if ch == "[", index + 1 < count, chars[index + 1] == "[",
        let close = findDoubleClose(chars, from: index + 2, first: "]", second: "]")
      {
        flushPlain(upTo: index)
        let token = String(chars[index..<(close + 2)])
        output.append(NSAttributedString(string: token, attributes: linkAttrs))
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
        output.append(NSAttributedString(string: token, attributes: linkAttrs))
        index = close + 2
        plainStart = index
        continue
      }

      // 4. Display math inline: $$...$$
      if ch == "$", index + 1 < count, chars[index + 1] == "$",
        let close = findDoubleClose(chars, from: index + 2, first: "$", second: "$")
      {
        flushPlain(upTo: index)
        output.append(formula(String(chars[index..<(close + 2)])))
        index = close + 2
        plainStart = index
        continue
      }

      // 5. Inline math: $...$ (Pandoc boundary rules avoid matching currency like "$5 or $10").
      if ch == "$", index + 1 < count, !isBoundarySpace(chars[index + 1]), chars[index + 1] != "$",
        let close = findMathClose(chars, from: index + 1), !isShellText(chars, from: index + 1, to: close)
      {
        flushPlain(upTo: index)
        output.append(formula(String(chars[index..<(close + 1)])))
        index = close + 1
        plainStart = index
        continue
      }

      // 6. Bold: **...**
      if ch == "*", index + 1 < count, chars[index + 1] == "*",
        index + 2 < count, !isBoundarySpace(chars[index + 2]), chars[index + 2] != "*",
        let close = findEmphDoubleClose(chars, from: index + 2)
      {
        flushPlain(upTo: index)
        emphasis(from: index + 2, to: close, boldAttrs)
        index = close + 2
        plainStart = index
        continue
      }

      // 7. Italic: *...*
      if ch == "*", index + 1 < count, chars[index + 1] != "*", !isBoundarySpace(chars[index + 1]),
        let close = findItalicClose(chars, from: index + 1)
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
    return output
  }

  private static func isBoundarySpace(_ ch: Character) -> Bool {
    ch == " " || ch == "\t" || ch == "\n" || ch == "\r"
  }

  /// `$HOME/$USER`: names of shell variables, not a formula. The page's own reader refuses the same text.
  private static func isShellText(_ chars: [Character], from start: Int, to close: Int) -> Bool {
    func named(_ ch: Character) -> Bool { ch == "_" || (ch.isASCII && ch.isLetter) }
    guard close + 1 < chars.count, named(chars[close + 1]) else { return false }
    return chars[start] == "_" || (named(chars[start]) && start + 1 < close && named(chars[start + 1]))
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

  private static func findMathClose(_ chars: [Character], from start: Int) -> Int? {
    var i = start
    while i < chars.count {
      let ch = chars[i]
      if ch == "\n" { return nil }
      if ch == "\\" {
        i += 2
        continue
      }
      if ch == "$" {
        guard i > start, !isBoundarySpace(chars[i - 1]) else { return nil }
        if i + 1 < chars.count, let ascii = chars[i + 1].asciiValue, ascii >= 48 && ascii <= 57 {
          return nil
        }
        return i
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
