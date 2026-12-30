// Who wrote one line: each writer with its share, and where an agent's words came from.
import AppKit

/// One writer of a line, as the details show it.
struct NotebookAuthorShare {
  let name: String
  let units: Int
  /// The conversation, and when the owner took the words from it.
  var facts: [String] = []
  var open: (() -> Void)?

  /// SHARES as whole percents. The largest rests round up, so that they make a hundred.
  static func percents(_ units: [Int]) -> [Int] {
    let whole = max(1, units.reduce(0, +))
    var found = units.map { $0 * 100 / whole }
    let rests = units.indices.sorted { units[$0] * 100 % whole > units[$1] * 100 % whole }
    for index in rests.prefix(max(0, 100 - found.reduce(0, +))) { found[index] += 1 }
    return found
  }

  static func words(_ percent: Int) -> String { percent == 0 ? "< 1%" : "\(percent)%" }
}

@MainActor
final class NotebookAuthorDetails: NSViewController {
  let shares: [NotebookAuthorShare]
  private(set) var buttons: [NSButton] = []
  private static let width: CGFloat = 400, row: CGFloat = 38, edge: CGFloat = 14, most: CGFloat = 356
  private let onOpen: () -> Void

  /// ONOPEN runs before a conversation opens.
  init(_ shares: [NotebookAuthorShare], onOpen: @escaping () -> Void) {
    (self.shares, self.onOpen) = (shares, onOpen)
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func loadView() {
    let height = Self.edge * 2 + 24 + CGFloat(shares.count) * Self.row
    let content = NSView(frame: NSRect(x: 0, y: 0, width: Self.width, height: height))
    content.setAccessibilityLabel("Authors")
    let title = NSTextField(labelWithString: "Authors")
    title.font = .systemFont(ofSize: 13, weight: .semibold)
    title.frame = NSRect(x: Self.edge, y: height - Self.edge - 18, width: Self.width - 2 * Self.edge, height: 18)
    content.addSubview(title)
    let percents = NotebookAuthorShare.percents(shares.map(\.units))
    for (index, share) in shares.enumerated() {
      let y = height - Self.edge - 24 - CGFloat(index + 1) * Self.row
      add(share, percent: NotebookAuthorShare.words(percents[index]), at: y, to: content)
    }
    guard height > Self.most else { view = content; return }
    // A line can have a thousand writers. The first of them are at the top.
    let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: Self.width, height: Self.most))
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.documentView = content
    content.scroll(NSPoint(x: 0, y: height - Self.most))
    view = scroll
  }

  private func add(_ share: NotebookAuthorShare, percent: String, at y: CGFloat, to content: NSView) {
    let side: CGFloat = shares.contains { $0.open != nil } ? 66 : 0
    let words = Self.width - 2 * Self.edge - 48 - side
    let facts = share.facts.joined(separator: " · ")
    func label(_ text: String, _ size: CGFloat, _ color: NSColor, _ frame: NSRect) -> NSTextField {
      let field = NSTextField(labelWithString: text)
      field.font = .systemFont(ofSize: size)
      field.textColor = color
      field.lineBreakMode = .byTruncatingTail
      field.toolTip = text
      field.frame = frame
      content.addSubview(field)
      return field
    }
    let name = label(
      share.name, 13, NotebookWorkspace.text,
      NSRect(x: Self.edge, y: y + (facts.isEmpty ? 10 : 18), width: words, height: 18))
    name.setAccessibilityLabel(share.name + ", " + percent)
    if !facts.isEmpty {
      _ = label(facts, 11, NotebookWorkspace.quiet, NSRect(x: Self.edge, y: y + 3, width: words, height: 15))
    }
    let part = label(
      percent, 13, NotebookWorkspace.quiet, NSRect(x: Self.edge + words, y: y + 10, width: 44, height: 18))
    part.alignment = .right
    part.setAccessibilityElement(false)
    guard share.open != nil else { return }
    let button = NSButton(title: "Open", target: self, action: #selector(openSource(_:)))
    button.bezelStyle = .rounded
    button.controlSize = .small
    button.tag = buttons.count
    button.setAccessibilityLabel("Open conversation with " + share.name)
    button.frame = NSRect(x: Self.width - Self.edge - 58, y: y + 7, width: 58, height: 24)
    content.addSubview(button)
    buttons.append(button)
  }

  @objc private func openSource(_ sender: NSButton) {
    let sources = shares.compactMap(\.open)
    guard sources.indices.contains(sender.tag) else { return }
    onOpen()
    sources[sender.tag]()
  }
}

@MainActor
extension NotebookWorkspace {
  /// Shows who wrote the line BLOCKID, by what the store says now. The open line is saved first.
  func showAuthors(of blockID: String, from anchor: NSView? = nil) {
    afterSave { [weak self] in
      guard let self else { return }
      readAuthorship { [weak self] failure in
        guard let self, let block = response?.blocks.first(where: { $0.id == blockID }) else { return }
        if let failure { return showNotice(failure) }
        let row = visibleBlocks.firstIndex { $0.id == blockID }
        let line = row.flatMap { self.table.view(atColumn: 0, row: $0, makeIfNecessary: false) }
        let details = NotebookAuthorDetails(shares(of: block)) { [weak self] in self?.dismissPrompts() }
        let mark = anchor?.window == nil ? (line as? NotebookCanvasRow)?.writer : anchor
        presentPopoverPrompt(details, anchor: mark ?? line ?? moreButton)
      }
    }
  }

  /// The writers of BLOCK in the order of their text. Each source of an agent is one of them.
  func shares(of block: NotebookBlock) -> [NotebookAuthorShare] {
    var order: [String] = [], units: [String: Int] = [:], runs: [String: NotebookAuthorRun] = [:]
    for run in authors(of: block).runs {
      // An agent without a source that is known is one writer, however its runs name it.
      let key = run.by.rawValue + (run.reference.flatMap { writers.sources[$0] }?.reference ?? "")
      if units[key] == nil { order.append(key) }
      units[key, default: 0] += run.length
      runs[key] = run
    }
    return order.compactMap { key in
      guard let run = runs[key], let count = units[key] else { return nil }
      guard run.by == .agent, let source = run.reference.flatMap({ writers.sources[$0] }) else {
        return NotebookAuthorShare(name: run.by.label, units: count)
      }
      let place = conversation(of: source)
      return NotebookAuthorShare(
        name: source.agent ?? run.by.label, units: count,
        facts: [place.title, source.accepted.flatMap(Self.moment)].compactMap { $0 }, open: place.open)
    }
  }

  /// The name of the conversation of SOURCE and the way there, as far as the app has it.
  private func conversation(of source: NotebookAuthorship.Source) -> (title: String?, open: (() -> Void)?) {
    guard let id = source.conversation else { return (nil, nil) }
    let main = host ?? self
    if source.kind == NotebookAuthorship.message, let link = main.projectTree.link(named: id) {
      return (link.title, { [weak main] in main?.onTreeAction?("coding-thread", link.id) })
    }
    // Words that were copied name an agent session, which may be gone, or a thread of the notebook.
    let link = main.projectTree.link(id)
    if source.kind == NotebookAuthorship.message, link == nil { return (nil, nil) }
    guard let turn = source.message, main.onOpenThread != nil else { return (link?.title, nil) }
    return (link?.title, { [weak main] in main?.onOpenThread?(id, turn) })
  }

  private static func moment(_ text: String) -> String? {
    // The store writes parts of a second, which this reader takes only when it is told to.
    let reader = ISO8601DateFormatter()
    let date = reader.date(from: text) ?? {
      reader.formatOptions.insert(.withFractionalSeconds)
      return reader.date(from: text)
    }()
    return date?.formatted(date: .abbreviated, time: .shortened)
  }
}
