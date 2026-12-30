import Foundation

/// A model pack is an explicit installation choice, never discovered in the active project.
/// Only microphone frames use this pipe. Synth Code owns the Manager transport.
@MainActor
final class LocalModel {
  enum Route: String {
    case speech

    var weights: String { "weights.safetensors" }
  }

  enum Failure: Error { case absent, busy, interrupted, invalid, unavailable }

  private let route: Route
  private let root: URL?
  private let runner: URL?
  private var connection: ModelPipe?
  private var active: UUID?
  private var idle: Task<Void, Never>?

  nonisolated private static var defaultDirectory: String? {
    #if DEBUG
    if let override = ProcessInfo.processInfo.environment["SYNTH_CODE_LOCAL_MODELS"] {
      return override
    }
    #endif
    return Bundle.main.object(forInfoDictionaryKey: "SynthCodeSpeechPack") as? String
  }

  init(
    _ route: Route,
    directory: String? = LocalModel.defaultDirectory,
    runner: URL? = Bundle.main.url(forResource: "ModelRunner", withExtension: "py")
  ) {
    self.route = route
    self.root = directory.flatMap {
      $0.hasPrefix("/") ? URL(fileURLWithPath: $0, isDirectory: true).standardizedFileURL : nil
    }
    self.runner = runner
  }

  var installed: Bool {
    guard let root, let runner else { return false }
    let files = FileManager.default
    let folder = root.appendingPathComponent(route.rawValue)
    return files.isExecutableFile(atPath: root.appendingPathComponent("runtime/bin/python").path)
      && files.isReadableFile(atPath: runner.path)
      && files.isReadableFile(
        atPath: runner.deletingLastPathComponent().appendingPathComponent("Models.json").path)
      && files.isReadableFile(atPath: folder.appendingPathComponent(route.weights).path)
      && files.isReadableFile(atPath: folder.appendingPathComponent("config.json").path)
  }

  private func attach() throws -> ModelPipe {
    if let connection, connection.running { return connection }
    guard installed, let root, let runner else { throw Failure.absent }
    let next = try ModelPipe(root: root, runner: runner, route: route.rawValue)
    connection = next
    return next
  }

  func warm() {
    guard installed, active == nil else { return }
    do {
      _ = try attach()
      expire()
    } catch { stop() }
  }

  private func expire() {
    idle?.cancel()
    idle = Task { [weak self] in
      do { try await Task.sleep(nanoseconds: 180_000_000_000) } catch { return }
      guard self?.active == nil else { return }
      self?.stop()
    }
  }

  func stop() {
    idle?.cancel()
    idle = nil
    active = nil
    connection?.stop()
    connection = nil
  }

  func transcribe(_ pcm: Data, rate: Int, language: String) async throws -> String {
    guard (8000...192000).contains(rate), !pcm.isEmpty,
      pcm.count.isMultiple(of: 4), pcm.count / 4 <= rate * 55
    else { throw Failure.invalid }
    return try await request(["frames": pcm.count / 4, "rate": rate, "language": language], pcm)
  }

  private func request(_ args: [String: any Sendable], _ audio: Data) async throws -> String {
    guard active == nil else { throw Failure.busy }
    let pipe = try attach()
    let id = UUID()
    active = id
    idle?.cancel()
    let deadline = Task { [weak self] in
      do { try await Task.sleep(nanoseconds: 45_000_000_000) } catch { return }
      if self?.active == id { self?.stop() }
    }
    defer { deadline.cancel() }
    do {
      let result = try await pipe.exchange(args, audio)
      guard active == id, !Task.isCancelled else { throw Failure.interrupted }
      active = nil
      expire()
      return result
    } catch {
      if active == id { stop() }
      throw error
    }
  }
}

/// Blocking pipe I/O stays off the main actor. Stopping the owned child closes its end
/// of both pipes, including when a write is waiting for the model to finish loading.
private final class ModelPipe: @unchecked Sendable {
  private let queue = DispatchQueue(label: "ai.usesynth.code.local-model", qos: .userInitiated)
  private let process = Process()
  private let input: FileHandle
  private let output: FileHandle
  private var sequence = 0
  var running: Bool { process.isRunning }

  init(root: URL, runner: URL, route: String) throws {
    let send = Pipe()
    let receive = Pipe()
    input = send.fileHandleForWriting
    output = receive.fileHandleForReading
    process.executableURL = root.appendingPathComponent("runtime/bin/python")
    process.currentDirectoryURL = root
    process.arguments = ["-I", "-B", "-u", runner.path, route]
    let scratch = FileManager.default.temporaryDirectory.path
    process.environment = [
      "HOME": scratch, "CFFIXED_USER_HOME": scratch, "TMPDIR": scratch,
      "PATH": "/usr/bin:/bin", "LANG": "en_US.UTF-8",
      "XDG_CACHE_HOME": scratch, "NUMBA_CACHE_DIR": scratch + "/numba",
      "HF_HUB_OFFLINE": "1", "HF_HUB_DISABLE_TELEMETRY": "1",
      "TRANSFORMERS_OFFLINE": "1", "TOKENIZERS_PARALLELISM": "false",
      "NUMBA_NUM_THREADS": "1", "OMP_NUM_THREADS": "1", "VECLIB_MAXIMUM_THREADS": "1",
    ]
    process.standardInput = send
    process.standardOutput = receive
    process.standardError = FileHandle.nullDevice
    try process.run()
  }

  func stop() {
    if process.isRunning { process.terminate() }
  }

  deinit { stop() }

  func exchange(_ args: [String: any Sendable], _ audio: Data) async throws -> String {
    try await withCheckedThrowingContinuation { continuation in
      queue.async {
        do { continuation.resume(returning: try self.frame(args, audio)) } catch {
          continuation.resume(throwing: LocalModel.Failure.unavailable)
        }
      }
    }
  }

  private func frame(_ args: [String: any Sendable], _ audio: Data) throws -> String {
    dispatchPrecondition(condition: .onQueue(queue))
    sequence += 1
    var fields = args
    fields["id"] = sequence
    var header = try JSONSerialization.data(withJSONObject: fields)
    header.append(10)
    guard header.count <= 65536 else { throw LocalModel.Failure.invalid }
    try input.write(contentsOf: header)
    if !audio.isEmpty { try input.write(contentsOf: audio) }
    var data = Data()
    while data.last != 10 {
      // The worker stays open. Wait for the line, never for a full-size buffer or EOF.
      let next = output.availableData
      guard !next.isEmpty, data.count + next.count <= 32768
      else { throw LocalModel.Failure.invalid }
      data.append(next)
    }
    guard let reply = try JSONSerialization.jsonObject(with: data) as? Object,
      reply.count == 2, reply["id"] as? Int == sequence, let text = reply["text"] as? String,
      text.utf8.count <= 4096, !text.utf8.contains(0)
    else { throw LocalModel.Failure.invalid }
    return text.trimmingCharacters(in: .whitespacesAndNewlines)
  }
}
