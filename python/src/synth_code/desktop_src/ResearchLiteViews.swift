import AppKit
import Darwin
import Foundation

// MARK: - Canonical Models & Ordering

enum ResearchHostMode: Equatable, Sendable { case standaloneLite, unifiedNotebook }

enum ResearchEntryKind: String, CaseIterable, Sendable {
  case forge, rhodes, index, hillclimb
  static let canonicalOrder: [ResearchEntryKind] = [.forge, .rhodes, .index, .hillclimb]
  static let litePlugins: [ResearchEntryKind] = [.forge, .rhodes, .index]
  var isLite: Bool { self != .hillclimb }
  var sidebarTitle: String { switch self { case .forge: "Forge"; case .rhodes: "Rhodes"; case .index: "Index"; case .hillclimb: "Hillclimb" } }
  var pickerTitle: String { sidebarTitle }
  var symbolName: String { switch self { case .forge: "doc.text"; case .rhodes: "flask"; case .index: "magnifyingglass"; case .hillclimb: "chart.line.uptrend.xyaxis" } }
  var unifiedNotebookTarget: String? { switch self { case .forge: "evidence"; case .rhodes: "experiment"; case .index: "palette"; case .hillclimb: nil } }
}

enum ResearchSurfaceKind: Equatable, Sendable {
  case plugins, forge, rhodes, index
  var headerTitle: String { switch self { case .plugins: "Plugins"; case .forge: "Forge"; case .rhodes: "Rhodes"; case .index: "Index" } }
  var unifiedNotebookTarget: String? { switch self { case .forge: "evidence"; case .rhodes: "experiment"; case .index: "palette"; case .plugins: nil } }
}

struct ResearchSidebarState: Equatable, Sendable {
  var installed: Set<ResearchEntryKind> = []
  var enabled: Set<ResearchEntryKind> = []
  var collapsed: Bool = false
  /// Why the newer version of a plugin that is on waits, in the terminal's words. Only the session knows it.
  var updates: [ResearchEntryKind: String] = [:]
  var orderedVisibleEntries: [ResearchEntryKind] { ResearchEntryKind.canonicalOrder.filter { enabled.contains($0) } }
  func visibleEntries(hostMode: ResearchHostMode) -> [ResearchEntryKind] { hostMode == .unifiedNotebook ? orderedVisibleEntries.filter { !$0.isLite } : orderedVisibleEntries }
  func isEnabled(_ kind: ResearchEntryKind) -> Bool { enabled.contains(kind) }
  func stateTitle(_ kind: ResearchEntryKind) -> String {
    guard isEnabled(kind) else { return installed.contains(kind) ? "Off" : "Not installed" }
    return updates[kind].map { "On · " + $0 } ?? "On"
  }
  static func fromRPC(_ dict: Object, collapsed: Bool) -> ResearchSidebarState {
    let inst = Set((dict["installed"] as? [String] ?? []).compactMap(ResearchEntryKind.init(rawValue:)))
    let en = Set((dict["enabled"] as? [String] ?? []).compactMap(ResearchEntryKind.init(rawValue:)))
    var updates = [ResearchEntryKind: String]()
    for row in dict["picker"] as? [Object] ?? [] {
      if let id = row["id"] as? String, let kind = ResearchEntryKind(rawValue: id) { updates[kind] = row["update"] as? String }
    }
    return ResearchSidebarState(installed: inst, enabled: en, collapsed: collapsed, updates: updates)
  }
}

// MARK: - Local CLI Runner (`SYNTH_RESEARCH_HOME/bin/synth-research` + standard user fallbacks)

enum ResearchCLIError: LocalizedError, Sendable {
  case notInstalled, timedOut, failed(code: String), malformed
  var code: String {
    switch self { case .notInstalled: "not_installed"; case .timedOut: "cli_timeout"; case .failed(let c): c; case .malformed: "malformed_response" }
  }
  var errorDescription: String? { code == "not_installed" ? "Not installed" : displayBadge }
  var displayBadge: String {
    switch code {
    case "not_installed": "Unavailable"
    case "plugin_disabled": "Disabled"
    case "cli_timeout", "orchestra_verification_timeout": "Timed out"
    case "changed", "artifact_changed": "Changed"
    case "withdrawn", "withdrawn_or_missing": "Withdrawn"
    case "inaccessible", "denied": "Inaccessible"
    case "missing", "artifact_missing", "record_missing", "trial_missing", "orchestra_journal_missing", "orchestra_descriptor_missing": "Missing"
    case "no_match": "No match"
    case "orchestra_diverged": "Replay mismatch"
    case "orchestra_cli_unavailable": "Controller unavailable"
    case "orchestra_failed": "Controller failed"
    case "orchestra_refused", "orchestra_verification_refused": "Controller refused"
    case "missing_or_duplicate_start": "Replay unavailable"
    case "journal_conflict": "Journal conflict"
    case "workspace_busy": "Workspace busy"
    case "trial_conflict": "Trial conflict"
    case "revision_conflict": "Revision conflict"
    case "not_comparable": "Not comparable"
    case "invalid_arguments", "invalid_query", "invalid_source", "invalid_title", "invalid_kind": "Invalid input"
    default: "Unavailable"
    }
  }
}

struct ResearchLiteRunner: Sendable {
  static let defaultTimeoutSeconds: TimeInterval = 15.0
  private static let maxOutputBytes = 4 * 1024 * 1024
  let environment: [String: String]; let timeoutSeconds: TimeInterval

  init(environment: [String: String] = ProcessInfo.processInfo.environment, timeoutSeconds: TimeInterval = defaultTimeoutSeconds) {
    self.environment = environment; self.timeoutSeconds = max(0.05, timeoutSeconds)
  }

  private static func pluginsAt(_ prefix: URL) -> Set<ResearchEntryKind> {
    let fm = FileManager.default
    guard fm.isExecutableFile(atPath: prefix.appendingPathComponent("bin/synth-research").path) else { return [] }
    return Set(ResearchEntryKind.litePlugins.filter { kind in
      fm.fileExists(atPath: prefix.appendingPathComponent("plugins/\(kind.rawValue)-lite/plugin.json").path)
        && fm.fileExists(atPath: prefix.appendingPathComponent("packages/\(kind.rawValue)-lite/\(kind.rawValue)_lite.py").path)
    })
  }

  var prefixURL: URL? {
    let fm = FileManager.default
    if let raw = environment["SYNTH_RESEARCH_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
      guard raw.hasPrefix("/") else { return nil }
      var isDir: ObjCBool = false
      guard fm.fileExists(atPath: raw, isDirectory: &isDir), isDir.boolValue else { return nil }
      return URL(fileURLWithPath: raw).standardizedFileURL
    }
    var candidates: [URL] = []
    if let home = environment["HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), home.hasPrefix("/") {
      let base = URL(fileURLWithPath: home)
      candidates.append(base.appendingPathComponent(".local/share/synth-research"))
      candidates.append(base.appendingPathComponent(".synth-code/research"))
    }
    if let pathEnv = environment["PATH"], !pathEnv.isEmpty {
      for dir in pathEnv.split(separator: ":") where dir.hasPrefix("/") {
        let bin = URL(fileURLWithPath: String(dir)).appendingPathComponent("synth-research")
        if fm.isExecutableFile(atPath: bin.path) {
          candidates.append(bin.resolvingSymlinksInPath().deletingLastPathComponent().deletingLastPathComponent()); break
        }
      }
    }
    for url in candidates {
      let std = url.standardizedFileURL; var isDir: ObjCBool = false
      if fm.fileExists(atPath: std.path, isDirectory: &isDir), isDir.boolValue, !Self.pluginsAt(std).isEmpty { return std }
    }
    return nil
  }

  var cliURL: URL? {
    guard let prefix = prefixURL else { return nil }
    let bin = prefix.appendingPathComponent("bin/synth-research")
    return FileManager.default.isExecutableFile(atPath: bin.path) ? bin : nil
  }

  func installedPlugins() -> Set<ResearchEntryKind> { prefixURL.map(Self.pluginsAt) ?? [] }

  private static func terminateProcessGroup(_ pid: pid_t) {
    _ = Darwin.kill(-pid, SIGTERM); var status: Int32 = 0
    for _ in 0..<10 { if Darwin.waitpid(pid, &status, WNOHANG) == pid { return }; Darwin.usleep(5_000) }
    _ = Darwin.kill(-pid, SIGKILL)
    while Darwin.waitpid(pid, &status, 0) < 0 && errno == EINTR {}
  }

  func callSync(workspace: String, plugin: String, operation: String, payloadJSON: String = "{}") throws -> Any {
    guard let cli = cliURL else { throw ResearchCLIError.notInstalled }
    var pipeFDs: [Int32] = [0, 0]
    guard Darwin.pipe(&pipeFDs) == 0 else { throw ResearchCLIError.failed(code: "cli_failed") }
    let readFD = pipeFDs[0], writeFD = pipeFDs[1]; defer { Darwin.close(readFD) }
    var actions: posix_spawn_file_actions_t?; posix_spawn_file_actions_init(&actions); defer { posix_spawn_file_actions_destroy(&actions) }
    posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0)
    posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0)
    posix_spawn_file_actions_adddup2(&actions, writeFD, STDOUT_FILENO)
    posix_spawn_file_actions_addclose(&actions, readFD); posix_spawn_file_actions_addclose(&actions, writeFD)
    var attr: posix_spawnattr_t?; posix_spawnattr_init(&attr); defer { posix_spawnattr_destroy(&attr) }
    posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_SETPGROUP)); posix_spawnattr_setpgroup(&attr, 0)
    let cliPath: String = cli.path
    let argList: [String] = [cliPath, "--workspace", workspace, plugin, operation, payloadJSON]
    let envList: [String] = environment.map { "\($0.key)=\($0.value)" }
    var argv: [UnsafeMutablePointer<CChar>?] = argList.map { strdup($0) } + [nil]
    var envp: [UnsafeMutablePointer<CChar>?] = envList.map { strdup($0) } + [nil]
    defer { for ptr in argv where ptr != nil { free(ptr) }; for ptr in envp where ptr != nil { free(ptr) } }
    var pid: pid_t = 0
    let spawnErr = posix_spawn(&pid, cliPath, &actions, &attr, &argv, &envp); Darwin.close(writeFD)
    guard spawnErr == 0, pid > 0 else { throw ResearchCLIError.notInstalled }
    let deadline = DispatchTime.now().uptimeNanoseconds &+ UInt64(timeoutSeconds * 1_000_000_000.0)
    var data = Data(); var buffer = [UInt8](repeating: 0, count: 4096); var timedOut = false; var overflowed = false
    while true {
      let now = DispatchTime.now().uptimeNanoseconds; if now >= deadline { timedOut = true; break }
      let remMs = Int32(min(Int64(50), Int64((deadline - now) / 1_000_000) + 1))
      var pfd = pollfd(fd: readFD, events: Int16(POLLIN), revents: 0)
      let ready = Darwin.poll(&pfd, 1, remMs)
      if ready > 0 {
        let count = Darwin.read(readFD, &buffer, buffer.count)
        if count > 0 { if data.count + count > Self.maxOutputBytes { overflowed = true; break }; data.append(buffer, count: count) }
        else if count == 0 || errno != EINTR { break }
      } else if ready < 0 && errno != EINTR { break }
    }
    if timedOut { Self.terminateProcessGroup(pid); throw ResearchCLIError.timedOut }
    if overflowed { Self.terminateProcessGroup(pid); throw ResearchCLIError.malformed }
    var status: Int32 = 0; var reaped = false
    while true {
      let waited = Darwin.waitpid(pid, &status, WNOHANG)
      if waited == pid { reaped = true; break }
      if (waited < 0 && errno != EINTR) || DispatchTime.now().uptimeNanoseconds >= deadline { break }
      Darwin.usleep(5_000)
    }
    if !reaped { Self.terminateProcessGroup(pid); throw ResearchCLIError.timedOut }
    let exitCode: Int32 = (status & 0x7f) == 0 ? ((status >> 8) & 0xff) : -1
    guard !data.isEmpty, let parsed = try? JSONSerialization.jsonObject(with: data) else { throw ResearchCLIError.malformed }
    if exitCode != 0 { throw ResearchCLIError.failed(code: (parsed as? [String: Any])?["error"] as? String ?? "cli_failed") }
    if let dict = parsed as? [String: Any], dict.count == 1, let code = dict["error"] as? String { throw ResearchCLIError.failed(code: code) }
    return parsed
  }

  func call(workspace: String, plugin: String, operation: String, payloadJSON: String = "{}") async throws -> Any {
    let runner = self
    return try await Task.detached(priority: .userInitiated) { try runner.callSync(workspace: workspace, plugin: plugin, operation: operation, payloadJSON: payloadJSON) }.value
  }

  /// Without a session. Only a session says that Hillclimb is on.
  func fetchStatusSync(workspace: String) -> ResearchSidebarState {
    let installed = installedPlugins(); var enabled: Set<ResearchEntryKind> = []
    let db = URL(fileURLWithPath: workspace).appendingPathComponent(".synth/research/local.sqlite").path
    if !installed.isEmpty, FileManager.default.fileExists(atPath: db),
       let map = (try? callSync(workspace: workspace, plugin: "research", operation: "list")) as? [String: Any] {
      for kind in installed where (map[kind.rawValue] as? Bool) == true { enabled.insert(kind) }
    }
    return ResearchSidebarState(installed: installed, enabled: enabled, collapsed: false)
  }

  func fetchStatus(workspace: String) async -> ResearchSidebarState {
    let runner = self
    return await Task.detached(priority: .userInitiated) { runner.fetchStatusSync(workspace: workspace) }.value
  }
  func toggle(workspace: String, plugin: ResearchEntryKind, enable: Bool) async throws -> ResearchSidebarState {
    _ = try await call(workspace: workspace, plugin: "research", operation: enable ? "enable" : "disable", payloadJSON: "{\"plugin\":\"\(plugin.rawValue)\"}")
    return await fetchStatus(workspace: workspace)
  }
}

// MARK: - View Helpers
@MainActor private final class ResearchFlippedView: NSView { override var isFlipped: Bool { true } }
@MainActor
private func setupVerticalScroll(_ scroll: NSScrollView, in host: NSView, stack: NSStackView, h: CGFloat, top: CGFloat, bottom: CGFloat) {
  stack.orientation = .vertical; stack.alignment = .leading
  let doc = ResearchFlippedView(); doc.translatesAutoresizingMaskIntoConstraints = false
  stack.translatesAutoresizingMaskIntoConstraints = false; doc.addSubview(stack)
  scroll.documentView = doc; scroll.drawsBackground = false; scroll.hasVerticalScroller = true
  scroll.autohidesScrollers = true; scroll.borderType = .noBorder; scroll.translatesAutoresizingMaskIntoConstraints = false
  host.addSubview(scroll)
  NSLayoutConstraint.activate([
    stack.leadingAnchor.constraint(equalTo: doc.leadingAnchor, constant: h), stack.trailingAnchor.constraint(equalTo: doc.trailingAnchor, constant: -h),
    stack.topAnchor.constraint(equalTo: doc.topAnchor, constant: top), stack.bottomAnchor.constraint(equalTo: doc.bottomAnchor, constant: -bottom),
    scroll.leadingAnchor.constraint(equalTo: host.leadingAnchor), scroll.trailingAnchor.constraint(equalTo: host.trailingAnchor),
    scroll.topAnchor.constraint(equalTo: host.topAnchor), scroll.bottomAnchor.constraint(equalTo: host.bottomAnchor),
    doc.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor),
  ])
}
@MainActor
private func makeActionRow(title: String, subtitle: String? = nil, badge: String? = nil, selected: Bool = false, action: @escaping () -> Void) -> NSView {
  let btn = Button(title, action)
  btn.isBordered = false; btn.alignment = .left
  btn.setAccessibilityLabel(title); btn.wantsLayer = true; btn.layer?.cornerRadius = 6
  btn.layer?.backgroundColor = (selected ? StateTone.accent.color.withAlphaComponent(0.18) : NSColor.labelColor.withAlphaComponent(0.05)).cgColor
  let aside = [subtitle, badge].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: "  ·  ")
  btn.setAccessibilityValue(aside)
  let inset = NSMutableParagraphStyle(); inset.firstLineHeadIndent = 8; inset.lineBreakMode = .byTruncatingTail
  let line = NSMutableAttributedString(string: title, attributes: [.font: WorkspaceType.reading(13), .foregroundColor: NSColor.labelColor])
  if !aside.isEmpty { line.append(NSAttributedString(string: "  ·  \(aside)", attributes: [.font: WorkspaceType.reading(13), .foregroundColor: WorkspaceType.muted])) }
  line.addAttribute(.paragraphStyle, value: inset, range: NSRange(location: 0, length: line.length))
  btn.attributedTitle = line
  btn.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
  btn.heightAnchor.constraint(greaterThanOrEqualToConstant: 28).isActive = true
  return btn
}
@MainActor
private func smallButton(_ title: String, selected: Bool = false, enabled: Bool = true, action: @escaping () -> Void) -> Button {
  let b = Button(title, action); b.font = .systemFont(ofSize: 12, weight: selected ? .semibold : .regular)
  b.isEnabled = enabled; b.setAccessibilityLabel(title)
  if selected { b.bezelColor = StateTone.accent.color.withAlphaComponent(0.25); b.setAccessibilityValue("Selected") }
  return b
}
private func encodeJSON(_ obj: [String: Any]) -> String {
  guard let data = try? JSONSerialization.data(withJSONObject: obj, options: [.sortedKeys]),
        let text = String(data: data, encoding: .utf8) else { return "{}" }
  return text
}
private func parseJSONObject(_ text: String) -> Object? {
  guard let data = text.data(using: .utf8), let obj = try? JSONSerialization.jsonObject(with: data) as? Object else { return nil }
  return obj
}
// MARK: - Experiments Disclosure Drawer (Opposite Automations, Below Side Agents)
@MainActor
final class ExperimentsDrawerView: NSView {
  var onSelectTrial: ((String) -> Void)?
  private let scroll = NSScrollView(); private let stackView = NSStackView()
  private(set) var trials: [ResearchRhodesSummary] = []

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect); stackView.spacing = 4
    scroll.setAccessibilityLabel("Experiments")
    setupVerticalScroll(scroll, in: self, stack: stackView, h: 8, top: 4, bottom: 4)
  }
  required init?(coder: NSCoder) { nil }

  func preferredHeight(maxHeight: CGFloat) -> CGFloat { min(maxHeight, max(36, CGFloat(max(1, trials.count)) * 34 + 10)) }

  func update(trials: [ResearchRhodesSummary]) {
    self.trials = trials
    for sub in stackView.arrangedSubviews { stackView.removeArrangedSubview(sub); sub.removeFromSuperview() }
    if trials.isEmpty { stackView.addArrangedSubview(label("No experiments", secondary: true)); return }
    for trial in trials {
      let row = makeActionRow(title: trial.id, subtitle: trial.rowTitle, badge: trial.progress) { [weak self] in self?.onSelectTrial?(trial.id) }
      stackView.addArrangedSubview(row); row.widthAnchor.constraint(equalTo: stackView.widthAnchor).isActive = true
    }
  }
}

// MARK: - Right-Panel Research Inspector & Inline Plugins Picker

@MainActor
final class ResearchLitePanelView: NSView {
  private enum ForgeEditMode: Equatable { case create, revise(id: String, revision: Int) }
  private static let forgeKinds = ["finding", "hypothesis", "question", "experiment", "trial", "result", "decision", "artifact"]
  private static let indexFilters: [(title: String, value: String?)] = [("All", nil), ("Files", "file"), ("Forge", "forge"), ("Rhodes", "rhodes")]

  var onRPC: ((String, Object) async throws -> Object)?
  var onTogglePlugin: ((ResearchEntryKind, Bool) -> Void)?
  var onOpenAllPlugins: (() -> Void)?
  var onTrialsUpdated: (([ResearchRhodesSummary]) -> Void)?
  var hostMode: ResearchHostMode = .standaloneLite
  var onDelegateToNotebook: ((String) -> Void)?
  private(set) var surface: ResearchSurfaceKind = .plugins; private(set) var workspacePath = ""
  private(set) var sidebarState = ResearchSidebarState(); private(set) var indexSession = ResearchIndexSession()
  private var runner = ResearchLiteRunner()
  private var forgeRecords: [ResearchForgeSummary] = []; private var forgeDetail: ResearchForgeDetail?
  private var forgeHistory: [ResearchForgeRevision] = []; private var forgeGraphNodes: [ResearchForgeGraphNode] = []
  private var showingForgeHistory = false; private var showingForgeGraph = false; private var forgeEditMode: ForgeEditMode?
  private var rhodesTrials: [ResearchRhodesSummary] = []; private var rhodesDetail: ResearchRhodesDetail?; private var openTrial: String?; nonisolated(unsafe) private var rhodesPollTask: Task<Void, Never>?
  private var indexSources: [String] = []; private var selectedIndexSource: String?; private var indexRefreshLabel: String?; private var statusMessage: String?

  private let scroll = NSScrollView(); private let contentStack = NSStackView()
  private let searchField = NSTextField(); private let rhodesOpField = NSTextField(); private lazy var rhodesDetails = DetailsDisclosure(holding: rhodesOpField)
  private let forgeKindPopup = NSPopUpButton(); private let forgeTitleField = NSTextField(); private let forgeBodyField = NSTextField()
  private let rhodesBaselinePopup = NSPopUpButton(); private let indexSourceField = NSTextField()

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    wantsLayer = true; contentStack.spacing = 8
    setupVerticalScroll(scroll, in: self, stack: contentStack, h: 14, top: 10, bottom: 14)
    searchField.placeholderString = "Search research"; searchField.setAccessibilityLabel("Search research")
    searchField.target = self; searchField.action = #selector(submitIndexSearch)
    rhodesOpField.placeholderString = "Operation and JSON"; rhodesOpField.setAccessibilityLabel("Operation and JSON")
    rhodesOpField.target = self; rhodesOpField.action = #selector(submitRhodesOperation)
    forgeKindPopup.controlSize = .small; forgeKindPopup.addItems(withTitles: Self.forgeKinds.map(humanLabel)); forgeKindPopup.setAccessibilityLabel("Kind")
    forgeTitleField.placeholderString = "Title"; forgeTitleField.setAccessibilityLabel("Title")
    forgeBodyField.placeholderString = "Body"; forgeBodyField.setAccessibilityLabel("Body")
    rhodesBaselinePopup.controlSize = .small; rhodesBaselinePopup.setAccessibilityLabel("Baseline")
    indexSourceField.placeholderString = "Source path"; indexSourceField.setAccessibilityLabel("Source path")
  }
  required init?(coder: NSCoder) { nil }
  deinit { rhodesPollTask?.cancel() }

  func resetWorkspace(_ path: String, state: ResearchSidebarState, runner: ResearchLiteRunner = ResearchLiteRunner()) {
    rhodesPollTask?.cancel(); rhodesPollTask = nil; self.runner = runner
    let changed = workspacePath != path; workspacePath = path; sidebarState = state
    if changed {
      forgeRecords = []; forgeDetail = nil; forgeHistory = []; forgeGraphNodes = []; showingForgeHistory = false; showingForgeGraph = false; forgeEditMode = nil
      rhodesTrials = []; closeTrial(); indexSession = ResearchIndexSession(); indexSources = []; selectedIndexSource = nil; indexRefreshLabel = nil
      searchField.stringValue = ""; rhodesOpField.stringValue = ""; indexSourceField.stringValue = ""; forgeTitleField.stringValue = ""; forgeBodyField.stringValue = ""; statusMessage = nil
    }
    render()
  }
  func updateSidebarState(_ state: ResearchSidebarState) { sidebarState = state; if surface == .plugins { render() } }
  func show(surface: ResearchSurfaceKind) {
    rhodesPollTask?.cancel(); self.surface = surface; statusMessage = nil
    if hostMode == .unifiedNotebook, let target = surface.unifiedNotebookTarget { onDelegateToNotebook?(target); return }
    switch surface {
    case .plugins: render()
    case .forge: forgeDetail = nil; showingForgeHistory = false; showingForgeGraph = false; forgeEditMode = nil; render(); loadForgeList()
    case .rhodes: closeTrial(); render(); loadRhodesList()
    case .index:
      searchField.stringValue = indexSession.query; render(); loadIndexSources()
      if sidebarState.isEnabled(.forge) { loadForgeList(onError: { _ in }) }
    }
  }
  func openRhodesTrial(_ trialID: String) {
    rhodesPollTask?.cancel()
    if hostMode == .unifiedNotebook { onDelegateToNotebook?("experiment"); return }
    surface = .rhodes; statusMessage = nil; render(); loadRhodesDetail(trialID: trialID)
  }
  private func callRPC(_ action: String, _ args: Object) async throws -> Object? {
    guard let rpc = onRPC else { return nil }
    do { return try await rpc(action, args) }
    catch let refusal as Refusal where refusal.code == "thread_unavailable" || refusal.code == "detached" { return nil }
    catch let refusal as Refusal { throw ResearchCLIError.failed(code: refusal.code) }
  }
  private func invokeResearch(workspace: String, plugin: String, operation: String, payload: Object = [:]) async throws -> Any {
    if let res = try await callRPC("research-call", ["workspace": workspace, "plugin": plugin, "operation": operation, "payload": payload]) {
      return res["result"] ?? res
    }
    return try await runner.call(workspace: workspace, plugin: plugin, operation: operation, payloadJSON: encodeJSON(payload))
  }

  private func fetchExperimentsList(workspace: String) async throws -> [[String: Any]] {
    if let res = try await callRPC("research-experiments", ["workspace": workspace]), let rows = res["rows"] as? [[String: Any]] { return rows }
    return (try await runner.call(workspace: workspace, plugin: "rhodes", operation: "list")) as? [[String: Any]] ?? []
  }

  private func runOp(_ plugin: String, _ op: String, payload: Object = [:], onError: ((String) -> Void)? = nil, apply: @escaping (Any) -> Void) {
    let ws = workspacePath; guard !ws.isEmpty else { return }
    Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let raw = try await self.invokeResearch(workspace: ws, plugin: plugin, operation: op, payload: payload)
        guard self.workspacePath == ws else { return }; apply(raw)
      } catch let err as ResearchCLIError {
        guard self.workspacePath == ws else { return }
        if let onError { onError(err.displayBadge) } else { self.statusMessage = err.displayBadge }
      } catch {
        guard self.workspacePath == ws else { return }
        if let onError { onError("Unavailable") } else { self.statusMessage = "Unavailable" }
      }
      self.render()
    }
  }

  // MARK: - Forge Operations

  private var forgeTitles: [String: String] { Dictionary(forgeRecords.map { ($0.id, $0.title) }, uniquingKeysWith: { first, _ in first }) }
  private func loadForgeList(onError: ((String) -> Void)? = nil) {
    runOp("forge", "list", onError: onError) { [weak self] raw in
      guard let self else { return }
      self.forgeRecords = (raw as? [[String: Any]] ?? []).compactMap { row in
        guard let id = row["id"] as? String, let title = row["title"] as? String else { return nil }
        return ResearchForgeSummary(id: id, kind: row["kind"] as? String ?? "note", title: title, digest: row["digest"] as? String ?? "", revision: row["revision"] as? Int ?? 1)
      }
      self.statusMessage = nil
    }
  }
  private func loadForgeDetail(id: String, revision: Int? = nil) {
    var args: Object = ["id": id]; if let revision { args["revision"] = revision }
    runOp("forge", "open", payload: args, onError: { [weak self] badge in
      guard let self else { return }
      let hit = self.forgeRecords.first(where: { $0.id == id })
      self.forgeDetail = ResearchForgeDetail(id: id, kind: hit?.kind ?? "record", title: hit?.title ?? id, body: "", digest: "",
        revision: revision ?? hit?.revision ?? 1, links: [], evidencePath: nil, evidenceState: badge)
      self.showingForgeHistory = false; self.showingForgeGraph = false; self.forgeEditMode = nil
    }) { [weak self] raw in
      guard let self, let dict = raw as? [String: Any] else { return }
      let art = dict["artifact"] as? [String: Any]
      self.forgeDetail = ResearchForgeDetail(
        id: dict["id"] as? String ?? id, kind: dict["kind"] as? String ?? "note", title: dict["title"] as? String ?? id,
        body: dict["body"] as? String ?? "", digest: dict["digest"] as? String ?? "", revision: dict["revision"] as? Int ?? (revision ?? 1),
        links: ResearchForgeLink.list(dict["links"], .made, titles: self.forgeTitles), evidencePath: art?["path"] as? String, evidenceState: art == nil ? nil : "Verified")
      self.showingForgeHistory = false; self.showingForgeGraph = false; self.forgeEditMode = nil; self.statusMessage = nil
      self.loadForgeLineage(id: id)
    }
  }
  /// The records that link to the open one. It holds the links it made itself.
  private func loadForgeLineage(id: String) {
    runOp("forge", "lineage", payload: ["id": id]) { [weak self] raw in
      guard let self, self.forgeDetail?.id == id, let answer = raw as? [String: Any] else { return }
      self.forgeDetail?.links.removeAll { $0.direction == .received }
      self.forgeDetail?.links += ResearchForgeLink.list(answer["linked_from"], .received)
    }
  }
  private func loadForgeHistory(id: String) {
    runOp("forge", "history", payload: ["id": id]) { [weak self] raw in
      guard let self else { return }
      self.forgeHistory = (raw as? [[String: Any]] ?? []).compactMap { row in
        guard let rid = row["id"] as? String, let title = row["title"] as? String else { return nil }
        return ResearchForgeRevision(id: rid, title: title, digest: row["digest"] as? String ?? "", revision: row["revision"] as? Int ?? 1)
      }
      self.showingForgeHistory = true; self.showingForgeGraph = false
    }
  }
  private func loadForgeGraph() {
    runOp("forge", "graph") { [weak self] raw in
      guard let self else { return }
      self.forgeGraphNodes = (raw as? [[String: Any]] ?? []).compactMap { row in
        guard let id = row["id"] as? String else { return nil }
        return ResearchForgeGraphNode(id: id, links: ResearchForgeLink.list(row["links"], .made, titles: self.forgeTitles))
      }
      self.showingForgeGraph = true; self.showingForgeHistory = false; self.forgeEditMode = nil; self.statusMessage = nil
    }
  }
  private func submitForgeForm() {
    guard let mode = forgeEditMode else { return }
    let title = forgeTitleField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !title.isEmpty else { statusMessage = "Invalid input"; render(); return }
    let op: String; let payload: Object
    switch mode {
    case .create: op = "create"; payload = ["kind": Self.forgeKinds[max(0, forgeKindPopup.indexOfSelectedItem)], "title": title, "body": forgeBodyField.stringValue]
    case .revise(let id, let rev): op = "revise"; payload = ["id": id, "revision": rev, "title": title, "body": forgeBodyField.stringValue]
    }
    runOp("forge", op, payload: payload) { [weak self] raw in
      guard let self else { return }
      self.forgeEditMode = nil; self.statusMessage = nil; self.loadForgeList()
      if let id = (raw as? [String: Any])?["id"] as? String { self.loadForgeDetail(id: id) }
    }
  }
  // MARK: - Rhodes Operations
  func loadRhodesList() {
    let ws = workspacePath; guard !ws.isEmpty else { return }
    Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let rows = try await self.fetchExperimentsList(workspace: ws)
        guard self.workspacePath == ws else { return }
        self.rhodesTrials = rows.compactMap(Self.parseRhodesSummary); self.onTrialsUpdated?(self.rhodesTrials); self.statusMessage = nil
      } catch let err as ResearchCLIError { guard self.workspacePath == ws else { return }; self.statusMessage = err.displayBadge }
      catch { guard self.workspacePath == ws else { return }; self.statusMessage = "Unavailable" }
      self.render()
    }
  }
  /// OPENTRIAL holds the trial that is asked for, so an answer that comes after Back opens nothing.
  private func loadRhodesDetail(trialID: String) {
    openTrial = trialID
    runOp("rhodes", "export", payload: ["id": trialID], onError: { [weak self] badge in
      guard let self, self.openTrial == trialID else { return }
      self.statusMessage = badge; self.followRhodes(trialID)
    }) { [weak self] raw in
      guard let self, self.openTrial == trialID, let dict = raw as? [String: Any],
            let trialDict = dict["trial"] as? [String: Any], let summary = Self.parseRhodesSummary(trialDict) else { return }
      let traces = (dict["trace"] as? [[String: Any]] ?? []).map(rolloutLine)
      let orch = dict["orchestra"] as? [String: Any]
      let prev = self.rhodesDetail?.summary.id == trialID ? self.rhodesDetail : nil
      self.rhodesDetail = ResearchRhodesDetail(
        summary: summary, cause: TrialCause(stored: trialDict["reason"] as? String), traceLines: traces, orchestraDecision: orch?["decision"] as? String,
        orchestraSequence: orch?["sequence"] as? Int, replayStatus: prev?.replayStatus, compareStatus: prev?.compareStatus)
      self.statusMessage = nil
      self.followRhodes(trialID)
    }
  }
  private func closeTrial() { rhodesPollTask?.cancel(); openTrial = nil; rhodesDetail = nil }
  /// Reads a running trial again one second after each answer, for as long as it runs and stays open.
  private func followRhodes(_ trialID: String) {
    rhodesPollTask?.cancel()
    guard rhodesDetail?.summary.id == trialID, rhodesDetail?.summary.isRunning == true else { return }
    rhodesPollTask = Task { @MainActor [weak self] in
      try? await Task.sleep(nanoseconds: 1_000_000_000)
      guard let self, !Task.isCancelled, self.surface == .rhodes, self.rhodesDetail?.summary.id == trialID else { return }
      self.loadRhodesDetail(trialID: trialID)
    }
  }
  @objc private func submitRhodesOperation() {
    let raw = rhodesOpField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !raw.isEmpty else { return }
    let parts = raw.split(maxSplits: 1, whereSeparator: \.isWhitespace)
    let op = String(parts[0]); let arg = parts.count > 1 ? String(parts[1]).trimmingCharacters(in: .whitespacesAndNewlines) : ""
    if op == "export" && !arg.hasPrefix("{") { loadRhodesDetail(trialID: arg); return }
    if op == "replay" && !arg.hasPrefix("{") { verifyReplay(trialID: arg); return }
    if op == "reconcile" && !arg.hasPrefix("{") { reconcileTrial(trialID: arg); return }
    if op == "compare" && !arg.hasPrefix("{") {
      let pair = arg.split(whereSeparator: \.isWhitespace).map(String.init)
      if pair.count == 2 { compareTrial(trialID: pair[0], baselineID: pair[1]); return }
    }
    let payload: Object = arg.hasPrefix("{") ? (parseJSONObject(arg) ?? [:]) : (!arg.isEmpty ? ["id": arg] : [:])
    runOp("rhodes", op, payload: payload) { [weak self] res in
      guard let self else { return }
      if let id = (res as? [String: Any])?["id"] as? String { self.loadRhodesDetail(trialID: id) }
      else if let id = ((res as? [String: Any])?["trial"] as? [String: Any])?["id"] as? String { self.loadRhodesDetail(trialID: id) }
      else { self.loadRhodesList() }
    }
  }
  private func verifyReplay(trialID: String) {
    runOp("rhodes", "replay", payload: ["id": trialID], onError: { [weak self] b in self?.rhodesDetail?.replayStatus = b }) { [weak self] raw in
      let dict = raw as? [String: Any]; let ok = (dict?["parity"] as? Bool) == true
      let dec = (dict?["decision"] as? String)?.capitalized ?? ""
      let suffix = dec.isEmpty ? "" : " · \(dec)"
      self?.rhodesDetail?.replayStatus = (ok ? "Replay verified" : "Replay mismatch") + suffix
    }
  }
  private func compareTrial(trialID: String, baselineID: String?) {
    let ws = workspacePath
    Task { @MainActor [weak self] in
      guard let self else { return }
      var baseline = baselineID
      if baseline == nil || baseline?.isEmpty == true {
        if let rows = try? await self.fetchExperimentsList(workspace: ws) { guard self.workspacePath == ws else { return }; self.rhodesTrials = rows.compactMap(Self.parseRhodesSummary) }
        guard self.workspacePath == ws else { return }
        baseline = self.rhodesTrials.first(where: { $0.id != trialID })?.id
      }
      guard let baseline, !baseline.isEmpty else { self.rhodesDetail?.compareStatus = "Not comparable"; self.render(); return }
      self.runOp("rhodes", "compare", payload: ["id": trialID, "baseline": baseline], onError: { [weak self] b in self?.rhodesDetail?.compareStatus = b }) { [weak self] raw in
        let answer = raw as? [String: Any]
        guard let delta = answer?["delta"] as? Double else { self?.rhodesDetail?.compareStatus = "Not comparable"; return }
        let points = Int((delta * 100).rounded())
        self?.rhodesDetail?.compareStatus = "Against \(AnswersFrom(stored: answer?["baseline_from"]).after(baseline)) · \(points < 0 ? "−" : "+")\(abs(points)) points"
      }
    }
  }
  private func reconcileTrial(trialID: String) { runOp("rhodes", "reconcile", payload: ["id": trialID]) { [weak self] _ in self?.statusMessage = nil; self?.loadRhodesDetail(trialID: trialID) } }
  private func cancelTrial(trialID: String) { runOp("rhodes", "cancel", payload: ["id": trialID]) { [weak self] _ in self?.loadRhodesDetail(trialID: trialID) } }

  // MARK: - Index Operations
  private func applyIndexSources(_ raw: Any, preferred: String? = nil) {
    indexSources = (raw as? [[String: Any]] ?? []).compactMap { $0["path"] as? String }
    if let preferred, indexSources.contains(preferred) { selectedIndexSource = preferred }
    else if let sel = selectedIndexSource, !indexSources.contains(sel) { selectedIndexSource = indexSources.first }
    else if selectedIndexSource == nil { selectedIndexSource = indexSources.first }
  }
  private func loadIndexSources() { runOp("index", "list") { [weak self] raw in self?.applyIndexSources(raw) } }
  private func addIndexSource() {
    let path = indexSourceField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !path.isEmpty else { statusMessage = "Invalid input"; render(); return }
    runOp("index", "add", payload: ["path": path]) { [weak self] raw in
      guard let self else { return }
      if raw is [[String: Any]] { self.applyIndexSources(raw, preferred: path) } else { self.selectedIndexSource = path; self.loadIndexSources() }
      self.indexSourceField.stringValue = ""; self.statusMessage = nil
    }
  }
  private func removeIndexSource() {
    let typed = indexSourceField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    let target = typed.isEmpty ? (selectedIndexSource ?? "") : typed
    guard !target.isEmpty else { statusMessage = "Invalid input"; render(); return }
    runOp("index", "remove", payload: ["path": target]) { [weak self] raw in self?.applyIndexSources(raw); self?.indexSourceField.stringValue = ""; self?.statusMessage = nil }
  }
  private func refreshIndexSources() {
    runOp("index", "refresh") { [weak self] raw in
      let docs = (raw as? [String: Any])?["documents"] as? Int ?? 0
      self?.indexRefreshLabel = docs == 1 ? "1 document" : "\(docs) documents"; self?.statusMessage = nil; self?.loadIndexSources()
    }
  }
  @objc private func submitIndexSearch() {
    let query = searchField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !query.isEmpty else { return }
    var payload: Object = ["query": query]; if let src = indexSession.sourceFilter { payload["source"] = src }
    runOp("index", "search", payload: payload) { [weak self] raw in
      guard let self else { return }
      let rows: [[String: Any]] = (raw as? [[String: Any]]) ?? ((raw as? [String: Any])?["hits"] as? [[String: Any]] ?? [])
      let hits = rows.compactMap { row -> ResearchIndexHit? in
        guard let ref = row["ref"] as? String, let sha = row["sha"] as? String else { return nil }
        return ResearchIndexHit(ref: ref, sha: sha, excerpt: row["excerpt"] as? String ?? "")
      }
      self.indexSession.recordSearch(query: query, hits: hits); self.statusMessage = nil
    }
  }
  private func openIndexHit(_ hit: ResearchIndexHit) {
    runOp("index", "open", payload: ["ref": hit.ref, "sha": hit.sha], onError: { [weak self] badge in
      self?.indexSession.openResult(hit, document: ResearchIndexDocument(ref: hit.ref, sha: hit.sha, body: nil, summary: nil, statusBadge: badge))
    }) { [weak self] raw in
      guard let self, let dict = raw as? [String: Any] else { return }
      if let state = dict["state"] as? String, state != "verified" {
        let badge = (dict["state_label"] as? String) ?? ResearchCLIError.failed(code: state).displayBadge
        self.indexSession.openResult(hit, document: ResearchIndexDocument(ref: hit.ref, sha: hit.sha, body: nil, summary: nil, statusBadge: badge))
      } else {
        self.indexSession.openResult(hit, document: ResearchIndexDocument(
          ref: dict["ref"] as? String ?? hit.ref, sha: dict["sha"] as? String ?? hit.sha,
          body: dict["body"] as? String, summary: dict["summary"] as? String, statusBadge: nil))
      }
    }
  }
  private static func parseRhodesSummary(_ row: [String: Any]) -> ResearchRhodesSummary? {
    guard let id = row["id"] as? String else { return nil }
    return ResearchRhodesSummary(id: id, state: row["state"] as? String ?? "unknown", model: row["model"] as? String ?? "",
      total: row["total"] as? Int ?? 0, finished: row["finished"] as? Int ?? 0, score: row["score"] as? Double, answersFrom: AnswersFrom(stored: row["answers_from"]))
  }

  // MARK: - Rendering
  private func addFull(_ view: NSView) { contentStack.addArrangedSubview(view); view.widthAnchor.constraint(equalTo: contentStack.widthAnchor).isActive = true }
  private func render() {
    for sub in contentStack.arrangedSubviews { contentStack.removeArrangedSubview(sub); sub.removeFromSuperview() }
    if let statusMessage { let b = label(statusMessage, secondary: true); b.textColor = StateTone.warn.color; addFull(b) }
    switch surface { case .plugins: renderPlugins(); case .forge: renderForge(); case .rhodes: renderRhodes(); case .index: renderIndex() }
  }
  private func renderPlugins() {
    addFull(label("Research", secondary: true))
    for kind in ResearchEntryKind.litePlugins {
      let on = sidebarState.isEnabled(kind)
      addFull(makeActionRow(title: kind.pickerTitle, badge: sidebarState.stateTitle(kind), selected: on) { [weak self] in self?.onTogglePlugin?(kind, !on) })
    }
    if onOpenAllPlugins != nil { contentStack.addArrangedSubview(smallButton("All plugins…") { [weak self] in self?.onOpenAllPlugins?() }) }
  }
  private func renderForge() {
    if let mode = forgeEditMode {
      let back = smallButton("Back") { [weak self] in self?.forgeEditMode = nil; self?.statusMessage = nil; self?.render() }
      let save = smallButton(mode == .create ? "Create" : "Save") { [weak self] in self?.submitForgeForm() }
      contentStack.addArrangedSubview(stack([back, save], spacing: 8))
      if mode == .create { addFull(forgeKindPopup) }
      addFull(forgeTitleField); addFull(forgeBodyField); return
    }
    if showingForgeGraph {
      contentStack.addArrangedSubview(smallButton("Back") { [weak self] in self?.showingForgeGraph = false; self?.render() })
      addFull(label("Graph", secondary: true))
      if forgeGraphNodes.isEmpty { addFull(label("No links", secondary: true)); return }
      for node in forgeGraphNodes {
        addFull(makeActionRow(title: forgeTitles[node.id] ?? "Record not listed", subtitle: node.links.isEmpty ? "No links" : node.links.count == 1 ? "1 link" : "\(node.links.count) links") { [weak self] in self?.loadForgeDetail(id: node.id) })
        for link in node.links { addFull(label("\(link.words) · \(link.title) · v\(link.revision)", secondary: true)) }
      }
      return
    }
    if showingForgeHistory, let detail = forgeDetail {
      contentStack.addArrangedSubview(smallButton("Back") { [weak self] in self?.showingForgeHistory = false; self?.render() })
      addFull(label("History · \(detail.title)", secondary: true))
      for rev in forgeHistory {
        addFull(makeActionRow(title: rev.rowLabel) { [weak self] in
          self?.showingForgeHistory = false; self?.forgeDetail = nil; self?.render(); self?.loadForgeDetail(id: rev.id, revision: rev.revision)
        })
      }
      return
    }
    if let detail = forgeDetail {
      let back = smallButton("Back") { [weak self] in self?.forgeDetail = nil; self?.showingForgeHistory = false; self?.render() }
      let revise = smallButton("Revise") { [weak self] in
        guard let self else { return }
        self.forgeEditMode = .revise(id: detail.id, revision: detail.revision)
        self.forgeTitleField.stringValue = detail.title; self.forgeBodyField.stringValue = detail.body; self.render()
      }
      contentStack.addArrangedSubview(stack([back, revise, smallButton("History") { [weak self] in self?.loadForgeHistory(id: detail.id) }, smallButton("Graph") { [weak self] in self?.loadForgeGraph() }], spacing: 6))
      addFull(label(detail.title)); addFull(label("\(humanLabel(detail.kind)) · v\(detail.revision)", secondary: true))
      if !detail.body.isEmpty { let b = NSTextField(wrappingLabelWithString: detail.body); b.font = WorkspaceType.reading(12); addFull(b) }
      if let ev = detail.evidenceState { addFull(label("Evidence · \(humanLabel(ev))\(detail.evidencePath.map { " · \($0)" } ?? "")", secondary: true)) }
      if !detail.links.isEmpty { 
        addFull(label("Lineage", secondary: true))
        for link in detail.links {
          addFull(makeActionRow(title: link.title, subtitle: link.words, badge: "v\(link.revision)") { [weak self] in self?.loadForgeDetail(id: link.id, revision: link.revision) })
        }
      }
      return
    }
    let newBtn = smallButton("New") { [weak self] in
      guard let self else { return }
      self.forgeEditMode = .create; self.forgeTitleField.stringValue = ""; self.forgeBodyField.stringValue = ""; self.statusMessage = nil; self.render()
    }
    contentStack.addArrangedSubview(stack([newBtn, smallButton("Graph") { [weak self] in self?.loadForgeGraph() }], spacing: 8))
    if forgeRecords.isEmpty { addFull(label("No records", secondary: true)); return }
    for rec in forgeRecords {
      addFull(makeActionRow(title: rec.title, subtitle: "\(humanLabel(rec.kind)) · v\(rec.revision)") { [weak self] in self?.loadForgeDetail(id: rec.id) })
    }
  }
  private func renderRhodes() {
    if let detail = rhodesDetail { renderTrial(detail); return }
    if rhodesTrials.isEmpty { addFull(label("No experiments", secondary: true)) }
    for t in rhodesTrials {
      addFull(makeActionRow(title: t.id, subtitle: t.rowTitle, badge: t.progress) { [weak self] in self?.loadRhodesDetail(trialID: t.id) })
    }
    addFull(rhodesDetails)  // Only a new trial and its check have no button: a person rarely writes a specification.
  }
  private func renderTrial(_ detail: ResearchRhodesDetail) {
    let trial = detail.summary
    contentStack.addArrangedSubview(smallButton("Back") { [weak self] in self?.closeTrial(); self?.render(); self?.loadRhodesList() })
    addFull(label("\(trial.id)  ·  \(trial.stateTitle)"))
    if let cause = detail.cause { addFull(label("Cause · \(cause.words)", secondary: true)) }
    addFull(label(["\(trial.progress) rollouts", trial.scoreLabel].compactMap { $0 }.joined(separator: " · "), secondary: true))
    addFull(label("Model · \(trial.answersFrom.after(trial.model))", secondary: true))
    if let decision = detail.orchestraDecision { addFull(label("Controller · \(decision.capitalized)", secondary: true)) }
    var actions: [NSView] = []
    if trial.isRunning {
      actions.append(smallButton("Cancel") { [weak self] in self?.cancelTrial(trialID: trial.id) })
      actions.append(smallButton("Check runner") { [weak self] in self?.reconcileTrial(trialID: trial.id) })
    }
    if detail.orchestraDecision != nil { actions.append(smallButton("Verify replay") { [weak self] in self?.verifyReplay(trialID: trial.id) }) }
    let baselines = trial.isCompleted ? rhodesTrials.filter { $0.isCompleted && $0.id != trial.id }.map(\.id) : []
    if !baselines.isEmpty {
      let chosen = rhodesBaselinePopup.titleOfSelectedItem
      rhodesBaselinePopup.removeAllItems(); rhodesBaselinePopup.addItems(withTitles: baselines)
      if let chosen, baselines.contains(chosen) { rhodesBaselinePopup.selectItem(withTitle: chosen) }
      actions.append(smallButton("Compare") { [weak self] in self?.compareTrial(trialID: trial.id, baselineID: self?.rhodesBaselinePopup.titleOfSelectedItem) })
      actions.append(rhodesBaselinePopup)
    }
    if !actions.isEmpty { contentStack.addArrangedSubview(stack(actions, spacing: 8)) }
    for line in [detail.replayStatus, detail.compareStatus].compactMap({ $0 }) { addFull(label(line, secondary: true)) }
    for line in detail.traceLines { addFull(label(line, secondary: true)) }
  }
  private func renderIndex() {
    if let doc = indexSession.opened {
      contentStack.addArrangedSubview(smallButton("Back") { [weak self] in
        self?.indexSession.returnToResults(); self?.searchField.stringValue = self?.indexSession.query ?? ""; self?.render()
      })
      let name = ResearchSourceName(ref: doc.ref, titles: forgeTitles)
      addFull(label(name.title)); addFull(label(name.origin, secondary: true))
      if let badge = doc.statusBadge { addFull(label(badge, secondary: true)) }
      else {
        let body = NSTextField(wrappingLabelWithString: String((doc.summary ?? doc.body ?? "").prefix(4096)))
        body.font = .monospacedSystemFont(ofSize: 11, weight: .regular); addFull(body)
      }
      return
    }
    let filterBtns = Self.indexFilters.map { opt in
      smallButton(opt.title, selected: indexSession.sourceFilter == opt.value) { [weak self] in
        guard let self else { return }
        self.indexSession.sourceFilter = opt.value
        if !self.indexSession.query.isEmpty { self.searchField.stringValue = self.indexSession.query; self.submitIndexSearch() } else { self.render() }
      }
    }
    contentStack.addArrangedSubview(stack(filterBtns, spacing: 6))
    searchField.stringValue = indexSession.query; addFull(searchField)
    if indexSession.searched && indexSession.hits.isEmpty { addFull(label("No match", secondary: true)) }
    for hit in indexSession.hits {
      let name = ResearchSourceName(ref: hit.ref, titles: forgeTitles)
      addFull(makeActionRow(title: name.title, subtitle: name.origin, selected: hit.ref == indexSession.selectedRef) { [weak self] in self?.openIndexHit(hit) })
      if !hit.excerpt.isEmpty {
        let found = NSTextField(wrappingLabelWithString: ""); found.attributedStringValue = excerptText(hit.excerpt, query: indexSession.query); addFull(found)
      }
    }
    addFull(label("Sources", secondary: true))
    for src in indexSources {
      addFull(makeActionRow(title: src, selected: src == selectedIndexSource) { [weak self] in
        self?.selectedIndexSource = src; self?.indexSourceField.stringValue = src; self?.render()
      })
    }
    if indexSources.isEmpty { addFull(label("No sources", secondary: true)) }
    addFull(indexSourceField)
    contentStack.addArrangedSubview(stack([
      smallButton("Add") { [weak self] in self?.addIndexSource() },
      smallButton("Remove") { [weak self] in self?.removeIndexSource() },
      smallButton("Refresh") { [weak self] in self?.refreshIndexSources() },
    ], spacing: 6))
    if let refreshed = indexRefreshLabel { addFull(label(refreshed, secondary: true)) }
  }
}
