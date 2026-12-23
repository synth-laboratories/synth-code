import CoreFoundation
import CryptoKit
import Darwin
import Foundation

typealias Object = [String: Any]

struct Refusal: LocalizedError {
  let code: String
  /// The runtime's own words for the code, which every surface shares.
  let words: String?
  init(_ code: String, words: String? = nil) { self.code = code; self.words = words }
  var errorDescription: String? {
    switch code {
    case "model_dispatch_authorized": return "Model unavailable for this account"
    case "model_not_shut_down": return "Model retired"
    default:
      guard let words, let first = words.first else { return humanLabel(code) }
      return first.uppercased() + words.dropFirst()
    }
  }
}

/// Same table as the terminal's `code_label` so both surfaces show one label per code.
private let humanLabels: [String: String] = [
  "already_paused": "Already paused", "already_active": "Already active", "limit_reached": "Limit reached",
  "not_owner": "Not owner", "cleaned_up": "Cleaned up", "no_match": "No match", "deduplicated": "Duplicate",
  "partially_failed": "Partly failed",
  "event_unreadable": "Event not readable",
  "command_worker_lost": "Interrupted",
  "command_exit_unreadable": "Result not readable",
  "time_zone_directory_missing": "Time zone files missing",
  "time_zone_file_invalid": "File not complete", "time_zone_file_unreadable": "File not readable",
  "alpha_sign_in_required": "Sign in required",
  "alpha_policy_not_offered": "Access requests unavailable",
  "alpha_policy_unreachable": "Synth not reachable",
  "alpha_policy_refused": "Access request refused",
]

/// One place to turn runtime state and refusal codes into short labels.
func humanLabel(_ code: String) -> String {
  if let known = humanLabels[code] { return known }
  let words = code.replacingOccurrences(of: "_", with: " ")
    .split(separator: " ", omittingEmptySubsequences: true).joined(separator: " ")
  guard let first = words.first else { return "" }
  return first.uppercased() + words.dropFirst()
}

/// A JSON integer from a runtime object; a boolean, a fraction or any other type is nil.
func strictInt(_ value: Any?) -> Int? {
  guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
  let intValue = number.intValue
  return number.doubleValue == Double(intValue) ? intValue : nil
}

/// String fields of a runtime object; null or non-string values are skipped, not fatal.
func stringFields(_ value: Any?) -> [String: String] {
  (value as? Object)?.compactMapValues { $0 as? String } ?? [:]
}

func string(_ data: Object, _ key: String) throws -> String {
  guard let value = data[key] as? String, !value.isEmpty, value.utf8.count <= 4096 else {
    throw Refusal("invalid_\(key)")
  }
  return value
}

struct Destination: Codable, Hashable, Sendable {
  let workspace: String
  let state: String?
  let run: String
  let executable: String
  let digest: String
  let port: UInt16?

  static func executableDigest(_ path: String) throws -> String {
    let url = URL(fileURLWithPath: path)
    let info = try url.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
    guard path.hasPrefix("/"), url.lastPathComponent == "synth-code",
      info.isRegularFile == true, let size = info.fileSize, size > 0, size <= 256 * 1024 * 1024,
      FileManager.default.isExecutableFile(atPath: path)
    else { throw Refusal("installed_client_required") }
    let bytes = try Data(contentsOf: url, options: .mappedIfSafe)
    return SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
  }

  var privateConversation: Bool {
    guard state == nil, port == nil, run.hasPrefix("code-"),
      UUID(uuidString: String(run.dropFirst(5))) != nil,
      let root = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
    else { return false }
    return workspace == root.appendingPathComponent("Synth Code/Threads").appendingPathComponent(run).path
  }

  func launch(reopenSavedThread: Bool = false) throws -> Process {
    guard try Self.executableDigest(executable) == digest else { throw Refusal("client_changed") }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: executable)
    var args = ["--offline", "--workspace", workspace, "--run", run]
    if let directory = state { args += ["--state", directory] }
    args += ["side-angel", "app"]
    if reopenSavedThread && privateConversation { args.append("--reopen-saved-thread") }
    process.arguments = args
    // No CODEX_HOME: the helper resolves the ChatGPT sign-in as the terminal does
    // (owner's choice, then the app profile when signed in, then the owner's own Codex sign-in).
    // The speech pack belongs to dictation only. The owner pipe uses Synth Code.
    process.environment = ClientEnvironment.child(of: ProcessInfo.processInfo.environment)
    process.standardError = FileHandle.nullDevice
    return process
  }
}

/// What the app hands to the client it starts. The home goes with it: approvals, removals and sign-ins
/// lie there, and the runtime reads them from the same folder.
enum ClientEnvironment {
  static let kept: Set = ["HOME", "SYNTH_CODE_HOME", "LANG", "TMPDIR", "USER", "XDG_STATE_HOME", "XDG_CONFIG_HOME"]

  /// An app opened from Finder gets the system's folders alone, and a plugin that builds its environment would not find `uv`.
  /// The folders where a person's tools are installed come last, so none of them takes the place of a system program.
  static func searchPath(home: String?) -> String {
    let system = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"], installed = ["/opt/homebrew/bin", "/usr/local/bin"]
    let own = home.flatMap { $0.hasPrefix("/") && !$0.contains(":") ? $0 + "/.local/bin" : nil }
    return (system + installed + [own].compactMap { $0 }).joined(separator: ":")
  }

  static func child(of source: [String: String]) -> [String: String] {
    var environment = source.filter { kept.contains($0.key) }
    environment["PATH"] = searchPath(home: source["HOME"])
    environment["PYTHONNOUSERSITE"] = "1"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    return environment
  }
}

/// Pluggable negotiated push-stream transport implemented in `BridgeStream.swift`.
/// Keeps `Runtime.swift` self-contained while enabling `push.v1` interleaved push frames
/// and priority request correlation whenever `BridgeStream.swift` is linked.
protocol BridgeStreamTransport: AnyObject, Sendable {
  var negotiatedProtocol: String { get }
  func request(_ action: String, _ arguments: Object) async throws -> Object
  func close()
}

/// A session owns only its pipe. Closing input leaves the daemon and its work alone.
/// The destination is immutable. The serial queue owns all mutable pipe state,
/// including shutdown, so no caller can race an exchange with a close.
final class Runtime: @unchecked Sendable {
  let destination: Destination
  private let queue = DispatchQueue(label: "dev.synth.sideangel.pipe", qos: .userInitiated)
  private var serial = 0
  private var child: Process?
  private var input: FileHandle?
  private var output: FileHandle?
  private var streamTransport: (any BridgeStreamTransport)?
  private var closed = false

  private var reopenSavedThread: Bool

  init(_ destination: Destination, reopenSavedThread: Bool = false) {
    self.destination = destination
    self.reopenSavedThread = reopenSavedThread
  }

  var bridgeProtocol: String {
    queue.sync { streamTransport?.negotiatedProtocol ?? "legacy" }
  }

  func installedStreamTransport() -> (any BridgeStreamTransport)? {
    queue.sync { streamTransport }
  }

  func installStreamTransport(_ transport: (any BridgeStreamTransport)?) throws {
    try queue.sync {
      guard !closed else { throw Refusal("detached") }
      let previous = streamTransport
      streamTransport = nil
      previous?.close()
      disconnect()
      streamTransport = transport
    }
  }

  func launchAdapterPipes() throws -> (Process, FileHandle, FileHandle) {
    try queue.sync {
      guard !closed else { throw Refusal("detached") }
      let process = try destination.launch(reopenSavedThread: reopenSavedThread)
      reopenSavedThread = false
      let requests = Pipe()
      let replies = Pipe()
      process.standardInput = requests
      process.standardOutput = replies
      try process.run()
      return (process, requests.fileHandleForWriting, replies.fileHandleForReading)
    }
  }

  private func disconnect() {
    dispatchPrecondition(condition: .onQueue(queue))
    try? input?.close()
    try? output?.close()
    child = nil
    input = nil
    output = nil
  }

  func close() {
    queue.async {
      self.closed = true
      let transport = self.streamTransport
      self.streamTransport = nil
      transport?.close()
      self.disconnect()
    }
  }

  private func connect() throws {
    dispatchPrecondition(condition: .onQueue(queue))
    if child?.isRunning == true { return }
    disconnect()
    // Only the first connection after a user selection may wake an idle daemon.
    let process = try destination.launch(reopenSavedThread: reopenSavedThread)
    reopenSavedThread = false
    let requests = Pipe()
    let replies = Pipe()
    process.standardInput = requests
    process.standardOutput = replies
    try process.run()
    child = process
    input = requests.fileHandleForWriting
    output = replies.fileHandleForReading
  }

  func request(_ action: String, _ arguments: Object = [:]) async throws -> Object {
    let activeTransport: (any BridgeStreamTransport)? = try queue.sync {
      guard !self.closed else { throw Refusal("detached") }
      return self.streamTransport
    }
    if let activeTransport {
      return try await activeTransport.request(action, arguments)
    }
    return try await withCheckedThrowingContinuation { continuation in
      queue.async {
        do {
          guard !self.closed else { throw Refusal("detached") }
          try self.connect()
          let result = try self.exchange(action, arguments)
          continuation.resume(returning: result)
        } catch {
          if !(error is Refusal) { self.disconnect() }
          continuation.resume(throwing: error)
        }
      }
    }
  }

  private func exchange(_ action: String, _ arguments: Object) throws -> Object {
    dispatchPrecondition(condition: .onQueue(queue))
    guard let input, let output, let child else { throw Refusal("detached") }
    serial += 1
    let request: Object = ["id": serial, "action": action, "arguments": arguments]
    var packet = try JSONSerialization.data(withJSONObject: request)
    guard packet.count < 65536 else { throw Refusal("request_too_large") }
    packet.append(10)
    let timer = DispatchWorkItem { [weak child] in
      // Only the private read adapter can be terminated on a stalled pipe.
      if let child, child.isRunning { child.terminate() }
    }
    let timeout: DispatchTimeInterval = .seconds(25)
    DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: timer)
    defer { timer.cancel() }
    try input.write(contentsOf: packet)
    var received = Data()
    repeat {
      let next = output.availableData
      guard !next.isEmpty, next.count + received.count <= 1_048_577 else {
        disconnect()
        throw Refusal("adapter_disconnected")
      }
      received.append(next)
    } while received.last != 10
    guard let reply = try JSONSerialization.jsonObject(with: received) as? Object,
      reply["id"] as? Int == serial
    else {
      disconnect()
      throw Refusal("invalid_receipt")
    }
    if let error = reply["error"] as? String { throw Refusal(error) }
    guard let result = reply["result"] as? Object else { throw Refusal("invalid_response") }
    return result
  }
}
struct DraftAttempt {
  let operation = UUID().uuidString
  let fingerprint: [String]
  private let textDigest: SHA256.Digest

  init(text: String, thread: String, epoch: String, route: String, expected: String?) {
    let digest = SHA256.hash(data: Data(text.utf8))
    textDigest = digest
    fingerprint = [thread, epoch, route, expected ?? "", Data(digest).base64EncodedString()]
  }

  /// The native receipt uses the first 128 bits of the canonical key for
  /// [generation, operation]. Both values are ASCII, a digest and a UUID.
  func managerTurn(generation: String) -> String? {
    guard generation.utf8.count == 64, generation.allSatisfy(\.isHexDigit) else { return nil }
    let input = "[\"\(generation)\",\"\(operation)\"]"
    let digest = SHA256.hash(data: Data(input.utf8))
    return "pill-" + digest.prefix(16).map { String(format: "%02x", $0) }.joined()
  }

  func matches(_ text: String) -> Bool {
    SHA256.hash(data: Data(text.utf8)) == textDigest
  }
}

// MARK: - Daemon <-> SideAngel Visual Panel IPC Bridge

extension Destination {
  func visualPanelBridgePaths(
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> VisualPanelBridgePaths {
    VisualPanelBridgePaths.resolve(destination: self, environment: environment)
  }
}

extension Runtime {
  @MainActor
  func makeVisualPanelBridge(
    for pill: Pill,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    pollInterval: TimeInterval = VisualPanelBridge.defaultPollInterval,
    screenshotDebounceInterval: TimeInterval = VisualPanelBridge.defaultScreenshotDebounceInterval
  ) -> VisualPanelBridge {
    VisualPanelBridge(
      pill: pill,
      paths: destination.visualPanelBridgePaths(environment: environment),
      pollInterval: pollInterval,
      screenshotDebounceInterval: screenshotDebounceInterval)
  }
}

struct VisualPanelBridgePaths: Equatable, Sendable {
  static let snapshotFilename = "mac_pill_surfaces.json"
  static let screenshotsDirectoryName = "panel_screenshots"
  static let actionsFilename = "mac_pill_panel_actions.jsonl"

  let stateDirectory: URL
  let snapshotURL: URL
  let screenshotsDirectory: URL
  let actionsURL: URL

  /// A verified owner snapshot selects one run. Disconnecting discards the prior scope.
  static func attached(_ snapshot: Object, to destination: Destination) -> VisualPanelBridgePaths? {
    guard snapshot["run"] as? String == destination.run, snapshot["epoch"] is String,
      let binding = snapshot["binding"] as? Object, let status = binding["status"] as? String,
      status == "active" || status == "unbound",
      let path = snapshot["panel_directory"] as? String, path.hasPrefix("/")
    else { return nil }
    let root = URL(fileURLWithPath: path, isDirectory: true).standardizedFileURL
    let scope = root.lastPathComponent
    let runs = root.deletingLastPathComponent()
    let surfaces = runs.deletingLastPathComponent()
    guard scope.utf8.count == 64, scope.allSatisfy(\.isHexDigit),
      runs.lastPathComponent == "runs", surfaces.lastPathComponent == "surfaces"
    else { return nil }
    if let state = destination.state {
      let base = URL(fileURLWithPath: state, isDirectory: true).standardizedFileURL
      guard surfaces.deletingLastPathComponent().path == base.path else { return nil }
    }
    return VisualPanelBridgePaths(stateDirectory: root)
  }

  init(stateDirectory: URL) {
    let dir = stateDirectory.standardizedFileURL
    self.stateDirectory = dir
    self.snapshotURL = dir.appendingPathComponent(Self.snapshotFilename)
    self.screenshotsDirectory = dir.appendingPathComponent(
      Self.screenshotsDirectoryName, isDirectory: true)
    self.actionsURL = dir.appendingPathComponent(Self.actionsFilename)
  }

  init(snapshotURL: URL, screenshotsDirectory: URL, actionsURL: URL) {
    self.stateDirectory = snapshotURL.deletingLastPathComponent().standardizedFileURL
    self.snapshotURL = snapshotURL.standardizedFileURL
    self.screenshotsDirectory = screenshotsDirectory.standardizedFileURL
    self.actionsURL = actionsURL.standardizedFileURL
  }

  /// Resolves the live state directory for Mac Pill visual panel IPC:
  /// 1. Explicit per-run `destination.state` when attached to a run with `--state`.
  /// 2. `$SYNTH_CODE_HOME` when set and non-empty.
  /// 3. Default `~/.synth-code`.
  static func resolve(
    destination: Destination? = nil,
    environment: [String: String] = ProcessInfo.processInfo.environment
  ) -> VisualPanelBridgePaths {
    if let state = destination?.state?.trimmingCharacters(in: .whitespacesAndNewlines),
      !state.isEmpty
    {
      return VisualPanelBridgePaths(
        stateDirectory: URL(fileURLWithPath: (state as NSString).expandingTildeInPath, isDirectory: true))
    }
    if let home = environment["SYNTH_CODE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines),
      !home.isEmpty
    {
      return VisualPanelBridgePaths(
        stateDirectory: URL(fileURLWithPath: (home as NSString).expandingTildeInPath, isDirectory: true))
    }
    let fallback = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(
      ".synth-code", isDirectory: true)
    return VisualPanelBridgePaths(stateDirectory: fallback)
  }
}

/// Launch-only capability. A supervisor can send one bounded envelope over a
/// prefilled pipe. Projections contain only the public loopback address.
struct PanelLaunchGrant: Decodable, Sendable {
  let directory: String
  let run: String
  let panel: String
  let owner: String
  let target: String
  let endpoint: String
  private let nonce: String

  static func receive() -> Self? {
    guard ProcessInfo.processInfo.environment["SYNTH_PANEL_LAUNCH"] == "stdin-v1" else {
      return nil
    }
    return readPipe(STDIN_FILENO)
  }

  static func readPipe(_ fd: Int32) -> Self? {
    var info = stat()
    guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFIFO else { return nil }
    var input = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
    guard poll(&input, 1, 0) == 1, input.revents & Int16(POLLIN) != 0 else { return nil }
    var data = Data(count: 4097)
    defer { data.resetBytes(in: 0..<data.count) }
    let received = data.withUnsafeMutableBytes { Darwin.read(fd, $0.baseAddress, $0.count) }
    guard (1...4096).contains(received),
      let grant = try? JSONDecoder().decode(Self.self, from: data.prefix(received)),
      grant.nonce.utf8.count == 64, grant.nonce.utf8.allSatisfy({ (33...126).contains($0) }),
      !grant.run.isEmpty, !grant.panel.isEmpty, !grant.owner.isEmpty,
      grant.target.utf8.count == 64, grant.target.allSatisfy(\.isHexDigit),
      let url = URL(string: grant.endpoint), url.host == "127.0.0.1",
      url.query == nil, url.fragment == nil,
      VisualPanelURLPolicy.isValid(url: url, nonce: grant.nonce)
    else { return nil }
    return grant
  }

  func authorize(
    id: String, kind: VisualPanelKind, ownerRole: String, evidence: EvidenceRef?,
    url: URL?, trust: VisualPanelTrust
  ) -> String? {
    guard id == panel, kind == .localApp, ownerRole == owner, evidence?.runId == run,
      evidence?.targetSha256 == target, url?.absoluteString == endpoint,
      trust != .staleInvalidated
    else { return nil }
    return nonce
  }
}

enum VisualPanelActionKind: String, Codable, Equatable, Sendable {
  case hide
  case retire
  case restart
  case focus
  case viewIntent = "view_intent"
  case blockCall = "block_call"
}

struct VisualPanelActionEvent: Codable, Equatable, Sendable {
  static let schemaVersion = "synth.mac-pill-panel-action.v1"

  let schema: String
  let action: VisualPanelActionKind
  let surfaceId: String
  let adapterId: String
  let actorKind: String
  let detail: String?
  let timestampEpochMs: Int64

  enum CodingKeys: String, CodingKey {
    case schema
    case action
    case surfaceId = "surface_id"
    case adapterId = "adapter_id"
    case actorKind = "actor_kind"
    case detail
    case timestampEpochMs = "timestamp_epoch_ms"
  }
}

enum VisualPanelBridgeError: Error, Equatable, Sendable {
  case invalidPath
  case symlinkNotAllowed(String)
  case notRegularFile(String)
  case snapshotTooLarge(actual: Int, limit: Int)
  case ioError(Int32)
  case encodingFailed(String)
}

private final class BridgeTimerBox {
  private var timer: DispatchSourceTimer?

  var isActive: Bool { timer != nil }

  func startRepeating(interval: TimeInterval, handler: @escaping @MainActor () -> Void) {
    cancel()
    let ms = max(50, Int((interval * 1000.0).rounded()))
    let source = DispatchSource.makeTimerSource(queue: .main)
    source.schedule(
      deadline: .now() + .milliseconds(ms),
      repeating: .milliseconds(ms),
      leeway: .milliseconds(25))
    source.setEventHandler {
      MainActor.assumeIsolated {
        handler()
      }
    }
    timer = source
    source.resume()
  }

  func scheduleOnce(after delay: TimeInterval, handler: @escaping @MainActor () -> Void) {
    cancel()
    let ms = max(10, Int((delay * 1000.0).rounded()))
    let source = DispatchSource.makeTimerSource(queue: .main)
    source.schedule(deadline: .now() + .milliseconds(ms), leeway: .milliseconds(10))
    source.setEventHandler { [weak self] in
      self?.cancel()
      MainActor.assumeIsolated {
        handler()
      }
    }
    timer = source
    source.resume()
  }

  func cancel() {
    timer?.cancel()
    timer = nil
  }

  deinit {
    timer?.cancel()
  }
}

/// Bridges the Synth Code daemon's `synth.mac-pill-surfaces.v1` snapshot file, zero-permission
/// `panel_screenshots/index.json` captures, and `0o600` `mac_pill_panel_actions.jsonl` user
/// action events to a live `Pill`'s `VisualPanelMux`.
@MainActor
final class VisualPanelBridge {
  nonisolated static let defaultPollInterval: TimeInterval = 0.35
  nonisolated static let defaultScreenshotDebounceInterval: TimeInterval = 0.25
  nonisolated static let maxSnapshotBytes: Int = 4 * 1024 * 1024

  private struct FileStamp: Equatable {
    let mtimeSec: Int
    let mtimeNsec: Int
    let size: Int64
    let inode: UInt64
  }

  let paths: VisualPanelBridgePaths
  let pollInterval: TimeInterval
  let screenshotDebounceInterval: TimeInterval
  private weak var pill: Pill?

  private let pollTimer = BridgeTimerBox()
  private let screenshotTimer = BridgeTimerBox()
  private let measurementExpiryTimer = BridgeTimerBox()
  private let measurementRun: String?
  var onMeasurementExpired: (() -> Void)?
  private var lastSnapshotStamp: FileStamp?
  private var applyingSnapshot = false
  private var hooksInstalled = false

  private var priorOnHide: ((String) -> Void)?
  private var priorOnRetire: ((String) -> Void)?
  private var priorOnRestart: ((String) -> Void)?
  private var priorOnFocus: ((String) -> Void)?
  private var priorOnViewIntent: ((String, String) -> Void)?
  private var priorOnBlockCall: ((String, String) throws -> Void)?
  private var blockAnswers: BlockAnswerFetch?

  private(set) var isRunning = false
  private(set) var lastSummary: VisualPanelSyncSummary?
  private(set) var lastScreenshotReceipts: [VisualPanelScreenshotReceipt] = []
  private(set) var lastError: String?

  init(
    pill: Pill,
    paths: VisualPanelBridgePaths,
    measurementRun: String? = nil,
    pollInterval: TimeInterval = VisualPanelBridge.defaultPollInterval,
    screenshotDebounceInterval: TimeInterval = VisualPanelBridge.defaultScreenshotDebounceInterval
  ) {
    self.pill = pill
    self.paths = paths
    self.measurementRun = measurementRun
    self.pollInterval = pollInterval
    self.screenshotDebounceInterval = max(0, screenshotDebounceInterval)
  }

  convenience init(
    pill: Pill,
    destination: Destination? = nil,
    environment: [String: String] = ProcessInfo.processInfo.environment,
    pollInterval: TimeInterval = VisualPanelBridge.defaultPollInterval,
    screenshotDebounceInterval: TimeInterval = VisualPanelBridge.defaultScreenshotDebounceInterval
  ) {
    self.init(
      pill: pill,
      paths: VisualPanelBridgePaths.resolve(destination: destination, environment: environment),
      pollInterval: pollInterval,
      screenshotDebounceInterval: screenshotDebounceInterval)
  }

  func start() {
    guard !isRunning else { return }
    isRunning = true
    installMuxHooks()
    _ = pollNow()
    pollTimer.startRepeating(interval: pollInterval) { [weak self] in
      _ = self?.pollNow()
    }
  }

  func stop() {
    pollTimer.cancel()
    screenshotTimer.cancel()
    measurementExpiryTimer.cancel()
    blockAnswers?.stop()
    uninstallMuxHooks()
    isRunning = false
  }

  /// `request` returns once the runtime has saved the answers in `paths`.
  func fetchBlockAnswers(with request: @escaping BlockAnswerFetch.Request) {
    blockAnswers?.stop()
    blockAnswers = BlockAnswerFetch(
      request: request,
      arrived: { [weak self] in _ = self?.pollNow() },
      failed: { [weak self] in self?.pill?.panelMux.blockAnswersMissing($0) })
  }

  /// Checks `mtime`/`size`/`inode` (rejecting symlinks) and applies `mac_pill_surfaces.json`
  /// into `pill.applyVisualPanelSnapshot(...)` only when the file has changed.
  @discardableResult
  func pollNow(captureScreenshotsImmediately: Bool = false) -> VisualPanelSyncSummary? {
    guard let pill else { return nil }
    do {
      guard let data = try readSnapshotIfChanged() else { return nil }
      applyingSnapshot = true
      defer { applyingSnapshot = false }
      let summary = try pill.applyVisualPanelSnapshot(data, session: measurementRun)
      measurementExpiryTimer.cancel()
      if let run = measurementRun, let deadline = Self.measurementExpiry(in: data, run: run) {
        scheduleMeasurementRefresh(at: deadline)
      }
      lastSummary = summary
      lastError = nil
      if captureScreenshotsImmediately || screenshotDebounceInterval == 0 {
        _ = try? refreshScreenshotsNow()
      } else {
        scheduleScreenshotRefresh()
      }
      return summary
    } catch {
      lastError = String(describing: error)
      return nil
    }
  }

  /// Only a current, fresh measurement in this run can request a new owner snapshot.
  static func measurementExpiry(in data: Data, run: String) -> Int64? {
    guard let snapshot = (try? JSONSerialization.jsonObject(with: data)) as? Object,
      let windows = snapshot["windows"] as? [Object]
    else { return nil }
    return windows.compactMap { window -> Int64? in
      guard let content = window["content"] as? Object,
        content["kind"] as? String == "glyph",
        let payload = content["payload"] as? Object,
        let manager = payload["managed_by"] as? String,
        manager == "daemon_sqlite" || manager == "owner_measurement",
        payload["daemon_run_id"] as? String == run,
        let measurement = payload["source_measurement"] as? Object,
        measurement["freshness"] as? String == "fresh",
        let expiry = measurement["valid_until_ms"] as? NSNumber,
        CFGetTypeID(expiry as CFTypeRef) != CFBooleanGetTypeID(),
        let stamp = Int64(exactly: expiry.doubleValue), stamp > 0
      else { return nil }
      return stamp
    }.min()
  }

  private func scheduleMeasurementRefresh(at deadline: Int64) {
    guard isRunning, onMeasurementExpired != nil else { return }
    let seconds = Double(deadline) / 1000 - Date().timeIntervalSince1970
    measurementExpiryTimer.scheduleOnce(after: min(seconds, 3_600)) { [weak self] in
      guard let self, self.isRunning else { return }
      if Date().timeIntervalSince1970 < Double(deadline) / 1000 {
        self.scheduleMeasurementRefresh(at: deadline)
        return
      }
      self.onMeasurementExpired?()
    }
  }

  @discardableResult
  func refreshScreenshotsNow() throws -> [VisualPanelScreenshotReceipt] {
    screenshotTimer.cancel()
    guard let pill else { return [] }
    let receipts = try pill.captureVisualPanelScreenshots(to: paths.screenshotsDirectory)
    lastScreenshotReceipts = receipts
    return receipts
  }

  func scheduleScreenshotRefresh() {
    guard pill != nil else { return }
    if screenshotDebounceInterval == 0 {
      _ = try? refreshScreenshotsNow()
      return
    }
    screenshotTimer.scheduleOnce(after: screenshotDebounceInterval) { [weak self] in
      _ = try? self?.refreshScreenshotsNow()
    }
  }

  /// Appends a single `synth.mac-pill-panel-action.v1` JSONL line to `mac_pill_panel_actions.jsonl`
  /// using `O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW` with strict `0o600` permissions.
  func recordAction(
    _ action: VisualPanelActionKind,
    surfaceId: String,
    detail: String? = nil
  ) throws {
    let trimmedId = surfaceId.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !trimmedId.isEmpty else { throw VisualPanelBridgeError.invalidPath }
    let nowMs = Int64((Date().timeIntervalSince1970 * 1000.0).rounded())
    let event = VisualPanelActionEvent(
      schema: VisualPanelActionEvent.schemaVersion,
      action: action,
      surfaceId: trimmedId,
      adapterId: "mac_pill",
      actorKind: "human",
      detail: detail,
      timestampEpochMs: nowMs)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    var lineData: Data
    do {
      lineData = try encoder.encode(event)
    } catch {
      throw VisualPanelBridgeError.encodingFailed(error.localizedDescription)
    }
    lineData.append(0x0A)
    try Self.appendPrivateLine(lineData, to: paths.actionsURL)
  }

  private func installMuxHooks() {
    guard !hooksInstalled, let mux = pill?.panelMux else { return }
    hooksInstalled = true
    priorOnHide = mux.onHideRequested
    priorOnRetire = mux.onRetireRequested
    priorOnRestart = mux.onRestartRequested
    priorOnFocus = mux.onFocusRequested
    priorOnViewIntent = mux.onViewIntentRequested
    priorOnBlockCall = mux.onBlockCallRequested

    mux.onHideRequested = { [weak self] panelId in
      self?.priorOnHide?(panelId)
      self?.handleUserAction(.hide, surfaceId: panelId)
    }
    mux.onRetireRequested = { [weak self] panelId in
      self?.priorOnRetire?(panelId)
      self?.handleUserAction(.retire, surfaceId: panelId)
    }
    mux.onRestartRequested = { [weak self] panelId in
      self?.priorOnRestart?(panelId)
      self?.handleUserAction(.restart, surfaceId: panelId)
    }
    mux.onFocusRequested = { [weak self] panelId in
      self?.priorOnFocus?(panelId)
      self?.handleUserAction(.focus, surfaceId: panelId)
    }
    mux.onViewIntentRequested = { [weak self] panelId, intent in
      self?.priorOnViewIntent?(panelId, intent)
      self?.handleUserAction(.viewIntent, surfaceId: panelId, detail: intent)
    }
    // The panel shows a call that could not be written, so this error goes back to it.
    mux.onBlockCallRequested = { [weak self] panelId, detail in
      guard let self else { throw BlockCallRefusal.notConnected }
      try self.priorOnBlockCall?(panelId, detail)
      try self.recordAction(.blockCall, surfaceId: panelId, detail: detail)
      self.blockAnswers?.ask()
    }
  }

  private func uninstallMuxHooks() {
    guard hooksInstalled else { return }
    hooksInstalled = false
    if let mux = pill?.panelMux {
      mux.onHideRequested = priorOnHide
      mux.onRetireRequested = priorOnRetire
      mux.onRestartRequested = priorOnRestart
      mux.onFocusRequested = priorOnFocus
      mux.onViewIntentRequested = priorOnViewIntent
      mux.onBlockCallRequested = priorOnBlockCall
    }
    priorOnHide = nil
    priorOnRetire = nil
    priorOnRestart = nil
    priorOnFocus = nil
    priorOnViewIntent = nil
    priorOnBlockCall = nil
  }

  private func handleUserAction(
    _ action: VisualPanelActionKind,
    surfaceId: String,
    detail: String? = nil
  ) {
    guard !applyingSnapshot else { return }
    do {
      try recordAction(action, surfaceId: surfaceId, detail: detail)
    } catch {
      lastError = String(describing: error)
    }
    scheduleScreenshotRefresh()
  }

  private func readSnapshotIfChanged() throws -> Data? {
    let path = paths.snapshotURL.path
    guard !path.isEmpty, !path.utf8.contains(0) else {
      throw VisualPanelBridgeError.invalidPath
    }
    var linkStat = Darwin.stat()
    let lstatResult = path.withCString { Darwin.lstat($0, &linkStat) }
    if lstatResult != 0 {
      if errno == ENOENT { return nil }
      throw VisualPanelBridgeError.ioError(errno)
    }
    let fileType = linkStat.st_mode & S_IFMT
    if fileType == S_IFLNK {
      throw VisualPanelBridgeError.symlinkNotAllowed(path)
    }
    guard fileType == S_IFREG else {
      throw VisualPanelBridgeError.notRegularFile(path)
    }
    guard linkStat.st_size > 0 else { return nil }
    guard linkStat.st_size <= Int64(Self.maxSnapshotBytes) else {
      throw VisualPanelBridgeError.snapshotTooLarge(
        actual: Int(min(linkStat.st_size, Int64(Int.max))), limit: Self.maxSnapshotBytes)
    }

    let stamp = FileStamp(
      mtimeSec: linkStat.st_mtimespec.tv_sec,
      mtimeNsec: linkStat.st_mtimespec.tv_nsec,
      size: linkStat.st_size,
      inode: linkStat.st_ino)
    if stamp == lastSnapshotStamp {
      return nil
    }

    let fd = path.withCString { Darwin.open($0, O_RDONLY | O_NOFOLLOW) }
    guard fd >= 0 else {
      if errno == ENOENT { return nil }
      if errno == ELOOP { throw VisualPanelBridgeError.symlinkNotAllowed(path) }
      throw VisualPanelBridgeError.ioError(errno)
    }
    defer { _ = Darwin.close(fd) }

    var openStat = Darwin.stat()
    guard Darwin.fstat(fd, &openStat) == 0 else {
      throw VisualPanelBridgeError.ioError(errno)
    }
    guard (openStat.st_mode & S_IFMT) == S_IFREG else {
      throw VisualPanelBridgeError.notRegularFile(path)
    }
    guard openStat.st_size > 0 else { return nil }
    guard openStat.st_size <= Int64(Self.maxSnapshotBytes) else {
      throw VisualPanelBridgeError.snapshotTooLarge(
        actual: Int(min(openStat.st_size, Int64(Int.max))), limit: Self.maxSnapshotBytes)
    }

    let expectedSize = Int(openStat.st_size)
    var buffer = Data(count: expectedSize)
    var totalRead = 0
    while totalRead < expectedSize {
      let chunk = buffer.withUnsafeMutableBytes { raw -> Int in
        guard let base = raw.baseAddress else { return -1 }
        return Darwin.read(fd, base.advanced(by: totalRead), expectedSize - totalRead)
      }
      if chunk < 0 {
        if errno == EINTR { continue }
        throw VisualPanelBridgeError.ioError(errno)
      }
      if chunk == 0 { break }
      totalRead += chunk
    }
    if totalRead < expectedSize {
      buffer.removeSubrange(totalRead..<expectedSize)
    }
    lastSnapshotStamp = FileStamp(
      mtimeSec: openStat.st_mtimespec.tv_sec,
      mtimeNsec: openStat.st_mtimespec.tv_nsec,
      size: openStat.st_size,
      inode: openStat.st_ino)
    return buffer
  }

  private static func ensurePrivateDirectory(_ directory: URL) throws {
    guard directory.isFileURL, !directory.path.isEmpty else {
      throw VisualPanelBridgeError.invalidPath
    }
    try FileManager.default.createDirectory(
      at: directory,
      withIntermediateDirectories: true,
      attributes: [.posixPermissions: 0o700])
  }

  private static func appendPrivateLine(_ data: Data, to destination: URL) throws {
    guard destination.isFileURL, !destination.path.isEmpty, !destination.hasDirectoryPath else {
      throw VisualPanelBridgeError.invalidPath
    }
    try ensurePrivateDirectory(destination.deletingLastPathComponent())

    let path = destination.path
    var linkStat = Darwin.stat()
    if path.withCString({ Darwin.lstat($0, &linkStat) }) == 0 {
      let fileType = linkStat.st_mode & S_IFMT
      if fileType == S_IFLNK {
        throw VisualPanelBridgeError.symlinkNotAllowed(path)
      }
      guard fileType == S_IFREG else {
        throw VisualPanelBridgeError.notRegularFile(path)
      }
    }

    let mode: mode_t = 0o600
    let fd = path.withCString {
      Darwin.open($0, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW, mode)
    }
    guard fd >= 0 else {
      if errno == ELOOP { throw VisualPanelBridgeError.symlinkNotAllowed(path) }
      throw VisualPanelBridgeError.ioError(errno)
    }
    defer { _ = Darwin.close(fd) }

    var openStat = Darwin.stat()
    guard Darwin.fstat(fd, &openStat) == 0 else {
      throw VisualPanelBridgeError.ioError(errno)
    }
    guard (openStat.st_mode & S_IFMT) == S_IFREG else {
      throw VisualPanelBridgeError.notRegularFile(path)
    }
    guard Darwin.fchmod(fd, mode) == 0 else {
      throw VisualPanelBridgeError.ioError(errno)
    }

    let writeErr: Int32 = data.withUnsafeBytes { raw in
      guard let base = raw.baseAddress else { return 0 }
      var remaining = raw.count
      var offset = 0
      while remaining > 0 {
        let written = Darwin.write(fd, base.advanced(by: offset), remaining)
        if written < 0 {
          if errno == EINTR { continue }
          return errno
        }
        offset += written
        remaining -= written
      }
      return 0
    }
    guard writeErr == 0 else {
      throw VisualPanelBridgeError.ioError(writeErr)
    }
  }
}

/// The CLI and desktop owner share an app-specific profile. Never log out the user's Codex app.
enum ChatGPTAccount {
  enum Action {
    case status, login, logout

    var arguments: [String] {
      switch self {
      case .status: return ["login", "status"]
      case .login: return ["login"]
      case .logout: return ["logout"]
      }
    }
  }

  static let directory: URL = {
    let env = ProcessInfo.processInfo.environment
    let home = env["HOME"] ?? NSHomeDirectory()
    return URL(fileURLWithPath: env["XDG_CONFIG_HOME"] ?? home + "/.config")
      .appendingPathComponent("synth-code/chatgpt", isDirectory: true)
  }()

  static func command(_ action: Action) throws -> Process {
    let manager = FileManager.default
    // HOME may be the isolated preview profile. Resolve only the executable
    // from the login user's installation and keep CODEX_HOME app-specific.
    let home = getpwuid(getuid()).map { String(cString: $0.pointee.pw_dir) } ?? NSHomeDirectory()
    let paths = [home + "/.local/bin/codex", "/opt/homebrew/bin/codex", "/usr/local/bin/codex",
                 "/Applications/Codex.app/Contents/Resources/codex"]
    guard let binary = paths.first(where: { manager.isExecutableFile(atPath: $0) }) else {
      throw Refusal("Codex CLI unavailable")
    }
    try manager.createDirectory(at: directory, withIntermediateDirectories: true,
                                attributes: [.posixPermissions: 0o700])
    let values = try directory.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
    guard values.isDirectory == true, values.isSymbolicLink != true else {
      throw Refusal("Invalid ChatGPT profile")
    }
    let process = Process()
    process.executableURL = URL(fileURLWithPath: binary)
    process.currentDirectoryURL = directory
    process.arguments = ["-c", "cli_auth_credentials_store=\"file\"", "-c",
                         "forced_login_method=\"chatgpt\""] + action.arguments
    var env = ProcessInfo.processInfo.environment.filter { ["HOME","USER","LANG","TMPDIR"].contains($0.key) }
    env["CODEX_HOME"] = directory.path
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    process.environment = env
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = FileHandle.nullDevice
    process.standardError = FileHandle.nullDevice
    return process
  }
}

/// Short-lived private-pipe client for the companion `auth-session` (`synth.auth-session.v1`)
/// operation. Always declares explicit `surface: "desktop"` over stdin/stdout JSON pipes,
/// never relying on TTY detection or terminal stderr prose.
enum AuthSessionPipe {
  static func prepareProcess(
    cli: URL,
    profileDirectory: URL = ChatGPTAccount.directory,
    createDirectory: Bool = true
  ) throws -> (Process, Pipe, Pipe) {
    if createDirectory {
      let manager = FileManager.default
      try manager.createDirectory(
        at: profileDirectory, withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700])
      let values = try profileDirectory.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
      guard values.isDirectory == true, values.isSymbolicLink != true else {
        throw Refusal("invalid_chatgpt_profile")
      }
    }
    let process = Process()
    process.executableURL = cli
    process.currentDirectoryURL = cli.deletingLastPathComponent()
    process.arguments = ["--offline", "side-angel", "auth-session", "--input", "-"]
    // Status reads the same sign-in the helper uses; a desktop sign-in still lands in the app profile
    // and sign-out never touches the owner's own Codex sign-in (both enforced by the auth service).
    process.environment = ClientEnvironment.child(of: ProcessInfo.processInfo.environment)
    let inputPipe = Pipe()
    let outputPipe = Pipe()
    process.standardInput = inputPipe
    process.standardOutput = outputPipe
    process.standardError = FileHandle.nullDevice
    return (process, inputPipe, outputPipe)
  }

  static func send(
    cli: URL,
    arguments: Object,
    timeoutSeconds: TimeInterval = 30,
    onEvent: (@Sendable (Object) -> Void)? = nil
  ) async throws -> Object {
    var packet = try JSONSerialization.data(withJSONObject: arguments)
    guard packet.count < 65_536 else { throw Refusal("request_too_large") }
    packet.append(10)
    let encodedPacket = packet
    let (process, inputPipe, outputPipe) = try prepareProcess(cli: cli)

    return try await withCheckedThrowingContinuation { continuation in
      DispatchQueue.global(qos: .userInitiated).async {
        let timer = DispatchWorkItem { [weak process] in
          if let process, process.isRunning { process.terminate() }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeoutSeconds, execute: timer)
        defer { timer.cancel() }
        do {
          try process.run()
          try inputPipe.fileHandleForWriting.write(contentsOf: encodedPacket)
          try inputPipe.fileHandleForWriting.close()
          let raw = outputPipe.fileHandleForReading.readDataToEndOfFile()
          process.waitUntilExit()
          var lastObject: Object?
          for line in raw.split(separator: 10) where !line.isEmpty {
            if let obj = try? JSONSerialization.jsonObject(with: Data(line)) as? Object {
              onEvent?(obj)
              lastObject = obj
            }
          }
          if let lastObject {
            if let err = lastObject["error"] as? String, !err.isEmpty {
              continuation.resume(throwing: Refusal(err))
            } else if let result = lastObject["result"] as? Object {
              continuation.resume(returning: result)
            } else {
              continuation.resume(returning: lastObject)
            }
          } else if process.terminationStatus != 0 {
            continuation.resume(throwing: Refusal("auth_session_failed"))
          } else {
            continuation.resume(throwing: Refusal("invalid_auth_response"))
          }
        } catch {
          continuation.resume(throwing: error)
        }
      }
    }
  }
}

/// One browser sign-in in a helper of its own. It lasts as long as the person takes, so it must not hold the
/// thread's pipe, which gives an answer 25 seconds. Its events arrive while it waits, and Cancel reaches it.
@MainActor
final class SignInHelper {
  private var process: Process?
  private var input: FileHandle?
  private var attempt: String?

  var isWaiting: Bool { process != nil }

  func begin(cli: URL, arguments: Object, onEvent: @escaping @MainActor (Object) -> Void) async throws -> Object {
    cancel()
    let (process, requests, replies) = try AuthSessionPipe.prepareProcess(cli: cli)
    try process.run()
    (self.process, input, attempt) = (process, requests.fileHandleForWriting, nil)
    defer {
      try? requests.fileHandleForWriting.close()
      if self.process === process { (self.process, input, attempt) = (nil, nil, nil) }
    }
    try write(arguments, to: requests.fileHandleForWriting)
    for try await line in replies.fileHandleForReading.bytes.lines {
      guard let event = try JSONSerialization.jsonObject(with: Data(line.utf8)) as? Object else { continue }
      if event["event_type"] as? String == "final" {
        // The answer to Cancel is not the end of the sign-in: its own comes next.
        if event["operation"] as? String == AuthSessionOperation.cancel.rawValue { continue }
        return event
      }
      if self.process === process, let id = event["attempt_id"] as? String { attempt = id }
      onEvent(event)
    }
    throw Refusal("auth_session_failed")
  }

  /// Ends the sign-in that waits, also one that has not named itself yet.
  func cancel() {
    guard let process, let input else { return }
    (self.process, self.input) = (nil, nil)
    guard let attempt, (try? write(AuthSessionCoordinator.makeRequestPayload(
      operation: .cancel, attemptId: attempt), to: input)) != nil else { return process.terminate() }
  }

  private func write(_ request: Object, to pipe: FileHandle) throws {
    var packet = try JSONSerialization.data(withJSONObject: request)
    packet.append(10)
    try pipe.write(contentsOf: packet)
  }
}

extension Runtime {
  func authSessionRequest(_ arguments: Object) async throws -> Object {
    try await request("auth-session", arguments)
  }
}
