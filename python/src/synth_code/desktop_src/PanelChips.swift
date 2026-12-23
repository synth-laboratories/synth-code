import AppKit

struct PanelChipItem: Equatable, Sendable {
  let panelId: String
  let title: String
  let visible: Bool
  let active: Bool
  let crashed: Bool
  let stale: Bool
  let unreadActivity: Bool
  var evidence: EvidenceContent? = nil

  var document: EvidenceDocument? {
    if case .document(let found) = evidence { return found }
    return nil
  }

  /// What a chip adds to its title: the state of its evidence, in the document's words.
  func help(now: Date) -> String {
    if crashed { return title + " · Stopped" }
    if stale { return "\(title) · \(VisualPanelTrust.staleInvalidated.label)" }
    guard let evidence else { return title }
    return "\(title) · \(evidence.face(now: now).text)"
  }
}

@MainActor
final class PanelChipStrip: NSView {
  private final class ChipButton: NSView {
    let item: PanelChipItem
    let shortcutIndex: Int
    private let onClick: () -> Void
    private var hovered = false

    override var isFlipped: Bool { true }

    init(item: PanelChipItem, shortcutIndex: Int, onClick: @escaping () -> Void) {
      self.item = item
      self.shortcutIndex = shortcutIndex
      self.onClick = onClick
      super.init(frame: .zero)
      setAccessibilityElement(true)
      setAccessibilityRole(.button)
      setAccessibilityLabel(item.help(now: .now))
      toolTip = item.help(now: .now) + (shortcutIndex <= 9 ? " (⌘\(shortcutIndex))" : "")
    }

    required init?(coder: NSCoder) { nil }

    var intrinsicWidth: CGFloat {
      let textW = (item.title as NSString).size(withAttributes: [
        .font: NSFont.systemFont(ofSize: 11, weight: .medium),
      ]).width
      return min(150, max(54, ceil(textW) + 28))
    }

    /// Red is for a panel that stopped; an old one is a warning.
    private var trouble: NSColor { item.crashed ? Ink.coral : VisualPanelTrust.staleInvalidated.badgeTint }

    override func draw(_ dirtyRect: NSRect) {
      let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
      let radius = rect.height / 2
      let path = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)
      let fillAlpha: CGFloat = item.active ? 0.16 : item.visible ? 0.11 : hovered ? 0.08 : 0.05
      Ink.fill(path, Ink.color(0xffffff, fillAlpha))
      let borderColor: NSColor
      if item.crashed || item.stale {
        borderColor = trouble.withAlphaComponent(0.65)
      } else if item.active {
        borderColor = Ink.mint.withAlphaComponent(0.7)
      } else if item.visible {
        borderColor = Ink.lavender.withAlphaComponent(0.35)
      } else {
        borderColor = Ink.color(0xffffff, Ink.contrast ? 0.45 : 0.12)
      }
      Ink.line(path, borderColor, 0.85)

      let dotRect = NSRect(x: 9, y: (bounds.height - 6) / 2, width: 6, height: 6)
      let dotPath = NSBezierPath(ovalIn: dotRect)
      let dotColor: NSColor
      if item.crashed || item.stale {
        dotColor = trouble
      } else if item.visible || item.unreadActivity {
        dotColor = Ink.mint
      } else {
        dotColor = Ink.muted
      }
      if item.visible || item.crashed || item.stale || item.unreadActivity {
        Ink.fill(dotPath, dotColor)
      } else {
        Ink.line(dotPath, dotColor, 1.1)
      }

      let labelRect = NSRect(x: 20, y: 4, width: max(12, bounds.width - 28), height: bounds.height - 8)
      let style = NSMutableParagraphStyle()
      style.lineBreakMode = .byTruncatingTail
      (item.title as NSString).draw(
        in: labelRect,
        withAttributes: [
          .font: NSFont.systemFont(ofSize: 11, weight: item.active ? .semibold : .medium),
          .foregroundColor: item.visible ? Ink.paper : Ink.lavender,
          .paragraphStyle: style,
        ])
    }

    override func mouseDown(with event: NSEvent) {
      _ = activate()
    }

    override func accessibilityPerformPress() -> Bool {
      activate()
    }

    private func activate() -> Bool {
      // A client can retain the old accessibility element after a panel refresh.
      guard superview != nil, !isHiddenOrHasHiddenAncestor else { return false }
      onClick()
      return true
    }
  }

  static let stripHeight: CGFloat = 26

  private(set) var items: [PanelChipItem] = []
  private var chips: [ChipButton] = []
  var onSelect: (String) -> Void = { _ in }

  override var isFlipped: Bool { true }

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    wantsLayer = true
    layer?.masksToBounds = true
  }

  required init?(coder: NSCoder) { nil }

  var requiredHeight: CGFloat {
    items.isEmpty ? 0 : Self.stripHeight
  }

  func update(_ newItems: [PanelChipItem]) {
    guard items != newItems else { return }
    items = newItems
    chips.forEach { $0.removeFromSuperview() }
    chips.removeAll()
    for (idx, item) in items.enumerated() {
      let chip = ChipButton(item: item, shortcutIndex: idx + 1) { [weak self] in
        self?.onSelect(item.panelId)
      }
      addSubview(chip)
      chips.append(chip)
    }
    isHidden = items.isEmpty
    layoutChips()
  }

  override func layout() {
    super.layout()
    layoutChips()
  }

  private func layoutChips() {
    guard !chips.isEmpty else { return }
    let spacing: CGFloat = 6
    let h = min(Self.stripHeight - 2, max(22, bounds.height))
    let naturalWidths = chips.map(\.intrinsicWidth)
    let totalSpacing = spacing * CGFloat(max(0, chips.count - 1))
    let naturalTotal = naturalWidths.reduce(0, +) + totalSpacing
    let available = bounds.width > 0 ? max(0, bounds.width - totalSpacing) : 0
    let scale: CGFloat
    if available > 0 && naturalTotal > bounds.width {
      let sumNatural = max(1, naturalWidths.reduce(0, +))
      scale = available / sumNatural
    } else {
      scale = 1.0
    }
    var x: CGFloat = 0
    for (chip, naturalW) in zip(chips, naturalWidths) {
      let w = scale < 1.0 ? max(44, floor(naturalW * scale)) : naturalW
      chip.frame = NSRect(x: x, y: 1, width: w, height: h)
      x += w + spacing
    }
  }

  /// Extracts a 1-based `⌘1..9` panel chip shortcut digit, tolerating Caps Lock and numeric keypad flags.
  static func shortcutIndex(for event: NSEvent) -> Int? {
    let relevantModifiers = event.modifierFlags.intersection([.command, .option, .control, .shift])
    guard relevantModifiers == [.command],
      let chars = event.charactersIgnoringModifiers,
      chars.count == 1,
      let digit = Int(chars),
      (1...9).contains(digit)
    else { return nil }
    return digit
  }

  /// Triggers the 1-based `⌘1..9` chip shortcut.
  @discardableResult
  func triggerShortcut(index: Int) -> Bool {
    guard (1...9).contains(index), items.indices.contains(index - 1) else { return false }
    onSelect(items[index - 1].panelId)
    return true
  }

  override func performKeyEquivalent(with event: NSEvent) -> Bool {
    guard !isHidden, !items.isEmpty, let digit = Self.shortcutIndex(for: event) else {
      return false
    }
    return triggerShortcut(index: digit)
  }
}
