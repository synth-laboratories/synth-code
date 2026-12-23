import AppKit
import SwiftUI

/// The colors a state word may take. Each has one light and one dark value.
enum StateTone: Equatable, Sendable {
  case accent, ok, warn, err, muted

  @MainActor var color: NSColor {
    let (light, dark): (Int, Int)
    switch self {
    case .accent: (light, dark) = (0x006958, 0x72d4b7)
    case .ok: (light, dark) = (0x146750, 0x7fd9b4)
    case .warn: (light, dark) = (0x925611, 0xf0ba78)
    case .err: (light, dark) = (0xac392f, 0xff958a)
    case .muted: (light, dark) = (0x546560, 0x9fb2ac)
    }
    let (day, night) = (Ink.color(light), Ink.color(dark))
    return NSColor(name: nil) { $0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? night : day }
  }

  /// The ground of a button that is on.
  @MainActor static let chosenGround = NSColor(name: nil) {
    Ink.color($0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? 0x24463c : 0xdcebe7)
  }
}

/// AppKit fills a check mark, a button that is on and the button Return presses with the accent chosen for the
/// whole Mac. This button takes the app's.
@MainActor
class AccentButton: NSButton {
  /// The ground of the button that removes something. AppKit writes white on it, so it is as dark in both looks.
  static let removes = Ink.color(0xac392f)
  private var kind = NSButton.ButtonType.momentaryPushIn
  private var isDefault: Bool { keyEquivalent == "\r" && keyEquivalentModifierMask.isEmpty }
  /// The one main action of a view. It has the accent, and Return does not press it by this.
  var isMain = false { didSet { fill() } }

  override func setButtonType(_ type: NSButton.ButtonType) {
    kind = type
    super.setButtonType(type)
    fill()
  }
  override var state: NSControl.StateValue { didSet { fill() } }
  override var keyEquivalent: String { didSet { fill() } }
  override var keyEquivalentModifierMask: NSEvent.ModifierFlags { didSet { fill() } }
  override var hasDestructiveAction: Bool { didSet { fill() } }
  override var isEnabled: Bool { didSet { fill() } }

  private func fill() {
    switch kind {
    case .switch, .radio: bezelColor = StateTone.accent.color
    case .toggle, .onOff, .pushOnPushOff:
      bezelColor = state == .on ? StateTone.chosenGround : nil
    default:
      if isDefault || isMain { bezelColor = !isEnabled ? nil : hasDestructiveAction ? Self.removes : StateTone.accent.color }
    }
  }
}

/// A switch in the app's accent. `NSSwitch` has no color of its own to set.
@MainActor
final class AccentSwitch: NSButton {
  static let size = NSSize(width: 38, height: 22)
  /// A press counts a little above and below the drawn switch: a control is at least 24 points high.
  static let target = NSSize(width: 38, height: 24)

  init() {
    super.init(frame: NSRect(origin: .zero, size: Self.target))
    setButtonType(.switch)
    title = ""
    setAccessibilitySubrole(.switch)
  }

  required init?(coder: NSCoder) { nil }

  override var intrinsicContentSize: NSSize { Self.target }
  var track: NSColor { state == .on ? StateTone.accent.color : .tertiaryLabelColor }
  var knob: NSColor { state == .on ? .textBackgroundColor : .white }
  private var shape: NSBezierPath {
    let place = NSRect(x: 0, y: (bounds.height - Self.size.height) / 2, width: Self.size.width, height: Self.size.height)
    return NSBezierPath(roundedRect: place, xRadius: place.height / 2, yRadius: place.height / 2)
  }

  override func draw(_ dirtyRect: NSRect) {
    let place = shape.bounds, side = place.height - 4
    track.withAlphaComponent(track.alphaComponent * (isEnabled ? 1 : 0.4)).setFill()
    shape.fill()
    if isHighlighted {
      NSColor.black.withAlphaComponent(0.12).setFill()
      shape.fill()
    }
    knob.setFill()
    NSBezierPath(ovalIn: NSRect(
      x: state == .on ? place.maxX - side - 2 : place.minX + 2, y: place.minY + 2, width: side, height: side)).fill()
  }

  override var focusRingMaskBounds: NSRect { shape.bounds }
  override func drawFocusRingMask() { shape.fill() }
}

/// A question of the app. The answer that Return gives has the app's accent.
@MainActor
final class Dialog: NSAlert {
  @discardableResult
  override func addButton(withTitle title: String) -> NSButton {
    let button = super.addButton(withTitle: title)
    if button.keyEquivalent == "\r" { button.bezelColor = StateTone.accent.color }
    return button
  }
}

/// What an agent, a subagent or a swarm member is doing. Each state has one word, one color and one mark,
/// the same in every list and in the terminal.
enum AgentState: Equatable {
  case needsYou, finding
  case working(String), failed(String), done(String), off(String), idle(String)
  case stopped(AgentIncident.Kind)

  /// The order of every list: the owner's turn, then what does nothing more until the owner acts, what is silent,
  /// what did not arrive, what runs, what can start, and what ended.
  enum Urgency: Int, CaseIterable {
    case owner, stopped, stalled, late, running, ready, finished
    /// It wants something from the owner, or went wrong.
    var asks: Bool { rawValue <= Self.late.rawValue }
  }

  /// A state in which nothing runs and nothing went wrong, by the bridge's word.
  init(resting status: String) {
    switch status.lowercased() {
    case "stalled": self = .stopped(.stalled)
    case "off", "disabled", "paused", "offline": self = .off(status)
    // It is over without a result, so it stands with what ended and not with what can start.
    case "stopped", "denied", "superseded", "restarted", "run closed": self = .off(status)
    default: self = .idle(status)
    }
  }

  var word: String {
    switch self {
    case .needsYou: "Needs you"
    case .finding: "New finding"
    case .stopped(let kind): kind.word
    case .failed("Status unavailable"): AgentIncident.Kind.unavailable.word
    case .working(let word), .failed(let word), .done(let word), .off(let word), .idle(let word): word
    }
  }

  var tone: StateTone {
    switch self {
    case .needsYou, .finding, .working: .accent
    case .failed: .err
    case .stopped(let kind): kind.tone
    case .done, .off, .idle: .muted
    }
  }

  var symbol: String {
    switch self {
    case .needsYou: "hand.raised.fill"
    case .finding: "text.bubble"
    case .working: "circle.dotted"
    case .failed: "xmark.circle"
    case .stopped(let kind): kind.symbol
    case .done: "checkmark"
    case .off: "circle.slash"
    case .idle: "circle"
    }
  }

  var urgency: Urgency {
    switch self {
    case .needsYou: .owner
    case .stopped(let kind): kind.urgency
    case .failed: .stopped
    case .working: .running
    case .finding, .idle: .ready
    case .done, .off: .finished
    }
  }
}

/// A state as it stands in a row: its mark, then its word. Only the owner's turn is filled, so it is seen first.
@MainActor
final class StateBadge: NSView {
  /// Every list keeps this much room, so what stands before the state ends in one column.
  static let column: CGFloat = 132
  /// Between the end of a state word and the edge of its list, as much as before the names at the left.
  static let edge: CGFloat = 10
  /// Text on the filled mark: the accent is dark in light mode and light in dark mode.
  static let onFill = NSColor(name: nil) {
    $0.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua ? Ink.color(0x0f1d19) : .white
  }
  private let state: AgentState
  private let mark = NSImageView()
  private let word: NSTextField

  override var isFlipped: Bool { true }

  /// SAID replaces the state's own word where a service words it more exactly, as "Next 09:00" for one that waits.
  init(_ state: AgentState, word said: String? = nil) {
    self.state = state
    word = NSTextField(labelWithString: said ?? state.word)
    super.init(frame: .zero)
    let ink = state == .needsYou ? Self.onFill : state.tone.color
    word.font = .systemFont(ofSize: 12, weight: .medium)
    word.textColor = ink
    word.lineBreakMode = .byTruncatingTail
    mark.image = NSImage(systemSymbolName: state.symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    mark.contentTintColor = ink
    mark.setAccessibilityElement(false)
    addSubview(mark)
    addSubview(word)
  }

  required init?(coder: NSCoder) { nil }

  func stand(on baseline: CGFloat) {
    let width = min(ceil(word.intrinsicContentSize.width) + 4, bounds.width - 26)
    word.stand(on: baseline, x: 22, width: width)
    mark.frame = NSRect(x: 5, y: word.frame.midY - 7, width: 14, height: 14)
    needsDisplay = true
  }

  /// The words of a list end in one line, by the right edge that all its rows share.
  func standAtEnd(on baseline: CGFloat) {
    stand(on: baseline)
    let shift = max(0, bounds.width - Self.edge - word.frame.maxX)
    word.alignment = .right
    word.frame.origin.x += shift
    mark.frame.origin.x += shift
  }

  override func draw(_ dirtyRect: NSRect) {
    guard state == .needsYou else { return }
    state.tone.color.setFill()
    let start = mark.frame.minX - 5
    let capsule = NSRect(x: start, y: word.frame.midY - 10, width: word.frame.maxX + 4 - start, height: 20)
    NSBezierPath(roundedRect: capsule, xRadius: 6, yRadius: 6).fill()
  }
}

/// Work goes on. It turns, or stands still for a person who asked the system for less motion.
@MainActor
final class BusyMark: NSView {
  static let side: CGFloat = 13
  let turning: Bool

  convenience init() { self.init(motion: Ink.motion) }

  init(motion: Bool) {
    turning = motion
    super.init(frame: NSRect(x: 0, y: 0, width: Self.side, height: Self.side))
    setAccessibilityElement(true)
    setAccessibilityRole(.busyIndicator)
    setAccessibilityLabel("Working")
    if motion {
      let wheel = NSProgressIndicator(frame: bounds)
      wheel.style = .spinning
      wheel.controlSize = .small
      wheel.startAnimation(nil)
      addSubview(wheel)
    } else {
      let still = NSImageView(frame: bounds)
      still.image = NSImage(systemSymbolName: AgentState.working("").symbol, accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
      still.contentTintColor = StateTone.accent.color
      addSubview(still)
    }
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }
}

/// How long something has run, from its own start. It says nothing while the start is not known.
@MainActor
final class ElapsedLabel: NSTextField {
  private var ticks: Timer?
  var start: Date? { didSet { if start != oldValue { follow() } } }

  convenience init(since start: Date?) {
    self.init(labelWithString: "")
    font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
    textColor = WorkspaceType.muted
    self.start = start
    follow()
  }

  /// In the units of the research pages.
  static func words(_ seconds: Int) -> String {
    if seconds < 60 { return "\(seconds) s" }
    return seconds < 3600 ? "\(seconds / 60) min \(seconds % 60) s" : "\(seconds / 3600) h \(seconds / 60 % 60) min"
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    follow()
  }

  private func follow() {
    ticks?.invalidate()
    ticks = nil
    show()
    guard start != nil, window != nil else { return }
    let ticks = Timer(timeInterval: 1, repeats: true) { [weak self] _ in MainActor.assumeIsolated { self?.show() } }
    RunLoop.main.add(ticks, forMode: .common)
    self.ticks = ticks
  }

  private func show() {
    isHidden = start == nil
    stringValue = start.map { "· " + Self.words(max(0, Int(Date().timeIntervalSince($0)))) } ?? ""
  }
}

/// The menu bar icon carries the number of decisions that wait, and nothing while none does.
@MainActor
enum MenuBarMark {
  static func show(waiting: Int, on button: NSStatusBarButton?) {
    guard let button else { return }
    let title = waiting == 0 ? "" : " \(min(99, waiting))"
    guard button.title != title else { return }
    button.title = title
    button.imagePosition = waiting == 0 ? .imageOnly : .imageLeading
    button.font = .monospacedDigitSystemFont(ofSize: NSFont.systemFontSize, weight: .medium)
    let words = waiting == 0 ? "Synth Code" : "Synth Code · \(AgentState.needsYou.word) \(waiting)"
    button.toolTip = words
    button.setAccessibilityLabel(words)
  }
}

extension NSTextField {
  /// Places one line of text in a flipped view by its baseline, so words of different sizes line up.
  func stand(on baseline: CGFloat, x: CGFloat, width: CGFloat) {
    setFrameSize(NSSize(width: width, height: ceil(intrinsicContentSize.height)))
    setFrameOrigin(NSPoint(x: x, y: (baseline - firstBaselineOffsetFromTop).rounded()))
  }
}

/// One state in words: what the row shows, and what its tooltip adds.
struct StateFace: Equatable, Sendable {
  let text: String
  let tone: StateTone
  let detail: String?
}

/// Draws a state and keeps its relative time true while it is on screen.
struct StateMark: SwiftUI.View {
  let face: (Date) -> StateFace

  var body: some SwiftUI.View {
    TimelineView(.periodic(from: .now, by: 30)) { context in
      let shown = face(context.date)
      Text(shown.text)
        .font(.system(size: 11, weight: .medium))
        .foregroundStyle(Color(nsColor: shown.tone.color))
        .lineLimit(1)
        .frame(maxWidth: .infinity, alignment: .leading)
        .help(shown.detail ?? shown.text)
        .accessibilityLabel(shown.text)
        .accessibilityHint(shown.detail ?? "")
    }
  }
}

/// A moment as an owner reads it: how long ago on the face, the exact time in the tooltip.
enum Moment {
  static func ago(_ date: Date, now: Date) -> String {
    let seconds = now.timeIntervalSince(date)
    // A clock that runs behind the writer's shows the exact time instead of a negative age.
    if seconds < -60 { return exact(date) }
    switch seconds {
    case ..<60: return "just now"
    case ..<3600: return "\(Int(seconds / 60)) min ago"
    case ..<86_400: return "\(Int(seconds / 3600)) h ago"
    default: return "\(Int(seconds / 86_400)) d ago"
    }
  }

  static func exact(_ date: Date) -> String {
    date.formatted(date: .abbreviated, time: .standard)
  }

  /// A recorded time that has a fraction. `.iso8601.time(includingFractionalSeconds:)` reads the time of day alone and
  /// so refuses every full time; only macOS 26 lets the plain `.iso8601` read a fraction in its place.
  static let withFraction = Date.ISO8601FormatStyle(includingFractionalSeconds: true)

  /// A time as the runtime records it: with milliseconds, or in whole seconds.
  static func recorded(_ text: String) -> Date? {
    (try? Date(text, strategy: withFraction)) ?? (try? Date(text, strategy: .iso8601))
  }

  /// `2026-12-22T05:00:51.250000Z`, with or without the fraction. UTC only.
  static func utc(_ text: String) -> Date? {
    guard text.utf8.count <= 40, text.hasSuffix("Z") else { return nil }
    let parts = text.dropLast().split(separator: ".", omittingEmptySubsequences: false)
    guard let whole = parts.first, parts.count <= 2,
      let date = ISO8601DateFormatter().date(from: whole + "Z") else { return nil }
    guard parts.count == 2 else { return date }
    guard (1...9).contains(parts[1].utf8.count), parts[1].utf8.allSatisfy({ (48...57).contains($0) }),
      let fraction = Double("0." + parts[1]) else { return nil }
    return date.addingTimeInterval(fraction)
  }
}
