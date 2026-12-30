import AppKit

/// Strict decode errors for the `synth.automations.v1` payload.
enum AutomationProjectionError: Error, LocalizedError, Equatable {
  case unsupportedSchema(String)
  case invalidPayload(String)

  var errorDescription: String? {
    switch self {
    case .unsupportedSchema(let found): return "Unsupported automations schema: \(found)"
    case .invalidPayload: return "Automations not readable"
    }
  }
}

enum AutomationState: String, Decodable, Sendable {
  case running, waiting, stale, paused, done, failed, cancelled
}

enum AutomationStepState: String, Decodable, Sendable {
  case waiting, running, done, failed, blocked, cancelled, unknown
}

enum AutomationControlAction: String, Decodable, Sendable {
  case pause, resume, cancel, remove
  case runNow = "run_now"
}

// The words below arrive finished from `automation_view.py`, which the terminal draws from too.

struct AutomationDrawerRow: Decodable, Equatable, Sendable {
  let id: String
  let label: String
  let title: String
  let kind: String
  let state: AutomationState
  let badge: String
  let alert: Bool
}

struct AutomationFact: Decodable, Equatable, Sendable {
  let label: String
  let value: String
}

struct AutomationStep: Decodable, Equatable, Sendable {
  let name: String
  let state: AutomationStepState
  let badge: String
  let command: String
  let detail: String
}

struct AutomationMachineState: Decodable, Equatable, Sendable {
  let name: String
  let current: Bool
  let terminal: Bool
}

struct AutomationMachine: Decodable, Equatable, Sendable {
  let used: String
  let limitReached: Bool
  let states: [AutomationMachineState]
  let transitions: [String]

  enum CodingKeys: String, CodingKey {
    case used, states, transitions
    case limitReached = "limit_reached"
  }
}

struct AutomationHistoryEntry: Decodable, Equatable, Sendable {
  let text: String
  let outcome: String
  let when: String
}

struct AutomationControl: Decodable, Equatable, Sendable {
  let action: AutomationControlAction
  let label: String
  let allowed: Bool
  let refusal: String?
}

struct AutomationDetailModel: Decodable, Equatable, Sendable {
  let row: AutomationDrawerRow
  let facts: [AutomationFact]
  let steps: [AutomationStep]
  let machine: AutomationMachine?
  let history: [AutomationHistoryEntry]
  let controls: [AutomationControl]
  /// Absent from a bridge that knows no cards.
  let card: AutomationCardFace?
  /// Absent for one that has ended, and from a bridge that knows no groups above the message box.
  let standing: StandingLine?

  func control(for action: AutomationControlAction) -> AutomationControl? {
    controls.first { $0.action == action }
  }
}

struct AutomationDrawerProjection: Decodable, Equatable, Sendable {
  static let expectedSchemaVersion = "synth.automations.v1"

  let schemaVersion: String
  let observedAtMs: Int64
  let automations: [AutomationDetailModel]

  enum CodingKeys: String, CodingKey {
    case schemaVersion = "schema_version"
    case observedAtMs = "observed_at_ms"
    case automations
  }

  private struct Header: Decodable {
    let schemaVersion: String
    enum CodingKeys: String, CodingKey { case schemaVersion = "schema_version" }
  }

  var rows: [AutomationDrawerRow] { automations.map(\.row).inOrder(of: \.shown.urgency, newest: { _ in nil }) }

  func detail(for id: String) -> AutomationDetailModel? {
    automations.first { $0.row.id == id }
  }

  /// The same automations while nobody can say whether they still run: `word` stands in for each running state.
  func lastReported(_ word: String) -> AutomationDrawerProjection {
    AutomationDrawerProjection(
      schemaVersion: schemaVersion, observedAtMs: observedAtMs,
      automations: automations.map { item in
        AutomationDetailModel(
          row: AutomationDrawerRow(
            id: item.row.id, label: item.row.label, title: item.row.title, kind: item.row.kind,
            state: item.row.state == .running ? .paused : item.row.state,
            badge: item.row.state == .running ? word : item.row.badge, alert: item.row.alert),
          facts: item.facts,
          steps: item.steps.map { step in
            guard step.state == .running else { return step }
            return AutomationStep(name: step.name, state: .waiting, badge: word, command: step.command, detail: step.detail)
          },
          machine: item.machine, history: item.history, controls: item.controls,
          card: item.card?.lastReported(word, running: item.row.state == .running), standing: item.standing)
      })
  }

  static func decode(from data: Data) throws -> AutomationDrawerProjection {
    do {
      let found = try JSONDecoder().decode(Header.self, from: data).schemaVersion
      guard found == expectedSchemaVersion else { throw AutomationProjectionError.unsupportedSchema(found) }
      return try JSONDecoder().decode(AutomationDrawerProjection.self, from: data)
    } catch let error as DecodingError {
      throw AutomationProjectionError.invalidPayload(String(describing: error))
    }
  }
}

extension AutomationDrawerRow {
  /// Over and nothing went wrong, so it can stand folded. What failed stays in sight.
  var ended: Bool { state == .done || state == .cancelled }

  /// The state in the colors and marks every list shares, in the bridge's own word.
  var shown: AgentState {
    switch state {
    case .running: .working(badge)
    case .waiting: .idle(badge)
    case .stale: .stopped(.stalled)
    case .paused, .cancelled: .off(badge)
    case .done: .done(badge)
    case .failed: .failed(badge)
    }
  }
}

extension AutomationStep {
  var shown: AgentState {
    switch state {
    case .running: .working(badge)
    case .waiting: .idle(badge)
    case .done: .done(badge)
    case .failed, .unknown: .failed(badge)
    case .blocked: .stopped(.blocked)
    case .cancelled: .off(badge)
    }
  }
}

@MainActor
private final class AutomationCanvas: NSView {
  override var isFlipped: Bool { true }
  override var acceptsFirstResponder: Bool { true }
}

/// The automations in the drawer, in the rows and the order of the agents.
@MainActor
final class AutomationDrawerView: NSView {
  override var isFlipped: Bool { true }
  private let scroll = NSScrollView()
  private let canvas = AutomationCanvas()
  private var projection: AutomationDrawerProjection?
  private var builtWidth: CGFloat = 0
  private(set) var rowOrder = [String]()
  private(set) var rowBounds = [NSRect]()
  var selectedID: String? {
    didSet {
      if oldValue != selectedID { builtWidth = 0; rebuildIfNeeded() }
    }
  }
  var highlightedID: String? {
    didSet {
      if oldValue != highlightedID { builtWidth = 0; rebuildIfNeeded() }
    }
  }
  var onSelect: ((String) -> Void)?
  /// The ended ones are shown too. The window then gives the list another height.
  private(set) var showsEnded = false
  var onFold: (() -> Void)?
  private(set) var foldRow: WorkspaceRow?

  /// The rows in sight, and how many are folded away.
  private var listed: (rows: [AutomationDrawerRow], ended: Int) {
    let all = projection?.rows ?? []
    let ended = all.filter(\.ended)
    // One row is no longer than the line that would stand for it.
    guard ended.count > 1 else { return (all, 0) }
    return (all.filter { !$0.ended } + (showsEnded ? ended : []), ended.count)
  }

  func fold(_ hidden: Bool) {
    showsEnded = !hidden
    builtWidth = 0
    rebuildIfNeeded()
    onFold?()
  }

  var focusTarget: NSView { canvas }

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    scroll.drawsBackground = false
    scroll.borderType = .noBorder
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.automaticallyAdjustsContentInsets = false
    scroll.documentView = canvas
    scroll.setAccessibilityLabel("Automations")
    addSubview(scroll)
  }

  required init?(coder: NSCoder) { nil }

  func update(projection: AutomationDrawerProjection?) {
    self.projection = projection
    builtWidth = 0
    rebuildIfNeeded()
  }

  func preferredHeight(maxHeight: CGFloat) -> CGFloat {
    let (rows, ended) = listed
    let count = rows.count + (ended > 0 ? 1 : 0)
    guard count > 0 else { return 0 }
    return min(CGFloat(count) * 32 + 4, maxHeight)
  }

  func scrollToRow(id: String) {
    if let index = rowOrder.firstIndex(of: id), rowBounds.indices.contains(index) {
      canvas.scrollToVisible(rowBounds[index])
    }
  }

  override func layout() {
    super.layout()
    scroll.frame = bounds
    rebuildIfNeeded()
  }

  private func rebuildIfNeeded() {
    let width = max(120, bounds.width)
    guard builtWidth != width else { return }
    builtWidth = width
    let priorY = scroll.contentView.bounds.origin.y
    canvas.subviews.forEach { $0.removeFromSuperview() }
    rowOrder.removeAll()
    rowBounds.removeAll()
    let (rows, ended) = listed
    foldRow = nil
    var y: CGFloat = 0
    /// The line that folds the ended ones stands above them.
    func addFold() {
      let words = "\(ended) ended"
      let view = WorkspaceRow(words, icon: "", selected: false, detail: words) { [weak self] in
        guard let self else { return }
        fold(showsEnded)
      }
      view.styleActivity()
      view.setAccessibilityExpanded(showsEnded)
      let mark = NSImageView(frame: NSRect(x: width - 26, y: 8, width: 16, height: 16))
      mark.image = NSImage(systemSymbolName: showsEnded ? "chevron.down" : "chevron.right", accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
      mark.contentTintColor = WorkspaceType.muted
      mark.setAccessibilityElement(false)
      view.addSubview(mark)
      view.frame = NSRect(x: 0, y: y, width: width, height: 32)
      canvas.addSubview(view)
      foldRow = view
      y += 32
    }
    for row in rows {
      if ended > 0, row.ended, foldRow == nil { addFold() }
      let id = row.id
      rowOrder.append(id)
      let view = WorkspaceRow(row.title, icon: "", selected: id == selectedID || id == highlightedID,
                              detail: [row.title, row.badge, row.kind].joined(separator: " · ")) { [weak self] in
        self?.onSelect?(id)
      }
      view.frame = NSRect(x: 0, y: y, width: width, height: 32)
      view.setAccessibilityLabel("\(row.title) · \(row.badge)")
      let column = min(StateBadge.column, width * 0.4)
      let state = StateBadge(row.shown, word: row.badge)
      state.frame = NSRect(x: width - column, y: 0, width: column, height: 32)
      state.standAtEnd(on: view.baseline)
      view.addSubview(state)
      view.setAgentCaption(summary: row.kind, available: state.frame.minX - 12)
      canvas.addSubview(view)
      rowBounds.append(view.frame)
      y += 32
    }
    if ended > 0, foldRow == nil { addFold() }
    canvas.frame = NSRect(x: 0, y: 0, width: width, height: max(y, 1))
    canvas.needsDisplay = true
    scroll.contentView.scroll(to: NSPoint(x: 0, y: min(priorY, max(0, y - scroll.contentSize.height))))
    scroll.reflectScrolledClipView(scroll.contentView)
  }
}

@MainActor
private final class DetailCanvas: NSView {
  override var isFlipped: Bool { true }
}

/// Right-rail detail of one automation: its facts, steps or states, history and allowed controls.
@MainActor
final class AutomationDetailView: NSView {
  override var isFlipped: Bool { true }
  private let scroll = NSScrollView()
  private let content = DetailCanvas()
  private(set) var detail: AutomationDetailModel?
  private(set) var lastRefusal: String?
  private var builtWidth: CGFloat = 0
  private var controlButtons = [AutomationControlAction: Button]()
  var onControl: ((String, AutomationControlAction) -> Void)?

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    scroll.drawsBackground = false
    scroll.borderType = .noBorder
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.automaticallyAdjustsContentInsets = false
    scroll.documentView = content
    scroll.setAccessibilityLabel("Automation detail")
    addSubview(scroll)
  }

  required init?(coder: NSCoder) { nil }

  func display(_ model: AutomationDetailModel?) {
    if detail?.row.id != model?.row.id { lastRefusal = nil }
    detail = model
    builtWidth = 0
    rebuildIfNeeded()
  }

  func showRefusal(_ message: String) {
    lastRefusal = message
    builtWidth = 0
    rebuildIfNeeded()
  }

  @discardableResult
  func triggerControl(_ action: AutomationControlAction) -> Bool {
    guard let detail, let control = detail.control(for: action) else { return false }
    guard control.allowed else {
      showRefusal(control.refusal ?? control.label)
      return false
    }
    lastRefusal = nil
    onControl?(detail.row.id, action)
    return true
  }

  func controlButton(for action: AutomationControlAction) -> NSButton? {
    controlButtons[action]
  }

  override func layout() {
    super.layout()
    scroll.frame = bounds
    rebuildIfNeeded()
  }

  private func rebuildIfNeeded() {
    let width = max(180, bounds.width)
    guard builtWidth != width else { return }
    builtWidth = width
    content.subviews.forEach { $0.removeFromSuperview() }
    controlButtons.removeAll()
    guard let detail else {
      content.frame = NSRect(x: 0, y: 0, width: width, height: 1)
      return
    }
    let inset: CGFloat = 18
    let span = width - inset * 2
    var y: CGFloat = 8

    func addLine(_ text: String, secondary: Bool = false, color: NSColor? = nil, size: CGFloat = 12,
                 weight: NSFont.Weight = WorkspaceType.readingWeight, trailing: String = "", state: AgentState? = nil) {
      let field = NSTextField(wrappingLabelWithString: text)
      field.usesSingleLineMode = false
      field.cell?.wraps = true
      field.cell?.isScrollable = false
      field.maximumNumberOfLines = 0
      field.lineBreakMode = .byWordWrapping
      field.font = .systemFont(ofSize: size, weight: weight)
      field.textColor = color ?? (secondary ? WorkspaceType.muted : WorkspaceType.body)
      field.toolTip = text
      let rightWidth: CGFloat = state != nil ? StateBadge.column : trailing.isEmpty ? 0 : 88
      let textWidth = max(40, span - rightWidth)
      let measured = ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: textWidth, height: 1000)).height ?? 17)
      let h = max(17, measured + 2)
      field.frame = NSRect(x: inset, y: y, width: textWidth, height: h)
      content.addSubview(field)
      if let state {
        let badge = StateBadge(state, word: trailing)
        badge.frame = NSRect(x: width - inset - rightWidth, y: y, width: rightWidth, height: 20)
        badge.stand(on: ceil(field.firstBaselineOffsetFromTop))
        content.addSubview(badge)
      } else if !trailing.isEmpty {
        let badge = label(trailing, secondary: true)
        badge.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
        badge.alignment = .right
        badge.textColor = color ?? WorkspaceType.muted
        badge.frame = NSRect(x: width - inset - rightWidth, y: y, width: rightWidth, height: 17)
        content.addSubview(badge)
      }
      y += h + 4
    }

    func addSection(_ title: String, trailing: String = "") {
      y += 7
      addLine(title, size: 13, weight: .semibold, trailing: trailing)
    }

    func addGraph() {
      guard let nodes = detail.card?.graph, !nodes.isEmpty else { return }
      let graph = AutomationGraphView(nodes, width: span)
      graph.setFrameOrigin(NSPoint(x: inset, y: y + 2))
      content.addSubview(graph)
      y = graph.frame.maxY + 8
    }

    /// What it is, then what it says, in the columns of every other detail.
    func addFact(_ name: String, _ value: String) {
      let key = label(name, secondary: true)
      key.font = .systemFont(ofSize: 12)
      key.frame = NSRect(x: inset, y: y, width: FactGrid.names, height: 17)
      content.addSubview(key)
      let text = NSTextField(wrappingLabelWithString: value)
      text.font = .systemFont(ofSize: 12)
      text.textColor = WorkspaceType.body
      text.isSelectable = true
      let room = max(40, span - FactGrid.names - 8)
      let height = ceil(text.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: room, height: 1000)).height ?? 17)
      text.frame = NSRect(x: inset + FactGrid.names + 8, y: y, width: room, height: height)
      content.addSubview(text)
      y += max(17, height) + 5
    }

    addLine(
      detail.row.kind,
      size: 13,
      weight: .semibold,
      trailing: detail.row.badge,
      state: detail.row.shown)

    let allowed = detail.controls.filter(\.allowed)
    if !allowed.isEmpty {
      y += 4
      var cx = inset
      var rowY = y
      for control in allowed {
        let action = control.action
        let btn = Button(control.label) { [weak self] in
          _ = self?.triggerControl(action)
        }
        btn.bezelStyle = .rounded
        btn.controlSize = .small
        btn.font = .systemFont(ofSize: 11, weight: .medium)
        btn.setAccessibilityLabel("\(control.label) · \(detail.row.label)")
        btn.toolTip = control.label
        let bw = max(56, ceil(btn.intrinsicContentSize.width) + 12)
        if cx > inset && cx + bw > width - inset {
          cx = inset
          rowY += 28
        }
        btn.frame = NSRect(x: cx, y: rowY, width: bw, height: 24)
        content.addSubview(btn)
        controlButtons[action] = btn
        cx += bw + 6
      }
      y = rowY + 36
    }

    if let lastRefusal {
      addLine(lastRefusal, color: StateTone.err.color)
    }

    // The state stands above, so a fact that repeats its word says nothing.
    for fact in detail.facts where fact.value != detail.row.badge { addFact(fact.label, fact.value) }

    if !detail.steps.isEmpty {
      addSection("Steps")
      addGraph()
      for (index, step) in detail.steps.enumerated() {
        if index > 0 { y += 6 }
        addLine(step.name, trailing: step.badge, state: step.shown)
        for line in [step.detail, step.command] where !line.isEmpty {
          addLine(line, secondary: true)
        }
      }
    }

    if let machine = detail.machine {
      addSection("States", trailing: "\(machine.used) moves")
      addGraph()
      if machine.limitReached {
        addLine("Limit reached", color: StateTone.err.color, weight: .medium)
      }
      for state in machine.states {
        addLine(
          state.name + (state.current ? " · Current" : "") + (state.terminal ? " · End" : ""),
          secondary: !state.current, weight: state.current ? .medium : WorkspaceType.readingWeight)
      }
      for transition in machine.transitions {
        addLine(transition, secondary: true)
      }
    }

    if !detail.history.isEmpty {
      addSection("History")
      for entry in detail.history {
        addLine([entry.when, entry.text, entry.outcome].filter { !$0.isEmpty }.joined(separator: " · "))
      }
    }

    content.frame = NSRect(x: 0, y: 0, width: width, height: y + 16)
    scroll.reflectScrolledClipView(scroll.contentView)
  }
}
