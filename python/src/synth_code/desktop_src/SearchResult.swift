import AppKit

/// What a floating panel shows, by the bridge's own name for it.
enum PanelKind: String {
  case comparison, question, excerpt, script

  var heading: String {
    switch self {
    case .comparison: "Comparison"
    case .question: "Decision"
    case .excerpt: "Search result"
    case .script: "Script panel"
    }
  }

  /// What the panel itself says it is about, as the bridge's snapshot has it.
  func subject(_ view: Object) -> String? {
    switch self {
    case .comparison: nil
    case .question: (view["question"] as? Object)?["prompt"] as? String
    case .excerpt: (view["excerpt"] as? Object)?["query"] as? String
    case .script: ((view["requested"] as? Object)?["labels"] as? [String])?.first
    }
  }

  /// What its pill shows until the runtime answers.
  func pillFace(_ view: Object) -> PillFace {
    PillFace(name: subject(view) ?? heading, state: self == .question ? .needsYou : .waiting)
  }
}

/// One Local Index result as the bridge drew it: its lines, what each of them is, where the searched words
/// stand, and what can be done with it now. The words of every action come with the record.
struct SearchResult {
  enum Act: String { case next, previous, searchAgain = "search_again", openFile = "open_file", add = "add_to_message" }
  private enum Part: String { case source, state, name, text, hit, score, gap }
  struct Offer { let act: Act, title: String }
  private struct Mark { let row: Int, start: Int, end: Int }

  let lines: [String]
  let offers: [Offer]
  /// A drawn frame keeps its own shape; plain lines may go on in the next row.
  let wraps: Bool
  private let parts: [Int: Part]
  private let marks: [Mark]

  init?(_ report: Object) {
    guard PanelKind(rawValue: report["panel"] as? String ?? "") == .excerpt,
      let drawn = report["requested"] as? Object, let lines = drawn["labels"] as? [String] else { return nil }
    self.lines = lines
    wraps = drawn["engine"] as? String == "text"
    offers = (report["offers"] as? [Object] ?? []).compactMap { row in
      guard let act = Act(rawValue: row["act"] as? String ?? ""), let title = row["title"] as? String else { return nil }
      return Offer(act: act, title: title)
    }
    var parts = [Int: Part]()
    for (row, part) in drawn["parts"] as? [String: String] ?? [:] {
      if let row = Int(row) { parts[row] = Part(rawValue: part) }
    }
    self.parts = parts
    marks = (drawn["marks"] as? [[Int]] ?? []).compactMap { $0.count == 3 ? Mark(row: $0[0], start: $0[1], end: $0[2]) : nil }
  }

  /// The lines as they are; the searched words are heavier and in the accent.
  @MainActor func text(_ font: NSFont) -> NSAttributedString {
    let text = NSMutableAttributedString()
    let strong = NSFont.monospacedSystemFont(ofSize: font.pointSize, weight: .semibold)
    let indent = ceil(("› " as NSString).size(withAttributes: [.font: font]).width)
    for (row, line) in lines.enumerated() {
      let style = NSMutableParagraphStyle()
      style.lineBreakMode = wraps ? .byWordWrapping : .byClipping
      let ink: NSColor
      switch parts[row] {
      case .name, .text, .hit, .score:
        ink = Ink.paper
        style.headIndent = indent
      case .state: ink = StateTone.warn.color
      case .source, .gap: ink = Ink.muted
      case nil: ink = row == 0 ? Ink.lavender : Ink.muted
      }
      let shown = NSMutableAttributedString(string: line, attributes: [.font: font, .foregroundColor: ink, .paragraphStyle: style])
      for mark in marks where mark.row == row {
        // The bridge counts characters as Unicode scalars.
        let scalars = line.unicodeScalars
        guard let start = scalars.index(scalars.startIndex, offsetBy: mark.start, limitedBy: scalars.endIndex),
          let end = scalars.index(scalars.startIndex, offsetBy: mark.end, limitedBy: scalars.endIndex), start < end else { continue }
        shown.addAttributes([.font: strong, .foregroundColor: Ink.mint], range: NSRange(start..<end, in: line))
      }
      if row < lines.count - 1 { shown.append(NSAttributedString(string: "\n", attributes: [.font: font, .paragraphStyle: style])) }
      text.append(shown)
    }
    return text
  }
}

/// The file of a result at its line, to read. The bridge sends a bounded part as text: nothing here opens or runs the file.
@MainActor
final class ResultFile {
  let panel: NSPanel
  let text: ReviewText
  let viewport = NSScrollView()
  private let found: Int

  init?(_ value: Object) {
    guard let path = value["path"] as? String, let line = value["line"] as? Int, let first = value["first"] as? Int,
      let lines = value["lines"] as? [String], lines.indices.contains(line - first) else { return nil }
    found = line - first
    text = ReviewText.make(lines.enumerated().map {
      ReviewLine(kind: $0.offset == line - first ? .found : .plain, number: first + $0.offset, text: $0.element)
    })
    text.setAccessibilityLabel("File")
    panel = NSPanel(contentRect: NSRect(x: 0, y: 0, width: 720, height: 480), styleMask: [.titled, .closable, .resizable],
                    backing: .buffered, defer: true)
    panel.title = (path as NSString).lastPathComponent
    panel.isReleasedWhenClosed = false
    panel.autorecalculatesKeyViewLoop = true
    panel.initialFirstResponder = text
    panel.contentMinSize = NSSize(width: 420, height: 240)
    let place = label(path)
    place.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
    place.lineBreakMode = .byTruncatingMiddle
    place.toolTip = path
    let whole = value["whole"] as? Bool == true
    let facts = label("Line \(line.formatted())" + (whole ? "" : " · Lines \(first.formatted())–\((first + lines.count - 1).formatted()) shown"), secondary: true)
    facts.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    facts.textColor = WorkspaceType.muted
    viewport.documentView = text
    viewport.hasVerticalScroller = true
    viewport.autohidesScrollers = true
    viewport.drawsBackground = true
    viewport.backgroundColor = .textBackgroundColor
    viewport.borderType = .lineBorder
    viewport.setContentHuggingPriority(.init(1), for: .vertical)
    let close = Button("Close") { [weak panel] in panel?.orderOut(nil) }
    close.keyEquivalent = "\u{1b}"
    let rows: [NSView] = [place, facts, viewport, stack([NSView(), close], spacing: 8)]
    let column = stack(rows, vertical: true, spacing: 4)
    column.distribution = .fill
    column.translatesAutoresizingMaskIntoConstraints = false
    column.setCustomSpacing(12, after: facts)
    column.setCustomSpacing(12, after: viewport)
    guard let content = panel.contentView else { return nil }
    content.addSubview(column)
    rows.forEach { $0.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true }
    NSLayoutConstraint.activate([
      column.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
      column.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -20),
      column.topAnchor.constraint(equalTo: content.topAnchor, constant: 20),
      column.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -20),
    ])
  }

  /// Lays the lines out and brings the found one into view, with some lines above it.
  func settle() {
    panel.contentView?.layoutSubtreeIfNeeded()
    text.fit(viewport.contentView.bounds.width)
    let place = text.frame(ofRow: found)
    let most = max(0, text.frame.height - viewport.contentView.bounds.height)
    viewport.contentView.scroll(to: NSPoint(x: 0, y: min(most, max(0, place.minY - viewport.contentView.bounds.height / 3))))
    viewport.reflectScrolledClipView(viewport.contentView)
  }

  func show() {
    settle()
    panel.center()
    panel.makeKeyAndOrderFront(nil)
  }
}
