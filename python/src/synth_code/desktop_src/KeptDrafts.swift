import AppKit
import CryptoKit

extension Destination {
  /// Names the session through a new client and a restart, without saying which folder or run it is.
  var place: String {
    let name = [workspace, state ?? "", run].joined(separator: "\0")
    return SHA256.hash(data: Data(name.utf8)).map { String(format: "%02x", $0) }.joined()
  }
}

/// One value for each session, and one for the new thread that has no session yet.
struct PerSession<Value> {
  static var unopened: String { "new" }
  private(set) var values = [String: Value]()

  static func place(_ session: Destination?) -> String { session?.place ?? unopened }

  subscript(place place: String) -> Value? {
    get { values[place] }
    set { values[place] = newValue }
  }

  subscript(session: Destination?) -> Value? {
    get { values[Self.place(session)] }
    set { values[Self.place(session)] = newValue }
  }

  subscript(session: Destination?, default none: @autoclosure () -> Value) -> Value {
    get { values[Self.place(session)] ?? none() }
    set { values[Self.place(session)] = newValue }
  }

  @discardableResult
  mutating func removeValue(forKey session: Destination?) -> Value? { values.removeValue(forKey: Self.place(session)) }
  mutating func removeAll() { values.removeAll() }
}

/// What the unsent words of one account are, by session and field. The file has this form.
struct DraftBook: Codable, Equatable {
  struct Slot: Hashable {
    let place: String, field: Field
  }

  /// The field a draft stands in, and what the app has to know to send it once.
  enum Field: Hashable {
    case core, manager, agreed, agent(String), unsettled(String), pill(String), pillAgreed, pillRoute, seen

    private static let plain: [(Field, String)] = [
      (.core, "core"), (.manager, "manager"), (.agreed, "agreed"), (.pillAgreed, "pill-agreed"),
      (.pillRoute, "pill-route"), (.seen, "seen"),
    ]

    var name: String {
      switch self {
      case .agent(let id): return "agent:" + id
      case .unsettled(let id): return "unsettled:" + id
      case .pill(let route): return "pill:" + route
      default: return Self.plain.first { $0.0 == self }!.1
      }
    }

    init?(_ name: String) {
      if let known = Self.plain.first(where: { $0.1 == name }) { self = known.0; return }
      guard let colon = name.firstIndex(of: ":") else { return nil }
      let id = String(name[name.index(after: colon)...])
      switch name[..<colon] {
      case "agent": self = .agent(id)
      case "unsettled": self = .unsettled(id)
      case "pill": self = .pill(id)
      default: return nil
      }
    }

    /// Words a person wrote. The rest is only of use beside them.
    var isDraft: Bool {
      switch self {
      case .core, .manager, .agent, .pill: return true
      case .agreed, .unsettled, .pillAgreed, .pillRoute, .seen: return false
      }
    }
  }

  struct Entry: Codable, Equatable {
    var text = "", turn: String?, revision: String?, operation: String?, seq: Int?
  }

  private var entries = [String: [String: Entry]]()

  init() {}

  subscript(slot: Slot) -> Entry? {
    get { entries[slot.place]?[slot.field.name] }
    set {
      entries[slot.place, default: [:]][slot.field.name] = newValue
      if entries[slot.place]?.isEmpty == true { entries[slot.place] = nil }
    }
  }

  var isEmpty: Bool { entries.isEmpty }

  var slots: [Slot] {
    entries.flatMap { place, fields in
      fields.keys.compactMap { name in Field(name).map { Slot(place: place, field: $0) } }
    }
  }

  func hasDraft(at place: String) -> Bool {
    entries[place]?.contains { Field($0.key)?.isDraft == true && !$0.value.text.isEmpty } == true
  }

  /// Without the entries of sessions that have no draft.
  func trimmed() -> DraftBook {
    var kept = self
    kept.entries = entries.filter { hasDraft(at: $0.key) }
    return kept
  }

  /// This book with every change that was made between BEFORE and AFTER.
  func applying(from before: DraftBook, to after: DraftBook) -> DraftBook {
    var merged = self
    for slot in Set(before.slots).union(after.slots) where before[slot] != after[slot] { merged[slot] = after[slot] }
    return merged
  }
}

/// The file. Only this person can read it, and it is replaced as a whole.
struct DraftFile {
  private struct Contents: Codable {
    var version = 1
    var account = "", books = [String: DraftBook]()
  }

  private static let limit = 32 * 1024 * 1024
  let url: URL
  /// Where a file that cannot be read is put. It may still hold a person's words.
  private var aside: URL { url.deletingPathExtension().appendingPathExtension("unreadable.json") }

  static var standard: DraftFile? {
    FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
      .map { DraftFile(url: $0.appendingPathComponent("Synth Code/Drafts/drafts.json")) }
  }

  /// A file that cannot be read is put aside, and the app starts without drafts.
  private func contents() -> Contents {
    guard FileManager.default.fileExists(atPath: url.path) else { return Contents() }
    do {
      let size = try url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
      guard size <= Self.limit else { throw Refusal("draft_file_too_large") }
      let found = try JSONDecoder().decode(Contents.self, from: Data(contentsOf: url))
      guard found.version == 1 else { throw Refusal("draft_file_version") }
      return found
    } catch {
      try? FileManager.default.removeItem(at: aside)
      try? FileManager.default.moveItem(at: url, to: aside)
      NSLog("Synth Code drafts: file not readable, put aside: %@", String(describing: error))
      return Contents()
    }
  }

  func read() -> (account: String, book: DraftBook) {
    let found = contents()
    return (found.account, found.books[found.account] ?? DraftBook())
  }

  /// Removes every word that was kept. False when there were no drafts.
  func forget() -> Bool {
    try? FileManager.default.removeItem(at: aside)
    return (try? FileManager.default.removeItem(at: url)) != nil
  }

  func read(account: String) -> DraftBook { contents().books[account] ?? DraftBook() }

  /// Moves the words kept under FORMER to ACCOUNT. What still stands under FORMER is the newer of two.
  func move(_ former: String, to account: String) throws {
    var found = contents()
    guard let words = found.books.removeValue(forKey: former) else { return }
    found.books[account] = (found.books[account] ?? DraftBook()).applying(from: DraftBook(), to: words)
    if found.account == former { found.account = account }
    try store(found)
  }

  /// Another copy of the app may have written since, so only what changed here is changed there.
  func write(_ after: DraftBook, since before: DraftBook, account: String, replacing former: String? = nil) throws {
    var found = contents()
    if let former { found.books[former] = nil }
    let merged = (found.books[account] ?? DraftBook()).applying(from: before, to: after).trimmed()
    found.books[account] = merged.isEmpty ? nil : merged
    found.account = account
    try store(found)
  }

  private func store(_ found: Contents) throws {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys]
    let folder = url.deletingLastPathComponent()
    try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
    try VisualPanelFileIO.writeAtomically(try encoder.encode(found), to: url)
  }
}

/// Keeps the unsent words of the main window and the pill through a quit, a crash and a restart.
@MainActor
final class DraftKeeper {
  /// How long after the last change the file is written.
  static let pause: TimeInterval = 0.4

  /// A person who wants no history kept has none of the words either. A start that only names its session decides nothing.
  static var isAllowed: Bool { !Setup.historyEditable || !UserDefaults.standard.bool(forKey: "noHistory") }

  private let file: DraftFile?
  private let pill: Pill
  private weak var desktop: Desktop?
  private var account = ""
  /// What this app last read or wrote.
  private var written = DraftBook()
  private var clock: Timer?
  /// The last message seen in each session: a draft with the words of a later one was sent.
  private(set) var seen = PerSession<Int>()

  init(pill: Pill, file: DraftFile? = .standard) {
    (self.pill, self.file) = (pill, file)
    if let file, Self.isAllowed { (account, written) = file.read() }
    seen = PerSession(written)
    pill.takeDrafts(written)
    pill.onDraftsChange = { [weak self] in self?.changed() }
  }

  func attach(_ desktop: Desktop) {
    self.desktop = desktop
    desktop.takeDrafts(written)
    desktop.onDraftsChange = { [weak self] in self?.changed() }
    desktop.onIdentity = { [weak self] in self?.use($0, named: $1) }
  }

  func saw(_ seq: Int, in session: Destination) {
    guard seen[session] != seq else { return }
    seen[session] = seq
    changed()
  }

  /// Writes when nothing more has changed for a moment. A person who types without a stop is not left waiting for it.
  func changed() {
    guard file != nil, clock == nil else { return }
    let clock = Timer(timeInterval: Self.pause, repeats: false) { [weak self] _ in
      MainActor.assumeIsolated { _ = self?.save() }
    }
    RunLoop.main.add(clock, forMode: .common)
    self.clock = clock
  }

  /// Whether the words are safe: written, or not to be kept.
  @discardableResult
  func save() -> Bool {
    clock?.invalidate()
    clock = nil
    guard Self.isAllowed else {
      if file?.forget() == true { written = DraftBook() }
      return true
    }
    return write(now())
  }

  /// The app quits. What it takes apart after this is no change to a draft.
  func close() {
    save()
    pill.onDraftsChange = {}
    desktop?.onDraftsChange = {}
    clock?.invalidate()
  }

  /// The words of one account are not shown to another. They stay in the file until it signs in again.
  /// Up to 0.0.7 they were kept under the account's NAME, and are moved from there to its ID.
  private func use(_ id: String, named name: String?) {
    func key(_ text: String) -> String { SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined() }
    let older = name.map(key)
    var next = key(id)
    guard next != account, let file, Self.isAllowed else { return }
    save()
    do {
      if let older, older != next { try file.move(older, to: next) }
    } catch {
      // They stay in use where they are. The next word of the sign-in asks again.
      NSLog("Synth Code drafts: not moved to the account's id: %@", String(describing: error))
      next = older ?? next
      if next == account { return }
    }
    let former = account
    account = next
    if former.isEmpty {
      let mine = written
      written = DraftBook()
      write(mine, replacing: former)
      return
    }
    let theirs = file.read(account: next)
    if former == older, theirs == written { return }
    pill.dropDrafts()
    desktop?.dropDrafts()
    seen = PerSession(theirs)
    pill.takeDrafts(theirs)
    desktop?.takeDrafts(theirs)
    written = theirs
    write(theirs, replacing: nil, always: true)
  }

  private func now() -> DraftBook {
    var book = DraftBook()
    pill.addDrafts(to: &book)
    if let desktop { desktop.addDrafts(to: &book) } else {
      for slot in written.slots where slot.field.isDesktop { book[slot] = written[slot] }
    }
    for (place, seq) in seen.values { book[.init(place: place, field: .seen)] = .init(seq: seq) }
    return book.trimmed()
  }

  @discardableResult
  private func write(_ book: DraftBook, replacing former: String? = nil, always: Bool = false) -> Bool {
    guard let file, always || former != nil || book != written else { return true }
    do {
      try file.write(book, since: written, account: account, replacing: former)
      written = book
      return true
    } catch {
      NSLog("Synth Code drafts: not written: %@", String(describing: error))
      return false
    }
  }
}

extension DraftBook.Field {
  var isDesktop: Bool {
    switch self {
    case .core, .manager, .agreed, .agent, .unsettled: return true
    case .pill, .pillAgreed, .pillRoute, .seen: return false
    }
  }
}

extension PerSession where Value == Int {
  init(_ book: DraftBook) {
    for slot in book.slots where slot.field == .seen { self[place: slot.place] = book[slot]?.seq }
  }
}

extension Pill {
  func hasParkedDraft(for session: Destination?, recipient: String? = nil) -> Bool {
    if let recipient {
      return parked[DraftKey(session: session, recipient: recipient)] != nil
    }
    return parked.keys.contains { $0.belongs(to: session) }
  }

  func forgetParkedDraft(for session: Destination?) {
    if let session { sharedManagerDrafts.removeValue(forKey: session) }
    parked = parked.filter { !$0.key.belongs(to: session) }
    lastRoute.removeValue(forKey: session)
    onDraftsChange()
  }

  func forgetParkedDrafts() {
    sharedManagerDrafts.removeAll()
    parked.removeAll()
    lastRoute.removeAll()
    onDraftsChange()
  }

  func addDrafts(to book: inout DraftBook) {
    for (key, saved) in parked {
      book[.init(place: key.place, field: .pill(key.recipient))] = .init(text: saved.text, turn: saved.turn)
    }
    for (place, route) in lastRoute.values { book[.init(place: place, field: .pillRoute)] = .init(text: route) }
    let here = PerSession<Void>.place(activeSession)
    if !draft.stringValue.isEmpty {
      book[.init(place: here, field: .pill(delivery))] = .init(text: draft.stringValue, turn: turn.stringValue)
      book[.init(place: here, field: .pillRoute)] = .init(text: delivery)
    }
    for (place, shared) in sharedManagerDrafts.values {
      book[.init(place: place, field: .pillAgreed)] = .init(text: shared.text, revision: shared.revision)
    }
  }

  func takeDrafts(_ book: DraftBook) {
    for slot in book.slots {
      guard let entry = book[slot] else { continue }
      switch slot.field {
      case .pill(let recipient): parked[.init(place: slot.place, recipient: recipient)] = (entry.text, entry.turn ?? "")
      case .pillRoute: lastRoute[place: slot.place] = entry.text
      case .pillAgreed: sharedManagerDrafts[place: slot.place] = (entry.revision ?? "", entry.text)
      default: break
      }
    }
    restoreDraft(for: activeSession)
  }

  func dropDrafts() {
    forgetParkedDrafts()
    draftSource = "account"
    draft.stringValue = ""
    draft.currentEditor()?.string = ""
    turn.stringValue = ""
    updateSend()
  }
}
