// The pages open beside the main one, one under the other. The newest is on top.
import AppKit

extension NotebookViewState {
  /// The pages beside, in the order they are shown. Version 0.0.6 reads and writes `beside` alone, so that one keeps its
  /// form and its say: when 0.0.6 closed its page the list is over.
  var besideTargets: [NotebookBesideTarget] {
    get { beside.map { besidePages ?? [$0] } ?? [] }
    set { (beside, besidePages) = (newValue.first, newValue.isEmpty ? nil : newValue) }
  }
}

private final class NotebookBesideDocument: NSView {
  override var isFlipped: Bool { true }
}

/// A list whose rows are all shown leaves the wheel to the scroll view around it.
final class NotebookOutlineScrollView: NSScrollView {
  var isWhole = false

  override func scrollWheel(with event: NSEvent) {
    if isWhole { nextResponder?.scrollWheel(with: event) } else { super.scrollWheel(with: event) }
  }
}

/// Where a page beside keeps its place and its unsaved text: under the project and the page, apart from the main one.
final class NotebookBesidePreferences: NotebookPreferences {
  private static let state = "synth.notebook.workspace.v1."
  private let base: NotebookPreferences
  private let page: String

  /// A page can be open beside and stand under today, so each place keeps its own.
  init(_ base: NotebookPreferences, pageID: String, isDay: Bool) {
    (self.base, page) = (base, "synth.notebook." + (isDay ? "day" : "beside") + ".v1." + pageID + ".")
  }

  private func place(_ key: String) -> String? {
    guard key.hasPrefix(Self.state) else { return nil }
    return page + key.dropFirst(Self.state.count)
  }

  func string(forKey key: String) -> String? { place(key).flatMap { base.string(forKey: $0) } }
  func data(forKey key: String) -> Data? { place(key).flatMap { base.data(forKey: $0) } }
  func set(_ value: Any?, forKey key: String) { if let key = place(key) { base.set(value, forKey: key) } }
  func removeObject(forKey key: String) { if let key = place(key) { base.removeObject(forKey: key) } }
  func setAside(forKey key: String) -> Bool { place(key).map { base.setAside(forKey: $0) } ?? false }
  func forget(project: String) { removeObject(forKey: Self.state + project) }
}

/// One page beside: an outline with an editor, a save, a conflict and a draft of its own.
@MainActor
final class NotebookBesidePane: NSView {
  let pageID: String
  let page: NotebookWorkspace
  private let kept: NotebookBesidePreferences
  private lazy var closeButton = button("Close", symbol: "xmark", #selector(dismiss))
  private lazy var openButton = button("Open", symbol: "arrow.up.right.square", #selector(openPage))
  private let dayCapsule = NSView()
  private let dayBadge = NSTextField(labelWithString: "")
  private var revealed: (String?, CGFloat)?
  /// The title of a day under today, which is not closed by itself.
  let day: String?
  private var buttons: [(NSButton, String)] { (day == nil ? [(closeButton, "Close ")] : []) + [(openButton, "Open ")] }
  var onClose: (() -> Void)?
  var onOpen: (() -> Void)?

  init(pageID: String, day: String? = nil, host: NotebookWorkspace) {
    (self.pageID, self.day) = (pageID, day)
    kept = NotebookBesidePreferences(host.defaults, pageID: pageID, isDay: day != nil)
    page = NotebookWorkspace(agents: NSView(), defaults: kept)
    super.init(frame: .zero)
    page.host = host
    page.registerDrops()
    page.heading.font = .systemFont(ofSize: 14, weight: .semibold)
    page.tableScroll.isWhole = true
    dayCapsule.wantsLayer = true
    dayCapsule.layer?.cornerRadius = 6
    dayBadge.font = .systemFont(ofSize: 10.5, weight: .semibold)
    dayBadge.alignment = .center
    dayCapsule.addSubview(dayBadge)
    dayCapsule.isHidden = true
    for view in [page, dayCapsule] + buttons.map(\.0) as [NSView] { addSubview(view) }
    refreshDayBadge()
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(pageID:host:)") }

  private func button(_ word: String, symbol: String, _ action: Selector) -> NSButton {
    let control = NSButton(title: word, target: self, action: action)
    control.bezelStyle = .accessoryBarAction
    control.showsBorderOnlyWhileMouseInside = true
    control.font = .systemFont(ofSize: 11, weight: .medium)
    control.contentTintColor = NotebookWorkspace.quiet
    control.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    control.imagePosition = .imageLeading
    control.imageHugsTitle = true
    return control
  }

  private func refreshDayBadge() {
    guard let day, let text = NotebookDay.relativeBadge(day) ?? NotebookDay.weekdayShort(day) else {
      dayCapsule.isHidden = true
      return
    }
    let isToday = NotebookDay.isToday(day)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    dayBadge.stringValue = text
    dayBadge.textColor = isToday ? NotebookWorkspace.ink : NotebookWorkspace.quiet
    effectiveAppearance.performAsCurrentDrawingAppearance {
      dayCapsule.layer?.backgroundColor = (isToday
        ? NotebookWorkspace.chosenGround
        : NotebookWorkspace.softSurfaceColor(dark: dark)).cgColor
    }
    dayCapsule.isHidden = false
  }

  /// Reads the page. A text that was not saved before the app ended comes back with it.
  func start(at blockID: String?) {
    guard let host = page.host, let project = host.project else { return }
    page.selectProject(project)
    page.state.projectID = host.state.projectID
    page.state.pageID = pageID
    if let blockID, !page.state.dirty { page.state.blockID = blockID }
    page.saving.pace = host.saving.pace
    page.steps = host.steps
    page.tasks = host.tasks
    page.onOpenThread = { [weak host] in host?.onOpenThread?($0, $1) }
    page.onInlineTaskAction = { [weak host] in host?.onInlineTaskAction?($0, $1) }
    page.onSelectionChanged = { [weak host] _ in host?.notifySelection() }
    page.onResearchAction = { [weak host] in host?.onResearchAction?($0, $1) }
    page.images.load = { [weak host] path, reply in
      guard let load = host?.images.load else { return reply(.refused(NotebookPageImages.unavailable)) }
      load(path, reply)
    }
    page.setMode(.notebook)
    page.nameAsk()
    page.onRequest = { [weak host] request, reply in
      guard let send = host?.onRequest else { return reply(.failure(NotebookBridge.Failure.unavailable)) }
      send(request, reply)
    }
  }

  /// Leaves the page as a change of project does: the text is sent, and stays on this Mac until it is written. What is
  /// kept for the page is forgotten only when FORGETS, and never while it holds a text.
  func end(forgets: Bool) {
    let project = page.project
    let empty = !page.state.dirty && page.state.putAside.isEmpty && page.state.questionDraft == nil
    page.selectProject(nil)
    if forgets, empty, let project { kept.forget(project: project) }
    removeFromSuperview()
  }

  var controlsWidth: CGFloat {
    let badge = dayCapsule.isHidden ? 0 : ceil(dayBadge.fittingSize.width) + 16
    return badge + buttons.reduce(6) { $0 + ceil($1.0.fittingSize.width) + 6 }
  }

  /// As high as its rows.
  var fullHeight: CGFloat {
    let rows = page.table.numberOfRows
    return NotebookWorkspace.besideHead + (rows == 0 ? 60 : page.table.rect(ofRow: rows - 1).maxY)
      + NotebookWorkspace.besideFoot + 1
  }

  /// The place of the open line, when it is written in and is not where it was.
  func moved() -> NSRect? {
    guard page.window?.firstResponder === page.editor, page.editorScroll.superview != nil else { revealed = nil; return nil }
    let place = page.editorScroll.convert(page.editorScroll.bounds, to: superview)
    if let revealed, revealed == (page.state.blockID, place.height) { return nil }
    revealed = (page.state.blockID, place.height)
    return place
  }

  override func layout() {
    super.layout()
    refreshDayBadge()
    page.frame = NSRect(x: 0, y: 1, width: bounds.width, height: max(0, bounds.height - 1))
    var right = bounds.width - 9
    let name = page.heading.stringValue
    for (button, help) in buttons {
      let width = ceil(button.fittingSize.width) + 4
      button.frame = NSRect(x: right - width, y: max(0, bounds.height - 32), width: width, height: 24)
      button.toolTip = help + name
      button.setAccessibilityLabel(help + name)
      right -= width + 4
    }
    if !dayCapsule.isHidden {
      let width = ceil(dayBadge.fittingSize.width) + 12
      dayCapsule.frame = NSRect(x: max(12, right - width), y: max(0, bounds.height - 29), width: width, height: 18)
      dayBadge.frame = NSRect(x: 0, y: 2, width: width, height: 14)
    }
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    refreshDayBadge()
    needsDisplay = true
  }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    NotebookWorkspace.hairlineColor(dark: dark).setFill()
    NSRect(x: 0, y: 0, width: bounds.width, height: 1).fill()
    if bounds.height > NotebookWorkspace.besideHead {
      NotebookWorkspace.hairlineColor(dark: dark).withAlphaComponent(0.55).setFill()
      NSRect(x: 12, y: bounds.height - NotebookWorkspace.besideHead, width: max(0, bounds.width - 24), height: 1).fill()
    }
  }

  @objc private func dismiss() { onClose?() }
  @objc private func openPage() { onOpen?() }
}

@MainActor
final class NotebookBesideStack: NSView {
  private(set) var panes: [NotebookBesidePane] = []
  let scroll = NotebookOutlineScrollView()
  /// Stands in another list, which scrolls it and gives it its height.
  private let isWhole: Bool
  var onHeight: (() -> Void)?
  private let document = NotebookBesideDocument()
  private var heights: [CGFloat] = []
  private var focus: NSKeyValueObservation?

  init(isWhole: Bool = false) {
    self.isWhole = isWhole
    super.init(frame: .zero)
    scroll.isWhole = isWhole
    scroll.documentView = document
    scroll.hasVerticalScroller = !isWhole
    scroll.autohidesScrollers = true
    scroll.drawsBackground = false
    scroll.setAccessibilityLabel(isWhole ? "Earlier days" : "Pages beside")
    addSubview(scroll)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Use init(isWhole:)") }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    if isWhole { return }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    NotebookWorkspace.hairlineColor(dark: dark).setFill()
    bounds.fill()
    NotebookWorkspace.surfaceColor(dark: dark).setFill()
    scroll.frame.fill()
  }

  /// The keyboard went to another page, and with it what the panels work on.
  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    focus = window?.observe(\.firstResponder) { [weak self] _, _ in
      DispatchQueue.main.async { [weak self] in self?.panes.first?.page.host?.notifySelection() }
    }
  }

  func pane(of pageID: String) -> NotebookBesidePane? { panes.first { $0.pageID == pageID } }

  func add(_ pane: NotebookBesidePane, at index: Int) {
    panes.insert(pane, at: min(index, panes.count))
    document.addSubview(pane)
    needsLayout = true
  }

  /// Takes away the pages that are not in KEPT, because they are closed or because the whole project is left.
  func keep(_ kept: [NotebookBesideTarget], leaves: Bool = false) {
    let names = Set(kept.map(\.pageID))
    let gone = panes.filter { !names.contains($0.pageID) }
    guard !gone.isEmpty else { return }
    panes.removeAll { !names.contains($0.pageID) }
    for pane in gone {
      pane.page.putWaitingAside()
      if !leaves { pane.page.host?.takeDrafts(of: pane.page) }
      pane.end(forgets: !leaves)
    }
    needsLayout = true
  }

  func redraw() {
    guard let first = panes.first, let tasks = first.page.host?.tasks else { return }
    for pane in panes {
      pane.page.tasks = tasks
      pane.page.redrawRows()
    }
    measure()
  }

  func reveal(_ pageID: String) {
    layoutSubtreeIfNeeded()
    guard let pane = pane(of: pageID) else { return }
    document.scrollToVisible(NSRect(x: 0, y: pane.frame.minY, width: 1, height: min(pane.frame.height, scroll.contentSize.height)))
  }

  var fullHeight: CGFloat { panes.reduce(0) { $0 + $1.fullHeight } }

  /// The rows of a page changed. The pages under it move, and the line that is written stays in sight.
  func measure() {
    if panes.map(\.fullHeight) != heights {
      needsLayout = true
      layoutSubtreeIfNeeded()
      onHeight?()
    }
    let list = isWhole ? superview ?? document : document
    for pane in panes {
      if let place = pane.moved() { list.scrollToVisible(list.convert(place, from: document)) }
    }
  }

  /// A key for the page that has the keyboard. Nil when the key belongs to the whole notebook.
  func answer(_ event: NSEvent) -> Bool? {
    let focus = window?.firstResponder
    let holder = panes.first {
      (focus as? NSView)?.isDescendant(of: $0) == true || focus === window && $0.page.powerState.tableHeld
    }
    guard let page = holder?.page else { return nil }
    let key = event.charactersIgnoringModifiers?.lowercased() ?? ""
    let own: Bool
    switch event.modifierFlags.intersection(.deviceIndependentFlagsMask) {
    case [.command]: own = ["s", "z", "x", "c", "v", "a"].contains(key)
    case [.command, .shift]: own = ["z", "v"].contains(key)
    case [.control]: own = key == " "
    default: own = event.keyCode == 53
    }
    return own ? page.performKeyEquivalent(with: event) : nil
  }

  override func layout() {
    super.layout()
    let edge: CGFloat = isWhole ? 0 : 1
    scroll.frame = NSRect(x: edge, y: 0, width: max(0, bounds.width - edge), height: max(0, bounds.height - edge))
    let width = scroll.contentSize.width
    // Lines are broken for the width first, and that gives the height.
    var y: CGFloat = 0
    for pane in panes {
      pane.setFrameSize(NSSize(width: width, height: pane.frame.height))
      pane.layoutSubtreeIfNeeded()
      pane.frame = NSRect(x: 0, y: y, width: width, height: pane.fullHeight)
      y = pane.frame.maxY
    }
    heights = panes.map(\.fullHeight)
    document.frame = NSRect(x: 0, y: 0, width: width, height: y)
  }
}

@MainActor
extension NotebookWorkspace {
  static let besideHead: CGFloat = 40
  static let besideFoot: CGFloat = 26
  /// What a page beside asks of the main one, because the answer is another page or a list.
  private static let passed = ["beside", "today", "history", "search", "links", "backlinks", "claims", "capture", "page-create"]

  /// True when ACTION is not a request of this page's own outline and was passed on.
  func passes(_ action: String, pageID: String?, blockID: String?, text: String?, navigateTo: String?) -> Bool {
    if action == "beside" {
      if let pageID { (host ?? self).showBeside(pageID, blockID: navigateTo) }
      return true
    }
    guard let host, Self.passed.contains(action) else { return false }
    host.request(action, pageID: pageID, blockID: blockID, text: text, navigateTo: navigateTo)
    return true
  }

  /// Opens a page beside, on top. One that is open already keeps its place and goes to the block.
  func showBeside(_ pageID: String, blockID: String?) {
    if let pane = besideView.pane(of: pageID) {
      if let blockID { pane.page.goTo(blockID) }
      besideView.reveal(pageID)
      return
    }
    state.besideTargets.insert(NotebookBesideTarget(pageID: pageID, blockID: blockID), at: 0)
    addBeside(pageID, at: 0, blockID: blockID)
    besideView.reveal(pageID)
    remember()
  }

  /// The pages of the last run, in their order.
  func restoreBeside() {
    for target in state.besideTargets where besideView.pane(of: target.pageID) == nil {
      addBeside(target.pageID, at: besideView.panes.count, blockID: nil)
    }
  }

  private func addBeside(_ pageID: String, at index: Int, blockID: String?) {
    let pane = NotebookBesidePane(pageID: pageID, host: self)
    pane.onClose = { [weak self] in self?.closeBeside(pageID) }
    pane.onOpen = { [weak self, weak pane] in
      guard let pane else { return }
      pane.page.afterSave { self?.navigate(pageID: pageID, blockID: pane.page.state.blockID) }
    }
    besideView.add(pane, at: index)
    besideView.isHidden = false
    needsLayout = true
    layoutSubtreeIfNeeded()
    pane.start(at: blockID)
  }

  private func goTo(_ blockID: String) {
    guard !busy, blockID != state.blockID, settled({ [weak self] in self?.goTo(blockID) }), !state.dirty else { return }
    request("page", pageID: state.pageID, navigateTo: blockID)
  }

  /// Closes one page, after its text is saved. A text that cannot be saved keeps its page open.
  func closeBeside(_ pageID: String) {
    guard let page = besideView.pane(of: pageID)?.page else { return }
    if page.titling != nil, !page.heading.stringValue.trimmingCharacters(in: .whitespaces).isEmpty {
      page.commitTitle()
      if page.titling != nil { return }
    }
    page.afterSave { [weak self] in self?.removeBeside(pageID) }
  }

  private func removeBeside(_ pageID: String) {
    let focus = window?.firstResponder as? NSView
    let held = besideView.pane(of: pageID).map { focus?.isDescendant(of: $0) == true } ?? false
    let kept = state.besideTargets.filter { $0.pageID != pageID }
    if kept.isEmpty { closeBeside() } else { state.besideTargets = kept }
    besideView.keep(kept)
    if held { window?.makeFirstResponder(table) }
    remember()
  }

  /// A page beside is closed. The texts it kept, which nothing else has, come to the main page.
  func takeDrafts(of page: NotebookWorkspace) {
    for text in page.state.putAside.reversed() { state.keep(text) }
    page.state.putAside = []
    // The main page has room for one. With another one there, this one stays with its page.
    if state.questionDraft == nil, let draft = page.state.questionDraft {
      state.questionDraft = draft
      page.state.questionDraft = nil
    }
    remember()
  }

  /// The page beside is not in the notebook any more, for example because its making was undone.
  func lost(_ page: NotebookWorkspace) {
    guard let pane = hosted.first(where: { $0.page === page }) else { return }
    if page.state.dirty {
      page.putAside(page.state.draft)
      page.state.draft = page.state.original
      (page.state.saving, page.state.sent) = (nil, nil)
      page.updating = true
      page.editor.string = page.state.original
      page.updating = false
    }
    if pane.day == nil { removeBeside(pane.pageID) } else { removeDay(pane.pageID) }
    status.stringValue = "Page not in notebook"
  }

  // MARK: One project, several pages

  var family: [NotebookWorkspace] {
    let main = host ?? self
    return [main] + main.hosted.map(\.page)
  }
  var stacks: [NotebookBesideStack] { [besideView, daysView] }
  /// The pages that this one shows beside it and under it.
  var hosted: [NotebookBesidePane] { stacks.flatMap(\.panes) }

  /// A page was read or changed. Every change is a revision of the whole project, so a page that shows an older revision is read again.
  func tellOthers() {
    guard let revision = response?.revision else { return }
    for other in family where other !== self {
      guard other.response != nil, other.response?.revision != revision else { continue }
      other.saving.stretch = nil
      DispatchQueue.main.async { [weak other] in other?.catchUp(to: revision) }
    }
  }

  /// Text that is not saved is left alone. Its own save then finds the newer revision, and compares.
  /// REVISION is given when the page that made it may be closed by now.
  func catchUp(to revision: String? = nil) {
    guard let own = response?.revision,
      revision.map({ $0 != own }) ?? family.contains(where: { !$0.isFarDay && ($0.response?.revision ?? own) != own }),
      !isFarDay,
      !busy, saving.token == nil, !state.dirty, draftConflict == nil, titling == nil, matches == nil,
      !editor.hasMarkedText()
    else { return }
    reload()
  }

  func layoutBeside() {
    for view in subviews { view.isHidden = view !== split }
    split.frame = bounds
    arrangeSplit()
    notebookContent.frame = notebook.bounds
    layoutNotebook()
  }

  /// The page as it stands beside: its name, its rows and what its text needs.
  func layoutBesidePage() {
    let own: [NSView] = [heading, tableScroll, status, moreButton]
    for view in notebookContent.subviews where view !== saveButton && view !== discardButton {
      view.isHidden = !own.contains(view)
    }
    let (width, height) = (notebookContent.bounds.width, notebookContent.bounds.height)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    notebookContent.layer?.backgroundColor = studioPalette.paper(dark).cgColor
    let controls = (superview as? NotebookBesidePane)?.controlsWidth ?? 0
    let more = max(0, width - controls - 34)
    moreButton.imagePosition = .imageOnly
    moreButton.frame = NSRect(x: more, y: max(0, height - 32), width: 25, height: 25)
    heading.frame = NSRect(x: 12, y: max(0, height - 31), width: max(0, more - 16), height: 21)
    tableScroll.frame = NSRect(
      x: 0, y: Self.besideFoot, width: width, height: max(0, height - Self.besideHead - Self.besideFoot))
    fitColumns()
    var right = width - 8
    for button in [discardButton, saveButton] where !button.isHidden {
      button.imagePosition = .imageLeading
      let size = ceil(button.fittingSize.width)
      button.frame = NSRect(x: right - size, y: 2, width: size, height: 22)
      right -= size + 4
    }
    status.frame = NSRect(x: 12, y: 4, width: max(0, right - 16), height: 17)
  }
}
