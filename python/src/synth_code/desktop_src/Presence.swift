import AppKit

@MainActor
enum Ink {
  static func color(_ rgb: Int, _ alpha: CGFloat = 1) -> NSColor {
    NSColor(
      srgbRed: CGFloat((rgb >> 16) & 255) / 255,
      green: CGFloat((rgb >> 8) & 255) / 255, blue: CGFloat(rgb & 255) / 255, alpha: alpha)
  }

  static let paper = color(0xf7f7f8)
  static let lavender = color(0xd4d4d9)
  static let muted = color(0xacacb2)
  static let mint = color(0x95dfc6)
  static let coral = color(0xff908b)
  static var contrast: Bool { NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast }
  static var motion: Bool { !NSWorkspace.shared.accessibilityDisplayShouldReduceMotion }

  static func line(_ path: NSBezierPath, _ color: NSColor, _ width: CGFloat = 1) {
    color.setStroke()
    path.lineWidth = width
    path.stroke()
  }

  static func fill(_ path: NSBezierPath, _ color: NSColor) {
    color.setFill()
    path.fill()
  }
}

/// The window stays transparent beyond the capsule, including its corners.
@MainActor
final class PillSurface: NSView {
  override var isFlipped: Bool { true }

  override func draw(_ dirtyRect: NSRect) {
    let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let radius = min(rect.height / 2, 24)
    let path = NSBezierPath(roundedRect: rect, xRadius: radius, yRadius: radius)
    NSGradient(starting: Ink.color(0x272729), ending: Ink.color(0x202022))?
      .draw(in: path, angle: 90)
    Ink.line(path, Ink.color(0xffffff, Ink.contrast ? 0.65 : 0.15), 0.85)
  }
}

/// Visible only while the user is dictating. Retain five scalar peaks, no audio.
@MainActor
final class VoiceMeter: NSView {
  private var peaks = [CGFloat](repeating: 0, count: 5)

  func reset() {
    peaks = [CGFloat](repeating: 0, count: 5)
    needsDisplay = true
  }

  func sample(_ level: CGFloat) {
    guard !isHidden, Ink.motion else { return }
    peaks.removeFirst()
    peaks.append(max(0, min(1, level)))
    needsDisplay = true
  }

  override func draw(_ dirtyRect: NSRect) {
    for (n, peak) in peaks.enumerated() {
      let height = Ink.motion ? 4 + 14 * peak : [5, 9, 13, 9, 5][n]
      let rect = NSRect(
        x: 1 + CGFloat(n) * 4, y: bounds.midY - height / 2, width: 2, height: height)
      Ink.fill(NSBezierPath(roundedRect: rect, xRadius: 1, yRadius: 1), Ink.paper)
    }
  }
}
