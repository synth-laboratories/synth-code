import AppKit

/// The checkpoint cannot select an arbitrary directory or command. Matches are resolved
/// from the current profile's existing thread and project lists.
struct NotebookWindowBook {
  struct Instance: Codable, Hashable {
    let pid: Int32
    let started: Int64

    init(pid: Int32, started: Date) {
      self.pid = pid
      self.started = Int64((started.timeIntervalSince1970 * 1000).rounded())
    }

    @MainActor
    init?(_ application: NSRunningApplication) {
      guard let time = application.launchDate else { return nil }
      self.init(pid: application.processIdentifier, started: time)
    }
  }

  struct Content: Codable, Equatable {
    let account: String
    let thread: String?
    let project: String?
    let draft: Bool
    let running: Bool
    let waiting: Bool
    var draftPlace: String?

    var valid: Bool {
      func digest(_ key: String) -> Bool {
        key.utf8.count == 64 && key.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
      }
      return (account.isEmpty || digest(account)) && (thread != nil || project != nil)
        && thread.map(digest) != false && project.map(digest) != false && draftPlace.map(digest) != false
        && (draftPlace == nil || thread == nil || thread == draftPlace)
    }
  }

  struct Claim: Codable, Equatable {
    let id: UUID
    let since: Date
    var accepted: Instance?

    func valid(at date: Date) -> Bool { (0..<90).contains(date.timeIntervalSince(since)) }
  }

  struct Row: Codable, Equatable {
    let instance: Instance
    let content: Content
    let saved: Date
    var claim: Claim?
    // An invitation belongs to its source process. It is never a crashed window.
    var invitation: Bool?

    var status: String {
      var flags = [String]()
      if content.waiting { flags.append("Delivery unconfirmed") }
      else if content.draft { flags.append("Draft") }
      if content.running { flags.append("Active at checkpoint") }
      return flags.joined(separator: " · ")
    }
  }

  enum Failure: Error { case unreadable, changed, full }
  private struct Ledger: Codable {
    let version: Int
    var windows: [Row]
  }

  private let url: URL
  static let restoreLimit = 8
  private static let maximum = 128
  private static let maxBytes = 128 * 1024

  init(root: URL) {
    url = root.appendingPathComponent("window-checkpoints.json")
  }

  private func read() throws -> [Row] {
    guard FileManager.default.fileExists(atPath: url.path) else { return [] }
    let facts = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey, .isSymbolicLinkKey])
    guard facts.isRegularFile == true, facts.isSymbolicLink == false,
          let size = facts.fileSize, size <= Self.maxBytes else { throw Failure.unreadable }
    let ledger = try JSONDecoder().decode(Ledger.self, from: Data(contentsOf: url))
    let rows = ledger.windows
    let windows = rows.filter { $0.invitation != true }
    let tokens = rows.compactMap { $0.claim?.id }
    guard ledger.version == 1, rows.count <= Self.maximum, Set(tokens).count == tokens.count,
          Set(windows.map(\.instance)).count == windows.count,
          rows.allSatisfy({ $0.instance.pid > 0 && $0.content.valid &&
            ($0.invitation != true || ($0.claim != nil && $0.content.thread != nil))
          }) else { throw Failure.unreadable }
    return rows
  }

  func rows(for account: String) throws -> [Row] {
    try read().filter { $0.invitation != true && $0.content.account == account }.sorted { $0.saved > $1.saved }
  }

  func interrupted(account: String, live: Set<Instance>, now: Date = Date()) throws -> [Row] {
    let rows = try rows(for: account)
    let open = Set(live.compactMap { instance in rows.first { $0.instance == instance }?.content.thread })
    return rows.filter { row in
      !live.contains(row.instance) && row.claim?.valid(at: now) != true
        && row.content.thread.map(open.contains) != true
    }
  }

  private func change(_ transform: (inout [Row]) throws -> Void) throws {
    var error: NSError?
    var result: Result<Void, Error> = .failure(Failure.changed)
    NSFileCoordinator().coordinate(writingItemAt: url, options: .forReplacing, error: &error) { destination in
      result = Result {
        guard destination == url else { throw Failure.changed }
        var rows = try read()
        try transform(&rows)
        guard rows.count <= Self.maximum else { throw Failure.full }
        let data = try JSONEncoder().encode(Ledger(version: 1, windows: rows))
        guard data.count <= Self.maxBytes else { throw Failure.full }
        try VisualPanelFileIO.writeAtomically(data, to: url)
      }
    }
    if let error { throw error }
    try result.get()
  }

  func checkpoint(_ instance: Instance, content: Content, replacing token: UUID? = nil, now: Date = Date()) throws {
    guard content.valid else { throw Failure.changed }
    try change { rows in
      rows.removeAll { $0.invitation == true && $0.claim?.valid(at: now) != true }
      if let token {
        guard let old = rows.firstIndex(where: { $0.claim?.id == token && $0.claim?.valid(at: now) == true }),
              rows[old].claim?.accepted == instance,
              rows[old].content.account == content.account, rows[old].content.thread == content.thread,
              content.thread != nil || rows[old].content.project == content.project else { throw Failure.changed }
        rows.remove(at: old)
      }
      rows.removeAll { $0.invitation != true && $0.instance == instance }
      rows.append(Row(instance: instance, content: content, saved: now))
    }
  }

  /// The debounce for real drafts runs separately. A clean exit removes only this instance.
  func closed(_ instance: Instance) throws {
    try change { rows in rows.removeAll { $0.invitation != true && $0.instance == instance } }
  }

  func forget(account: String) throws {
    try change { rows in rows.removeAll { $0.content.account == account } }
  }

  /// A second recovery panel showing the same crashed windows cannot launch them again.
  func reserve(_ selected: [Row], account: String, live: Set<Instance>, now: Date = Date()) throws -> [UUID] {
    guard !selected.isEmpty, selected.count <= Self.restoreLimit else { throw Failure.changed }
    var requests = [UUID]()
    try change { rows in
      for row in selected {
        guard row.invitation != true, row.content.account == account, !live.contains(row.instance),
              row.claim?.valid(at: now) != true, let index = rows.firstIndex(of: row),
              !rows.contains(where: { other in
                other.content.account == account && other.content.thread != nil
                  && other.content.thread == row.content.thread
                  && ((other.invitation != true && live.contains(other.instance)) || other.claim?.valid(at: now) == true)
              }) else { throw Failure.changed }
        let id = UUID()
        rows[index].claim = Claim(id: id, since: now)
        requests.append(id)
      }
    }
    return requests
  }

  /// A new thread window gets an opaque ticket. Its arguments contain no route or account.
  func invite(_ source: Instance, account: String, thread: String, now: Date = Date()) throws -> UUID {
    let content = Content(account: account, thread: thread, project: nil, draft: false, running: false, waiting: false)
    guard content.valid else { throw Failure.changed }
    let token = UUID()
    try change { rows in
      rows.removeAll { $0.invitation == true && $0.claim?.valid(at: now) != true }
      guard !rows.contains(where: {
        $0.content.account == account && $0.content.thread == thread && $0.claim?.valid(at: now) == true
      }) else { throw Failure.changed }
      rows.append(Row(instance: source, content: content, saved: now,
                      claim: Claim(id: token, since: now), invitation: true))
    }
    return token
  }

  func accept(_ token: UUID, account: String, by instance: Instance, now: Date = Date()) throws -> Row? {
    var selected: Row?
    try change { rows in
      guard let index = rows.firstIndex(where: {
        $0.content.account == account && $0.claim?.id == token && $0.claim?.valid(at: now) == true
      }), rows[index].claim?.accepted == nil, rows[index].instance != instance else { return }
      rows[index].claim?.accepted = instance
      selected = rows[index]
    }
    return selected
  }

  func release(_ token: UUID, account: String) throws {
    try change { rows in
      if let index = rows.firstIndex(where: { $0.content.account == account && $0.claim?.id == token }) {
        if rows[index].invitation == true { rows.remove(at: index) }
        else { rows[index].claim = nil }
      }
    }
  }
}
