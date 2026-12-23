import AppKit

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

  /// The nearest place in the display that leaves PILL and every title of OTHERS free. A title is a panel's top strip.
  /// On a display too small for that, the pill comes first, then the titles this panel would cover.
  func clear(of pill: CGRect?, others: [CGRect], title: CGFloat, gap: CGFloat = 12) -> PanelLayout {
    func top(_ frame: CGRect) -> CGRect { CGRect(x: frame.minX, y: frame.maxY - title, width: frame.width, height: title) }
    let pills = pill.map { [$0] } ?? [], titles = others.map(top)
    let rules: [(CGRect) -> Bool] = [
      { next in (pills + titles).allSatisfy { !$0.intersects(next) } && others.allSatisfy { !$0.intersects(top(next)) } },
      { next in (pills + titles).allSatisfy { !$0.intersects(next) } },
      { next in pills.allSatisfy { !$0.intersects(next) } },
    ]
    if rules[0](frame) { return self }
    let edges = pills + others + titles
    let columns = [frame.minX, area.minX, area.maxX - frame.width] + edges.flatMap { [$0.minX - gap - frame.width, $0.maxX + gap] }
    let rows = [frame.minY, area.minY, area.maxY - frame.height] + edges.flatMap { [$0.minY - gap - frame.height, $0.maxY + gap] }
    let places = columns.flatMap { x in rows.map { CGRect(origin: CGPoint(x: x, y: $0), size: frame.size) } }
      .filter(area.contains)
    func way(_ next: CGRect) -> CGFloat { hypot(next.minX - frame.minX, next.minY - frame.minY) }
    for rule in rules {
      if let next = places.filter(rule).min(by: { way($0) < way($1) }) {
        return PanelLayout(display: display, area: area, frame: next)
      }
    }
    return self
  }

  /// Places for panels of these SIZES around the main window, one below the other and in this order. They stand beside
  /// MAIN if the display AREA has the room, else on the right in ROOM: the part of the window between its bar and
  /// its message box. They overlap only when they must, and then each leaves the TITLE of the one before it free.
  static func column(_ sizes: [CGSize], beside main: CGRect, room: CGRect, in area: CGRect, title: CGFloat,
    gap: CGFloat = 12) -> [CGRect]
  {
    guard let widest = sizes.map(\.width).max() else { return [] }
    let rows = main.intersection(area)
    let sides = [
      CGRect(x: main.maxX + gap, y: rows.minY, width: area.maxX - main.maxX - gap, height: rows.height),
      CGRect(x: area.minX, y: rows.minY, width: main.minX - gap - area.minX, height: rows.height),
    ].filter { !rows.isNull && $0.width >= widest }
    let inside = room.intersection(area).insetBy(dx: gap, dy: gap)
    guard let place = sides.first ?? (inside.isNull ? nil : inside) else { return [] }
    // Inside the window the left half stays readable.
    let widths = sizes.map { sides.isEmpty ? min($0.width, max(320, place.width * 0.55)) : $0.width }
    let apart = sizes.map(\.height).reduce(0, +) + gap * CGFloat(sizes.count - 1) <= place.height
    let step = title + 4, tallest = place.height - step * CGFloat(sizes.count - 1)
    var top = place.maxY
    return zip(sizes, widths).map { size, width in
      let height = apart ? size.height : min(size.height, tallest)
      defer { top -= apart ? height + gap : step }
      let x = place.minX > main.maxX ? place.minX : place.maxX - width
      return CGRect(x: x, y: top - height, width: width, height: height)
    }
  }

  static func standing(at frame: CGRect, in area: CGRect, display: String) -> PanelLayout {
    PanelLayout(display: display, area: area, frame: frame.integral)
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

/// A drag reports every step. The place to keep is the one where the pointer lets go.
@MainActor
final class WindowDrag {
  private(set) var isMoving = false
  var pointerIsDown: () -> Bool = { NSEvent.pressedMouseButtons & 1 == 1 }
  private let ended: () -> Void
  private var check: DispatchWorkItem?

  init(ended: @escaping () -> Void) { self.ended = ended }

  func began() { isMoving = true }

  func stepped() {
    guard isMoving else { return }
    check?.cancel()
    let next = DispatchWorkItem { [weak self] in
      guard let self else { return }
      guard !self.pointerIsDown() else { return self.stepped() }
      self.isMoving = false
      self.ended()
    }
    check = next
    DispatchQueue.main.asyncAfter(deadline: .now() + 0.05, execute: next)
  }
}

/// Which display the pill belongs on.
extension Pill {
  static func displayIndex(at point: NSPoint, frames: [NSRect]) -> Int? {
    frames.firstIndex { NSMouseInRect(point, $0, false) }
  }

  static func fallbackDisplayArea(
    windowFrame: NSRect, availableAreas: [NSRect], primaryArea: NSRect?
  ) -> NSRect? {
    let valid = availableAreas.filter { !$0.isEmpty && !$0.isInfinite }
    if let containing = valid.first(where: { $0.contains(windowFrame) }) { return containing }
    let overlapArea: (NSRect) -> CGFloat = {
      let r = $0.intersection(windowFrame); return r.isNull ? 0 : r.width * r.height
    }
    if let overlapping = valid.max(by: { overlapArea($0) < overlapArea($1) }),
      overlapArea(overlapping) > 0 { return overlapping }
    if let primaryArea, !primaryArea.isEmpty, !primaryArea.isInfinite { return primaryArea }
    return valid.first
  }
}

extension NSVisualEffectView {
  /// A window takes its shadow from the mask of the view that fills it.
  /// Rounding the layer alone leaves a square shadow, seen as light corners.
  func round(_ radius: CGFloat) {
    layer?.cornerRadius = radius
    guard radius > 0 else {
      maskImage = nil
      return
    }
    let side = radius * 2 + 1
    let mask = NSImage(size: NSSize(width: side, height: side), flipped: false) { bounds in
      NSColor.black.setFill()
      NSBezierPath(roundedRect: bounds, xRadius: radius, yRadius: radius).fill()
      return true
    }
    mask.capInsets = NSEdgeInsets(top: radius, left: radius, bottom: radius, right: radius)
    mask.resizingMode = .stretch
    maskImage = mask
  }
}
