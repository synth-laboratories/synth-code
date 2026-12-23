import Foundation
import JavaScriptCore
import os

/// One formula of an agent's text.
struct Formula: Hashable, Sendable {
  /// As written, with its delimiters. Copying gives this back.
  let tex: String
  let display: Bool
  /// `nil` when KaTeX refuses it: the source is shown.
  let mathML: String?
}

/// A text with one mark in the place of each formula, so Markdown never reads inside a formula.
struct FormulaText: Equatable, Sendable {
  /// Private-use characters of plane 15. Text that brings its own loses them in `read`.
  static let marks: ClosedRange<UInt32> = 0xF0000...0xF00FF

  let marked: String
  let formulas: [Formula]
  /// The end of an arriving text that may yet become a formula is not in `marked`.
  let holdsEnd: Bool

  static func plain(_ text: String) -> FormulaText { FormulaText(marked: text, formulas: [], holdsEnd: false) }

  func formula(_ scalar: Unicode.Scalar) -> Formula? {
    guard Self.marks.contains(scalar.value) else { return nil }
    let index = Int(scalar.value - Self.marks.lowerBound)
    return index < formulas.count ? formulas[index] : nil
  }

  /// The one formula that is all of LINE.
  func only(in line: String) -> Formula? {
    let scalars = line.trimmingCharacters(in: .whitespaces).unicodeScalars
    return scalars.count == 1 ? scalars.first.flatMap(formula) : nil
  }

  /// The marked text with each formula that STANDS on a line of its own. A table row, a heading and
  /// the first words of a list item keep theirs in the line.
  func lines(standing stands: (Formula) -> Bool) -> [String] {
    marked.components(separatedBy: "\n").flatMap { line -> [String] in
      let start = line.trimmingCharacters(in: .whitespaces)
      guard !start.hasPrefix("|"), !start.hasPrefix("#") else { return [line] }
      var parts = [""]
      for scalar in line.unicodeScalars {
        guard let formula = formula(scalar), stands(formula),
              parts.count > 1 || !Self.isListMark(parts[0]) else {
          parts[parts.count - 1].unicodeScalars.append(scalar)
          continue
        }
        if parts[parts.count - 1].allSatisfy(\.isWhitespace) { parts.removeLast() }
        parts.append(String(Character(scalar)))
        parts.append("")
      }
      if parts.count > 1, parts[parts.count - 1].allSatisfy(\.isWhitespace) { parts.removeLast() }
      return parts.enumerated().map { $0.offset == 0 ? $0.element : $0.element.trimmingCharacters(in: .whitespaces) }
    }
  }

  private static func isListMark(_ text: String) -> Bool {
    text.range(of: #"^\s*(?:[-*+]|\d{1,3}\.)\s+$"#, options: .regularExpression) != nil
  }
}

/// Finds and reads formulas with the notebook's own `math.js` and KaTeX, so both views agree on
/// what a formula is. The script runs in this process, without a page, a file or a network.
@MainActor
final class FormulaReader {
  enum Unavailable: String, Error {
    case scriptMissing = "formula_script_missing"
    case scriptFailed = "formula_script_failed"
  }

  static let shared = FormulaReader(script: Bundle.main.resourceURL?.appendingPathComponent("Notebook/formulas.js"))

  private struct Request: Hashable { let text: String, arriving: Bool }
  private static let kept = 1024
  private static let log = Logger(subsystem: "dev.synth.sideangel", category: "formulas")

  private let script: URL?
  private lazy var reader = Result { try Self.load(script) }
  private var readings = [Request: FormulaText]()

  init(script: URL?) { self.script = script }

  private static func load(_ script: URL?) throws -> JSValue {
    guard let script, let source = try? String(contentsOf: script, encoding: .utf8) else {
      log.error("\(Unavailable.scriptMissing.rawValue, privacy: .public)")
      throw Unavailable.scriptMissing
    }
    guard let context = JSContext() else { throw Unavailable.scriptFailed }
    context.evaluateScript(source)
    guard context.exception == nil, let message = context.evaluateScript("NotebookMath.message"), message.isObject else {
      log.error("\(Unavailable.scriptFailed.rawValue, privacy: .public) \(context.exception?.toString() ?? "", privacy: .public)")
      throw Unavailable.scriptFailed
    }
    return message
  }

  /// TEXT with its formulas marked. ARRIVING text ends before a formula that has not closed yet.
  /// Without the script the text is shown as written.
  func read(_ text: String, arriving: Bool = false) -> FormulaText {
    let clean = Self.withoutMarks(text)
    guard clean.contains("$") || clean.contains("\\"), let message = try? reader.get() else { return .plain(clean) }
    let request = Request(text: clean, arriving: arriving)
    if let known = readings[request] { return known }
    let reading = Self.decode(message.call(withArguments: [clean]), text: clean, arriving: arriving)
    message.context.exception = nil
    if readings.count >= Self.kept { readings.removeAll(keepingCapacity: true) }
    readings[request] = reading
    return reading
  }

  private static func withoutMarks(_ text: String) -> String {
    guard text.unicodeScalars.contains(where: { FormulaText.marks.contains($0.value) }) else { return text }
    var kept = String.UnicodeScalarView()
    kept.append(contentsOf: text.unicodeScalars.filter { !FormulaText.marks.contains($0.value) })
    return String(kept)
  }

  private static func decode(_ value: JSValue?, text: String, arriving: Bool) -> FormulaText {
    guard let report = value?.toDictionary(), let rows = report["formulas"] as? [[String: Any]],
          let open = report["open"] as? Int else {
      log.error("\(Unavailable.scriptFailed.rawValue, privacy: .public) message")
      return .plain(text)
    }
    let source = text as NSString
    let stop = arriving && open >= 0 ? min(open, source.length) : source.length
    var marked = "", formulas = [Formula](), offset = 0
    for row in rows.prefix(FormulaText.marks.count) {
      guard let at = row["at"] as? Int, let end = row["end"] as? Int, let tex = row["tex"] as? String,
            let display = row["display"] as? Bool, offset <= at, at < end, end <= stop else { break }
      marked += source.substring(with: NSRange(location: offset, length: at - offset))
      marked.unicodeScalars.append(Unicode.Scalar(FormulaText.marks.lowerBound + UInt32(formulas.count))!)
      formulas.append(Formula(tex: tex, display: display, mathML: row["mathml"] as? String))
      offset = end
    }
    marked += source.substring(with: NSRange(location: offset, length: stop - offset))
    return FormulaText(marked: marked, formulas: formulas, holdsEnd: stop < source.length)
  }
}
