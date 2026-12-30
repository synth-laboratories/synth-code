import AppKit

/// Shows one result of a connected tool. It asks nothing of a server: only a press of a button does, and the bridge decides
/// whether that press waits for an approval.
@MainActor
final class ResultCardView: NSView {
  struct Actions {
    /// True when the runtime took it.
    var act: (_ card: String, _ act: String) async -> Bool
    /// Opens or closes the text of a source that was read already.
    var turn: (_ source: String) -> Void
  }

  /// Words of a server and of its sources, not of this app.
  static let data = NSUserInterfaceItemIdentifier("result-data")
  private static let edge: CGFloat = 12, gap: CGFloat = 8, button: CGFloat = 24, column: CGFloat = 64
  let card: ResultCard
  private let actions: Actions
  private let open: Set<String>
  private let status = NSTextField(labelWithString: "")
  private var clock: Timer?
  private var bottom: CGFloat = edge

  override var isFlipped: Bool { true }
  private var inner: CGFloat { max(40, bounds.width - 2 * Self.edge) }

  init(_ card: ResultCard, width: CGFloat, open: Set<String>, actions: Actions) {
    (self.card, self.open, self.actions) = (card, open, actions)
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: 0))
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityLabel(card.name + ", " + card.status(now: .now))
    head()
    for block in card.blocks { place(block) }
    if !card.acts.isEmpty { foot() }
    setFrameSize(NSSize(width: width, height: ceil(bottom - Self.gap + Self.edge)))
  }

  required init?(coder: NSCoder) { nil }

  // MARK: Clock

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    clock?.invalidate()
    clock = nil
    guard window != nil, card.since != nil else { return }
    clock = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
      MainActor.assumeIsolated { self?.tell() }
    }
  }

  private func tell() {
    guard !visibleRect.isEmpty else { return }
    status.stringValue = card.status(now: .now)
  }

  // MARK: Places

  private func text(_ value: String, size: CGFloat = 13, color: NSColor = WorkspaceType.body, weight: NSFont.Weight = .regular, lines: Int = 0,
                    selectable: Bool = true) -> NSTextField {
    let field = NSTextField(wrappingLabelWithString: value)
    field.font = .monospacedDigitSystemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.isSelectable = selectable
    field.allowsEditingTextAttributes = false
    field.maximumNumberOfLines = lines
    if lines == 1 { field.usesSingleLineMode = true }
    field.lineBreakMode = lines == 1 ? .byTruncatingTail : .byWordWrapping
    field.cell?.truncatesLastVisibleLine = lines > 0
    return field
  }

  private func data(_ value: String, size: CGFloat = 12, color: NSColor = WorkspaceType.body, weight: NSFont.Weight = .regular, lines: Int = 0) -> NSTextField {
    let field = text(value, size: size, color: color, weight: weight, lines: lines)
    field.identifier = Self.data
    return field
  }

  /// Puts FIELD in its place. What does not fit is whole in its tooltip.
  @discardableResult
  private func add(_ field: NSTextField, x: CGFloat, width: CGFloat, y: CGFloat) -> CGFloat {
    if field.maximumNumberOfLines == 1 ? needed(field) > width + 2 : isCut(field, width: width) { field.toolTip = field.stringValue }
    let height = ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 100_000)).height ?? 17)
    field.frame = NSRect(x: x, y: y, width: width, height: height)
    addSubview(field)
    return height
  }

  private func isCut(_ field: NSTextField, width: CGFloat) -> Bool {
    guard field.maximumNumberOfLines > 0 else { return false }
    let whole = field.attributedStringValue.boundingRect(with: NSSize(width: width - 4, height: 100_000), options: [.usesLineFragmentOrigin, .usesFontLeading])
    return whole.height > (field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 100_000)).height ?? 0) + 2
  }

  private func needed(_ field: NSTextField) -> CGFloat { ceil(field.cell?.cellSize.width ?? 0) + 2 }

  private func head() {
    let name = text(card.name, color: WorkspaceType.body, weight: .medium, lines: 1, selectable: false)
    status.stringValue = card.status(now: .now)
    status.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    status.textColor = card.state.tone.color
    let said = needed(status) + (card.since == nil ? 0 : 16)
    // Beside the name when there is room for both, else below it: the state and the cost are never cut.
    if needed(name) + said + 16 <= inner {
      let height = add(name, x: Self.edge, width: inner - said - 16, y: bottom)
      status.alignment = .right
      add(status, x: Self.edge + inner - said, width: said, y: bottom + 1)
      bottom += height + Self.gap
      return
    }
    bottom += add(name, x: Self.edge, width: inner, y: bottom) + 2
    status.maximumNumberOfLines = 0
    status.lineBreakMode = .byWordWrapping
    status.cell?.wraps = true
    bottom += add(status, x: Self.edge, width: inner, y: bottom) + Self.gap
  }

  private func place(_ block: ResultCard.Block) {
    switch block {
    case .words(let words, let quiet):
      bottom += add(data(words, size: 13, color: quiet ? WorkspaceType.muted : WorkspaceType.body), x: Self.edge, width: inner, y: bottom) + Self.gap
    case .fields(let rows, let more):
      let names = rows.map { data($0[0], color: WorkspaceType.muted, lines: 1) }
      let side = min(inner / 3, names.map(needed).max() ?? 0)
      for (name, row) in zip(names, rows) {
        add(name, x: Self.edge, width: side, y: bottom)
        let value = add(data(row[1]), x: Self.edge + side + 12, width: inner - side - 12, y: bottom)
        bottom += max(17, value) + 4
      }
      rest([(more, "more")])
    case .table(let columns, let rows, let more, let moreColumns):
      table(columns, rows)
      let fits = shown(columns.count)
      let hidden = moreColumns + columns.count - fits
      rest([(more, "more"), (hidden, hidden == 1 ? "more column" : "more columns")])
    case .items(let title, let items, let more):
      bottom += add(text(title, size: 12, color: WorkspaceType.muted, lines: 1), x: Self.edge, width: inner, y: bottom) + 4
      items.forEach(source)
      rest([(more, "more")])
    }
  }

  /// How many of COUNT columns have room.
  private func shown(_ count: Int) -> Int { max(1, min(count, Int((inner + 12) / (Self.column + 12)))) }

  private func table(_ columns: [String], _ rows: [[String]]) {
    let fits = shown(columns.count)
    let cells = ([columns] + rows).enumerated().map { at, row in
      row.prefix(fits).map { data($0, color: at == 0 ? WorkspaceType.muted : WorkspaceType.body, lines: 1) }
    }
    let widths = ResultCard.widths((0..<fits).map { at in cells.map { needed($0[at]) }.max() ?? 0 }, room: inner - 12 * CGFloat(fits - 1))
    for row in cells {
      var (x, height) = (Self.edge, CGFloat(17))
      for (cell, width) in zip(row, widths) {
        height = max(height, add(cell, x: x, width: floor(width), y: bottom))
        x += width + 12
      }
      bottom += height + 4
    }
  }

  /// How much of the answer is not here.
  private func rest(_ counts: [(Int, String)]) {
    let said = counts.filter { $0.0 > 0 }.map { "\($0.0) \($0.1)" }.joined(separator: " · ")
    if !said.isEmpty { bottom += add(text(said, size: 12, color: WorkspaceType.muted, lines: 1), x: Self.edge, width: inner, y: bottom) }
    bottom += Self.gap
  }

  private func source(_ item: ResultCard.Item) {
    let key = card.id + "/" + item.mark, isOpen = open.contains(key)
    let mark = text(item.mark, size: 12, color: WorkspaceType.muted, lines: 1, selectable: false)
    let left = Self.edge + max(20, needed(mark) + 6)
    var act: ActButton?
    if !item.body.isEmpty {
      act = ActButton(isOpen ? "Close" : "Open", spoken: (isOpen ? "Close" : "Open") + " source " + item.mark) { [weak self] _ in self?.actions.turn(key) }
      act?.setAccessibilityExpanded(isOpen)
    } else if let offered = item.act {
      act = ActButton(offered.label, spoken: offered.label + ", source " + item.mark) { [weak self] in self?.press(offered, $0) }
    }
    let taken = act.map { $0.frame.width + 10 } ?? 0
    add(mark, x: Self.edge, width: left - Self.edge - 4, y: bottom + 4)
    let name = data(item.title, size: 13, weight: .medium, lines: 2), note = text(item.note, size: 12, color: WorkspaceType.muted, lines: 1)
    let room = Self.edge + inner - left - taken
    if let act {
      act.setFrameOrigin(NSPoint(x: Self.edge + inner - act.frame.width, y: bottom))
      addSubview(act)
    }
    if needed(name) + (item.note.isEmpty ? 0 : needed(note) + 10) <= room {
      let wide = min(needed(name), room)
      add(name, x: left, width: wide, y: bottom + 3)
      if !item.note.isEmpty { add(note, x: left + wide + 10, width: room - wide - 10, y: bottom + 4) }
      bottom += Self.button + 2
    } else {
      bottom += max(Self.button, add(name, x: left, width: room, y: bottom + 3) + 5) + 2
      if !item.note.isEmpty {
        note.maximumNumberOfLines = 0
        note.usesSingleLineMode = false
        note.lineBreakMode = .byWordWrapping
        bottom += add(note, x: left, width: Self.edge + inner - left, y: bottom) + 2
      }
    }
    let words = isOpen ? item.body : item.passage
    if !words.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
      let field = data(words, color: isOpen ? WorkspaceType.body : WorkspaceType.muted, lines: isOpen ? 0 : 3)
      // The columns of a source stand as its author set them.
      if isOpen { field.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular) }
      bottom += add(field, x: left, width: Self.edge + inner - left, y: bottom)
    }
    bottom += Self.gap
  }

  private func foot() {
    var x = Self.edge
    for offered in card.acts {
      let act = ActButton(offered.label, spoken: offered.label + ", " + card.name) { [weak self] in self?.press(offered, $0) }
      if x > Self.edge, x + act.frame.width > Self.edge + inner { x = Self.edge; bottom += Self.button + 6 }
      act.setFrameOrigin(NSPoint(x: x, y: bottom))
      addSubview(act)
      x += act.frame.width + 8
    }
    bottom += Self.button + Self.gap
  }

  /// One press is one request: the button waits until the runtime has answered.
  private func press(_ offered: ResultCard.Act, _ button: ActButton) {
    button.isEnabled = false
    Task { [actions, card] in
      _ = await actions.act(card.id, offered.id)
      button.isEnabled = true
    }
  }

  override func draw(_ dirtyRect: NSRect) {
    Ink.line(NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 8, yRadius: 8), .separatorColor)
  }
}

/// A small button of a card.
@MainActor
final class ActButton: NSButton {
  private let pressed: (ActButton) -> Void

  init(_ label: String, spoken: String, _ pressed: @escaping (ActButton) -> Void) {
    self.pressed = pressed
    super.init(frame: .zero)
    title = label
    font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    bezelStyle = .rounded
    controlSize = .regular
    target = self
    action = #selector(press)
    setAccessibilityLabel(spoken)
    setFrameSize(NSSize(width: ceil(intrinsicContentSize.width), height: 24))
  }

  required init?(coder: NSCoder) { nil }

  @objc private func press() { pressed(self) }
}

/// The midpoint always means zero. Both sides share a scale and neither sign implies improvement.
@MainActor
final class TrialIntervalView: NSView {
  private let interval: TrialInterval
  override var isFlipped: Bool { true }

  init(_ interval: TrialInterval, width: CGFloat) {
    self.interval = interval
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: 31))
    setAccessibilityElement(true)
    setAccessibilityRole(.image)
    setAccessibilityLabel("Quoted 95% interval · " + interval.position)
    setAccessibilityIdentifier("transcript.trial.interval")
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    let middle = bounds.midX, half = max(0, middle - 7)
    func x(_ number: Double) -> CGFloat { middle + half * CGFloat(number / interval.extent) }
    let a = x(interval.lower), b = x(interval.upper)
    WorkspaceType.muted.withAlphaComponent(0.35).setFill()
    NSRect(x: 6, y: 9, width: 2 * half + 2, height: 1).fill()
    WorkspaceType.muted.setFill()
    NSRect(x: middle - 0.5, y: 2, width: 1, height: 15).fill()
    let attributes: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 10), .foregroundColor: WorkspaceType.muted]
    let zero = "0" as NSString
    zero.draw(at: NSPoint(x: middle - zero.size(withAttributes: attributes).width / 2, y: 17), withAttributes: attributes)
    StateTone.accent.color.setFill()
    NSRect(x: a, y: 8, width: b - a, height: 3).fill()
    for end in [a, b] { NSRect(x: end - 1, y: 5, width: 2, height: 9).fill() }
    WorkspaceType.body.setFill()
    NSBezierPath(ovalIn: NSRect(x: x(interval.mean) - 4.5, y: 5, width: 9, height: 9)).fill()
  }
}

/// The same disclosure for a notebook excerpt and a delivered thread message.
@MainActor
final class QuoteSourceBar: NSView {
  let disclosure: Button
  override var isFlipped: Bool { true }

  init(_ kind: String, source: String, detail: String, id: String, tone: StateTone,
       width: CGFloat, expanded: Bool, toggle: @escaping () -> Void) {
    disclosure = Button("", toggle)
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: 28))
    let tag = TranscriptTag(kind, tone: tone)
    let tagWidth = min(width - 26, tag.intrinsicContentSize.width)
    tag.frame = NSRect(x: 0, y: 4, width: tagWidth, height: TranscriptTag.height)
    let file = NSTextField(labelWithString: source)
    file.font = .systemFont(ofSize: 12)
    file.textColor = WorkspaceType.muted
    file.lineBreakMode = .byTruncatingMiddle
    file.frame = NSRect(x: tagWidth + 6, y: 5, width: max(0, width - tagWidth - 27), height: 18)
    let icon = NSImageView()
    icon.image = NSImage(systemSymbolName: expanded ? "chevron.down" : "chevron.right", accessibilityDescription: nil)
    icon.contentTintColor = WorkspaceType.muted
    icon.frame = NSRect(x: width - 15, y: 6, width: 14, height: 14)
    addSubview(tag)
    addSubview(file)
    addSubview(icon)
    disclosure.isBordered = false
    disclosure.frame = bounds
    disclosure.setAccessibilityIdentifier("transcript." + id + ".disclosure")
    disclosure.setAccessibilityLabel((expanded ? "Collapse" : "Show full message") + " · " + kind + " · " + source)
    disclosure.setAccessibilityHelp(detail)
    disclosure.setAccessibilityExpanded(expanded)
    disclosure.toolTip = detail
    addSubview(disclosure)
  }

  required init?(coder: NSCoder) { nil }
}

/// A notebook excerpt stays inside the user bubble. Its disclosure reveals the exact sent text.
@MainActor
final class NotebookExcerptView: NSView {
  let disclosure: Button
  override var isFlipped: Bool { true }

  init(_ excerpt: NotebookExcerpt, width: CGFloat, expanded: Bool, toggle: @escaping () -> Void) {
    let bar: QuoteSourceBar
    switch excerpt.content {
    case .trial:
      bar = QuoteSourceBar("Trial quote", source: excerpt.source, detail: excerpt.source, id: "trial",
                           tone: .muted, width: width, expanded: expanded, toggle: toggle)
    case .pin(let pin):
      bar = QuoteSourceBar("Pin quote", source: excerpt.source, detail: excerpt.source + " · " + pin.detail, id: "pin",
                           tone: pin.caution ? .warn : .muted, width: width, expanded: expanded, toggle: toggle)
    }
    disclosure = bar.disclosure
    super.init(frame: bar.bounds)
    addSubview(bar)
    if !expanded {
      var y: CGFloat = 31
      func line(_ words: String, font: NSFont, color: NSColor) {
        if words.isEmpty { return }
        let field = NSTextField(wrappingLabelWithString: words)
        field.isSelectable = true
        field.font = font
        field.textColor = color
        let size = field.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 100_000))
        field.frame = NSRect(x: 0, y: y, width: width, height: ceil(size.height) + 2)
        addSubview(field)
        y = field.frame.maxY + 2
      }
      if case .pin(let pin) = excerpt.content {
        line(pin.standing, font: .systemFont(ofSize: 12, weight: .medium),
             color: pin.caution ? StateTone.warn.color : WorkspaceType.body)
        line(pin.page, font: .systemFont(ofSize: 12), color: WorkspaceType.muted)
        line(pin.claim, font: .systemFont(ofSize: 13, weight: .medium), color: WorkspaceType.body)
        if let outcome = pin.outcome {
          line(outcome, font: .systemFont(ofSize: 13), color: WorkspaceType.body)
        }
        line(pin.method, font: .systemFont(ofSize: 12), color: WorkspaceType.muted)
        setFrameSize(NSSize(width: width, height: y))
        return
      }
      guard case .trial(let quote) = excerpt.content else { return }
      if let comparison = quote.comparison {
        line(comparison, font: .systemFont(ofSize: 12, weight: .medium), color: WorkspaceType.body)
      }
      line(quote.headline, font: .monospacedDigitSystemFont(ofSize: 14, weight: .semibold),
           color: quote.caution ? StateTone.warn.color : WorkspaceType.body)
      if let interval = quote.interval {
        let plot = TrialIntervalView(interval, width: width)
        plot.setFrameOrigin(NSPoint(x: 0, y: y))
        addSubview(plot)
        y = plot.frame.maxY + 2
      }
      line(quote.details, font: .monospacedDigitSystemFont(ofSize: 12, weight: .regular), color: WorkspaceType.body)
      if let breakdown = quote.breakdown {
        line(breakdown, font: .monospacedDigitSystemFont(ofSize: 12, weight: .regular), color: WorkspaceType.body)
      }
      line(quote.scope, font: .systemFont(ofSize: 12), color: WorkspaceType.muted)
      if let pair = quote.selectedPair {
        y += 3
        line(pair, font: .monospacedDigitSystemFont(ofSize: 12, weight: .medium), color: WorkspaceType.body)
      }
      setFrameSize(NSSize(width: width, height: y))
    }
  }

  required init?(coder: NSCoder) { nil }
}
