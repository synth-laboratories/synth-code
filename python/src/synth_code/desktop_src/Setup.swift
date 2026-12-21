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
      return Array(list.prefix(64))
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

  static func savedConnections(in defaults: UserDefaults) -> [Destination] {
    // A temporary launch may name its own sessions without restoring the owner's history.
    let bytes: Data?
    if defaults.bool(forKey: "noHistory") {
      bytes = defaults.volatileDomain(forName: UserDefaults.argumentDomain)["connections"] as? Data
    } else {
      bytes = defaults.data(forKey: "connections")
    }
    guard let bytes, let value = try? JSONDecoder().decode([Destination].self, from: bytes) else { return [] }
    return value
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
      throw Refusal("Paired_Synth_Code_client_unavailable")
    }
    let run = "code-" + UUID().uuidString.lowercased()
    let files = FileManager.default
    let support = try files.url(for: .applicationSupportDirectory, in: .userDomainMask,
                                appropriateFor: nil, create: true)
    let root = support.appendingPathComponent("Synth Code/Threads", isDirectory: true)
    let workspace = root.appendingPathComponent(run, isDirectory: true)
    let mode: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
    try files.createDirectory(at: root, withIntermediateDirectories: true, attributes: mode)
    try files.createDirectory(at: workspace, withIntermediateDirectories: false, attributes: mode)
    return Destination(workspace: workspace.resolvingSymlinksInPath().path, state: nil,
                       run: run, executable: client.path,
                       digest: try Destination.executableDigest(client.path), port: nil)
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
      let sibling = Bundle.main.bundleURL.deletingLastPathComponent()
        .appendingPathComponent("client/bin/synth-code")
      if FileManager.default.fileExists(atPath: sibling.path) {
        guard try Destination.executableDigest(sibling.path) == digest else { throw Refusal("client_changed") }
        return sibling
      }
    }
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
        state: nil, run: "manager-entry", executable: locator.path,
        digest: digest, port: nil)
    }
    let dialog = NSAlert()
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
    let dialog = NSAlert()
    dialog.messageText = text
    dialog.informativeText = detail
    dialog.addButton(withTitle: "Close")
    dialog.runModal()
  }

  static func confirmStop(_ turn: String) -> Bool {
    let dialog = NSAlert()
    dialog.messageText = "Stop this review?"
    dialog.informativeText = turn
    dialog.addButton(withTitle: "Keep running")
    dialog.addButton(withTitle: "Stop review")
    return dialog.runModal() == .alertSecondButtonReturn
  }
}
