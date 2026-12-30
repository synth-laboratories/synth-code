#if SYNTH_NOTEBOOK
import AppKit

/// A map is available only when both arms contain actual binary observations. Its
/// buckets and order are independent of table filters, selection and exclusions.
struct NotebookPairOutcomes {
  enum Bucket: Int, CaseIterable { case both, candidate, baseline, neither }
  let source: EvidenceSource
  let ids: [String]
  let values: [Bucket]
  let counts: [Int]

  init?(_ sample: EvidenceSample) {
    var values = [Bucket]()
    var counts = Array(repeating: 0, count: Bucket.allCases.count)
    for row in sample.rows {
      let outcome: Bucket
      switch (row.baseline, row.candidate) {
      case (1, 1): outcome = .both
      case (0, 1): outcome = .candidate
      case (1, 0): outcome = .baseline
      case (0, 0): outcome = .neither
      default: return nil
      }
      values.append(outcome)
      counts[outcome.rawValue] += 1
    }
    guard counts[Bucket.candidate.rawValue] == sample.source.higher,
          counts[Bucket.baseline.rawValue] == sample.source.lower,
          counts.reduce(0, +) == sample.source.count else { return nil }
    source = sample.source
    ids = sample.rows.map(\.id)
    self.values = values
    self.counts = counts
  }

  func label(_ bucket: Bucket) -> String {
    switch bucket {
    case .both: "Both"
    case .candidate: source.candidate
    case .baseline: source.baseline
    case .neither: "Neither"
    }
  }

  func detail(_ index: Int, excluding excluded: Set<String>) -> String {
    guard ids.indices.contains(index) else { return "" }
    let value = values[index]
    let only = value == .candidate || value == .baseline ? " only" : ""
    let omitted = excluded.contains(ids[index]) ? " · Excluded" : ""
    return "Pair \(ids[index]) · \(label(value))\(only)\(omitted)"
  }

  struct Geometry {
    let count, columns: Int
    let width, pitch: CGFloat
    var height: CGFloat { CGFloat((count + columns - 1) / columns) * pitch }

    init(width: CGFloat, count: Int) {
      precondition(width.isFinite && width >= 0 && (2...1024).contains(count))
      self.count = count
      columns = max(1, min(24, Int(min(width, 608) / 18)))
      self.width = max(1, width / CGFloat(columns))
      pitch = min(24, self.width)
    }

    func cell(_ index: Int) -> NSRect {
      NSRect(x: CGFloat(index % columns) * width, y: CGFloat(index / columns) * pitch, width: width, height: pitch)
    }

    func index(_ point: NSPoint) -> Int? {
      guard point.x >= 0, point.x < width * CGFloat(columns), point.y >= 0, point.y < height else { return nil }
      let index = Int(point.y / pitch) * columns + Int(point.x / width)
      return index < count ? index : nil
    }
  }
}

@MainActor
private final class NotebookOutcomeGrid: NSView {
  var model: NotebookPairOutcomes?
  var selected: Int?
  var exclusions = Set<String>()
  var choose: ((String) -> Void)?
  override var acceptsFirstResponder: Bool { true }
  override var isFlipped: Bool { true }
  override var focusRingMaskBounds: NSRect { visibleRect }
  override func drawFocusRingMask() { visibleRect.fill() }

  private var geometry: NotebookPairOutcomes.Geometry? {
    guard let model else { return nil }
    return .init(width: bounds.width, count: model.ids.count)
  }

  func reveal() {
    guard let selected, let geometry else { return }
    scrollToVisible(geometry.cell(selected))
  }

  private func activate(_ index: Int) {
    guard let model, model.ids.indices.contains(index) else { return }
    choose?(model.ids[index])
    reveal()
    NSAccessibility.post(element: self, notification: .valueChanged)
  }

  override func mouseDown(with event: NSEvent) {
    let point = convert(event.locationInWindow, from: nil)
    guard let index = geometry?.index(point) else { return }
    window?.makeFirstResponder(self)
    activate(index)
  }

  override func keyDown(with event: NSEvent) {
    guard let geometry, event.modifierFlags.intersection([.command, .control, .option]).isEmpty else {
      super.keyDown(with: event)
      return
    }
    let step: Int
    switch event.keyCode {
    case 123: step = -1
    case 124: step = 1
    case 125: step = geometry.columns
    case 126: step = -geometry.columns
    case 115: activate(0); return
    case 119: activate(geometry.count - 1); return
    case 36, 49: step = 0
    default: super.keyDown(with: event); return
    }
    let next = selected.map { $0 + step } ?? 0
    activate(max(0, min(geometry.count - 1, next)))
  }

  override func draw(_ rect: NSRect) {
    guard let model, let geometry else { return }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    let inks = NotebookPairMatrix.colors(dark: dark)
    let shapes = NSWorkspace.shared.accessibilityDisplayShouldDifferentiateWithoutColor
      || NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast
    for index in model.ids.indices {
      let cell = geometry.cell(index)
      guard cell.intersects(rect) else { continue }
      let box = cell.insetBy(dx: 2.4, dy: 2.4)
      let value = model.values[index]
      inks[value.rawValue].setFill()
      NSBezierPath(roundedRect: box, xRadius: 3, yRadius: 3).fill()
      if shapes {
        let mark = ["+", "▲", "▼", "–"][value.rawValue] as NSString
        let style: [NSAttributedString.Key: Any] = [
          .foregroundColor: dark == (value == .candidate || value == .baseline) ? NSColor.black : NSColor.white,
          .font: NSFont.systemFont(ofSize: 10, weight: .bold)
        ]
        let size = mark.size(withAttributes: style)
        mark.draw(at: NSPoint(x: box.midX - size.width / 2, y: box.midY - size.height / 2), withAttributes: style)
      }
      NotebookWorkspace.text.setStroke()
      if exclusions.contains(model.ids[index]) {
        let slash = NSBezierPath()
        slash.move(to: NSPoint(x: box.minX, y: box.maxY))
        slash.line(to: NSPoint(x: box.maxX, y: box.minY))
        slash.lineWidth = 2
        slash.stroke()
      }
      if index == selected {
        let ring = NSBezierPath(roundedRect: cell.insetBy(dx: 1, dy: 1), xRadius: 4, yRadius: 4)
        ring.lineWidth = 1.5
        ring.stroke()
      }
    }
  }
}

@MainActor
final class NotebookPairMatrix: NSView {
  private let header = NSTextField(labelWithString: "Paired outcomes")
  private let detail = NSTextField(labelWithString: "")
  private let grid = NotebookOutcomeGrid()
  private let viewport = NSScrollView()
  private let labels = NotebookPairOutcomes.Bucket.allCases.map { _ in NSTextField(labelWithString: "") }
  private let keys = NotebookPairOutcomes.Bucket.allCases.map { _ in NSView() }
  private lazy var attach: Button = Button("Attach selection") { [weak self] in self?.onAttach?() }
  var onAttach: (() -> Void)?
  var allowAttachment = true { didSet { attach.isEnabled = allowAttachment } }
  var onChoose: ((String) -> Void)? { didSet { grid.choose = onChoose } }
  override var isFlipped: Bool { true }

  static func colors(dark: Bool) -> [NSColor] {
    let values: [UInt32] = dark ? [0x467D70, 0x88D6BF, 0xB6A9EC, 0x393F45] : [0x95BEAC, 0x126452, 0x897CB7, 0xDFE3DE]
    return values.map(NotebookPalette.color)
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    header.font = .systemFont(ofSize: 14, weight: .semibold)
    detail.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    detail.lineBreakMode = .byTruncatingTail
    grid.focusRingType = .exterior
    grid.setAccessibilityElement(true)
    grid.setAccessibilityRole(.group)
    grid.setAccessibilityLabel("Paired outcomes")
    grid.setAccessibilityIdentifier("research.outcomes")
    viewport.drawsBackground = false
    viewport.hasVerticalScroller = true
    viewport.autohidesScrollers = true
    viewport.documentView = grid
    for view in [header, detail, viewport, attach] as [NSView] { addSubview(view) }
    for (label, key) in zip(labels, keys) {
      key.wantsLayer = true
      key.layer?.cornerRadius = 4
      label.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
      label.lineBreakMode = .byTruncatingTail
      addSubview(key)
      addSubview(label)
    }
    isHidden = true
  }
  required init?(coder: NSCoder) { nil }

  func clear() {
    isHidden = true
    grid.model = nil
    grid.selected = nil
    grid.exclusions = []
    grid.setAccessibilityValue("")
    detail.stringValue = ""
    detail.toolTip = nil
    for label in labels { label.stringValue = ""; label.toolTip = nil }
  }

  func show(_ sample: EvidenceSample, draft: EvidenceDraft) {
    if grid.model?.source != sample.source { grid.model = NotebookPairOutcomes(sample) }
    guard let model = grid.model else { clear(); return }
    for bucket in NotebookPairOutcomes.Bucket.allCases {
      let field = labels[bucket.rawValue]
      field.stringValue = "\(model.label(bucket)) \(model.counts[bucket.rawValue])"
      field.toolTip = field.stringValue
    }
    let legend = labels.map(\.stringValue).joined(separator: ", ")
    header.toolTip = "\(model.ids.count) original pairs · " + legend
    grid.setAccessibilityHelp(header.toolTip)
    update(draft)
    needsLayout = true
  }

  func update(_ draft: EvidenceDraft) {
    guard let model = grid.model, model.source == draft.source else { return }
    grid.exclusions = draft.excluded
    grid.selected = draft.selected.flatMap { model.ids.firstIndex(of: $0) }
    let count = model.source.higher + model.source.lower
    let word = count == 1 ? "pair differs" : "pairs differ"
    detail.stringValue = grid.selected.map { model.detail($0, excluding: draft.excluded) } ?? "\(count) \(word)"
    detail.toolTip = detail.stringValue
    grid.setAccessibilityValue(detail.stringValue)
    grid.needsDisplay = true
    grid.reveal()
    attach.isHidden = grid.selected == nil || onAttach == nil
    needsLayout = true
  }

  private func legendHeight(_ width: CGFloat) -> CGFloat { width < 435 ? 46 : 24 }

  func fittedHeight(_ width: CGFloat, available: CGFloat) -> CGFloat {
    guard let model = grid.model, width >= 320 else { return 0 }
    let overhead = 72 + legendHeight(width)
    let room = available - overhead - 105
    guard room >= 86 else { return 0 }
    let gridHeight = NotebookPairOutcomes.Geometry(width: width, count: model.values.count).height
    return overhead + min(224, room, gridHeight + 2)
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    grid.needsDisplay = true
    needsLayout = true
  }

  override func layout() {
    super.layout()
    guard let model = grid.model, bounds.width >= 320, bounds.height > 0 else { return }
    let width = bounds.width
    header.frame = NSRect(x: 2, y: 0, width: width - 4, height: 22)
    let legend = legendHeight(width)
    let mapHeight = max(0, bounds.height - 72 - legend)
    viewport.frame = NSRect(x: 0, y: 24, width: width, height: mapHeight)
    let inner = max(1, viewport.contentSize.width)
    let geometry = NotebookPairOutcomes.Geometry(width: inner, count: model.values.count)
    let size = NSSize(width: inner, height: geometry.height)
    if grid.frame.size != size {
      grid.setFrameSize(size)
      grid.reveal()
    }
    let night = effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
    let colors = Self.colors(dark: night)
    let columns = width < 435 ? 2 : 4
    let slot = width / CGFloat(columns)
    for index in labels.indices {
      let x = 3 + CGFloat(index % columns) * slot
      let y = 29 + mapHeight + CGFloat(index / columns) * 22
      labels[index].frame = NSRect(x: x + 15, y: y, width: slot - 19, height: 20)
      keys[index].frame = NSRect(x: x, y: y + 4, width: 9, height: 9)
      keys[index].layer?.backgroundColor = colors[index].cgColor
    }
    detail.frame = NSRect(x: 2, y: bounds.height - 32, width: width - (attach.isHidden ? 4 : 158), height: 22)
    attach.frame = NSRect(x: width - 149, y: bounds.height - 39, width: 149, height: 32)
  }
}
#endif
