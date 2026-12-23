// §13 P0.B & P0.D. Resizable split/sidebar/inspector handles, durable layout preferences,
// and compact (<= 1040pt) / wide (>= 1800pt) responsive framing.
import AppKit

/// The line between the agents and the page is the line of every other edge.
final class NotebookSplit: NSSplitView {
  override var dividerColor: NSColor {
    NotebookWorkspace.hairlineColor(dark: effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua)
  }
}

enum NotebookLayoutMetrics {
  static let sidebarMinWidth: CGFloat = 180
  static let sidebarMaxWidth: CGFloat = 360
  static let sidebarDefaultWidth: CGFloat = 224
  static let sidebarWideDefaultWidth: CGFloat = 248
  static let sidebarCompactMaxWidth: CGFloat = 236

  static let splitMinRatio: Double = 0.30
  static let splitMaxRatio: Double = 0.70
  static let splitDefaultRatio: Double = 0.50

  static let inspectorMinWidth: CGFloat = 240
  static let inspectorMaxWidth: CGFloat = 440
  static let inspectorDefaultWidth: CGFloat = 400
  static let inspectorWideDefaultWidth: CGFloat = 420
  static let inspectorCompactMaxWidth: CGFloat = 320

  static let compactWindowBreakpoint: CGFloat = 1040
  static let wideWindowBreakpoint: CGFloat = 1800
  static let splitVerticalMinWidth: CGFloat = 860
  static let minDockedMainWidth: CGFloat = 240
  static let standardReadingMaxWidth: CGFloat = 820
  static let wideReadingMaxWidth: CGFloat = 860

  static func clampSidebarWidth(_ value: Double?) -> Double {
    guard let value, value.isFinite else { return Double(sidebarDefaultWidth) }
    return min(Double(sidebarMaxWidth), max(Double(sidebarMinWidth), value))
  }

  static func clampSplitRatio(_ value: Double?) -> Double {
    guard let value, value.isFinite else { return splitDefaultRatio }
    return min(splitMaxRatio, max(splitMinRatio, value))
  }

  static func clampInspectorWidth(_ value: Double?) -> Double {
    guard let value, value.isFinite else { return Double(inspectorDefaultWidth) }
    return min(Double(inspectorMaxWidth), max(Double(inspectorMinWidth), value))
  }

  static func sanitizeProfileKey(_ raw: String) -> String {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmed.isEmpty else { return "default" }
    let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "._-"))
    let scalars = trimmed.unicodeScalars.map { allowed.contains($0) ? Character($0) : "_" }
    let cleaned = String(scalars.prefix(64))
    return cleaned.isEmpty ? "default" : cleaned
  }
}

struct NotebookLayoutPreferences: Codable, Equatable {
  var sidebarWidth: Double = Double(NotebookLayoutMetrics.sidebarDefaultWidth)
  var sidebarCollapsed: Bool = false
  var splitRatio: Double = NotebookLayoutMetrics.splitDefaultRatio
  var inspectorWidth: Double = Double(NotebookLayoutMetrics.inspectorDefaultWidth)
  var inspectorCollapsed: Bool = true
  var hasCustomSidebarWidth: Bool = false
  var hasCustomInspectorWidth: Bool = false
  var hasCustomSplitRatio: Bool = false

  static func clamped(_ raw: NotebookLayoutPreferences) -> NotebookLayoutPreferences {
    var out = raw
    out.sidebarWidth = NotebookLayoutMetrics.clampSidebarWidth(raw.sidebarWidth)
    out.splitRatio = NotebookLayoutMetrics.clampSplitRatio(raw.splitRatio)
    out.inspectorWidth = NotebookLayoutMetrics.clampInspectorWidth(raw.inspectorWidth)
    return out
  }
}

@MainActor
final class NotebookResizeHandle: NSView {
  var onDrag: ((CGFloat) -> Void)?
  var onDoubleClick: (() -> Void)?
  private let hairline = NSView()
  private var isHovered = false
  private var isDragging = false

  init(frame: NSRect = .zero, label: String = "Resize inspector") {
    super.init(frame: frame)
    wantsLayer = true
    hairline.wantsLayer = true
    addSubview(hairline)
    setAccessibilityLabel(label)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(
      NSTrackingArea(
        rect: bounds,
        options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
        owner: self,
        userInfo: nil))
  }

  override func resetCursorRects() {
    addCursorRect(bounds, cursor: .resizeLeftRight)
  }

  override func mouseEntered(with event: NSEvent) {
    isHovered = true
    needsLayout = true
  }

  override func mouseExited(with event: NSEvent) {
    isHovered = false
    needsLayout = true
  }

  override func layout() {
    super.layout()
    let active = isHovered || isDragging
    let thickness: CGFloat = active ? 2 : 1
    let x = floor((bounds.width - thickness) * 0.5)
    hairline.frame = NSRect(x: max(0, x), y: 0, width: thickness, height: bounds.height)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    hairline.layer?.backgroundColor =
      active
      ? NotebookWorkspace.ink.withAlphaComponent(dark ? 0.72 : 0.55).cgColor
      : NotebookWorkspace.hairlineColor(dark: dark).cgColor
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    needsLayout = true
  }

  override func mouseDown(with event: NSEvent) {
    if event.clickCount == 2 {
      onDoubleClick?()
      return
    }
    guard let window else { return }
    isDragging = true
    needsLayout = true
    NSCursor.resizeLeftRight.push()
    defer {
      NSCursor.pop()
      isDragging = false
      needsLayout = true
    }
    var active = event
    while true {
      if let superview {
        let point = superview.convert(active.locationInWindow, from: nil)
        onDrag?(point.x)
      }
      guard
        let next = window.nextEvent(matching: [.leftMouseDragged, .leftMouseUp]),
        next.type == .leftMouseDragged
      else { break }
      active = next
    }
  }
}

@MainActor
extension NotebookWorkspace {
  /// The app's own ground, side list and line: in Split they stand beside each other. Green is only
  /// the accent. `studio.css` holds the same values.
  static func surfaceColor(dark: Bool) -> NSColor { gray(dark ? 0x1E : 0xFF) }

  static func softSurfaceColor(dark: Bool) -> NSColor { gray(dark ? 0x24 : 0xFA) }

  static func hairlineColor(dark: Bool) -> NSColor { gray(dark ? 0x36 : 0xE3) }

  private static func gray(_ value: Int) -> NSColor {
    let part = CGFloat(value) / 255
    return NSColor(srgbRed: part, green: part, blue: part, alpha: 1)
  }

  var layoutPreferencesKey: String {
    "synth.notebook.layout.v1." + powerState.layoutProfileKey
  }

  var layoutPreferences: NotebookLayoutPreferences {
    powerState.layoutPrefs
  }

  func setLayoutProfile(_ profile: String) {
    let cleaned = NotebookLayoutMetrics.sanitizeProfileKey(profile)
    guard cleaned != powerState.layoutProfileKey else { return }
    powerState.layoutProfileKey = cleaned
    restoreLayoutPreferences()
    needsLayout = true
  }

  func restoreLayoutPreferences() {
    var loaded = NotebookLayoutPreferences()
    if let data = defaults.data(forKey: layoutPreferencesKey) {
      if let decoded = try? JSONDecoder().decode(NotebookLayoutPreferences.self, from: data) {
        loaded = NotebookLayoutPreferences.clamped(decoded)
      }
    }
    powerState.layoutPrefs = loaded
    if project == nil {
      if loaded.hasCustomSplitRatio {
        state.splitFraction = loaded.splitRatio
      }
      state.sidebarHidden = loaded.sidebarCollapsed
      inspectorVisible = !loaded.inspectorCollapsed
      state.inspectorVisible = inspectorVisible
      inspectorHost.isHidden = !inspectorVisible
      inspectorButton.state = inspectorVisible ? .on : .off
      needsSplitApply = true
    }
  }

  func saveLayoutPreferences() {
    let clamped = NotebookLayoutPreferences.clamped(powerState.layoutPrefs)
    powerState.layoutPrefs = clamped
    guard let data = try? JSONEncoder().encode(clamped) else { return }
    defaults.set(data, forKey: layoutPreferencesKey)
  }

  func syncLayoutCollapsePreferences() {
    guard !updating else { return }
    powerState.layoutPrefs.sidebarCollapsed = state.sidebarHidden == true
    powerState.layoutPrefs.inspectorCollapsed = !inspectorVisible
    saveLayoutPreferences()
  }

  func reconcileProjectLayoutPreferences(hadSavedState: Bool) {
    restoreLayoutPreferences()
    let prefs = powerState.layoutPrefs
    if !hadSavedState {
      if prefs.hasCustomSplitRatio { state.splitFraction = prefs.splitRatio }
      state.sidebarHidden = prefs.sidebarCollapsed
      state.inspectorVisible = !prefs.inspectorCollapsed
    }
  }

  var effectiveSplitFraction: Double {
    NotebookSplitGeometry.clampRatio(
      state.splitFraction, fallback: NotebookSplitGeometry.defaultSplitRatio)
  }

  var effectiveInspectorFraction: Double {
    NotebookSplitGeometry.clampRatio(
      state.inspectorFraction, fallback: NotebookSplitGeometry.defaultInspectorRatio)
  }

  var effectiveDocumentSplitFraction: Double {
    NotebookSplitGeometry.clampRatio(
      state.documentSplitFraction, fallback: NotebookSplitGeometry.defaultDocumentRatio)
  }

  var effectiveSidebarWidth: CGFloat {
    CGFloat(NotebookLayoutMetrics.clampSidebarWidth(powerState.layoutPrefs.sidebarWidth))
  }

  var effectiveInspectorWidth: CGFloat {
    CGFloat(NotebookLayoutMetrics.clampInspectorWidth(powerState.layoutPrefs.inspectorWidth))
  }

  func setSidebarWidth(_ width: CGFloat) {
    let clamped = NotebookLayoutMetrics.clampSidebarWidth(Double(width))
    powerState.layoutPrefs.sidebarWidth = clamped
    powerState.layoutPrefs.hasCustomSidebarWidth = true
    saveLayoutPreferences()
    needsLayout = true
  }

  func resetSidebarWidth() {
    powerState.layoutPrefs.sidebarWidth = Double(NotebookLayoutMetrics.sidebarDefaultWidth)
    powerState.layoutPrefs.hasCustomSidebarWidth = false
    saveLayoutPreferences()
    needsLayout = true
  }

  func setPreferredSplitRatio(_ ratio: Double) {
    let clamped = NotebookLayoutMetrics.clampSplitRatio(ratio)
    powerState.layoutPrefs.splitRatio = clamped
    powerState.layoutPrefs.hasCustomSplitRatio = true
    state.splitFraction = clamped
    needsSplitApply = true
    needsLayout = true
    saveLayoutPreferences()
    remember()
  }

  func resetSplitRatio() {
    setPreferredSplitRatio(NotebookLayoutMetrics.splitDefaultRatio)
  }

  func setInspectorWidth(_ width: CGFloat) {
    let clamped = NotebookLayoutMetrics.clampInspectorWidth(Double(width))
    powerState.layoutPrefs.inspectorWidth = clamped
    powerState.layoutPrefs.hasCustomInspectorWidth = true
    if bounds.width > 0 {
      state.inspectorFraction = NotebookSplitGeometry.clampRatio(
        clamped / Double(bounds.width), fallback: NotebookSplitGeometry.defaultInspectorRatio)
    }
    saveLayoutPreferences()
    needsLayout = true
    remember()
  }

  func resetInspectorWidth() {
    powerState.layoutPrefs.inspectorWidth = Double(NotebookLayoutMetrics.inspectorDefaultWidth)
    powerState.layoutPrefs.hasCustomInspectorWidth = false
    state.inspectorFraction = nil
    saveLayoutPreferences()
    needsLayout = true
    remember()
  }

  func setSplitFraction(_ fraction: Double) {
    let clamped = NotebookSplitGeometry.clampRatio(
      fraction, fallback: NotebookSplitGeometry.defaultSplitRatio)
    state.splitFraction = clamped
    powerState.layoutPrefs.splitRatio = NotebookLayoutMetrics.clampSplitRatio(clamped)
    powerState.layoutPrefs.hasCustomSplitRatio = true
    needsSplitApply = true
    needsLayout = true
    saveLayoutPreferences()
    remember()
  }

  func setInspectorFraction(_ fraction: Double) {
    let clamped = NotebookSplitGeometry.clampRatio(
      fraction, fallback: NotebookSplitGeometry.defaultInspectorRatio)
    state.inspectorFraction = clamped
    powerState.layoutPrefs.hasCustomInspectorWidth = false
    if bounds.width > 0 {
      powerState.layoutPrefs.inspectorWidth = NotebookLayoutMetrics.clampInspectorWidth(
        clamped * Double(bounds.width))
    }
    saveLayoutPreferences()
    needsLayout = true
    remember()
  }

  func setDocumentSplitFraction(_ fraction: Double) {
    let clamped = NotebookSplitGeometry.clampRatio(
      fraction, fallback: NotebookSplitGeometry.defaultDocumentRatio)
    state.documentSplitFraction = clamped
    remember()
  }

  func persistSplitRatioFromDrag(_ rawRatio: Double) {
    let clamped = NotebookLayoutMetrics.clampSplitRatio(rawRatio)
    state.splitFraction = clamped
    powerState.layoutPrefs.splitRatio = clamped
    powerState.layoutPrefs.hasCustomSplitRatio = true
    saveLayoutPreferences()
    needsLayout = true
    remember()
  }

  func splitCoordinateBounds(for splitView: NSSplitView) -> (min: CGFloat, max: CGFloat)? {
    let extent = splitView.isVertical ? splitView.bounds.width : splitView.bounds.height
    let usable = extent - splitView.dividerThickness
    guard usable > 0 else { return nil }
    let minPane: CGFloat = splitView.isVertical ? 220 : 110
    let safePane = min(minPane, usable * 0.45)
    let ratioMin = usable * CGFloat(NotebookLayoutMetrics.splitMinRatio)
    let ratioMax = usable * CGFloat(NotebookLayoutMetrics.splitMaxRatio)
    let lower = min(usable * 0.5, max(ratioMin, safePane))
    let upper = max(lower, min(ratioMax, usable - safePane))
    return (lower, upper)
  }

  func resolvedSidebarWidth(for workspaceWidth: CGFloat) -> CGFloat {
    let base: CGFloat
    if powerState.layoutPrefs.hasCustomSidebarWidth {
      base = effectiveSidebarWidth
    } else if workspaceWidth >= NotebookLayoutMetrics.wideWindowBreakpoint {
      base = NotebookLayoutMetrics.sidebarWideDefaultWidth
    } else {
      base = NotebookLayoutMetrics.sidebarDefaultWidth
    }
    let clamped = min(
      NotebookLayoutMetrics.sidebarMaxWidth, max(NotebookLayoutMetrics.sidebarMinWidth, base))
    if workspaceWidth <= NotebookLayoutMetrics.compactWindowBreakpoint {
      return min(clamped, NotebookLayoutMetrics.sidebarCompactMaxWidth)
    }
    return clamped
  }

  func inspectorPanelWidth(for workspaceWidth: CGFloat) -> CGFloat {
    guard inspectorVisible, inspectorView != nil, workspaceWidth > 0 else { return 0 }
    let target: CGFloat
    if powerState.layoutPrefs.hasCustomInspectorWidth {
      target = effectiveInspectorWidth
    } else if let ratio = state.inspectorFraction {
      let raw = workspaceWidth * CGFloat(
        NotebookSplitGeometry.clampRatio(ratio, fallback: NotebookSplitGeometry.defaultInspectorRatio))
      target = min(
        NotebookLayoutMetrics.inspectorMaxWidth,
        max(NotebookLayoutMetrics.inspectorMinWidth, raw))
    } else if workspaceWidth >= NotebookLayoutMetrics.wideWindowBreakpoint {
      target = NotebookLayoutMetrics.inspectorWideDefaultWidth
    } else {
      target = NotebookLayoutMetrics.inspectorDefaultWidth
    }
    let maxForViewport = max(0, workspaceWidth - NotebookLayoutMetrics.minDockedMainWidth)
    guard maxForViewport > 0 else { return 0 }
    var resolved = min(
      NotebookLayoutMetrics.inspectorMaxWidth,
      max(NotebookLayoutMetrics.inspectorMinWidth, target))
    if workspaceWidth <= NotebookLayoutMetrics.compactWindowBreakpoint
      && (powerState.layoutPrefs.hasCustomInspectorWidth || state.inspectorFraction == nil)
    {
      resolved = min(resolved, NotebookLayoutMetrics.inspectorCompactMaxWidth)
    }
    return min(resolved, maxForViewport)
  }

  func layoutWorkspace() {
    if host != nil { layoutBeside(); return }
    let width = bounds.width
    let height = bounds.height
    guard width > 0, height > 0 else { return }
    let toolbarHeight: CGFloat = 42
    let bodyHeight = max(0, height - toolbarHeight)
    let compactWindow = width <= NotebookLayoutMetrics.compactWindowBreakpoint

    let wasUpdating = updating
    updating = true
    defer { updating = wasUpdating }

    let inspectionWidth = inspectorPanelWidth(for: width)
    let dockedInspector =
      inspectionWidth > 0 && (width - inspectionWidth >= NotebookLayoutMetrics.minDockedMainWidth)
    let area = dockedInspector ? width - inspectionWidth : width

    let desiredTreeWidth = resolvedSidebarWidth(for: width)
    let minContentForSidebar: CGFloat =
      mode == .split ? NotebookLayoutMetrics.splitVerticalMinWidth : 540
    let room =
      treeEnabled && (minContentForSidebar + desiredTreeWidth <= area)
      && (dockedInspector || inspectionWidth == 0)
    let showTree = treeEnabled && state.sidebarHidden != true && (room || treeOverlayRequested)
    let renderedTreeWidth = showTree ? min(desiredTreeWidth, max(0, area - 120)) : 0

    projectTree.isHidden = !showTree
    projectTree.isOverlay = !room
    projectTree.frame = NSRect(x: 0, y: 0, width: renderedTreeWidth, height: bodyHeight)
    layoutTopToolbar(width: width, height: height, compact: compactWindow)

    let leading = showTree && room ? renderedTreeWidth : 0
    sidebarResizeHandle.isHidden = !(showTree && room)
    sidebarResizeHandle.frame = NSRect(
      x: max(0, leading - 3), y: 0, width: 6, height: bodyHeight)

    split.frame = NSRect(
      x: leading, y: 0, width: max(0, area - leading), height: bodyHeight)
    inspectorHost.frame = NSRect(
      x: max(0, width - inspectionWidth), y: 0, width: inspectionWidth, height: bodyHeight)
    inspectorResizeHandle.isHidden = inspectionWidth <= 0
    inspectorResizeHandle.frame = NSRect(
      x: max(0, width - inspectionWidth - 3), y: 0, width: 6, height: bodyHeight)
    inspectorView?.frame = inspectorHost.bounds

    arrangeSplit()
    layoutBesideAndNotebook()
  }

  /// Below the top bar, on the screen.
  var roomBelowBar: NSRect? {
    guard let window else { return nil }
    window.contentView?.layoutSubtreeIfNeeded()
    let room = NSRect(x: split.frame.minX, y: 0, width: bounds.width - split.frame.minX, height: split.frame.height)
    return window.convertToScreen(convert(room, to: nil))
  }

  private func layoutTopToolbar(width: CGFloat, height: CGFloat, compact: Bool) {
    let yButton = max(0, height - 33)
    let yControl = max(0, height - 34)
    treeButton.isHidden = !treeEnabled
    treeButton.frame = NSRect(x: 12, y: yControl, width: 30, height: 28)

    let start: CGFloat = treeEnabled ? 46 : 8
    let inboxX = start + 4 + account.place(under: projectTree, bar: yControl, start: start)
    let inboxW = inboxButton.width(compact: compact)
    inboxButton.frame = NSRect(x: inboxX, y: yButton, width: inboxW, height: 26)
    let leftEdge = inboxX + inboxW + 8

    let inspectorW: CGFloat = compact ? 82 : 90
    let captureW: CGFloat = compact ? 74 : 84
    let inspectorX = max(leftEdge, width - inspectorW - 10)
    let captureX = max(leftEdge, inspectorX - captureW - 6)
    inspectorButton.frame = NSRect(x: inspectorX, y: yButton, width: inspectorW, height: 26)
    captureButton.frame = NSRect(x: captureX, y: yButton, width: captureW, height: 26)

    let rightEdge = captureX - 8
    let availableCenter = max(0, rightEdge - leftEdge)
    let modeWidth = min(250, availableCenter)
    let centeredX = (width - modeWidth) * 0.5
    let modeX = min(max(leftEdge, centeredX), max(leftEdge, rightEdge - modeWidth))
    modes.frame = NSRect(x: modeX, y: yControl, width: modeWidth, height: 28)
  }

  private func layoutBesideAndNotebook() {
    if state.beside == nil { besideView.keep([]) }
    let besideVisible = !besideView.isHidden
    if besideVisible && notebook.bounds.width >= 820 {
      let sideWidth = min(400, notebook.bounds.width * 0.38)
      notebookContent.frame = NSRect(
        x: 0, y: 0,
        width: max(0, notebook.bounds.width - sideWidth), height: notebook.bounds.height)
      besideView.frame = NSRect(
        x: notebook.bounds.width - sideWidth, y: 0,
        width: sideWidth, height: notebook.bounds.height)
    } else if besideVisible {
      let sideHeight = min(220, notebook.bounds.height * 0.38)
      notebookContent.frame = NSRect(
        x: 0, y: sideHeight, width: notebook.bounds.width,
        height: max(0, notebook.bounds.height - sideHeight))
      besideView.frame = NSRect(x: 0, y: 0, width: notebook.bounds.width, height: sideHeight)
    } else {
      notebookContent.frame = notebook.bounds
    }
    layoutNotebook()
  }

  func arrangeSplit() {
    let width = split.bounds.width
    let height = split.bounds.height
    guard width > 0, height > 0 else { return }
    if mode == .agents {
      agents.frame = split.bounds
      needsSplitApply = false
    } else if mode == .notebook {
      notebook.frame = split.bounds
      needsSplitApply = false
    } else {
      // Stack vertically only when two readable editors cannot fit side by side.
      split.isVertical = width >= NotebookLayoutMetrics.splitVerticalMinWidth
      let divider = split.dividerThickness
      let extent = split.isVertical ? width : height
      let minPane: CGFloat = split.isVertical ? 220 : 110
      guard
        let lead = NotebookSplitGeometry.leadLength(
          extent: extent,
          divider: divider,
          ratio: effectiveSplitFraction,
          fallback: NotebookSplitGeometry.defaultSplitRatio,
          minLeading: minPane,
          minTrailing: minPane)
      else { return }
      if split.isVertical {
        agents.frame = NSRect(x: 0, y: 0, width: lead, height: height)
        notebook.frame = NSRect(
          x: lead + divider, y: 0,
          width: max(0, width - lead - divider), height: height)
      } else {
        agents.frame = NSRect(x: 0, y: 0, width: width, height: lead)
        notebook.frame = NSRect(
          x: 0, y: lead + divider,
          width: width, height: max(0, height - lead - divider))
      }
      needsSplitApply = false
    }
  }

  func styleNotebook() {
    notebookContent.wantsLayer = true
    rail.wantsLayer = true
    railDivider.wantsLayer = true
    tools.wantsLayer = true
    tools.layer?.cornerRadius = 10
    tools.layer?.borderWidth = 1
    for button in [
      openButton, createButton, backButton, forwardButton, newPageButton, todayButton,
      appendButton, saveButton, promoteButton, discardButton, askButton, moreButton,
    ] {
      button.isBordered = false
      button.font = .systemFont(ofSize: 12, weight: .medium)
      button.imagePosition = .imageLeading
      button.imageHugsTitle = true
      button.contentTintColor = NotebookWorkspace.quiet
    }
    for (control, symbol) in [
      (saveButton, "checkmark"), (appendButton, "plus"),
      (promoteButton, "questionmark.circle"), (askButton, "sparkles"),
      (openButton, "folder"), (createButton, "plus.square"), (todayButton, "calendar"),
      (discardButton, "arrow.uturn.backward"), (moreButton, "ellipsis.circle"),
    ] {
      control.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    }
    inboxButton.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
    newPageButton.title = "＋ Page"
    heading.font = .systemFont(ofSize: 27, weight: .semibold)
    heading.textColor = Self.text
    projectTitle.font = .systemFont(ofSize: 14, weight: .semibold)
    projectTitle.textColor = Self.text
    railTitle.font = .systemFont(ofSize: 11, weight: .medium)
    railTitle.textColor = NotebookWorkspace.quiet
    contextLine.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    contextLine.textColor = NotebookWorkspace.quiet
    contextLine.lineBreakMode = .byTruncatingTail
    status.font = .monospacedDigitSystemFont(ofSize: 11, weight: .regular)
    search.controlSize = .regular
    pagesButton.isBordered = false
    pagesButton.font = .systemFont(ofSize: 13, weight: .medium)
    backButton.image = NSImage(systemSymbolName: "chevron.left", accessibilityDescription: nil)
    forwardButton.image = NSImage(systemSymbolName: "chevron.right", accessibilityDescription: nil)
    backButton.imagePosition = .imageOnly
    forwardButton.imagePosition = .imageOnly
  }

  /// The accent marks what can be pressed; what cannot is gray like the rest of the bar.
  func refreshTools() {
    host?.besideView.measure()
    for button in [askButton, saveButton] { button.contentTintColor = button.isEnabled ? Self.ink : Self.quiet }
    let question = host == nil && offersLine
    if promoteButton.isHidden == question || askButton.isHidden == (question || offersChat) {
      promoteButton.isHidden = !question
      askButton.isHidden = !(question || offersChat)
      needsLayout = true
    }
    // Text is saved by itself. The two show when that failed, or when the text on disk is another.
    if needsHand {
      let symbol = draftConflict == nil ? "arrow.clockwise" : "rectangle.split.2x1"
      saveButton.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    }
    guard saveButton.isHidden == needsHand else { return }
    saveButton.isHidden = !needsHand
    discardButton.isHidden = !needsHand
    updateTabs()
    needsLayout = true
  }

  /// The rows are as wide as the list, and are measured again when that changes.
  func fitColumns() {
    let columnWidth = max(0, tableScroll.contentSize.width)
    if abs(columnWidth - measuredWidth) > 1 {
      measuredWidth = columnWidth
      table.tableColumns.first?.width = columnWidth
      pageTable.tableColumns.first?.width = max(0, pageScroll.contentSize.width - 14)
      if table.numberOfRows > 0 {
        NSAnimationContext.runAnimationGroup { context in
          context.duration = 0
          table.noteHeightOfRows(withIndexesChanged: IndexSet(integersIn: 0..<table.numberOfRows))
        }
      }
    }
  }

  func layoutNotebook() {
    if host != nil { layoutBesidePage(); return }
    let width = notebookContent.bounds.width
    let height = notebookContent.bounds.height
    guard width > 0, height > 0 else { return }
    let tree = !treeEnabled && width >= 820 && height >= 355
    // A name is typed in its own place, also in a panel that is too low to show one.
    let compact = height < 345 && titling == nil
    let wideCanvas = bounds.width >= NotebookLayoutMetrics.wideWindowBreakpoint || width >= 1360
    let sidebar: CGFloat = tree ? resolvedSidebarWidth(for: width) : 0
    let margin: CGFloat = wideCanvas ? 56 : (width >= 800 ? 36 : 16)
    let maxLine =
      wideCanvas
      ? NotebookLayoutMetrics.wideReadingMaxWidth
      : NotebookLayoutMetrics.standardReadingMaxWidth
    let available = max(0, width - sidebar - 2 * margin)
    let line = min(maxLine, available)
    let origin = sidebar + max(margin, (width - sidebar - line) * 0.5)

    rail.isHidden = !tree
    railDivider.isHidden = !tree
    railTitle.isHidden = !tree
    pageScroll.isHidden = !tree
    rail.frame = NSRect(x: 0, y: 0, width: sidebar, height: height)
    railDivider.frame = NSRect(x: max(0, sidebar - 1), y: 0, width: tree ? 1 : 0, height: height)

    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    notebookContent.layer?.backgroundColor = Self.surfaceColor(dark: dark).cgColor
    rail.layer?.backgroundColor = Self.softSurfaceColor(dark: dark).cgColor
    railDivider.layer?.backgroundColor = Self.hairlineColor(dark: dark).cgColor
    tools.layer?.backgroundColor = Self.softSurfaceColor(dark: dark).cgColor
    tools.layer?.borderColor = Self.hairlineColor(dark: dark).cgColor

    let top = max(0, height - 35)
    projectTitle.isHidden = !tree
    projectTitle.frame = NSRect(x: 19, y: top, width: max(0, sidebar - 26), height: 23)
    railTitle.frame = NSRect(x: 19, y: max(0, top - 112), width: max(0, min(100, sidebar - 26)), height: 15)
    pageScroll.frame = NSRect(x: 8, y: 14, width: max(0, sidebar - 16), height: max(0, height - 173))
    openButton.isHidden = !tree
    createButton.isHidden = !tree
    openButton.frame = NSRect(x: 14, y: max(0, top - 33), width: 68, height: 26)
    createButton.frame = NSRect(x: 87, y: max(0, top - 33), width: 68, height: 26)

    search.isHidden = !tree && (width < 620 || treeEnabled)
    search.frame =
      tree
      ? NSRect(x: 14, y: max(0, top - 75), width: max(0, sidebar - 28), height: 26)
      : NSRect(x: max(0, width - 315), y: top, width: min(150, max(0, width - 165)), height: 27)
    backButton.frame = NSRect(x: sidebar + 14, y: top, width: 25, height: 25)
    forwardButton.frame = NSRect(x: sidebar + 41, y: top, width: 25, height: 25)

    // Where the side bar stands it has both already.
    let alone = projectTree.isHidden || projectTree.isOverlay
    let showToday = alone && width >= 345
    let showNewPage = alone && width >= 300
    todayButton.isHidden = !showToday
    newPageButton.isHidden = !showNewPage
    let newPageX = max(sidebar + 70, width - 78)
    let todayX = max(sidebar + 70, newPageX - 77)
    newPageButton.frame = NSRect(x: newPageX, y: top, width: showNewPage ? 64 : 0, height: 25)
    todayButton.frame = NSRect(x: todayX, y: top, width: showToday ? 75 : 0, height: 25)

    let rightBound: CGFloat
    if !tree && !search.isHidden {
      rightBound = search.frame.minX - 8
    } else if showToday {
      rightBound = todayButton.frame.minX - 8
    } else if showNewPage {
      rightBound = newPageButton.frame.minX - 8
    } else {
      rightBound = width - 14
    }
    pagesButton.frame = NSRect(
      x: sidebar + 70, y: top, width: max(0, min(compact ? 260 : 84, rightBound - (sidebar + 70))), height: 25)
    // The heading names the page. Beside a list of the pages this control has nothing to add; without one it opens
    // that list, and in a panel too low for a heading it carries the page's name itself.
    pagesButton.isHidden = tree || treeEnabled
    let face = pagesButton.cell as? NSPopUpButtonCell
    face?.usesItemFromMenu = compact && pagesButton.numberOfItems > 0
    face?.menuItem = compact && pagesButton.numberOfItems > 0 ? pagesButton.selectedItem
      : NSMenuItem(title: compact ? "Today" : "Pages", action: nil, keyEquivalent: "")

    let tabsStart = pagesButton.isHidden ? sidebar + 74 : pagesButton.frame.maxX + 8
    let showTabs = (state.tabs?.count ?? 0) > 1 && (!compact || pagesButton.isHidden) && rightBound - tabsStart >= 60
    tabStrip.isHidden = !showTabs
    if showTabs {
      tabStrip.frame = NSRect(x: tabsStart, y: max(0, top - 2), width: rightBound - tabsStart, height: 29)
      tabRow.scrollToVisible(selectedTabBounds)
    }

    let head = max(0, height - (height >= 565 ? 116 : 86))
    heading.frame = NSRect(x: origin + 3, y: head, width: max(0, line - 4), height: 37)
    contextLine.frame = NSRect(
      x: origin + 4, y: max(0, head - 22), width: max(0, line - 6), height: 19)
    heading.isHidden = compact
    contextLine.isHidden = compact

    let footer: CGFloat = compact ? 40 : 72
    let tableTop = compact ? max(footer, height - 48) : max(footer, head - (matches == nil ? 39 : 16))
    let scrollX = max(sidebar, origin - 6)
    let scrollW = min(max(0, width - scrollX), line + 12)
    tableScroll.frame = NSRect(x: scrollX, y: footer, width: scrollW, height: max(0, tableTop - footer))
    tableScroll.isHidden = opensNewPage

    fitColumns()

    // What comes and goes stands after the two that are always there, so these keep their place.
    let controls = [appendButton, moreButton, askButton, promoteButton, saveButton, discardButton].filter { !$0.isHidden }
    let unit = max(0, min(86, floor(line / 6)))
    let barWidth = CGFloat(controls.count) * unit
    let start = origin + 4
    let bottom: CGFloat = compact ? 6 : 26
    tools.frame = NSRect(
      x: max(sidebar, start - 4), y: max(0, bottom - 3),
      width: min(max(0, width - sidebar), barWidth + 8), height: 35)
    for (index, button) in controls.enumerated() {
      button.imagePosition = unit < 70 ? .imageOnly : .imageLeading
      button.toolTip = button.title
      button.frame = NSRect(x: start + CGFloat(index) * unit, y: bottom, width: unit, height: 29)
    }

    status.frame = NSRect(x: origin + 4, y: 2, width: max(0, line - 8), height: 17)
    status.isHidden = compact && status.stringValue.isEmpty
    if powerState.pendingModeViewportRestore && mode != .agents && response != nil {
      powerState.pendingModeViewportRestore = false
      restoreSelection()
      if matches == nil { restoreOutlineOffset() }
    }
  }

  func prepareModeTransition(from previous: NotebookMode, to requested: NotebookMode) {
    guard previous != requested else { return }
    if previous != .agents && !updating { remember() }
    if requested == .agents {
      cancelTitle(returnsKeyboard: false)
      dismissPrompts()
      dismissAutocomplete()
    } else if response != nil {
      powerState.pendingModeViewportRestore = true
    }
  }
}
