import Foundation

/// Surface Graph measures all four coordinates against the visible display.
/// PanelLayout positions the window within the travel left after sizing it.
struct PanelBounds: Decodable, Equatable, Sendable {
  let x: Double
  let y: Double
  let w: Double
  let h: Double

  func layout(in area: CGRect, display: String, minimum: CGSize) -> PanelLayout? {
    guard x.isFinite, y.isFinite, w.isFinite, h.isFinite,
      w > 0, h > 0, x >= 0, y >= 0, x + w <= 1, y + h <= 1
    else { return nil }
    let width = max(minimum.width, (area.width * w).rounded())
    let height = max(minimum.height, (area.height * h).rounded())
    return PanelLayout(
      display: display, area: area, preferred: CGSize(width: width, height: height),
      x: (area.width * x).rounded() / max(1, area.width - width),
      y: (area.height * y).rounded() / max(1, area.height - height))
  }
}

/// The display uses AppKit coordinates. The saved placement uses fractions from the top left.
struct PanelLayout: Equatable {
  let display: String
  let area: CGRect
  let frame: CGRect

  private init(display: String, area: CGRect, frame: CGRect) {
    self.display = display
    self.area = area
    self.frame = frame
  }

  init?(display: String, area: CGRect, preferred: CGSize, x: Double, y: Double) {
    guard !area.isEmpty, !area.isInfinite, area.minX.isFinite, area.maxY.isFinite,
      area.size.width > 0, area.size.height > 0,
      preferred.width.isFinite, preferred.height.isFinite, preferred.width > 0,
      preferred.height > 0,
      x.isFinite, y.isFinite
    else { return nil }
    let width = min(area.width, ceil(preferred.width))
    let height = min(area.height, ceil(preferred.height))
    let dx = (area.width - width) * min(max(x, 0), 1)
    let dy = (area.height - height) * min(max(y, 0), 1)
    self.display = display
    self.area = area
    frame = CGRect(
      x: area.minX + dx.rounded(.down), y: area.maxY - height - dy.rounded(.down),
      width: width, height: height)
  }

  func fitted(to next: CGRect, display name: String) -> PanelLayout? {
    if next == area, name == display { return self }
    return PanelLayout(
      display: name, area: next, preferred: frame.size,
      x: (frame.minX - area.minX) / max(1, area.width - frame.width),
      y: (area.maxY - frame.maxY) / max(1, area.height - frame.height))
  }

  /// AppKit's Y axis grows upwards. Keep the opposite corner fixed even when
  /// the display has a negative origin or the pointer goes past its edge.
  func resizedFromBottomRight(delta: CGPoint, minimum: CGSize) -> PanelLayout? {
    guard delta.x.isFinite, delta.y.isFinite else { return nil }
    let width = min(area.maxX - frame.minX, max(minimum.width, frame.width + delta.x.rounded()))
    let height = min(frame.maxY - area.minY, max(minimum.height, frame.height - delta.y.rounded()))
    guard width > 0, height > 0 else { return nil }
    let next = CGRect(x: frame.minX, y: frame.maxY - height, width: width, height: height)
    return PanelLayout(display: display, area: area, frame: next)
  }

  /// A partially scrolled comparison is usable, but is never a full observation.
  func canReport(window: CGRect, document: CGRect, viewport: CGRect) -> Bool {
    !window.isEmpty && !document.isEmpty && area.contains(window) && viewport.contains(document)
      && window.size == frame.size
  }
}
