// SUB-866 / SUB-1145. Only the bundle supplies executable code. The selected directory is data.
import AppKit
import CryptoKit
import Darwin

typealias NotebookObject = [String: Any]

struct NotebookService: Sendable {
  struct Refusal: LocalizedError {
    let code: String
    var detail: String?
    var errorDescription: String? {
      if code == "code_folder_overlap" { return "The code folder overlaps notebook storage." }
      return detail ?? humanLabel(code)
    }
    var reply: NotebookObject {
      var result: NotebookObject = ["error": code]
      if let detail { result["detail"] = detail }
      return result
    }
  }

  private static let isolatedLongRunningActions: Set<String> = [
    "paper/build",
    "theory/check",
    "experiment/cell_run",
    "experiment/dag_run_stale",
    "tools/probe",
    "tools/prepare",
  ]

  private static let replySeconds: TimeInterval = 240

  /// Cells, proof checks and environment preparation carry their own time limit. The transport
  /// outlasts it, so the service reports a timeout instead of a dropped worker leaving it in doubt.
  static func replyTimeout(action: String, request: NotebookObject) -> TimeInterval {
    guard let params = request["params"] as? NotebookObject,
      let seconds = params["timeout_seconds"] as? Int
    else { return replySeconds }
    switch action {
    case "experiment/cell_run", "theory/check", "tools/prepare":
      return replySeconds + TimeInterval(seconds)
    case "experiment/dag_run_stale":
      guard let cells = params["action_ids"] as? NotebookObject else { return replySeconds }
      return replySeconds + TimeInterval(seconds) * TimeInterval(cells.count)
    default:
      return replySeconds
    }
  }

  private let environment: [String: String]
  private let worker: NotebookPersistentWorker
  let python: URL
  let owner: URL
  let library: URL
  let resources: URL

  init() throws {
    guard let bundle = Bundle.main.resourceURL else { throw Refusal(code: "missing_bundle") }
    resources = bundle.appendingPathComponent("Notebook", isDirectory: true)
    let resolved = try NotebookRuntimeConfig.resolve(resources: resources) {
      Refusal(code: $0.code, detail: $0.detail)
    }
    python = resolved.python
    owner = resolved.owner
    library = resolved.library
    environment = resolved.environment
    let workerScript = resources.appendingPathComponent("scripts/notebook_worker.py")
    worker = NotebookWorkerRegistry.shared.worker(
      python: python,
      script: workerScript,
      owner: owner,
      workingDirectory: resources,
      environment: environment,
      registerAsServiceDefault: true)
  }

  func shutdown() {
    worker.shutdown()
  }

  func run(_ project: String, request: NotebookObject,
           inventoryProgress: ((NotebookInventoryProgress) -> Void)? = nil) throws -> NotebookObject {
    let bytes = try JSONSerialization.data(withJSONObject: request)
    guard bytes.count <= 8 * 1024 * 1024, project.hasPrefix("/") else {
      throw Refusal(code: "invalid_request")
    }
    let action = request["action"] as? String ?? ""
    let line: Data
    do {
      if Self.isolatedLongRunningActions.contains(action) {
        let isolated = NotebookPersistentWorker(
          python: python,
          script: resources.appendingPathComponent("scripts/notebook_worker.py"),
          owner: owner,
          workingDirectory: resources,
          environment: environment)
        defer { isolated.shutdown(graceTimeout: 1.0) }
        line = try isolated.send(
          kind: "studio",
          project: project,
          requestJSON: bytes,
          timeout: Self.replyTimeout(action: action, request: request),
          maxReplyBytes: 48 * 1024 * 1024)
      } else {
        line = try worker.send(
          kind: "studio",
          project: project,
          requestJSON: bytes,
          timeout: Self.replySeconds,
          maxReplyBytes: 48 * 1024 * 1024,
          inventoryProgress: inventoryProgress)
      }
    } catch NotebookPersistentWorker.WorkerError.refused(let code, let detail) {
      throw Refusal(code: code, detail: detail)
    } catch NotebookPersistentWorker.WorkerError.timedOut {
      throw Refusal(code: "local_action_timed_out")
    } catch NotebookPersistentWorker.WorkerError.oversizedResponse {
      throw Refusal(code: "oversized_response")
    } catch NotebookPersistentWorker.WorkerError.scriptUnavailable {
      throw Refusal(code: "local_runtime_unavailable")
    } catch {
      throw Refusal(code: "local_action_unconfirmed")
    }
    guard let envelope = try JSONSerialization.jsonObject(with: line) as? NotebookObject,
      let result = envelope["result"] as? NotebookObject
    else {
      throw Refusal(code: "local_action_unconfirmed")
    }
    if let code = result["error"] as? String {
      throw Refusal(code: code, detail: result["detail"] as? String)
    }
    return result
  }

  /// Only the encoded request crosses to the worker. The parsed reply transfers once.
  nonisolated(nonsending) static func background(_ request: NotebookObject,
                         perform: @escaping @Sendable (NotebookObject) throws -> NotebookObject
  ) async throws -> sending NotebookObject {
    let data = try JSONSerialization.data(withJSONObject: request)
    return try await withCheckedThrowingContinuation { continuation in
      DispatchQueue.global(qos: .userInitiated).async {
        do {
          guard let local = try JSONSerialization.jsonObject(with: data) as? NotebookObject else {
            throw Refusal(code: "invalid_request")
          }
          continuation.resume(returning: try perform(local))
        } catch { continuation.resume(throwing: error) }
      }
    }
  }

  func community(_ request: NotebookObject) throws -> NotebookObject {
    try runLocalHelper("--community-local", request: request)
  }

  func repository(_ request: NotebookObject) throws -> NotebookObject {
    try runLocalHelper("--repository-local", request: request)
  }

  private func runLocalHelper(_ flag: String, request: NotebookObject) throws -> NotebookObject {
    let bytes = try JSONSerialization.data(withJSONObject: request)
    guard bytes.count <= 8 * 1024 * 1024 else {
      throw Refusal(code: "invalid_request")
    }
    let process = Process()
    process.executableURL = python
    let entry = resources.appendingPathComponent("scripts/notebook_studio.py")
    process.arguments = ["-I", "-S", "-B", entry.path, flag, owner.path]
    process.environment = environment
    process.currentDirectoryURL = resources
    let input = Pipe(), output = Pipe()
    process.standardInput = input
    process.standardOutput = output
    process.standardError = FileHandle.nullDevice
    try process.run()
    let deadline = DispatchWorkItem { if process.isRunning { process.terminate() } }
    DispatchQueue.global().asyncAfter(deadline: .now() + 240, execute: deadline)
    defer {
      deadline.cancel()
      if process.isRunning { process.terminate() }
      process.waitUntilExit()
    }
    try input.fileHandleForWriting.write(contentsOf: bytes)
    try input.fileHandleForWriting.close()
    var data = Data()
    while let chunk = try output.fileHandleForReading.read(upToCount: 65_536), !chunk.isEmpty {
      guard data.count + chunk.count <= 48 * 1024 * 1024 else {
        throw Refusal(code: "oversized_response")
      }
      data.append(chunk)
    }
    process.waitUntilExit()
    guard !data.isEmpty, let envelope = try JSONSerialization.jsonObject(with: data) as? NotebookObject else {
      throw Refusal(code: "local_action_unconfirmed")
    }
    if process.terminationStatus != 0 || envelope["error"] is String {
      throw Refusal(
        code: envelope["error"] as? String ?? "local_action_unconfirmed",
        detail: envelope["detail"] as? String)
    }
    return envelope
  }

  func terminal(_ arguments: [String]) throws -> Int32 {
    let process = Process()
    process.executableURL = python
    let entry = resources.appendingPathComponent("scripts/notebook_navigation.py")
    process.arguments = ["-I", "-S", "-B", entry.path] + arguments
    process.environment = environment
    process.currentDirectoryURL = resources
    try process.run()
    process.waitUntilExit()
    return process.terminationStatus
  }

  func rpc(_ arguments: [String]) throws {
    defer { shutdown() }
    guard arguments.count == 3, arguments[1] == "--notebook-rpc" else {
      throw Refusal(code: "invalid_arguments")
    }
    let limit = 8 * 1024 * 1024
    var data = Data()
    while let part = try FileHandle.standardInput.read(upToCount: 65_536), !part.isEmpty {
      guard data.count + part.count <= limit else { throw Refusal(code: "request_too_large") }
      data.append(part)
    }
    guard let request = try JSONSerialization.jsonObject(with: data) as? NotebookObject else {
      throw Refusal(code: "invalid_request")
    }
    if let action = request["action"] as? String,
      action.hasPrefix("outline/"),
      action != "outline/block_discussions"
    {
      guard let projectID = request["project_id"] as? String,
        let params = (request["params"] ?? [:]) as? [String: String],
        Set(params.keys).isSubset(of: ["revision", "pageID", "blockID", "text", "suffix"])
      else {
        throw Refusal(code: "invalid_request")
      }
      let bridge = NotebookBridge(python: python, project: arguments[2], owner: owner)
      let operation = NotebookRequest(
        action: String(action.dropFirst(8)),
        project: arguments[2],
        projectID: projectID,
        revision: params["revision"],
        pageID: params["pageID"],
        blockID: params["blockID"],
        text: params["text"],
        suffix: params["suffix"])
      do {
        let response = try bridge.run(operation)
        try FileHandle.standardOutput.write(contentsOf: JSONEncoder().encode(response))
        return
      } catch NotebookBridge.Failure.refused(let code) {
        throw Refusal(code: code)
      } catch NotebookBridge.Failure.timedOut {
        throw Refusal(code: "local_action_timed_out")
      } catch NotebookBridge.Failure.unavailable {
        throw Refusal(code: "local_runtime_unavailable")
      } catch {
        throw Refusal(code: "local_action_unconfirmed")
      }
    }
    let result = try run(arguments[2], request: request)
    try FileHandle.standardOutput.write(
      contentsOf: JSONSerialization.data(withJSONObject: result, options: [.sortedKeys]))
  }
}

// Private per-project drafts live outside projects and handoff archives.
// A local profile never writes owner data to a shared application defaults suite.
final class NotebookLocalState: NotebookPreferences {
  let directory: URL
  private(set) var error: Error?
  init(directory: URL) { self.directory = directory }

  private func file(_ key: String) -> URL {
    let hash = SHA256.hash(data: Data(key.utf8)).map { String(format: "%02x", $0) }.joined()
    return directory.appendingPathComponent("desktop-" + hash)
  }

  func string(forKey key: String) -> String? {
    data(forKey: key).flatMap { String(data: $0, encoding: .utf8) }
  }

  func data(forKey key: String) -> Data? {
    do {
      let path = file(key)
      if !FileManager.default.fileExists(atPath: path.path) { return nil }
      let info = try FileManager.default.attributesOfItem(atPath: path.path)
      guard info[.type] as? FileAttributeType == .typeRegular,
        let size = info[.size] as? NSNumber, size.intValue <= 16 * 1024 * 1024
      else { throw NotebookService.Refusal(code: "invalid_local_state") }
      return try Data(contentsOf: path)
    } catch { self.error = error; return nil }
  }

  func set(_ value: Any?, forKey key: String) {
    do {
      let bytes = value as? Data ?? (value as? String).map { Data($0.utf8) }
      guard let bytes, bytes.count <= 16 * 1024 * 1024 else {
        throw NotebookService.Refusal(code: "invalid_local_state")
      }
      try bytes.write(to: file(key), options: .atomic)
      error = nil
    } catch { self.error = error }
  }

  func setAside(forKey key: String) -> Bool {
    let path = file(key)
    guard (try? FileManager.default.attributesOfItem(atPath: path.path)) != nil else { return false }
    do {
      try FileManager.default.moveItem(at: path, to: path.appendingPathExtension("unread-" + UUID().uuidString))
    } catch { self.error = error }
    return true
  }

  func removeObject(forKey key: String) {
    do {
      let path = file(key)
      if FileManager.default.fileExists(atPath: path.path) {
        try FileManager.default.removeItem(at: path)
      }
      error = nil
    } catch { self.error = error }
  }
}

/// The draft behind what the write-up panel shows: a draft on its own, or the one a page was made from.
struct NotebookShownDraft {
  let question: String?
  let review: NotebookObject?

  init?(action: String, params: NotebookObject, data: NotebookObject) {
    switch action {
    case "writeup/preview": question = params["question_id"] as? String
    case "writeup/open": question = data["question_id"] as? String
    default: return nil
    }
    review = data["review"] as? NotebookObject
  }
}
