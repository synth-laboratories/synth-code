import Foundation

/// Why the limits on screen are not from the latest read.
enum UsageFault: Equatable, Sendable {
  case noClient
  case notRead
  case unreadable

  var label: String {
    switch self {
    case .noClient: return "No paired client"
    case .notRead: return "Usage could not be read"
    case .unreadable: return "Usage reply unreadable"
    }
  }
}

/// Reads the limits of every connected account with one client process, and drops a reply that
/// belongs to an earlier account or Core provider.
@MainActor
final class UsageReader {
  /// The client asks two accounts over the network.
  static let limit: TimeInterval = 45
  static let interval: TimeInterval = 120

  #if SYNTH_NOTEBOOK && SYNTH_DEVELOPMENT_CONTROL
  // A missing inspection profile cannot fall back to an attached account.
  var environment: [String: String] = (try? ClientEnvironment.forLaunch()) ?? ["SYNTH_CODE_OFFLINE": "1"]
  #else
  var environment: [String: String] = ProcessInfo.processInfo.environment
  #endif
  var arguments: [String] = CommandLine.arguments
  /// A start that knows no signed-in account asks for nothing by itself. What a person asks for is still read.
  var accountless = false
  var onChange: () -> Void = {}

  private(set) var epoch: UInt64 = 1
  private(set) var document: UsageDocument?
  private(set) var fault: UsageFault?
  private var process: Process?
  private var checked = Date.distantPast

  var reading: Bool { process != nil }

  /// What the card says while there is no reading to show.
  var status: String {
    if reading { return "Checking limits…" }
    return fault?.label ?? "Usage not read"
  }

  var blocked: Bool {
    environment["SYNTH_CODE_OFFLINE"] == "1" || arguments.contains("--offline")
  }

  /// The account home of an attached Codex CLI, whose sign-in is not this app's own.
  static func attachedHome(_ environment: [String: String]) -> String? {
    guard let raw = environment["SYNTH_ATTACHED_USAGE_HOME"]?.trimmingCharacters(in: .whitespacesAndNewlines),
      !raw.isEmpty else { return nil }
    return raw
  }

  static func childEnvironment(from source: [String: String], epoch: UInt64) -> [String: String] {
    let allowed = [
      "HOME", "SYNTH_CODE_HOME", "TMPDIR", "USER", "LANG", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "SYNTH_CODE_OFFLINE",
    ]
    var env = source.filter { allowed.contains($0.key) }
    env["PATH"] = "/usr/bin:/bin:/usr/sbin:/sbin"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["SYNTH_USAGE_REQUEST_EPOCH"] = String(epoch)
    if let home = attachedHome(source) { env["CODEX_HOME"] = home }
    return env
  }

  func refresh(core: String?, force: Bool, client: () throws -> URL?) {
    guard !blocked, process == nil, force || (!accountless && isDue) else { return }
    checked = Date()
    guard let cli = try? client() else {
      fault = .noClient
      onChange()
      return
    }
    read(cli, core: core)
    onChange()
  }

  private var isDue: Bool {
    if Date().timeIntervalSince(checked) > Self.interval { return true }
    let resets = document?.accounts.flatMap { [$0.resetAt] + $0.windows.map(\.resetAt) } ?? []
    // A limit that has reset since the reading is worth asking for again, but not on every pass.
    return Date().timeIntervalSince(checked) > 15 && resets.contains { $0.map { $0 <= Date() } ?? false }
  }

  @discardableResult
  func read(_ cli: URL, core: String?) -> Process? {
    guard !blocked else { return nil }
    let task = Process()
    task.executableURL = cli
    task.arguments = ["account", "--usage", "--json"] + (core.map { ["--core", $0] } ?? [])
    task.environment = Self.childEnvironment(from: environment, epoch: epoch)
    task.currentDirectoryURL = cli.deletingLastPathComponent()
    task.standardInput = FileHandle.nullDevice
    task.standardError = FileHandle.nullDevice
    let pipe = Pipe()
    task.standardOutput = pipe
    do { try task.run() } catch {
      fault = .notRead
      return nil
    }
    process = task
    DispatchQueue.main.asyncAfter(deadline: .now() + Self.limit) { [weak task] in
      if let task, task.isRunning { task.terminate() }
    }
    DispatchQueue.global(qos: .utility).async { [weak self] in
      let data = pipe.fileHandleForReading.readDataToEndOfFile()
      task.waitUntilExit()
      DispatchQueue.main.async { [weak self] in
        guard let self, self.process === task else { return }
        let reply = task.terminationStatus == 0
          ? (try? JSONSerialization.jsonObject(with: data)) as? Object : nil
        self.process = nil
        if let reply { self.apply(reply, core: core) } else { self.fault = .notRead }
        self.onChange()
      }
    }
    return task
  }

  /// False when the reply is unreadable, or belongs to an earlier account or another Core provider.
  @discardableResult
  func apply(_ reply: Object, core: String?) -> Bool {
    guard let next = UsageDocument(payload: reply) else {
      fault = .unreadable
      return false
    }
    if let core, UsageProvider(next.coreProvider) != UsageProvider(core) { return false }
    if let answered = next.accountEpoch {
      guard answered >= epoch else { return false }
      epoch = answered
    }
    document = next
    fault = nil
    return true
  }

  /// Any reply still on its way answers for the previous account or provider.
  @discardableResult
  func advance(clearing: Bool) -> UInt64 {
    epoch &+= 1
    if let process, process.isRunning { process.terminate() }
    process = nil
    checked = .distantPast
    if clearing { document = nil }
    return epoch
  }

  /// One account signed out or changed. The other accounts' figures still hold.
  func forget(_ provider: AuthProviderKind) {
    advance(clearing: false)
    document = document?.without(provider)
  }

  func accounts(core: String?) -> CoreUsageRingModel {
    CoreUsageRingModel(
      core: core ?? "none", accounts: document?.accounts ?? [], keyAccounts: document?.keyAccounts ?? [], observedAt: document?.observedAt)
  }
}
