import AppKit

/// Tracks text regions attached to the active chat draft and keeps the composer
/// chip bar and Notebook editor highlights synchronized.
@MainActor
final class NotebookTextRegionDraftStore {
  private(set) var regions: [NotebookTextRegion] = []
  private var nextIndex = 1
  var onChange: (([NotebookTextRegion]) -> Void)?

  var isEmpty: Bool { regions.isEmpty }

  @discardableResult
  func add(_ region: NotebookTextRegion) -> NotebookTextRegion {
    if let existing = regions.first(where: { $0.matchesSpan(of: region) }) {
      return existing
    }
    let assigned = region.reindexed(nextIndex)
    nextIndex += 1
    regions.append(assigned)
    onChange?(regions)
    return assigned
  }

  func remove(id: String) {
    let previousCount = regions.count
    regions.removeAll { $0.id == id }
    guard regions.count != previousCount else { return }
    if regions.isEmpty { nextIndex = 1 }
    onChange?(regions)
  }

  func clear() {
    guard !regions.isEmpty || nextIndex != 1 else { return }
    regions.removeAll()
    nextIndex = 1
    onChange?(regions)
  }

  func composePrompt(userText: String) -> String {
    guard !regions.isEmpty else { return userText }
    var blocks: [String] = []
    blocks.reserveCapacity(regions.count)
    for region in regions {
      let header = Self.formattedHeader(for: region)
      if userText.contains(header) { continue }
      let normalized = region.text
        .replacingOccurrences(of: "\r\n", with: "\n")
        .replacingOccurrences(of: "\r", with: "\n")
      let quoted = normalized
        .split(separator: "\n", omittingEmptySubsequences: false)
        .map { "> \($0)" }
        .joined(separator: "\n")
      blocks.append("\(header)\n\(quoted)")
    }
    guard !blocks.isEmpty else { return userText }
    let trimmedUser = userText.trimmingCharacters(in: .whitespacesAndNewlines)
    let strippedLabels = regions.reduce(trimmedUser) { partial, region in
      partial.replacingOccurrences(of: region.chipLabel, with: "")
    }.trimmingCharacters(in: .whitespacesAndNewlines)
    let contextBlock = blocks.joined(separator: "\n\n")
    if strippedLabels.isEmpty {
      return contextBlock
    }
    return "\(contextBlock)\n\n\(trimmedUser)"
  }

  private static func formattedHeader(for region: NotebookTextRegion) -> String {
    let title = region.pageTitle.trimmingCharacters(in: .whitespacesAndNewlines)
    return title.isEmpty
      ? "[Text Region \(region.index)]"
      : "[Text Region \(region.index) · \(title)]"
  }
}

/// Custom field editor for the chat composer's NSTextField so ⌘V turns copied
/// Notebook text regions into inline chips while leaving Paste as Plain Text intact.
@MainActor
final class NotebookComposerFieldEditor: NSTextView {
  var onPasteTextRegion: ((NotebookTextRegion) -> Bool)?
  var pasteboardProvider: () -> NSPasteboard = { .general }

  convenience init() {
    self.init(frame: .zero)
    isFieldEditor = true
    isRichText = false
    allowsUndo = true
  }

  override func paste(_ sender: Any?) {
    let pasteboard = pasteboardProvider()
    if let region = NotebookTextRegionPasteboard.read(from: pasteboard),
      onPasteTextRegion?(region) == true
    {
      return
    }
    super.paste(sender)
  }
}

/// Compact wrapping strip of attached `[Text Region N] ×` chips above the composer input.
@MainActor
final class NotebookTextRegionChipBar: NSView {
  private static let chipHeight: CGFloat = 24
  private static let horizontalGap: CGFloat = 6
  private static let verticalGap: CGFloat = 6
  private static let verticalInset: CGFloat = 4

  var onSelectRegion: ((NotebookTextRegion) -> Void)?
  var onRemoveRegion: ((String) -> Void)?
  var onResize: (() -> Void)?

  private(set) var regions: [NotebookTextRegion] = []
  private var chips: [NotebookTextRegionPillView] = []

  override var isFlipped: Bool { true }

  override init(frame: NSRect) {
    super.init(frame: frame)
    isHidden = true
    setAccessibilityElement(false)
    setAccessibilityIdentifier("composer.text_regions")
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  func update(regions: [NotebookTextRegion]) {
    guard self.regions != regions else { return }
    self.regions = regions
    for chip in chips { chip.removeFromSuperview() }
    chips = regions.map { region in
      let pill = NotebookTextRegionPillView(region: region)
      pill.onSelect = { [weak self] in self?.onSelectRegion?(region) }
      pill.onRemove = { [weak self] in self?.onRemoveRegion?(region.id) }
      addSubview(pill)
      return pill
    }
    isHidden = regions.isEmpty
    needsLayout = true
    onResize?()
  }

  func preferredHeight(width: CGFloat) -> CGFloat {
    guard !chips.isEmpty else { return 0 }
    let maxWidth = max(80, width)
    var x: CGFloat = 0
    var rows = 1
    for chip in chips {
      let chipWidth = chip.preferredWidth(maxWidth: maxWidth)
      if x > 0, x + chipWidth > maxWidth {
        rows += 1
        x = 0
      }
      x += chipWidth + Self.horizontalGap
    }
    return Self.verticalInset * 2
      + CGFloat(rows) * Self.chipHeight
      + CGFloat(max(0, rows - 1)) * Self.verticalGap
  }

  override func layout() {
    super.layout()
    guard !chips.isEmpty else { return }
    let maxWidth = max(80, bounds.width)
    var x: CGFloat = 0
    var y: CGFloat = Self.verticalInset
    for chip in chips {
      let chipWidth = chip.preferredWidth(maxWidth: maxWidth)
      if x > 0, x + chipWidth > maxWidth {
        x = 0
        y += Self.chipHeight + Self.verticalGap
      }
      chip.frame = NSRect(x: x, y: y, width: chipWidth, height: Self.chipHeight)
      x += chipWidth + Self.horizontalGap
    }
  }
}

@MainActor
private final class NotebookTextRegionPillView: NSView {
  private static let horizontalPadding: CGFloat = 8
  private static let removeWidth: CGFloat = 18
  private static let innerGap: CGFloat = 2

  let region: NotebookTextRegion
  var onSelect: (() -> Void)?
  var onRemove: (() -> Void)?

  private let bodyButton = NSButton()
  private let removeButton = NSButton()
  private var hovered = false { didSet { if hovered != oldValue { updateAppearance() } } }
  private var tracking: NSTrackingArea?

  override var isFlipped: Bool { true }

  init(region: NotebookTextRegion) {
    self.region = region
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 11
    layer?.borderWidth = 1

    bodyButton.title = region.chipLabel
    bodyButton.isBordered = false
    bodyButton.bezelStyle = .accessoryBarAction
    bodyButton.font = .systemFont(ofSize: 12, weight: .medium)
    bodyButton.contentTintColor = NotebookWorkspace.ink
    bodyButton.alignment = .left
    bodyButton.lineBreakMode = .byTruncatingTail
    bodyButton.toolTip = region.tooltipText
    bodyButton.target = self
    bodyButton.action = #selector(selectTapped)
    bodyButton.setAccessibilityIdentifier("composer.text_region.\(region.index)")
    let pageSuffix = region.pageTitle.isEmpty ? "" : ", \(region.pageTitle)"
    bodyButton.setAccessibilityLabel("Text Region \(region.index)\(pageSuffix)")

    removeButton.isBordered = false
    removeButton.bezelStyle = .accessoryBarAction
    removeButton.contentTintColor = NotebookWorkspace.ink
    if let symbol = NSImage(systemSymbolName: "xmark", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
    {
      removeButton.image = symbol
      removeButton.imagePosition = .imageOnly
    } else {
      removeButton.title = "×"
      removeButton.font = .systemFont(ofSize: 11, weight: .semibold)
    }
    removeButton.toolTip = "Remove \(region.chipLabel)"
    removeButton.target = self
    removeButton.action = #selector(removeTapped)
    removeButton.setAccessibilityIdentifier("composer.text_region.remove.\(region.index)")
    removeButton.setAccessibilityLabel("Remove Text Region \(region.index)")

    addSubview(bodyButton)
    addSubview(removeButton)
    updateAppearance()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(region:)") }

  func preferredWidth(maxWidth: CGFloat) -> CGFloat {
    let font = bodyButton.font ?? .systemFont(ofSize: 12, weight: .medium)
    let textWidth = ceil((region.chipLabel as NSString).size(withAttributes: [.font: font]).width)
    let total = Self.horizontalPadding + textWidth + Self.innerGap + Self.removeWidth + 4
    return min(maxWidth, max(64, total))
  }

  override func layout() {
    super.layout()
    let removeX = max(Self.horizontalPadding, bounds.width - Self.removeWidth - 4)
    let bodyWidth = max(0, removeX - Self.horizontalPadding - Self.innerGap)
    bodyButton.frame = NSRect(x: Self.horizontalPadding, y: 0, width: bodyWidth, height: bounds.height)
    removeButton.frame = NSRect(x: removeX, y: 0, width: Self.removeWidth, height: bounds.height)
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(
      rect: bounds,
      options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
      owner: self,
      userInfo: nil
    )
    addTrackingArea(area)
    tracking = area
  }

  override func mouseEntered(with event: NSEvent) { hovered = true }
  override func mouseExited(with event: NSEvent) { hovered = false }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    updateAppearance()
  }

  private func updateAppearance() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      let tint = NotebookWorkspace.ink
      layer?.backgroundColor = tint.withAlphaComponent(hovered ? 0.20 : 0.14).cgColor
      layer?.borderColor = tint.withAlphaComponent(hovered ? 0.45 : 0.30).cgColor
    }
  }

  @objc private func selectTapped() { onSelect?() }
  @objc private func removeTapped() { onRemove?() }
}
