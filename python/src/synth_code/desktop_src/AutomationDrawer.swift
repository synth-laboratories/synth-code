import AppKit

/// Strict decode errors for `synth.temper-projection.v1` payloads.
enum TemperProjectionError: Error, LocalizedError, Equatable {
  case unsupportedSchema(String)
  case invalidPayload(String)
  case missingDetail(String)

  var errorDescription: String? {
    switch self {
    case .unsupportedSchema(let found): return "Unsupported projection schema: \(found)"
    case .invalidPayload(let detail): return "Invalid automation projection: \(detail)"
    case .missingDetail(let id): return "Missing detail view for automation: \(id)"
    }
  }
}

enum AutomationKind: String, Codable, Equatable, Sendable {
  case stateMachine = "state_machine"
  case stream = "stream"
  case cron = "cron"
  case eventTrigger = "event_trigger"
  case dag = "dag"

  var displayLabel: String {
    switch self {
    case .stateMachine: return "State machine"
    case .stream: return "Stream"
    case .cron: return "Schedule"
    case .eventTrigger: return "Trigger"
    case .dag: return "DAG"
    }
  }
}

enum AutomationStatusBadgeKind: String, Codable, Equatable, Sendable {
  case live = "live"
  case watching = "watching"
  case due = "due"
  case paused = "paused"
  case failed = "failed"
  case limitReached = "limit_reached"
}

enum AutomationControlAction: String, Codable, Equatable, Sendable {
  case pause = "pause"
  case resume = "resume"
  case runNow = "run_now"
  case cancel = "cancel"
  case inspect = "inspect"
  case edit = "edit"
  case remove = "remove"

  var buttonLabel: String {
    switch self {
    case .pause: return "Pause"
    case .resume: return "Resume"
    case .runNow: return "Run"
    case .cancel: return "Cancel"
    case .inspect: return "Inspect"
    case .edit: return "Edit"
    case .remove: return "Remove"
    }
  }
}

/// Same words as the terminal's `control_refusal_text`: `Resume refused · check changed`.
private let automationRefusalReasons: [String: String] = [
  "monitor_control_identity_changed": "check changed", "monitor_control_revision_changed": "check changed",
  "monitor_control_identity": "check changed", "monitor_control_in_flight": "change pending",
  "temper_monitor_control_pending": "change pending", "monitor_control_conflict": "change pending",
  "monitor_control_operation_replay": "change pending", "monitor_control_missing": "check missing",
  "monitor_control_binding": "check missing", "monitor_control_panel": "panel changed",
  "monitor_control_panel_pin": "panel changed",
]

/// A refused control as one short row; the wire code never shows.
func automationRefusalText(_ action: AutomationControlAction, code: String?) -> String {
  action.buttonLabel + " refused · " + (code.flatMap { automationRefusalReasons[$0] } ?? "not applied")
}

struct AutomationDrawerRow: Codable, Equatable, Sendable {
  let id: String
  let label: String
  let kind: AutomationKind
  let targetSummary: String
  let statusKind: AutomationStatusBadgeKind
  let statusBadge: String
  let nextWakeMs: Int64?
  let activeAlert: Bool

  var displaySummary: String {
    targetSummary.isEmpty ? label : targetSummary
  }

  enum CodingKeys: String, CodingKey {
    case id, label, kind
    case targetSummary = "target_summary"
    case statusKind = "status_kind"
    case statusBadge = "status_badge"
    case nextWakeMs = "next_wake_ms"
    case activeAlert = "active_alert"
  }
}

struct AutomationControlAvailability: Codable, Equatable, Sendable {
  let action: AutomationControlAction
  let allowed: Bool
  let refusalCode: String?
  let refusalReason: String?

  enum CodingKeys: String, CodingKey {
    case action, allowed
    case refusalCode = "refusal_code"
    case refusalReason = "refusal_reason"
  }
}

struct AutomationStateSpec: Codable, Equatable, Sendable {
  let name: String
  let terminal: Bool
  let description: String
}

struct AutomationTransitionAction: Codable, Equatable, Sendable {
  let kind: String
  let target: String
}

struct AutomationTransitionSpec: Codable, Equatable, Sendable {
  let fromState: String
  let toState: String
  let onEvent: String
  let action: AutomationTransitionAction
  let description: String

  enum CodingKeys: String, CodingKey {
    case fromState = "from_state"
    case toState = "to_state"
    case onEvent = "on_event"
    case action, description
  }
}

struct AutomationStateMachineModel: Codable, Equatable, Sendable {
  let states: [AutomationStateSpec]
  let currentState: String
  let lifecycle: String
  let transitions: [AutomationTransitionSpec]
  let transitionCount: Int
  let transitionLimit: Int?
  let limitReached: Bool

  enum CodingKeys: String, CodingKey {
    case states, lifecycle, transitions
    case currentState = "current_state"
    case transitionCount = "transition_count"
    case transitionLimit = "transition_limit"
    case limitReached = "limit_reached"
  }
}

struct AutomationTriggerModel: Codable, Equatable, Sendable {
  let triggerId: String
  let kind: String
  let summary: String
  let nextWakeMs: Int64?
  let nextWakeLabel: String?
  let cooldownMs: Int
  let enabled: Bool

  enum CodingKeys: String, CodingKey {
    case triggerId = "trigger_id"
    case kind, summary, enabled
    case nextWakeMs = "next_wake_ms"
    case nextWakeLabel = "next_wake_label"
    case cooldownMs = "cooldown_ms"
  }
}

struct AutomationHistoryEntry: Codable, Equatable, Sendable {
  let seq: Int
  let timestampMs: Int64
  let kind: String
  let summary: String
  let disposition: String
  let fromState: String?
  let toState: String?
  let reason: String

  enum CodingKeys: String, CodingKey {
    case seq, kind, summary, disposition, reason
    case timestampMs = "timestamp_ms"
    case fromState = "from_state"
    case toState = "to_state"
  }
}

struct AutomationOutputRef: Codable, Equatable, Sendable {
  let refId: String
  let kind: String
  let label: String
  let summary: String
  let timestampMs: Int64?

  enum CodingKeys: String, CodingKey {
    case refId = "ref_id"
    case kind, label, summary
    case timestampMs = "timestamp_ms"
  }
}

struct AutomationDetailModel: Codable, Equatable, Sendable {
  let row: AutomationDrawerRow
  let revision: Int
  let specDigest: String
  let ownerRole: String
  let grants: [String]
  let stateMachine: AutomationStateMachineModel?
  let streamHealth: String?
  let streamCursor: Int?
  let dagStatus: String?
  let dagNodeStatuses: [String: String]
  let triggers: [AutomationTriggerModel]
  let nextWakeMs: Int64?
  let nextWakeLabel: String?
  let history: [AutomationHistoryEntry]
  let recentOutputs: [AutomationOutputRef]
  let linkedPanels: [String]
  let controls: [AutomationControlAvailability]

  func control(for action: AutomationControlAction) -> AutomationControlAvailability? {
    controls.first { $0.action == action }
  }

  enum CodingKeys: String, CodingKey {
    case row, revision, grants, triggers, history, controls
    case specDigest = "spec_digest"
    case ownerRole = "owner_role"
    case stateMachine = "state_machine"
    case streamHealth = "stream_health"
    case streamCursor = "stream_cursor"
    case dagStatus = "dag_status"
    case dagNodeStatuses = "dag_node_statuses"
    case nextWakeMs = "next_wake_ms"
    case nextWakeLabel = "next_wake_label"
    case recentOutputs = "recent_outputs"
    case linkedPanels = "linked_panels"
  }
}

struct AutomationDrawerProjection: Codable, Equatable, Sendable {
  static let expectedSchemaVersion = "synth.temper-projection.v1"

  let schemaVersion: String
  let observedAtMs: Int64
  let rows: [AutomationDrawerRow]
  let detailsById: [String: AutomationDetailModel]

  enum CodingKeys: String, CodingKey {
    case schemaVersion = "schema_version"
    case observedAtMs = "observed_at_ms"
    case rows
    case detailsById = "details_by_id"
  }

  func detail(for id: String) -> AutomationDetailModel? {
    detailsById[id]
  }

  static func decode(from data: Data) throws -> AutomationDrawerProjection {
    let decoded: AutomationDrawerProjection
    do {
      decoded = try JSONDecoder().decode(AutomationDrawerProjection.self, from: data)
    } catch {
      throw TemperProjectionError.invalidPayload(error.localizedDescription)
    }
    guard decoded.schemaVersion == expectedSchemaVersion else {
      throw TemperProjectionError.unsupportedSchema(decoded.schemaVersion)
    }
    for row in decoded.rows {
      guard decoded.detailsById[row.id] != nil else {
        throw TemperProjectionError.missingDetail(row.id)
      }
    }
    return decoded
  }

  static func decode(from json: String) throws -> AutomationDrawerProjection {
    guard let data = json.data(using: .utf8) else {
      throw TemperProjectionError.invalidPayload("non-UTF8 input")
    }
    return try decode(from: data)
  }
}

@MainActor
private func automationBadgeColor(_ kind: AutomationStatusBadgeKind) -> NSColor {
  switch kind {
  case .live:
    return NSColor(name: nil) { appearance in
      appearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
        ? .systemMint
        : NSColor(srgbRed: 0.06, green: 0.47, blue: 0.39, alpha: 1)
    }
  case .due:
    return .controlAccentColor
  case .failed, .limitReached:
    return .systemRed
  case .watching:
    return WorkspaceType.sidebar
  case .paused:
    return WorkspaceType.muted
  }
}

@MainActor
private final class AutomationBranchCanvas: NSView {
  override var isFlipped: Bool { true }
  override var acceptsFirstResponder: Bool { true }
  var branches = NSBezierPath()

  override func draw(_ dirtyRect: NSRect) {
    NSColor.labelColor.withAlphaComponent(0.17).setStroke()
    branches.stroke()
  }

  func buildBranches(x: CGFloat, centers: [CGFloat]) {
    branches = NSBezierPath()
    guard let first = centers.first, let last = centers.last else { return }
    branches.move(to: NSPoint(x: x, y: max(0, first - 16)))
    branches.line(to: NSPoint(x: x, y: last - 5))
    for y in centers {
      branches.move(to: NSPoint(x: x, y: y - 5))
      branches.curve(
        to: NSPoint(x: x + 5, y: y),
        controlPoint1: NSPoint(x: x, y: y - 1),
        controlPoint2: NSPoint(x: x + 1, y: y))
      branches.line(to: NSPoint(x: x + 14, y: y))
    }
  }
}

@MainActor
private final class AutomationRowButton: NSButton {
  private let run: () -> Void
  private let titleField: NSTextField
  private let badgeField: NSTextField
  private let isRowSelected: Bool
  private var hovering = false
  private var tracking: NSTrackingArea?

  init(row: AutomationDrawerRow, selected: Bool, action: @escaping () -> Void) {
    run = action
    isRowSelected = selected
    titleField = label(row.displaySummary)
    badgeField = label(row.statusBadge, secondary: true)
    super.init(frame: .zero)
    title = ""
    isBordered = false
    setButtonType(.momentaryChange)
    target = self
    self.action = #selector(pressed)
    let accessible = "\(row.displaySummary) · \(row.statusBadge)"
    setAccessibilityLabel(accessible)
    setAccessibilityValue(selected ? "Selected" : "")
    toolTip = accessible
    titleField.font = WorkspaceType.reading(13.5)
    titleField.textColor = selected ? WorkspaceType.body : WorkspaceType.sidebar
    titleField.lineBreakMode = .byTruncatingTail
    badgeField.font = .systemFont(ofSize: 12.5, weight: row.statusKind == .live ? .medium : .regular)
    badgeField.textColor = automationBadgeColor(row.statusKind)
    badgeField.alignment = .right
    badgeField.lineBreakMode = .byTruncatingTail
    addSubview(titleField)
    addSubview(badgeField)
  }

  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    let badgeWidth = min(max(64, ceil(badgeField.intrinsicContentSize.width) + 8), bounds.width * 0.44)
    badgeField.frame = NSRect(x: bounds.width - badgeWidth - 6, y: 7, width: badgeWidth, height: 18)
    titleField.frame = NSRect(
      x: 8, y: 6, width: max(20, badgeField.frame.minX - 16), height: 19)
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(
      rect: .zero, options: [.activeInKeyWindow, .mouseEnteredAndExited, .inVisibleRect],
      owner: self, userInfo: nil)
    addTrackingArea(area)
    tracking = area
  }

  override func mouseEntered(with event: NSEvent) { hovering = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { hovering = false; needsDisplay = true }

  override func draw(_ dirtyRect: NSRect) {
    guard isRowSelected || hovering || isHighlighted else { return }
    NSColor.labelColor.withAlphaComponent(isRowSelected || isHighlighted ? 0.055 : 0.029).setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 8, yRadius: 8).fill()
  }

  @objc private func pressed() { run() }
}

/// Scrollable drawer list rendering `AutomationDrawerProjection.rows` with tree branches & badges.
@MainActor
final class AutomationDrawerView: NSView {
  override var isFlipped: Bool { true }
  private let scroll = NSScrollView()
  private let canvas = AutomationBranchCanvas()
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
    let count = projection?.rows.count ?? 0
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
    let rows = projection?.rows ?? []
    var y: CGFloat = 0
    var centers = [CGFloat]()
    for row in rows {
      let id = row.id
      rowOrder.append(id)
      centers.append(y + 16)
      let button = AutomationRowButton(
        row: row,
        selected: id == selectedID || id == highlightedID
      ) { [weak self] in
        self?.onSelect?(id)
      }
      button.frame = NSRect(x: 37, y: y, width: max(40, width - 46), height: 32)
      canvas.addSubview(button)
      rowBounds.append(NSRect(x: 0, y: y, width: width, height: 32))
      y += 32
    }
    canvas.buildBranches(x: 15, centers: centers)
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

/// Right-rail detail view consuming `AutomationDetailModel` with state machine, triggers,
/// history, outputs/linked panels, and gated controls.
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
    guard let detail else { return false }
    guard let availability = detail.control(for: action) else {
      lastRefusal = "Unavailable"
      builtWidth = 0
      rebuildIfNeeded()
      return false
    }
    guard availability.allowed else {
      lastRefusal = availability.refusalReason
        ?? availability.refusalCode.map { automationRefusalText(action, code: $0) } ?? "Unavailable"
      builtWidth = 0
      rebuildIfNeeded()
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

    func addLine(_ text: String, secondary: Bool = false, color: NSColor? = nil, size: CGFloat = 12.5,
                 weight: NSFont.Weight = WorkspaceType.readingWeight, trailing: String = "") {
      let field = NSTextField(wrappingLabelWithString: text)
      field.usesSingleLineMode = false
      field.cell?.wraps = true
      field.cell?.isScrollable = false
      field.maximumNumberOfLines = 0
      field.lineBreakMode = .byWordWrapping
      field.font = .systemFont(ofSize: size, weight: weight)
      field.textColor = color ?? (secondary ? WorkspaceType.muted : WorkspaceType.body)
      field.toolTip = text
      let rightWidth: CGFloat = trailing.isEmpty ? 0 : 88
      let textWidth = max(40, span - rightWidth)
      let measured = ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: textWidth, height: 1000)).height ?? 17)
      let h = max(17, measured + 2)
      field.frame = NSRect(x: inset, y: y, width: textWidth, height: h)
      content.addSubview(field)
      if !trailing.isEmpty {
        let badge = label(trailing, secondary: true)
        badge.font = .monospacedDigitSystemFont(ofSize: 11.5, weight: .medium)
        badge.alignment = .right
        badge.textColor = color ?? WorkspaceType.muted
        badge.frame = NSRect(x: width - inset - rightWidth, y: y, width: rightWidth, height: 17)
        content.addSubview(badge)
      }
      y += h + 4
    }

    func addSection(_ title: String, trailing: String = "") {
      y += 7
      addLine(title, secondary: true, size: 11.5, weight: .medium, trailing: trailing)
    }

    // Status + metadata strip
    let shortDigest = String(detail.specDigest.prefix(8))
    addLine(
      "\(detail.row.kind.displayLabel) · \(detail.ownerRole) · r\(detail.revision)",
      color: automationBadgeColor(detail.row.statusKind),
      size: 12.5,
      weight: .medium,
      trailing: detail.row.statusBadge)
    if !shortDigest.isEmpty {
      addLine(shortDigest, secondary: true, size: 11.5)
    }

    // Controls bar (Pause, Resume, Run, Cancel, Remove)
    let orderedActions: [AutomationControlAction] = [.pause, .resume, .runNow, .cancel, .remove]
    let visibleControls = orderedActions.compactMap { detail.control(for: $0) }
      .filter { $0.action != (detail.row.statusKind == .paused ? .pause : .resume) }
    if !visibleControls.isEmpty {
      y += 4
      var cx = inset
      var rowY = y
      for avail in visibleControls {
        let action = avail.action
        let btn = Button(action.buttonLabel) { [weak self] in
          _ = self?.triggerControl(action)
        }
        btn.bezelStyle = .rounded
        btn.controlSize = .small
        btn.font = .systemFont(ofSize: 11.5, weight: .medium)
        btn.isEnabled = avail.allowed
        btn.setAccessibilityLabel("\(action.buttonLabel) · \(detail.row.label)")
        if !avail.allowed, let reason = avail.refusalReason ?? avail.refusalCode.map(humanLabel) {
          btn.toolTip = reason
          btn.setAccessibilityHelp(reason)
        } else {
          btn.toolTip = action.buttonLabel
        }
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
      y = rowY + 30
    }

    if let lastRefusal {
      addLine(lastRefusal, color: .systemRed, size: 11.5)
    }

    // State machine
    if let sm = detail.stateMachine {
      let budget = sm.transitionLimit.map { "\(sm.transitionCount)/\($0)" } ?? "\(sm.transitionCount)"
      let limitSuffix = sm.limitReached ? " · Limit reached" : ""
      addSection("State machine", trailing: budget)
      addLine(
        "Current · \(sm.currentState)\(limitSuffix)",
        color: sm.limitReached ? .systemRed : WorkspaceType.body,
        weight: .medium)
      let statesText = sm.states.map { state in
        if state.name == sm.currentState { return "● \(state.name)" }
        return state.terminal ? "\(state.name)*" : state.name
      }.joined(separator: " · ")
      addLine(statesText, secondary: true, size: 12)
      for edge in sm.transitions {
        addLine("\(edge.fromState) → \(edge.toState) (\(edge.onEvent))", secondary: true, size: 11.5)
      }
    }

    // Stream health
    if let health = detail.streamHealth {
      let cursor = detail.streamCursor.map { "cursor \($0)" } ?? "cursor —"
      addSection("Stream", trailing: cursor)
      addLine(health.capitalized, color: health == "live" ? automationBadgeColor(.live) : .systemRed)
    }

    // DAG status
    if let dagStatus = detail.dagStatus {
      addSection("DAG", trailing: dagStatus)
      for nodeId in detail.dagNodeStatuses.keys.sorted() {
        let state = detail.dagNodeStatuses[nodeId] ?? ""
        addLine(nodeId, secondary: true, size: 12, trailing: humanLabel(state))
      }
    }

    // Triggers & next wake
    if !detail.triggers.isEmpty || detail.nextWakeLabel != nil {
      addSection("Triggers", trailing: detail.nextWakeLabel ?? "")
      for trig in detail.triggers {
        let suffix = trig.enabled ? "" : " · Paused"
        addLine(trig.summary + suffix, secondary: !trig.enabled, size: 12)
      }
    }

    // Recent history
    if !detail.history.isEmpty {
      addSection("Recent history")
      for entry in detail.history.prefix(6) {
        addLine("#\(entry.seq) · \(entry.summary)", secondary: false, size: 12, trailing: humanLabel(entry.disposition))
      }
    }

    // Outputs & linked panels
    if !detail.linkedPanels.isEmpty || !detail.recentOutputs.isEmpty {
      addSection("Outputs")
      if !detail.linkedPanels.isEmpty {
        addLine("Panels · " + detail.linkedPanels.joined(separator: ", "), size: 12)
      }
      for output in detail.recentOutputs.prefix(4) {
        addLine("\(output.label) · \(output.summary)", secondary: true, size: 11.5)
      }
    }

    content.frame = NSRect(x: 0, y: 0, width: width, height: y + 16)
    scroll.reflectScrolledClipView(scroll.contentView)
  }
}
