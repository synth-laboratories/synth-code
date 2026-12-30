import CryptoKit
import Darwin
import Foundation

/// Persisted snapshot of one transcript row in a Synth Code desktop thread.
struct SavedTranscriptMessage: Codable, Equatable, Sendable {
  let role: String
  let text: String
  let detail: String?
  let model: String?
  let heading: String?
  let brief: String?
  let symbol: String?
  let tps: Double?
  let ttftMs: Int?
  let cacheHitPct: Double?
  let thinkingTokens: Int?
  let durationMs: Int?
  let outcome: String?
  let queued: Bool?
  let journalSequence: Int?

  init(
    role: String,
    text: String,
    detail: String? = nil,
    model: String? = nil,
    heading: String? = nil,
    brief: String? = nil,
    symbol: String? = nil,
    tps: Double? = nil,
    ttftMs: Int? = nil,
    cacheHitPct: Double? = nil,
    thinkingTokens: Int? = nil,
    durationMs: Int? = nil,
    outcome: String? = nil,
    queued: Bool? = nil,
    journalSequence: Int? = nil
  ) {
    self.role = role
    self.text = text
    self.detail = detail
    self.model = model
    self.heading = heading
    self.brief = brief
    self.symbol = symbol
    self.tps = tps
    self.ttftMs = ttftMs
    self.cacheHitPct = cacheHitPct
    self.thinkingTokens = thinkingTokens
    self.durationMs = durationMs
    self.outcome = outcome
    self.queued = queued
    self.journalSequence = journalSequence
  }
}

/// Persisted configuration change queued for a future runtime boundary.
struct SavedQueuedChange: Codable, Equatable, Sendable {
  let id: String
  let kind: String
  let label: String
  let when: String
  let detail: String
  let icon: String
  let cancellable: Bool

  init(
    id: String,
    kind: String,
    label: String,
    when: String,
    detail: String,
    icon: String,
    cancellable: Bool
  ) {
    self.id = id
    self.kind = kind
    self.label = label
    self.when = when
    self.detail = detail
    self.icon = icon
    self.cancellable = cancellable
  }
}

/// Persisted owner message waiting in the local send queue.
struct SavedQueuedMessage: Codable, Equatable, Sendable {
  let id: String
  let seq: Int
  let text: String

  init(id: String, seq: Int, text: String) {
    self.id = id
    self.seq = seq
    self.text = text
  }
}

/// Codex-style disk snapshot for one desktop thread under `~/.synth-code/sessions/`.
struct SavedSessionSnapshot: Codable, Equatable, Sendable {
  static let currentVersion = 1
  static let coreMessageLimit = 400
  static let managerMessageLimit = 80

  let version: Int
  let workspace: String
  let run: String
  let title: String
  let updatedAt: Double
  let cursor: Int?
  let model: String
  let coreProvider: String?
  let permission: String
  let coreMessages: [SavedTranscriptMessage]
  let managerMessages: [SavedTranscriptMessage]
  let queuedChanges: [SavedQueuedChange]
  let queuedMessages: [SavedQueuedMessage]

  init(
    version: Int = SavedSessionSnapshot.currentVersion,
    workspace: String,
    run: String,
    title: String,
    updatedAt: Double = Date().timeIntervalSince1970,
    cursor: Int? = nil,
    model: String,
    coreProvider: String? = nil,
    permission: String,
    coreMessages: [SavedTranscriptMessage],
    managerMessages: [SavedTranscriptMessage],
    queuedChanges: [SavedQueuedChange] = [],
    queuedMessages: [SavedQueuedMessage] = []
  ) {
    self.version = version
    self.workspace = workspace
    self.run = run
    self.title = title
    self.updatedAt = updatedAt
    self.cursor = cursor
    self.model = model
    self.coreProvider = coreProvider
    self.permission = permission
    self.coreMessages = Array(coreMessages.suffix(Self.coreMessageLimit))
    self.managerMessages = Array(managerMessages.suffix(Self.managerMessageLimit))
    self.queuedChanges = queuedChanges
    self.queuedMessages = queuedMessages
  }

  /// Enforce transcript retention caps and never persist YOLO or Auto-allow permissions.
  func normalized() -> SavedSessionSnapshot {
    let loweredPerm = permission.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    let cleanPermission = (loweredPerm == "yolo" || loweredPerm == "auto_allow") ? "" : permission
    if coreMessages.count <= Self.coreMessageLimit && managerMessages.count <= Self.managerMessageLimit && cleanPermission == permission {
      return self
    }
    return SavedSessionSnapshot(
      version: version,
      workspace: workspace,
      run: run,
      title: title,
      updatedAt: updatedAt,
      cursor: cursor,
      model: model,
      coreProvider: coreProvider,
      permission: cleanPermission,
      coreMessages: coreMessages,
      managerMessages: managerMessages,
      queuedChanges: queuedChanges,
      queuedMessages: queuedMessages
    )
  }
}

/// Per-thread inspector and drawer state. Runtime preferences have a different writer.
struct ThreadUIState: Codable, Equatable, Sendable {
  var drawer: String?
  var inspectorOpen: Bool?
  var inspectorTab: Int?

  init(drawer: String? = nil, inspectorOpen: Bool? = nil, inspectorTab: Int? = nil) {
    self.drawer = drawer
    self.inspectorOpen = inspectorOpen
    self.inspectorTab = inspectorTab
  }
}

/// Disk-backed transcript and session save-state store with debounced, atomic `0600` writes.
@MainActor
final class SessionSaveStore {
  static let shared = SessionSaveStore()
  static let defaultDebounceInterval: TimeInterval = 1.5
  /// Inspection builds never fall back to a login home or a client selected by the launching shell.
  static func inspectionDirectory(resources: URL?) -> URL? {
    NotebookRuntimeConfig.inspectionOwner(resources: resources)?.appendingPathComponent("sessions", isDirectory: true)
  }

  static var defaultBaseDirectory: URL? {
    #if SYNTH_DEVELOPMENT_CONTROL
    return inspectionDirectory(resources: Bundle.main.resourceURL?.appendingPathComponent("Notebook", isDirectory: true))
    #else
    let env = ProcessInfo.processInfo.environment
    if let named = env["SYNTH_CODE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), !named.isEmpty {
      return URL(fileURLWithPath: (named as NSString).expandingTildeInPath, isDirectory: true)
        .appendingPathComponent("sessions", isDirectory: true)
    }
    if let home = env["HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines), home.hasPrefix("/") {
      return URL(fileURLWithPath: home, isDirectory: true)
        .appendingPathComponent(".synth-code/sessions", isDirectory: true)
    }
    return FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".synth-code/sessions", isDirectory: true)
    #endif
  }

  let baseDirectory: URL?

  private struct PendingEntry: Sendable {
    let seq: UInt64
    let snapshot: SavedSessionSnapshot
  }

  private let debounceInterval: TimeInterval
  private let queue = DispatchQueue(label: "ai.usesynth.synth-code.session-save", qos: .utility)
  private var pending = [String: PendingEntry]()
  private var inFlight = [String: PendingEntry]()
  private var timers = [String: Task<Void, Never>]()
  private var sequence: UInt64 = 0

  init(baseDirectory: URL? = nil) {
    self.baseDirectory = (baseDirectory ?? Self.defaultBaseDirectory)?.standardizedFileURL
    self.debounceInterval = Self.defaultDebounceInterval
  }

  static func prefsKey(workspace: String, run: String) -> String {
    let digest = SHA256.hash(data: Data((workspace + "\n" + run).utf8))
    return digest.prefix(16).map { String(format: "%02x", $0) }.joined()
  }

  /// Deterministic, traversal-free filename derived from SHA-256 of `(workspace + "\n" + run)`.
  static func fileKey(workspace: String, run: String) -> String {
    "session-\(prefsKey(workspace: workspace, run: run)).json"
  }

  static func fileKey(for destination: Destination) -> String {
    fileKey(workspace: destination.workspace, run: destination.run)
  }

  func load(destination: Destination) -> SavedSessionSnapshot? {
    guard let baseDirectory, Self.isPersistenceAllowed else { return nil }
    let key = Self.fileKey(for: destination)
    if let snapshot = pending[key]?.snapshot ?? inFlight[key]?.snapshot,
      snapshot.workspace == destination.workspace,
      snapshot.run == destination.run
    {
      return snapshot.normalized()
    }
    let url = baseDirectory.appendingPathComponent(key, isDirectory: false)
    guard let decoded = SessionSaveIO.readSnapshot(at: url),
      decoded.workspace == destination.workspace,
      decoded.run == destination.run
    else { return nil }
    return decoded.normalized()
  }

  func loadRecentDestinations(limit: Int = 32) -> [(destination: Destination, title: String, updatedAt: Date)] {
    guard let baseDirectory, Self.isPersistenceAllowed, limit > 0 else { return [] }
    var byKey = [String: SavedSessionSnapshot]()
    for (key, snapshot) in SessionSaveIO.readAllSnapshots(in: baseDirectory) {
      byKey[key] = snapshot
    }
    for (key, entry) in inFlight {
      if let existing = byKey[key], existing.updatedAt > entry.snapshot.updatedAt { continue }
      byKey[key] = entry.snapshot
    }
    for (key, entry) in pending {
      if let existing = byKey[key], existing.updatedAt > entry.snapshot.updatedAt { continue }
      byKey[key] = entry.snapshot
    }

    var known = [String: Destination]()
    for dest in Setup.pinned + Setup.saved {
      let key = Self.fileKey(for: dest)
      if known[key] == nil { known[key] = dest }
    }

    var resolvedFallback = false
    var fallbackClient: (path: String, digest: String)?
    func fallback() -> (path: String, digest: String)? {
      if !resolvedFallback {
        resolvedFallback = true
        if let url = try? Setup.usageClient(), let digest = try? Destination.executableDigest(url.path) {
          fallbackClient = (url.path, digest)
        }
      }
      return fallbackClient
    }

    let ordered = byKey.values.sorted { lhs, rhs in
      if lhs.updatedAt != rhs.updatedAt { return lhs.updatedAt > rhs.updatedAt }
      return lhs.run < rhs.run
    }

    var results = [(destination: Destination, title: String, updatedAt: Date)]()
    results.reserveCapacity(min(limit, ordered.count))
    for snapshot in ordered {
      guard results.count < limit else { break }
      guard !snapshot.workspace.isEmpty, !snapshot.run.isEmpty, snapshot.updatedAt.isFinite else { continue }
      let key = Self.fileKey(workspace: snapshot.workspace, run: snapshot.run)
      let destination: Destination
      if let existing = known[key] {
        destination = existing
      } else if let client = fallback() {
        destination = Destination(
          workspace: snapshot.workspace,
          state: nil,
          run: snapshot.run,
          executable: client.path,
          digest: client.digest,
          port: nil
        )
      } else {
        continue
      }
      let trimmedTitle = snapshot.title.trimmingCharacters(in: .whitespacesAndNewlines)
      let label = trimmedTitle.isEmpty
        ? (URL(fileURLWithPath: snapshot.workspace).lastPathComponent.isEmpty
          ? snapshot.run
          : URL(fileURLWithPath: snapshot.workspace).lastPathComponent)
        : trimmedTitle
      results.append((
        destination: destination,
        title: label,
        updatedAt: Date(timeIntervalSince1970: snapshot.updatedAt)
      ))
    }
    return results
  }

  static var isPersistenceAllowed: Bool {
    !UserDefaults.standard.bool(forKey: "noHistory")
  }

  func scheduleSave(_ snapshot: SavedSessionSnapshot) {
    guard baseDirectory != nil, Self.isPersistenceAllowed else { return }
    let clean = snapshot.normalized()
    let key = Self.fileKey(workspace: clean.workspace, run: clean.run)
    sequence &+= 1
    pending[key] = PendingEntry(seq: sequence, snapshot: clean)
    timers.removeValue(forKey: key)?.cancel()
    let interval = debounceInterval
    timers[key] = Task { [weak self] in
      try? await Task.sleep(for: .seconds(interval))
      guard !Task.isCancelled else { return }
      self?.flushAsync(key: key)
    }
  }

  func flushAll() {
    for task in timers.values { task.cancel() }
    timers.removeAll()
    let batch = pending.sorted { $0.key < $1.key }
    pending.removeAll()
    guard let baseDirectory, Self.isPersistenceAllowed else {
      inFlight.removeAll()
      return
    }
    let dir = baseDirectory
    queue.sync {
      for (key, entry) in batch {
        let url = dir.appendingPathComponent(key, isDirectory: false)
        SessionSaveIO.write(entry.snapshot, to: url, in: dir)
      }
    }
    inFlight.removeAll()
  }

  func delete(destination: Destination) {
    guard let baseDirectory else { return }
    let key = Self.fileKey(for: destination)
    timers.removeValue(forKey: key)?.cancel()
    pending.removeValue(forKey: key)
    inFlight.removeValue(forKey: key)
    let url = baseDirectory.appendingPathComponent(key, isDirectory: false)
    queue.sync {
      _ = Darwin.unlink(url.path)
    }
  }

  func saveImmediately(_ snapshot: SavedSessionSnapshot) {
    guard let baseDirectory, Self.isPersistenceAllowed else { return }
    let clean = snapshot.normalized()
    let key = Self.fileKey(workspace: clean.workspace, run: clean.run)
    sequence &+= 1
    timers.removeValue(forKey: key)?.cancel()
    pending.removeValue(forKey: key)
    inFlight.removeValue(forKey: key)
    let url = baseDirectory.appendingPathComponent(key, isDirectory: false)
    let dir = baseDirectory
    queue.sync {
      SessionSaveIO.write(clean, to: url, in: dir)
    }
  }

  func loadUIState(for destination: Destination) -> ThreadUIState? {
    guard let dir = baseDirectory, Self.isPersistenceAllowed else { return nil }
    let place = destination.place
    let legacy = destination.state == nil ? Self.prefsKey(workspace: destination.workspace, run: destination.run) : nil
    return queue.sync {
      SessionSaveIO.readThreadUIState(place: place, legacy: legacy, destination: destination, in: dir)
    }
  }

  func saveUIState(_ ui: ThreadUIState, for destination: Destination) {
    guard let dir = baseDirectory, Self.isPersistenceAllowed else { return }
    let place = destination.place
    queue.async { SessionSaveIO.writeThreadUIState(ui, place: place, in: dir) }
  }

  private func flushAsync(key: String) {
    timers.removeValue(forKey: key)
    guard let baseDirectory, Self.isPersistenceAllowed else {
      pending.removeValue(forKey: key)
      return
    }
    guard let entry = pending.removeValue(forKey: key) else { return }
    inFlight[key] = entry
    let url = baseDirectory.appendingPathComponent(key, isDirectory: false)
    let dir = baseDirectory
    let seq = entry.seq
    let snapshot = entry.snapshot
    queue.async { [weak self] in
      SessionSaveIO.write(snapshot, to: url, in: dir)
      Task { @MainActor [weak self] in
        guard let self, self.inFlight[key]?.seq == seq else { return }
        self.inFlight.removeValue(forKey: key)
      }
    }
  }
}

private enum SessionSaveIO {
  static let maxSnapshotBytes = 4 * 1024 * 1024
  static let prefsFilename = "thread-prefs.json"

  static func write(_ snapshot: SavedSessionSnapshot, to targetURL: URL, in directoryURL: URL) {
    do {
      try ensureDirectory(directoryURL)
      let encoder = JSONEncoder()
      encoder.outputFormatting = [.sortedKeys]
      let payload = try encoder.encode(snapshot.normalized())
      guard payload.count <= maxSnapshotBytes else {
        throw CocoaError(.fileWriteOutOfSpace)
      }
      try atomicWrite(payload, to: targetURL, in: directoryURL)
    } catch {
      NSLog("Synth Code session save failed for %@: %@", targetURL.lastPathComponent, String(describing: error))
    }
  }

  private struct SavedUI: Codable {
    let version: Int
    let place: String
    let ui: ThreadUIState
  }

  /// This suffix keeps native layout records outside the runtime's session JSON inventory.
  private static func location(_ place: String, _ directory: URL) -> URL {
    directory.appendingPathComponent("desktop-ui-\(place).state", isDirectory: false)
  }

  static func readThreadUIState(place: String, legacy: String?, destination: Destination,
                                in directoryURL: URL) -> ThreadUIState? {
    var info = Darwin.stat()
    guard Darwin.lstat(directoryURL.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR,
          info.st_uid == Darwin.getuid() else { return nil }
    let own = location(place, directoryURL)
    if Darwin.lstat(own.path, &info) == 0 {
      guard let data = readRegularFile(at: own, maxBytes: 4096),
            let saved = try? JSONDecoder().decode(SavedUI.self, from: data),
            saved.version == 1, saved.place == place else { return nil }
      return saved.ui
    }
    // The old key did not identify an explicit state directory. Never share it across two journals.
    guard errno == ENOENT, let legacy,
          let data = readRegularFile(at: directoryURL.appendingPathComponent(prefsFilename), maxBytes: 1024 * 1024),
          let doc = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let threads = doc["threads"] as? [String: Any], let entry = threads[legacy] as? [String: Any],
          entry["workspace"] as? String == destination.workspace, entry["run"] as? String == destination.run,
          let ui = entry["ui"] as? [String: Any] else { return nil }
    let drawer = ui["drawer"] as? String
    let inspectorOpen = ui["inspectorOpen"] as? Bool
    let inspectorTab = ui["inspectorTab"] as? Int
    guard drawer != nil || inspectorOpen != nil || inspectorTab != nil else { return nil }
    return ThreadUIState(drawer: drawer, inspectorOpen: inspectorOpen, inspectorTab: inspectorTab)
  }

  static func writeThreadUIState(_ ui: ThreadUIState, place: String, in directoryURL: URL) {
    do {
      try ensureDirectory(directoryURL)
      let data = try JSONEncoder().encode(SavedUI(version: 1, place: place, ui: ui))
      guard data.count <= 4096 else { throw CocoaError(.fileWriteOutOfSpace) }
      try atomicWrite(data, to: location(place, directoryURL), in: directoryURL)
    } catch {
      NSLog("Synth Code thread UI state save failed: %@", String(describing: error))
    }
  }

  static func readSnapshot(at url: URL) -> SavedSessionSnapshot? {
    guard let data = readRegularFile(at: url, maxBytes: maxSnapshotBytes) else { return nil }
    return try? JSONDecoder().decode(SavedSessionSnapshot.self, from: data).normalized()
  }

  static func readAllSnapshots(in directoryURL: URL) -> [(String, SavedSessionSnapshot)] {
    var st = stat()
    guard Darwin.lstat(directoryURL.path, &st) == 0,
      (st.st_mode & S_IFMT) == S_IFDIR,
      st.st_uid == Darwin.getuid(),
      let names = try? FileManager.default.contentsOfDirectory(atPath: directoryURL.path)
    else { return [] }

    var entries = [(String, SavedSessionSnapshot)]()
    for name in names where name.hasSuffix(".json") && !name.hasPrefix(".") && name != prefsFilename {
      let url = directoryURL.appendingPathComponent(name, isDirectory: false)
      guard let snapshot = readSnapshot(at: url) else { continue }
      entries.append((name, snapshot))
    }
    return entries
  }

  private static func ensureDirectory(_ url: URL) throws {
    let fm = FileManager.default
    var missing = [URL]()
    var current = url.standardizedFileURL
    while !fm.fileExists(atPath: current.path) {
      missing.append(current)
      let parent = current.deletingLastPathComponent()
      if parent.path == current.path { break }
      current = parent
    }
    let attrs: [FileAttributeKey: Any] = [.posixPermissions: 0o700]
    for folder in missing.reversed() {
      do {
        try fm.createDirectory(at: folder, withIntermediateDirectories: false, attributes: attrs)
      } catch let error as CocoaError where error.code == .fileWriteFileExists {
        continue
      }
    }
    var st = stat()
    guard Darwin.lstat(url.path, &st) == 0 else {
      throw POSIXError(.ENOENT)
    }
    guard (st.st_mode & S_IFMT) == S_IFDIR, st.st_uid == Darwin.getuid() else {
      throw POSIXError(.EACCES)
    }
    if (st.st_mode & 0o777) != 0o700 {
      _ = Darwin.chmod(url.path, 0o700)
    }
  }

  private static func atomicWrite(_ data: Data, to targetURL: URL, in directoryURL: URL) throws {
    let tempName = ".pending-\(targetURL.lastPathComponent)-\(UUID().uuidString.lowercased()).tmp"
    let tempURL = directoryURL.appendingPathComponent(tempName, isDirectory: false)
    let fd = Darwin.open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
    guard fd >= 0 else {
      throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    var committed = false
    defer {
      _ = Darwin.close(fd)
      if !committed {
        _ = Darwin.unlink(tempURL.path)
      }
    }
    if Darwin.fchmod(fd, 0o600) != 0 {
      throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    try data.withUnsafeBytes { rawBuffer in
      guard let base = rawBuffer.baseAddress else { return }
      var written = 0
      while written < rawBuffer.count {
        let count = Darwin.write(fd, base.advanced(by: written), rawBuffer.count - written)
        if count < 0 {
          if errno == EINTR { continue }
          throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
        }
        written += count
      }
    }
    if Darwin.fsync(fd) != 0 {
      throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    if Darwin.rename(tempURL.path, targetURL.path) != 0 {
      throw POSIXError(POSIXErrorCode(rawValue: errno) ?? .EIO)
    }
    committed = true
  }

  private static func readRegularFile(at url: URL, maxBytes: Int) -> Data? {
    let fd = Darwin.open(url.path, O_RDONLY | O_NONBLOCK | O_NOFOLLOW)
    guard fd >= 0 else { return nil }
    defer { _ = Darwin.close(fd) }
    var st = stat()
    guard Darwin.fstat(fd, &st) == 0,
      (st.st_mode & S_IFMT) == S_IFREG,
      st.st_uid == Darwin.getuid(),
      st.st_size >= 0,
      st.st_size <= off_t(maxBytes)
    else { return nil }
    let file = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
    guard let data = try? file.read(upToCount: maxBytes + 1), data.count <= maxBytes else {
      return nil
    }
    return data
  }
}
