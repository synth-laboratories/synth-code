// The active block borrows the single NSTextView. Inactive rows are passive
// labels so a large outline never creates a second text editor.
import AppKit

enum NotebookDrawnText {
  private static let maxCompared = 4096

  /// The place in SOURCE that INDEX of the DRAWN text stands for, in UTF-16 units: after the last drawn
  /// character before it that SOURCE has too.
  static func place(_ index: Int, in drawn: String, of source: String) -> Int {
    let (shown, written) = (Array(drawn.utf16), Array(source.utf16))
    guard index < shown.count else { return written.count }
    guard index > 0 else { return 0 }
    if shown == written || max(shown.count, written.count) > maxCompared { return min(index, written.count) }
    var (missing, added) = (Set<Int>(), Set<Int>())
    for change in written.difference(from: shown) {
      switch change {
      case .remove(let offset, _, _): missing.insert(offset)
      case .insert(let offset, _, _): added.insert(offset)
      }
    }
    let kept = zip(shown.indices.filter { !missing.contains($0) }, written.indices.filter { !added.contains($0) })
    var place = 0
    for (from, to) in kept where from < index { place = to + 1 }
    return place
  }

  /// Maps a UTF-16 SOURCE range into DRAWN text for highlighting inactive formatted rows.
  static func drawnRange(for sourceRange: NSRange, in source: String, drawn: String) -> NSRange? {
    let sourceLen = (source as NSString).length
    let drawnLen = (drawn as NSString).length
    guard sourceLen > 0, drawnLen > 0, sourceRange.length > 0 else { return nil }
    let start = min(max(0, sourceRange.location), sourceLen)
    let end = min(sourceLen, start + sourceRange.length)
    guard end > start else { return nil }
    if source == drawn {
      return NSRange(location: start, length: min(drawnLen - start, end - start))
    }
    let (shown, written) = (Array(drawn.utf16), Array(source.utf16))
    if max(shown.count, written.count) <= maxCompared {
      var (missing, added) = (Set<Int>(), Set<Int>())
      for change in written.difference(from: shown) {
        switch change {
        case .remove(let offset, _, _): missing.insert(offset)
        case .insert(let offset, _, _): added.insert(offset)
        }
      }
      let kept = zip(shown.indices.filter { !missing.contains($0) }, written.indices.filter { !added.contains($0) })
      var mappedStart: Int?
      var mappedEnd = 0
      for (drawnIdx, sourceIdx) in kept {
        if sourceIdx >= start && sourceIdx < end {
          if mappedStart == nil { mappedStart = drawnIdx }
          mappedEnd = drawnIdx + 1
        }
      }
      if let lo = mappedStart, mappedEnd > lo, mappedEnd <= drawnLen {
        return NSRange(location: lo, length: mappedEnd - lo)
      }
    }
    let snippet = (source as NSString).substring(with: NSRange(location: start, length: end - start))
    let found = (drawn as NSString).range(of: snippet)
    if found.location != NSNotFound, found.length > 0 {
      return found
    }
    let fallbackStart = min(start, drawnLen)
    let fallbackEnd = min(drawnLen, end)
    return fallbackEnd > fallbackStart
      ? NSRange(location: fallbackStart, length: fallbackEnd - fallbackStart)
      : nil
  }
}

/// The room of the lines: 17 points of text and 2 between them, about 1.35 of its size, and a block 24 high.
@MainActor
enum NotebookLineSpace {
  static let between: CGFloat = 2
  static let row: CGFloat = 24
  /// Over the first line, and with what is under the last one.
  static let above: CGFloat = 2
  static let around: CGFloat = 7

  static let style: NSParagraphStyle = {
    let style = NSMutableParagraphStyle()
    style.lineSpacing = between
    return style
  }()

  static func spaced(_ text: NSAttributedString) -> NSAttributedString {
    let spaced = NSMutableAttributedString(attributedString: text)
    spaced.addAttribute(.paragraphStyle, value: style, range: NSRange(location: 0, length: spaced.length))
    return spaced
  }
}

/// Laid out from its top, like the row it is in: the state and the question, the answer, then the actions.
private final class NotebookCardView: NSView {
  override var isFlipped: Bool { true }
}

/// Lies over the drawn box of a line. VoiceOver hears the words of the line and whether it is ticked.
@MainActor
final class NotebookTaskButton: NSButton {
  convenience init(_ task: NotebookLineTask, words: String, target: AnyObject, action: Selector) {
    self.init(title: "", target: target, action: action)
    isBordered = false
    isTransparent = true
    setAccessibilityRole(.checkBox)
    setAccessibilityLabel(words.isEmpty ? "To do" : words)
    setAccessibilityValue(NSNumber(value: task.done))
  }
}

/// The mark before a line. A click zooms the line, and a pull drags it: the table follows the mouse from where it went down.
@MainActor
final class NotebookLineMark: NSButton {
  private static let slack: CGFloat = 4
  var onPull: ((NSEvent) -> Void)?

  override func mouseDown(with event: NSEvent) {
    guard isEnabled, let onPull, let window else { return super.mouseDown(with: event) }
    let start = event.locationInWindow
    while let next = window.nextEvent(matching: [.leftMouseDragged, .leftMouseUp]) {
      if next.type == .leftMouseUp { return performClick(nil) }
      let place = next.locationInWindow
      guard hypot(place.x - start.x, place.y - start.y) >= Self.slack else { continue }
      NSApp.postEvent(next, atStart: true)
      return onPull(event)
    }
  }
}

@MainActor
final class NotebookCanvasRow: NSTableCellView {
  private static let countWidth: CGFloat = 28, markWidth: CGFloat = 22
  private static let foldedWidth: CGFloat = 48
  static func sideWidth(_ block: NotebookBlock?, _ mark: NotebookAuthorMark?, hidden: Bool = false) -> CGFloat {
    ((block?.referenceCount ?? 0) > 0 ? countWidth : 0) + (mark == nil ? 0 : markWidth) + (hidden ? foldedWidth : 0)
  }

  private(set) var box: NotebookTaskButton?
  private(set) lazy var count = control("", selector: #selector(openCount))
  private(set) lazy var standing = control("", selector: #selector(openStanding))
  /// Says that an agent wrote in the line. It is made only for such a line.
  private(set) var writer: NSButton?
  var writerRequest: (() -> Void)?
  var standingRequest: (() -> Void)?
  var tickRequest: (() -> Void)?
  var countRequest: (() -> Void)?
  private let selectionHighlight = NSView()
  private(set) lazy var dot = control("", selector: #selector(zoom), as: NotebookLineMark.self)
  private lazy var fold = control("", selector: #selector(toggle))
  private(set) lazy var hiddenLines = control("", selector: #selector(toggle))
  private lazy var chip = control("", selector: #selector(visit))
  private let content = NSTextField(wrappingLabelWithString: "")
  /// Code, a table or an image, for a width.
  private var partsText: ((CGFloat) -> NSAttributedString?)?
  private(set) lazy var partsView = NotebookPartsView()
  private lazy var disclosure = control("", selector: #selector(toggleDiscussion))
  private let inlineCard = NotebookCardView()
  private let prompt = NSTextField(labelWithString: "")
  private let excerpt = NSTextField(wrappingLabelWithString: "")
  private var actionButtons: [NSButton] = []
  private var notesHeight: CGFloat = 0
  private(set) var status: NotebookTaskStatus = .done
  var toggleTask: (() -> Void)?
  var inlineAction: ((String) -> Void)?
  private weak var editing: NSScrollView?
  private var inset: CGFloat = 0
  private var source = ""
  private(set) var configuredBlockID: String?
  private var baseContent = NSAttributedString()
  private var appliedRegionKey = ""
  private let pulseLayer = CALayer()
  var zoomRequest: (() -> Void)?
  var foldRequest: (() -> Void)?
  var visitRequest: (() -> Void)?
  /// The number of the pressed link, and whether it opens beside.
  var linkRequest: ((Int, Bool) -> Void)?
  private var links: [NotebookLink] = []
  private(set) var linkButtons: [NotebookLinkButton] = []
  override var isFlipped: Bool { true }

  var renderedAttributedText: NSAttributedString {
    partsText?(content.frame.width) ?? content.attributedStringValue
  }

  private func control(_ title: String, selector: Selector) -> NSButton { control(title, selector: selector, as: NSButton.self) }

  private func control<Kind: NSButton>(_ title: String, selector: Selector, as kind: Kind.Type) -> Kind {
    let button = kind.init(title: title, target: self, action: selector)
    button.isBordered = false
    button.bezelStyle = .accessoryBarAction
    button.alignment = .left
    button.contentTintColor = NotebookWorkspace.quiet
    button.font = .systemFont(ofSize: 12, weight: .medium)
    return button
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    selectionHighlight.wantsLayer = true
    selectionHighlight.layer?.cornerRadius = 6
    selectionHighlight.isHidden = true
    for view in [selectionHighlight, content, dot, fold, hiddenLines, chip, standing, count] { addSubview(view) }
    content.maximumNumberOfLines = 22
    content.lineBreakMode = .byWordWrapping
    content.isSelectable = false
    standing.isHidden = true
    standing.lineBreakMode = .byTruncatingTail
    count.isHidden = true
    count.alignment = .center
    count.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    dot.alignment = .center
    fold.alignment = .center
    hiddenLines.alignment = .center
    hiddenLines.isHidden = true
    hiddenLines.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
  }

  required init?(coder: NSCoder) { fatalError("Canvas rows are built in code") }

  func show(activity: String?) {
    chip.isHidden = activity == nil
    chip.title = activity ?? ""
    chip.setAccessibilityLabel(activity)
    chip.toolTip = activity
  }

  /// Shows the mark of AUTHORS. True when the text has another width now.
  @discardableResult func show(_ authors: NotebookLineAuthors) -> Bool {
    let was = writer == nil
    writer?.removeFromSuperview()
    writer = authors.mark.map { mark in
      let button = control("", selector: #selector(openWriters))
      button.image = NSImage(systemSymbolName: mark.symbol, accessibilityDescription: nil)?
        .withSymbolConfiguration(.init(pointSize: 8, weight: .regular))
      button.alignment = .center
      button.setAccessibilityLabel(mark.label)
      button.toolTip = mark.label
      addSubview(button)
      return button
    }
    setAccessibilityValue(authors.shown?.spoken)
    needsLayout = true
    return was != (writer == nil)
  }

  func configure(
    block: NotebookBlock?,
    indent: CGFloat,
    hasChildren: Bool,
    folded: String? = nil,
    editor: NSScrollView?,
    activity: String?,
    isZoomed: Bool,
    isOpen: Bool = false,
    isMultiSelected: Bool = false,
    images: NotebookPageImages? = nil,
    authors: NotebookLineAuthors = .init()
  ) {
    inset = indent
    needsDisplay = true
    let question = block?.question == true
    let active = editor != nil
    source = block?.text ?? ""
    configuredBlockID = block?.id
    appliedRegionKey = ""
    links = active ? [] : block?.links ?? []
    linkButtons.forEach { $0.removeFromSuperview() }
    linkButtons = []
    selectionHighlight.isHidden = !isMultiSelected
    selectionHighlight.layer?.backgroundColor =
      isMultiSelected ? NotebookWorkspace.ink.withAlphaComponent(0.13).cgColor : nil
    let glyph =
      isZoomed
      ? "scope"
      : question
        ? "questionmark.circle"
        : block == nil ? "plus" : "circle.fill"
    let image = NSImage(systemSymbolName: glyph, accessibilityDescription: nil)
    dot.image = image?.withSymbolConfiguration(
      NSImage.SymbolConfiguration(
        pointSize: question || isZoomed ? 14 : block == nil ? 11 : 6, weight: .medium))
    dot.contentTintColor =
      question || active || isOpen || isMultiSelected ? NotebookWorkspace.ink : .tertiaryLabelColor
    dot.setAccessibilityLabel(
      block == nil ? "New block" : isZoomed ? "Show whole page" : "Zoom block")
    dot.toolTip = dot.accessibilityLabel()
    fold.isHidden = !hasChildren
    fold.image = NSImage(
      systemSymbolName: folded == nil ? "chevron.down" : "chevron.right",
      accessibilityDescription: nil
    )?.withSymbolConfiguration(.init(pointSize: 9, weight: .semibold))
    fold.setAccessibilityLabel(folded == nil ? "Collapse outline" : "Expand outline")
    hiddenLines.isHidden = folded == nil
    if let folded {
      hiddenLines.title = folded
      let count = String(folded.dropFirst())
      hiddenLines.setAccessibilityLabel("Show \(count) hidden " + (count == "1" ? "block" : "blocks"))
      hiddenLines.toolTip = hiddenLines.accessibilityLabel()
    }
    let holdsParts = !active && block?.parts != nil && images != nil
    partsText = holdsParts ? { NotebookPartsText.drawn(block, images: images, width: $0 - NotebookPartsView.slack, authors: authors.shown) } : nil
    if holdsParts { addSubview(partsView, positioned: .above, relativeTo: content) } else if partsView.superview != nil { partsView.removeFromSuperview() }
    content.isHidden = active || holdsParts
    baseContent = active || holdsParts ? NSAttributedString() : NotebookLineSpace.spaced(NotebookInlineFormatter.attributedString(
      for: block?.text ?? "", links: links, macros: block?.macros ?? [], question: question,
      tint: authors.shown.map { NotebookAuthorTint(authors: $0) }))
    content.attributedStringValue = baseContent
    content.toolTip = NotebookInlineFormatter.refusals(in: content.attributedStringValue)
    content.setAccessibilityLabel(question ? "Question" : "Block")
    let reading = block?.reading ?? ""
    let task = active ? nil : NotebookLineTask(reading)
    let line = task?.words ?? reading
    let shown = active ? line : NotebookLineHeading(line)?.words ?? line
    let words = NotebookInlineFormatter.formulas.spoken(shown, block?.macros ?? [])
    setAccessibilityLabel(words)
    box?.removeFromSuperview()
    box = task.map { NotebookTaskButton($0, words: words, target: self, action: #selector(tick)) }
    if let box { addSubview(box) }
    let references = block?.referenceCount ?? 0
    count.isHidden = references == 0
    count.title = references > 99 ? "99+" : String(references)
    count.setAccessibilityLabel(references == 1 ? "1 reference" : "\(references) references")
    count.toolTip = count.accessibilityLabel()
    standing.isHidden = block?.standing == nil
    standing.title = block?.standing?.label ?? ""
    standing.contentTintColor = block?.standing?.tint
    standing.toolTip = block?.standing?.label
    standing.setAccessibilityLabel(block?.standing?.label)
    chip.contentTintColor = NotebookWorkspace.ink
    show(activity: activity)
    show(authors)
    if let editor {
      editing = editor
      addSubview(editor)
    }
    needsLayout = true
  }

  static func taskHeight(_ task: NotebookTask?, expanded: Bool) -> CGFloat {
    guard expanded, let task else { return 0 }
    return task.answer == nil ? 64 : 112
  }

  private func styleInlineSurface() {
    guard inlineCard.superview === self else { return }
    inlineCard.wantsLayer = true
    inlineCard.layer?.cornerRadius = 8
    inlineCard.layer?.borderWidth = 1
    // A layer keeps the color it is given, so the color is read in the look of this row.
    effectiveAppearance.performAsCurrentDrawingAppearance {
      inlineCard.layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      inlineCard.layer?.borderColor = NSColor.separatorColor.cgColor
    }
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    styleInlineSurface()
    appliedRegionKey = ""
    syncReferencedHighlightsFromWorkspace()
  }

  override func viewDidMoveToSuperview() {
    super.viewDidMoveToSuperview()
    syncReferencedHighlightsFromWorkspace()
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    syncReferencedHighlightsFromWorkspace()
  }

  private func enclosingNotebookWorkspace() -> NotebookWorkspace? {
    var cursor = superview
    while let view = cursor {
      if let workspace = view as? NotebookWorkspace { return workspace }
      cursor = view.superview
    }
    return nil
  }

  func syncReferencedHighlightsFromWorkspace() {
    guard let id = configuredBlockID, let workspace = enclosingNotebookWorkspace() else { return }
    applyReferencedTextRegions(workspace.referencedRegions(forBlockID: id))
  }

  func applyReferencedTextRegions(_ regions: [NotebookTextRegion]) {
    guard !content.isHidden else { return }
    let key = regions.map { "\($0.location):\($0.length)" }.joined(separator: ",")
    guard key != appliedRegionKey else { return }
    appliedRegionKey = key
    guard !regions.isEmpty, baseContent.length > 0 else {
      content.attributedStringValue = baseContent
      return
    }
    let mutable = NSMutableAttributedString(attributedString: baseContent)
    let attrs = NotebookTextRegionHighlight.attributes
    for region in regions {
      guard let range = NotebookDrawnText.drawnRange(
        for: NSRange(location: region.location, length: region.length),
        in: source,
        drawn: mutable.string
      ) else { continue }
      mutable.addAttributes(attrs, range: range)
    }
    content.attributedStringValue = mutable
  }

  func pulseReferencedHighlight() {
    wantsLayer = true
    guard let hostLayer = layer else { return }
    pulseLayer.removeFromSuperlayer()
    pulseLayer.frame = bounds.insetBy(dx: max(0, inset + 4), dy: 1)
    pulseLayer.cornerRadius = 6
    effectiveAppearance.performAsCurrentDrawingAppearance {
      pulseLayer.backgroundColor = NotebookWorkspace.ink.withAlphaComponent(0.24).cgColor
    }
    pulseLayer.opacity = 1
    hostLayer.insertSublayer(pulseLayer, at: 0)
    let fade = CABasicAnimation(keyPath: "opacity")
    fade.fromValue = 1.0
    fade.toValue = 0.0
    fade.duration = 0.65
    fade.fillMode = .forwards
    fade.isRemovedOnCompletion = false
    pulseLayer.add(fade, forKey: "regionPulse")
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.7) { [weak self] in
      self?.pulseLayer.removeFromSuperlayer()
    }
  }

  private func cardButton(_ title: String, actionID: String) -> NSButton {
    let button = NSButton(title: title, target: self, action: #selector(triggerInlineAction(_:)))
    button.bezelStyle = .accessoryBarAction
    button.isBordered = true
    button.font = .systemFont(ofSize: 11, weight: .medium)
    button.identifier = NSUserInterfaceItemIdentifier(actionID)
    button.setAccessibilityLabel(title)
    return button
  }

  func setTask(_ task: NotebookTask, expanded: Bool) {
    notesHeight = Self.taskHeight(task, expanded: expanded)
    status = task.status
    chip.contentTintColor = status.tint
    disclosure.image = NSImage(
      systemSymbolName: expanded ? "chevron.down" : "chevron.right",
      accessibilityDescription: nil
    )?.withSymbolConfiguration(.init(pointSize: 10, weight: .semibold))
    disclosure.contentTintColor = NotebookWorkspace.ink
    disclosure.setAccessibilityLabel(expanded ? "Collapse discussion" : "Expand discussion")
    addSubview(disclosure)
    guard expanded else { return }

    addSubview(inlineCard)
    prompt.stringValue = NotebookInlineFormatter.formulas.plain(task.instruction).replacingOccurrences(of: "\n", with: " ")
    prompt.lineBreakMode = .byTruncatingTail
    prompt.font = .systemFont(ofSize: 12, weight: .medium)
    prompt.textColor = NotebookWorkspace.quiet
    prompt.toolTip = NotebookInlineFormatter.formulas.plain(task.instruction)
    inlineCard.addSubview(prompt)

    if let answer = task.answer {
      excerpt.stringValue = NotebookInlineFormatter.formulas.plain(answer)
      excerpt.font = .systemFont(ofSize: 12)
      excerpt.maximumNumberOfLines = 3
      excerpt.lineBreakMode = .byTruncatingTail
      excerpt.isSelectable = false
      inlineCard.addSubview(excerpt)
    }

    let refTitle =
      (task.referenceCount ?? 0) > 0
      ? "Inspect references (\(task.referenceCount ?? 0))"
      : "Inspect references"
    var specs: [(String, String)] = [(refTitle, "inspect_references"), ("Fork", "fork")]
    if task.proposalID != nil {
      specs.append(("Review proposed edit", "review_edit"))
    }
    specs.append(("Open in Split", "open_split"))
    actionButtons = specs.map { title, id in
      let btn = cardButton(title, actionID: id)
      inlineCard.addSubview(btn)
      return btn
    }
    styleInlineSurface()
  }

  @objc private func toggleDiscussion() { toggleTask?() }

  @objc private func triggerInlineAction(_ sender: NSButton) {
    guard let id = sender.identifier?.rawValue else { return }
    inlineAction?(id)
  }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    // Line up the guides with ancestor disclosures. Deeper levels share the capped indent.
    NotebookWorkspace.quiet.withAlphaComponent(0.22).setFill()
    for x in stride(from: CGFloat(6), to: inset, by: CGFloat(21)) {
      NSRect(x: x, y: 0, width: 1, height: bounds.height).fill()
    }
    if !hiddenLines.isHidden {
      NotebookWorkspace.ink.withAlphaComponent(0.10).setFill()
      NSBezierPath(ovalIn: dot.frame.insetBy(dx: 4, dy: 4)).fill()
      NSBezierPath(roundedRect: hiddenLines.frame, xRadius: 8, yRadius: 8).fill()
    }
  }

  override func layout() {
    super.layout()
    syncReferencedHighlightsFromWorkspace()
    let x = inset + 33
    let width = max(0, bounds.width - x - 8)
    let markWidth = writer == nil ? 0 : Self.markWidth
    let foldWidth = hiddenLines.isHidden ? 0 : Self.foldedWidth
    let textWidth = max(0, width - (count.isHidden ? 0 : Self.countWidth) - markWidth - foldWidth)
    let footer: CGFloat = chip.isHidden && standing.isHidden ? 0 : 25 + notesHeight
    selectionHighlight.frame = NSRect(
      x: max(0, inset + 4), y: 1, width: max(0, bounds.width - inset - 10),
      height: max(0, bounds.height - 2))
    let parts = partsText?(textWidth).map { NotebookRowLines($0, width: textWidth) }
    let shown = content.attributedStringValue
    let lines = parts ?? (shown.containsAttachments || !links.isEmpty ? NotebookRowLines(shown, width: textWidth) : nil)
    let drop = shown.containsAttachments ? max(0, (lines?.drop ?? 0) - (box == nil ? 0 : NotebookLineTask.sink)) : 0
    fold.frame = NSRect(x: inset, y: 1 + drop, width: 13, height: 22)
    dot.frame = NSRect(x: inset + 10, y: drop, width: 24, height: 24)
    box?.frame = NSRect(x: x - 2, y: drop, width: 24, height: 24)
    if !hiddenLines.isHidden {
      hiddenLines.frame = NSRect(x: x + textWidth + 3, y: 3 + drop, width: foldWidth - 6, height: 18)
    }
    count.frame = NSRect(x: x + textWidth + foldWidth, y: drop, width: Self.countWidth, height: 24)
    writer?.frame = NSRect(x: x + width - markWidth, y: drop, width: markWidth, height: 24)
    content.frame = NSRect(x: x, y: NotebookLineSpace.above, width: textWidth,
      height: max(0, bounds.height - NotebookLineSpace.above - 1 - footer))
    if let parts {
      partsView.frame = content.frame
      partsView.lines = parts
    }
    placeLinks(lines?.links ?? [])
    if let editing, editing.superview === self {
      editing.frame = NSRect(
        x: x - 3, y: 1, width: textWidth + 6, height: max(0, bounds.height - 1 - footer))
    }
    let baseline = bounds.height - 26 - notesHeight
    let label = standing.isHidden ? 0 : min(chip.isHidden ? width : width * 0.6, ceil(standing.fittingSize.width))
    standing.frame = NSRect(x: x, y: baseline, width: label, height: 24)
    let chipX = label == 0 ? 0 : label + 12
    chip.frame = NSRect(x: x + chipX, y: baseline, width: max(0, width - chipX), height: 24)
    if toggleTask != nil {
      disclosure.frame = NSRect(x: x - 24, y: baseline, width: 24, height: 24)
      if notesHeight > 0 && inlineCard.superview === self {
        let cardHeight = max(0, notesHeight - 4)
        inlineCard.frame = NSRect(x: x, y: baseline + 24, width: width, height: cardHeight)
        let innerWidth = max(0, width - 16)
        prompt.frame = NSRect(x: 8, y: 6, width: innerWidth, height: 18)
        let hasAnswer = excerpt.superview === inlineCard
        if hasAnswer {
          excerpt.frame = NSRect(x: 8, y: 27, width: innerWidth, height: 46)
        }
        let btnY = hasAnswer ? 76.0 : 30.0
        var btnX: CGFloat = 8
        for btn in actionButtons {
          let btnW = min(max(0, width - 8 - btnX), ceil(btn.fittingSize.width) + 8)
          btn.frame = NSRect(x: btnX, y: btnY, width: btnW, height: 24)
          btnX += btnW + 6
        }
      }
    }
  }

  /// The place in the block's own text under POINT. What is drawn has no marks and shows links by name.
  func caret(at point: NSPoint) -> Int? {
    guard !content.isHidden || partsText != nil, content.frame.width > 0 else { return nil }
    let drawn = renderedAttributedText
    let index = NotebookRowLines(drawn, width: content.frame.width)
      .index(at: NSPoint(x: point.x - content.frame.minX, y: point.y - content.frame.minY))
    return NotebookDrawnText.place(index, in: drawn.string, of: source)
  }

  private func placeLinks(_ places: [(number: Int, place: NSRect)]) {
    let seen = places.filter { links.indices.contains($0.number) && $0.place.midY <= content.frame.height }
    if seen.map(\.number) != linkButtons.map(\.tag) {
      linkButtons.forEach { $0.removeFromSuperview() }
      linkButtons = seen.map { NotebookLinkButton(links[$0.number], number: $0.number, target: self, action: #selector(follow(_:))) }
      linkButtons.forEach(addSubview)
    }
    for (button, link) in zip(linkButtons, seen) {
      button.frame = link.place.offsetBy(dx: content.frame.minX, dy: content.frame.minY)
    }
  }

  @objc private func follow(_ sender: NSButton) {
    linkRequest?(sender.tag, NSApp.currentEvent?.modifierFlags.contains(.shift) == true)
  }

  @objc private func tick() { tickRequest?() }
  @objc private func openStanding() { standingRequest?() }
  @objc private func openCount() { countRequest?() }
  @objc private func openWriters() { writerRequest?() }
  @objc private func zoom() { zoomRequest?() }
  @objc private func toggle() { foldRequest?() }
  @objc private func visit() { visitRequest?() }
}

@MainActor
extension NotebookWorkspace {
  /// Turns the box of the line the person SAW, as one step that undo takes back. The words are those of the line now.
  func tick(_ seen: NotebookBlock) {
    guard !busy, let box = NotebookLineTask(seen.text) else { return }
    guard let now = response?.blocks.first(where: { $0.id == seen.id })?.text, NotebookLineTask(now)?.done == box.done,
      let text = NotebookLineTask.turned(now)
    else { changedMeanwhile(); return }
    saving.stretch = nil
    saving.redo = { [weak self] in self?.tick(seen) }
    request("edit", pageID: state.pageID, blockID: seen.id, text: text)
  }
}

@MainActor
final class NotebookPageRow: NSTableCellView {
  private let title = NSTextField(labelWithString: "")
  private let icon = NSImageView()
  init(page: NotebookPage) {
    super.init(frame: .zero)
    title.stringValue = NotebookDay.shown(page.title, .short)
    title.font = .systemFont(ofSize: 13, weight: .medium)
    title.lineBreakMode = .byTruncatingTail
    let daily = NotebookDay.date(page.title) != nil
    icon.image = NSImage(
      systemSymbolName: daily ? "calendar" : "doc.text", accessibilityDescription: nil)
    icon.contentTintColor = NotebookWorkspace.quiet
    addSubview(icon)
    addSubview(title)
    setAccessibilityLabel(NotebookDay.shown(page.title, .long))
  }
  required init?(coder: NSCoder) { fatalError("Page rows are built in code") }
  override func layout() {
    super.layout()
    icon.frame = NSRect(x: 4, y: bounds.midY - 7, width: 15, height: 15)
    title.frame = NSRect(x: 27, y: bounds.midY - 9, width: max(0, bounds.width - 32), height: 18)
  }
}

// Native buttons own the click. A selectable wrapping label otherwise starts
// field editing and swallows both navigation and Shift-click.
@MainActor
final class NotebookResultRow: NSTableCellView {
  private let open = NSButton()
  private let beside = NSButton()
  var activate: ((Bool) -> Void)?

  init(match: NotebookMatch) {
    super.init(frame: .zero)
    let name = NotebookDay.shown(match.title, .long)
    for button in [open, beside] {
      button.isBordered = false
      button.bezelStyle = .accessoryBarAction
      button.target = self
      button.action = #selector(visit(_:))
      addSubview(button)
    }
    let title = NSMutableAttributedString(
      string: name,
      attributes: [
        .font: NSFont.systemFont(ofSize: 13, weight: .semibold),
        .foregroundColor: NotebookWorkspace.ink,
      ])
    if match.excerpt != match.title {
      title.append(NSAttributedString(string: "\n"))
      title.append(NotebookInlineFormatter.listed(match.excerpt))
    }
    open.attributedTitle = title
    open.alignment = .left
    open.lineBreakMode = .byTruncatingTail
    let task = NotebookLineTask(match.excerpt)
    let excerpt = task.map { ($0.done ? "Done · " : "To do · ") + $0.words } ?? match.excerpt
    open.setAccessibilityLabel(name + " · " + NotebookInlineFormatter.formulas.spoken(excerpt, []))
    open.toolTip = NotebookInlineFormatter.formulas.plain(excerpt)
    beside.image = NSImage(
      systemSymbolName: "rectangle.split.2x1", accessibilityDescription: nil)
    beside.contentTintColor = NotebookWorkspace.quiet
    beside.setAccessibilityLabel("Open beside · " + name)
    beside.toolTip = "Open beside"
    beside.isHidden = match.state != nil || match.pageID.isEmpty
  }

  required init?(coder: NSCoder) { fatalError("Search results are built in code") }

  override func layout() {
    super.layout()
    open.frame = NSRect(
      x: 8, y: 2, width: max(0, bounds.width - 54), height: max(0, bounds.height - 4))
    beside.frame = NSRect(
      x: bounds.width - 36, y: (bounds.height - 28) / 2, width: 28, height: 28)
  }

  @objc private func visit(_ sender: NSButton) {
    activate?(sender === beside || NSApp.currentEvent?.modifierFlags.contains(.shift) == true)
  }
}
