// SUB-867 / SUB-1145. Persistent owner-only JSON-lines worker bridge.
// The private app reads its own bundled scripts. Only source checks use the checkout.
import AppKit
import Darwin

// What the notebook page may ask of an agent's tool. The page shows words that agents wrote, so the app reads
// every such request before the worker does. A page can run a tool, use it, stop it and go back to an earlier
// version. Writing or changing one is not here: that is the agent's proposal, which a person accepts elsewhere.
enum NotebookWidgetRequest: String, CaseIterable {
  case list, get, versions, refresh, restore, run, stop, call, press, send

  static let domain = "widgets/"
  private static let textBytesMax = 1_024

  private var fields: Set<String> {
    switch self {
    case .list: return []
    case .get, .versions, .stop: return ["widget_id"]
    case .refresh: return ["widget_id", "expected_revision"]
    case .restore: return ["widget_id", "restore_from", "project_revision"]
    case .run: return ["widget_id", "code_revision"]
    case .call: return ["widget_id", "panel", "call"]
    case .press: return ["widget_id", "keys"]
    case .send: return ["widget_id", "panel"]
    }
  }

  // What a person does to the rows of a panel. Drafting a message is the script's part.
  private static let callArguments: [String: Set<String>] = [
    "filter": ["label", "min", "max"], "sort": ["by", "descending"], "select": ["row"],
    "clear_filter": [], "clear_selection": [], "drop_draft": [],
  ]

  private static func isText(_ value: Any?) -> Bool {
    guard let text = value as? String else { return false }
    return !text.isEmpty && text.utf8.count <= textBytesMax && !text.contains("\0")
  }

  private static func isCall(_ value: Any?) -> Bool {
    guard let call = value as? [String: Any],
      Set(call.keys) == ["schema", "call_id", "data_revision", "method", "args"],
      isText(call["schema"]), isText(call["call_id"]), isText(call["data_revision"]),
      let method = call["method"] as? String, let names = callArguments[method],
      let arguments = call["args"] as? [String: Any], names.isSuperset(of: arguments.keys)
    else { return false }
    return arguments.values.allSatisfy { $0 is NSNumber || isText($0) }
  }

  /// False for a request about an agent's tool that the page has no use for, or whose fields are not these.
  static func admits(action: String, requestJSON: Data) -> Bool {
    guard action.hasPrefix(domain) else { return true }
    guard let method = Self(rawValue: String(action.dropFirst(domain.count))),
      let request = try? JSONSerialization.jsonObject(with: requestJSON) as? [String: Any],
      let params = request["params"] as? [String: Any], Set(params.keys) == method.fields
    else { return false }
    return params.allSatisfy { $0.key == "call" ? isCall($0.value) : isText($0.value) }
  }
}

final class NotebookPersistentWorker: @unchecked Sendable {
  enum WorkerError: Error {
    case scriptUnavailable
    case refused(code: String, detail: String?)
    case timedOut
    case oversizedResponse
    case protocolMismatch
    case terminatedUnexpectedly
  }

  private enum WriteOutcome { case ok, brokenPipeBeforeWrite, brokenPipeAfterWrite, timedOut }
  private enum ReadOutcome { case line(Data), eof, timedOut, oversized }

  static let readOnlyOutlineActions: Set<String> = [
    "search", "complete", "links", "backlinks", "today", "page",
  ]

  static let readOnlyStudioActions: Set<String> = [
    "project/overview", "project/decisions", "project/activity", "project/draft", "project/revision",
    "tools/status", "agent/page_files", "agent/accepted_items",
    "threads/list", "threads/get", "threads/inbox", "threads/branch", "threads/paused_groups",
    "threads/plan_get", "threads/git_status", "threads/git_diff",
    "navigation/palette", "navigation/preview", "navigation/search", "navigation/pending_open",
    "files/check", "files/compare", "files/read", "files/asset",
    "paper/inspect", "paper/builds", "paper/read", "paper/search", "paper/citations", "paper/pdf",
    "paper/trace_evidence", "paper/engines",
    "theory/declarations", "theory/list", "theory/get", "theory/local_modules",
    "theory/workspace", "theory/dependencies", "theory/obligations", "theory/nav", "theory/cascade_preview", "theory/freshness",
    "widgets/list", "widgets/versions",
    "writeup/status", "writeup/preview", "writeup/open", "writeup/check",
    "evidence/list", "evidence/history", "evidence/inspect", "evidence/compare", "evidence/status",
    "evidence/inspect_package", "evidence/verify_portable",
    "experiment/compare", "experiment/comparison_status", "experiment/cell_history", "experiment/cell_status",
    "experiment/compare_runs", "experiment/reactive_plan", "experiment/reactive_run_preview",
    "review/list", "review/get", "review/compare", "review/three_way",
    "outline/block_discussions",
    "attention/summary",
    "research/actions", "research/prepare_action", "research/history",
    "graph/unlinked", "graph/summary",
    "bridges/index_query_preview", "bridges/index_citations",
    "bridges/swarms_brief_preview", "bridges/swarms_list",
    "access/grant/list", "access/scratch/list", "access/scratch/read", "access/scratch/history",
    "access/task/status", "access/review/list", "access/review/count", "access/review/counts",
    "roam/preview", "roam/import_preview", "roam/history_list", "roam/history_diff", "roam/history_restore_preview",
    "handoff/inspect", "handoff/trace", "handoff/preview_artifact",
  ]

  private struct RequestActionProbe: Decodable {
    let action: String?
  }

  // One place for every studio request, so no caller can go round it.
  private static func refusal(kind: String, requestJSON: Data) -> String? {
    guard kind == "studio" else { return nil }
    guard let action = (try? JSONDecoder().decode(RequestActionProbe.self, from: requestJSON))?.action else {
      return "invalid_action"
    }
    return NotebookWidgetRequest.admits(action: action, requestJSON: requestJSON) ? nil : "widget_request_refused"
  }

  static func isRetryableRequest(kind: String, requestJSON: Data) -> Bool {
    guard let probe = try? JSONDecoder().decode(RequestActionProbe.self, from: requestJSON),
      let action = probe.action
    else {
      return false
    }
    switch kind {
    case "outline":
      return readOnlyOutlineActions.contains(action)
    case "studio":
      return readOnlyStudioActions.contains(action)
    default:
      return false
    }
  }

  private struct EnvelopeHeader: Decodable {
    let id: String?
    let ok: Bool
    let error: String?
    let detail: String?
  }

  private let lock = NSLock()
  let python: URL
  let script: URL
  let owner: URL
  let workingDirectory: URL
  let environment: [String: String]

  private var process: Process?
  private var inputPipe: Pipe?
  private var outputPipe: Pipe?
  private var inputClosed = false
  private var readBuffer = Data()
  private var sequence: UInt64 = 0
  /// The process, for the one who ends it while an answer is waited for. It has a lock of its own.
  private let quitLock = NSLock()
  private var running: Process?
  private var ending = false

  init(
    python: URL,
    script: URL,
    owner: URL,
    workingDirectory: URL,
    environment: [String: String]
  ) {
    self.python = python
    self.script = script
    self.owner = owner
    self.workingDirectory = workingDirectory
    self.environment = environment
  }

  deinit {
    shutdown(graceTimeout: 0.5)
  }

  var processIdentifier: Int32? {
    lock.lock()
    defer { lock.unlock() }
    guard let child = process, child.isRunning else { return nil }
    return child.processIdentifier
  }

  /// A request that runs gets GRACETIMEOUT to finish. Then its process ends, and it fails with it.
  func shutdown(graceTimeout: TimeInterval = 2.0) {
    if !lock.lock(before: Date(timeIntervalSinceNow: graceTimeout)) {
      quitLock.withLock { ending = true }
      repeat {
        quitLock.withLock { if let running, running.isRunning { running.terminate() } }
      } while !lock.lock(before: Date(timeIntervalSinceNow: 0.05))
      quitLock.withLock { ending = false }
    }
    defer { lock.unlock() }
    shutdownLocked(graceTimeout: graceTimeout)
  }

  func send(
    kind: String,
    project: String,
    requestJSON: Data,
    timeout: TimeInterval,
    maxReplyBytes: Int,
    retryable: Bool? = nil
  ) throws -> Data {
    if let code = Self.refusal(kind: kind, requestJSON: requestJSON) {
      throw WorkerError.refused(code: code, detail: nil)
    }
    let allowPostWriteEOFRetry =
      retryable ?? Self.isRetryableRequest(kind: kind, requestJSON: requestJSON)
    lock.lock()
    defer { lock.unlock() }
    sequence &+= 1
    let requestID = "req-\(sequence)"
    let frame = try Self.encodeFrame(
      id: requestID, kind: kind, project: project, requestJSON: requestJSON)
    let deadline = DispatchTime.now().uptimeNanoseconds
      + UInt64(max(0.05, timeout) * 1_000_000_000)

    for attempt in 0..<2 {
      try ensureRunningLocked()
      guard let inPipe = inputPipe, let outPipe = outputPipe else {
        throw WorkerError.terminatedUnexpectedly
      }
      let writeFD = inPipe.fileHandleForWriting.fileDescriptor
      switch Self.writeAll(frame, to: writeFD, deadline: deadline) {
      case .ok:
        break
      case .brokenPipeBeforeWrite:
        terminateLocked()
        if attempt == 0 { continue }
        throw WorkerError.terminatedUnexpectedly
      case .brokenPipeAfterWrite:
        terminateLocked()
        if attempt == 0 && allowPostWriteEOFRetry { continue }
        throw WorkerError.terminatedUnexpectedly
      case .timedOut:
        terminateLocked()
        throw WorkerError.timedOut
      }

      let readFD = outPipe.fileHandleForReading.fileDescriptor
      let lineData: Data
      switch readLineLocked(from: readFD, deadline: deadline, maxBytes: maxReplyBytes) {
      case .line(let data):
        lineData = data
      case .eof:
        terminateLocked()
        if attempt == 0 && allowPostWriteEOFRetry { continue }
        throw WorkerError.terminatedUnexpectedly
      case .timedOut:
        terminateLocked()
        throw WorkerError.timedOut
      case .oversized:
        terminateLocked()
        throw WorkerError.oversizedResponse
      }

      guard let header = try? JSONDecoder().decode(EnvelopeHeader.self, from: lineData) else {
        terminateLocked()
        throw WorkerError.protocolMismatch
      }
      if !header.ok && header.id == nil {
        terminateLocked()
        throw WorkerError.refused(
          code: header.error ?? "worker_startup_refused",
          detail: header.detail)
      }
      guard header.id == requestID else {
        terminateLocked()
        throw WorkerError.protocolMismatch
      }
      if !header.ok {
        throw WorkerError.refused(
          code: header.error ?? "local_action_unconfirmed",
          detail: header.detail)
      }
      return lineData
    }
    throw WorkerError.terminatedUnexpectedly
  }

  private static func encodeFrame(
    id: String,
    kind: String,
    project: String,
    requestJSON: Data
  ) throws -> Data {
    let encoder = JSONEncoder()
    let idData = try encoder.encode(id)
    let kindData = try encoder.encode(kind)
    let projectData = try encoder.encode(project)
    var frame = Data(capacity: requestJSON.count + 128)
    frame.append(contentsOf: "{\"id\":".utf8)
    frame.append(idData)
    frame.append(contentsOf: ",\"kind\":".utf8)
    frame.append(kindData)
    frame.append(contentsOf: ",\"project\":".utf8)
    frame.append(projectData)
    frame.append(contentsOf: ",\"request\":".utf8)
    frame.append(requestJSON)
    frame.append(contentsOf: "}\n".utf8)
    return frame
  }

  private func isAliveLocked() -> Bool {
    guard let child = process, child.isRunning, !inputClosed, let outPipe = outputPipe else {
      return false
    }
    var pfd = pollfd(
      fd: outPipe.fileHandleForReading.fileDescriptor,
      events: Int16(POLLIN),
      revents: 0)
    let ready = poll(&pfd, 1, 0)
    if ready > 0 && (pfd.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 {
      return false
    }
    return true
  }

  private func ensureRunningLocked() throws {
    if quitLock.withLock({ ending }) { throw WorkerError.terminatedUnexpectedly }
    if isAliveLocked() { return }
    terminateLocked()
    try spawnLocked()
  }

  private func spawnLocked() throws {
    guard FileManager.default.isExecutableFile(atPath: python.path),
      FileManager.default.isReadableFile(atPath: script.path)
    else {
      throw WorkerError.scriptUnavailable
    }
    let child = Process()
    child.executableURL = python
    child.arguments = ["-I", "-S", "-B", script.path, owner.path]
    child.currentDirectoryURL = workingDirectory
    child.environment = environment
    let inPipe = Pipe()
    let outPipe = Pipe()
    child.standardInput = inPipe
    child.standardOutput = outPipe
    child.standardError = FileHandle.nullDevice
    do {
      try child.run()
    } catch {
      throw WorkerError.scriptUnavailable
    }
    let writeFD = inPipe.fileHandleForWriting.fileDescriptor
    let readFD = outPipe.fileHandleForReading.fileDescriptor
    _ = fcntl(writeFD, F_SETNOSIGPIPE, 1)
    let writeFlags = fcntl(writeFD, F_GETFL)
    if writeFlags >= 0 { _ = fcntl(writeFD, F_SETFL, writeFlags | O_NONBLOCK) }
    let readFlags = fcntl(readFD, F_GETFL)
    if readFlags >= 0 { _ = fcntl(readFD, F_SETFL, readFlags | O_NONBLOCK) }
    process = child
    quitLock.withLock { running = child }
    inputPipe = inPipe
    outputPipe = outPipe
    inputClosed = false
    readBuffer.removeAll(keepingCapacity: true)
  }

  private func shutdownLocked(graceTimeout: TimeInterval) {
    defer {
      process = nil
      inputPipe = nil
      outputPipe = nil
      inputClosed = false
      readBuffer.removeAll(keepingCapacity: false)
    }
    if !inputClosed, let inPipe = inputPipe {
      inputClosed = true
      try? inPipe.fileHandleForWriting.close()
    }
    guard let child = process else {
      if let outPipe = outputPipe { try? outPipe.fileHandleForReading.close() }
      return
    }
    let deadline = DispatchTime.now().uptimeNanoseconds
      + UInt64(max(0.05, graceTimeout) * 1_000_000_000)
    while child.isRunning && DispatchTime.now().uptimeNanoseconds < deadline {
      usleep(5_000)
    }
    if child.isRunning {
      child.terminate()
      let killDeadline = DispatchTime.now().uptimeNanoseconds + 500_000_000
      while child.isRunning && DispatchTime.now().uptimeNanoseconds < killDeadline {
        usleep(5_000)
      }
      if child.isRunning {
        _ = Darwin.kill(child.processIdentifier, SIGKILL)
      }
    }
    child.waitUntilExit()
    if let outPipe = outputPipe { try? outPipe.fileHandleForReading.close() }
  }

  private func terminateLocked() {
    defer {
      process = nil
      inputPipe = nil
      outputPipe = nil
      inputClosed = false
      readBuffer.removeAll(keepingCapacity: false)
    }
    if !inputClosed, let inPipe = inputPipe {
      inputClosed = true
      try? inPipe.fileHandleForWriting.close()
    }
    if let outPipe = outputPipe {
      try? outPipe.fileHandleForReading.close()
    }
    guard let child = process else { return }
    if child.isRunning {
      child.terminate()
      let killDeadline = DispatchTime.now().uptimeNanoseconds + 200_000_000
      while child.isRunning && DispatchTime.now().uptimeNanoseconds < killDeadline {
        usleep(5_000)
      }
      if child.isRunning {
        _ = Darwin.kill(child.processIdentifier, SIGKILL)
      }
    }
    child.waitUntilExit()
  }

  private static func remainingMilliseconds(until deadline: UInt64) -> Int32 {
    let now = DispatchTime.now().uptimeNanoseconds
    if now >= deadline { return 0 }
    let ms = (deadline - now + 999_999) / 1_000_000
    return Int32(min(UInt64(Int32.max), ms))
  }

  private static func writeAll(_ data: Data, to fd: Int32, deadline: UInt64) -> WriteOutcome {
    var offset = 0
    let total = data.count
    return data.withUnsafeBytes { rawBuffer -> WriteOutcome in
      guard let base = rawBuffer.baseAddress else { return .ok }
      while offset < total {
        let remaining = remainingMilliseconds(until: deadline)
        if remaining <= 0 { return .timedOut }
        var pfd = pollfd(fd: fd, events: Int16(POLLOUT), revents: 0)
        let ready = poll(&pfd, 1, remaining)
        if ready < 0 {
          if errno == EINTR { continue }
          return offset == 0 ? .brokenPipeBeforeWrite : .brokenPipeAfterWrite
        }
        if ready == 0 { return .timedOut }
        if (pfd.revents & Int16(POLLERR | POLLHUP | POLLNVAL)) != 0 {
          return offset == 0 ? .brokenPipeBeforeWrite : .brokenPipeAfterWrite
        }
        let written = Darwin.write(fd, base.advanced(by: offset), total - offset)
        if written > 0 {
          offset += written
        } else if written < 0 {
          if errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK { continue }
          return offset == 0 ? .brokenPipeBeforeWrite : .brokenPipeAfterWrite
        } else {
          return offset == 0 ? .brokenPipeBeforeWrite : .brokenPipeAfterWrite
        }
      }
      return .ok
    }
  }

  private func readLineLocked(from fd: Int32, deadline: UInt64, maxBytes: Int) -> ReadOutcome {
    var chunk = [UInt8](repeating: 0, count: 65_536)
    while true {
      if let newline = readBuffer.firstIndex(of: 0x0A) {
        let line = Data(readBuffer[..<newline])
        let next = readBuffer.index(after: newline)
        if next < readBuffer.endIndex {
          readBuffer = Data(readBuffer[next...])
        } else {
          readBuffer.removeAll(keepingCapacity: true)
        }
        return .line(line)
      }
      if readBuffer.count > maxBytes { return .oversized }
      let remaining = Self.remainingMilliseconds(until: deadline)
      if remaining <= 0 { return .timedOut }
      var pfd = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
      let ready = poll(&pfd, 1, remaining)
      if ready < 0 {
        if errno == EINTR { continue }
        return .eof
      }
      if ready == 0 { return .timedOut }
      let count = Darwin.read(fd, &chunk, chunk.count)
      if count > 0 {
        if readBuffer.count + count > maxBytes + 1 { return .oversized }
        readBuffer.append(contentsOf: chunk[0..<count])
      } else if count == 0 {
        return .eof
      } else {
        if errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK {
          if (pfd.revents & Int16(POLLHUP | POLLERR | POLLNVAL)) != 0 { return .eof }
          continue
        }
        return .eof
      }
    }
  }
}

final class NotebookWorkerRegistry: @unchecked Sendable {
  static let shared = NotebookWorkerRegistry()

  private struct WorkerKey: Hashable {
    let python: String
    let script: String
    let owner: String
  }

  private let lock = NSLock()
  private var workers: [WorkerKey: NotebookPersistentWorker] = [:]
  private var serviceDefaults: [String: WorkerKey] = [:]
  private var ephemeralOwner: URL?
  private var registeredExit = false

  private init() {}

  private func registerExitLocked() {
    guard !registeredExit else { return }
    registeredExit = true
    atexit {
      NotebookWorkerRegistry.shared.shutdownAll()
    }
  }

  private static func canonicalPath(_ url: URL) -> URL {
    guard let resolved = realpath(url.path, nil) else {
      return url.resolvingSymlinksInPath()
    }
    defer { free(resolved) }
    return URL(fileURLWithPath: String(cString: resolved), isDirectory: url.hasDirectoryPath)
  }

  func worker(
    python: URL,
    script: URL,
    owner: URL,
    workingDirectory: URL,
    environment: [String: String],
    registerAsServiceDefault: Bool = false
  ) -> NotebookPersistentWorker {
    let resolvedPython = Self.canonicalPath(python)
    let resolvedOwner = Self.canonicalPath(owner)
    let key = WorkerKey(
      python: resolvedPython.path,
      script: script.standardizedFileURL.path,
      owner: resolvedOwner.path)
    lock.lock()
    defer { lock.unlock() }
    registerExitLocked()
    if registerAsServiceDefault {
      serviceDefaults[resolvedPython.path] = key
    }
    if let existing = workers[key] {
      return existing
    }
    let created = NotebookPersistentWorker(
      python: resolvedPython,
      script: script,
      owner: resolvedOwner,
      workingDirectory: workingDirectory,
      environment: environment)
    workers[key] = created
    return created
  }

  func outlineWorker(
    python: URL,
    script: URL,
    explicitOwner: URL?
  ) throws -> NotebookPersistentWorker {
    let resolvedPython = Self.canonicalPath(python)
    lock.lock()
    if explicitOwner == nil,
      let defaultKey = serviceDefaults[resolvedPython.path],
      let sharedWorker = workers[defaultKey]
    {
      lock.unlock()
      return sharedWorker
    }
    lock.unlock()

    let ownerDir: URL
    if let explicitOwner {
      ownerDir = Self.canonicalPath(explicitOwner)
    } else {
      ownerDir = try ensureEphemeralOwner()
    }
    var env: [String: String] = [
      "HOME": ownerDir.path,
      "TMPDIR": ownerDir.path,
      "PATH": "/usr/bin:/bin",
      "LANG": "en_US.UTF-8",
    ]
    env["SYNTH_CODE_HOME"] = NotebookRuntimeConfig.synthCodeHome(
      environment: ProcessInfo.processInfo.environment, hostHome: FileManager.default.homeDirectoryForCurrentUser)?.path
    return worker(
      python: resolvedPython,
      script: script,
      owner: ownerDir,
      workingDirectory: script.deletingLastPathComponent(),
      environment: env)
  }

  static func verifyPrivateDirectory(_ url: URL) throws -> URL {
    let targetPath = url.standardizedFileURL.path
    var info = Darwin.stat()
    guard Darwin.lstat(targetPath, &info) == 0 else {
      throw NotebookPersistentWorker.WorkerError.refused(
        code: "unsafe_owner", detail: "Ephemeral owner directory unavailable")
    }
    guard (info.st_mode & S_IFMT) != S_IFLNK else {
      throw NotebookPersistentWorker.WorkerError.refused(
        code: "unsafe_owner", detail: "Ephemeral owner directory must not be a symlink")
    }
    guard (info.st_mode & S_IFMT) == S_IFDIR,
      info.st_uid == getuid(),
      (info.st_mode & 0o077) == 0
    else {
      throw NotebookPersistentWorker.WorkerError.refused(
        code: "unsafe_owner", detail: "Ephemeral owner directory requires owner-only 0700 permissions")
    }
    let canonical = Self.canonicalPath(url)
    guard canonical.path == targetPath else {
      throw NotebookPersistentWorker.WorkerError.refused(
        code: "unsafe_owner", detail: "Ephemeral owner path traverses a symlink")
    }
    return canonical
  }

  private func ensureEphemeralOwner() throws -> URL {
    lock.lock()
    defer { lock.unlock() }
    registerExitLocked()
    if let existing = ephemeralOwner {
      return try Self.verifyPrivateDirectory(existing)
    }
    let rawBase: URL
    if let tmp = ProcessInfo.processInfo.environment["TMPDIR"], tmp.hasPrefix("/") {
      rawBase = URL(fileURLWithPath: tmp, isDirectory: true)
    } else {
      rawBase = FileManager.default.temporaryDirectory
    }
    try FileManager.default.createDirectory(at: rawBase, withIntermediateDirectories: true)
    let base = Self.canonicalPath(rawBase)
    let dir = base.appendingPathComponent(
      "synth-notebook-worker-\(getpid())-\(UUID().uuidString.prefix(8))",
      isDirectory: true)
    guard Darwin.mkdir(dir.path, 0o700) == 0 else {
      throw NotebookPersistentWorker.WorkerError.refused(
        code: "unsafe_owner", detail: "Cannot create private ephemeral owner directory")
    }
    let verified = try Self.verifyPrivateDirectory(dir)
    ephemeralOwner = verified
    return verified
  }

  func shutdownAll() {
    lock.lock()
    let active = Array(workers.values)
    workers.removeAll()
    serviceDefaults.removeAll()
    let cleanup = ephemeralOwner
    ephemeralOwner = nil
    lock.unlock()
    for item in active {
      item.shutdown(graceTimeout: 1.0)
    }
    if let cleanup {
      try? FileManager.default.removeItem(at: cleanup)
    }
  }
}

struct NotebookBridge: Sendable {
  let python: URL
  let project: String
  let owner: URL?
  let timeout: TimeInterval

  init(python: URL, project: String, owner: URL? = nil, timeout: TimeInterval = 15) {
    self.python = python
    self.project = project
    self.owner = owner
    self.timeout = timeout
  }

  #if SYNTH_NOTEBOOK
  static let workerScript = Bundle.main.bundleURL
    .appendingPathComponent("Contents/Resources/Notebook/scripts/notebook_worker.py")
  #else
  static let workerScript = URL(fileURLWithPath: #filePath)
    .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
    .appendingPathComponent("scripts/notebook_worker.py")
  #endif

  enum Failure: LocalizedError {
    case refused(String)
    case unavailable
    case unconfirmed
    case timedOut

    /// The project changed since the page was read. Nothing was written.
    static func isStale(_ error: Error) -> Bool {
      guard case Failure.refused("stale_project_revision") = error else { return false }
      return true
    }

    /// The change may have been written.
    static func isInDoubt(_ error: Error) -> Bool {
      switch error {
      case Failure.unconfirmed, Failure.timedOut: return true
      default: return false
      }
    }

    var errorDescription: String? {
      switch self {
      case .refused(let code):
        switch code {
        case "stale_project_revision", "project_changed": return "Notebook changed on disk"
        case "missing_project": return "Notebook unavailable"
        case "unsupported_project_version": return "Notebook version needs review"
        default: return "Notebook request declined · " + humanLabel(code)
        }
      case .unavailable: return "Notebook bridge unavailable"
      case .unconfirmed: return "Notebook change unconfirmed"
      case .timedOut: return "Notebook request timed out"
      }
    }
  }

  #if SYNTH_NOTEBOOK
  @MainActor
  static func install(in window: NSWindow) {
    NotebookApplication.attachToCodingWindow(window)
  }
  #endif

  private struct OutlineReply: Decodable {
    let result: NotebookResponse
  }

  var workerProcessIdentifier: Int32? {
    guard let active = try? NotebookWorkerRegistry.shared.outlineWorker(
      python: python, script: Self.workerScript, explicitOwner: owner)
    else { return nil }
    return active.processIdentifier
  }

  func shutdownWorker() {
    guard let active = try? NotebookWorkerRegistry.shared.outlineWorker(
      python: python, script: Self.workerScript, explicitOwner: owner)
    else { return }
    active.shutdown()
  }

  func run(_ request: NotebookRequest) throws -> NotebookResponse {
    guard request.project == project else { throw Failure.refused("project_changed") }
    let bytes = try JSONEncoder().encode(request)
    guard bytes.count <= 1_048_576 else { throw Failure.refused("request_too_large") }
    let active: NotebookPersistentWorker
    do {
      active = try NotebookWorkerRegistry.shared.outlineWorker(
        python: python, script: Self.workerScript, explicitOwner: owner)
    } catch {
      throw Failure.unavailable
    }
    do {
      let line = try active.send(
        kind: "outline",
        project: project,
        requestJSON: bytes,
        timeout: timeout,
        maxReplyBytes: 20 * 1024 * 1024)
      return try JSONDecoder().decode(OutlineReply.self, from: line).result
    } catch NotebookPersistentWorker.WorkerError.refused(let code, _) {
      throw Failure.refused(code)
    } catch NotebookPersistentWorker.WorkerError.scriptUnavailable {
      throw Failure.unavailable
    } catch NotebookPersistentWorker.WorkerError.timedOut {
      throw Failure.timedOut
    } catch {
      throw Failure.unconfirmed
    }
  }
}
