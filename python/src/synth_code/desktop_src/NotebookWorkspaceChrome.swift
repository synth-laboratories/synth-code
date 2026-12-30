import AppKit

/// A bounded window-local history of state transitions. It contains no names, paths or authentication data.
struct StudioServiceHistory {
  private(set) var current = [String: String]()
  private(set) var changes = [String]()

  mutating func observe(_ service: String, _ state: String, at time: Date = Date()) {
    guard current[service] != state else { return }
    current[service] = state
    let stamp = time.formatted(date: .omitted, time: .standard)
    changes.append(stamp + "    " + service + " · " + state)
    if changes.count > 12 { changes.removeFirst(changes.count - 12) }
  }
}

/// One header for the conversation, document and split modes. Commands stay with their owners.
@MainActor
final class NotebookChrome: NSView {
  private static func color(_ rgb: UInt32) -> NSColor {
    NSColor(srgbRed: CGFloat(rgb >> 16) / 255, green: CGFloat(rgb >> 8 & 255) / 255,
            blue: CGFloat(rgb & 255) / 255, alpha: 1)
  }
  static func paper(_ dark: Bool) -> NSColor { NotebookPalette.harbor.paper(dark) }
  static func rail(_ dark: Bool) -> NSColor { NotebookPalette.harbor.rail(dark) }
  static func rule(_ dark: Bool) -> NSColor { color(dark ? 0x373F45 : 0xE2E6E3) }

  var thread = "" { didSet { if thread != oldValue { superview?.needsLayout = true } } }
  var unread = 0 {
    didSet {
      guard unread != oldValue else { return }
      superview?.needsLayout = true
      let name = unread > 0 ? "Evidence, \(unread) unread" : "Evidence"
      evidence.setAccessibilityLabel(name)
      evidence.toolTip = name + " (⇧⌘E)"
    }
  }
  var history = StudioServiceHistory()
  var inventoryProgress: NotebookInventoryProgress? {
    didSet { if oldValue != inventoryProgress { superview?.needsLayout = true } }
  }
  var preparingProject: String? {
    didSet {
      guard oldValue != preparingProject else { return }
      if preparingProject != nil { history.observe("Project", "Preparing") }
      else { inventoryProgress = nil }
      superview?.needsLayout = true
    }
  }
  var perform: ((String) -> Void)?
  var readingChanged: ((NotebookAppearance) -> Void)?
  private weak var workspace: NotebookWorkspace?
  private var selection = NotebookAppearance.Selection()
  var palette: NotebookPalette { readingStyle.palette }
  var readingStyle: NotebookAppearance { workspace?.layoutPreferences.overrideAppearance ?? selection.active }
  var currentStyles: (() -> NotebookSidebarStyles?)?
  var onDeskChange: (() -> Void)?
  var openSelection: ((Bool) -> Void)?
  var deskOptions: NotebookDeskLayout { workspace?.layoutPreferences.desk ?? .init() }
  var deskStatus: String? {
    let name = workspace?.project.map { URL(fileURLWithPath: $0).lastPathComponent }
    let count = workspace?.inspectorVisible == true ? 0 : unread
    return deskOptions.statusLine(runtime: history.current["Runtime"] ?? "Runtime not checked", unread: count,
                                  project: inventoryProgress?.summary ?? name)
  }
  var tools: (() -> NSMenu?)?
  var session: (() -> NSMenu?)?
  var settings: (() -> NSMenu?)?
  var groupActions: (() -> [(String, String)])?
  var showsCompute: (() -> Bool)?
  var onBecomeKey: (() -> Void)?
  private var leading: CGFloat = 0
  private let title = NSButton()
  private let search = NSButton()
  private let evidence = NSButton()
  private let more = NSButton()
  private let brand = NSTextField(labelWithString: "Synth Code")

  override init(frame: NSRect) {
    super.init(frame: frame)
    brand.font = .systemFont(ofSize: 15, weight: .semibold)
    brand.textColor = NotebookWorkspace.text
    addSubview(brand)
    for (button, label, icon, command) in [
      (title, "Thread actions", "", "thread"), (search, "Search (⌘K)", "", "studio-search"),
      (evidence, "Evidence (⇧⌘E)", "sidebar.right", "studio-evidence"),
      (more, "More", "ellipsis", "more")
    ] {
      button.isBordered = false
      button.font = .systemFont(ofSize: button === title ? 15 : 13, weight: .medium)
      button.contentTintColor = NotebookWorkspace.quiet
      button.title = button === search ? "⌘ K" : ""
      if !icon.isEmpty {
        button.image = NSImage(systemSymbolName: icon, accessibilityDescription: nil)?
          .withSymbolConfiguration(.init(pointSize: 15, weight: .medium))
        button.imagePosition = .imageOnly
      }
      button.toolTip = label
      button.identifier = NSUserInterfaceItemIdentifier(command)
      button.setAccessibilityLabel(label)
      button.target = self
      button.action = #selector(activate(_:))
      addSubview(button)
    }
    title.alignment = .left
    title.lineBreakMode = .byTruncatingTail
    title.contentTintColor = NotebookWorkspace.text
  }
  required init?(coder: NSCoder) { nil }

  override var mouseDownCanMoveWindow: Bool { true }
  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    NotificationCenter.default.removeObserver(self, name: NSWindow.didBecomeKeyNotification, object: nil)
    if let window {
      applyTheme()
      NotificationCenter.default.addObserver(self, selector: #selector(becameKey(_:)),
                                             name: NSWindow.didBecomeKeyNotification, object: window)
    }
  }

  func attach(_ host: NotebookWorkspace) {
    workspace = host
    selection = .read(host.defaults) ?? .init()
    host.powerState.rememberThreads = host.defaults.string(forKey: NotebookWorkspace.rememberThreadsKey) != "shared"
  }

  #if SYNTH_NOTEBOOK
  func bindReading(to desktop: Desktop) {
    readingChanged = { [weak desktop] in desktop?.applyReadingStyle($0) }
    desktop.applyReadingStyle(readingStyle)
  }
  #endif

  func layoutChanged() {
    refreshPresentation()
    onDeskChange?()
  }

  @objc private func becameKey(_ notification: Notification) {
    if let workspace, let current = NotebookAppearance.Selection.read(workspace.defaults), current != selection {
      selection = current
      refreshPresentation()
    }
    onBecomeKey?()
  }

  private func applyTheme() {
    switch readingStyle.mode {
    case .light: window?.appearance = NSAppearance(named: .aqua)
    case .dark: window?.appearance = NSAppearance(named: .darkAqua)
    case .system: window?.appearance = nil
    }
  }

  private func refreshPresentation() {
    applyTheme()
    workspace?.projectTree.refreshPalette()
    workspace?.inspectorView?.needsDisplay = true
    workspace?.needsLayout = true
    needsDisplay = true
    readingChanged?(readingStyle)
  }

  private func unavailable() {
    guard let window, window.attachedSheet == nil else { return }
    let alert = NSAlert()
    alert.messageText = "Preferences unavailable"
    alert.beginSheetModal(for: window)
  }

  @discardableResult
  private func update(_ change: (inout NotebookAppearance.Selection) -> Void) -> Bool {
    guard let workspace, var next = NotebookAppearance.Selection.read(workspace.defaults) else {
      unavailable()
      return false
    }
    if let override = workspace.layoutPreferences.overrideAppearance {
      let profile = next.active
      next.active = override
      change(&next)
      guard next.active.valid else { unavailable(); return false }
      let replacement = next.active
      next.active = profile
      if !NotebookPalette.builtins.contains(replacement.palette) {
        next.imported = replacement.palette
        guard next.save(to: workspace.defaults) else { unavailable(); return false }
      }
      selection = next
      workspace.powerState.layoutPrefs.overrideAppearance = replacement
      guard workspace.saveLayoutPreferences() else {
        workspace.powerState.layoutPrefs.overrideAppearance = override
        unavailable()
        return false
      }
    } else {
      change(&next)
      guard next.save(to: workspace.defaults) else { unavailable(); return false }
      selection = next
    }
    refreshPresentation()
    return true
  }

  func selectPalette(_ value: NotebookPalette) {
    update { $0.select(value) }
  }

  private func editReading() {
    guard let window, window.attachedSheet == nil else { return }
    let panel = NotebookReadingPanel(readingStyle.reading)
    let thread = workspace?.powerState.layoutThread
    let alert = NSAlert()
    alert.messageText = "Reading density"
    alert.accessoryView = panel
    alert.addButton(withTitle: "Apply")
    alert.addButton(withTitle: "Cancel")
    alert.beginSheetModal(for: window) { [weak self] response in
      guard response == .alertFirstButtonReturn, self?.workspace?.powerState.layoutThread == thread else { return }
      self?.update { $0.active.reading = panel.value }
    }
  }

  override func draw(_ rect: NSRect) {
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    palette.paper(dark).setFill()
    bounds.fill()
    palette.rail(dark).setFill()
    NSRect(x: 0, y: 0, width: leading, height: bounds.height).fill()
    Self.rule(dark).setFill()
    NSRect(x: leading, y: 0, width: bounds.width - leading, height: 1).fill()
    if leading > 0 { NSRect(x: leading - 1, y: 0, width: 1, height: bounds.height).fill() }
  }

  func place(in host: NotebookWorkspace) {
    workspace = host
    let sidebar = host.projectTree
    leading = sidebar.isHidden ? 0 : sidebar.frame.width
    let y = frame.minY + 11
    let x = leading == 0 ? 80 : leading - 46
    host.treeButton.isHidden = !host.treeEnabled
    host.treeButton.frame = NSRect(x: x, y: y, width: 32, height: 32)
    host.treeButton.toolTip = sidebar.isHidden ? "Show sidebar (⌘0)" : "Hide sidebar (⌘0)"
    brand.isHidden = leading < 224
    brand.frame = NSRect(x: 85, y: 17, width: 100, height: 22)
    host.newThreadButton.isHidden = !sidebar.isHidden
    host.newThreadButton.imagePosition = .imageOnly
    host.newThreadButton.frame = NSRect(x: x + 34, y: y, width: 32, height: 32)
    _ = host.account.place(under: sidebar, bar: y, start: 0)
    if let controls = host.account.controls {
      for control in [controls.account, controls.usage] { control.isHidden = sidebar.isHidden }
    }
    let right = bounds.width - 12
    for (i, button) in [more, evidence, search].enumerated() {
      button.frame = NSRect(x: right - CGFloat(i + 1) * 42, y: 10, width: 40, height: 34)
    }
    let space: CGFloat = host.inboxButton.isHidden ? 0 : host.inboxButton.width(compact: true)
    host.inboxButton.frame = NSRect(x: search.frame.minX - space - 6, y: y + 3, width: space, height: 26)
    let start = leading == 0 ? x + 77 : leading + 24
    let name = host.mode == .notebook ? host.heading.stringValue : thread
    let project = host.project.map { URL(fileURLWithPath: $0).lastPathComponent }
    let normal = [project, name.isEmpty ? "New thread" : name].compactMap { $0 }.joined(separator: "    /    ")
    let text = preparingProject.map { project in
      if let inventoryProgress { return inventoryProgress.summary + " · " + project }
      return "Preparing " + project + "…"
    } ?? normal
    title.title = text
    title.toolTip = text
    title.setAccessibilityLabel(text + ", actions")
    title.frame = NSRect(x: start, y: 10, width: max(0, min(title.fittingSize.width + 12, host.inboxButton.frame.minX - start - 8)), height: 34)
    let dark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    evidence.contentTintColor = host.inspectorVisible ? palette.accent(dark) : NotebookWorkspace.quiet
    needsDisplay = true
  }

  @objc private func activate(_ button: NSButton) {
    guard let code = button.identifier?.rawValue else { return }
    if button === title || button === more {
      let menu = button === title ? session?() ?? actions() : actions()
      menu.popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.minY), in: button)
    } else { perform?(code) }
  }

  private func actions() -> NSMenu {
    let menu = NSMenu()
    func add(_ label: String, _ code: String, to target: NSMenu) -> NSMenuItem {
      let item = target.addItem(withTitle: label, action: #selector(choose(_:)), keyEquivalent: "")
      item.target = self
      item.representedObject = code
      return item
    }
    for (label, code) in [("Conversation", "mode/agents"), ("Notebook", "mode/notebook"), ("Split", "mode/split"),
                          ("Jump to…", "palette"), ("Quick capture", "capture"), ("Needs you", "inbox"),
                          ("Experiments", "experiment"), ("Experiment groups", "studio-group"),
                          ("Results and drafts…", "studio-unread"), ("Research views", "views"),
                          ("Market simulator", "pooling"), ("History", "history"),
                          ("Workspace recovery…", "studio-recovery"), ("Connection status…", "studio-status")] {
      if code == "studio-group", let actions = groupActions?(), !actions.isEmpty {
        let submenu = NSMenu()
        for (title, action) in actions { _ = add(title, action, to: submenu) }
        menu.addItem(withTitle: label, action: nil, keyEquivalent: "").submenu = submenu
      } else { _ = add(label, code, to: menu) }
      if code == "experiment" && showsCompute?() == true {
        _ = add("Compute and budget…", "studio-compute", to: menu)
      }
    }
    menu.addItem(.separator())
    let integrations = NSMenu()
    for (label, code) in [("Project connections…", "studio-integrations"), ("Project files…", "source"),
                          ("Notebook access…", "access"),
                          ("Workspace access…", "studio-access"), ("Plugins…", "studio-plugins"),
                          ("Provider settings…", "studio-providers")] {
      _ = add(label, code, to: integrations)
    }
    menu.addItem(withTitle: "Integrations", action: nil, keyEquivalent: "").submenu = integrations
    for (label, child) in [("Thread", session?()), ("Tools", tools?()), ("Account and settings", settings?())] {
      if let child { menu.addItem(withTitle: label, action: nil, keyEquivalent: "").submenu = child }
    }
    let theme = NSMenu()
    for value in NotebookPalette.builtins + [selection.imported].compactMap({ $0 }) {
      let item = add(value.name, "palette/" + value.name, to: theme)
      item.state = palette == value ? .on : .off
    }
    _ = add("Import theme…", "import-palette", to: theme)
    theme.addItem(.separator())
    for mode in NotebookAppearance.Mode.allCases {
      let item = add(mode.rawValue, "theme/" + mode.rawValue, to: theme)
      item.state = readingStyle.mode == mode ? .on : .off
    }
    _ = add("Preview opposite theme…", "preview", to: theme)
    theme.addItem(.separator())
    _ = add("Reading density…", "reading", to: theme)
    _ = add("Per-thread layout…", "layout", to: theme)
    _ = add("Save workspace preset…", "preset/save", to: theme)
    if let workspace, let preset = NotebookWorkspacePreset.read(workspace.defaults) {
      _ = add("Apply " + preset.name, "preset/apply", to: theme)
    }
    if workspace?.projectTree.unifiedCodingMode == true {
      _ = add("View permissions…", "studio-view-rules", to: menu)
    }
    menu.addItem(withTitle: "Appearance", action: nil, keyEquivalent: "").submenu = theme
    return menu
  }

  @objc private func choose(_ item: NSMenuItem) {
    guard let code = item.representedObject as? String else { return }
    if code == "import-palette" {
      importPalette()
    } else if code.hasPrefix("palette/") {
      let options = NotebookPalette.builtins + [selection.imported].compactMap { $0 }
      if let target = options.first(where: { $0.name == item.title }) { selectPalette(target) }
    } else if code == "reading" {
      editReading()
    } else if code == "preview", let window, window.attachedSheet == nil {
      let wasDark = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
      let mode: NotebookAppearance.Mode = wasDark ? .light : .dark
      window.appearance = NSAppearance(named: wasDark ? .aqua : .darkAqua)
      let alert = NSAlert()
      alert.messageText = mode.rawValue + " appearance"
      alert.addButton(withTitle: "Keep")
      alert.addButton(withTitle: "Revert")
      alert.beginSheetModal(for: window) { [weak self] result in
        if result == .alertFirstButtonReturn { self?.update { $0.active.mode = mode } }
        self?.applyTheme()
      }
    } else if code == "layout" {
      editDesk()
    } else if code == "preset/save" {
      savePreset()
    } else if code == "preset/apply", let workspace,
              let preset = NotebookWorkspacePreset.read(workspace.defaults) {
      workspace.installDesk(preset.template)
    } else if code.hasPrefix("theme/"), let mode = NotebookAppearance.Mode(rawValue: item.title) {
      update { $0.active.mode = mode }
    } else { perform?(code) }
  }
}

extension NotebookChrome {
  private func editDesk() {
    guard let window, window.attachedSheet == nil, let workspace else { return }
    let thread = workspace.powerState.layoutThread
    let panel = NotebookDeskPanel(deskOptions, remembering: workspace.powerState.rememberThreads)
    let alert = NSAlert()
    alert.messageText = "Per-thread layout"
    alert.accessoryView = panel
    alert.addButton(withTitle: "Apply layout")
    alert.addButton(withTitle: "Cancel")
    alert.beginSheetModal(for: window) { [weak workspace] response in
      guard response == .alertFirstButtonReturn, let workspace, workspace.powerState.layoutThread == thread else { return }
      workspace.setDeskOptions(panel.options, remember: panel.remember.state == .on)
    }
  }

  private func savePreset() {
    guard let window, window.attachedSheet == nil, let workspace else { return }
    let thread = workspace.powerState.layoutThread
    let prior = NotebookWorkspacePreset.read(workspace.defaults)
    let layout = workspace.layoutPreferences
    let appearance = readingStyle
    let styles = layout.sidebarStyles ?? currentStyles?()
    let panel = NotebookPresetPanel(previous: prior, appearance: appearance, layout: deskOptions, hasStyles: styles != nil)
    let alert = NSAlert()
    alert.messageText = "Save a workspace preset"
    alert.accessoryView = panel
    panel.save = alert.addButton(withTitle: "Save preset")
    alert.addButton(withTitle: "Cancel")
    alert.window.initialFirstResponder = panel.name
    alert.beginSheetModal(for: window) { [weak self, weak workspace] response in
      guard response == .alertFirstButtonReturn, let workspace, workspace.powerState.layoutThread == thread else { return }
      let next = NotebookWorkspacePreset(name: panel.name.stringValue, appearance: appearance, layout: layout,
                                         forNewThreads: panel.defaultForNew.state == .on,
                                         styles: panel.includeStyles.state == .on ? styles : nil)
      guard NotebookWorkspacePreset.read(workspace.defaults) == prior, next.save(to: workspace.defaults) else {
        self?.unavailable()
        return
      }
    }
  }
}
