// SUB-1144. What the attached coding run can reach in this notebook, and the owner's way to end it.
import AppKit

/// The composer's one line about the notebook. The panel behind it holds the choices.
@MainActor
final class NotebookConnectionChip: NSButton {
  let model: NotebookConnectionModel
  private lazy var panel = NotebookConnectionPanel(model: model)
  private let popover = NSPopover()
  private var clock: Timer?
  private var following: String?
  private var busy = false
  var onResize: () -> Void = {}
  /// Only the mark, where the line has no room for the words. The tooltip and VoiceOver keep them.
  var iconOnly = false {
    didSet { if iconOnly != oldValue { place() } }
  }
  private func place() { imagePosition = iconOnly ? .imageOnly : .imageLeading }
  private(set) var wordsWidth: CGFloat = 0

  init(port: NotebookConnectionPort) {
    model = NotebookConnectionModel(port: port)
    super.init(frame: .zero)
    isBordered = false
    font = WorkspaceType.reading(13)
    contentTintColor = WorkspaceType.muted
    imagePosition = .imageLeading
    cell?.lineBreakMode = .byTruncatingTail
    target = self
    action = #selector(toggle)
    popover.behavior = .transient
    popover.animates = false
    setAccessibilityIdentifier("notebook.connection")
    model.onChange = { [weak self] in self?.show() }
    clock = Timer.scheduledTimer(withTimeInterval: 15, repeats: true) { [weak self] _ in
      Task { @MainActor in self?.tick() }
    }
    panel.onResize = { [weak self] in
      guard let self else { return }
      popover.contentSize = panel.view.fittingSize
    }
    show()
  }

  required init?(coder: NSCoder) { nil }

  func close() {
    clock?.invalidate()
    clock = nil
    popover.close()
  }

  /// ``key`` names the run and notebook on screen. A turn starting or ending can make a new server usable.
  func follow(_ key: String?, busy: Bool) {
    defer { self.busy = busy }
    if key != following {
      following = key
      popover.close()
      model.reset()
      if key != nil { model.refresh() }
    } else if key != nil, busy != self.busy {
      model.refresh()
    }
  }

  /// The panel has its own line for access, so its heading leaves it out.
  enum Place { case composer, panel }

  static func title(_ phase: NotebookConnectionModel.Phase, now: Date, in place: Place = .composer) -> String {
    switch phase {
    case .unread: return "Notebook"
    case .unknown(let code): return "Notebook · " + (code == "notebook_run_unattached" ? "No run" : "Not readable")
    case .known(let status):
      switch status.place {
      case .none: return "Notebook · Not shared"
      case .otherNotebook: return "Notebook · Other notebook"
      case .here(let connection): return "Notebook · " + line(connection, now: now, in: place)
      }
    }
  }

  private static func line(_ connection: NotebookRunConnection, now: Date, in place: Place) -> String {
    switch connection.state {
    case .ended(let end): return end.label
    case .active(let until, _, let available):
      guard until > now else { return NotebookConnectionEnd.expired.label }
      let access = place == .composer ? [connection.access.label] : []
      let turn = available == .nextTurn ? ["Next turn"] : []
      return ([connection.share.kind.label] + access + [left(until, now: now)] + turn).joined(separator: " · ")
    }
  }

  static func left(_ until: Date, now: Date) -> String {
    let minutes = max(1, Int((until.timeIntervalSince(now) / 60).rounded(.up)))
    guard minutes >= 60 else { return "\(minutes) min" }
    return minutes % 60 == 0 ? "\(minutes / 60) h" : "\(minutes / 60) h \(minutes % 60) min"
  }

  private func tick() {
    if case .known(let status) = model.phase, case .here(let connection) = status.place,
      case .active(let until, _, _) = connection.state {
      if until <= Date() { model.refresh() }
      show()
    }
  }

  /// The mark alone still shows by its color that the run can reach the notebook.
  var unshared: Bool {
    guard case .known(let status) = model.phase, case .none = status.place else { return false }
    return !popover.isShown
  }

  private var shares: Bool {
    guard case .known(let status) = model.phase, case .here(let connection) = status.place,
      case .active(let until, _, _) = connection.state else { return false }
    return until > Date()
  }

  private func show() {
    let text = Self.title(model.phase, now: Date())
    let live = text != title
    title = text
    toolTip = text
    setAccessibilityLabel(text)
    image = NSImage(systemSymbolName: "book", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .medium))
    place()  // AppKit draws a new title over the image of a button that shows its image only.
    let words = (text as NSString).size(withAttributes: [.font: font ?? WorkspaceType.reading(13)]).width
    wordsWidth = ceil(words + (image?.size.width ?? 0)) + 16
    contentTintColor = shares ? NotebookWorkspace.ink : WorkspaceType.muted
    if live { onResize() }
    if popover.isShown {
      panel.show()
      popover.contentSize = panel.view.fittingSize
    }
  }

  @objc private func toggle() { showAccess(relativeTo: self) }

  func showAccess(relativeTo anchor: NSView) {
    if popover.isShown { popover.close(); return }
    guard anchor.window != nil, !anchor.isHiddenOrHasHiddenAncestor else { return }
    model.open()
    panel.show()
    popover.contentViewController = panel
    popover.contentSize = panel.view.fittingSize
    popover.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .minY)
  }
}

@MainActor
final class NotebookConnectionPanel: NSViewController {
  private static let width: CGFloat = 340
  private static let rowsShown = 8
  private let model: NotebookConnectionModel
  private let stack = NSStackView()
  /// The panel is drawn again every few seconds, and Details stays as the person left it.
  private var shown: (setup: NotebookSetup, view: DetailsDisclosure)?
  var onResize: () -> Void = {}

  init(model: NotebookConnectionModel) {
    self.model = model
    super.init(nibName: nil, bundle: nil)
  }

  required init?(coder: NSCoder) { nil }

  override func loadView() {
    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 12
    stack.edgeInsets = NSEdgeInsets(top: 14, left: 14, bottom: 14, right: 14)
    stack.translatesAutoresizingMaskIntoConstraints = false
    let host = NSView()
    host.addSubview(stack)
    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: host.topAnchor), stack.bottomAnchor.constraint(equalTo: host.bottomAnchor),
      stack.leadingAnchor.constraint(equalTo: host.leadingAnchor),
      stack.trailingAnchor.constraint(equalTo: host.trailingAnchor),
      stack.widthAnchor.constraint(equalToConstant: Self.width),
    ])
    view = host
    show()
  }

  func show() {
    guard isViewLoaded else { return }
    stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
    add(label(NotebookConnectionChip.title(model.phase, now: Date(), in: .panel)))
    if let code = model.refusal { add(note(humanLabel(code), .systemRed)) }
    switch model.phase {
    case .unread: add(note("Reading"))
    case .unknown(let code):
      add(note(humanLabel(code), .systemRed))
      add(row([control("Refresh") { $0.open() }]))
    case .known(let status): show(status)
    }
  }

  private func show(_ status: NotebookConnectionStatus) {
    var ends = [NSView]()
    if case .here(let connection) = status.place { showShared(connection) }
    if case .here(let connection) = status.place, case .active = connection.state {
      ends.append(control("Revoke") { $0.revoke() })
    }
    if status.canDisconnect { ends.append(control("Disconnect") { $0.disconnect() }) }
    if !ends.isEmpty { add(row(ends)) }
    showChoice(status.setup)
  }

  private func showShared(_ connection: NotebookRunConnection) {
    add(lines(connection.names.map(Self.short)))
    var facts = [connection.access.label]
    if case .active(_, let items, _) = connection.state { facts.append(count(items, "item")) }
    facts.append(count(connection.calls, "call"))
    if connection.changed { facts.append("Notebook changed") }
    add(note(facts.joined(separator: " · ")))
  }

  private func showChoice(_ setup: NotebookSetup) {
    guard let catalog = model.catalog else { return }
    let line = NSBox()
    line.boxType = .separator
    add(line)
    let kinds = segments(NotebookShareKind.allCases.map(\.label), selected: NotebookShareKind.allCases.firstIndex(of: model.kind),
      name: "Can see", enabled: NotebookShareKind.allCases.map { !catalog.entries($0).isEmpty }) { model, index in
      model.pick(NotebookShareKind.allCases[index])
    }
    let entries = catalog.entries(model.kind)
    switch model.kind {
    case .pages: group("Can see", [kinds] + pages(entries))
    case .block, .page, .view: group("Can see", [kinds] + one(entries))
    }
    group("Can do", [segments(NotebookRunAccess.allCases.map(\.label), selected: NotebookRunAccess.allCases.firstIndex(of: model.access),
      name: "Can do", enabled: NotebookRunAccess.allCases.map { _ in true }) { model, index in
      model.access = NotebookRunAccess.allCases[index]
      model.onChange()
    }])
    group("For how long", [menu(NotebookShareTime.allCases.map(\.label), selected: NotebookShareTime.allCases.firstIndex(of: model.time),
      name: "For how long") { model, index in model.time = NotebookShareTime.allCases[index] }])
    showSetup(setup)
    let connect = control("Connect") { $0.connect() }
    connect.isMain = true
    connect.isEnabled = model.canConnect
    add(row([connect]))
  }

  private func one(_ entries: [NotebookCatalog.Entry]) -> [NSView] {
    let selected = entries.firstIndex { [$0.id] == model.share?.ids }
    let choice = menu(entries.map { Self.short($0.name) }, selected: selected, name: model.kind.label) { model, index in
      model.pick(NotebookShare(kind: model.kind, ids: [entries[index].id]))
    }
    guard let selected else { return [choice] }
    switch model.kind {
    case .block: return [choice, note(entries[selected].name)]
    case .view: return [choice] + files()
    case .page, .pages: return [choice, note(count(entries[selected].items, "block"))] + files()
    }
  }

  private func pages(_ entries: [NotebookCatalog.Entry]) -> [NSView] {
    let picked = Set(model.share?.ids ?? [])
    let boxes = NSStackView(views: entries.map { entry in
      let box = Button(Self.short(entry.name) + " · " + count(entry.items, "block")) { [weak model] in
        model?.toggle(page: entry.id)
      }
      box.setButtonType(.switch)
      box.state = picked.contains(entry.id) ? .on : .off
      return box
    })
    boxes.orientation = .vertical
    boxes.alignment = .leading
    return [scrolled(boxes, rows: entries.count)] + files()
  }

  /// The files go with the choice, so all are named before Connect, and no name is cut.
  private func files() -> [NSView] {
    guard let share = model.share, let files = model.catalog?.files(share), !files.isEmpty else { return [] }
    return [note("With " + count(files.count, "file")), lines(files)]
  }

  /// Connect writes a file, so that stands in sight; its path and its text are under Details.
  private func showSetup(_ setup: NotebookSetup) {
    guard !setup.changes.isEmpty else { return }
    let details: DetailsDisclosure
    if let shown, shown.setup == setup { details = shown.view } else {
      details = DetailsDisclosure(setup.details) { [weak self] in self?.onResize() }
      details.widthAnchor.constraint(equalToConstant: Self.width - 28).isActive = true
      shown = (setup, details)
    }
    group("Connect adds", [note(setup.changes.joined(separator: "\n")), details])
  }

  /// One choice or fact under its name.
  private func group(_ name: String, _ views: [NSView]) {
    let title = note(name)
    title.font = .systemFont(ofSize: 12, weight: .medium)
    title.textColor = WorkspaceType.body
    let group = NSStackView(views: [title] + views)
    group.orientation = .vertical
    group.alignment = .leading
    group.spacing = 4
    group.setAccessibilityElement(true)
    group.setAccessibilityRole(.group)
    group.setAccessibilityLabel(name)
    add(group)
    for view in views where view is NSScrollView { view.widthAnchor.constraint(equalToConstant: Self.width - 28).isActive = true }
    for view in views { view.widthAnchor.constraint(lessThanOrEqualToConstant: Self.width - 28).isActive = true }
  }

  private func lines(_ names: [String]) -> NSView {
    let rows = NSStackView(views: names.map { note($0) })
    rows.orientation = .vertical
    rows.alignment = .leading
    rows.spacing = 4
    return scrolled(rows, rows: names.count)
  }

  private func scrolled(_ content: NSStackView, rows: Int) -> NSView {
    guard rows > Self.rowsShown else { return content }
    let scroll = NSScrollView()
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    content.translatesAutoresizingMaskIntoConstraints = false
    scroll.documentView = content
    scroll.heightAnchor.constraint(equalToConstant: CGFloat(Self.rowsShown) * 22).isActive = true
    content.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor).isActive = true
    return scroll
  }

  private func add(_ view: NSView) {
    stack.addArrangedSubview(view)
    view.widthAnchor.constraint(lessThanOrEqualToConstant: Self.width - 28).isActive = true
    if view is NSScrollView || view is NSBox {
      view.widthAnchor.constraint(equalToConstant: Self.width - 28).isActive = true
    }
  }

  private func row(_ views: [NSView]) -> NSView {
    let row = NSStackView(views: views)
    row.spacing = 8
    return row
  }

  private func control(_ name: String, _ act: @escaping (NotebookConnectionModel) -> Void) -> Button {
    let button = Button(name) { [weak model] in if let model { act(model) } }
    button.isEnabled = model.action == nil
    return button
  }

  private func segments(
    _ names: [String], selected: Int?, name: String, enabled: [Bool],
    _ act: @escaping (NotebookConnectionModel, Int) -> Void
  ) -> NSView {
    let control = NotebookChoiceControl(labels: names) { [weak model] index in if let model { act(model, index) } }
    control.selectedSegment = selected ?? -1
    for (index, on) in enabled.enumerated() { control.setEnabled(on, forSegment: index) }
    control.setAccessibilityLabel(name)
    return control
  }

  private func menu(
    _ names: [String], selected: Int?, name: String, _ act: @escaping (NotebookConnectionModel, Int) -> Void
  ) -> NSView {
    let menu = NotebookChoiceMenu(names: names) { [weak model] index in if let model { act(model, index) } }
    menu.selectItem(at: selected ?? -1)
    menu.setAccessibilityLabel(name)
    return menu
  }

  private func note(_ text: String, _ color: NSColor = NotebookWorkspace.quiet) -> NSTextField {
    let field = NSTextField(wrappingLabelWithString: text)
    field.font = .systemFont(ofSize: 12)
    field.textColor = color
    field.maximumNumberOfLines = 6
    field.preferredMaxLayoutWidth = Self.width - 28
    return field
  }

  private func count(_ value: Int, _ noun: String) -> String { "\(value) \(noun)\(value == 1 ? "" : "s")" }

  private static func short(_ text: String) -> String {
    let line = text.split(whereSeparator: \.isNewline).first.map(String.init) ?? "Empty"
    return line.count > 48 ? line.prefix(48) + "…" : line
  }
}

@MainActor
private final class NotebookChoiceControl: NSSegmentedControl {
  private let pick: (Int) -> Void

  init(labels: [String], pick: @escaping (Int) -> Void) {
    self.pick = pick
    super.init(frame: .zero)
    segmentCount = labels.count
    trackingMode = .selectOne
    for (index, text) in labels.enumerated() { setLabel(text, forSegment: index) }
    target = self
    action = #selector(choose)
  }

  required init?(coder: NSCoder) { nil }

  @objc private func choose() { pick(selectedSegment) }
}

@MainActor
private final class NotebookChoiceMenu: NSPopUpButton {
  private let pick: (Int) -> Void

  init(names: [String], pick: @escaping (Int) -> Void) {
    self.pick = pick
    super.init(frame: .zero, pullsDown: false)
    // Two blocks may read the same, and a menu drops an item whose title it already has.
    for name in names { menu?.addItem(NSMenuItem(title: name, action: nil, keyEquivalent: "")) }
    target = self
    action = #selector(choose)
  }

  required init?(coder: NSCoder) { nil }

  @objc private func choose() { pick(indexOfSelectedItem) }
}
