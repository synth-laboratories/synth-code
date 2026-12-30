import AppKit

/// What the list says of an automation for its card in the conversation (`automation_inline.py`).
struct AutomationCardFace: Decodable, Equatable, Sendable {
  let does: String
  let now: String
  let madeBy: String
  /// The state itself, where the list's badge may be the next time.
  let word: String
  let graph: [AutomationNode]

  enum CodingKeys: String, CodingKey {
    case does, now, word, graph
    case madeBy = "made_by"
  }

  /// The same while nobody can say whether it still runs: `word` stands in for each running state.
  func lastReported(_ word: String, running: Bool) -> AutomationCardFace {
    AutomationCardFace(
      does: does, now: now, madeBy: madeBy, word: running ? word : self.word,
      graph: graph.map { $0.state == .running ? AutomationNode(name: $0.name, state: .waiting, word: word, after: $0.after) : $0 })
  }
}

/// Where a card stands: a row of the bridge's thread (`companion/desktop_boxes.py`).
struct AutomationPlace: Equatable {
  let id: String
  /// The event at which it was made: a name can be given again after it was removed.
  let seq: Int
  /// The word for one that is no longer in the list.
  let gone: String?

  init?(_ row: [String: Any]) {
    guard let id = row["box"] as? String, !id.isEmpty else { return nil }
    (self.id, seq, gone) = (id, row["seq"] as? Int ?? 0, row["gone"] as? String)
  }

  /// The same place, whether or not the automation still is in the list.
  var key: String { "\(seq) \(id)" }
}

/// What a card shows. DETAIL is what the list said last.
struct AutomationCardContent: InlineContent {
  enum Standing: Equatable { case listed, unknown, removed }

  let row: AutomationPlace
  let name: String
  let detail: AutomationDetailModel?
  let standing: Standing
  let place: InlinePlace

  @MainActor
  init(_ row: AutomationPlace, name: String, detail: AutomationDetailModel?, standing: Standing) {
    (self.row, self.name, self.detail, self.standing) = (row, name, detail, standing)
    place = InlinePlace(id: row.key, height: AutomationCardView.height(detail, bare: row.gone != nil))
  }
}

/// The cards of the open conversation: it makes them and gives them the newest list.
@MainActor
final class AutomationCardHost {
  private let stage = InlineStage<AutomationCardView>()
  /// What each card shows, so that one whose automation was removed keeps its words and its height.
  private var contents = [String: AutomationCardContent]()
  private var projection: AutomationDrawerProjection?
  var onOpen: (_ id: String) -> Void = { _ in }
  /// Set when something can keep an automation in sight as a pill.
  var onKeepAsPill: ((_ automation: AutomationDrawerRow, _ floating: Bool) -> Void)?

  /// False when a changed definition gives a card another height, so the conversation has to be laid out again.
  func take(_ newer: AutomationDrawerProjection?) -> Bool {
    let read = projection != nil
    projection = newer
    let next = contents.mapValues { content(of: $0.row, name: $0.name, read: read) }
    let fits = next.allSatisfy { contents[$0.key]?.place == $0.value.place }
    contents = next
    stage.take(next.values)
    return fits
  }

  func card(_ row: AutomationPlace, name: String, width: CGFloat) -> AutomationCardView {
    let content = content(of: row, name: name, read: false)
    contents[row.key] = content
    let view = AutomationCardView(content, width: width) { [weak self] in self?.onOpen($0) }
    view.onKeepAsPill = onKeepAsPill
    stage.add(view, id: content.place.id)
    return view
  }

  /// Another conversation is open.
  func clear() { (contents, projection) = ([:], nil) }

  /// READ: the list was read before too, so one that was in it and is not any more was removed.
  private func content(of row: AutomationPlace, name: String, read: Bool) -> AutomationCardContent {
    let before = contents[row.key]
    if row.gone != nil { return .init(row, name: name, detail: before?.detail, standing: .removed) }
    if let listed = projection?.detail(for: row.id) { return .init(row, name: name, detail: listed, standing: .listed) }
    let gone = before?.standing == .removed || read && projection != nil && before?.standing == .listed
    return .init(row, name: name, detail: before?.detail, standing: gone ? .removed : .unknown)
  }
}

/// One automation in the conversation: its name, its state, what it does and where it is now. Its height comes from its
/// definition alone, so a change of state is drawn in place and moves nothing.
@MainActor
final class AutomationCardView: NSButton, InlineStanding {
  static let gap: CGFloat = 16
  private static let inset: CGFloat = 12, textHeight: CGFloat = 74, bareHeight: CGFloat = 40, corner: CGFloat = 8

  private(set) var content: AutomationCardContent
  private let open: (String) -> Void
  private(set) var shownState = AgentState.idle("")
  private(set) var graph: AutomationGraphView?
  /// Chosen in the card's menu, when something can keep its face as a pill.
  var onKeepAsPill: ((_ automation: AutomationDrawerRow, _ floating: Bool) -> Void)?
  private var inside = false

  override var isFlipped: Bool { true }

  init(_ content: AutomationCardContent, width: CGFloat, open: @escaping (String) -> Void) {
    (self.content, self.open) = (content, open)
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: content.place.height))
    title = ""
    isBordered = false
    setButtonType(.momentaryChange)
    target = self
    action = #selector(pressed)
    setAccessibilityElement(true)
    setAccessibilityRole(.button)
    draw()
  }

  required init?(coder: NSCoder) { nil }

  /// BARE: only its name is known of one that was removed before this thread was opened.
  static func height(_ detail: AutomationDetailModel?, bare: Bool = false) -> CGFloat {
    if detail == nil, bare { return bareHeight }
    let nodes = detail?.card?.graph ?? []
    return textHeight + (nodes.isEmpty ? 0 : AutomationGraphView.height(nodes) + 10)
  }

  func show(_ content: AutomationCardContent) {
    self.content = content
    draw()
  }

  private func draw() {
    subviews.forEach { $0.removeFromSuperview() }
    let (detail, name) = (content.detail, content.name)
    let face = detail?.card, word: String
    switch content.standing {
    case .listed: word = face?.word ?? detail?.row.badge ?? Self.unknown
    case .unknown: word = Self.unknown
    case .removed: word = content.row.gone ?? Self.removed
    }
    shownState = content.standing == .listed ? detail?.row.shown(as: word) ?? .off(word) : .off(word)
    isEnabled = content.standing == .listed

    let left = Self.inset + 24, right = bounds.width - Self.inset
    let mark = NSImageView(frame: NSRect(x: Self.inset, y: 12, width: 16, height: 16))
    mark.image = NSImage(systemSymbolName: Self.symbol(detail?.row.kind), accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .regular))
    mark.contentTintColor = WorkspaceType.muted
    addSubview(mark)

    let badge = StateBadge(shownState, word: word)
    let column = min(StateBadge.column, bounds.width * 0.4)
    badge.frame = NSRect(x: right - column + StateBadge.edge, y: 8, width: column, height: 24)
    badge.standAtEnd(on: 17)
    addSubview(badge)

    let title = line(detail?.row.label ?? name, .systemFont(ofSize: 13, weight: .semibold), WorkspaceType.body)
    let room = badge.frame.minX - left - 8
    let titled = min(room, ceil(title.intrinsicContentSize.width) + 6)
    title.stand(on: 25, x: left, width: titled)
    if let kind = detail?.row.kind, room - titled > 80 {
      line(kind, WorkspaceType.reading(12), WorkspaceType.muted).stand(on: 25, x: left + titled + 6, width: room - titled - 6)
    }
    line(face?.does ?? "", WorkspaceType.reading(13), WorkspaceType.body).stand(on: 44, x: left, width: right - left)
    line(face?.now ?? "", WorkspaceType.reading(12), WorkspaceType.muted).stand(on: 62, x: left, width: right - left)

    graph = nil
    if let nodes = face?.graph, !nodes.isEmpty {
      let graph = AutomationGraphView(nodes, width: right - left)
      graph.setFrameOrigin(NSPoint(x: left, y: Self.textHeight))
      addSubview(graph)
      self.graph = graph
    }
    subviews.forEach { $0.setAccessibilityElement(false) }
    let said = [detail?.row.label ?? name, detail?.row.kind, word, face?.does, face?.now, graph?.said]
      .compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
    if accessibilityLabel() != said { setAccessibilityLabel(said) }
    toolTip = [face?.does, face?.now].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: "\n")
    needsDisplay = true
  }

  private static let removed = "Removed", unknown = "Unknown"

  private func line(_ text: String, _ font: NSFont, _ color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    (field.font, field.textColor, field.lineBreakMode) = (font, color, .byTruncatingTail)
    field.maximumNumberOfLines = 1
    addSubview(field)
    return field
  }

  private static func symbol(_ kind: String?) -> String {
    switch kind {
    case "Schedule": "clock"
    case "Watcher": "eye"
    case "Event": "bolt"
    case "Step plan", "Moves between states": "point.3.connected.trianglepath.dotted"
    case "Live panel": "macwindow"
    default: "gearshape"
    }
  }

  override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.activeInKeyWindow, .mouseEnteredAndExited, .inVisibleRect], owner: self))
  }
  override func mouseEntered(with event: NSEvent) { inside = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { inside = false; needsDisplay = true }

  override func draw(_ dirtyRect: NSRect) {
    let shape = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: Self.corner, yRadius: Self.corner)
    WorkspaceType.sideList.setFill()
    shape.fill()
    if isEnabled, inside || isHighlighted {
      NSColor.labelColor.withAlphaComponent(isHighlighted ? 0.049 : 0.029).setFill()
      shape.fill()
    }
    NSColor.separatorColor.setStroke()
    shape.lineWidth = 1
    shape.stroke()
  }

  override var acceptsFirstResponder: Bool { isEnabled }
  override var focusRingMaskBounds: NSRect { bounds }
  override func drawFocusRingMask() { NSBezierPath(roundedRect: bounds, xRadius: Self.corner, yRadius: Self.corner).fill() }

  override func menu(for event: NSEvent) -> NSMenu? {
    guard let onKeepAsPill, isEnabled, let automation = content.detail?.row else { return nil }
    let menu = NSMenu()
    PillMenu.addKeep(to: menu) { onKeepAsPill(automation, $0) }
    return menu
  }

  @objc private func pressed() { open(content.row.id) }
}

extension AutomationDrawerRow {
  /// The state's color and mark with WORD in place of the list's badge.
  func shown(as word: String) -> AgentState {
    AutomationDrawerRow(id: id, label: label, title: title, kind: kind, state: state, badge: word, alert: alert).shown
  }
}
