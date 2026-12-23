import AppKit

/// The request Core waits with, on top of the composer: what it wants, what that reaches, and the way
/// to the full request. Nothing of it is cut: it wraps, and a long one scrolls. The decision itself is made
/// in the review.
@MainActor
final class ApprovalCard: NSView {
  private static let inset: CGFloat = 16
  private static let words: CGFloat = 124
  /// Below this width the words stand under the mark and the button and have the whole width.
  private static let beside: CGFloat = 560
  private static let least: CGFloat = 65, most: CGFloat = 110, line: CGFloat = 15
  private let badge = StateBadge(.needsYou)
  private let request = NSTextField(wrappingLabelWithString: "")
  private let viewport = NSScrollView()
  private let access = NSTextField(wrappingLabelWithString: "")
  /// How many lines of the request are still below the ones on screen.
  private let more = NSTextField(labelWithString: "")
  private let review: AccentButton
  private var room: CGFloat = .greatestFiniteMagnitude

  override var isFlipped: Bool { true }

  init(review: AccentButton) {
    self.review = review
    super.init(frame: .zero)
    access.font = .systemFont(ofSize: 12)
    access.textColor = WorkspaceType.muted
    review.isMain = true
    viewport.drawsBackground = false
    viewport.hasVerticalScroller = true
    // An overlay scroller is gone until it is used, and then nothing says that the request goes on.
    viewport.scrollerStyle = .legacy
    viewport.autohidesScrollers = true
    viewport.verticalScroller?.controlSize = .small
    viewport.documentView = request
    viewport.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(
      self, selector: #selector(count), name: NSView.boundsDidChangeNotification, object: viewport.contentView)
    more.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
    more.textColor = WorkspaceType.body
    for view in [badge, viewport, more, access, review] as [NSView] { addSubview(view) }
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
  }

  required init?(coder: NSCoder) { nil }

  /// Returns whether the words changed, and with them the height.
  func show(request title: NSAttributedString, access reach: String) -> Bool {
    guard title.string != request.stringValue || reach != access.stringValue else { return false }
    let text = NSMutableAttributedString(attributedString: title)
    text.addAttribute(.foregroundColor, value: WorkspaceType.body, range: NSRange(location: 0, length: text.length))
    request.attributedStringValue = text
    access.stringValue = reach
    setAccessibilityLabel([AgentState.needsYou.word, title.string, reach].filter { !$0.isEmpty }.joined(separator: " · "))
    viewport.contentView.scroll(to: .zero)
    needsLayout = true
    return true
  }

  private struct Plan {
    let height: CGFloat, words: NSRect, text: NSSize, more: NSRect, access: NSRect, review: NSRect, baseline: CGFloat
  }

  private static func tall(_ field: NSTextField, _ width: CGFloat) -> CGFloat {
    field.stringValue.isEmpty ? 0
      : ceil(field.cell!.cellSize(forBounds: NSRect(x: 0, y: 0, width: width, height: 100_000)).height)
  }

  private func plan(width: CGFloat) -> Plan {
    let button = ceil(review.intrinsicContentSize.width) + 12
    let isBeside = width >= Self.beside
    let left = isBeside ? Self.words : Self.inset, top: CGFloat = isBeside ? 12 : 48
    let across = max(40, width - left - Self.inset - (isBeside ? button + 16 : 0))
    let reach = Self.tall(access, across), reachRoom = reach > 0 ? reach + 4 : 0
    let whole = Self.tall(request, across)
    let most = max(Self.least, min(Self.most, room - top - reachRoom - 12))
    let isLong = whole > most, moreRoom: CGFloat = isLong ? 20 : 0
    // Whole lines only: none is cut through the middle.
    let shown = isLong ? Self.line + 1 + floor((most - moreRoom - Self.line - 1) / Self.line) * Self.line : whole
    let text = isLong
      ? NSSize(width: across - 16, height: Self.tall(request, across - 16)) : NSSize(width: across, height: whole)
    let height = max(top + shown + moreRoom + reachRoom + 12, 52)
    return Plan(
      height: height, words: NSRect(x: left, y: top, width: across, height: shown), text: text,
      more: NSRect(x: left, y: top + shown + 4, width: across, height: isLong ? 16 : 0),
      access: NSRect(x: left, y: top + shown + moreRoom + 4, width: across, height: reach),
      review: NSRect(x: width - Self.inset - button, y: isBeside ? floor((height - 28) / 2) : 12, width: button, height: 28),
      baseline: isBeside ? top + request.firstBaselineOffsetFromTop : 30)
  }

  /// ROOM is the height that the card may take before a long request scrolls.
  func height(width: CGFloat, room: CGFloat) -> CGFloat {
    self.room = room
    return plan(width: width).height
  }

  override func layout() {
    super.layout()
    let plan = plan(width: bounds.width)
    viewport.frame = plan.words
    request.frame = NSRect(origin: .zero, size: plan.text)
    access.frame = plan.access
    more.frame = plan.more
    more.isHidden = plan.more.height == 0
    count()
    review.frame = plan.review
    badge.frame = NSRect(x: Self.inset, y: 0, width: Self.words - Self.inset, height: bounds.height)
    badge.stand(on: plan.baseline)
  }

  @objc private func count() {
    let left = request.frame.height - viewport.contentView.bounds.maxY
    let lines = left > 2 ? Int((left / Self.line).rounded(.up)) : 0
    more.stringValue = lines == 0 ? "" : lines == 1 ? "1 more line" : "\(lines) more lines"
  }

  override func draw(_ dirtyRect: NSRect) {
    let shape = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 12, yRadius: 12)
    NSColor.controlBackgroundColor.setFill()
    shape.fill()
    WorkspaceType.edge.setStroke()
    shape.stroke()
  }
}
