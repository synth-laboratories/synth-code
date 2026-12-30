import Foundation
import OSLog

/// What the bridge says of the threads in the journals (`companion/recorded_threads.py`).
struct ThreadListing {
  enum State: String { case read, noJournal = "no_journal", unreadable }
  struct Row: Equatable {
    let run: String
    /// What the person wrote first. The title is made of it.
    let opening: String
    let at: Date
    /// The same time as the journal has it.
    let written: String
  }

  let state: State
  let rows: [Row]
  /// Where a change shows that there is something new. `nil`: the project's folder is gone.
  let folder: String?
  /// Older threads were left out.
  let more: Bool

  init?(_ reply: Object) {
    guard let word = reply["state"] as? String, let state = State(rawValue: word),
      let sent = reply["threads"] as? [Object] else { return nil }
    let rows = sent.compactMap(Row.init)
    guard rows.count == sent.count, let more = reply["more"] as? Bool else { return nil }
    (self.state, self.rows, folder, self.more) = (state, rows, reply["folder"] as? String, more)
  }
}

extension ThreadListing.Row {
  /// The journal writes its times in UTC with milliseconds.
  private static let time = Date.ISO8601FormatStyle(includingFractionalSeconds: true)

  init?(_ row: Object) {
    guard let run = row["run"] as? String, !run.isEmpty, let opening = row["opening"] as? String,
      let word = row["at"] as? String, let at = try? Self.time.parse(word) else { return nil }
    (self.run, self.opening, self.at, written) = (run, opening, at, word)
  }
}

/// Whose threads are asked for.
enum ThreadPlace: Hashable {
  case project(String)
  /// The conversations without a project. Each has a folder of its own below this one.
  case conversations(String)

  var folder: String {
    switch self { case .project(let folder), .conversations(let folder): folder }
  }

  var arguments: Object {
    switch self {
    case .project(let folder): ["workspace": folder]
    case .conversations: ["workspace": NSNull()]
    }
  }

  func workspace(of run: String) -> String {
    switch self {
    case .project(let folder): folder
    case .conversations(let root): URL(fileURLWithPath: root).appendingPathComponent(run).resolvingSymlinksInPath().path
    }
  }
}

/// What a list of threads does not show.
enum ThreadRest: Equatable {
  case none, older
  /// A journal could not be read, or not in time.
  case unread

  var word: String? {
    switch self {
    case .none: nil
    case .older: "Older threads"
    case .unread: "Some threads not read"
    }
  }
}

/// The row below a list of threads that was cut.
enum OlderThreads: Equatable {
  /// The list is whole.
  case none
  case there, loading
  /// The last try failed. The row can be chosen again.
  case unread

  var word: String? {
    guard self != .none, let name = ThreadRest.older.word else { return nil }
    return switch self {
    case .none, .there: name
    case .loading: name + " · Loading"
    case .unread: name + " · Not read"
    }
  }
}

struct RecordedThread: Equatable {
  let destination: Destination
  let opening: String
  let at: Date
  private let written: String
  /// The state folder that belongs to the workspace, where a route may name it.
  let folder: String?

  /// CLIENT is the one that this app holds.
  init(_ row: ThreadListing.Row, of place: ThreadPlace, folder: String?, client: (path: String, digest: String)) {
    destination = Destination(workspace: place.workspace(of: row.run), state: nil, run: row.run,
                              executable: client.path, digest: client.digest, port: nil)
    // Every conversation has a state folder of its own, which the listing does not name.
    let own: String? = if case .project = place { folder } else { nil }
    (opening, at, written, self.folder) = (row.opening, row.at, row.written, own)
  }

  /// Names the last one of a list that was cut.
  var mark: Object { ["at": written, "run": destination.run] }

  /// The order of the bridge: the newest first.
  static func precedes(_ one: Self, _ other: Self) -> Bool {
    one.at == other.at ? one.destination.run < other.destination.run : one.at > other.at
  }

  /// ROUTE is this thread, whether it names the state folder or leaves it out, and whichever client it holds.
  func isSame(as route: Destination) -> Bool {
    guard route.workspace == destination.workspace, route.run == destination.run else { return false }
    guard let state = route.state else { return true }
    return folder.map { Self.resolved($0) == Self.resolved(state) } ?? false
  }

  fileprivate static func resolved(_ path: String) -> String { URL(fileURLWithPath: path).resolvingSymlinksInPath().path }
}

/// The titles that the person gave to threads. The journals do not have them.
struct GivenTitles {
  let settings: UserDefaults
  private static let store = "threadLabels"

  /// A default journal uses a folder and run. An explicit journal uses its private storage key.
  private var all: [String: String] { settings.object(forKey: Self.store) as? [String: String] ?? [:] }

  private static func parts(_ key: String) -> (workspace: String, run: String)? {
    key.lastIndex(of: "\n").map { (String(key[..<$0]), String(key[key.index(after: $0)...])) }
  }

  private static func key(of route: Destination) -> String {
    if route.state != nil { return ThreadStates.key(route) }
    return RecordedThread.resolved(route.workspace) + "\n" + route.run
  }

  /// Earlier versions kept a folder as it was opened, also when that was a symbolic link.
  private static func names(_ key: String, _ route: Destination) -> Bool {
    if route.state != nil { return key == Self.key(of: route) }
    guard let (workspace, run) = parts(key), run == route.run else { return false }
    return RecordedThread.resolved(workspace) == RecordedThread.resolved(route.workspace)
  }

  func title(of route: Destination) -> String? {
    let all = all
    if let title = all[Self.key(of: route)] { return title }
    return all.keys.sorted().first { Self.names($0, route) }.flatMap { all[$0] }
  }

  /// An empty TITLE takes the thread's title away. The titles of all other threads stay, shown in a list or not.
  func name(_ route: Destination, _ title: String) {
    var titles = all.filter { !Self.names($0.key, route) }
    titles[Self.key(of: route)] = title.isEmpty ? nil : title
    settings.set(titles, forKey: Self.store)
  }

  /// The runs of PLACE with WORDS in their title.
  func runs(_ words: String, in place: ThreadPlace) -> [String] {
    Set(all.compactMap { key, title -> String? in
      guard title.localizedCaseInsensitiveContains(words), let (workspace, run) = Self.parts(key)
      else { return nil }
      return place.workspace(of: run) == RecordedThread.resolved(workspace) ? run : nil
    }).sorted()
  }

  func forgetAll() { settings.removeObject(forKey: Self.store) }
}

/// The threads that the person took out of the list. The journals still hold them.
struct ThreadsTakenOut: Equatable {
  /// By thread key. Such a thread comes back when the person opens it.
  private(set) var threads: [String]
  /// The person asked the app to forget. A thread comes back with what is written in it later.
  private(set) var forgotten: Date?

  private static let most = 256

  init(threads: [String] = [], forgotten: Date? = nil) { (self.threads, self.forgotten) = (threads, forgotten) }

  mutating func takeOut(_ thread: Destination) {
    let key = ThreadStates.listingKey(thread)
    threads = Array(([key] + threads.filter { $0 != key }).prefix(Self.most))
  }

  mutating func opened(_ thread: Destination) { threads.removeAll { $0 == ThreadStates.listingKey(thread) } }

  mutating func forgetAll(at now: Date) { (threads, forgotten) = ([], now) }

  func hides(_ thread: RecordedThread) -> Bool {
    threads.contains(ThreadStates.listingKey(thread.destination)) || forgotten.map { thread.at <= $0 } ?? false
  }
}

/// The threads of the open project, or the conversations without one, beside the ones that the app knows by itself.
struct RecordedThreads: Equatable {
  /// `nil`: this launch shows none.
  let place: ThreadPlace?
  private(set) var threads = [RecordedThread]()
  private(set) var more = false
  /// How the load of the older ones goes.
  private var load = Load.rests

  private enum Load { case rests, runs, failed }

  init(of place: ThreadPlace?) { self.place = place }

  /// The newest threads. The older ones that are there already stay, unless the listing reaches the end.
  mutating func take(_ listing: ThreadListing, client: (path: String, digest: String)) {
    guard let place else { return }
    let read = listing.rows.map { RecordedThread($0, of: place, folder: listing.folder, client: client) }
    let runs = Set(listing.rows.map(\.run)), kept = threads.filter { !runs.contains($0.destination.run) }
    switch listing.state {
    // A look that could not read everything takes no row back.
    case .unreadable:
      if kept.isEmpty { more = listing.more }
      threads = (read + kept).sorted(by: RecordedThread.precedes)
    case .read, .noJournal:
      let older = listing.more ? kept.filter { thread in read.last.map { thread.at <= $0.at } ?? true } : []
      more = listing.more && (older.isEmpty || more)
      threads = read + older
    }
  }

  /// What is below the last thread.
  var older: OlderThreads {
    guard more else { return .none }
    return switch load {
    case .rests: .there
    case .runs: .loading
    case .failed: .unread
    }
  }

  mutating func beginLoad() { load = .runs }

  /// The list changed at its end meanwhile, so an answer has no place in it.
  mutating func endLoad() { load = .rests }

  mutating func failLoad() { load = .failed }

  /// The threads after the last one that is there.
  mutating func takeOlder(_ listing: ThreadListing, client: (path: String, digest: String)) {
    guard let place else { return }
    let runs = Set(threads.map(\.destination.run))
    threads += listing.rows.filter { !runs.contains($0.run) }
      .map { RecordedThread($0, of: place, folder: listing.folder, client: client) }
    if listing.state == .unreadable { return load = .failed }
    (more, load) = (listing.more, .rests)
  }

  /// The threads that LISTED does not have.
  func missing(from listed: [Destination], out: ThreadsTakenOut) -> [Destination] {
    threads.filter { thread in !out.hides(thread) && !listed.contains(where: thread.isSame) }
      .map(\.destination)
  }

  func opening(of route: Destination) -> String? {
    threads.first { $0.isSame(as: route) && !$0.opening.isEmpty }?.opening
  }
}

/// The threads with some words in their opening, of the open project and without one.
struct FoundThreads: Equatable {
  var threads = [RecordedThread]()
  var rest = ThreadRest.none
}

/// Asks for the recorded threads when a project opens and when its journal grew, and keeps what the person took out.
@MainActor
final class RecordedThreadWatch {
  /// The thread names the client that is asked, where no thread is open.
  typealias Request = @MainActor (Destination, Object) async throws -> Object
  static let action = "desktop-recorded-threads"

  /// Between two looks at the times of the files.
  static let pause = Duration.seconds(5)
  /// A journal that grows all the time is read this often, and one that rests this seldom.
  static let soonest: TimeInterval = 15, latest: TimeInterval = 300
  /// The bridge takes no more to look for.
  private static let mostWords = 256, mostTitled = 64
  private static let outStore = "threadsTakenOut", forgottenStore = "threadsForgotten"
  private static let log = Logger(subsystem: "dev.synth.sideangel", category: "threads")

  private struct Asked {
    let at: Date
    let folder: String?
    let changes: [Date?]
  }

  private(set) var recorded = RecordedThreads(of: nil)
  private(set) var out: ThreadsTakenOut
  /// The last search. Its threads keep their titles while one of them opens.
  private var found = FoundThreads()
  private let project: () -> String?
  private let client: () throws -> URL?
  private let request: Request
  private let changed: () -> Void
  private let now: () -> Date
  private let settings: UserDefaults
  let titles: GivenTitles
  /// The last question for the threads of the place in `recorded`.
  private var asked: Asked?
  private var task: Task<Void, Never>?
  private var looking = false, again = false
  /// The last failure in the log. It stands there once and not at every look.
  private var logged: String?

  /// PROJECT is the folder of the open project. CLIENT is the one that this app holds.
  init(project: @escaping () -> String?, client: @escaping () throws -> URL?, request: @escaping Request,
       settings: UserDefaults = .standard, now: @escaping () -> Date = Date.init, changed: @escaping () -> Void) {
    (self.project, self.client, self.request, self.now, self.changed) = (project, client, request, now, changed)
    self.settings = settings
    titles = GivenTitles(settings: settings)
    out = ThreadsTakenOut(threads: settings.object(forKey: Self.outStore) as? [String] ?? [],
                          forgotten: settings.object(forKey: Self.forgottenStore) as? Date)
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

  /// A project opened: its threads come now and not after the pause.
  func projectChanged() {
    guard task != nil else { return }
    Task { await look() }
  }

  /// A launch that keeps no history of its own shows none of others either.
  private var openPlace: ThreadPlace? {
    guard Setup.allowsPins else { return nil }
    let conversations = conversations
    guard let folder = project().map({ URL(fileURLWithPath: $0).resolvingSymlinksInPath().path }) else {
      return conversations
    }
    // The folder of a conversation is no project.
    return conversations.map { folder.hasPrefix($0.folder + "/") } == true ? conversations : .project(folder)
  }

  private var conversations: ThreadPlace? {
    Destination.conversations.map { .conversations($0.resolvingSymlinksInPath().path) }
  }

  func missing(from listed: [Destination]) -> [Destination] {
    recorded.place == openPlace ? recorded.missing(from: listed, out: out) : []
  }

  var older: OlderThreads { recorded.place == openPlace ? recorded.older : .none }

  func opening(of route: Destination) -> String? {
    guard Setup.allowsPins else { return nil }
    return recorded.opening(of: route) ?? found.threads.first { $0.isSame(as: route) && !$0.opening.isEmpty }?.opening
  }

  func look() async {
    guard !looking else { return again = true }
    looking = true
    defer { looking = false }
    repeat {
      again = false
      await round()
    } while again && !Task.isCancelled
  }

  private func round() async {
    let place = openPlace
    if place != recorded.place {
      asked = nil
      tell(RecordedThreads(of: place))
    }
    if let place, isDue(place) { await ask(place) }
  }

  private func tell(_ newer: RecordedThreads) {
    let before = recorded
    recorded = newer
    if (newer.threads, newer.older) != (before.threads, before.older) { changed() }
  }

  private func isDue(_ place: ThreadPlace) -> Bool {
    guard Self.exists(place) else { return false }
    guard let asked else { return true }
    let passed = now().timeIntervalSince(asked.at)
    return passed >= Self.latest || passed >= Self.soonest && Self.changes(in: asked.folder) != asked.changes
  }

  /// Names the client that is asked about FOLDER, where no thread is open.
  static func reader(of folder: String, client: URL?) throws -> Destination? {
    guard let client else { return nil }
    return Destination(workspace: folder, state: nil, run: "main", executable: client.path,
                       digest: try Destination.executableDigest(client.path), port: nil)
  }

  /// Without that folder there never was a conversation.
  private static func exists(_ place: ThreadPlace) -> Bool {
    if case .conversations(let root) = place { return FileManager.default.fileExists(atPath: root) }
    return true
  }

  private func ask(_ place: ThreadPlace) async {
    let began = now(), folder = asked?.folder
    let changes = Self.changes(in: folder)
    let answer = await listing(of: place)
    // Meanwhile another project may have opened, or the person asked the app to forget.
    guard !Task.isCancelled, openPlace == place, recorded.place == place else { return }
    guard let (listing, client) = answer else {
      return asked = Asked(at: began, folder: folder, changes: changes)
    }
    var newer = recorded
    newer.take(listing, client: client)
    asked = Asked(at: began, folder: listing.folder,
                  changes: listing.folder == folder ? changes : Self.changes(in: listing.folder))
    tell(newer)
  }

  /// `nil`: no answer. The log has the cause.
  private func listing(of place: ThreadPlace, _ more: Object = [:]) async
    -> (ThreadListing, (path: String, digest: String))? {
    do {
      guard let asking = try Self.reader(of: place.folder, client: client()) else { return nil }
      let reply = try await request(asking, place.arguments.merging(more) { $1 })
      guard let listing = ThreadListing(reply) else { throw Refusal("invalid_response") }
      logged = nil
      return (listing, (asking.executable, asking.digest))
    } catch {
      let cause = String(describing: error)
      if cause != logged { Self.log.error("recorded threads not read: \(cause)") }
      logged = cause
      return nil
    }
  }

  /// The next threads after the last one of the list.
  func loadOlder() async {
    guard older != .none, older != .loading, let place = recorded.place, let last = recorded.threads.last
    else { return }
    var newer = recorded
    newer.beginLoad()
    tell(newer)
    let answer = await listing(of: place, ["older": last.mark])
    guard recorded.place == place else { return }
    newer = recorded
    if recorded.threads.last?.destination != last.destination { newer.endLoad() }
    else if let (listing, client) = answer { newer.takeOlder(listing, client: client) }
    else { newer.failLoad() }
    tell(newer)
  }

  /// The threads with WORDS in their opening or title, newest first.
  /// Those of the open project come before the conversations without one.
  func find(_ words: String) async -> FoundThreads {
    let words = String(words.prefix(Self.mostWords)), open = openPlace
    guard open != nil else { return FoundThreads() }
    var result = FoundThreads()
    var places = [open, conversations].compactMap { $0 }
    if places.count == 2, places[0] == places[1] { places.removeLast() }
    for place in places where Self.exists(place) {
      let asking: Object = ["find": words, "titled": Array(titles.runs(words, in: place).prefix(Self.mostTitled))]
      guard let (listing, client) = await listing(of: place, asking) else {
        result.rest = .unread
        continue
      }
      result.threads += listing.rows.map { RecordedThread($0, of: place, folder: listing.folder, client: client) }
        .filter { !out.hides($0) }
      if listing.state == .unreadable { result.rest = .unread }
      else if listing.more, result.rest == .none { result.rest = .older }
    }
    guard !Task.isCancelled, openPlace == open else { return FoundThreads() }
    found = result
    return result
  }

  private static func changes(in folder: String?) -> [Date?] {
    guard let folder else { return [] }
    return ["journal.sqlite", "journal.sqlite-wal"].map {
      (try? FileManager.default.attributesOfItem(atPath: folder + "/" + $0))?[.modificationDate] as? Date
    }
  }

  /// Only a proven alias of a default listing may suppress or restore that listing.
  private func isListed(_ thread: Destination) -> Bool {
    thread.state == nil || recorded.threads.contains(where: { $0.isSame(as: thread) })
      || found.threads.contains(where: { $0.isSame(as: thread) })
  }

  func takeOut(_ thread: Destination) {
    if isListed(thread) { keep { $0.takeOut(thread) } }
  }

  func opened(_ thread: Destination) {
    if isListed(thread) { keep { $0.opened(thread) } }
  }

  /// The person turned the memory of the app off or on. What the journals held until now stays out.
  func forget() {
    (recorded, asked) = (RecordedThreads(of: nil), nil)
    found = FoundThreads()
    keep { $0.forgetAll(at: now()) }
  }

  private func keep(_ change: (inout ThreadsTakenOut) -> Void) {
    let before = out
    change(&out)
    guard out != before, Setup.historyEditable else { return }
    settings.set(out.threads, forKey: Self.outStore)
    settings.set(out.forgotten, forKey: Self.forgottenStore)
  }
}
