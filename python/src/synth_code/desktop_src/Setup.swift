import AppKit

@MainActor
enum Setup {
  static var historyEditable: Bool {
    UserDefaults.standard.volatileDomain(forName: UserDefaults.argumentDomain)["noHistory"] == nil
  }

  static func menu(_ name: String, _ items: [String]) -> NSPopUpButton {
    let control = NSPopUpButton(frame: NSRect(x: 0, y: 0, width: 168, height: 26), pullsDown: false)
    control.setAccessibilityLabel(name)
    control.addItems(withTitles: items)
    return control
  }

  // Keep pins outside the rolling history so a thirteenth visit cannot evict one.
  static var allowsPins: Bool {
    historyEditable && !UserDefaults.standard.bool(forKey: "noHistory")
  }

  static var pinned: [Destination] {
    get {
      guard allowsPins, let data = UserDefaults.standard.data(forKey: "pinnedThreads"),
        let list = try? JSONDecoder().decode([Destination].self, from: data)
      else { return [] }
      return list.prefix(64).map { followingApp($0) }
    }
    set {
      guard allowsPins else { return }
      if newValue.isEmpty {
        UserDefaults.standard.removeObject(forKey: "pinnedThreads")
      } else if let data = try? JSONEncoder().encode(Array(newValue.prefix(64))) {
        UserDefaults.standard.set(data, forKey: "pinnedThreads")
      }
    }
  }

  /// The threads that the person put away, by thread key. The search still finds them.
  static var archived: Set<String> {
    get { allowsPins ? Set(UserDefaults.standard.stringArray(forKey: "archivedThreads") ?? []) : [] }
    set { if allowsPins { UserDefaults.standard.set(newValue.sorted(), forKey: "archivedThreads") } }
  }

  static func savedConnections(in defaults: UserDefaults) -> [Destination] {
    // A temporary launch may name its own sessions without restoring the owner's history.
    let bytes: Data?
    if defaults.bool(forKey: "noHistory") {
      bytes = defaults.volatileDomain(forName: UserDefaults.argumentDomain)["connections"] as? Data
    } else if defaults.object(forKey: "connections") != nil {
      bytes = defaults.data(forKey: "connections")
    } else {
      // A launcher's starting projects are a fallback. Supplying them through
      // -connections would shadow every later write to the same defaults key.
      let arguments = defaults.volatileDomain(forName: UserDefaults.argumentDomain)
      bytes = defaults.object(forKey: "noHistory") == nil ? arguments["initialConnections"] as? Data : nil
    }
    guard let bytes, let value = try? JSONDecoder().decode([Destination].self, from: bytes) else { return [] }
    return value.map { followingApp($0) }
  }

  /// A conversation that used the client inside the app goes on with the one this app holds: an update changes its content,
  /// and a move of the app changes its path. Every other client stays pinned to its digest.
  static func followingApp(_ saved: Destination, bundled: URL = CliBootstrap.bundledURL()) -> Destination {
    guard saved.executable.hasSuffix(".app/" + CliBootstrap.bundledRelativePath),
      let digest = try? Destination.executableDigest(bundled.path) else { return saved }
    return Destination(workspace: saved.workspace, state: saved.state, run: saved.run,
                       executable: bundled.path, digest: digest, port: saved.port)
  }

  static var saved: [Destination] {
    get { savedConnections(in: .standard) }
    set {
      guard !UserDefaults.standard.bool(forKey: "noHistory") else { return }
      if let bytes = try? JSONEncoder().encode(Array(newValue.prefix(60))) {
        UserDefaults.standard.set(bytes, forKey: "connections")
      }
    }
  }

  static func codingProject() throws -> Destination? {
    let picker = NSOpenPanel()
    picker.title = "Open coding project"
    picker.prompt = "Open"
    picker.canChooseDirectories = true
    picker.canChooseFiles = false
    picker.allowsMultipleSelection = false
    guard picker.runModal() == .OK, let root = picker.url else { return nil }
    guard let client = try clientLocation() else { return nil }
    return Destination(
      workspace: root.resolvingSymlinksInPath().path, state: nil,
      run: "code-" + UUID().uuidString.lowercased(),
      executable: client.path, digest: try Destination.executableDigest(client.path), port: nil)
  }

  // A conversation starts with an empty directory, never the last repository.
  static func conversation() throws -> Destination {
    guard let client = try clientLocation(interactive: false) else {
      throw Refusal("Not_connected")
    }
    let run = "code-" + UUID().uuidString.lowercased()
    let files = FileManager.default
    guard let root = Destination.conversations else { throw Refusal("application_support_unavailable") }
    let workspace = root.appendingPathComponent(run, isDirectory: true)
    let mode: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
    try files.createDirectory(at: root, withIntermediateDirectories: true, attributes: mode)
    try files.createDirectory(at: workspace, withIntermediateDirectories: false, attributes: mode)
    return Destination(workspace: workspace.resolvingSymlinksInPath().path, state: nil,
                       run: run, executable: client.path,
                       digest: try Destination.executableDigest(client.path), port: nil)
  }

  /// The app knows the client that belongs to it. Its digest is compared when it starts.
  static var hasClient: Bool {
    let info = Bundle.main.infoDictionary ?? [:]
    if info["SynthCodeClientSHA256"] is String {
      let path = info["SynthCodeClientPath"] as? String ?? siblingClient.path
      if FileManager.default.isExecutableFile(atPath: path) { return true }
    }
    return bundledClient() != nil
  }

  /// A downloaded app names no client: it carries its own, which the app's signature covers.
  static func bundledClient(in bundle: URL = Bundle.main.bundleURL) -> URL? {
    let client = CliBootstrap.bundledURL(bundleURL: bundle)
    return FileManager.default.isExecutableFile(atPath: client.path) ? client : nil
  }

  private static var siblingClient: URL {
    Bundle.main.bundleURL.deletingLastPathComponent().appendingPathComponent("client/bin/synth-code")
  }

  static func usageClient() throws -> URL? {
    try clientLocation(interactive: false)
  }

  static func pinnedClient(in info: [String: Any]) throws -> URL? {
    // Local builds pin the CLI at build time. Never resolve it from the open project.
    guard let path = info["SynthCodeClientPath"] as? String,
      let digest = info["SynthCodeClientSHA256"] as? String
    else { return nil }
    guard try Destination.executableDigest(path) == digest else { throw Refusal("client_changed") }
    return URL(fileURLWithPath: path)
  }

  private static func clientLocation(interactive: Bool = true) throws -> URL? {
    if let pinned = try pinnedClient(in: Bundle.main.infoDictionary ?? [:]) {
      return pinned
    }
    if let digest = Bundle.main.object(forInfoDictionaryKey: "SynthCodeClientSHA256") as? String {
      let sibling = siblingClient
      if FileManager.default.fileExists(atPath: sibling.path) {
        guard try Destination.executableDigest(sibling.path) == digest else { throw Refusal("client_changed") }
        return sibling
      }
    }
    if let bundled = bundledClient() { return bundled }
    guard interactive else { return nil }
    let picker = NSOpenPanel()
    picker.title = "Installed synth-code executable"
    picker.canChooseDirectories = false
    picker.canChooseFiles = true
    picker.allowsMultipleSelection = false
    picker.showsHiddenFiles = true
    return picker.runModal() == .OK ? picker.url : nil
  }

  static func choose(manager: Bool = false) throws -> Destination? {
    NSApp.activate(ignoringOtherApps: true)
    let workspace = NSOpenPanel()
    workspace.title = "Project"
    workspace.canChooseDirectories = true
    workspace.canChooseFiles = false
    workspace.allowsMultipleSelection = false
    guard workspace.runModal() == .OK, let root = workspace.url else { return nil }
    guard let locator = try clientLocation() else { return nil }
    let digest = try Destination.executableDigest(locator.path)
    if manager {
      return Destination(
        workspace: root.resolvingSymlinksInPath().path,
        state: nil, run: Destination.managerEntry, executable: locator.path,
        digest: digest, port: nil)
    }
    let dialog = Dialog()
    dialog.messageText = "Attach to session"
    dialog.informativeText = "\(root.lastPathComponent) · \(digest.prefix(12))"
    let run = NSTextField(string: "")
    let port = NSTextField(string: "")
    let state = NSTextField(string: "")
    let fields = [
      (run, "Named run"), (port, "Local Codex port · optional"),
      (state, "State directory · optional"),
    ]
    let box = NSStackView()
    box.orientation = .vertical
    box.alignment = .leading
    for (field, title) in fields {
      field.setAccessibilityLabel(title)
      field.widthAnchor.constraint(equalToConstant: 356).isActive = true
      box.addArrangedSubview(label(title, secondary: true))
      box.addArrangedSubview(field)
    }
    // Reserve space above the first caption inside the alert accessory.
    box.edgeInsets = NSEdgeInsets(top: 12, left: 0, bottom: 0, right: 0)
    box.frame = NSRect(origin: .zero, size: box.fittingSize)
    dialog.accessoryView = box
    dialog.addButton(withTitle: "Attach")
    dialog.addButton(withTitle: "Cancel")
    dialog.window.initialFirstResponder = run
    guard dialog.runModal() == .alertFirstButtonReturn else { return nil }
    let name = run.stringValue
    let server = UInt16(port.stringValue)
    let directory = state.stringValue
    guard name.range(of: "^[a-zA-Z0-9_-]{1,96}$", options: .regularExpression) != nil,
      name != "main", port.stringValue.isEmpty || (server ?? 0) > 0,
      directory.isEmpty || directory.hasPrefix("/")
    else { throw Refusal("invalid_session") }
    return Destination(
      workspace: root.resolvingSymlinksInPath().path,
      state: directory.isEmpty ? nil : directory, run: name,
      executable: locator.path, digest: digest, port: server)
  }

  static func warn(_ text: String, detail: String = "") {
    let dialog = Dialog()
    dialog.messageText = text
    dialog.informativeText = detail
    dialog.addButton(withTitle: "Close")
    dialog.runModal()
  }

  static func confirmStop(_ turn: String) -> Bool {
    let dialog = Dialog()
    dialog.messageText = "Stop this review?"
    dialog.informativeText = turn
    dialog.addButton(withTitle: "Keep running")
    dialog.addButton(withTitle: "Stop review")
    return dialog.runModal() == .alertSecondButtonReturn
  }
}

/// The step before anything starts the client: the client inside the app installs itself on its first run, which can take minutes.
/// A client that was ready before does not hold the start up. It is checked beside it.
@MainActor
final class ClientSetup {
  enum Stage: Equatable { case checking, needsUV, failed(String?) }
  typealias Check = (URL, @escaping @Sendable (ClientCheck) -> Void) throws -> Process?

  static let uvPage = URL(string: "https://docs.astral.sh/uv/")!
  static let readyKey = "readyClient"
  /// A client that is installed answers sooner than this, and then no window comes up for it.
  static let quiet: TimeInterval = 1.5

  private let client: URL
  private let digest: String
  private let defaults: UserDefaults
  private let check: Check
  private let raise: (NSWindow) -> Void
  private var begin: (() -> Void)?
  private var process: Process?
  private var clock: Timer?
  private var since = Date()
  private(set) var stage: Stage = .checking
  private(set) lazy var view = ClientSetupView(again: { [weak self] in self?.again() }, visit: { NSWorkspace.shared.open($0) },
                                               leave: { [weak self] in self?.leave() })
  private(set) lazy var window: NSWindow = {
    let window = NSWindow(contentRect: .zero, styleMask: [.titled, .miniaturizable], backing: .buffered, defer: false)
    window.isReleasedWhenClosed = false
    window.title = "Synth Code"
    window.contentView = view
    return window
  }()

  /// The rest of the app has started.
  var isDone: Bool { begin == nil }
  /// The client did not start, so nothing that needs it can, until a later check finds it ready.
  private(set) var isRefused = false
  /// The answer changed after the rest of the app had started.
  var onChange: () -> Void = {}

  init(client: URL, defaults: UserDefaults = .standard,
    check: @escaping Check = { try ClientCheck.start($0, environment: ClientEnvironment.forLaunch(), done: $1) },
    raise: @escaping @MainActor (NSWindow) -> Void = { if !$0.isVisible { $0.center() }; $0.makeKeyAndOrderFront(nil) },
    begin: @escaping () -> Void) throws {
    (self.client, self.defaults, self.check, self.raise, self.begin) = (client, defaults, check, raise, begin)
    digest = try Destination.executableDigest(client.path)
  }

  func start() {
    if defaults.string(forKey: Self.readyKey) == digest { goOn() }
    run()
  }

  /// The notebook works without the client, so the app can go on. While the client installs itself, leaving means to quit.
  private func leave() {
    guard stage != .checking || isDone else { return NSApp.terminate(nil) }
    window.orderOut(nil)
    goOn()
  }

  func present() {
    window.setContentSize(view.fittingSize)
    raise(window)
  }

  /// Ends a check that still runs, as the app quits.
  func stop() {
    clock?.invalidate()
    if let process, process.isRunning { process.terminate() }
  }

  private func goOn() {
    guard let begin else { return onChange() }
    self.begin = nil
    begin()
  }

  /// A person asked for it, so the window shows it from the start, also when the rest of the app is open.
  func again() {
    run()
    present()
  }

  private func run() {
    guard process == nil else { return }
    since = Date()
    show(.checking)
    clock?.invalidate()
    clock = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
      MainActor.assumeIsolated { self?.tick() }
    }
    do {
      process = try check(client) { [weak self] end in
        Task { @MainActor in self?.ended(end) }
      }
    } catch { ended(.failed(error.localizedDescription)) }
  }

  private func tick() {
    let waited = Date().timeIntervalSince(since)
    view.show(stage, seconds: Int(waited), mayLeave: isDone)
    if !isDone, waited >= Self.quiet, !window.isVisible { present() }
  }

  private func ended(_ end: ClientCheck) {
    clock?.invalidate()
    process = nil
    switch end {
    case .ready:
      isRefused = false
      if Setup.historyEditable { defaults.set(digest, forKey: Self.readyKey) }
      window.orderOut(nil)
      goOn()
    case .needsUV: refuse(.needsUV)
    case .failed(let line): refuse(.failed(line))
    }
  }

  private func refuse(_ stage: Stage) {
    defaults.removeObject(forKey: Self.readyKey)
    isRefused = true
    show(stage)
    present()
    if isDone { onChange() }
  }

  private func show(_ stage: Stage) {
    self.stage = stage
    view.show(stage, seconds: 0, mayLeave: isDone)
    if window.isVisible { window.setContentSize(view.fittingSize) }
  }
}

@MainActor
final class ClientSetupView: NSStackView {
  static let width: CGFloat = 420
  let heading = label("")
  let detail = NSTextField(wrappingLabelWithString: "")
  let link: Button
  let again: Button
  let leave: Button
  private let progress = NSProgressIndicator()

  init(again: @escaping () -> Void, visit: @escaping (URL) -> Void, leave: @escaping () -> Void) {
    self.leave = Button("Quit", leave)
    link = Button(ClientSetup.uvPage.absoluteString) { visit(ClientSetup.uvPage) }
    self.again = Button("Try again", again)
    super.init(frame: .zero)
    orientation = .vertical; alignment = .leading; spacing = 10
    edgeInsets = NSEdgeInsets(top: 20, left: 20, bottom: 20, right: 20)
    detail.font = .systemFont(ofSize: 13); detail.textColor = WorkspaceType.muted; detail.isSelectable = true
    detail.preferredMaxLayoutWidth = Self.width - 40
    progress.style = .bar; progress.isIndeterminate = true
    link.isBordered = false; link.contentTintColor = .linkColor
    self.again.isMain = true; self.again.keyEquivalent = "\r"
    let actions = NSStackView()
    actions.setViews([self.leave, self.again], in: .trailing)
    for row in [heading, progress, detail, link, actions] { addArrangedSubview(row) }
    for row in [heading, progress, detail, actions] {
      row.widthAnchor.constraint(equalTo: widthAnchor, constant: -40).isActive = true
    }
    widthAnchor.constraint(equalToConstant: Self.width).isActive = true
    show(.checking, seconds: 0)
  }

  @available(*, unavailable)
  required init(coder: NSCoder) { fatalError("Built in code") }

  /// `mayLeave`: the rest of the app is open behind the setup, so leaving it does not end the app.
  func show(_ stage: ClientSetup.Stage, seconds: Int, mayLeave: Bool = false) {
    let checking = stage == .checking
    progress.isHidden = !checking; again.isHidden = checking; link.isHidden = stage != .needsUV
    leave.title = checking && !mayLeave ? "Quit" : "Not now"; leave.setAccessibilityLabel(leave.title)
    if checking { progress.startAnimation(nil) } else { progress.stopAnimation(nil) }
    switch stage {
    case .checking:
      heading.stringValue = seconds == 0 ? "Setting up" : "Setting up · " + (seconds < 60 ? "\(seconds) s" : "\(seconds / 60) min \(seconds % 60) s")
      detail.stringValue = ""
    case .needsUV: heading.stringValue = "Synth Code needs uv"; detail.stringValue = ""
    case .failed(let line): heading.stringValue = "Synth Code could not start"; detail.stringValue = line ?? ""
    }
    detail.isHidden = detail.stringValue.isEmpty
  }
}
