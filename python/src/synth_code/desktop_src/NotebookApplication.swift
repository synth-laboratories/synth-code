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
      let application = NSApplication.shared
      let delegate = NotebookApplication(service)
      application.setActivationPolicy(.regular)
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

  private static func writeRefusalAndExit(_ error: Error) -> Never {
    let reply = (error as? NotebookService.Refusal)?.reply ?? ["error": "notebook_unavailable"]
    if let response = try? JSONSerialization.data(withJSONObject: reply) {
      FileHandle.standardOutput.write(response)
    }
    exit(1)
  }

  static func attachToCodingWindow(_ window: NSWindow) {
    guard codingWindow == nil, let content = window.contentView else { return }
    NotebookUnavailableController.attempt(in:window) {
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
    window.minSize = NSSize(width:680,height:540)
    window.tabbingMode = .disallowed
    window.autorecalculatesKeyViewLoop = true
    self.window = window
    installMenu()
    window.center()
    window.makeKeyAndOrderFront(nil)
    NSApp.activate(ignoringOtherApps:true)
    // This window holds nothing but the notebook, so it ends with the sheet that says why there is none.
    NotebookUnavailableController.attempt(in:window,close:{ NSApp.terminate(nil) }) { [weak self] in
      guard let self else { return }
      controller = try NotebookController(window:window,service:service)
      controller?.start()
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
    command(file,"Open project…","project/open","o")
    command(file,"Saved coding sessions…","sessions")
    command(file,"New notebook…","project/create","n",[.command,.shift])
    command(file,"Add notebook to folder…","project/initialize")
    command(file,"Create research examples…","project/example")
    file.addItem(.separator())
    command(file,"Files and changes","source","e")
    command(file,"Import Roam…","roam")
    command(file,"Handoff","handoff")
    command(file,"Open Terminal","project/terminal","t",[.command,.option])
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
    command(view,"Jump to…","palette","k")
    command(view,"Reading view","reading","r",[.command,.option])
    command(view,"Toggle Sidebar","sidebar","0")
    command(view,"Focus Sidebar","focus-sidebar","0",[.command,.option])
    command(view,"Quick capture","capture","d",[.command,.shift])
    command(view,"Toggle Inspector","inspect","i",[.command,.option])
    insertCompanionMenus?(menu)
    let research = group("Research")
    for (name,code) in [("Ask from selection","ask"),("Graph","graph"),("Needs you","inbox"),("Plan and changes","plan"),
      ("Review edits","review"),
      ("Agent access","access"),("Evidence","evidence"),("Experiment","experiment"),
      ("Proof","theory"),("Paper","paper"),("Local tools","tools")] {
      command(research,name,code)
    }
    return menu
  }

  private func installMenu() {
    NSApp.mainMenu = Self.buildMenu(notebookTarget: self, notebookAction: #selector(performMenu(_:)))
  }

  @objc private func performMenu(_ sender: NSMenuItem) {
    guard let code = sender.representedObject as? String, let controller else { return }
    if code == "sessions" { NotebookSavedSessions.choose(controller:controller) }
    else if code.hasPrefix("project/") { controller.projectCommand(String(code.dropFirst(8))) }
    else if code.hasPrefix("mode/") { controller.workspace.switchMode(String(code.dropFirst(5))) }
    else if code == "inspect" { controller.workspace.toggleInspector() }
    else if code == "sidebar" { controller.workspace.toggleTree() }
    else if code == "focus-sidebar" { controller.workspace.focusTree() }
    else if code == "capture" { controller.workspace.quickCapture() }
    else { controller.research(code,selection:controller.workspace.currentSelection) }
  }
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
      let sheet = NSWindow(contentRect: .zero, styleMask: [.titled], backing: .buffered, defer: false)
      sheet.isReleasedWhenClosed = false
      sheet.contentViewController = NotebookUnavailableController(error,
        retry: { window.endSheet(sheet); attempt(in: window, close: close, start: start) },
        close: { window.endSheet(sheet); close() })
      if window.isVisible { window.beginSheet(sheet) }
      else { DispatchQueue.main.async { window.beginSheet(sheet) } }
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
