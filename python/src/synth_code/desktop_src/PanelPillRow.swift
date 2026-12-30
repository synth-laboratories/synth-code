import AppKit

/// The session's pills in the app: what the runtime published, and what the person chose since then.
@MainActor
final class PanelPills {
  private struct Choice {
    /// `nil` when the panel is a pill no more.
    let item: PillItem?
    let until: Date
  }

  /// A choice that the runtime did not take stops counting after this time.
  static let choiceLasts: TimeInterval = 10
  private var published: [PillItem] = []
  private var choices: [String: Choice] = [:]
  private var clock: Timer?
  /// The main window's row and the pills over other apps draw from here.
  var onRow: ([PillItem]) -> Void = { _ in }
  var onFloating: ([PillItem]) -> Void = { _ in }
  /// Tells the runtime that the person keeps PANEL as a pill, at a place or in the row.
  var onKeep: (_ panel: String, _ place: PillPlace?) -> Void = { _, _ in }
  var onOpen: (String) -> Void = { _ in }
  var onClose: (String) -> Void = { _ in }
  /// The same for a view, an automation or a side panel. NAME stands while the thing cannot be read; without it the pill goes.
  var onKeepThing: (_ thing: PillThing, _ name: String?, _ place: PillPlace?) -> Void = { _, _, _ in }
  var onOpenThing: (PillThing) -> Void = { _ in }
  /// False while the session's stream is down.
  var confirmed = true { didSet { if confirmed != oldValue { changed() } } }

  var items: [PillItem] {
    var left = choices
    let known = published.compactMap { item -> PillItem? in
      guard let panel = item.panel, let choice = left.removeValue(forKey: panel) else { return item }
      return choice.item.map { chosen in
        var next = item
        next.place = chosen.place
        return next
      }
    }
    let new = left.values.compactMap(\.item).sorted { $0.id < $1.id }
    let kept = known.filter { $0.panel != nil } + new
    let all = kept + known.filter { $0.panel == nil }
    return confirmed ? all : all.map { $0.face == nil ? $0 : $0.withoutData }
  }
  var row: [PillItem] { items.filter { $0.place == nil } }
  var floating: [PillItem] { items.filter { $0.place != nil } }

  func publish(_ next: [PillItem], now: Date = .now) {
    published = next
    let kept = Dictionary(next.compactMap { item in item.panel.map { ($0, item) } }, uniquingKeysWith: { first, _ in first })
    choices = choices.filter { panel, choice in
      guard now < choice.until else { return false }
      guard let chosen = choice.item else { return kept[panel] != nil }
      return kept[panel].map { $0.place != chosen.place } ?? true
    }
    changed()
  }

  /// The person keeps PANEL. FACE stands until the runtime says what the pill shows.
  func keep(_ panel: String, as face: PillFace, at place: PillPlace?, now: Date = .now) {
    let shown = items.first { $0.panel == panel }
    choose(shown ?? PillItem(id: panel, text: face.spoken(now: now), face: face, panel: panel), at: place, now: now)
    onKeep(panel, place)
  }

  /// The person keeps a view, an automation or a side panel.
  func keep(_ thing: PillThing, as face: PillFace, at place: PillPlace?, now: Date = .now) {
    let shown = items.first { $0.panel == thing.key }
    choose(shown ?? PillItem(id: thing.key, text: face.spoken(now: now), face: face, panel: thing.key, of: thing.of), at: place, now: now)
    onKeepThing(thing, face.name, place)
  }

  private func choose(_ item: PillItem, at place: PillPlace?, now: Date) {
    var item = item
    item.place = place
    choices[item.id] = Choice(item: item, until: now + Self.choiceLasts)
    changed()
  }

  /// The runtime did not take the person's choice, so what it published stands.
  func refused(_ thing: PillThing) {
    choices[thing.key] = nil
    changed()
  }

  func holds(_ thing: PillThing) -> Bool { items.contains { $0.panel == thing.key } }

  func open(_ panel: String) {
    guard let thing = items.first(where: { $0.panel == panel })?.thing else { return onOpen(panel) }
    // A side panel is a panel or a pill. A view and an automation have their own place, and keep their pill.
    if thing.of == .panel { hide(thing) }
    onOpenThing(thing)
  }

  func close(_ panel: String) {
    guard let thing = items.first(where: { $0.panel == panel })?.thing else { return onClose(panel) }
    hide(thing)
  }

  private func hide(_ thing: PillThing) {
    drop(thing.key)
    onKeepThing(thing, nil, nil)
  }

  /// PANEL was opened or hidden: it is no pill any more.
  func drop(_ panel: String, now: Date = .now) {
    guard items.contains(where: { $0.panel == panel }) else { return }
    choices[panel] = Choice(item: nil, until: now + Self.choiceLasts)
    changed()
  }

  /// The other of the two places a pill can have.
  func move(_ item: PillItem, to place: PillPlace?) {
    guard let panel = item.panel, let face = item.face else { return }
    if let thing = item.thing { keep(thing, as: face, at: place) } else { keep(panel, as: face, at: place) }
  }

  private func changed() {
    onRow(row)
    onFloating(floating)
    // Only a time moves on without news from the runtime.
    let ticks = items.contains { if case .since = $0.face?.amount { true } else { false } }
    if !ticks { clock?.invalidate(); clock = nil }
    guard ticks, clock == nil else { return }
    clock = .scheduledTimer(withTimeInterval: 20, repeats: true) { [weak self] _ in
      MainActor.assumeIsolated { self?.changed() }
    }
  }
}

/// One pill: a mark, the name, the state and one number. The row and the window over other apps show the same view.
@MainActor
final class PillView: NSControl {
  static let height: CGFloat = 26
  private static let widest: CGFloat = 300, side: CGFloat = 11, mark: CGFloat = 7, gap: CGFloat = 6
  /// The pill stands for a panel or a line, and has a mark. "3 more" has none.
  private let marked: Bool
  private(set) var item: PillItem
  /// Told by the owner, so that a picture and a test hold still.
  private var now: Date
  var onOpen: (PillItem) -> Void = { _ in }
  var onClose: (PillItem) -> Void = { _ in }
  var actions: (PillItem) -> NSMenu? = { _ in nil }
  /// Moves the window of a pill that floats: true once the pointer let go after a move.
  var onDrag: ((NSEvent) -> Void)?
  var onDropped: (() -> Void)?
  var onEscape: () -> Void = {}
  private var pressed = false, moved = false
  private var hovered = false { didSet { if hovered != oldValue { place() } } }
  private lazy var closer = Button("Hide pill") { [weak self] in self.map { $0.onClose($0.item) } }

  override var isFlipped: Bool { true }
  override var acceptsFirstResponder: Bool { item.panel != nil }
  override var canBecomeKeyView: Bool { item.panel != nil && !isHiddenOrHasHiddenAncestor }
  // A click on a pill over another app leaves the keyboard there.
  override var needsPanelToBecomeKey: Bool { false }
  override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
  override var mouseDownCanMoveWindow: Bool { false }

  init(_ item: PillItem, now: Date, marked: Bool = true) {
    (self.item, self.now, self.marked) = (item, now, marked)
    super.init(frame: .zero)
    closer.symbol("xmark", help: "Hide", size: 9)
    closer.setAccessibilityLabel("Hide " + (item.face?.name ?? item.text))
    closer.refusesFirstResponder = true
    addSubview(closer)
    focusRingType = .exterior
    setAccessibilityElement(true)
    update(item, now: now)
  }

  required init?(coder: NSCoder) { nil }

  func update(_ next: PillItem, now: Date) {
    (item, self.now) = (next, now)
    setAccessibilityRole(next.panel == nil ? .staticText : .button)
    if next.panel == nil { setAccessibilityValue(next.spoken(now: now)) } else { setAccessibilityLabel(next.spoken(now: now)) }
    toolTip = next.spoken(now: now)
    invalidateIntrinsicContentSize()
    place()
  }

  // MARK: Look

  private var tone: StateTone { item.face?.state.tone ?? .muted }

  /// The words as they are drawn now.
  var words: NSAttributedString { words(within: bounds.width - left - Self.side) }

  /// The name first and strongest; the state in its colour and in words. A long name is cut, never what follows it.
  private func words(within room: CGFloat) -> NSAttributedString {
    guard let face = item.face else { return line(name: nil) }
    var name = face.name, whole = line(name: name)
    while whole.size().width > room, !name.isEmpty {
      name.removeLast()
      whole = line(name: name.trimmingCharacters(in: .whitespaces) + "…")
    }
    return whole
  }

  private func line(name: String?) -> NSAttributedString {
    let style = NSMutableParagraphStyle()
    style.lineBreakMode = .byTruncatingTail
    if item.face != nil { style.baseWritingDirection = .leftToRight }
    func part(_ text: String, _ color: NSColor, _ weight: NSFont.Weight) -> NSAttributedString {
      NSAttributedString(string: text, attributes: [
        .font: NSFont.monospacedDigitSystemFont(ofSize: 12, weight: weight), .foregroundColor: color, .paragraphStyle: style])
    }
    guard let face = item.face, let name else { return part(item.text, WorkspaceType.body, .regular) }
    // A name in Hebrew or Arabic keeps its own direction, and the state stays behind it.
    let apart = name.unicodeScalars.contains { (0x590...0x8ff).contains($0.value) || (0xfb1d...0xfefc).contains($0.value) }
    let line = NSMutableAttributedString(attributedString: part(apart ? "\u{2068}\(name)\u{2069}" : name, WorkspaceType.body, .medium))
    line.append(part("  " + face.state.word, tone.color, .regular))
    if let amount = face.amount { line.append(part("  " + amount.text(now: now), WorkspaceType.muted, .regular)) }
    return line
  }

  private var canClose: Bool { item.panel != nil }
  /// Where the words stand.
  var wordRoom: NSRect {
    let tall = ceil(words.size().height)
    return NSRect(x: left, y: (bounds.height - tall) / 2, width: max(0, bounds.width - left - Self.side), height: tall)
  }
  private var left: CGFloat { marked ? Self.side + Self.mark + Self.gap : Self.side }

  override var intrinsicContentSize: NSSize {
    let text = ceil(words(within: Self.widest - left - Self.side - 1).size().width) + 1
    return NSSize(width: min(Self.widest, left + text + Self.side), height: Self.height)
  }

  private func place() {
    // In the place of the mark, so that the pill keeps its width.
    closer.frame = NSRect(x: Self.side + Self.mark / 2 - 9, y: (bounds.height - 18) / 2, width: 18, height: 18)
    closer.isHidden = !canClose || !(hovered || window?.firstResponder === self)
    needsDisplay = true
  }

  override func setFrameSize(_ size: NSSize) {
    super.setFrameSize(size)
    place()
  }

  override func draw(_ dirtyRect: NSRect) {
    let edge = bounds.insetBy(dx: 0.5, dy: 0.5)
    let shape = NSBezierPath(roundedRect: edge, xRadius: edge.height / 2, yRadius: edge.height / 2)
    Ink.fill(shape, .controlBackgroundColor)
    if hovered { Ink.fill(shape, NSColor.labelColor.withAlphaComponent(0.05)) }
    Ink.line(shape, WorkspaceType.edge.withAlphaComponent(Ink.contrast ? 1 : 0.45))
    if marked && closer.isHidden { drawMark() }
    words.draw(with: wordRoom, options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
  }

  private func drawMark() {
    let dot = NSBezierPath(ovalIn: NSRect(x: Self.side, y: (bounds.height - Self.mark) / 2, width: Self.mark, height: Self.mark))
    // Filled while something happens or is wanted, a ring for the rest: the mark does not speak by its colour alone.
    switch item.face?.state {
    case .running, .needsYou, .failed: Ink.fill(dot, tone.color)
    case .waiting, .done, .stale, nil: Ink.line(dot, tone.color, 1.5)
    }
  }

  override func drawFocusRingMask() { NSBezierPath(roundedRect: bounds, xRadius: bounds.height / 2, yRadius: bounds.height / 2).fill() }
  override var focusRingMaskBounds: NSRect { bounds }

  // MARK: Use

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.mouseEnteredAndExited, .activeAlways, .inVisibleRect], owner: self))
  }

  override func mouseEntered(with event: NSEvent) { hovered = true }
  override func mouseExited(with event: NSEvent) { hovered = false }
  func hover(_ over: Bool) { hovered = over }

  override func mouseDown(with event: NSEvent) { (pressed, moved) = (true, false) }

  override func mouseDragged(with event: NSEvent) {
    guard pressed, let onDrag else { return }
    moved = true
    onDrag(event)
  }

  override func mouseUp(with event: NSEvent) {
    defer { (pressed, moved) = (false, false) }
    guard pressed else { return }
    if moved { onDropped?() } else if bounds.contains(convert(event.locationInWindow, from: nil)) { openPanel() }
  }

  override func menu(for event: NSEvent) -> NSMenu? { actions(item) }

  override func keyDown(with event: NSEvent) {
    switch event.keyCode {
    case 36, 49, 76: openPanel()
    case 51, 117: if canClose { onClose(item) }
    case 53: onEscape()
    default: super.keyDown(with: event)
    }
  }

  override func becomeFirstResponder() -> Bool {
    defer { DispatchQueue.main.async { [weak self] in self?.place() } }
    return super.becomeFirstResponder()
  }

  override func resignFirstResponder() -> Bool {
    defer { DispatchQueue.main.async { [weak self] in self?.place() } }
    return super.resignFirstResponder()
  }

  override func accessibilityPerformPress() -> Bool {
    guard item.panel != nil, superview != nil else { return false }
    openPanel()
    return true
  }

  override func accessibilityCustomActions() -> [NSAccessibilityCustomAction]? {
    guard canClose else { return nil }
    return [NSAccessibilityCustomAction(name: "Hide") { [weak self] in
      guard let self else { return false }
      self.onClose(self.item)
      return true
    }]
  }

  private func openPanel() { if item.panel != nil { onOpen(item) } }
}

/// What a pill offers on a right click, and the list of the pills that found no room.
@MainActor
final class PillMenu: NSMenu {
  /// A menu item that does its work itself.
  private final class Item: NSMenuItem {
    private let work: () -> Void

    init(_ title: String, _ work: @escaping () -> Void) {
      self.work = work
      super.init(title: title, action: #selector(choose), keyEquivalent: "")
      target = self
    }

    required init(coder: NSCoder) { fatalError("Built in code") }
    @objc private func choose() { work() }
  }

  static func actions(_ item: PillItem, of pills: PanelPills, display: @escaping () -> String) -> NSMenu? {
    guard let panel = item.panel else { return nil }
    let menu = NSMenu()
    menu.addItem(Item("Open") { pills.open(panel) })
    if item.place == nil {
      menu.addItem(Item("Float over apps") { pills.move(item, to: PillPlace(display: display(), x: 1, y: 0.06)) })
    } else {
      menu.addItem(Item("Keep in window") { pills.move(item, to: nil) })
    }
    menu.addItem(.separator())
    menu.addItem(Item("Hide") { pills.close(panel) })
    return menu
  }

  /// The two entries that every menu of a panel, view or automation has for its pill.
  static func addKeep(to menu: NSMenu, _ keep: @escaping (_ floating: Bool) -> Void) {
    menu.addItem(Item("Keep as pill") { keep(false) })
    menu.addItem(Item("Keep as pill over apps") { keep(true) })
  }

  static func rest(_ items: [PillItem], now: Date, open: @escaping (PillItem) -> Void) -> NSMenu {
    let menu = NSMenu()
    menu.autoenablesItems = false
    for item in items {
      let entry = Item(item.face.map { ([$0.name, $0.state.word, $0.amount?.text(now: now)] as [String?]).compactMap { $0 }.joined(separator: " · ") }
        ?? item.text) { open(item) }
      entry.isEnabled = item.panel != nil
      menu.addItem(entry)
    }
    return menu
  }
}

/// The pills of the main window, under its title. It takes no room while there are none.
@MainActor
final class PanelPillRow: NSView {
  static let height: CGFloat = 36
  /// More than these fold into "3 more", like those that find no room.
  static let most = 5
  private static let gap: CGFloat = 6, side: CGFloat = 16
  private let pills: PanelPills
  private var items: [PillItem] = []
  private var views: [PillView] = []
  private var folded: [PillItem] = []
  private lazy var more = Button("") { [weak self] in self?.openRest() }
  private let line = NSBox()
  var onChange: () -> Void = {}
  /// The pills changed, those over other apps too.
  var onItems: () -> Void = {}
  var onEscape: () -> Void = {}
  var now: () -> Date = { .now }

  override var isFlipped: Bool { true }
  var isEmpty: Bool { items.isEmpty }
  var shown: [PillView] { views.filter { !$0.isHidden } }
  var foldedTitle: String? { more.isHidden ? nil : more.title }

  init(_ pills: PanelPills) {
    self.pills = pills
    super.init(frame: .zero)
    line.boxType = .separator
    more.isBordered = false
    more.font = .systemFont(ofSize: 12, weight: .medium)
    more.contentTintColor = WorkspaceType.muted
    more.isHidden = true
    addSubview(line)
    addSubview(more)
    isHidden = true
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityLabel("Pills")
    pills.onRow = { [weak self] in self?.show($0) }
    show(pills.row)
  }

  required init?(coder: NSCoder) { nil }

  private func show(_ next: [PillItem]) {
    let wasEmpty = items.isEmpty, focused = views.first { $0 === window?.firstResponder }?.item.id
    items = next
    if views.map(\.item.id) == next.map(\.id) {
      zip(views, next).forEach { $0.update($1, now: now()) }
    } else {
      views.forEach { $0.removeFromSuperview() }
      views = next.map(made)
      views.forEach { addSubview($0) }
      if let focused {
        // The keyboard of a pill that is gone goes where Escape sends it.
        if let again = views.first(where: { $0.item.id == focused }) { window?.makeFirstResponder(again) } else { onEscape() }
      }
    }
    if wasEmpty != next.isEmpty { onChange() }
    onItems()
    fold()
  }

  private func made(_ item: PillItem) -> PillView {
    let view = PillView(item, now: now())
    view.onOpen = { [weak self] in if let panel = $0.panel { self?.pills.open(panel) } }
    view.onClose = { [weak self] in if let panel = $0.panel { self?.pills.close(panel) } }
    view.onEscape = { [weak self] in self?.onEscape() }
    view.actions = { [weak self] item in
      self.flatMap { row in PillMenu.actions(item, of: row.pills) { row.window?.screen?.stableName ?? NSScreen.main?.stableName ?? "" } }
    }
    return view
  }

  override func setFrameSize(_ size: NSSize) {
    super.setFrameSize(size)
    fold()
  }

  private func fold() {
    line.frame = NSRect(x: 0, y: bounds.height - 1, width: bounds.width, height: 1)
    let room = bounds.width - Self.side * 2, wide = views.map(\.intrinsicContentSize.width)
    guard room > 0, !views.isEmpty else { return more.isHidden = true }
    func used(_ count: Int) -> CGFloat { wide.prefix(count).reduce(0, +) + Self.gap * CGFloat(max(0, count - 1)) }
    var count = min(views.count, Self.most)
    var foot: CGFloat = 0
    while true {
      foot = count == views.count ? 0 : titled(views.count - count) + Self.gap
      if count <= 1 || used(count) + foot <= room { break }
      count -= 1
    }
    var x = Self.side
    for (index, view) in views.enumerated() {
      view.isHidden = index >= count
      guard index < count else { continue }
      let width = min(wide[index], max(60, room - foot - (x - Self.side)))
      view.frame = NSRect(x: x, y: 5, width: width, height: PillView.height)
      x += width + Self.gap
    }
    folded = Array(items.dropFirst(count))
    more.isHidden = folded.isEmpty
    more.frame = NSRect(x: x, y: 5, width: foot, height: PillView.height)
  }

  private func titled(_ count: Int) -> CGFloat {
    more.title = "\(count) more"
    more.setAccessibilityLabel("\(count) more pills")
    return ceil(more.intrinsicContentSize.width) + 8
  }

  private func openRest() {
    PillMenu.rest(folded, now: now()) { [weak self] in if let panel = $0.panel { self?.pills.open(panel) } }
      .popUp(positioning: nil, at: NSPoint(x: 0, y: more.bounds.maxY + 2), in: more)
  }
}
