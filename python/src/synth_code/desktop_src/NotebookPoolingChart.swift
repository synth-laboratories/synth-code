#if SYNTH_NOTEBOOK
import AppKit

/// Expected benefit is affine in correlation for each fixed weight. The endpoints,
/// pointer, accessible value and quoted result all use the same trial.
@MainActor
final class NotebookPoolingChart: NSView {
  override var isFlipped: Bool { true }
  private(set) var trial = PoolingTrial()
  var onChange: ((Int) -> Void)?
  private let left: CGFloat = 42
  private let right: CGFloat = 12

  func show(_ trial: PoolingTrial) {
    guard trial.valid else { return }
    self.trial = trial
    setAccessibilityElement(true)
    setAccessibilityRole(.image)
    setAccessibilityIdentifier("pooling.benefit")
    setAccessibilityLabel("Benefit by correlation")
    let start = PoolingTrial(correlation: -100, weight: trial.weight)
    let range = String(format: "From %.1f%% at −1 to 0%% at +1", 100 * start.benefit)
    setAccessibilityValue(range + " · " + trial.report)
    toolTip = trial.report
    needsDisplay = true
  }

  var plot: NSRect {
    NSRect(x: left, y: 12, width: max(1, bounds.width - left - right), height: max(1, bounds.height - 40))
  }

  func point(for trial: PoolingTrial) -> NSPoint {
    let box = plot
    return NSPoint(x: box.minX + box.width * CGFloat(trial.correlation + 100) / 200,
                   y: box.maxY - box.height * CGFloat(trial.benefit))
  }

  private func follow(_ event: NSEvent) {
    let x = convert(event.locationInWindow, from: nil).x
    let share = min(1, max(0, (x - plot.minX) / plot.width))
    onChange?(Int((share * 200).rounded()) - 100)
  }

  override func mouseDown(with event: NSEvent) { follow(event) }
  override func mouseDragged(with event: NSEvent) { follow(event) }

  override func draw(_ dirtyRect: NSRect) {
    guard bounds.width >= 120, bounds.height >= 80 else { return }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    let accent = studioPalette.accent(dark)
    let contrast = NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast
    let quiet = contrast ? NSColor.labelColor : NotebookWorkspace.quiet
    let text: [NSAttributedString.Key: Any] = [
      .foregroundColor: quiet, .font: NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
    ]
    let box = plot
    let start = point(for: PoolingTrial(correlation: -100, weight: trial.weight))
    let end = point(for: PoolingTrial(correlation: 100, weight: trial.weight))
    let selected = point(for: trial)
    let area = NSBezierPath()
    area.move(to: NSPoint(x: box.minX, y: box.maxY))
    area.line(to: start)
    area.line(to: end)
    area.close()
    accent.withAlphaComponent(dark ? 0.18 : 0.10).setFill()
    area.fill()
    for step in 0...4 {
      let y = box.maxY - CGFloat(step) * box.height / 4
      let word = "\(step * 25)%" as NSString
      let size = word.size(withAttributes: text)
      word.draw(at: NSPoint(x: box.minX - 9 - size.width, y: y - size.height / 2), withAttributes: text)
      (contrast ? quiet : NotebookChrome.rule(dark)).setFill()
      NSRect(x: box.minX, y: floor(y), width: box.width, height: 1).fill()
    }
    for (index, label) in ["−1", "0", "+1"].enumerated() {
      let word = label as NSString
      let x = box.minX + box.width * CGFloat(index) / 2
      word.draw(at: NSPoint(x: x - word.size(withAttributes: text).width / 2, y: box.maxY + 8), withAttributes: text)
    }
    accent.withAlphaComponent(contrast ? 1 : 0.48).setFill()
    NSRect(x: floor(selected.x), y: box.minY, width: 1, height: box.height).fill()
    accent.set()
    let line = NSBezierPath()
    line.lineWidth = contrast ? 4 : 2.5
    line.lineCapStyle = .round
    line.move(to: start)
    line.line(to: end)
    line.stroke()
    NSBezierPath(ovalIn: NSRect(x: selected.x - 8, y: selected.y - 8, width: 16, height: 16)).fill()
    studioPalette.paper(dark).setFill()
    NSBezierPath(ovalIn: NSRect(x: selected.x - 3, y: selected.y - 3, width: 6, height: 6)).fill()
  }
}

/// Keyboard-focusable assumptions, intermediate result and conclusion of the local calculation.
@MainActor
final class NotebookPoolingProof: NSView {
  typealias Claim = PoolingTrial.Claim
  override var isFlipped: Bool { true }
  private(set) var selected = Claim.conclusion
  private var model = PoolingTrial()
  var onSelect: ((Claim) -> Void)?
  private var nodes = [Button]()

  override init(frame: NSRect) {
    super.init(frame: frame)
    for claim in Claim.allCases {
      let button = Button("") { [weak self] in self?.onSelect?(claim) }
      button.isBordered = false
      button.setAccessibilityIdentifier("proof." + claim.rawValue)
      button.focusRingType = .exterior
      nodes.append(button)
      addSubview(button)
    }
  }
  required init?(coder: NSCoder) { nil }

  func show(_ trial: PoolingTrial, selected: Claim) {
    self.selected = selected
    model = trial
    for (claim, node) in zip(Claim.allCases, nodes) {
      node.title = claim.rawValue + "   " + trial.title(claim)
      node.setAccessibilityLabel(node.title + (selected == claim ? " · Selected" : ""))
      node.font = .systemFont(ofSize: 13, weight: selected == claim ? .semibold : .regular)
      node.toolTip = trial.detail(claim)
    }
    needsLayout = true
    needsDisplay = true
  }

  override func layout() {
    super.layout()
    let w = max(1, bounds.width - 4)
    let gap: CGFloat = w >= 380 ? 30 : 10
    let half = floor((w - gap) / 2)
    let stem = min(300, w)
    let x = floor((bounds.width - stem) / 2)
    nodes[0].frame = NSRect(x: 2, y: 3, width: max(1, half), height: 54)
    nodes[1].frame = NSRect(x: 2 + half + gap, y: 3, width: max(1, half), height: 54)
    nodes[2].frame = NSRect(x: x, y: 107, width: stem, height: 54)
    nodes[3].frame = NSRect(x: x, y: 202, width: stem, height: 54)
    for (index, node) in nodes.enumerated() {
      let claim = Claim.allCases[index]
      let short = index <= 1 && half < 165
      let title = claim.rawValue + (short ? "\n" : "   ") + model.title(claim)
      let font = NSFont.systemFont(ofSize: short ? 12 : 13, weight: selected == claim ? .semibold : .regular)
      if node.title != title { node.title = title }
      if node.font != font { node.font = font }
    }
    needsDisplay = true
  }

  override func draw(_ dirtyRect: NSRect) {
    guard bounds.width >= 140 else { return }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    let accent = studioPalette.accent(dark)
    let contrast = NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast
    let lines = NSBezierPath()
    for node in nodes.prefix(2) {
      let left = node.frame.midX
      lines.move(to: NSPoint(x: left, y: node.frame.maxY))
      lines.line(to: NSPoint(x: left, y: 82))
      lines.line(to: NSPoint(x: nodes[2].frame.midX, y: 82))
    }
    lines.move(to: NSPoint(x: nodes[2].frame.midX, y: 82))
    lines.line(to: NSPoint(x: nodes[2].frame.midX, y: nodes[3].frame.minY))
    lines.lineWidth = contrast ? 2 : 1.25
    accent.withAlphaComponent(contrast ? 1 : 0.6).setStroke()
    lines.stroke()
    for (claim, node) in zip(Claim.allCases, nodes) {
      let box = NSBezierPath(roundedRect: node.frame, xRadius: 9, yRadius: 9)
      studioPalette.paper(dark).setFill()
      box.fill()
      if claim == selected {
        accent.withAlphaComponent(0.09).setFill()
        box.fill()
      }
      (claim == selected || contrast ? accent : NotebookChrome.rule(dark)).setStroke()
      box.lineWidth = claim == selected ? 2.5 : 1
      box.stroke()
    }
  }
}
#endif
