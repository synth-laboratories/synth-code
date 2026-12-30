import AppKit
import OSLog

/// What one thread's journal says, as the bridge sends it (`companion/thread_states.py`).
struct ThreadReading: Equatable {
  enum State: String { case needsYou = "needs_you", working, quiet, unreadable }
  /// The end of Core's last finished turn.
  struct Finish: Equatable {
    enum Outcome: String { case completed, failed, other }
    let seq: Int
    let outcome: Outcome

    init?(_ row: Object) {
      guard let seq = row["seq"] as? Int, let word = row["outcome"] as? String, let outcome = Outcome(rawValue: word)
      else { return nil }
      (self.seq, self.outcome) = (seq, outcome)
    }
  }

  let state: State
  /// `nil`: no turn of Core has finished, or this look did not see its end.
  private(set) var finish: Finish?

  init(_ state: State, finish: Finish? = nil) { (self.state, self.finish) = (state, finish) }

  init?(_ row: Object) {
    guard let word = row["state"] as? String, let state = State(rawValue: word) else { return nil }
    self.init(state)
    guard let sent = row["finished"] else { return }
    guard let ended = (sent as? Object).flatMap(Finish.init) else { return nil }
    finish = ended
  }

  /// The open thread, from its own frame (`desktop-thread`).
  init(frame: Object) {
    let active = frame["active"] as? [String: String] ?? [:]
    self.init(frame["approval"] is Object ? .needsYou : active.values.contains("core") ? .working : .quiet,
              finish: (frame["finished"] as? Object).flatMap(Finish.init))
  }

  /// An end that was seen once stays, also when a later look does not see it.
  func after(_ earlier: ThreadReading?) -> ThreadReading { ThreadReading(state, finish: finish ?? earlier?.finish) }
}

/// The mark of a thread in a list. A thread without one is quiet, and the person saw its last answer.
enum ThreadMark: Equatable {
  case needsYou, working, unread

  @MainActor var word: String {
    switch self {
    case .needsYou: AgentState.needsYou.word
    case .working: "Working"
    case .unread: "Unread"
    }
  }
}

/// A change that a person who is not looking hears of.
enum ThreadNews: Equatable {
  case needsYou, finished, failed

  @MainActor var word: String {
    switch self {
    case .needsYou: AgentState.needsYou.word
    case .finished: "Finished"
    case .failed: "Failed"
    }
  }
}

/// The last readings of the listed threads, and up to which event the person saw each of them.
struct ThreadStates {
  private(set) var readings = [Destination: ThreadReading]()
  /// By thread key. A thread without an entry was never looked at.
  private(set) var seen: [String: Int]
  /// The last state that could be read, and the event up to which the thread is known.
  private struct Known { let state: ThreadReading.State, through: Int }
  private var known = [Destination: Known]()

  init(seen: [String: Int] = [:]) { self.seen = seen }

  static func key(_ thread: Destination) -> String { thread.sessionKey(for: thread.run) }

  /// Journal listings report the default folder separately. Verify it with RecordedThread.isSame before use.
  static func listingKey(_ thread: Destination) -> String { thread.workspace + "\n" + thread.run }

  static func unique(_ routes: [Destination]) -> [Destination] {
    var seen = Set<String>()
    return routes.filter { seen.insert(key($0)).inserted }
  }

  /// NEWER readings. Threads outside LISTED have left the list. The open thread shows its own state, so a reading of
  /// it that was asked for before it opened is old.
  mutating func take(
    _ newer: [Destination: ThreadReading], listed: Set<Destination>, open: Destination?
  ) -> [Destination: ThreadNews] {
    var news = [Destination: ThreadNews]()
    for (thread, reading) in newer where thread != open {
      news[thread] = change(thread, reading, through: 0)
      readings[thread] = reading.after(readings[thread])
      // What a thread did before it was first looked at is not news.
      let key = Self.key(thread)
      if reading.state != .unreadable, seen[key] == nil { seen[key] = reading.finish?.seq ?? 0 }
    }
    readings = readings.filter { listed.contains($0.key) }
    known = known.filter { listed.contains($0.key) }
    let keys = Set(listed.map(Self.key))
    seen = seen.filter { keys.contains($0.key) }
    return news
  }

  /// The open THREAD, shown up to the event CURSOR.
  mutating func show(_ thread: Destination, _ reading: ThreadReading, through cursor: Int) -> ThreadNews? {
    let news = change(thread, reading, through: cursor)
    readings[thread] = reading.after(readings[thread])
    saw(thread, through: cursor)
    return news
  }

  /// The first look at a thread is no news, and an unreadable one says nothing.
  private mutating func change(_ thread: Destination, _ reading: ThreadReading, through cursor: Int) -> ThreadNews? {
    guard reading.state != .unreadable else { return nil }
    let before = known[thread]
    known[thread] = Known(state: reading.state, through: max(before?.through ?? 0, cursor, reading.finish?.seq ?? 0))
    guard let before else { return nil }
    switch reading.state {
    case .needsYou: return before.state == .needsYou ? nil : .needsYou
    case .working, .unreadable: return nil
    case .quiet:
      guard let finish = reading.finish, finish.seq > before.through else { return nil }
      switch finish.outcome {
      case .completed: return .finished
      case .failed: return .failed
      case .other: return nil
      }
    }
  }

  /// The person opened THREAD, or sees it up to the event CURSOR.
  mutating func saw(_ thread: Destination, through cursor: Int? = nil) {
    let key = Self.key(thread)
    guard let last = [seen[key], cursor, readings[thread]?.finish?.seq].compactMap({ $0 }).max() else { return }
    seen[key] = last
  }

  /// The last answer in THREAD is new again. False: it has none.
  mutating func unsee(_ thread: Destination) -> Bool {
    guard let finish = readings[thread]?.finish else { return false }
    seen[Self.key(thread)] = finish.seq - 1
    return true
  }

  func mark(_ thread: Destination) -> ThreadMark? {
    guard let reading = readings[thread] else { return nil }
    switch reading.state {
    case .needsYou: return .needsYou
    case .working: return .working
    case .quiet, .unreadable:
      guard let finish = reading.finish, let last = seen[Self.key(thread)], finish.seq > last else { return nil }
      return .unread
    }
  }

  var marks: [Destination: ThreadMark] {
    readings.keys.reduce(into: [:]) { $0[$1] = mark($1) }
  }
}

/// Looks at the threads that are not open, one look after the other, and keeps what the person saw.
@MainActor
final class ThreadWatch {
  struct Place {
    let open: Destination?
    /// The threads that have a row now.
    let shown: [Destination]
    let listed: [Destination]
  }
  typealias Request = (Destination, Object) async throws -> Object

  static let action = "desktop-thread-states"
  static let pause = Duration.seconds(5)
  /// `thread_states_max` in `limits.toml`.
  static let most = 64
  private static let store = "threadSeen"
  private static let log = Logger(subsystem: "dev.synth.sideangel", category: "threads")

  private(set) var states = ThreadStates(
    seen: Setup.allowsPins ? UserDefaults.standard.dictionary(forKey: store) as? [String: Int] ?? [:] : [:])
  private let place: () -> Place
  private let request: Request
  private let changed: () -> Void
  private let news: (Destination, ThreadNews) -> Void
  private var task: Task<Void, Never>?
  /// The last failure in the log. It stands there once and not every five seconds.
  private var logged: String?

  /// REQUEST asks the client of the given thread.
  init(place: @escaping () -> Place, request: @escaping Request, changed: @escaping () -> Void,
       news: @escaping (Destination, ThreadNews) -> Void) {
    (self.place, self.request, self.changed, self.news) = (place, request, changed, news)
  }

  func start() {
    guard task == nil else { return }
    task = Task { [weak self] in
      while !Task.isCancelled {
        await self?.look()
        do { try await Task.sleep(for: Self.pause) } catch { return }  // Only a stop ends the pause early.
      }
    }
  }

  func stop() {
    task?.cancel()
    task = nil
  }

  func look() async {
    let place = place()
    let asked = place.shown.filter { $0 != place.open && $0.port == nil }
    var readings = [Destination: ThreadReading]()
    for start in stride(from: 0, to: asked.count, by: Self.most) {
      let part = Array(asked[start..<min(start + Self.most, asked.count)])
      for (thread, reading) in zip(part, await read(part)) { readings[thread] = reading }
    }
    guard !Task.isCancelled else { return }
    let now = self.place()
    for (thread, news) in update({ $0.take(readings, listed: Set(now.listed), open: now.open) }) {
      self.news(thread, news)
    }
  }

  /// FRAME is what the open THREAD shows.
  func show(_ thread: Destination, frame: Object) {
    guard let cursor = frame["cursor"] as? Int else { return }
    let reading = ThreadReading(frame: frame)
    if let news = update({ $0.show(thread, reading, through: cursor) }) { self.news(thread, news) }
  }

  func opened(_ thread: Destination) { update { $0.saw(thread) } }

  /// The person says whether THREAD has an answer they did not see. False: it has no answer.
  func set(unread: Bool, _ thread: Destination) -> Bool {
    update { states in
      if unread { return states.unsee(thread) }
      states.saw(thread)
      return true
    }
  }

  /// The person asked the app to forget its threads.
  func forget() {
    states = ThreadStates()
    UserDefaults.standard.removeObject(forKey: Self.store)
  }

  /// A part that is not answered leaves the state of its threads unknown.
  private func read(_ threads: [Destination]) async -> [ThreadReading] {
    let rows = threads.map { thread -> Object in
      var row: Object = ["workspace": thread.workspace, "run": thread.run]
      if let state = thread.state { row["state"] = state }
      return row
    }
    do {
      let reply = try await request(threads[0], ["threads": rows])
      let readings = (reply["threads"] as? [Object] ?? []).compactMap(ThreadReading.init)
      guard readings.count == threads.count else { throw Refusal("invalid_response") }
      logged = nil
      return readings
    } catch {
      let cause = String(describing: error)
      if cause != logged { Self.log.error("thread states not read: \(cause)") }
      logged = cause
      return threads.map { _ in ThreadReading(.unreadable) }
    }
  }

  private func update<News>(_ change: (inout ThreadStates) -> News) -> News {
    let (marks, seen) = (states.marks, states.seen)
    let news = change(&states)
    if states.seen != seen, Setup.allowsPins { UserDefaults.standard.set(states.seen, forKey: Self.store) }
    if states.marks != marks { changed() }
    return news
  }
}

/// The client process that reads the threads while no thread is open. It starts no runtime.
@MainActor
final class ThreadReader {
  private var client: Runtime?

  func request(_ thread: Destination, _ action: String, _ arguments: Object) async throws -> Object {
    let asked = client ?? Runtime(thread)
    client = asked
    do {
      return try await asked.request(action, arguments)
    } catch {
      asked.close()
      if client === asked { client = nil }
      throw error
    }
  }

  func close() {
    client?.close()
    client = nil
  }
}

/// A thread has an answer that the person has not seen.
@MainActor
final class UnreadDot: NSView {
  static let side: CGFloat = 7

  init() {
    super.init(frame: NSRect(x: 0, y: 0, width: Self.side, height: Self.side))
    setAccessibilityElement(true)
    setAccessibilityRole(.image)
    setAccessibilityLabel(ThreadMark.unread.word)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    StateTone.accent.color.setFill()
    NSBezierPath(ovalIn: bounds).fill()
  }
}
