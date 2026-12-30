import AppKit
import CryptoKit
import Darwin

extension Destination {
  /// Names the session through a new client and a restart, without saying which folder or run it is.
  var place: String { storageName(run) }

  /// Default journals retain their existing labels, read markers and archived state.
  func sessionKey(for run: String) -> String {
    state == nil ? workspace + "\n" + run : "state-" + storageName(run)
  }

  private func storageName(_ run: String) -> String {
    let name = [workspace, state ?? "", run].joined(separator: "\0")
    return SHA256.hash(data: Data(name.utf8)).map { String(format: "%02x", $0) }.joined()
  }
}

/// One value for each session, and one for the new thread that has no session yet.
struct PerSession<Value> {
  static var unopened: String { "new" }
  private(set) var values = [String: Value]()

  static func place(_ session: Destination?) -> String { session?.place ?? unopened }

  /// Even before a run exists, an unsent message belongs to the notebook where it was written.
  static func newThread(in folder: String?) -> String {
    guard let folder else { return unopened }
    let data = Data(("new\0" + folder).utf8)
    return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
  }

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

/// Frozen, reviewed text only. Drafts never reopen a path to fill a later send.
struct DraftAttachment: Codable, Equatable {
  static let byteLimit = 192 * 1024
  static let countLimit = 8
  let name: String
  let block: String

  static func body(_ files: [Self]) -> String { files.map(\.block).joined() }

  static func valid(_ files: [Self]) -> Bool {
    guard files.count <= countLimit, body(files).utf8.count <= byteLimit else { return false }
    return files.allSatisfy { file in
      !file.name.isEmpty && !file.name.hasPrefix(".") && !file.name.contains("/") &&
        file.name.rangeOfCharacter(from: .controlCharacters) == nil &&
        file.block.hasPrefix("\n\nAttachment · \(file.name)\n> ") && !file.block.utf8.contains(0)
    }
  }

  static func stage(_ files: [Self], client: Runtime, operation: String, epoch: String) async throws -> String {
    guard !files.isEmpty, valid(files) else { throw Refusal("invalid_attachments") }
    let data = Data(body(files).utf8)
    let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    let size = 24 * 1024
    for offset in stride(from: 0, to: data.count, by: size) {
      let end = min(data.count, offset + size)
      let receipt = try await client.request("desktop-attachment", [
        "epoch": epoch, "operation": operation, "total": data.count, "digest": digest,
        "offset": offset, "data": data[offset..<end].base64EncodedString()
      ])
      guard receipt["operation"] as? String == operation, receipt["received"] as? Int == end else {
        throw Refusal("attachment_incomplete")
      }
    }
    return digest
  }
}

/// What the unsent words of one account are, by session and field. The file has this form.
struct DraftBook: Codable, Equatable {
  struct Slot: Hashable {
    let place: String, field: Field
  }

  /// The field a draft stands in, and what the app has to know to send it once.
  enum Field: Hashable {
    case core, manager, agreed, agent(String), unsettled(String), pill(String), pillAgreed, pillRoute, seen, anchor

    private static let plain: [(Field, String)] = [
      (.core, "core"), (.manager, "manager"), (.agreed, "agreed"), (.pillAgreed, "pill-agreed"),
      (.pillRoute, "pill-route"), (.seen, "seen"), (.anchor, "anchor"),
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
      case .agreed, .unsettled, .pillAgreed, .pillRoute, .seen, .anchor: return false
      }
    }
  }

  struct Entry: Codable, Equatable {
    var text = "", turn: String?, revision: String?, operation: String?, seq: Int?
    var attachments: [DraftAttachment]?
    // A paused message has not crossed the bridge. An unconfirmed delivery keeps
    // its operation identity until the receipt arrives or its exact bytes change.
    var heldAt: Date?
    var attempts: Int?
    var body: String { text + DraftAttachment.body(attachments ?? []) }
    var pendingDelivery: Bool { heldAt != nil || operation != nil }
    var deliveryLabel: String? {
      if heldAt != nil { return "Delivery paused" }
      if operation != nil { return "Delivery unconfirmed" }
      return nil
    }

    static func == (lhs: Self, rhs: Self) -> Bool {
      lhs.text.utf8.elementsEqual(rhs.text.utf8) && lhs.turn == rhs.turn && lhs.revision == rhs.revision
        && lhs.operation == rhs.operation && lhs.seq == rhs.seq && lhs.heldAt == rhs.heldAt
        && lhs.attempts == rhs.attempts && lhs.attachments == rhs.attachments
        && lhs.body.utf8.elementsEqual(rhs.body.utf8)
    }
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
    entries[place]?.contains { Field($0.key)?.isDraft == true && !$0.value.body.isEmpty } == true
  }

  /// Bind delivery only to these exact bytes. Editing the draft creates a new message.
  mutating func bindCore(at place: String, text: String, operation: String) throws -> String {
    let slot = Slot(place: place, field: .core)
    guard var entry = self[slot], entry.body.utf8.elementsEqual(text.utf8), !text.isEmpty else {
      throw Refusal("draft_changed")
    }
    let id = entry.operation ?? operation
    guard UUID(uuidString: id) != nil else { throw Refusal("draft_operation_invalid") }
    entry.operation = id
    entry.heldAt = nil
    let prior = max(0, entry.attempts ?? 0)
    guard prior < Int.max else { throw Refusal("draft_operation_invalid") }
    entry.attempts = prior + 1
    self[slot] = entry
    return id
  }

  mutating func holdCore(at place: String, text: String, paused: Bool, now: Date = Date()) throws {
    let slot = Slot(place: place, field: .core)
    guard var entry = self[slot], entry.body.utf8.elementsEqual(text.utf8), !text.isEmpty,
          entry.operation == nil else { throw Refusal("draft_changed") }
    entry.heldAt = paused ? entry.heldAt ?? now : nil
    self[slot] = entry
  }

  mutating func preserveOperations(from before: DraftBook) {
    for slot in before.slots where slot.field == .core {
      guard let prior = before[slot], prior.pendingDelivery, var entry = self[slot],
            entry.body.utf8.elementsEqual(prior.body.utf8) else { continue }
      entry.operation = prior.operation
      entry.attempts = prior.attempts
      entry.heldAt = prior.heldAt
      self[slot] = entry
    }
  }

  /// Reading positions survive a send even when the composer is empty.
  func trimmed() -> DraftBook {
    var kept = self
    kept.entries = entries.filter { hasDraft(at: $0.key) || $0.value[Field.anchor.name] != nil }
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
    #if SYNTH_DEVELOPMENT_CONTROL
    // An inspection build never reads, replaces or purges the user's production draft book.
    let resources = Bundle.main.resourceURL?.appendingPathComponent("Notebook", isDirectory: true)
    guard let owner = NotebookRuntimeConfig.inspectionOwner(resources: resources) else { return nil }
    return DraftFile(url: owner.appendingPathComponent("Drafts/drafts.json"))
    #else
    return FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
      .map { DraftFile(url: $0.appendingPathComponent("Synth Code/Drafts/drafts.json")) }
    #endif
  }

  private func readOwnedFile() throws -> Contents? {
    let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    guard fd >= 0 else {
      if errno == ENOENT { return nil }
      throw Refusal("draft_file_unsafe")
    }
    let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    defer { try? handle.close() }
    var info = Darwin.stat()
    guard Darwin.fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
          info.st_uid == getuid(), info.st_nlink == 1,
          (info.st_mode & 0o777) == 0o600 else {
      throw Refusal("draft_file_unsafe")
    }
    guard info.st_size > 0, info.st_size <= Self.limit else {
      throw Refusal("draft_file_too_large")
    }
    guard let data = try handle.read(upToCount: Int(info.st_size) + 1),
          data.count == info.st_size else {
      throw Refusal("draft_file_unreadable")
    }
    let found = try JSONDecoder().decode(Contents.self, from: data)
    guard found.version == 1 else { throw Refusal("draft_file_version") }
    return found
  }

  private func putAsideUnreadableFile(_ error: Error) {
    try? FileManager.default.removeItem(at: aside)
    try? FileManager.default.moveItem(at: url, to: aside)
    NSLog("Synth Code drafts: file not readable, put aside: %@", String(describing: error))
  }

  /// A file that cannot be read is put aside, and the app starts without drafts.
  /// Symlinks, wrong owners, or loose permissions are refused without moving the file.
  private func contents() -> Contents {
    do {
      return try loadContents()
    } catch {
      NSLog("Synth Code drafts: refused unsafe file: %@", url.path)
      return Contents()
    }
  }

  /// Only a read may proceed without an unsafe file. A mutation must leave it untouched.
  private func loadContents() throws -> Contents {
    do {
      return try readOwnedFile() ?? Contents()
    } catch let error as Refusal where error.code == "draft_file_unsafe" {
      throw error
    } catch {
      putAsideUnreadableFile(error)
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

  /// A read-only recovery sheet also sees drafts saved by a different window.
  /// A failed preview cannot quarantine, delete or rewrite the draft file.
  func recovery(account: String) throws -> DraftBook {
    do {
      guard let found = try readOwnedFile() else { return DraftBook() }
      return found.books[account] ?? DraftBook()
    } catch {
      throw Refusal("draft_unavailable")
    }
  }

  /// Moves the words kept under FORMER to ACCOUNT. What still stands under FORMER is the newer of two.
  func move(_ former: String, to account: String) throws {
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    var error: NSError?
    var result: Result<Void, Error> = .failure(Refusal("draft_file_busy"))
    NSFileCoordinator().coordinate(writingItemAt: url, options: .forReplacing, error: &error) { destination in
      result = Result {
        guard destination == url else { throw Refusal("draft_file_moved") }
        var found = try loadContents()
        guard let words = found.books.removeValue(forKey: former) else { return }
        found.books[account] = (found.books[account] ?? DraftBook()).applying(from: DraftBook(), to: words)
        if found.account == former { found.account = account }
        try store(found)
      }
    }
    if let error { throw error }
    try result.get()
  }

  /// Another copy of the app may have written since, so only what changed here is changed there.
  func write(_ after: DraftBook, since before: DraftBook, account: String, replacing former: String? = nil) throws {
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    var error: NSError?
    var result: Result<Void, Error> = .failure(Refusal("draft_file_busy"))
    NSFileCoordinator().coordinate(writingItemAt: url, options: .forReplacing, error: &error) { destination in
      result = Result {
        guard destination == url else { throw Refusal("draft_file_moved") }
        var found = try loadContents()
        if let former { found.books[former] = nil }
        let stored = found.books[account] ?? DraftBook()
        // A second window cannot allocate a new operation for an already submitted draft.
        for slot in Set(before.slots).union(after.slots) where slot.field == .core && before[slot] != after[slot] {
          if stored[slot] != before[slot], stored[slot] != after[slot],
             stored[slot]?.pendingDelivery == true || after[slot]?.pendingDelivery == true || before[slot]?.pendingDelivery == true {
            throw Refusal("draft_changed_in_another_window")
          }
        }
        let merged = stored.applying(from: before, to: after).trimmed()
        found.books[account] = merged.isEmpty ? nil : merged
        found.account = account
        try store(found)
      }
    }
    if let error { throw error }
    try result.get()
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
  private(set) var account = "" {
    didSet { if account != oldValue { onAccountChange?() } }
  }
  var onAccountChange: (() -> Void)?
  var onSaved: (() -> Void)?

  func savedStatus(at place: String) -> (draft: Bool, waiting: Bool) {
    let entry = written[.init(place: place, field: .core)]
    return (written.hasDraft(at: place), entry?.operation != nil)
  }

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
    desktop.deliveryAccount = { [weak self] in self?.account }
    desktop.savedDelivery = { [weak self] destination in
      guard let self, Self.isAllowed else { return nil }
      return self.written[.init(place: destination.place, field: .core)]
    }
    desktop.setDeliveryPaused = { [weak self] destination, text, paused in
      guard let self, Self.isAllowed, self.file != nil, self.desktop?.shows(destination) == true else {
        throw Refusal("draft_not_saved")
      }
      var book = self.now()
      try book.holdCore(at: destination.place, text: text, paused: paused)
      guard self.write(book) else { throw Refusal("draft_not_saved") }
    }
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
    let older = id.isEmpty ? nil : name.map(key)
    var next = id.isEmpty ? "" : key(id)
    guard next != account else { return }
    desktop?.expireFileReview()
    guard let file, Self.isAllowed else {
      // Account changes still end custody of in-memory drafts when there is no disk history.
      if !account.isEmpty {
        pill.dropDrafts()
        desktop?.dropDrafts()
        seen.removeAll()
        written = DraftBook()
        desktop?.takeDrafts(written)
      }
      account = next
      return
    }
    save()
    do {
      if let older, !next.isEmpty, older != next { try file.move(older, to: next) }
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
      let theirs = file.read(account: next)
      let merged = theirs.applying(from: DraftBook(), to: mine)
      if merged != mine {
        pill.dropDrafts()
        desktop?.dropDrafts()
        seen = PerSession(merged)
        pill.takeDrafts(merged)
        desktop?.takeDrafts(merged)
      }
      written = theirs
      write(merged, replacing: former, always: true)
      return
    }
    let theirs = file.read(account: next)
    if !next.isEmpty, former == older, theirs == written { return }
    pill.dropDrafts()
    desktop?.dropDrafts()
    seen = PerSession(theirs)
    pill.takeDrafts(theirs)
    desktop?.takeDrafts(theirs)
    written = theirs
    write(theirs, replacing: nil, always: true)
  }

  var recovery: DraftBook? { Self.isAllowed && file != nil ? now() : nil }

  func savedForRecovery(account expected: String) throws -> DraftBook {
    guard Self.isAllowed, account == expected, let file else { throw Refusal("draft_unavailable") }
    return try file.recovery(account: account)
  }

  /// Persist the id before contacting Core. The same words in a different thread have a separate id.
  func reserveCore(_ text: String, in session: Destination, proposed: String) throws -> String {
    guard Self.isAllowed, file != nil else { return proposed }
    var book = now()
    let id = try book.bindCore(at: session.place, text: text, operation: proposed)
    guard write(book) else { throw Refusal("draft_not_saved") }
    return id
  }

  private func now() -> DraftBook {
    var book = DraftBook()
    pill.addDrafts(to: &book)
    if let desktop { desktop.addDrafts(to: &book) } else {
      for slot in written.slots where slot.field.isDesktop { book[slot] = written[slot] }
    }
    for (place, seq) in seen.values { book[.init(place: place, field: .seen)] = .init(seq: seq) }
    book.preserveOperations(from: written)
    return book.trimmed()
  }

  @discardableResult
  private func write(_ book: DraftBook, replacing former: String? = nil, always: Bool = false) -> Bool {
    guard let file, always || former != nil || book != written else { return true }
    do {
      try file.write(book, since: written, account: account, replacing: former)
      written = book
      onSaved?()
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
    case .core, .manager, .agreed, .agent, .unsettled, .anchor: return true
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

/// A bounded table projection of the reviewed text. Keep the quoted UTF-8 block for sending.
/// Row one supplies column names. An irregular record falls back to the complete text view.
struct AttachmentCSV: Equatable {
  private enum State { case start, plain, quoted, closing }
  private static let rowLimit = 8
  private static let columnLimit = 8
  private(set) var columns = 0
  private(set) var records = 0
  private(set) var headings = [String]()
  private(set) var sample = [[String]]()

  var summary: String {
    let detail = records > sample.count || columns > headings.count ? " · sample" : ""
    let rows = records == 1 ? "1 row" : "\(records) rows"
    return "\(rows) · \(columns) columns · UTF-8\(detail)"
  }

  init?(_ file: DraftAttachment) {
    guard file.name.lowercased().hasSuffix(".csv"), DraftAttachment.valid([file]) else { return nil }
    let header = "\n\nAttachment · \(file.name)\n".utf8
    guard file.block.utf8.starts(with: header) else { return nil }
    let body = file.block.utf8.dropFirst(header.count)
    var bytes = [UInt8]()
    for line in body.split(separator: 10, omittingEmptySubsequences: false) {
      guard line.starts(with: [62, 32]) else { return nil }
      if line.startIndex != body.startIndex { bytes.append(10) }
      bytes.append(contentsOf: line.dropFirst(2))
    }
    let start = bytes.starts(with: [0xef, 0xbb, 0xbf]) ? 3 : 0
    if bytes.last != 10 { bytes.append(10) }
    guard parse(bytes.dropFirst(start)), columns >= 2, records > 0 else { return nil }
  }

  private mutating func parse(_ bytes: ArraySlice<UInt8>) -> Bool {
    let quote: UInt8 = 34, comma: UInt8 = 44, newline: UInt8 = 10
    var state = State.start
    var field = [UInt8]()
    var row = [String]()
    var width = 0
    for byte in bytes {
      if state == .quoted {
        if byte == quote { state = .closing } else { field.append(byte) }
        continue
      }
      if byte == quote {
        guard state == .start || state == .closing else { return false }
        if state == .closing { field.append(quote) }
        state = .quoted
        continue
      }
      if byte != comma && byte != newline {
        guard state != .closing, byte != 13 else { return false }
        field.append(byte)
        state = .plain
        continue
      }
      if width < Self.columnLimit && records < Self.rowLimit { row.append(String(decoding: field, as: UTF8.self)) }
      width += 1
      field.removeAll(keepingCapacity: true)
      state = .start
      if byte == newline {
        guard accept(row, width: width) else { return false }
        row.removeAll(keepingCapacity: true)
        width = 0
      }
    }
    return state == .start && width == 0
  }

  private mutating func accept(_ row: [String], width: Int) -> Bool {
    if columns == 0 {
      columns = width
      headings = row
      return true
    }
    guard columns == width else { return false }
    records += 1
    if records <= Self.rowLimit { sample.append(row) }
    return true
  }
}
