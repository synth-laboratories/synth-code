import AppKit

@MainActor
final class NotebookTreeRows: NSView {
  override var isFlipped: Bool { true }
}

/// Keep a single accessible hit target. The title yields space to a changing state or shortcut.
@MainActor
final class NotebookThreadCell: NSButtonCell {
  var detail = ""
  var isShortcut = false

  override func drawInterior(withFrame frame: NSRect, in controlView: NSView) {
    let font = NSFont.systemFont(ofSize: isShortcut ? 11 : 10.5, weight: isShortcut ? .regular : .medium)
    let color: NSColor
    switch detail {
    case "Failed": color = .systemRed
    case "Working", "Review", "Unread": color = NotebookWorkspace.ink
    default: color = NotebookWorkspace.quiet
    }
    let text = NSAttributedString(string: detail, attributes: [.font: font, .foregroundColor: color])
    let w = ceil(text.size().width)
    let reserve = w + (isShortcut ? 13 : 22)
    guard !detail.isEmpty, frame.width - reserve >= (isShortcut ? 130 : 86) else {
      return super.drawInterior(withFrame: frame, in: controlView)
    }
    var leading = frame
    leading.size.width -= reserve
    super.drawInterior(withFrame: leading, in: controlView)
    let right = frame.maxX - (isShortcut ? 3 : 8)
    if !isShortcut {
      color.withAlphaComponent(0.09).setFill()
      let rect = NSRect(x: right - w - 5, y: floor(frame.midY - 9), width: w + 10, height: 18)
      NSBezierPath(roundedRect: rect, xRadius: 5, yRadius: 5).fill()
    }
    text.draw(at: NSPoint(x: right - w, y: floor(frame.midY - text.size().height / 2)))
  }
}

@MainActor
final class NotebookTreeButton: NotebookPlainButton {
  var onKey: ((UInt16) -> Bool)?
  var isSelectedRow = false
  private var isHovered = false
  override var acceptsFirstResponder: Bool { true }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(
      rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow, .inVisibleRect],
      owner: self, userInfo: nil))
  }

  private func refreshHover() {
    guard !isSelectedRow else { layer?.backgroundColor = nil; return }
    wantsLayer = true
    layer?.cornerRadius = 6
    guard isHovered else { layer?.backgroundColor = nil; return }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = (dark
        ? NSColor(calibratedWhite: 1.0, alpha: 0.06)
        : NSColor(calibratedWhite: 0.0, alpha: 0.045)).cgColor
    }
  }

  override func mouseEntered(with event: NSEvent) {
    isHovered = true
    refreshHover()
  }

  override func mouseExited(with event: NSEvent) {
    isHovered = false
    refreshHover()
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    refreshHover()
  }

  override func keyDown(with event: NSEvent) {
    if event.modifierFlags.intersection([.command,.option,.control]).isEmpty,
      onKey?(event.keyCode) == true { return }
    super.keyDown(with:event)
  }
}

/// Symbols differ in width. Each one stands in the middle of one column, so the names start at one line.
@MainActor
enum NotebookTreeSymbol {
  private static var templates = [String: NSImage]()
  static let column = NSSize(width:18,height:18)

  static func image(_ name: String) -> NSImage? {
    if let cached = templates[name] { return cached }
    guard let symbol = NSImage(systemSymbolName:name,accessibilityDescription:nil)?
      .withSymbolConfiguration(.init(pointSize:12,weight:.regular)) else { return nil }
    let image = NSImage(size:column,flipped:false) { box in
      symbol.draw(in:NSRect(x:box.midX-symbol.size.width/2,y:box.midY-symbol.size.height/2,
        width:symbol.size.width,height:symbol.size.height))
      return true
    }
    image.isTemplate = true
    if templates.count < 64 { templates[name] = image }
    return image
  }
}
