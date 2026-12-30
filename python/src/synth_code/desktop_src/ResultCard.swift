import AppKit

/// What a connected tool answered, as the bridge sends it (`result_cards.py`). It is text of a server: it is shown as it is
/// and never read as markup.
struct ResultCard: Equatable {
  enum State: String {
    case needsYou = "needs_you"
    case running, done, quiet, failed

    var tone: StateTone {
      switch self {
      case .needsYou: .warn
      case .running: .accent
      case .done, .quiet: .muted
      case .failed: .err
      }
    }
  }

  /// What a person can do. The bridge knows what it sends: the app gives back its name.
  struct Act: Equatable {
    let id: String, label: String

    init?(_ value: Any?) {
      guard let row = value as? [String: Any], let id = row["id"] as? String, let label = row["label"] as? String else { return nil }
      (self.id, self.label) = (id, label)
    }
  }

  struct Item: Equatable {
    let mark: String, title: String, note: String, passage: String, body: String
    let act: Act?
  }

  enum Block: Equatable {
    case words(String, quiet: Bool)
    case fields([[String]], more: Int)
    case table([String], rows: [[String]], more: Int, moreColumns: Int)
    case items(String, [Item], more: Int)

    init?(_ row: [String: Any]) {
      let more = row["more"] as? Int ?? 0
      switch row["kind"] as? String {
      case "words":
        guard let text = row["text"] as? String else { return nil }
        self = .words(text, quiet: row["quiet"] as? Bool == true)
      case "fields":
        guard let rows = row["rows"] as? [[String]], rows.allSatisfy({ $0.count == 2 }) else { return nil }
        self = .fields(rows, more: more)
      case "table":
        guard let columns = row["columns"] as? [String], !columns.isEmpty, let rows = row["rows"] as? [[String]],
              rows.allSatisfy({ $0.count == columns.count }) else { return nil }
        self = .table(columns, rows: rows, more: more, moreColumns: row["more_columns"] as? Int ?? 0)
      case "items":
        guard let title = row["title"] as? String, let items = row["items"] as? [[String: Any]] else { return nil }
        self = .items(title, items.compactMap { one in
          guard let mark = one["mark"] as? String, let title = one["title"] as? String else { return nil }
          return Item(mark: mark, title: title, note: one["note"] as? String ?? "", passage: one["passage"] as? String ?? "",
                      body: one["body"] as? String ?? "", act: Act(one["act"]))
        }, more: more)
      default: return nil
      }
    }
  }

  let id: String, name: String, state: State, word: String, facts: [String]
  /// It stays when the steps around it are folded.
  let stands: Bool
  let since: Date?
  let blocks: [Block], acts: [Act]

  init?(_ row: [String: Any]) {
    guard let id = row["id"] as? String, let name = row["name"] as? String, let state = (row["state"] as? String).flatMap(State.init),
          let word = row["word"] as? String, let blocks = row["blocks"] as? [[String: Any]] else { return nil }
    (self.id, self.name, self.state, self.word) = (id, name, state, word)
    facts = row["facts"] as? [String] ?? []
    stands = row["stands"] as? Bool == true
    since = (row["since"] as? String).flatMap(Moment.recorded)
    self.blocks = blocks.compactMap(Block.init)
    acts = (row["acts"] as? [Any] ?? []).compactMap(Act.init)
  }

  static func list(_ value: Any?) -> [ResultCard] {
    (value as? [[String: Any]] ?? []).compactMap(ResultCard.init)
  }

  /// How long it runs, as the terminal counts it.
  static func lasted(since: Date, now: Date) -> String {
    let all = max(0, Int(now.timeIntervalSince(since)))
    let (hours, minutes, seconds) = (all / 3600, all / 60 % 60, all % 60)
    return hours > 0 ? String(format: "%d:%02d:%02d", hours, minutes, seconds) : String(format: "%d:%02d", minutes, seconds)
  }

  func status(now: Date) -> String {
    ([word] + [since.map { Self.lasted(since: $0, now: now) }].compactMap { $0 } + facts).joined(separator: " · ")
  }

  /// What each column gets of ROOM: what it needs, and when that is too much, the widest ones give way first.
  static func widths(_ needed: [CGFloat], room: CGFloat) -> [CGFloat] {
    var widths = needed.map { max(1, $0) }
    while widths.reduce(0, +) > room + 0.5, let widest = widths.max() {
      let all = widths.indices.filter { widths[$0] >= widest - 0.5 }
      let next = widths.filter { $0 < widest - 0.5 }.max() ?? 0
      let cut = min(widest - next, (widths.reduce(0, +) - room) / CGFloat(all.count))
      for at in all { widths[at] = max(1, widest - cut) }
      if cut <= 0 || widest <= 1 { break }
    }
    return widths
  }
}

/// A scale for the single quoted 95% interval. Never infer one from an error or from selected rows.
struct TrialInterval {
  let mean, lower, upper: Double

  init?(_ fields: [String]) {
    let estimate = "mean Δ ", band = "95% interval "
    guard fields.count >= 4, fields[0].hasPrefix(estimate), fields[1].hasPrefix(band),
          ["paired t", "reported"].contains(fields[2]),
          fields[3].hasSuffix(" pairs"), let pairs = Int(fields[3].dropLast(6)), pairs > 1 else { return nil }
    func number(_ word: String) -> Double? {
      guard word.utf8.count <= 40, let value = Double(word.replacingOccurrences(of: "−", with: "-")),
            value.isFinite else { return nil }
      return value
    }
    let value = String(fields[0].dropFirst(estimate.count)).components(separatedBy: " ± ")
    let ends = String(fields[1].dropFirst(band.count)).components(separatedBy: " to ")
    guard ends.count == 2, value.count <= 2,
          value.count == 1 || (number(value[1].replacingOccurrences(of: " SE", with: "")) ?? -1) >= 0,
          let point = number(value[0]), let low = number(ends[0]), let high = number(ends[1]),
          low < high, low <= point, point <= high else { return nil }
    (mean, lower, upper) = (point, low, high)
  }

  var extent: Double { max(abs(lower), abs(upper)) }
  var position: String { lower > 0 ? "Above zero" : upper < 0 ? "Below zero" : "Includes zero" }
}

/// The person's quote, with no execution, permission or verification semantics.
/// Only fold a final block of quoted text. Never hide an instruction following it.
struct NotebookExcerpt {
  enum Content {
    case trial(TrialExcerpt)
    case pin(PinExcerpt)
  }
  let prompt: String
  let source: String
  let content: Content

  init?(_ message: String) {
    guard let block = QuotedLines(message) else { return nil }
    prompt = block.prompt
    source = block.source
    if block.kind == "trial", let trial = TrialExcerpt(block) {
      content = .trial(trial)
    } else if block.kind == "evidence", let pin = PinExcerpt(block.lines) {
      content = .pin(pin)
    } else { return nil }
  }
}

private struct QuotedLines {
  let kind: String
  let prompt: String
  let source: String
  let lines: [String]

  init?(_ message: String) {
    // Fall back to the original text when there are several excerpts or a trailing instruction.
    let marker = "Notebook ["
    guard message.utf8.count <= 64 * 1024, let opening = message.range(of: marker),
          opening.lowerBound == message.startIndex || message[..<opening.lowerBound].hasSuffix("\n\n"),
          let end = message[opening.upperBound...].range(of: "]:\n> ") else { return nil }
    let parts = message[opening.upperBound..<end.lowerBound].split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false)
    guard parts.count == 2, !parts[1].isEmpty, parts[1].utf8.count <= 512, !parts[1].contains(where: \.isNewline),
          !message[opening.upperBound...].contains(marker) else { return nil }
    kind = String(parts[0])
    source = String(parts[1])
    prompt = String(message[..<opening.lowerBound]).trimmingCharacters(in: .whitespacesAndNewlines)
    let quoted = message[end.upperBound...].components(separatedBy: "\n")
    guard let first = quoted.first, !first.isEmpty, quoted.count <= 256,
          quoted.dropFirst().allSatisfy({ $0.hasPrefix("> ") }) else { return nil }
    lines = [first] + quoted.dropFirst().map { String($0.dropFirst(2)) }
  }
}

struct PinExcerpt {
  let standing: String
  let page: String
  let claim: String
  let method: String
  let outcome: String?
  let detail: String
  let caution: Bool

  init?(_ lines: [String]) {
    guard (7...8).contains(lines.count), lines.allSatisfy({ $0.utf8.count <= 900 && !$0.contains(where: \.isNewline) }) else { return nil }
    let terms = lines[0].components(separatedBy: " · ")
    guard terms.count == 3, ["Supporting","Contrary","Failed"].contains(terms[0]),
          ["Informal","Experiment","Formal"].contains(terms[1]),
          ["current","stale","missing","superseded","unpinned"].map({ $0 + " at quote" }).contains(terms[2]) else { return nil }
    func field(_ index: Int, _ label: String) -> String? {
      let prefix = label + " · "
      guard lines[index].hasPrefix(prefix), lines[index].count > prefix.count else { return nil }
      return String(lines[index].dropFirst(prefix.count))
    }
    func digest(_ text: String) -> Bool {
      text.utf8.count == 64 && text.allSatisfy { $0.isASCII && $0.isHexDigit }
    }
    let last = lines.count - 1
    guard let title = field(1, "Page"), let statement = field(2, "Claim"), let method = field(3, "Method"),
          let locator = field(last - 2, "Location"), let sha = field(last - 1, "Source SHA-256"),
          let revision = field(last, "Pin"), digest(sha), digest(revision) else { return nil }
    let result = field(4, "Outcome")
    guard (result != nil) == (lines.count == 8) else { return nil }
    page = title
    claim = statement
    self.method = method
    outcome = result
    standing = lines[0]
    caution = terms[0] != "Supporting" || terms[2] != "current at quote"
    detail = locator + " · SHA-256 " + sha + " · " + revision
  }
}

struct TrialExcerpt {
  let headline: String
  let details: String
  let scope: String
  let comparison: String?
  let selectedPair: String?
  let breakdown: String?
  let caution: Bool
  let interval: TrialInterval?

  init?(_ message: String) {
    guard let block = QuotedLines(message), block.kind == "trial" else { return nil }
    self.init(block)
  }

  fileprivate init?(_ block: QuotedLines) {
    let lines = block.lines
    guard let first = lines.first else { return nil }
    let results = lines.filter { $0.hasPrefix("Result ") }
    let refused = results.first { $0.contains(" · not comparable · ") }
    let mismatch = first.contains(" · SEED MISMATCH")
    let selection = lines.first { $0.hasPrefix("Full comparison statistics above. Rows shown: ") }
    let text: String
    if first.hasPrefix("Compare runs (") || first.hasPrefix("Saved trial · "), let result = refused ?? results.first {
      let fields = result.components(separatedBy: " · ")
      guard fields.count > 1 else { return nil }
      // Never present one selected row as the estimate for an entire trial.
      let body = (results.count == 1 ? Array(fields.dropFirst()) : fields).joined(separator: " · ")
      text = mismatch && refused == nil ? "SEED MISMATCH" : body
    } else if lines.count == 1, first.contains(" · Paired mean Δ ") {
      text = first
    } else { return nil }
    guard text.utf8.count <= 900 else { return nil }
    caution = mismatch || refused != nil
    let parts = text.components(separatedBy: " · ")
    interval = !caution && results.count == 1 ? TrialInterval(parts) : nil
    let distinct = results.count == 1 && !caution
    comparison = distinct ? Self.policies(first, lines: lines) : nil
    selectedPair = distinct ? Self.onePair(lines, selection: selection) : nil
    breakdown = distinct ? Self.directions(lines, parts: parts) : nil
    headline = parts[0]
    details = parts.dropFirst().joined(separator: " · ")
    var counts = [String]()
    if results.count > 1 { counts.append("\(results.count) results") }
    if selectedPair != nil {
      counts.append("Full comparison · One pair selected")
    } else if let selection {
      counts.append("Full comparison · " + String(selection.dropFirst("Full comparison statistics above. ".count)))
    }
    scope = counts.joined(separator: " · ")
  }

  /// An arrow has the same order as the observation row, baseline followed by candidate.
  private static func policies(_ header: String, lines: [String]) -> String? {
    let saved = header.hasPrefix("Saved trial · ")
    let fields: [String]
    if saved {
      let sources = lines.filter { $0.hasPrefix("Baseline ") }
      guard sources.count == 1 else { return nil }
      fields = sources[0].components(separatedBy: " · ")
    } else {
      guard header.hasPrefix("Compare runs (2) · ") else { return nil }
      fields = Array(header.components(separatedBy: " · ").dropFirst())
    }
    guard fields.count >= 2, fields[0].hasPrefix(saved ? "Baseline " : "baseline "),
          fields[1].hasPrefix("candidate ") else { return nil }
    let left = String(fields[0].dropFirst("baseline ".count))
    let right = String(fields[1].dropFirst("candidate ".count))
    func short(_ name: String) -> String {
      // The notebook quotes "policy / sha256". Leave distinct revisions distinguishable.
      let parts = name.components(separatedBy: " / ")
      guard parts.count == 2, !parts[0].isEmpty, parts[1].count == 64,
            parts[1].allSatisfy(\.isHexDigit) else { return name }
      return parts[0]
    }
    guard !left.isEmpty, !right.isEmpty, left != right, left != "not named" else { return nil }
    let a = short(left), b = short(right)
    guard a != b, a.utf8.count <= 90, b.utf8.count <= 90 else { return nil }
    return a + " → " + b
  }

  /// Only label counts that reconcile to the quoted denominator.
  private static func directions(_ lines: [String], parts: [String]) -> String? {
    let counts = lines.filter { $0.hasPrefix("Pairs: ") }
    guard counts.count == 1, counts[0].utf8.count <= 120,
          let total = parts.first(where: { $0.hasSuffix(" pairs") }),
          let n = Int(total.dropLast(" pairs".count)), n > 0 else { return nil }
    let text = String(counts[0].dropFirst("Pairs: ".count))
    let fields = text.components(separatedBy: " · ")
    guard fields.count == 3 else { return nil }
    var left = n
    for (value, labels) in zip(fields, [["loss", "losses"], ["tie", "ties"], ["gain", "gains"]]) {
      let pair = value.components(separatedBy: " ")
      guard pair.count == 2, let count = Int(pair[0]), count >= 0, count <= left,
            pair[1] == labels[count == 1 ? 0 : 1] else { return nil }
      left -= count
    }
    return left == 0 ? text : nil
  }

  /// Show a single selected observation separately from the full interval. Never derive
  /// a missing delta or choose a representative row out of several.
  private static func onePair(_ lines: [String], selection: String?) -> String? {
    let examples = lines.filter { $0.hasPrefix("  * ") }
    let prefix = "Full comparison statistics above. Rows shown: "
    let suffix = " selected."
    guard let selection, selection.hasSuffix(suffix), selection.utf8.count <= 180,
          lines.filter({ $0.hasPrefix(prefix) }).count == 1,
          examples.count == 1, examples[0].utf8.count <= 300 else { return nil }
    let selected = String(selection.dropFirst(prefix.count).dropLast(suffix.count))
    let row = String(examples[0].dropFirst(4))
    let label, scores: String
    if selected == "1 of 1" {
      if let split = row.range(of: ": base=") {
        label = String(row[..<split.lowerBound])
        scores = String(row[split.upperBound...]).replacingOccurrences(of: " cand=", with: " candidate=")
      } else if let split = row.range(of: " baseline="), split.lowerBound > row.startIndex {
        label = "Seed " + row[..<split.lowerBound]
        scores = String(row[split.upperBound...])
      } else { return nil }
    } else {
      guard !selected.contains(" of "), !selected.isEmpty, row.hasPrefix("baseline=") else { return nil }
      label = "Seed " + selected
      scores = String(row.dropFirst("baseline=".count))
    }
    let values = scores.components(separatedBy: " ")
    guard !label.isEmpty, label.utf8.count <= 96, (3...4).contains(values.count),
          values[1].hasPrefix("candidate="), values[2].hasPrefix("Δ="),
          values.count == 3 || ["(loss)", "(gain)", "(tie)"].contains(values[3]) else { return nil }
    let points = [values[0], String(values[1].dropFirst("candidate=".count)), String(values[2].dropFirst(2))]
    guard points.allSatisfy({ $0.utf8.count <= 40 && Double($0.replacingOccurrences(of: "−", with: "-"))?.isFinite == true })
    else { return nil }
    return "\(label) · \(points[0]) → \(points[1]) · Δ \(points[2])"
  }
}
