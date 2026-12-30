// One project, thread and page navigator is shared by the three workspace modes.
import AppKit

struct NotebookRecentProject: Codable, Equatable {
  let id: String
  let title: String
  let path: String
  var workingDirectory: String?
}

struct NotebookThreadLink: Codable, Equatable {
  let id: String
  let parent: String?
  let title: String
  var state: String
  var pinned: Bool? = nil
  /// Only the search has it.
  var archived: Bool? = nil
  /// A search says it of a thread that belongs to no project.
  var projectless: Bool? = nil
  var lastEvent: Date? = nil
}

@MainActor
final class NotebookProjectTree: NSView {
  private let viewport = NSScrollView()
  private let rows = NotebookTreeRows()
  private let picker = NSPopUpButton(frame:.zero,pullsDown:false)
  /// The search shares the thread, page and project keyboard path.
  let finder = NSSearchField()
  var query: String { finder.isHidden ? "" : finder.stringValue.trimmingCharacters(in:.whitespaces) }
  var codingThreadMenu: ((String) -> NSMenu?)?
  var codingThreadMatches: ((NotebookThreadLink,String) -> Bool)?
  /// The words of the search, also when they are gone. The threads that the list does not have come with `showFound`.
  var onFind: ((String) -> Void)?
  var localMatches: ((String) -> [NotebookWorkspaceSearch.Hit])?
  var onHistory: (() -> Void)?
  private var found = [NotebookThreadLink]()
  private var finding = false
  /// What the search could not show.
  private var foundNote: String?
  /// The last row of a list of coding threads that was cut.
  private var olderRow: String?
  private var actions = [() -> Void]()
  private var buttons = [NotebookTreeButton]()
  private weak var previousFocus: NSResponder?
  var onEscape: (() -> Void)?
  private var selectedThread: String?
  private var selectedCodingThread: String?
  private var selectedPage: String?
  private var threads = [NotebookThreadLink]()
  private var codingThreads = [NotebookThreadLink]()
  struct ExperimentSection: Equatable {
    let key, name: String
    let tint: NotebookGroupTint
    let members: Set<String>
  }
  private var sections = [ExperimentSection]()
  private var foldIdle = false
  private var expandedIdle = Set<String>()

  func setIdleFolding(_ enabled: Bool) {
    guard enabled != foldIdle else { return }
    foldIdle = enabled
    expandedIdle.removeAll()
    rebuild()
  }

  static func foldedMembers(_ members: [NotebookThreadLink], selected: String?) -> [NotebookThreadLink] {
    guard members.allSatisfy({ $0.state.isEmpty }) else { return members }
    return members.filter { $0.pinned == true || $0.id == selected }
  }

  private func toggleIdle(_ key: String) {
    if !expandedIdle.insert(key).inserted { expandedIdle.remove(key) }
    rebuild()
  }

  func showGroups(_ items: [ExperimentSection]) {
    guard sections != items else { return }
    sections = items
    expandedIdle.formIntersection(items.map(\.key))
    rebuild()
  }
  private enum Scope: String, CaseIterable {
    case all = "Threads", unread = "Unread", active = "Working", review = "Needs review", pinned = "Pinned"
    func matches(_ link: NotebookThreadLink) -> Bool {
      switch self {
      case .all: return true
      case .unread: return link.state == "Unread"
      case .active: return ["Working", "Queued"].contains(link.state)
      case .review: return ["Review", "Failed", "Paused"].contains(link.state)
      case .pinned: return link.pinned == true
      }
    }
  }
  private var scope = Scope.all
  private func chooseScope() {
    guard let button = buttons.first(where: { $0.identifier?.rawValue == "filter-threads" }) else { return }
    let menu = NSMenu()
    for choice in Scope.allCases {
      let count = codingThreads.filter { $0.archived != true && choice.matches($0) }.count
      let item = menu.addItem(withTitle: choice.rawValue + " · " + String(count), action: #selector(changeScope(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = choice.rawValue
      item.state = scope == choice ? .on : .off
    }
    menu.popUp(positioning: nil, at: .zero, in: button)
  }
  @objc private func changeScope(_ item: NSMenuItem) {
    guard let name = item.representedObject as? String, let next = Scope(rawValue: name) else { return }
    scope = next
    rebuild()
  }
  private let symbols = ["Review":"circle.fill","Paused":"pause.circle","Working":"clock",
    "Queued":"clock.arrow.circlepath","Failed":"exclamationmark.circle","Unread":"circlebadge.fill"]
  private func codingTitle(_ thread: NotebookThreadLink) -> String {
    thread.title == "New thread" && thread.pinned != true ? "Untitled" : thread.title
  }
  /// Use the recorded time only for names that would look the same. Threads
  /// with no timestamp or a colliding timestamp still need distinct labels.
  private func stamps(_ list: [NotebookThreadLink]) -> [String: String] {
    var result = [String: String]()
    let calendar = Calendar.current
    for group in Dictionary(grouping: list, by: { codingTitle($0) }).values where group.count > 1 {
      let labels = group.map { item -> String in
        guard let date = item.lastEvent else { return "" }
        return calendar.isDateInToday(date)
          ? date.formatted(date: .omitted, time: .shortened)
          : date.formatted(.dateTime.month(.abbreviated).day())
      }
      if !labels.contains("") && Set(labels).count == labels.count {
        for (row, label) in zip(group, labels) { result[row.id] = label }
      } else {
        // The visible order changes when pinning or selecting a thread.
        for (index, row) in group.sorted(by: { $0.id < $1.id }).enumerated() {
          result[row.id] = "#\(index + 1)"
        }
      }
    }
    return result
  }

  private var pages = [NotebookPage]()
  private var projects = [NotebookRecentProject]()
  private var firstProject = 0
  private var folded = Set<String>()
  private var width: CGFloat = 0
  var onCommand: ((String,String?) -> Void)?
  var onProject: ((NotebookRecentProject) -> Void)?
  var onFolds: (([String]) -> Void)?
  var isOverlay = false
  /// The height at the foot that its host keeps for its own controls.
  var foot: CGFloat = 0 { didSet { needsLayout = true } }
  private var todayIsOpen = false
  /// Only what the window shows is marked: the chat, the page, or both beside each other.
  var mode = NotebookMode.split {
    didSet { if oldValue != mode { rebuild() } }
  }
  /// The chat is with Manager, so it is with none of the threads.
  var managerIsOpen = false {
    didSet { if oldValue != managerIsOpen { rebuild() } }
  }
  var unifiedCodingMode = false {
    didSet { if oldValue != unifiedCodingMode { rebuild() } }
  }

  override init(frame: NSRect) {
    super.init(frame:frame)
    wantsLayer = true
    setAccessibilityLabel("Workspace sidebar")
    picker.isBordered = false
    picker.font = .systemFont(ofSize:14,weight:.semibold)
    picker.target = self
    picker.action = #selector(chooseProject)
    picker.setAccessibilityLabel("Recent projects")
    picker.cell?.lineBreakMode = .byTruncatingTail
    addSubview(picker)
    finder.isHidden = true
    finder.focusRingType = .none
    finder.placeholderString = "Search workspace"
    finder.setAccessibilityLabel("Search workspace")
    finder.delegate = self
    addSubview(finder)
    viewport.drawsBackground = false
    viewport.hasVerticalScroller = true
    viewport.autohidesScrollers = true
    viewport.documentView = rows
    addSubview(viewport)
  }

  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    let dark = effectiveAppearance.bestMatch(from:[.aqua,.darkAqua]) == .darkAqua
    layer?.backgroundColor = studioPalette.rail(dark).cgColor
    picker.frame = NSRect(x:14,y:bounds.height-41,width:max(0,bounds.width-26),height:28)
    finder.frame = NSRect(x:12,y:bounds.height-77,width:max(0,bounds.width-24),height:26)
    let top: CGFloat = finder.isHidden ? 51 : 85
    viewport.frame = NSRect(x:0,y:foot,width:bounds.width,height:max(0,bounds.height-top-foot))
    if abs(width-viewport.contentSize.width) > 1 {
      width = viewport.contentSize.width
      rebuild()
    }
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    refreshPalette()
  }

  func refreshPalette() {
    needsLayout = true
    rebuild()
  }

  func bind(_ recent: [NotebookRecentProject], folds: [String], bound: Bool = true) {
    endFind()
    projects = recent
    firstProject = bound && !projects.isEmpty ? 0 : 1
    pages = []
    threads = []
    folded = Set(folds)
    selectedThread = nil
    selectedPage = nil
    todayIsOpen = false
    picker.removeAllItems()
    picker.toolTip = nil
    picker.setAccessibilityHelp(nil)
    if firstProject == 1 {
      picker.addItem(withTitle: "Projects")
      picker.item(at: 0)?.image = NSImage(systemSymbolName: "folder", accessibilityDescription: nil)
    }
    for project in projects {
      let item = NSMenuItem(title:project.title,action:nil,keyEquivalent:"")
      item.image = NSImage(systemSymbolName:"folder",accessibilityDescription:nil)
      item.toolTip = project.path
      picker.menu?.addItem(item)
    }
    picker.selectItem(at:0)
    picker.menu?.addItem(.separator())
    for name in ["Open project…","New notebook…","Research examples…"] {
      picker.menu?.addItem(withTitle:name,action:nil,keyEquivalent:"")
    }
    viewport.contentView.scroll(to:.zero)
    rebuild()
  }

  func showNotebookFailure(_ reason: String) {
    guard firstProject == 1, let title = picker.item(at: 0) else { return }
    title.title = "Notebook unavailable"
    title.image = NSImage(systemSymbolName: "exclamationmark.triangle", accessibilityDescription: nil)
    title.toolTip = reason
    picker.toolTip = reason
    picker.setAccessibilityHelp(reason)
    picker.synchronizeTitleAndSelectedItem()
  }

  @objc private func chooseProject() {
    let index = picker.indexOfSelectedItem - firstProject
    picker.selectItem(at:0)
    if projects.indices.contains(index) {
      if index != 0 || firstProject == 1 { onProject?(projects[index]) }
      return
    }
    let command = index - projects.count - 1
    let choices = ["open","create","example"]
    if choices.indices.contains(command) { onCommand?(choices[command],nil) }
  }

  func showThreads(_ list: [NotebookThreadLink], selected: String?) {
    guard threads != list || selectedThread != selected else { return }
    threads = list
    if selected != selectedThread {
      var parent = list.first(where:{ $0.id == selected })?.parent
      var seen = Set<String>()
      while let id = parent, seen.insert(id).inserted {
        folded.remove(id)
        parent = list.first(where:{ $0.id == id })?.parent
      }
    }
    selectedThread = selected
    rebuild()
  }

  /// The conversation ID, of the notebook or of the app, when the list has it.
  func link(_ id: String) -> NotebookThreadLink? { (threads + codingThreads).first { $0.id == id } }

  /// The conversation that copied words name.
  func link(named name: String) -> NotebookThreadLink? { codingThreads.first { NotebookOrigin.name($0.id) == name } }

  func showCodingThreads(_ list: [NotebookThreadLink], selected: String?, older: String? = nil) {
    guard codingThreads != list || selectedCodingThread != selected || olderRow != older else { return }
    let previous = codingThreads
    let sameSelection = selectedCodingThread == selected && olderRow == older
    codingThreads = list
    olderRow = older
    selectedCodingThread = selected
    if sameSelection && refreshStatuses(from: previous) { return }
    rebuild()
  }

  /// A turn starting or finishing is a row change. Keep scroll, key focus and the other rows.
  private func refreshStatuses(from previous: [NotebookThreadLink]) -> Bool {
    guard sections.isEmpty, scope == .all, mode == .agents, finder.isHidden, threads.isEmpty,
          codingThreads.count == previous.count,
          Set(codingThreads.map { codingTitle($0) }).count == codingThreads.count else { return false }
    var changes = [(NotebookTreeButton, NotebookThreadCell, NotebookThreadLink)]()
    for (old, item) in zip(previous, codingThreads) where old != item {
      var copy = old
      copy.state = item.state
      guard copy == item, item.archived != true, !item.title.isEmpty,
            let button = buttons.first(where: { $0.identifier?.rawValue == "coding-thread-" + item.id }),
            let cell = button.cell as? NotebookThreadCell else { return false }
      changes.append((button, cell, item))
    }
    for (button, cell, item) in changes {
      let name = codingTitle(item)
      let title = item.state.isEmpty ? name : name + " · " + item.state
      cell.detail = symbols[item.state] == nil ? "" : item.state
      button.image = NotebookTreeSymbol.image(symbols[item.state] ?? (item.pinned == true ? "pin" : "bubble.left"))
      button.toolTip = title
      button.setAccessibilityLabel(title)
      button.menu = codingThreadMenu?(item.id)
      button.needsDisplay = true
    }
    return true
  }

  /// What was FOUND for WORDS. The person may look for others by now.
  func showFound(_ list: [NotebookThreadLink], note: String?, for words: String) {
    guard words == query else { return }
    found = list
    finding = false
    foundNote = note
    rebuild()
  }

  private func queryChanged() {
    found = []
    finding = !query.isEmpty && onFind != nil
    foundNote = nil
    onFind?(query)
    rebuild()
  }

  /// The day's page has its own place above the list, and is marked there.
  func showPages(_ list: [NotebookPage], selected: String?, today: Bool = false) {
    let page = today ? nil : selected
    guard pages != list || page != selectedPage || today != todayIsOpen else { return }
    pages = list
    selectedPage = page
    todayIsOpen = today
    rebuild()
  }

  private func toggle(_ key: String) {
    if !folded.insert(key).inserted { folded.remove(key) }
    onFolds?(folded.sorted())
    rebuild()
  }

  func focusCurrent() {
    guard let window, !buttons.isEmpty else { return }
    if let before = window.firstResponder as? NSView, !before.isDescendant(of:self) {
      previousFocus = before
    }
    let current = (managerIsOpen ? buttons.firstIndex { $0.identifier?.rawValue == "manager" } : nil)
      ?? selectedCodingThread.flatMap { id in
      buttons.firstIndex { $0.identifier?.rawValue == "coding-thread-"+id }
    } ?? selectedThread.flatMap { id in
      buttons.firstIndex { $0.identifier?.rawValue == "thread-"+id }
    }
    focus(current ?? 0)
  }

  func find() {
    if finder.isHidden {
      let before = window?.firstResponder
      let owner = (before as? NSTextView).flatMap { $0.isFieldEditor ? $0.delegate as? NSResponder : nil } ?? before
      if (owner as? NSView)?.isDescendant(of:self) != true { previousFocus = owner }
      finder.isHidden = false
      needsLayout = true
      layoutSubtreeIfNeeded()
    }
    window?.makeFirstResponder(finder)
    finder.selectText(nil)
  }

  private func clearSearch() {
    finder.stringValue = ""
    queryChanged()
    window?.makeFirstResponder(finder)
  }

  func endFind() {
    guard !finder.isHidden else { return }
    finder.stringValue = ""
    finder.isHidden = true
    needsLayout = true
    queryChanged()
  }

  private func focus(_ index: Int) {
    guard buttons.indices.contains(index) else { return }
    let button = buttons[index]
    window?.makeFirstResponder(button)
    button.scrollToVisible(button.bounds)
  }

  private func navigate(_ key: UInt16, from sender: NotebookTreeButton?) -> Bool {
    guard let index = buttons.firstIndex(where: { $0 === sender }) else { return false }
    switch key {
    case 126: focus(max(0,index-1))
    case 125: focus(min(buttons.count-1,index+1))
    case 115: focus(0)
    case 119: focus(buttons.count-1)
    case 36, 76, 49: buttons[index].performClick(nil)
    case 53:
      let prior = previousFocus
      previousFocus = nil
      endFind()
      onEscape?()
      window?.makeFirstResponder(prior)
    default: return false
    }
    return true
  }

  @objc private func run(_ sender: NSButton) {
    guard actions.indices.contains(sender.tag), buttons[sender.tag] === sender else { return }
    actions[sender.tag]()
  }

  private func rebuild() {
    guard width > 10 else { return }
    let oldTop = viewport.contentView.bounds.minY
    let oldFocus = buttons.firstIndex { $0 === window?.firstResponder }
    let oldID = oldFocus.flatMap { buttons[$0].identifier }
    buttons.removeAll(keepingCapacity:true)
    rows.subviews.forEach { $0.removeFromSuperview() }
    actions.removeAll(keepingCapacity:true)
    var y: CGFloat = 0
    // Two threads or pages may have one title. Each control is heard under a name of its own.
    var heard = Set<String>()
    func name(_ wanted: String) -> String {
      var (name,count) = (wanted,1)
      while !heard.insert(name).inserted { count += 1; name = wanted + " · \(count)" }
      return name
    }
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    func badge(_ text: String, at rightX: CGFloat, y rowY: CGFloat, accent: Bool = false) {
      let pill = NSView()
      pill.wantsLayer = true
      pill.layer?.cornerRadius = 6
      let label = NSTextField(labelWithString: text)
      label.font = .monospacedDigitSystemFont(ofSize: 10.5, weight: accent ? .semibold : .medium)
      label.textColor = accent ? NotebookWorkspace.ink : NotebookWorkspace.quiet
      label.alignment = .center
      let w = max(18, ceil(label.fittingSize.width) + 10)
      pill.frame = NSRect(x: max(12, rightX - w), y: rowY + 6, width: w, height: 17)
      label.frame = NSRect(x: 0, y: 1, width: w, height: 14)
      effectiveAppearance.performAsCurrentDrawingAppearance {
        pill.layer?.backgroundColor = (accent
          ? NotebookWorkspace.chosenGround
          : (dark ? NSColor(calibratedWhite: 1.0, alpha: 0.07) : NSColor(calibratedWhite: 0.0, alpha: 0.05))).cgColor
      }
      pill.addSubview(label)
      rows.addSubview(pill)
    }
    func control(_ text: String,_ icon: String,at x: CGFloat = 11,span: CGFloat? = nil,
      selected: Bool = false,label: String? = nil,hint: String? = nil,key: String? = nil,
      status: String = "", action: @escaping () -> Void) {
      let button = NotebookTreeButton(frame: .zero)
      let shortcut = mode == .agents && unifiedCodingMode ?
        ["new-thread":"⌘N", "find-thread":"⌘K"][key ?? ""] : nil
      if shortcut != nil || key?.hasPrefix("coding-thread-") == true || !status.isEmpty {
        let cell = NotebookThreadCell(textCell: "")
        cell.detail = shortcut ?? status
        cell.isShortcut = shortcut != nil
        button.cell = cell
      }
      button.title = text.isEmpty ? "" : "  " + text
      button.target = self
      button.action = #selector(run(_:))
      button.isBordered = false
      button.setButtonType(.momentaryChange)
      button.alignment = text.isEmpty ? .center:.left
      button.font = .systemFont(ofSize:unifiedCodingMode ? 14 : 13,weight:selected ? .semibold:.regular)
      button.lineBreakMode = .byTruncatingTail
      button.image = NotebookTreeSymbol.image(icon)
      button.imagePosition = text.isEmpty ? .imageOnly:.imageLeading
      button.imageHugsTitle = true
      button.isSelectedRow = selected
      button.contentTintColor = selected ? NotebookWorkspace.ink : NotebookWorkspace.quiet
      button.frame = NSRect(x:x,y:y,width:max(0,span ?? (width-15-x)),height:mode == .agents ? 34 : 29)
      button.setAccessibilityLabel(name(label ?? text))
      button.toolTip = hint ?? label ?? text
      let index = actions.count
      button.tag = index
      button.setAccessibilitySelected(selected)
      button.identifier = key.map(NSUserInterfaceItemIdentifier.init(rawValue:))
      button.onKey = { [weak self, weak button] code in self?.navigate(code, from: button) ?? false }
      buttons.append(button)
      actions.append(action)
      if selected {
        let highlight = NSView(frame:button.frame.insetBy(dx:-4,dy:0))
        highlight.wantsLayer = true
        highlight.layer?.cornerRadius = 6
        effectiveAppearance.performAsCurrentDrawingAppearance {
          highlight.layer?.backgroundColor = NotebookWorkspace.selectionGround.cgColor
        }
        let accentBar = NSView(frame: NSRect(x: 0, y: 5, width: 2.5, height: max(0, highlight.bounds.height - 10)))
        accentBar.wantsLayer = true
        accentBar.layer?.cornerRadius = 1.25
        effectiveAppearance.performAsCurrentDrawingAppearance {
          accentBar.layer?.backgroundColor = self.studioPalette.accent(dark).cgColor
        }
        highlight.addSubview(accentBar)
        rows.addSubview(highlight)
      }
      rows.addSubview(button)
    }
    func item(_ title: String,_ image: String,_ action: String,selected: Bool = false,key: String? = nil) {
      control(title,image,selected:selected,key:key ?? action) { [weak self] in self?.onCommand?(action,nil) }
      y += 30
    }
    func group(_ key: String,_ name: String,_ create: String,count: Int? = nil) -> Bool {
      y += 10
      let rule = NSView(frame: NSRect(x: 12, y: y, width: max(0, width - 24), height: 1))
      rule.wantsLayer = true
      effectiveAppearance.performAsCurrentDrawingAppearance {
        rule.layer?.backgroundColor = NotebookWorkspace.hairlineColor(dark: dark).cgColor
      }
      rows.addSubview(rule)
      y += 5
      let finds = key == "threads" && unifiedCodingMode
      let headerRight = width - (finds ? 73 : 45)
      let showsCount = (count ?? 0) > 0
      control(name,folded.contains(key) ? "chevron.right":"chevron.down",span:max(0,headerRight - 11 - (showsCount ? 30 : 0)),
        label:(folded.contains(key) ? "Show ":"Hide ") + name) { [weak self] in self?.toggle(key) }
      if let count, count > 0 { badge(String(count), at: headerRight, y: y) }
      if finds {
        control("","magnifyingglass",at:width-69,span:26,label:"Search workspace") { [weak self] in self?.find() }
      }
      control("","plus",at:width-41,span:26,label:name + (create == "new-thread" ? ", new thread":", new page"),
        hint:create == "new-thread" ? "New thread":"New page") {
        [weak self] in self?.onCommand?(create,nil)
      }
      y += 30
      return !folded.contains(key)
    }

    let chat = mode != .notebook, page = mode != .agents
    func ends() {
      rows.frame = NSRect(x:0,y:0,width:width,height:y+16)
      viewport.contentView.scroll(to:NSPoint(x:0,y:min(oldTop,max(0,y-viewport.contentSize.height))))
      if let oldFocus, !buttons.isEmpty {
        let restored = oldID.flatMap { key in buttons.firstIndex { $0.identifier == key } }
        focus(restored ?? min(oldFocus,buttons.count-1))
      }
    }
    var stamps = [String: String]()
    func codingRow(_ thread: NotebookThreadLink, grouped: Bool = false) {
      let symbol = symbols[thread.state] ?? (thread.pinned == true ? "pin":"bubble.left")
      let display = codingTitle(thread)
      let name = !query.isEmpty && thread.projectless == true ? display + " · No project" : display
      let stamp = stamps[thread.id]
      let status = symbols[thread.state] == nil ? "" : thread.state
      let title = [name, stamp ?? "", thread.state].filter { !$0.isEmpty }.joined(separator: " · ")
      let prefix = status.isEmpty ? "" : stamp.map { $0 + "  " } ?? ""
      control(prefix + name,symbol,at: grouped ? 25 : 14,selected:chat && !managerIsOpen && selectedCodingThread == thread.id,label:title,
        key:"coding-thread-"+thread.id, status: status.isEmpty ? (stamp ?? "") : status) { [weak self] in
        self?.endFind()
        self?.onCommand?("coding-thread",thread.id)
      }
      buttons.last?.menu = codingThreadMenu?(thread.id)
      y += mode == .agents ? 37 : 30
    }
    func nothing(_ text: String) {
      let line = NSTextField(labelWithString:text)
      line.font = .systemFont(ofSize:13)
      line.textColor = NotebookWorkspace.quiet
      line.frame = NSRect(x:16,y:y+6,width:max(0,width-32),height:18)
      rows.addSubview(line)
      y += 30
    }
    if !query.isEmpty {
      let known = codingThreads.filter { codingThreadMatches?($0,query) == true }
      let ids = Set(known.map(\.id))
      let matches = known + found.filter { !ids.contains($0.id) }
      stamps = self.stamps(matches)
      for thread in matches { codingRow(thread) }
      for thread in threads where thread.title.localizedCaseInsensitiveContains(query) {
        control(thread.title,symbols[thread.state] ?? "bubble.left",at:20,key:"thread-"+thread.id) { [weak self] in
          self?.endFind()
          self?.onCommand?("thread",thread.id)
        }
        y += mode == .agents ? 37 : 30
      }
      let extra = workspaceMatches(query, pages: pages, projects: projects)
      for hit in extra {
        control(hit.title, hit.kind.symbol, at: 14, label: hit.description, key: hit.key,
                status: hit.kind.rawValue) { [weak self] in
          guard let self else { return }
          self.endFind()
          self.onEscape?()
          hit.open()
        }
        y += mode == .agents ? 37 : 30
      }
      if let foundNote { nothing(foundNote) }
      if !finding && buttons.isEmpty {
        if foundNote == nil { nothing("No matching results") }
        control("Clear search", "xmark.circle", key: "search.clear") { [weak self] in self?.clearSearch() }
        y += 37
        if let onHistory {
          control("Recent history", "clock", key: "search.history") { [weak self] in
            self?.endFind()
            self?.onEscape?()
            onHistory()
          }
          y += 37
        }
      }
      ends()
      return
    }

    func manager() {
      item("Manager","person.2",unifiedCodingMode ? "manager":"inbox",selected:chat && managerIsOpen)
    }
    func allThreads() {
      let visible = codingThreads.filter { ($0.archived != true || $0.id == selectedCodingThread) && (page || scope.matches($0)) }
      if !page && scope != .all && visible.isEmpty { nothing("No matches") }
      stamps = self.stamps(visible)
      var grouped = Set<String>()
      for section in sections where !page {
        let members = visible.filter { section.members.contains($0.id) }
        guard !members.isEmpty else { continue }
        grouped.formUnion(section.members)
        let running = members.filter { $0.state == "Working" }.count
        let detail = running == 0 ? "\(members.count)" : "\(running) running"
        let label = "Experiment group · \(section.name) · \(members.count) threads · \(running) running"
        control(section.name, "folder", at: 14, label: label, key: "research-group-" + section.key,
                status: detail) { [weak self] in self?.onCommand?("studio-group", section.key) }
        buttons.last?.contentTintColor = section.tint.color
        y += 37
        let folded = foldIdle && scope == .all ? Self.foldedMembers(members, selected: selectedCodingThread) : members
        let expanded = expandedIdle.contains(section.key)
        for thread in expanded ? members : folded { codingRow(thread, grouped: true) }
        if folded.count < members.count {
          let amount = members.count - folded.count
          let title = expanded ? "Fold idle threads" : amount == 1 ? "1 idle thread" : "\(amount) idle threads"
          control(title, expanded ? "chevron.down" : "chevron.right", at: 25, key: "idle-group-" + section.key) {
            [weak self] in self?.toggleIdle(section.key)
          }
          y += 31
        }
        y += 8
      }
      for thread in visible where !grouped.contains(thread.id) { codingRow(thread) }
      if !page && scope != .all { return }
      let ids = Set(threads.map(\.id))
      let children = Dictionary(grouping:threads,by:{ $0.parent ?? "" })
      var visited = Set<String>()
      // Each thread appears at most once, including orphaned forks.
      func branch(_ thread: NotebookThreadLink, depth: Int) {
        guard visited.insert(thread.id).inserted else { return }
        let descendants = children[thread.id] ?? []
        let x = 10 + CGFloat(min(depth,4))*13
        if !descendants.isEmpty {
          let collapsed = folded.contains(thread.id)
          control("",collapsed ? "chevron.right":"chevron.down",at:x,span:19,
            label:(collapsed ? "Expand ":"Collapse ") + thread.title) { [weak self] in
            self?.toggle(thread.id)
          }
        }
        let symbol = symbols[thread.state] ?? (depth > 0 ? "arrow.turn.down.right":"bubble.left")
        let title = thread.state.isEmpty ? thread.title : thread.title + " · " + thread.state
        control(thread.title,symbol,at:x+19,selected:chat && !managerIsOpen && selectedThread == thread.id,label:title,
          key:"thread-"+thread.id) {
          [weak self] in self?.onCommand?("thread",thread.id)
        }
        y += 30
        if !folded.contains(thread.id) {
          for child in descendants { branch(child,depth:depth+1) }
        }
      }
      for thread in threads where !ids.contains(thread.parent ?? "") { branch(thread,depth:0) }
      if let olderRow {
        control(olderRow,"ellipsis",at:20,key:"older-threads") { [weak self] in self?.onCommand?("older-threads",nil) }
        y += 30
      }
    }
    // Beside no page, the column is the list of threads. The menu bar has the commands of the notebook.
    if !page {
      item("New thread","square.and.pencil","new-thread")
      y += 8
      control("Search","magnifyingglass",label:"Search workspace",key:"find-thread") { [weak self] in self?.find() }
      y += 38
      if unifiedCodingMode { item("Experiments","flask","experiment") } else { manager() }
      y += 27
      if codingThreads.isEmpty && threads.isEmpty { nothing("No threads") }
      else {
        control(scope.rawValue, "line.3.horizontal.decrease", label: "Filter threads · " + scope.rawValue,
                key: "filter-threads") { [weak self] in self?.chooseScope() }
        buttons.last?.font = .systemFont(ofSize: 12, weight: .medium)
        y += 36
        allThreads()
      }
      if unifiedCodingMode && !projects.isEmpty {
        y += 24
        let section = NSTextField(labelWithString: "Projects")
        section.textColor = NotebookWorkspace.quiet
        section.font = .systemFont(ofSize: 11.5, weight: .semibold)
        section.frame = NSRect(x: 16, y: y, width: max(0, width - 32), height: 18)
        rows.addSubview(section)
        y += 23
        for project in projects.prefix(8) {
          control(project.title, "folder", at: 14, hint: project.path, key: "recent-" + project.id) { [weak self] in
            self?.onProject?(project)
          }
          y += 37
        }
      }
      ends()
      return
    }

    item("Jump to…","magnifyingglass","palette")
    manager()
    item("Changes","doc.text.magnifyingglass","source")
    item("Graph","point.3.connected.trianglepath.dotted","graph")
    // Draw the weekday inside the button. A sibling label would intercept the trailing edge.
    let weekday = NotebookDay.weekdayShort(NotebookDay.title(Date())) ?? ""
    control("Today", "calendar", selected: todayIsOpen, key: "today", status: weekday) { [weak self] in
      self?.onCommand?("today", nil)
    }
    if !weekday.isEmpty { buttons.last?.setAccessibilityHelp(weekday) }
    y += 30

    let threadCount = codingThreads.filter { $0.archived != true || $0.id == selectedCodingThread }.count + threads.count
    if group("threads","Threads","new-thread",count:threadCount) {
      allThreads()
      if codingThreads.isEmpty && threads.isEmpty { item("New thread","plus.bubble","new-thread") }
    }
    if group("pages","Pages","new-page",count:pages.count) {
      let now = Date()
      for entry in pages.prefix(200) {
        let isDaily = NotebookDay.isDailyNote(entry.title)
        let isTodayPage = isDaily && NotebookDay.isToday(entry.title, now: now)
        let icon = isDaily ? "calendar" : entry.title.hasPrefix("wf_box_") ? "checkmark.seal" : "doc.text"
        let rowY = y
        let rowSpan = isTodayPage ? max(0, width - 15 - 20 - 48) : nil
        control(NotebookDay.shown(entry.title,.short),icon,at:20,span:rowSpan,selected:page && selectedPage == entry.id,
          key:"page-"+entry.id) { [weak self] in
          self?.onCommand?("page",entry.id)
        }
        if isTodayPage { badge("Today", at: width - 16, y: rowY, accent: true) }
        y += 30
      }
      if pages.count > 200 { item("All pages","magnifyingglass","palette",key:"all-pages") }
    }
    y += 20
    item("Review edits","checkmark.circle","review")
    item("Agent access","person.badge.key","access")
    item("Local tools","wrench.and.screwdriver","tools")
    if unifiedCodingMode {
      item("Portals","square.grid.2x2","thread/portals")
      item("Attach session","link","thread/attach")
    }
    ends()
  }
}

extension NotebookProjectTree: NSSearchFieldDelegate {
  func controlTextDidChange(_ notification: Notification) { queryChanged() }

  func control(_ control: NSControl,textView: NSTextView,doCommandBy command: Selector) -> Bool {
    guard !textView.hasMarkedText() else { return false }
    switch command {
    case #selector(NSResponder.cancelOperation(_:)):
      let prior = previousFocus
      previousFocus = nil
      endFind()
      onEscape?()
      window?.makeFirstResponder(prior)
    case #selector(NSResponder.insertNewline(_:)):
      if !query.isEmpty, let first = buttons.first, first.identifier?.rawValue != "search.clear" {
        first.performClick(nil)
      }
    case #selector(NSResponder.moveDown(_:)):
      if !query.isEmpty, !buttons.isEmpty { focus(0) }
    default: return false
    }
    return true
  }
}
