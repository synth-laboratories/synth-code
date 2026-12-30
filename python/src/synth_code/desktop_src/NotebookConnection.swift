// SUB-1144. One coding run's notebook access, as the owner store reports it.
import Foundation

enum NotebookShareKind: String, CaseIterable {
  case block, page, pages, view

  var label: String {
    switch self {
    case .block: return "Block"
    case .page: return "Page"
    case .pages: return "Pages"
    case .view: return "View"
    }
  }
}

enum NotebookRunAccess: String, CaseIterable {
  case read, propose

  var label: String { self == .read ? "Read" : "Read and propose" }
}

enum NotebookShareTime: Int, CaseIterable {
  case quarterHour = 900, hour = 3600, fourHours = 14400, day = 86400

  var label: String {
    switch self {
    case .quarterHour: return "15 minutes"
    case .hour: return "1 hour"
    case .fourHours: return "4 hours"
    case .day: return "1 day"
    }
  }
}

/// Core lists a turn's servers once, as the turn starts.
enum NotebookAvailability: String {
  case now
  case nextTurn = "next_turn"
}

enum NotebookConnectionEnd: String {
  case expired, revoked, replaced, disconnected
  case otherFolder = "other_folder"

  var label: String { self == .otherFolder ? "Other folder" : rawValue.capitalized }
}

struct NotebookShare: Equatable {
  let kind: NotebookShareKind
  let ids: [String]

  init(kind: NotebookShareKind, ids: [String]) {
    self.kind = kind
    self.ids = ids
  }

  init(wire: Any?) throws {
    guard let row = wire as? Object, let kind = (row["kind"] as? String).flatMap(NotebookShareKind.init),
      let ids = row["ids"] as? [String], !ids.isEmpty
    else { throw NotebookConnectionStatus.malformed }
    self.init(kind: kind, ids: ids)
  }

  var wire: Object { ["kind": kind.rawValue, "ids": ids] }
}

/// What Connect would add to the workspace, returned unchanged as proof of what was shown.
struct NotebookSetup: Equatable {
  let file: String
  let adds: String
  let createsFile: Bool
  let trusts: Bool

  init(wire: Any?) throws {
    guard let row = wire as? Object, let file = row["file"] as? String, let adds = row["adds"] as? String,
      let createsFile = row["creates_file"] as? Bool, let trusts = row["trusts"] as? Bool
    else { throw NotebookConnectionStatus.malformed }
    self.file = file
    self.adds = adds
    self.createsFile = createsFile
    self.trusts = trusts
  }

  var wire: Object { ["file": file, "adds": adds, "creates_file": createsFile, "trusts": trusts] }

  /// What Connect writes, in plain words. Empty when it writes nothing.
  var changes: [String] {
    [adds.isEmpty ? nil : createsFile ? "New settings file in the workspace" : "Entry in the workspace settings file",
     trusts ? "Trust in the notebook server" : nil].compactMap { $0 }
  }

  /// The same exactly as it is written.
  var details: [String] {
    [adds.isEmpty ? nil : file + (createsFile ? " · New file" : ""), trusts ? "Trusts synth-notebook" : nil,
     adds.isEmpty ? nil : adds.trimmingCharacters(in: .newlines)].compactMap { $0 }
  }
}

struct NotebookRunConnection: Equatable {
  enum State: Equatable {
    case active(until: Date, items: Int, available: NotebookAvailability)
    case ended(NotebookConnectionEnd)
  }

  let id: String
  let share: NotebookShare
  let names: [String]
  let access: NotebookRunAccess
  let changed: Bool
  let calls: Int
  let state: State
}

struct NotebookConnectionStatus: Equatable {
  static let malformed = Refusal("invalid_notebook_status")

  /// Where this run's notebook access is, by what the owner store and the workspace both say.
  enum Place: Equatable {
    case none
    case here(NotebookRunConnection)
    case otherNotebook
  }

  let setup: NotebookSetup
  let place: Place
  let canDisconnect: Bool

  init(reply: Object) throws {
    let held = reply["held"] as? String
    guard held != nil || reply["held"] is NSNull else { throw Self.malformed }
    setup = try NotebookSetup(wire: reply["setup"])
    canDisconnect = held != nil
    if let row = reply["connection"] as? Object {
      let connection = try Self.connection(row, available: reply["available"])
      // An ended connection here says nothing about one the run still holds elsewhere.
      place = held == nil || held == connection.id ? .here(connection) : .otherNotebook
    } else {
      guard reply["connection"] is NSNull else { throw Self.malformed }
      place = held == nil ? .none : .otherNotebook
    }
  }

  private static func connection(_ row: Object, available: Any?) throws -> NotebookRunConnection {
    guard let id = row["connection_id"] as? String, let names = row["names"] as? [String],
      let access = (row["access"] as? String).flatMap(NotebookRunAccess.init),
      let changed = row["changed"] as? Bool, let calls = row["call_count"] as? Int,
      let word = row["state"] as? String
    else { throw malformed }
    let state: NotebookRunConnection.State
    if word == "active" {
      guard let until = row["expires"] as? Double, let items = row["targets"] as? Int,
        let when = (available as? String).flatMap(NotebookAvailability.init)
      else { throw malformed }
      state = .active(until: Date(timeIntervalSince1970: until), items: items, available: when)
    } else {
      guard let end = NotebookConnectionEnd(rawValue: word) else { throw malformed }
      state = .ended(end)
    }
    return NotebookRunConnection(id: id, share: try NotebookShare(wire: row["share"]), names: names,
      access: access, changed: changed, calls: calls, state: state)
  }
}

/// Everything that can be shared, read at one notebook revision. Connect sends that revision back.
struct NotebookCatalog: Equatable {
  struct Entry: Equatable {
    let id: String
    let name: String
    let items: Int
    /// The files that go with a page, a view or a tool.
    var files: [String] = []
  }

  let revision: String
  let blocks: [Entry]
  let pages: [Entry]
  let views: [Entry]

  /// A small tool an agent wrote is shared as a view is. One whose code or sources cannot be read is not offered.
  init(overview: Object, views listing: Object, widgets: Object, files shown: Object) throws {
    guard let revision = overview["revision"] as? String, let rows = overview["pages"] as? [Object],
      let found = listing["views"] as? [Object], let tools = widgets["widgets"] as? [Object],
      let files = shown["files"] as? [String: [String]], let sources = shown["views"] as? [String: [String]]
    else { throw NotebookConnectionStatus.malformed }
    var blocks = [Entry](), pages = [Entry]()
    for page in rows {
      guard let id = page["id"] as? String, let title = page["title"] as? String,
        let held = page["blocks"] as? [Object]
      else { throw NotebookConnectionStatus.malformed }
      guard let shown = files[id] else { throw NotebookConnectionStatus.malformed }
      pages.append(Entry(id: id, name: title, items: held.count, files: shown))
      for block in held {
        guard let id = block["id"] as? String, let text = block["text"] as? String
        else { throw NotebookConnectionStatus.malformed }
        blocks.append(Entry(id: id, name: text, items: 1))
      }
    }
    let readable = tools.filter { $0["widget_revision"] is String }
    let ids = Set(found.compactMap { $0["view_id"] as? String } + readable.compactMap { $0["widget_id"] as? String })
    self.revision = revision
    self.blocks = blocks
    self.pages = pages
    self.views = blocks.compactMap { block in
      guard ids.contains(block.id), let files = sources[block.id] else { return nil }
      return Entry(id: block.id, name: block.name, items: block.items, files: files)
    }
  }

  func entries(_ kind: NotebookShareKind) -> [Entry] {
    switch kind {
    case .block: return blocks
    case .page, .pages: return pages
    case .view: return views
    }
  }

  func chosen(_ share: NotebookShare) -> [Entry] {
    entries(share.kind).filter { share.ids.contains($0.id) }
  }

  /// The names the panel shows, and Connect sends back.
  func files(_ share: NotebookShare) -> [String] { Set(chosen(share).flatMap(\.files)).sorted() }
}

/// The chip's ways out: the attached run's companion, and the notebook worker.
@MainActor
struct NotebookConnectionPort {
  struct Notebook: Equatable {
    let owner: String
    let root: String
    let projectID: String
    let pageID: String?
    let blockID: String?
  }

  let notebook: () -> Notebook?
  let run: @MainActor (_ action: String, _ arguments: Object) async throws -> Object
  let studio: @MainActor (_ notebook: Notebook, _ action: String, _ params: Object) async throws -> Object
}

@MainActor
final class NotebookConnectionModel {
  enum Phase: Equatable {
    case unread
    case known(NotebookConnectionStatus)
    case unknown(code: String)
  }

  enum Action: Equatable {
    case read, connect, revoke, disconnect
  }

  private let port: NotebookConnectionPort
  private(set) var phase = Phase.unread
  private(set) var action: Action?
  private(set) var refusal: String?
  private(set) var catalog: NotebookCatalog?
  private(set) var kind = NotebookShareKind.page
  private var picked = [NotebookShareKind: [String]]()
  var access = NotebookRunAccess.read
  var time = NotebookShareTime.quarterHour
  var onChange: () -> Void = {}
  /// A reply for a run or notebook that is no longer shown is dropped.
  private var epoch = 0
  private enum Read { case status, choices }
  /// Asked for while another action was running.
  private var waiting: Read?

  init(port: NotebookConnectionPort) { self.port = port }

  var share: NotebookShare? {
    guard let catalog, let ids = picked[kind], !ids.isEmpty else { return nil }
    let share = NotebookShare(kind: kind, ids: ids)
    return catalog.chosen(share).count == ids.count ? share : nil
  }

  var canConnect: Bool {
    guard case .known = phase else { return false }
    return action == nil && share != nil
  }

  func reset() {
    epoch += 1
    phase = .unread
    action = nil
    waiting = nil
    refusal = nil
    catalog = nil
    picked = [:]
    kind = .page
    access = .read
    onChange()
  }

  func pick(_ kind: NotebookShareKind) {
    self.kind = kind
    onChange()
  }

  func pick(_ share: NotebookShare) {
    kind = share.kind
    picked[share.kind] = share.ids
    onChange()
  }

  func toggle(page id: String) {
    var ids = picked[.pages] ?? []
    if let index = ids.firstIndex(of: id) { ids.remove(at: index) } else { ids.append(id) }
    picked[.pages] = ids
    onChange()
  }

  func refresh() { read(.status) }

  /// Reads what can be shared as well, for a panel about to show it.
  func open() {
    refusal = nil
    read(.choices)
  }

  private func read(_ what: Read) {
    guard action == nil else {
      if waiting != .choices { waiting = what }
      return
    }
    perform(.read) { [weak self] notebook in
      if what == .choices { try await self?.readCatalog(notebook) }
    }
  }

  func connect() {
    guard canConnect, let share, let catalog, case .known(let status) = phase else { return }
    let wanted: Object = [
      "share": share.wire, "files": catalog.files(share), "access": access.rawValue, "revision": catalog.revision,
      "duration_seconds": time.rawValue, "setup": status.setup.wire,
    ]
    perform(.connect) { [port] notebook in
      _ = try await port.run("notebook-connect", Self.place(notebook).merging(wanted) { $1 })
    }
  }

  func revoke() {
    guard case .known(let status) = phase, case .here(let connection) = status.place else { return }
    perform(.revoke) { [port] notebook in
      _ = try await port.studio(notebook, "agent/revoke_connection", ["connection_id": connection.id])
    }
  }

  func disconnect() {
    perform(.disconnect) { [port] notebook in
      _ = try await port.run("notebook-disconnect", Self.place(notebook))
    }
  }

  private static func place(_ notebook: NotebookConnectionPort.Notebook) -> Object {
    ["owner": notebook.owner, "notes_root": notebook.root]
  }

  /// Every action ends by reading the state again, so a lost reply is never taken for an outcome.
  private func perform(
    _ next: Action, _ work: @escaping (NotebookConnectionPort.Notebook) async throws -> Void
  ) {
    guard action == nil, let notebook = port.notebook() else { return }
    action = next
    if next != .read { refusal = nil }
    let mine = epoch
    onChange()
    Task { @MainActor in
      var failed: String?
      do { try await work(notebook) } catch { failed = Self.code(error) }
      let found: Phase
      do {
        found = .known(try NotebookConnectionStatus(
          reply: try await port.run("notebook-connection", Self.place(notebook))))
      } catch { found = .unknown(code: Self.code(error)) }
      guard mine == epoch else { return }
      if let failed { refusal = failed }
      phase = found
      action = nil
      // The notebook moved on between the panel opening and Connect: show it as it is now.
      if next == .connect, failed == "notebook_changed" { waiting = .choices }
      guard let what = waiting else { onChange(); return }
      waiting = nil
      self.read(what)
    }
  }

  private func readCatalog(_ notebook: NotebookConnectionPort.Notebook) async throws {
    let mine = epoch
    let overview = try await port.studio(notebook, "project/overview", [:])
    let views = try await port.studio(notebook, "views/list", [:])
    let widgets = try await port.studio(notebook, "widgets/list", [:])
    let files = try await port.studio(notebook, "agent/page_files", [:])
    let read = try NotebookCatalog(overview: overview, views: views, widgets: widgets, files: files)
    guard mine == epoch else { return }
    catalog = read
    let first: [NotebookShareKind: String?] = [
      .block: notebook.blockID, .page: notebook.pageID, .pages: notebook.pageID, .view: read.views.first?.id,
    ]
    for (kind, id) in first where picked[kind] == nil {
      if let id, read.entries(kind).contains(where: { $0.id == id }) { picked[kind] = [id] }
    }
  }

  private static func code(_ error: Error) -> String {
    switch error {
    case let refusal as Refusal: return refusal.code
    case let refusal as NotebookService.Refusal: return refusal.code
    default: return "notebook_connection_unconfirmed"
    }
  }
}
