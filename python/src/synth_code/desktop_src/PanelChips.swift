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
    private var hoverArea: NSTrackingArea?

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

    override func updateTrackingAreas() {
      super.updateTrackingAreas()
      if let hoverArea { removeTrackingArea(hoverArea) }
      let area = NSTrackingArea(
        rect: bounds,
        options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect],
        owner: self,
        userInfo: nil)
      addTrackingArea(area)
      hoverArea = area
    }

    override func mouseEntered(with event: NSEvent) {
      guard !hovered else { return }
      hovered = true
      needsDisplay = true
    }

    override func mouseExited(with event: NSEvent) {
      guard hovered else { return }
      hovered = false
      needsDisplay = true
    }

    var intrinsicWidth: CGFloat {
      let textW = (item.title as NSString).size(withAttributes: [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: item.active ? .semibold : .medium),
      ]).width
      return min(176, max(58, ceil(textW) + 30))
    }

    private var isDarkSurface: Bool {
      effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) != .aqua
    }

    /// Coral is for a panel that stopped; amber is for a stale panel.
    private var trouble: NSColor {
      if item.crashed { return isDarkSurface ? Ink.coral : Ink.color(0xac392f) }
      return isDarkSurface ? VisualPanelTrust.staleInvalidated.badgeTint : VisualPanelTrust.staleInvalidated.badgeTintLight
    }

    private var liveAccent: NSColor {
      isDarkSurface ? Ink.mint : Ink.color(0x146750)
    }

    override func draw(_ dirtyRect: NSRect) {
      let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
      let radius = rect.height / 2
      let path = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)
      let dark = isDarkSurface

      if item.active {
        let topFill = dark ? Ink.color(0xffffff, hovered ? 0.23 : 0.20) : Ink.color(0x146750, hovered ? 0.18 : 0.14)
        let botFill = dark ? Ink.color(0xffffff, hovered ? 0.15 : 0.12) : Ink.color(0x146750, hovered ? 0.12 : 0.08)
        NSGradient(starting: topFill, ending: botFill)?.draw(in: path, angle: 90)
      } else {
        let baseAlpha: CGFloat
        if item.visible {
          baseAlpha = hovered ? 0.16 : 0.12
        } else {
          baseAlpha = hovered ? 0.11 : 0.055
        }
        let fill = dark ? Ink.color(0xffffff, baseAlpha) : Ink.color(0x1e211f, baseAlpha * 0.72)
        Ink.fill(path, fill)
      }

      if item.active && dark {
        let inner = rect.insetBy(dx: 0.75, dy: 0.75)
        let innerPath = NSBezierPath(roundedRect: inner, xRadius: inner.height / 2, yRadius: inner.height / 2)
        Ink.line(innerPath, Ink.color(0xffffff, 0.12), 0.5)
      }

      let borderColor: NSColor
      let borderWidth: CGFloat
      if item.crashed || item.stale {
        borderColor = trouble.withAlphaComponent(item.active ? 0.85 : 0.68)
        borderWidth = item.active ? 1.0 : 0.85
      } else if item.active {
        borderColor = liveAccent.withAlphaComponent(0.82)
        borderWidth = 1.0
      } else if item.visible {
        borderColor = dark
          ? Ink.lavender.withAlphaComponent(hovered ? 0.52 : 0.36)
          : Ink.color(0x146750, hovered ? 0.45 : 0.32)
        borderWidth = 0.85
      } else {
        borderColor = dark
          ? Ink.color(0xffffff, Ink.contrast ? 0.5 : hovered ? 0.24 : 0.13)
          : Ink.color(0x222421, Ink.contrast ? 0.45 : hovered ? 0.24 : 0.14)
        borderWidth = 0.85
      }
      Ink.line(path, borderColor, borderWidth)

      let dotSize: CGFloat = 6
      let dotRect = NSRect(x: 9, y: floor((bounds.height - dotSize) / 2), width: dotSize, height: dotSize)
      let dotPath = NSBezierPath(ovalIn: dotRect)
      let dotColor: NSColor
      if item.crashed || item.stale {
        dotColor = trouble
      } else if item.active || item.visible || item.unreadActivity {
        dotColor = liveAccent
      } else {
        dotColor = dark ? Ink.muted : Ink.color(0x646864)
      }

      if item.crashed || item.stale || item.active || item.unreadActivity {
        let haloRect = dotRect.insetBy(dx: -2, dy: -2)
        let haloPath = NSBezierPath(ovalIn: haloRect)
        Ink.fill(haloPath, dotColor.withAlphaComponent(item.active ? 0.26 : 0.22))
      }

      if item.visible || item.crashed || item.stale || item.unreadActivity {
        Ink.fill(dotPath, dotColor)
      } else {
        Ink.line(dotPath, dotColor, 1.2)
      }

      let font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: item.active ? .semibold : .medium)
      let textHeight = ceil(font.ascender - font.descender)
      let labelY = max(2, floor((bounds.height - textHeight) / 2))
      let labelRect = NSRect(x: 20, y: labelY, width: max(12, bounds.width - 28), height: textHeight + 2)
      let style = NSMutableParagraphStyle()
      style.lineBreakMode = .byTruncatingTail
      let textColor: NSColor
      if dark {
        textColor = item.active || item.visible
          ? Ink.paper
          : hovered ? Ink.paper.withAlphaComponent(0.92) : Ink.lavender
      } else {
        textColor = item.active || item.visible
          ? Ink.color(0x161815)
          : hovered ? Ink.color(0x222421) : Ink.color(0x555955)
      }
      (item.title as NSString).draw(
        in: labelRect,
        withAttributes: [
          .font: font,
          .foregroundColor: textColor,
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
