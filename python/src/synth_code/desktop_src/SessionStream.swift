import Foundation

/// How far what is on screen is what the session says now. Only `live` may be shown as running.
enum SessionLink: Equatable, Sendable {
  case opening, live, reconnecting, unavailable, offline

  var word: String {
    switch self {
    case .opening: return "Opening thread…"
    case .live: return ""
    case .reconnecting: return "Reconnecting"
    case .unavailable: return "Unavailable"
    case .offline: return "Offline"
    }
  }
}

/// Progress of the first history read. Receiving a snapshot alone cannot confirm the draft's target.
struct ThreadOpening {
  enum Phase { case connecting, reading, failed }
  let preview: Bool
  let started: ContinuousClock.Instant
  var phase = Phase.connecting

  init(preview: Bool, started: ContinuousClock.Instant = .now) {
    self.preview = preview
    self.started = started
  }

  func label(at now: ContinuousClock.Instant = .now) -> String {
    let state: String
    switch phase {
    case .connecting: state = preview ? "Updating thread…" : SessionLink.opening.word
    case .reading: state = preview ? "Syncing history…" : "Reading history…"
    case .failed: return preview ? "Couldn’t refresh history" : "Couldn’t open thread"
    }
    let seconds = started.duration(to: now).components.seconds
    return seconds < 2 ? state : "\(state) · \(seconds) s"
  }
}

/// The wait before the next connection. A stream that lasted is replaced at once; one that ends as soon as
/// it opens is tried more slowly each time.
struct ReconnectPause {
  static let settled: Duration = .seconds(5)
  static let longest: Duration = .seconds(3)
  private var last: Duration = .zero

  mutating func next(lived: Duration) -> Duration {
    last = lived >= Self.settled ? .zero : min(Self.longest, max(.milliseconds(250), last * 2))
    return last
  }
}

/// Whether the app starts the runtime of a thread again by itself. It does so once: when that runtime is gone too
/// before it lasted, the work that it takes up may be what ends it, and only a person opens the thread again.
struct ThreadReopening {
  static let settled: Duration = .seconds(600)
  private var tried: ContinuousClock.Instant?

  mutating func begins(at now: ContinuousClock.Instant = .now) -> Bool {
    guard tried == nil else { return false }
    tried = now
    return true
  }

  /// The runtime answers.
  mutating func lives(at now: ContinuousClock.Instant = .now) {
    if let tried, now - tried >= Self.settled { self.tried = nil }
  }
}

/// Keeps the event stream of one session open until the app leaves the session.
///
/// A stream ends when the client process ends or closes its pipe, when a write fails, on a frame over 1 MiB and
/// on a frame that is not `push.v1`. The next one asks for the changes after the last cursor that was applied.
@MainActor
final class SessionStream {
  private let client: Runtime
  private let coordinator: BridgePushCoordinator
  private let refresh: () async -> Void
  private let lost: () -> Void
  /// Streams are numbered, so the end of an old one never closes its successor. 0 is none.
  private var opened = 0
  private var current = 0
  private var stopped = false
  private var waiter: CheckedContinuation<Void, Never>?

  /// `refresh` reads the whole state once. `lost` runs as soon as nothing on screen is confirmed any more.
  init(
    client: Runtime, coordinator: BridgePushCoordinator, refresh: @escaping () async -> Void,
    lost: @escaping () -> Void
  ) {
    self.client = client
    self.coordinator = coordinator
    self.refresh = refresh
    self.lost = lost
  }

  func run() async {
    var pause = ReconnectPause()
    while !Task.isCancelled, !stopped {
      let start = ContinuousClock.now
      let number = await open()
      guard !Task.isCancelled, !stopped else { return }
      current = client.isStreamOpen ? number : 0
      guard client.isPushStreamConnected else {
        // An older client answers requests and sends no events, so its state is read again and again.
        if current == 0 { client.dropStream() }
        await refresh()
        try? await Task.sleep(for: ReconnectPause.longest)
        continue
      }
      coordinator.markConnected()
      let after = coordinator.tracker.cursor
      async let subscription = try? client.request("bridge.subscribe", ["after": after])
      await refresh()
      // Connected but without events, the app would show the last state as the current one.
      if await subscription == nil { client.dropStream() }
      await end(of: number)
      guard !Task.isCancelled, !stopped else { return }
      try? await Task.sleep(for: pause.next(lived: ContinuousClock.now - start))
    }
  }

  /// The app left the session. Ends `run`.
  func stop() {
    stopped = true
    wake()
  }

  private func open() async -> Int {
    if client.isStreamOpen { return opened }
    opened += 1
    let (client, number) = (client, opened)
    client.dropStream()
    let onEvent: @Sendable (BridgePushEvent) -> Void = { [weak self] event in
      Task { @MainActor [weak self] in self?.receive(event) }
    }
    let onDisconnect: @Sendable () -> Void = { [weak self] in
      Task { @MainActor [weak self] in self?.finish(number) }
    }
    await Task.detached(priority: .userInitiated) {
      _ = try? client.connectPushStream(onEvent: onEvent, onDisconnect: onDisconnect)
    }.value
    return number
  }

  private func receive(_ event: BridgePushEvent) {
    if !stopped { coordinator.handle(event) }
  }

  private func finish(_ number: Int) {
    guard !stopped, current == number else { return }
    current = 0
    coordinator.markDisconnected()
    // Until the next stream is open, a request starts a client process of its own.
    client.dropStream()
    lost()
    wake()
  }

  private func end(of number: Int) async {
    await withTaskCancellationHandler {
      await withCheckedContinuation { continuation in
        guard current == number, !stopped, !Task.isCancelled else { return continuation.resume() }
        waiter = continuation
      }
    } onCancel: {
      Task { @MainActor in self.wake() }
    }
  }

  private func wake() {
    let waiting = waiter
    waiter = nil
    waiting?.resume()
  }
}

extension Runtime {
  /// A client process holds the pipe, with events or, for an older client, without.
  var isStreamOpen: Bool { (installedStreamTransport() as? PushBridgeTransport)?.isConnected == true }
}
