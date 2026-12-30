import AppKit

extension PillPlace {
  /// Where a pill floats first: the upper right corner of the display that WINDOW is on.
  @MainActor static func over(_ window: NSWindow?) -> PillPlace {
    PillPlace(display: (window?.screen ?? NSScreen.main)?.stableName ?? "", x: 1, y: 0.06)
  }
}

/// Where the pills over other apps stand. Pure, so that every display can be tried without one.
enum PillStack {
  static let gap: CGFloat = 8

  /// A frame for each pill, in this order. Each keeps its own place when that is free; else it takes the nearest free one
  /// on its display, so that no pill lies on another, on what TAKEN lists, or past the edge.
  static func frames(_ pills: [(size: CGSize, place: PillPlace)], displays: [(name: String, area: CGRect)], taken: [CGRect]) -> [CGRect] {
    var used = taken
    return pills.map { size, place in
      // A display that is away keeps its name in the saved place; until it is back the pill stands on the first one.
      guard let display = displays.first(where: { $0.name == place.display }) ?? displays.first,
        let wanted = PanelLayout(display: display.name, area: display.area, preferred: size, x: place.x, y: place.y)?.frame
      else { return CGRect(origin: .zero, size: size) }
      let frame = free(wanted, in: display.area, used: used)
      used.append(frame)
      return frame
    }
  }

  private static func free(_ wanted: CGRect, in area: CGRect, used: [CGRect]) -> CGRect {
    func clear(_ frame: CGRect) -> Bool { !used.contains { $0.insetBy(dx: -gap + 0.5, dy: -gap + 0.5).intersects(frame) } }
    if clear(wanted) { return wanted }
    let columns = [wanted.minX] + used.flatMap { [$0.minX - gap - wanted.width, $0.maxX + gap] }
    let rows = [wanted.minY] + used.flatMap { [$0.minY - gap - wanted.height, $0.maxY + gap] }
    let places = columns.flatMap { x in rows.map { CGRect(origin: CGPoint(x: x, y: $0), size: wanted.size) } }
    // A stack grows down or up before it grows sideways.
    func way(_ frame: CGRect) -> CGFloat { abs(frame.minY - wanted.minY) + 3 * abs(frame.minX - wanted.minX) }
    return places.filter { area.contains($0) && clear($0) }.min { way($0) < way($1) } ?? wanted
  }

  /// The place of a pill that was let go at FRAME, on the display where most of it lies.
  static func place(of frame: CGRect, displays: [(name: String, area: CGRect)]) -> PillPlace? {
    func shared(_ area: CGRect) -> CGFloat { let part = area.intersection(frame); return part.isNull ? 0 : part.width * part.height }
    guard let display = displays.max(by: { shared($0.area) < shared($1.area) }) else { return nil }
    let area = display.area
    func share(_ at: CGFloat, _ room: CGFloat) -> Double { room <= 0 ? 0 : Double(min(max(at / room, 0), 1)) }
    return PillPlace(display: display.name, x: share(frame.minX - area.minX, area.width - frame.width),
                     y: share(area.maxY - frame.maxY, area.height - frame.height))
  }
}

/// The window of one pill: over other apps and on every Space, without the keyboard and without a sound.
@MainActor
final class PillWindow: NSPanel {
  override var canBecomeKey: Bool { true }
  override var canBecomeMain: Bool { false }

  init(_ content: NSView, title: String) {
    super.init(contentRect: NSRect(origin: .zero, size: content.frame.size), styleMask: [.borderless, .nonactivatingPanel],
               backing: .buffered, defer: true)
    self.title = title
    isReleasedWhenClosed = false
    isFloatingPanel = true
    level = .floating
    hidesOnDeactivate = false
    // Only the keyboard makes it key: a click leaves the person's field where it is.
    becomesKeyOnlyIfNeeded = true
    collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    animationBehavior = .none
    isOpaque = false
    backgroundColor = .clear
    hasShadow = true
    contentView = content
  }
}

/// The pills that the person let float.
@MainActor
final class PanelPillWindows {
  static let most = 5
  private let pills: PanelPills
  /// Windows that a pill never covers: the Manager's.
  private weak var manager: NSWindow?
  private var windows: [String: PillWindow] = [:]
  private var order: [String] = []
  private var folded: [PillItem] = []
  private var rest: PillWindow?
  private var dragging: (id: String, grip: NSPoint)?
  private var watches: [NSObjectProtocol] = []
  var now: () -> Date = { .now }
  /// Replaced where nothing may come on the screen.
  var present: (NSWindow) -> Void = { $0.orderFrontRegardless() }
  var displays: () -> [(name: String, area: CGRect)] = {
    let screens = NSScreen.screens, first = NSScreen.main
    return (screens.filter { $0 === first } + screens.filter { $0 !== first }).map { ($0.stableName, $0.visibleFrame.insetBy(dx: PillStack.gap, dy: PillStack.gap)) }
  }

  init(_ pills: PanelPills, manager: NSWindow) {
    (self.pills, self.manager) = (pills, manager)
    pills.onFloating = { [weak self] in self?.show($0) }
    let center = NotificationCenter.default
    let moves: [(Notification.Name, AnyObject?)] = [
      (NSApplication.didChangeScreenParametersNotification, nil), (NSWindow.didMoveNotification, manager),
      (NSWindow.didResizeNotification, manager), (NSWindow.didChangeOcclusionStateNotification, manager),
    ]
    watches = moves.map { name, object in
      center.addObserver(forName: name, object: object, queue: .main) { [weak self] _ in
        MainActor.assumeIsolated { self?.arrange() }
      }
    }
  }

  isolated deinit { watches.forEach(NotificationCenter.default.removeObserver) }

  /// The windows from first to last, then the one that says how many more there are.
  var shown: [PillWindow] { order.compactMap { windows[$0] } + [rest].compactMap { $0 } }
  func view(_ id: String) -> PillView? { windows[id]?.contentView as? PillView }

  private func show(_ items: [PillItem]) {
    let own = items.count > Self.most ? Array(items.prefix(Self.most)) : items
    folded = Array(items.dropFirst(own.count))
    let ids = Set(own.map(\.id))
    for (id, window) in windows where !ids.contains(id) {
      window.orderOut(nil)
      windows[id] = nil
      if dragging?.id == id { dragging = nil }
    }
    order = own.map(\.id)
    for item in own {
      if let view = view(item.id) { view.update(item, now: now()) } else { windows[item.id] = made(item) }
    }
    showRest()
    arrange()
  }

  private func made(_ item: PillItem) -> PillWindow {
    let view = PillView(item, now: now())
    view.frame.size = view.intrinsicContentSize
    view.onOpen = { [weak self] in if let panel = $0.panel { self?.pills.open(panel) } }
    view.onClose = { [weak self] in if let panel = $0.panel { self?.pills.close(panel) } }
    view.onEscape = { [weak view] in
      // The keyboard goes back to the app's own window, or to the app it was taken from.
      view?.window?.makeFirstResponder(nil)
      view?.window?.resignKey()
      NSApp.mainWindow?.makeKey()
    }
    view.actions = { [weak self] item in self.flatMap { PillMenu.actions(item, of: $0.pills) { "" } } }
    view.onDrag = { [weak self] _ in self?.drag(item.id, to: NSEvent.mouseLocation) }
    view.onDropped = { [weak self] in self?.drop(item.id) }
    return PillWindow(view, title: item.face?.name ?? item.text)
  }

  private func showRest() {
    guard !folded.isEmpty else {
      rest?.orderOut(nil)
      return rest = nil
    }
    let words = "\(folded.count) more"
    if let rest, rest.title == words { return }
    rest?.orderOut(nil)
    let view = PillView(PillItem(id: words, text: words), now: now(), marked: false)
    view.frame.size = view.intrinsicContentSize
    let button = Button(words) { [weak self] in self?.openRest() }
    button.isTransparent = true
    button.frame = view.bounds
    button.autoresizingMask = [.width, .height]
    button.setAccessibilityLabel(words + " pills")
    view.setAccessibilityElement(false)
    view.addSubview(button)
    rest = PillWindow(view, title: words)
  }

  private func openRest() {
    guard let view = rest?.contentView else { return }
    PillMenu.rest(folded, now: now()) { [weak self] in if let panel = $0.panel { self?.pills.open(panel) } }
      .popUp(positioning: nil, at: NSPoint(x: 0, y: view.bounds.maxY + 2), in: view)
  }

  // MARK: Place

  func arrange() {
    let items = pills.floating.filter { windows[$0.id] != nil }
    var own = items.compactMap { item -> (PillWindow, CGSize, PillPlace)? in
      guard item.id != dragging?.id, let window = windows[item.id], let place = item.place, let view = view(item.id) else { return nil }
      return (window, view.intrinsicContentSize, place)
    }
    if let rest, let view = rest.contentView as? PillView, let last = own.last?.2 { own.append((rest, view.intrinsicContentSize, last)) }
    let taken = [manager].compactMap { $0 }.filter(\.isVisible).map(\.frame)
      + (dragging.flatMap { windows[$0.id]?.frame }.map { [$0] } ?? [])
    let frames = PillStack.frames(own.map { ($0.1, $0.2) }, displays: displays(), taken: taken)
    for ((window, _, _), frame) in zip(own, frames) {
      if window.frame != frame { window.setFrame(frame, display: true) }
      window.invalidateShadow()
      if !window.isVisible { present(window) }
    }
  }

  func drag(_ id: String, to pointer: NSPoint) {
    guard let window = windows[id] else { return }
    if dragging?.id != id { dragging = (id, NSPoint(x: pointer.x - window.frame.minX, y: pointer.y - window.frame.minY)) }
    guard let grip = dragging?.grip else { return }
    window.setFrameOrigin(NSPoint(x: pointer.x - grip.x, y: pointer.y - grip.y))
  }

  /// The person let go: this is the pill's place now, and it is saved.
  func drop(_ id: String) {
    dragging = nil
    guard let window = windows[id], let item = pills.floating.first(where: { $0.id == id }),
      let place = PillStack.place(of: window.frame, displays: displays()) else { return arrange() }
    pills.move(item, to: place)
  }
}
