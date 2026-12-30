import Foundation

/// Local clients must never follow redirects or answer authentication challenges.
final class LoopbackOnly: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse,
    newRequest request: URLRequest,
    completionHandler: @escaping (URLRequest?) -> Void
  ) {
    completionHandler(nil)
  }

  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    didReceive challenge: URLAuthenticationChallenge,
    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
  ) {
    completionHandler(.cancelAuthenticationChallenge, nil)
  }
}

/// Only a matching engine entry reports residency. A catalog entry, a file size and
/// the model selected for a future turn say nothing about the current working set.
struct LocalModelStatus: Equatable, Sendable {
  enum State: Equatable, Sendable {
    case checking, offline, unknown, missing, cold, loading, resident
  }
  let state: State
  let memory: String?
  let lastUse: String?
  let elapsedLoad: Int?
  let typicalLoad: Int?

  init(_ state: State, memory: String? = nil, lastUse: String? = nil,
       elapsedLoad: Int? = nil, typicalLoad: Int? = nil) {
    self.state = state
    self.memory = memory
    self.lastUse = lastUse
    self.elapsedLoad = elapsedLoad
    self.typicalLoad = typicalLoad
  }

  private struct Inventory: Decodable {
    struct Model: Decodable {
      let id: String
      let loaded: Bool
      let is_loading: Bool
      let actual_size: Int64?
      let resident_estimated_size: Int64?
      let last_access: Double?
      let loading_started_at: Double?
    }
    let models: [Model]
    let load_time_observations: Int?
    let load_seconds_per_gb_estimate: Double?
  }

  static let maxBytes = 128 * 1024

  static func read(_ data: Data, model: String, now: Date = Date(),
                   uptime: TimeInterval = ProcessInfo.processInfo.systemUptime) -> Self {
    guard !model.isEmpty, data.count <= maxBytes,
          let inventory = try? JSONDecoder().decode(Inventory.self, from: data) else { return Self(.unknown) }
    let matches = inventory.models.filter { $0.id == model }
    guard let entry = matches.first else { return Self(.missing) }
    guard matches.count == 1 else { return Self(.unknown) }
    if entry.is_loading || !entry.loaded {
      // On this host the load start uses the monotonic clock. Last access uses wall time.
      var elapsed: Int?
      if entry.is_loading, let start = entry.loading_started_at, start > 0,
         uptime >= start, uptime - start < 3_600 {
        elapsed = Int(uptime - start)
      }
      // oMLX averages seconds per GiB across completed loads. This estimates total
      // duration, never remaining time, progress, or memory already allocated.
      var typical: Int?
      if let samples = inventory.load_time_observations, samples >= 3,
         let rate = inventory.load_seconds_per_gb_estimate, rate > 0,
         let bytes = positive(entry.resident_estimated_size) {
        let duration = rate * (Double(bytes) / 1_073_741_824)
        if duration >= 1 && duration < 3_600 { typical = Int(duration.rounded()) }
      }
      return Self(entry.is_loading ? .loading : .cold, elapsedLoad: elapsed, typicalLoad: typical)
    }

    var memory: String?
    if let bytes = positive(entry.actual_size) {
      memory = amount(bytes)
    } else if let estimate = positive(entry.resident_estimated_size) {
      memory = "≈" + amount(estimate)
    }
    var last: String?
    if let time = entry.last_access, time > 0, time <= now.timeIntervalSince1970 {
      let age = now.timeIntervalSince1970 - time
      if age < 60 { last = "Just now" }
      else if age < 3_600 { last = "\(Int(age / 60)) min ago" }
      else if age < 86_400 { last = "\(Int(age / 3_600)) h ago" }
      else { last = "Over a day ago" }
    }
    return Self(.resident, memory: memory, lastUse: last)
  }

  private static func positive(_ value: Int64?) -> Int64? {
    guard let value, value > 0, value < (1 << 50) else { return nil }
    return value
  }

  private static func amount(_ bytes: Int64) -> String {
    let mib = Double(bytes) / 1_048_576
    return mib >= 1024 ? String(format: "%.1f GiB", mib / 1024) : "\(max(1, Int(mib.rounded()))) MiB"
  }

  var title: String {
    switch state {
    case .checking: "Checking"
    case .offline: "Engine offline"
    case .unknown: "Status unavailable"
    case .missing: "Model unavailable"
    case .cold: "Not loaded"
    case .loading: "Loading"
    case .resident: "In memory"
    }
  }

  var caption: String {
    switch state {
    case .checking, .unknown: "On-device"
    case .resident: "On-device · " + (memory ?? "Loaded")
    case .loading: elapsedLoad.map { "Loading · \($0) s" } ?? title
    default: title
    }
  }

  var compactCaption: String {
    switch state {
    case .resident: memory ?? "Loaded"
    case .offline: "Offline"
    case .missing: "Missing"
    case .cold: "Unloaded"
    case .loading: title
    default: caption
    }
  }

  var detail: String {
    var lines = [title]
    if let elapsedLoad { lines.append("Loading time · \(elapsedLoad) s elapsed") }
    if let typicalLoad { lines.append("Estimated full load · ≈\(typicalLoad) s") }
    if let memory { lines.append("Model memory · " + memory) }
    if let lastUse { lines.append("Last used · " + lastUse) }
    return lines.joined(separator: "\n")
  }

  /// The live turn is authoritative once any output has arrived. Never replace
  /// permissions, shell progress, a wake, or a response with a loading notice.
  func activity(hasOutput: Bool, loadingObserved: Bool = false) -> String? {
    guard !hasOutput else { return nil }
    switch state {
    case .loading: return "Loading Inkling 2 Mini"
    case .cold, .offline: return "Waiting for Inkling 2 Mini"
    case .resident where loadingObserved: return "Inkling loaded · Waiting for response"
    default: return nil
    }
  }
}

/// One cancellable request at a time. Only the selected, enabled on-device route
/// can start sampling. No auth, engine launch, download or unload is involved.
@MainActor
final class LocalModelMonitor {
  typealias Probe = @Sendable (String) async -> LocalModelStatus
  private let read: Probe
  private let visible: () -> Bool
  private let changed: (LocalModelStatus, Bool) -> Void
  private var task: Task<Void, Never>?
  private var selected: String?
  private var turn: String?
  private(set) var loadingObserved = false
  private(set) var status: LocalModelStatus?

  init(visible: @escaping () -> Bool, read: @escaping Probe = { await probe($0) },
       changed: @escaping (LocalModelStatus, Bool) -> Void) {
    self.visible = visible
    self.read = read
    self.changed = changed
  }

  deinit { task?.cancel() }

  func tracks(_ id: String?) -> Bool { id != nil && id == turn }

  func watch(model: String?, turn: String?) {
    let turn = model == nil ? nil : turn
    guard selected != model || self.turn != turn else { return }
    task?.cancel()
    task = nil
    if model != selected { status = model == nil ? nil : LocalModelStatus(.checking) }
    selected = model
    self.turn = turn
    // The weights may be resident while the first prompt is still being processed.
    // The observation belongs only to this model and turn.
    loadingObserved = turn != nil && status?.state == .loading
    guard let model else { return }
    task = Task { [weak self, read] in
      while !Task.isCancelled {
        let visible = self?.visible() == true
        if visible {
          let observed = await read(model)
          guard !Task.isCancelled, let self, self.selected == model else { return }
          if turn != nil && observed.state == .loading { loadingObserved = true }
          if status != observed {
            let stateChanged = status?.state != observed.state
            status = observed
            changed(observed, stateChanged)
          }
        }
        let loading = self?.status?.state == .loading
        let delay = !visible ? 3 : turn != nil || loading ? 2 : 15
        do { try await Task.sleep(for: .seconds(delay)) } catch { return }
      }
    }
  }

  nonisolated static func probe(_ model: String) async -> LocalModelStatus {
    guard let url = URL(string: "http://127.0.0.1:8123/v1/models/status") else { return .init(.unknown) }
    let config = URLSessionConfiguration.ephemeral
    config.connectionProxyDictionary = [:]
    config.urlCache = nil
    config.urlCredentialStorage = nil
    config.httpCookieStorage = nil
    config.httpShouldSetCookies = false
    config.waitsForConnectivity = false
    config.timeoutIntervalForRequest = 1.5
    config.timeoutIntervalForResource = 2
    let session = URLSession(configuration: config, delegate: LoopbackOnly(), delegateQueue: nil)
    defer { session.invalidateAndCancel() }
    do {
      let (bytes, response) = try await session.bytes(from: url)
      guard let http = response as? HTTPURLResponse, http.statusCode == 200,
            http.url == url, http.expectedContentLength <= Int64(LocalModelStatus.maxBytes) else {
        return .init(.unknown)
      }
      var data = Data()
      for try await byte in bytes {
        guard data.count < LocalModelStatus.maxBytes else { return .init(.unknown) }
        data.append(byte)
      }
      return LocalModelStatus.read(data, model: model)
    } catch let error as URLError where error.code == .cannotConnectToHost {
      return .init(.offline)
    } catch {
      return .init(.unknown)
    }
  }
}
