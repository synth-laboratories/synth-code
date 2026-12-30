// Private v0.0.7 CLI entry points, menu layout, and explicit --standalone-notebook fallback.
import AppKit
import Darwin

@MainActor
final class NotebookApplication: NSObject, NSApplicationDelegate {
  private static var codingWindow: NotebookController?
  private let service: NotebookService
  private var controller: NotebookController?
  private var window: NSWindow?
  private var pendingRelease: NotebookPublicRevision?
  #if SYNTH_RESEARCH_DESK_HELPER
    private var deskRequest: ResearchDeskHandoff?
    static var verifyingDeskOpen: Bool {
      Array(CommandLine.arguments.dropFirst()) == ["--verify-open"]
    }
  #endif

  static func parsePublicRevision(_ urls: [URL]) -> NotebookPublicRevision? {
    guard NotebookRepositorySite.installed != nil, urls.count == 1, let url = urls.first else {
      return nil
    }
    return try? NotebookPublicRevision(url)
  }

  func application(_ application: NSApplication, open urls: [URL]) {
    guard let link = Self.parsePublicRevision(urls) else { return }
    if let controller { controller.openPublic(link) }
    else if pendingRelease == nil { pendingRelease = link }
  }

  init(_ service: NotebookService) { self.service = service }

  static func runCLI(_ route: NotebookLaunchRoute) {
    do {
      switch route {
      case .cliSessionsPreview:
        try NotebookSavedSessions.preview()
      case .cliTerminal(let args):
        let service = try NotebookService()
        exit(try service.terminal(args))
      case .cliRPC(let args):
        let service = try NotebookService()
        try service.rpc(args)
      case .standaloneNotebook, .unifiedWorkspace:
        throw NotebookService.Refusal(code: "invalid_arguments")
      }
    } catch {
      writeRefusalAndExit(error)
    }
  }

  static func launchStandalone() {
    do {
      let service = try NotebookService()
      #if SYNTH_REPOSITORY_QUALIFICATION
      if CommandLine.arguments.dropFirst().first == "--repository-inspector-qualification" {
        try NotebookRepositoryInspectorCheck.run(service)
        return
      }
      if CommandLine.arguments.dropFirst().first == "--repository-qualification" {
        NotebookRepositoryQualification.run(service)
      }
      #endif
      #if SYNTH_RESEARCH_DESK_HELPER
        let input = FileHandle.standardInput
        let request = try ResearchDeskHandoff.receive(input, owner: service.owner.path)
        try input.close()
        let state = try service.run(request.project, request: [
          "action": "project/activity", "project_id": request.projectID,
        ])
        guard state["revision"] as? String == request.revision else {
          throw ResearchDeskHandoff.Refusal.changed
        }
      #endif
      let application = NSApplication.shared
      let delegate = NotebookApplication(service)
      #if SYNTH_RESEARCH_DESK_HELPER
        delegate.deskRequest = request
        application.setActivationPolicy(verifyingDeskOpen ? .prohibited : .regular)
      #else
        application.setActivationPolicy(.regular)
      #endif
      application.delegate = delegate
      withExtendedLifetime(delegate) { application.run() }
    } catch {
      writeRefusalAndExit(error)
    }
  }

  static func launch() {
    let route = NotebookLaunchRoute.resolve(arguments: CommandLine.arguments)
    switch route {
    case .cliSessionsPreview, .cliTerminal, .cliRPC:
      runCLI(route)
    case .standaloneNotebook, .unifiedWorkspace:
      launchStandalone()
    }
  }

  fileprivate static func writeRefusalAndExit(_ error: Error) -> Never {
    let reply = (error as? NotebookService.Refusal)?.reply ?? ["error": "notebook_unavailable"]
    if JSONSerialization.isValidJSONObject(reply),
       let response = try? JSONSerialization.data(withJSONObject: reply) {
      let line = response + Data([10])
      FileHandle.standardOutput.write(line)
      FileHandle.standardError.write(line)
    }
    exit(1)
  }

  static func attachToCodingWindow(_ window: NSWindow) {
    guard codingWindow == nil, let content = window.contentView else { return }
    NotebookUnavailableController.attempt(in:window) { [weak window, weak content] in
      guard let window, let content else { return }
      try attach(content,to:window)
    }
  }

  private static func attach(_ content: NSView, to window: NSWindow) throws {
    let controller = try NotebookController(window:window,service:NotebookService(),coding:content)
    codingWindow = controller
    if let target = NotebookSavedSessions.resuming {
      controller.open(target.workspace,action:"project/open",initialMode:.agents)
    } else { controller.start() }
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    let visible = NSScreen.main?.visibleFrame.size ?? NSSize(width:1400,height:960)
    let rect = NSRect(x:0,y:0,width:min(1440,visible.width*0.91),height:min(950,visible.height*0.92))
    let window = NSWindow(contentRect:rect,styleMask:[.titled,.closable,.resizable,.miniaturizable],
      backing:.buffered,defer:false)
    window.isReleasedWhenClosed = false
    window.title = "Synth Code"
    window.minSize = NSSize(width:660,height:540)
    window.tabbingMode = .disallowed
    window.autorecalculatesKeyViewLoop = true
    self.window = window
    installMenu()
    window.center()
    #if SYNTH_RESEARCH_DESK_HELPER
      if Self.verifyingDeskOpen {
        do {
          let controller = try NotebookController(window: window, service: service)
          self.controller = controller
          guard let request = deskRequest else { throw ResearchDeskHandoff.Refusal.invalid }
          controller.onProjectChanged = { path, _, id, _ in
            guard path == request.project, id == request.projectID else {
              Self.writeRefusalAndExit(NotebookService.Refusal(code: "research_desk_project_mismatch"))
            }
            FileHandle.standardOutput.write(Data("research-desk.opened.v1\n".utf8))
            DispatchQueue.main.async { NSApp.terminate(nil) }
          }
          controller.open(request.project, action: "project/overview",
                          initialMode: .notebook, expectedID: request.projectID,
                          refused: { Self.writeRefusalAndExit(NotebookService.Refusal(code: "research_desk_open_refused")) })
          if let pendingRelease { controller.openPublic(pendingRelease); self.pendingRelease = nil }
        } catch {
          Self.writeRefusalAndExit(error)
        }
        return
      }
      window.makeKeyAndOrderFront(nil)
      NSApp.activate(ignoringOtherApps:true)
    #else
      window.makeKeyAndOrderFront(nil)
      NSApp.activate(ignoringOtherApps:true)
    #endif
    // This window holds nothing but the notebook, so it ends with the sheet that says why there is none.
    NotebookUnavailableController.attempt(in:window,close:{ NSApp.terminate(nil) }) { [weak self, weak window] in
      guard let self, let window else { return }
      controller = try NotebookController(window:window,service:service)
      #if SYNTH_RESEARCH_DESK_HELPER
        guard let request = deskRequest else { throw ResearchDeskHandoff.Refusal.invalid }
        if ProcessInfo.processInfo.environment["SYNTH_DESK_READY"] == "1" {
          controller?.onProjectChanged = { [weak self] path, _, id, _ in
            guard let self else { return }
            self.controller?.onProjectChanged = nil
            do {
              guard path == request.project, id == request.projectID else {
                throw ResearchDeskHandoff.Refusal.changed
              }
              let state = try self.service.run(path, request: [
                "action": "project/activity", "project_id": id,
              ])
              guard state["revision"] as? String == request.revision else {
                throw ResearchDeskHandoff.Refusal.changed
              }
              try FileHandle.standardOutput.write(contentsOf: request.readyReceipt())
            } catch {
              Self.writeRefusalAndExit(error)
            }
          }
        }
        controller?.open(request.project, action: "project/overview",
                         initialMode: .notebook, expectedID: request.projectID,
                         refused: { Self.writeRefusalAndExit(NotebookService.Refusal(code: "research_desk_open_refused")) })
      #else
        controller?.start()
      #endif
      if let pendingRelease { controller?.openPublic(pendingRelease); self.pendingRelease = nil }
    }
  }

  func applicationWillTerminate(_ notification: Notification) { controller?.close() }
  func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

  /// AppKit matches a small letter without regard to Shift: Command-N would press what stands under Shift-Command-N.
  static func menuKey(_ key: String,_ modifiers: NSEvent.ModifierFlags) -> String {
    modifiers.contains(.shift) ? key.uppercased() : key
  }

  static func buildMenu(
    notebookTarget: AnyObject,
    notebookAction: Selector,
    populateAppMenu: ((NSMenu) -> Void)? = nil,
    insertCompanionMenus: ((NSMenu) -> Void)? = nil
  ) -> NSMenu {
    let menu = NSMenu()
    func group(_ title: String) -> NSMenu {
      let item = NSMenuItem(title:title,action:nil,keyEquivalent:"")
      let submenu = NSMenu(title:title)
      item.submenu = submenu
      menu.addItem(item)
      return submenu
    }
    func command(_ parent: NSMenu,_ title: String,_ code: String,_ key: String = "",
      _ modifiers: NSEvent.ModifierFlags = [.command]) {
      let item = parent.addItem(withTitle:title,action:notebookAction,keyEquivalent:menuKey(key,modifiers))
      item.target = notebookTarget
      item.representedObject = code
      item.keyEquivalentModifierMask = modifiers
    }
    let app = group("Synth Code")
    app.addItem(withTitle:"About Synth Code",action:#selector(NSApplication.orderFrontStandardAboutPanel(_:)),keyEquivalent:"")
    if let populateAppMenu {
      app.addItem(.separator())
      populateAppMenu(app)
    }
    app.addItem(.separator())
    app.addItem(withTitle:"Hide Synth Code",action:#selector(NSApplication.hide(_:)),keyEquivalent:"h")
    app.addItem(withTitle:"Quit Synth Code",action:#selector(NSApplication.terminate(_:)),keyEquivalent:"q")
    let file = group("File")
    #if !SYNTH_RESEARCH_DESK_HELPER
    command(file,"Open project…","project/open","o")
    command(file,"Saved coding sessions…","sessions")
    if insertCompanionMenus != nil {
      command(file,"New window","studio-window","n",[.command,.shift])
      command(file,"New notebook…","project/create")
    } else { command(file,"New notebook…","project/create","n",[.command,.shift]) }
    command(file,"Add notebook to folder…","project/initialize")
    command(file,"Create research examples…","project/example")
    file.addItem(.separator())
    #endif
    command(file,"Files and changes","source","e")
    command(file,"Import Roam…","roam")
    command(file,"Version history","history")
    command(file,"Handoff","handoff")
    #if !SYNTH_RESEARCH_DESK_HELPER
    command(file,"Open Terminal","project/terminal","t",[.command,.option])
    #endif
    file.addItem(.separator())
    file.addItem(withTitle:"Close",action:#selector(NSWindow.performClose(_:)),keyEquivalent:"w")
    let edit = group("Edit")
    for (title,name,key) in [("Undo","undo:","z"),("Redo","redo:","Z"),("Cut","cut:","x"),
      ("Copy","copy:","c"),("Paste","paste:","v"),("Select All","selectAll:","a")] {
      edit.addItem(withTitle:title,action:NSSelectorFromString(name),keyEquivalent:key)
    }
    let view = group("View")
    command(view,"Agents","mode/agents","1",[.command,.option])
    command(view,"Notebook","mode/notebook","2",[.command,.option])
    command(view,"Split","mode/split","3",[.command,.option])
    view.addItem(.separator())
    for line in NotebookLineView.allCases { command(view,line.title,line.rawValue,line.key,[.command,.option]) }
    view.addItem(.separator())
    command(view,"Today","today")
    if insertCompanionMenus != nil {
      command(view,"Search workspace","studio-search","k")
      command(view,"Show evidence","studio-evidence","e",[.command,.shift])
      command(view,"Jump to…","palette","k",[.command,.shift])
    } else { command(view,"Jump to…","palette","k") }
    command(view,"Reading view","reading","r",[.command,.option])
    command(view,"Show authors",NotebookWorkspace.authorsCommand)
    command(view,"Toggle Sidebar","sidebar","0")
    command(view,"Focus Sidebar","focus-sidebar","0",[.command,.option])
    command(view,"Quick capture","capture","d",[.command,.shift])
    command(view,"Toggle Inspector","inspect","i",[.command,.option])
    insertCompanionMenus?(menu)
    let research = group("Research")
    for (name,code) in [("Ask from selection","ask"),("Graph","graph"),("Needs you","inbox"),("Plan and changes","plan"),
      ("Review edits","review"),
      ("Agent access","access"),("Evidence","evidence"),("Experiment","experiment"),
      ("Views","views"),("Agent tools","widgets"),
      ("Proof","theory"),("Paper","paper"),("Local tools","tools")] {
      command(research,name,code)
    }
    if insertCompanionMenus != nil {
      let windows = group("Window")
      command(windows,"Switch window…","studio-switch")
      command(windows,"Restore windows…","studio-restore-windows")
      command(windows,"Workspace recovery…","studio-recovery")
      command(windows,"Connection status…","studio-status")
      command(windows,"Keyboard shortcuts…","studio-shortcuts","/",[.command,.option])
    }
    return menu
  }

  // Read the active menu so the reference follows the same key bindings as the responder chain.
  static func shortcuts(_ root: NSMenu) -> String {
    var groups = [String]()
    for parent in root.items where !parent.isHidden {
      guard let group = parent.submenu else { continue }
      var rows = [String]()
      for item in group.items where !item.keyEquivalent.isEmpty && !item.isHidden {
        var flags = item.keyEquivalentModifierMask
        let key = item.keyEquivalent
        if key.uppercased() == key && key.lowercased() != key { flags.insert(.shift) }
        var symbols = ""
        if flags.contains(.control) { symbols += "⌃" }
        if flags.contains(.option) { symbols += "⌥" }
        if flags.contains(.shift) { symbols += "⇧" }
        if flags.contains(.command) { symbols += "⌘" }
        let special = ["\r": "↩", "\t": "⇥", "\u{1B}": "⎋", "\u{F700}": "↑",
                       "\u{F701}": "↓", "\u{F702}": "←", "\u{F703}": "→"]
        rows.append(symbols + (special[key] ?? key.uppercased()) + "\t" + item.title)
      }
      if !rows.isEmpty { groups.append(([group.title] + rows).joined(separator: "\n")) }
    }
    return groups.joined(separator: "\n\n")
  }

  private static let shortcutPanel = NotebookShortcutPanel()

  static func showShortcuts(in window: NSWindow) {
    guard let menu = NSApp.mainMenu, window.isVisible, !window.isMiniaturized,
      window.attachedSheet == nil, NSApp.activationPolicy() != .prohibited else { return }
    shortcutPanel.present(shortcuts(menu), near: window)
  }

  private func installMenu() {
    NSApp.mainMenu = Self.buildMenu(notebookTarget: self, notebookAction: #selector(performMenu(_:)))
  }

  @objc private func performMenu(_ sender: NSMenuItem) {
    guard let code = sender.representedObject as? String, let controller else { return }
    #if SYNTH_RESEARCH_DESK_HELPER
    if code == "sessions" || code.hasPrefix("project/") { return }
    #endif
    if code == "sessions" { NotebookSavedSessions.choose(controller:controller) }
    else if code.hasPrefix("project/") { controller.projectCommand(String(code.dropFirst(8))) }
    else if code.hasPrefix("mode/") { controller.workspace.switchMode(String(code.dropFirst(5))) }
    else if let line = NotebookLineView(rawValue:code) { controller.workspace.show(line) }
    else if code == "today" { controller.workspace.goToToday() }
    else if code == "inspect" { controller.workspace.toggleInspector() }
    else if code == "sidebar" { controller.workspace.toggleTree() }
    else if code == "focus-sidebar" { controller.workspace.focusTree() }
    else if code == "capture" { controller.workspace.quickCapture() }
    else { controller.research(code,selection:controller.workspace.currentSelection) }
  }
}

/// A single modeless reference follows the active menu without replacing the editor.
@MainActor
private final class NotebookShortcutPanel: NSPanel {
  private let reference = NSTextView()

  init() {
    super.init(contentRect: NSRect(x: 0, y: 0, width: 408, height: 480),
               styleMask: [.titled, .closable, .resizable], backing: .buffered, defer: true)
    title = "Keyboard shortcuts"
    isReleasedWhenClosed = false
    contentMinSize = NSSize(width: 300, height: 180)
    collectionBehavior = [.moveToActiveSpace, .fullScreenAuxiliary]
    let scroll = NSScrollView(frame: contentLayoutRect)
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    reference.frame = NSRect(origin: .zero, size: scroll.contentSize)
    reference.autoresizingMask = [.width]
    reference.isEditable = false
    reference.isSelectable = true
    reference.isHorizontallyResizable = false
    reference.isVerticallyResizable = true
    reference.textContainer?.widthTracksTextView = true
    reference.textContainerInset = NSSize(width: 14, height: 12)
    reference.font = .systemFont(ofSize: 14)
    reference.setAccessibilityLabel("Shortcuts by menu")
    scroll.documentView = reference
    contentView = scroll
    initialFirstResponder = reference
  }

  func present(_ text: String, near owner: NSWindow) {
    if reference.string != text {
      reference.string = text
      reference.scrollToBeginningOfDocument(nil)
    }
    if !isVisible {
      let origin = NSPoint(x: owner.frame.midX - frame.width / 2, y: owner.frame.midY - frame.height / 2)
      setFrame(constrainFrameRect(NSRect(origin: origin, size: frame.size), to: owner.screen), display: false)
    }
    makeKeyAndOrderFront(nil)
  }

  override func cancelOperation(_ sender: Any?) { performClose(sender) }
}

/// The notebook could not start: what is missing, and the way on.
@MainActor
final class NotebookUnavailableController: NSViewController {
  /// Only these causes are ended by installing Python.
  private static let wantsPython: Set<String> = ["local_runtime_unavailable", "python_too_old"]
  private static let pythonPage = URL(string: "https://www.python.org/downloads/macos/")!
  private let cause: String
  private let offersPython: Bool
  private let visit: (URL) -> Void
  private let retry: () -> Void
  private let close: () -> Void
  private(set) var buttons: [NSButton] = []

  init(_ error: Error, visit: @escaping (URL) -> Void = { NSWorkspace.shared.open($0) },
    retry: @escaping () -> Void, close: @escaping () -> Void) {
    cause = error.localizedDescription
    offersPython = (error as? NotebookService.Refusal).map { Self.wantsPython.contains($0.code) } ?? false
    (self.visit, self.retry, self.close) = (visit, retry, close)
    super.init(nibName: nil, bundle: nil)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  /// Run `start`; when it refuses, say so on a sheet of `window` that can run it again.
  static func attempt(in window: NSWindow, close: @escaping () -> Void = {}, start: @escaping () throws -> Void) {
    do { try start() }
    catch {
      #if SYNTH_RESEARCH_DESK_HELPER
        if ProcessInfo.processInfo.environment["SYNTH_DESK_READY"] == "1" {
          NotebookApplication.writeRefusalAndExit(error)
        }
      #endif
      let sheet = NSWindow(contentRect: .zero, styleMask: [.titled], backing: .buffered, defer: false)
      sheet.isReleasedWhenClosed = false
      sheet.contentViewController = NotebookUnavailableController(error,
        retry: { [weak sheet, weak window] in
          guard let window else { return }
          if let sheet { window.endSheet(sheet); sheet.contentViewController = nil }
          attempt(in: window, close: close, start: start)
        },
        close: { [weak sheet, weak window] in
          if let window, let sheet { window.endSheet(sheet); sheet.contentViewController = nil }
          close()
        })
      if window.isVisible { window.beginSheet(sheet) }
      else { DispatchQueue.main.async { [weak window] in window?.beginSheet(sheet) } }
    }
  }

  override func loadView() {
    let width: CGFloat = 420
    let container = NSView(frame: NSRect(x: 0, y: 0, width: width, height: 118))
    let heading = NSTextField(labelWithString: "Notebook unavailable")
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.frame = NSRect(x: 18, y: 82, width: width - 36, height: 20)
    let reason = NSTextField(wrappingLabelWithString: cause)
    reason.font = .systemFont(ofSize: 13)
    reason.frame = NSRect(x: 18, y: 46, width: width - 36, height: 34)
    container.addSubview(heading)
    container.addSubview(reason)
    let choices: [(String, Selector, CGFloat, String)] =
      (offersPython ? [("Get Python", #selector(getPython), 104, "\r")] : [])
      + [("Try again", #selector(tryAgain), 92, offersPython ? "" : "\r"), ("Close", #selector(finish), 74, "\u{1b}")]
    var x = width - 18
    for (title, action, wide, key) in choices {
      let button = NSButton(title: title, target: self, action: action)
      button.bezelStyle = .rounded
      button.keyEquivalent = key
      x -= wide
      button.frame = NSRect(x: x, y: 12, width: wide, height: 26)
      x -= 8
      container.addSubview(button)
      buttons.append(button)
    }
    view = container
  }

  @objc private func getPython() { visit(Self.pythonPage) }
  @objc private func tryAgain() { retry() }
  @objc private func finish() { close() }
}
