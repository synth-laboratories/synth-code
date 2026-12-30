// SUB-889. The previous desktop owns its defaults and runtime. Never migrate them.
import AppKit
import CryptoKit

@MainActor
enum NotebookSavedSessions {
  private static let domain = "ai.usesynth.code.SideAngel"
  private static let limit = 2 * 1024 * 1024
  private(set) static var resuming: Destination?

  struct Entry {
    let target: Destination
    let pinned: Bool
    let identity: String

    var title: String {
      let folder = URL(fileURLWithPath:target.workspace).lastPathComponent
      let place = folder == target.run ? "" : folder + "  ·  "
      return (pinned ? "•  " : "") + place + target.run
    }
  }

  private static func decode(_ settings: NotebookObject) throws -> [Entry] {
    guard (settings["noHistory"] as? Bool) != true else { return [] }
    var seen = Set<Destination>()
    var entries = [Entry]()
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    for (key, bound) in [("pinnedThreads",64), ("connections",60)] {
      guard let raw = settings[key] else { continue }
      guard let bytes = raw as? Data, bytes.count <= limit else {
        throw NotebookService.Refusal(code:"invalid_saved_sessions")
      }
      let targets = try JSONDecoder().decode([Destination].self, from:bytes)
      for target in targets.prefix(bound) {
        guard seen.insert(target).inserted, target.port == nil,
          target.workspace.hasPrefix("/"), target.executable.hasPrefix("/"),
          target.state?.hasPrefix("/") != false,
          target.run.range(of:"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$",
            options:.regularExpression) != nil,
          target.digest.range(of:"^[a-f0-9]{64}$",options:.regularExpression) != nil,
          [target.workspace,target.executable,target.state ?? "",target.run].allSatisfy({
            $0.utf8.count < 4096 && $0.rangeOfCharacter(from:.controlCharacters) == nil
          }) else { continue }
        let digest = SHA256.hash(data:try encoder.encode(target))
        entries.append(Entry(target:target,pinned:key == "pinnedThreads",
          identity:digest.map { String(format:"%02x",$0) }.joined()))
      }
    }
    return entries
  }

  private static func current() throws -> [Entry] {
    #if SYNTH_DEVELOPMENT_CONTROL
    // The previous desktop's profiles are never part of a UI inspection.
    return []
    #else
    let defaults = UserDefaults.standard
    guard !defaults.bool(forKey:"noHistory"), Setup.historyEditable else { return [] }
    return try decode(defaults.persistentDomain(forName:domain) ?? [:])
    #endif
  }

  private static func resolve(_ identity: String) throws -> Destination {
    guard let entry = try current().first(where:{ $0.identity == identity }) else {
      throw NotebookService.Refusal(code:"saved_session_changed",detail:"Saved session changed")
    }
    let target = entry.target
    var directory = ObjCBool(false)
    guard FileManager.default.fileExists(atPath:target.workspace,isDirectory:&directory),
      directory.boolValue,
      URL(fileURLWithPath:target.workspace).resolvingSymlinksInPath().path == target.workspace else {
      throw NotebookService.Refusal(code:"saved_workspace_unavailable",detail:"Folder not found")
    }
    return target
  }

  static func choose(controller: NotebookController) {
    let found = Result { try current() }
    let workspace = controller.workspace
    workspace.presentSheetPrompt(NotebookSavedSessionsController(
      entries:(try? found.get()) ?? [],
      problem:{ if case .failure = found { return "Saved sessions could not be read" }; return nil }(),
      open:{ entry in
        let target = try resolve(entry.identity)
        workspace.dismissPrompts()
        controller.open(target.workspace,action:"project/open")
      },
      resume:{ entry in
        try resume(entry)
        workspace.dismissPrompts()
      },
      close:{ workspace.dismissPrompts() }))
  }

  /// Start the companion for exactly the session that the sheet showed.
  private static func resume(_ entry: Entry) throws {
    guard try resolve(entry.identity) == entry.target,
      try Destination.executableDigest(entry.target.executable) == entry.target.digest,
      let binary = Bundle.main.executableURL else {
      throw NotebookService.Refusal(code:"saved_client_changed",detail:"Saved client changed")
    }
    let child = Process()
    child.executableURL = binary
    child.arguments = ["--coding","--saved-session",entry.identity,"--offline"]
    child.standardInput = FileHandle.nullDevice
    try child.run()
  }

  // Use the companion's own temporary-launch path. Never import approvals, pins,
  // client paths or launch commands from a notebook or from the preview below.
  private static func bind(_ target: Destination) throws {
    let defaults = UserDefaults.standard
    let name = UserDefaults.argumentDomain
    var domain = defaults.volatileDomain(forName:name)
    domain["noHistory"] = true
    domain["workspaceOnLaunch"] = true
    domain["connections"] = try JSONEncoder().encode([target])
    defaults.setVolatileDomain(domain,forName:name)
    guard !Setup.historyEditable, Setup.saved == [target], Setup.pinned.isEmpty else {
      throw NotebookService.Refusal(code:"session_binding_failed")
    }
    resuming = target
  }

  static func prepareCompanion(_ arguments: [String]) throws {
    guard arguments.contains("--saved-session") else { return }
    guard arguments.count == 5, arguments[1] == "--coding", arguments[2] == "--saved-session",
      arguments[4] == "--offline" else { throw NotebookService.Refusal(code:"invalid_arguments") }
    let target = try resolve(arguments[3])
    guard try Destination.executableDigest(target.executable) == target.digest else {
      throw NotebookService.Refusal(code:"saved_client_changed")
    }
    try bind(target)
  }

  // Offline preview of an explicitly supplied settings export. Stdout contains
  // session identities only. This process always exits before AppKit starts.
  static func preview() throws {
    var data = Data()
    while let chunk = try FileHandle.standardInput.read(upToCount:65536), !chunk.isEmpty {
      guard data.count + chunk.count <= limit else { throw NotebookService.Refusal(code:"oversized_settings") }
      data.append(chunk)
    }
    guard let settings = try PropertyListSerialization.propertyList(from:data,format:nil)
      as? NotebookObject else { throw NotebookService.Refusal(code:"invalid_settings") }
    let entries = try decode(settings)
    if let first = entries.first { try bind(first.target) }
    let response: NotebookObject = [
      "sessions":entries.map { ["run":$0.target.run, "pinned":$0.pinned] as NotebookObject },
      "restored":resuming?.run as Any? ?? NSNull(),
    ]
    FileHandle.standardOutput.write(try JSONSerialization.data(withJSONObject:response))
  }
}

/// The saved sessions of the previous desktop. What starts is on the sheet before **Resume** is pressed,
/// and what goes wrong stays on the sheet, beside the session it is about.
@MainActor
final class NotebookSavedSessionsController: NSViewController, NSTableViewDataSource, NSTableViewDelegate {
  typealias Entry = NotebookSavedSessions.Entry
  private static let width: CGFloat = 520
  private let entries: [Entry]
  private let open: (Entry) throws -> Void
  private let resume: (Entry) throws -> Void
  private let close: () -> Void
  let table = NSTableView()
  /// One line each: a long path is shortened in its middle and never pushes another fact off the sheet.
  let facts = (0..<4).map { _ in NSTextField(labelWithString: "") }
  let problem = NSTextField(labelWithString: "")
  private(set) var buttons: [NSButton] = []

  init(entries: [Entry], problem: String?, open: @escaping (Entry) throws -> Void,
    resume: @escaping (Entry) throws -> Void, close: @escaping () -> Void) {
    self.entries = entries
    (self.open, self.resume, self.close) = (open, resume, close)
    super.init(nibName: nil, bundle: nil)
    self.problem.stringValue = problem ?? ""
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  var selected: Entry? { entries.indices.contains(table.selectedRow) ? entries[table.selectedRow] : nil }

  override func loadView() {
    let inner = Self.width - 36, listed = !entries.isEmpty
    let list: CGFloat = listed ? CGFloat(min(6, entries.count)) * 26 + 4 : 0
    let height: CGFloat = 42 + (listed ? list + 83 : 22) + 22 + 48
    let container = NSView(frame: NSRect(x: 0, y: 0, width: Self.width, height: height))
    let heading = NSTextField(labelWithString: "Saved coding sessions")
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.frame = NSRect(x: 18, y: height - 34, width: inner, height: 20)
    container.addSubview(heading)
    if listed {
      let scroll = NSScrollView(frame: NSRect(x: 18, y: height - 42 - list, width: inner, height: list))
      scroll.hasVerticalScroller = entries.count > 6
      scroll.drawsBackground = false
      let column = NSTableColumn(identifier: .init("session"))
      column.width = inner - 4
      table.addTableColumn(column)
      (table.headerView, table.rowHeight, table.backgroundColor) = (nil, 24, .clear)
      table.style = .plain
      table.dataSource = self
      table.delegate = self
      table.setAccessibilityLabel("Saved local sessions")
      scroll.documentView = table
      container.addSubview(scroll)
      for (index, fact) in facts.enumerated() {
        fact.font = .systemFont(ofSize: 12)
        fact.textColor = WorkspaceType.muted
        fact.lineBreakMode = .byTruncatingMiddle
        fact.frame = NSRect(x: 18, y: 125 - CGFloat(index) * 17, width: inner, height: 16)
        container.addSubview(fact)
      }
    } else {
      let none = NSTextField(labelWithString: problem.stringValue.isEmpty ? "No saved sessions" : "")
      none.font = .systemFont(ofSize: 13)
      none.textColor = WorkspaceType.muted
      none.frame = NSRect(x: 18, y: 72, width: inner, height: 18)
      container.addSubview(none)
    }
    problem.font = .systemFont(ofSize: 12, weight: .medium)
    problem.textColor = StateTone.err.color
    problem.lineBreakMode = .byTruncatingTail
    problem.frame = NSRect(x: 18, y: 50, width: inner, height: 16)
    container.addSubview(problem)
    // Return opens the folder. Resuming starts a program, so only its own button does it.
    let choices: [(String, Selector, CGFloat, String)] = listed
      ? [("Open folder", #selector(openFolder), 104, "\r"), ("Resume", #selector(resumeSession), 84, ""),
        ("Cancel", #selector(cancel), 78, "\u{1b}")]
      : [("Close", #selector(cancel), 78, "\u{1b}")]
    var x = Self.width - 18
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
    if listed { table.selectRowIndexes([0], byExtendingSelection: false) }
    showFacts()
  }

  override func viewDidAppear() {
    super.viewDidAppear()
    if !entries.isEmpty { view.window?.makeFirstResponder(table) }
  }

  func numberOfRows(in tableView: NSTableView) -> Int { entries.count }

  func tableView(_ tableView: NSTableView, viewFor column: NSTableColumn?, row: Int) -> NSView? {
    let label = NSTextField(labelWithString: entries[row].title)
    label.font = .systemFont(ofSize: 13)
    label.lineBreakMode = .byTruncatingMiddle
    let cell = NSTableCellView(frame: NSRect(x: 0, y: 0, width: Self.width - 40, height: 24))
    label.frame = NSRect(x: 6, y: 3, width: cell.frame.width - 12, height: 18)
    label.autoresizingMask = [.width]
    cell.addSubview(label)
    cell.textField = label
    return cell
  }

  func tableViewSelectionDidChange(_ notification: Notification) {
    problem.stringValue = ""
    showFacts()
  }

  private func showFacts() {
    for button in buttons where button.keyEquivalent != "\u{1b}" { button.isEnabled = selected != nil }
    guard let target = selected?.target else { return }
    let said = ["Session  \(target.run)", "Folder  \(target.workspace)", "Client  \(target.executable)",
      "Resume  separate window, saved client and permissions"]
    // The person chooses by name and folder. Resume compares the digest itself.
    for (fact, text) in zip(facts, said) { (fact.stringValue, fact.toolTip) = (text, text) }
  }

  private func attempt(_ action: (Entry) throws -> Void) {
    guard let selected else { return }
    do { try action(selected) }
    catch { problem.stringValue = error.localizedDescription }
  }

  @objc private func openFolder() { attempt(open) }
  @objc private func resumeSession() { attempt(resume) }
  @objc private func cancel() { close() }
}
