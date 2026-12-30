// The same journal revision in a conversation and its header. Status comes from Core.
// The six symbols are static. A checklist never indicates that a process is still alive.
import AppKit

struct RunPlan: Equatable, Sendable {
  enum State: String, Sendable {
    case pending, current = "in_progress", done, failed, blocked

    var word: String {
      switch self {
      case .pending: "Pending"
      case .current: "Current"
      case .done: "Done"
      case .failed: "Failed"
      case .blocked: "Blocked"
      }
    }

    func label(earlier: Bool) -> String {
      earlier && self == .current ? "Active" : word
    }

    var symbol: String {
      switch self {
      case .pending: "circle"
      case .current: "circle.inset.filled"
      case .done: "checkmark.circle.fill"
      case .failed: "xmark.circle.fill"
      case .blocked: "pause.circle.fill"
      }
    }

    var tone: StateTone {
      switch self {
      case .pending: .muted
      case .current: .accent
      case .done: .ok
      case .failed: .err
      case .blocked: .warn
      }
    }
  }

  struct Step: Equatable, Sendable {
    let title: String
    let state: State
    init?(_ row: Object) {
      guard let text = row["title"] as? String, !text.isEmpty,
            let status = State(rawValue: row["status"] as? String ?? "") else { return nil }
      title = text
      state = status
    }
  }

  let revision: Int
  let goal: String
  let pinned: Bool
  let steps: [Step]
  let legacy: Bool

  init?(_ raw: Any?) {
    guard let row = raw as? Object, let objective = row["goal"] as? String, !objective.isEmpty,
          let version = row["revision"] as? Int, version > 0,
          let pinned = row["pinned"] as? Bool, let list = row["steps"] as? [Object] else { return nil }
    let steps = list.compactMap(Step.init)
    guard steps.count == list.count else { return nil }
    self.revision = version
    self.goal = objective
    self.pinned = pinned
    self.steps = steps
    legacy = row["legacy"] as? Bool == true
  }

  var completed: Int { steps.filter { $0.state == .done }.count }
  var count: String { "\(completed)/\(steps.count)" }
  var settled: Bool { !steps.isEmpty && completed == steps.count }
  var focus: Step? {
    for state in [State.failed, .blocked, .current, .pending] {
      if let step = steps.first(where: { $0.state == state }) { return step }
    }
    return nil
  }

  var heading: String { steps.isEmpty ? "Goal" : "Plan" }
  var tone: StateTone { focus?.state.tone ?? (settled ? .ok : .accent) }
  var symbol: String {
    if steps.isEmpty { return "flag" }
    if let focus, focus.state == .blocked || focus.state == .failed { return focus.state.symbol }
    return settled ? "checkmark.circle" : "checklist"
  }

  var summary: String { summary(earlier: false) }

  func summary(earlier: Bool) -> String {
    var parts = [pinned ? "Pinned goal" : "Plan", goal]
    if earlier { parts.insert("Earlier", at: 0) }
    if !steps.isEmpty { parts.append("\(completed) of \(steps.count) done") }
    if let focus { parts.append("\(focus.state.label(earlier: earlier)) · \(focus.title)") }
    return parts.joined(separator: " · ")
  }
}

/// A compact count with one segment per step. The text and the list remain meaningful in monochrome.
@MainActor
private final class PlanMeter: NSView {
  let plan: RunPlan
  override var isFlipped: Bool { true }

  init(_ plan: RunPlan) {
    self.plan = plan
    super.init(frame: .zero)
    setAccessibilityElement(false)
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    guard !plan.steps.isEmpty else { return }
    let gap: CGFloat = 3
    let width = (bounds.width + gap) / CGFloat(plan.steps.count) - gap
    guard width > 0 else { return }
    for (i, step) in plan.steps.enumerated() {
      let x = CGFloat(i) * (width + gap)
      let segment = NSRect(x: x, y: 0, width: width, height: bounds.height)
      let shape = NSBezierPath(roundedRect: segment, xRadius: 2, yRadius: 2)
      let color = step.state == .pending ? WorkspaceType.edge.withAlphaComponent(0.32) : step.state.tone.color
      color.setFill()
      if step.state == .current {
        color.withAlphaComponent(0.18).setFill()
        shape.fill()
        color.setStroke()
        let inside = NSBezierPath(roundedRect: segment.insetBy(dx: 0.5, dy: 0.5), xRadius: 1.5, yRadius: 1.5)
        inside.lineWidth = 1
        inside.stroke()
      } else {
        shape.fill()
      }
    }
  }
}

/// A disclosure in the talk. A second, always-open copy can be viewed from the header
/// without moving the reading position. Neither copy can edit a step or approve an action.
@MainActor
final class RunPlanCard: NSView {
  private let plan: RunPlan
  private let expanded: Bool
  private let embedded: Bool
  private var separator: CGFloat?
  private(set) var disclosure: Button?
  override var isFlipped: Bool { true }

  init(_ plan: RunPlan, width: CGFloat, expanded: Bool, earlier: Bool = false, followsGoal: Bool = false,
       toggle: (() -> Void)? = nil) {
    self.plan = plan
    self.expanded = expanded
    embedded = toggle != nil
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: 0))
    let identifier = "transcript.plan.\(plan.revision)"
    setAccessibilityElement(false)
    setAccessibilityIdentifier(identifier)
    let edge: CGFloat = embedded ? 13 : 4
    let content = max(1, width - edge * 2)
    let symbol = glyph(plan.symbol, tone: plan.tone)
    symbol.frame = NSRect(x: edge, y: 12, width: 17, height: 17)
    let title = earlier ? "Earlier" : "Plan"
    let count = plan.steps.isEmpty ? (earlier ? "Earlier goal" : "Goal") : "\(title)  \(plan.count)"
    let heading = line(count, font: .monospacedDigitSystemFont(ofSize: 12, weight: .semibold), color: plan.tone.color)
    // Reserve the full gap before the meter. AppKit can ellipsize the digits
    // at the intrinsic width after a label acquires the window's font metrics.
    let fitted = ceil(heading.intrinsicContentSize.width) + 10
    heading.frame = NSRect(x: edge + 23, y: 12, width: min(fitted, max(0, content - 45)), height: 18)
    let end = toggle == nil ? width - edge : width - edge - 21
    let meter = PlanMeter(plan)
    let meterX = heading.frame.minX + ceil(heading.intrinsicContentSize.width) + 12
    let compact = embedded && !expanded && plan.settled
    let meterWidth = min(compact ? 84 : 132, end - meterX)
    if meterWidth >= CGFloat(plan.steps.count) * 6, !plan.steps.isEmpty {
      meter.frame = NSRect(x: meterX, y: 18, width: meterWidth, height: 4)
      addSubview(meter)
    }
    if let toggle {
      let caret = glyph(expanded ? "chevron.down" : "chevron.right", tone: .muted)
      caret.frame = NSRect(x: width - edge - 14, y: 13, width: 14, height: 14)
      let button = Button("", toggle)
      button.isBordered = false
      button.title = ""
      button.frame = NSRect(x: 0, y: 0, width: width, height: 38)
      button.setAccessibilityIdentifier(identifier + ".disclosure")
      let summary = plan.summary(earlier: earlier)
      button.setAccessibilityLabel("\(expanded ? "Collapse" : "Expand") · \(summary)")
      button.setAccessibilityExpanded(expanded)
      button.toolTip = summary
      addSubview(button)
      disclosure = button
      heading.setAccessibilityElement(false)
    }
    var y: CGFloat = 35
    if compact {
      // Keep the completed checklist in its turn without echoing a pinned goal in a second row.
      let x = meter.superview == nil ? meterX : meter.frame.maxX + 12
      if end - x >= 84, let step = plan.steps.last {
        let last = line(step.title, font: .systemFont(ofSize: 12), color: WorkspaceType.muted)
        last.frame = NSRect(x: x, y: 12, width: end - x, height: 18)
        last.isHidden = ceil(last.intrinsicContentSize.width) + 8 > last.frame.width
        last.setAccessibilityLabel("Last step · " + step.title)
        last.toolTip = step.title
      }
      y = 30
    } else if expanded && followsGoal && !plan.steps.isEmpty {
      y = 30  // The pinned question is already directly above these steps.
    } else if expanded || plan.focus == nil {
      y = words(plan.goal, x: edge, y: y, width: content, bold: true, lines: expanded ? 0 : 2)
    } else if let step = plan.focus {
      let prefix = !earlier && step.state == .pending ? "Next" : step.state.label(earlier: earlier)
      y = words("\(prefix) · \(step.title)", x: edge, y: y, width: content, bold: false, lines: 2)
    }
    if expanded && !plan.steps.isEmpty {
      y += 10
      separator = y
      y += 10
      for (i, step) in plan.steps.enumerated() {
        let icon = glyph(step.state.symbol, tone: step.state.tone)
        icon.frame = NSRect(x: edge, y: y + 1, width: 16, height: 16)
        let emphasis = step.state != .done && step.state != .pending
        let gap: CGFloat = emphasis && content >= 200 ? 64 : 0
        let status = step.state.label(earlier: earlier)
        let prefix = emphasis && gap == 0 ? status + " · " : ""
        let bottom = words(prefix + step.title, x: edge + 24, y: y, width: max(1, content - 24 - gap),
                           bold: emphasis, muted: step.state == .done,
                           spoken: "Step \(i + 1) · \(status) · \(step.title)")
        if gap > 0 {
          let label = TranscriptTag(status, tone: step.state.tone)
          let size = min(gap, label.intrinsicContentSize.width)
          label.frame = NSRect(x: width - edge - size, y: y, width: size, height: TranscriptTag.height)
          addSubview(label)
        }
        y = max(y + 18, bottom) + 7
      }
      y -= 7
    }
    frame.size.height = ceil(y) + 12
    if !expanded, let disclosure {
      disclosure.frame = bounds
      addSubview(disclosure, positioned: .above, relativeTo: nil)
    }
  }

  required init?(coder: NSCoder) { nil }

  private func glyph(_ symbol: String, tone: StateTone) -> NSImageView {
    let view = NSImageView()
    view.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 13, weight: .medium))
    view.contentTintColor = tone.color
    view.setAccessibilityElement(false)
    addSubview(view)
    return view
  }

  private func line(_ string: String, font: NSFont, color: NSColor) -> NSTextField {
    let label = NSTextField(labelWithString: string)
    label.font = font
    label.textColor = color
    label.lineBreakMode = .byTruncatingTail
    addSubview(label)
    return label
  }

  private func words(_ string: String, x: CGFloat, y: CGFloat, width: CGFloat, bold: Bool, muted: Bool = false,
                     lines: Int = 0, spoken: String? = nil) -> CGFloat {
    let field = NSTextField(wrappingLabelWithString: string)
    field.font = .systemFont(ofSize: 13, weight: bold ? .medium : .regular)
    field.textColor = muted ? WorkspaceType.muted : WorkspaceType.body
    field.maximumNumberOfLines = lines
    field.lineBreakMode = .byWordWrapping
    field.cell?.truncatesLastVisibleLine = lines > 0
    field.isSelectable = expanded
    field.preferredMaxLayoutWidth = width
    field.setAccessibilityLabel(spoken ?? string)
    let fit = field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 10_000)) ?? .zero
    let height = max(18, ceil(fit.height) + 1)
    field.frame = NSRect(x: x, y: y, width: width, height: lines > 0 ? min(height, CGFloat(lines) * 18) : height)
    field.toolTip = lines == 0 ? nil : string
    addSubview(field)
    return field.frame.maxY
  }

  override func draw(_ dirtyRect: NSRect) {
    guard embedded else { return }
    let path = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 12, yRadius: 12)
    WorkspaceType.sideList.setFill()
    path.fill()
    NSColor.labelColor.withAlphaComponent(0.14).setStroke()
    path.lineWidth = 1
    path.stroke()
    if let separator {
      NSColor.separatorColor.setStroke()
      NSBezierPath.strokeLine(from: NSPoint(x: 15, y: separator + 0.5),
                              to: NSPoint(x: bounds.width - 15, y: separator + 0.5))
    }
  }
}

/// The latest checklist stays one press away even after its turn scrolls out of view.
/// The editor is independent of the message field. A refresh never replaces an edit.
@MainActor
final class RunPlanMenu: NSObject, NSTextFieldDelegate {
  private let panel = NSPopover()
  private let view = NSViewController()
  private let list = NSScrollView()
  private let goal = NSTextField()
  private let heading = NSTextField(labelWithString: "Research goal")
  private let count = NSTextField(labelWithString: "")
  private var editRevision: Int?
  private weak var anchor: NSView?
  private(set) var plan: RunPlan?
  private(set) var revision: Int?
  private var applying = false
  var start: () -> Void = {}
  var change: (String, Int) async throws -> Void = { _, _ in throw Refusal("thread_unavailable") }
  var investigate: (String, Int, ResearchSampleChoice?) async throws -> Void = { _, _, _ in
    throw Refusal("thread_unavailable")
  }
  var latestSample: ResearchSampleChoice?
  private var offeredSample: ResearchSampleChoice?
  private let matchIDs = NSButton(checkboxWithTitle: "", target: nil, action: nil)
  private let sampleTitle = NSTextField(labelWithString: "")
  var running = false {
    didSet { if running != oldValue { updateActions() } }
  }
  lazy var button: Button = {
    let control = Button("Goal") { [weak self] in self?.toggle() }
    control.setAccessibilityIdentifier("header.plan")
    control.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
    control.isBordered = false
    control.imagePosition = .imageLeading
    control.imageHugsTitle = true
    self.configureEmpty(control)
    control.isHidden = true
    return control
  }()

  private var welcomeBox: NSRect?
  private var usingDraft = false
  var composerText: () -> String = { "" }
  var acceptedDraft: (String) -> Void = { _ in }
  var reportError: (String) -> Void = { _ in }
  private var promptedDraft: String?

  /// A single Goal control. On an empty page it sits beside the draft, then goes to the header.
  func placeStart(under box: NSRect?) {
    welcomeBox = box
    guard let box, plan == nil else {
      if plan == nil && button.title != "Goal" { configureEmpty(button) }
      usingDraft = false
      return
    }
    let width: CGFloat = 154
    let start = floor(box.midX - width / 2)
    button.frame = NSRect(x: start, y: box.maxY + 9, width: 154, height: 30)
    button.isHidden = false
    refreshStart()
  }

  func refreshStart() {
    guard welcomeBox != nil, plan == nil else { return }
    let draft = composerText()
    usingDraft = Self.canUse(draft)
    let title = usingDraft ? " Use draft as goal" : " Set a goal"
    guard button.title != title else { return }
    button.title = title
    button.setAccessibilityLabel(usingDraft ? "Use draft as goal" : "Set goal")
    button.toolTip = (usingDraft ? "Use draft as goal" : "Set goal") + "  ⌥⌘G"
  }

  private lazy var edit = Button("Edit goal") { [weak self] in self?.begin() }
  private lazy var clear = Button("Clear goal") { [weak self] in self?.apply("") }
  private lazy var save = Button("Save") { [weak self] in
    guard let self else { return }
    let value = self.goal.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    if !value.isEmpty { self.apply(value) }
  }
  private lazy var research = Button("Run research") { [weak self] in
    guard let self, !running else { return }
    let text = editRevision == nil ? (plan?.goal ?? "") : goal.stringValue
    let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !value.isEmpty else { goal.selectText(nil); return }
    apply(value, run: true)
  }
  private lazy var cancel = Button("Cancel") { [weak self] in
    guard let self else { return }
    editRevision = nil
    offer(latestSample)
    if plan == nil { panel.close() } else { refresh() }
  }
  private let error = NSTextField(labelWithString: "")

  override init() {
    super.init()
    view.view = NSView(frame: NSRect(x: 0, y: 0, width: 436, height: 160))
    panel.behavior = .transient
    panel.contentViewController = view
    list.hasVerticalScroller = true
    list.autohidesScrollers = true
    list.drawsBackground = false
    goal.setAccessibilityIdentifier("plan.goal")
    goal.setAccessibilityLabel("Thread goal")
    heading.font = .systemFont(ofSize: 13, weight: .semibold)
    count.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
    count.alignment = .right
    count.setAccessibilityIdentifier("plan.length")
    view.view.addSubview(heading)
    view.view.addSubview(count)
    goal.delegate = self
    goal.font = .systemFont(ofSize: 14)
    goal.placeholderString = "Question or objective"
    goal.cell?.wraps = true
    goal.cell?.isScrollable = false
    goal.lineBreakMode = .byWordWrapping
    goal.maximumNumberOfLines = 0
    research.isMain = true
    matchIDs.setAccessibilityIdentifier("plan.matchIDs")
    matchIDs.font = .systemFont(ofSize: 12, weight: .medium)
    sampleTitle.font = .systemFont(ofSize: 12)
    sampleTitle.textColor = .secondaryLabelColor
    sampleTitle.lineBreakMode = .byTruncatingMiddle
    sampleTitle.maximumNumberOfLines = 1
    view.view.addSubview(matchIDs)
    view.view.addSubview(sampleTitle)
    research.keyEquivalent = "\r"
    research.keyEquivalentModifierMask = [.command]
    research.toolTip = "Run research  ⌘↩"
    save.toolTip = "Save goal  ↩"
    cancel.keyEquivalent = "\u{1b}"
    for (key, control) in [("edit", edit), ("clear", clear), ("save", save), ("cancel", cancel), ("research", research)] {
      control.setAccessibilityIdentifier("plan." + key)
      control.font = .systemFont(ofSize: 12)
      view.view.addSubview(control)
    }
    error.textColor = StateTone.err.color
    error.font = .systemFont(ofSize: 11)
    error.lineBreakMode = .byTruncatingTail
    view.view.addSubview(error)
    view.view.addSubview(list)
    view.view.addSubview(goal)
  }

  func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
    guard control === goal, editRevision != nil, !textView.hasMarkedText(),
          command == #selector(NSResponder.insertNewline(_:)) else { return false }
    updateActions()
    let action = NSApp.currentEvent?.modifierFlags.contains(.command) == true ? research : save
    if action.isEnabled { action.performClick(nil) }
    return true
  }

  /// The journal accepts a single line. Fold prose only for the editable preview.
  /// Keep the original draft until the reviewed goal has actually started.
  static func preview(_ draft: String) -> String? {
    guard !draft.isEmpty, draft.utf8.count <= 2048 else { return nil }
    let text = draft.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !text.isEmpty, !text.hasPrefix("/") else { return nil }
    if allowed(text) { return text }
    guard text.rangeOfCharacter(from: .newlines) != nil else { return nil }
    var lines: [String] = []
    for line in text.components(separatedBy: .newlines) {
      let words = line.trimmingCharacters(in: .whitespaces)
      guard !words.hasPrefix("/") else { return nil }
      if !words.isEmpty { lines.append(words) }
    }
    let joined = lines.joined(separator: " ")
    return allowed(joined) ? joined : nil
  }

  static func canUse(_ draft: String) -> Bool { preview(draft) != nil }

  static func allowed(_ text: String) -> Bool {
    guard text.utf8.count <= 2048 else { return false }
    let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
    return !value.isEmpty && value.unicodeScalars.count <= 512 &&
      !value.unicodeScalars.contains { CharacterSet.controlCharacters.contains($0) || CharacterSet.newlines.contains($0) }
  }

  func controlTextDidChange(_ notification: Notification) {
    guard notification.object as? NSTextField === goal else { return }
    if !error.stringValue.isEmpty { error.stringValue = ""; refresh() }
    else { updateActions() }
  }

  private func updateActions() {
    matchIDs.isEnabled = !applying && !running
    let text = editRevision == nil ? (plan?.goal ?? "") : goal.stringValue
    let length = text.trimmingCharacters(in: .whitespacesAndNewlines).unicodeScalars.count
    let valid = Self.allowed(text)
    let invalid = !valid && length > 0
    count.stringValue = invalid && length <= 512 ? "Single line only" : "\(length) / 512"
    count.textColor = invalid ? StateTone.err.color : .secondaryLabelColor
    save.isEnabled = valid && !applying
    research.isEnabled = valid && !running && !applying
  }

  private var generation = 0

  func reset() {
    generation += 1
    latestSample = nil
    offer(nil)
    anchor = nil
    welcomeBox = nil
    promptedDraft = nil
    usingDraft = false
    panel.close()
    editRevision = nil
    goal.stringValue = ""
    plan = nil
    revision = nil
    list.documentView = nil
    button.isHidden = true
    configureEmpty(button)
  }

  private func configureEmpty(_ control: Button) {
    control.title = "Goal"
    control.image = NSImage(systemSymbolName: "flag", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    control.contentTintColor = StateTone.accent.color
    control.toolTip = "Set goal  ⌥⌘G"
    control.setAccessibilityLabel("Set goal")
  }

  /// Freeze the visible choice for this opening. A new result arriving in
  /// the background must never replace an already selected sample.
  private func offer(_ sample: ResearchSampleChoice?) {
    offeredSample = sample
    matchIDs.state = .off
    let name = sample.map { "Match \($0.result.count) IDs" } ?? ""
    let title = sample?.result.title ?? ""
    matchIDs.title = name
    sampleTitle.stringValue = title
    let detail = sample.map { "\(name) · \(title) · comparison \($0.seq)" }
    matchIDs.toolTip = detail
    matchIDs.setAccessibilityLabel(detail)
    sampleTitle.toolTip = detail
  }

  func show(from anchor: NSView) {
    guard prepare(from: anchor) != nil else { return }
    panel.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .maxY)
    if editRevision != nil { goal.selectText(nil) }
  }

  /// Prepare the current editor and its frozen set of choices before presentation.
  func prepare(from anchor: NSView) -> NSView? {
    guard let revision, !applying, !panel.isShown else { return nil }
    self.anchor = anchor
    offer(latestSample)
    editRevision = plan == nil ? revision : nil
    let draft = editRevision == nil ? "" : composerText()
    let preview = Self.preview(draft)
    promptedDraft = preview == nil ? nil : draft
    goal.stringValue = preview ?? ""
    error.stringValue = ""
    refresh()
    return view.view
  }


  private func toggle() {
    guard revision != nil else { return start() }
    if panel.isShown { panel.close() } else { show(from: button) }
  }

  func dismiss() -> Bool {
    guard panel.isShown else { return false }
    panel.close()
    return true
  }

  func update(_ current: RunPlan?, revision version: Int? = nil) {
    let next = current?.revision ?? version
    guard plan != current || revision != next else { return }
    guard let next else { reset(); return }
    plan = current
    revision = next
    guard let current else {
      configureEmpty(button)
      if editRevision == nil { panel.close() }
      return
    }
    button.title = current.steps.isEmpty ? "Goal" : current.heading + " " + current.count
    button.image = NSImage(systemSymbolName: current.symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    button.contentTintColor = current.tone.color
    button.toolTip = current.summary
    button.setAccessibilityLabel("Show plan · " + current.summary)
    if panel.isShown && editRevision == nil { refresh() }
  }

  private func begin() {
    guard let plan else { return }
    promptedDraft = nil
    goal.stringValue = plan.goal
    editRevision = plan.revision
    error.stringValue = ""
    refresh()
    goal.selectText(nil)
  }

  private func apply(_ value: String, run: Bool = false) {
    guard !applying, value.isEmpty ? !run : Self.allowed(value),
      let version = editRevision ?? plan?.revision else { return }
    let sample = run && !matchIDs.isHidden && matchIDs.state == .on ? offeredSample : nil
    if let sample, sample != latestSample {
      error.stringValue = "Selected result changed"
      refresh()
      return
    }
    let session = generation
    let draft = run ? promptedDraft : nil
    applying = true
    if run { research.title = "Starting…" }
    else if value.isEmpty { clear.title = "Clearing…" }
    else { save.title = "Saving…" }
    for control in [save, edit, clear, cancel, research, goal, matchIDs] { control.isEnabled = false }
    Task { [weak self] in
      guard let self else { return }
      defer {
        applying = false
        save.title = "Save"
        research.title = "Run research"
        clear.title = plan?.pinned == true ? "Clear goal" : "Clear plan"
        for control in [save, edit, clear, cancel, goal] { control.isEnabled = true }
        updateActions()
      }
      do {
        guard session == generation else { return }
        if run { try await investigate(value, version, sample) }
        else { try await change(value, version) }
        guard session == generation else { return }
        editRevision = nil
        promptedDraft = nil
        panel.close()
        if let draft, Self.preview(draft) == value, draft.utf8.elementsEqual(composerText().utf8) {
          acceptedDraft(draft)
        }
      } catch {
        guard session == generation else { return }
        guard panel.isShown else { return reportError(error.localizedDescription) }
        self.error.stringValue = error.localizedDescription
        self.error.toolTip = self.error.stringValue
        editRevision = editRevision == nil ? nil : revision
        refresh()
      }
    }
  }

  private func refresh() {
    let editing = editRevision != nil
    let width: CGFloat = 436
    let card = plan.map { RunPlanCard($0, width: width - 40, expanded: true) }
    let height = min(editing ? 208 : 328, card?.frame.height ?? 0)
    list.isHidden = card == nil
    let base: CGFloat = editing ? 182 : 50
    let showSample = offeredSample != nil && (editing || plan?.pinned == true)
    let controls = base + (showSample ? 28 : 0)
    matchIDs.isHidden = !showSample
    sampleTitle.isHidden = !showSample
    if showSample {
      matchIDs.frame = NSRect(x: 15, y: base, width: 140, height: 24)
      sampleTitle.frame = NSRect(x: 158, y: base + 4, width: width - 174, height: 17)
    }
    heading.frame = NSRect(x: 16, y: 152, width: 226, height: 20)
    count.frame = NSRect(x: width - 174, y: 153, width: 158, height: 18)
    heading.isHidden = !editing
    count.isHidden = !editing
    let footer = controls + (error.stringValue.isEmpty ? 0 : 20)
    panel.contentSize = NSSize(width: width, height: height + footer + 6)
    view.view.setFrameSize(panel.contentSize)
    list.frame = NSRect(x: 14, y: footer, width: width - 28, height: height)
    list.documentView = card
    goal.isHidden = !editing
    goal.frame = NSRect(x: 16, y: 52, width: width - 32, height: 90)
    edit.isHidden = editing
    edit.title = plan?.pinned == true ? "Edit goal" : "Set goal"
    edit.setAccessibilityLabel(edit.title)
    clear.isHidden = editing
    clear.title = plan?.pinned == true ? "Clear goal" : "Clear plan"
    clear.setAccessibilityLabel(clear.title)
    save.isHidden = !editing
    cancel.isHidden = !editing
    error.isHidden = error.stringValue.isEmpty
    error.frame = NSRect(x: 16, y: footer - 18, width: width - 32, height: 16)
    edit.frame = NSRect(x: 12, y: 9, width: 108, height: 30)
    clear.frame = NSRect(x: 120, y: 9, width: 108, height: 30)
    cancel.frame = NSRect(x: 12, y: 9, width: 82, height: 30)
    save.frame = NSRect(x: width - 224, y: 9, width: 82, height: 30)
    research.frame = NSRect(x: width - 140, y: 9, width: 128, height: 30)
    research.isHidden = !editing && plan?.pinned != true
    updateActions()
  }
}
