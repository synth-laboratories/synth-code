// One project, thread and page navigator is shared by the three workspace modes.
import AppKit

struct NotebookRecentProject: Codable, Equatable {
  let id: String
  let title: String
  let path: String
}

struct NotebookThreadLink: Codable, Equatable {
  let id: String
  let parent: String?
  let title: String
  let state: String
  var pinned: Bool? = nil
}

@MainActor
private final class NotebookTreeRows: NSView {
  override var isFlipped: Bool { true }
}

@MainActor
private final class NotebookTreeButton: NotebookPlainButton {
  var onKey: ((UInt16) -> Bool)?
  override var acceptsFirstResponder: Bool { true }

  override func keyDown(with event: NSEvent) {
    if event.modifierFlags.intersection([.command,.option,.control]).isEmpty,
      onKey?(event.keyCode) == true { return }
    super.keyDown(with:event)
  }
}

/// Symbols differ in width. Each one stands in the middle of one column, so the names start at one line.
enum NotebookTreeSymbol {
  static let column = NSSize(width:18,height:18)

  static func image(_ name: String) -> NSImage? {
    guard let symbol = NSImage(systemSymbolName:name,accessibilityDescription:nil)?
      .withSymbolConfiguration(.init(pointSize:12,weight:.regular)) else { return nil }
    let image = NSImage(size:column,flipped:false) { box in
      symbol.draw(in:NSRect(x:box.midX-symbol.size.width/2,y:box.midY-symbol.size.height/2,
        width:symbol.size.width,height:symbol.size.height))
      return true
    }
    image.isTemplate = true
    return image
  }
}

@MainActor
final class NotebookProjectTree: NSView {
  private let viewport = NSScrollView()
  private let rows = NotebookTreeRows()
  private let picker = NSPopUpButton(frame:.zero,pullsDown:false)
  /// Stands above the list only while a thread is looked for.
  let finder = NSSearchField()
  private var query: String { finder.isHidden ? "" : finder.stringValue.trimmingCharacters(in:.whitespaces) }
  var codingThreadMenu: ((String) -> NSMenu?)?
  var codingThreadMatches: ((NotebookThreadLink,String) -> Bool)?
  private var actions = [() -> Void]()
  private var buttons = [NotebookTreeButton]()
  private weak var previousFocus: NSResponder?
  var onEscape: (() -> Void)?
  private var selectedThread: String?
  private var selectedCodingThread: String?
  private var selectedPage: String?
  private var threads = [NotebookThreadLink]()
  private var codingThreads = [NotebookThreadLink]()
  private var pages = [NotebookPage]()
  private var projects = [NotebookRecentProject]()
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
    finder.placeholderString = "Search threads"
    finder.setAccessibilityLabel("Search threads")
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
    layer?.backgroundColor = NotebookWorkspace.softSurfaceColor(dark:dark).cgColor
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
    needsLayout = true
    rebuild()
  }

  func bind(_ recent: [NotebookRecentProject], folds: [String]) {
    projects = recent
    pages = []
    threads = []
    folded = Set(folds)
    selectedThread = nil
    selectedPage = nil
    todayIsOpen = false
    picker.removeAllItems()
    for project in projects {
      let item = NSMenuItem(title:project.title,action:nil,keyEquivalent:"")
      item.image = NSImage(systemSymbolName:"folder",accessibilityDescription:nil)
      item.toolTip = project.path
      picker.menu?.addItem(item)
    }
    if !projects.isEmpty { picker.selectItem(at:0) }
    picker.menu?.addItem(.separator())
    for name in ["Open project…","New notebook…","Research examples…"] {
      picker.menu?.addItem(withTitle:name,action:nil,keyEquivalent:"")
    }
    viewport.contentView.scroll(to:.zero)
    rebuild()
  }

  @objc private func chooseProject() {
    let index = picker.indexOfSelectedItem
    if !projects.isEmpty { picker.selectItem(at:0) }
    if projects.indices.contains(index) {
      if index != 0 { onProject?(projects[index]) }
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

  func showCodingThreads(_ list: [NotebookThreadLink], selected: String?) {
    guard codingThreads != list || selectedCodingThread != selected else { return }
    codingThreads = list
    selectedCodingThread = selected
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

  private func endFind() {
    guard !finder.isHidden else { return }
    finder.stringValue = ""
    finder.isHidden = true
    needsLayout = true
    rebuild()
  }

  private func focus(_ index: Int) {
    guard buttons.indices.contains(index) else { return }
    let button = buttons[index]
    window?.makeFirstResponder(button)
    button.scrollToVisible(button.bounds)
  }

  private func navigate(_ key: UInt16, at index: Int) -> Bool {
    guard buttons.indices.contains(index) else { return false }
    switch key {
    case 126: focus(max(0,index-1))
    case 125: focus(min(buttons.count-1,index+1))
    case 115: focus(0)
    case 119: focus(buttons.count-1)
    case 36, 76, 49: buttons[index].performClick(nil)
    case 53:
      let prior = previousFocus
      previousFocus = nil
      onEscape?()
      window?.makeFirstResponder(prior)
    default: return false
    }
    return true
  }

  @objc private func run(_ sender: NSButton) {
    guard actions.indices.contains(sender.tag) else { return }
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
    let symbols = ["Review":"circle.fill","Paused":"pause.circle","Working":"clock",
      "Queued":"clock.arrow.circlepath","Failed":"exclamationmark.circle"]
    // Two threads or pages may have one title. Each control is heard under a name of its own.
    var heard = Set<String>()
    func name(_ wanted: String) -> String {
      var (name,count) = (wanted,1)
      while !heard.insert(name).inserted { count += 1; name = wanted + " · \(count)" }
      return name
    }
    func control(_ text: String,_ icon: String,at x: CGFloat = 11,span: CGFloat? = nil,
      selected: Bool = false,label: String? = nil,hint: String? = nil,key: String? = nil,
      action: @escaping () -> Void) {
      let button = NotebookTreeButton(title:text.isEmpty ? "":"  " + text,target:self,action:#selector(run(_:)))
      button.isBordered = false
      button.setButtonType(.momentaryChange)
      button.alignment = text.isEmpty ? .center:.left
      button.font = .systemFont(ofSize:13,weight:selected ? .semibold:.regular)
      button.lineBreakMode = .byTruncatingTail
      button.image = NotebookTreeSymbol.image(icon)
      button.imagePosition = text.isEmpty ? .imageOnly:.imageLeading
      button.imageHugsTitle = true
      button.contentTintColor = selected ? NotebookWorkspace.ink : NotebookWorkspace.quiet
      button.frame = NSRect(x:x,y:y,width:max(0,span ?? (width-15-x)),height:29)
      button.setAccessibilityLabel(name(label ?? text))
      button.toolTip = hint ?? label ?? text
      let index = actions.count
      button.tag = index
      button.setAccessibilitySelected(selected)
      button.identifier = key.map(NSUserInterfaceItemIdentifier.init(rawValue:))
      button.onKey = { [weak self] code in self?.navigate(code,at:index) ?? false }
      buttons.append(button)
      actions.append(action)
      if selected {
        let highlight = NSView(frame:button.frame.insetBy(dx:-4,dy:0))
        highlight.wantsLayer = true
        highlight.layer?.cornerRadius = 6
        highlight.layer?.backgroundColor = NotebookWorkspace.selectionGround.cgColor
        rows.addSubview(highlight)
      }
      rows.addSubview(button)
    }
    func item(_ title: String,_ image: String,_ action: String,selected: Bool = false,key: String? = nil) {
      control(title,image,selected:selected,key:key ?? action) { [weak self] in self?.onCommand?(action,nil) }
      y += 30
    }
    func group(_ key: String,_ name: String,_ create: String) -> Bool {
      y += 13
      let finds = key == "threads" && unifiedCodingMode
      control(name,folded.contains(key) ? "chevron.right":"chevron.down",span:width-(finds ? 82:54),
        label:(folded.contains(key) ? "Show ":"Hide ") + name) { [weak self] in self?.toggle(key) }
      if finds {
        control("","magnifyingglass",at:width-69,span:26,label:"Search threads") { [weak self] in self?.find() }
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
    func codingRow(_ thread: NotebookThreadLink) {
      let symbol = symbols[thread.state] ?? (thread.pinned == true ? "pin":"bubble.left")
      let title = thread.state.isEmpty ? thread.title : thread.title + " · " + thread.state
      control(thread.title,symbol,at:20,selected:chat && !managerIsOpen && selectedCodingThread == thread.id,label:title,
        key:"coding-thread-"+thread.id) { [weak self] in
        self?.endFind()
        self?.onCommand?("coding-thread",thread.id)
      }
      buttons.last?.menu = codingThreadMenu?(thread.id)
      y += 30
    }
    if !query.isEmpty {
      for thread in codingThreads where codingThreadMatches?(thread,query) == true { codingRow(thread) }
      for thread in threads where thread.title.localizedCaseInsensitiveContains(query) {
        control(thread.title,symbols[thread.state] ?? "bubble.left",at:20,key:"thread-"+thread.id) { [weak self] in
          self?.endFind()
          self?.onCommand?("thread",thread.id)
        }
        y += 30
      }
      if buttons.isEmpty {
        let none = NSTextField(labelWithString:"No matching threads")
        none.font = .systemFont(ofSize:13)
        none.textColor = NotebookWorkspace.quiet
        none.frame = NSRect(x:16,y:6,width:max(0,width-32),height:18)
        rows.addSubview(none)
        y += 30
      }
      ends()
      return
    }

    item("Jump to…","magnifyingglass","palette")
    item("Manager","person.2",unifiedCodingMode ? "manager":"inbox",selected:chat && managerIsOpen)
    item("Changes","doc.text.magnifyingglass","source")
    item("Graph","point.3.connected.trianglepath.dotted","graph")
    item("Today","calendar","today",selected:page && todayIsOpen)

    if group("threads","Threads","new-thread") {
      for thread in codingThreads { codingRow(thread) }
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
      if codingThreads.isEmpty && threads.isEmpty { item("New thread","plus.bubble","new-thread") }
    }
    if group("pages","Pages","new-page") {
      for entry in pages.prefix(200) {
        control(NotebookDay.shown(entry.title,.short),"doc.text",at:20,selected:page && selectedPage == entry.id,
          key:"page-"+entry.id) { [weak self] in
          self?.onCommand?("page",entry.id)
        }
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
  func controlTextDidChange(_ notification: Notification) { rebuild() }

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
      if !query.isEmpty, !buttons.isEmpty { buttons[0].performClick(nil) }
    case #selector(NSResponder.moveDown(_:)):
      if !query.isEmpty, !buttons.isEmpty { focus(0) }
    default: return false
    }
    return true
  }
}
