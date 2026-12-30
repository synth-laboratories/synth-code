import CryptoKit
import Darwin
import Foundation

/// A comparison is addressable only in the owning thread's journal. Two jobs can have identical output.
struct EvidenceSource: Codable, Equatable, Hashable {
  let sequence: Int
  let job, digest, metric, baseline, candidate: String
  let count, higher, lower: Int

  var id: String { "\(sequence)/\(job)/\(digest)" }
  var label: String { "\(metric) · #\(sequence)" }
  func compatible(with other: Self) -> Bool {
    baseline == other.baseline && candidate == other.candidate && metric == other.metric
  }

  var valid: Bool {
    let hex = Set("0123456789abcdef".utf8)
    return sequence > 0 && (2...1024).contains(count) && (0...count).contains(higher)
      && (0...(count - higher)).contains(lower) && baseline != candidate
      && [metric, baseline, candidate].allSatisfy { !$0.isEmpty && $0.utf8.count <= 64 }
      && [job, digest].allSatisfy { $0.utf8.count == 64 && hex.isSuperset(of: $0.utf8) }
  }
}

/// A reported estimate belongs to the immutable journal event. Draft exclusions never modify it.
struct EvidenceEstimate: Codable, Equatable {
  let baseline, candidate, delta: Double

  var valid: Bool { baseline.isFinite && candidate.isFinite && delta.isFinite }

  func verify(_ sample: EvidenceSample) throws {
    let measured = try sample.measure(EvidenceDraft(source: sample.source))
    // Core and the desktop may sum in different orders. Allow for roundoff at the scale of each arm.
    func matches(_ value: Double, _ reported: Double, _ key: KeyPath<EvidenceSample.Row, Double>) -> Bool {
      let scale = sample.rows.reduce(0.0) { max($0, abs($1[keyPath: key])) }
      let tolerance = scale.ulp * Double(sample.rows.count + 2) * 4
      return value == reported || abs(value - reported) <= tolerance
    }
    guard valid, matches(measured.baseline, baseline, \.baseline),
          matches(measured.candidate, candidate, \.candidate),
          matches(measured.delta, delta, \.difference) else { throw EvidenceError.changed }
  }
}

enum EvidenceError: String, LocalizedError {
  case changed = "Evidence changed"
  case unavailable = "Source unavailable"
  case incompatible = "Different comparison"
  case empty = "No retained pairs"
  case question = "Question missing or too long"
  case capacity = "Evidence history full"
  case pending = "Delivery unconfirmed"
  case sent = "Already sent"
  case conflict = "Changed in another window"
  case damaged = "Saved evidence unavailable"
  case missingSelection = "Selection absent from this result"
  case offline = "Send unavailable"
  case access = "View access restricted"
  case privateMode = "History disabled"
  var errorDescription: String? { rawValue }
}

struct EvidenceSample {
  struct Row: Codable, Equatable {
    let id: String
    let baseline, candidate, difference: Double
  }
  let source: EvidenceSource
  let rows: [Row]

  init(source: EvidenceSource, rows: [Row]) throws {
    guard source.valid, rows.count == source.count, Set(rows.map(\.id)).count == source.count,
          rows.allSatisfy({ !$0.id.isEmpty && $0.id.utf8.count <= 64 && $0.difference.isFinite &&
            $0.baseline.isFinite && $0.candidate.isFinite && $0.candidate - $0.baseline == $0.difference }),
          rows.filter({ $0.difference > 0 }).count == source.higher,
          rows.filter({ $0.difference < 0 }).count == source.lower else { throw EvidenceError.changed }
    self.source = source
    self.rows = rows
  }

  func measure(_ draft: EvidenceDraft, matching saved: EvidenceTotals? = nil) throws -> EvidenceTotals {
    guard draft.source == source else { throw EvidenceError.changed }
    let ids = Set(rows.map(\.id))
    guard draft.excluded.isSubset(of: ids), draft.selected.map(ids.contains) != false else {
      throw EvidenceError.missingSelection
    }
    let kept = rows.filter { !draft.excluded.contains($0.id) }
    let binary = rows.allSatisfy { ($0.baseline == 0 || $0.baseline == 1) && ($0.candidate == 0 || $0.candidate == 1) }
    return try EvidenceTotals.measure(kept, binary: binary, matching: saved)
  }
}

struct EvidenceTotals: Codable, Equatable {
  let retained: Int
  let baseline, candidate, delta: Double
  let baselineWins, candidateWins: Int?
  let higher, lower: Int

  func summary(_ source: EvidenceSource) -> String {
    if let a = baselineWins, let b = candidateWins {
      let gap = Double(b - a) * 100 / Double(retained)
      return "\(source.baseline) \(a) · \(source.candidate) \(b) · Δ \(String(format: "%+.2f", gap)) pp"
    }
    return "\(source.baseline) \(String(format: "%.4g", baseline)) · \(source.candidate) \(String(format: "%.4g", candidate))"
  }
}

struct EvidenceDraft: Codable, Equatable {
  let source: EvidenceSource
  var question = ""
  var selected: String?
  var excluded = Set<String>()
  var topRow: String?
  var filter: Filter = .all
  enum Filter: String, Codable, CaseIterable { case all = "All", changed = "Changed", excluded = "Excluded" }

  static func == (lhs: Self, rhs: Self) -> Bool {
    lhs.topRow == rhs.topRow && lhs.filter == rhs.filter && lhs.sameMessage(as: rhs)
  }

  /// The scroll anchor and filter belong to this window. Neither is sent to Core.
  func sameMessage(as other: Self?) -> Bool {
    guard let other else { return false }
    return source == other.source && question.utf8.elementsEqual(other.question.utf8)
      && selected == other.selected && excluded == other.excluded
  }

  func copy(to sample: EvidenceSample) throws -> Self {
    guard source.compatible(with: sample.source) else { throw EvidenceError.incompatible }
    let copy = Self(source: sample.source, question: question, selected: selected, excluded: excluded,
                    topRow: topRow, filter: filter)
    _ = try sample.measure(copy)
    return copy
  }
}

/// Immutable outbound context. The source data stays in Core and is verified anew on replay.
struct EvidenceRequest: Codable, Equatable {
  let operation: String
  let draft: EvidenceDraft
  let totals: EvidenceTotals
  let body: String

  init(draft: EvidenceDraft, sample: EvidenceSample) throws {
    try self.init(draft: draft, sample: sample, matching: nil)
  }

  private init(draft: EvidenceDraft, sample: EvidenceSample, matching saved: EvidenceTotals?) throws {
    let source = draft.source
    let question = draft.question
    guard !question.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
          !question.utf8.contains(0) else { throw EvidenceError.question }
    let measured = try sample.measure(draft, matching: saved)
    let omitted = draft.excluded.sorted().joined(separator: ", ")
    // Keep the original receipt wording so an unselected comparison still replays byte for byte.
    let detail: String
    if let selected = draft.selected {
      guard let row = sample.rows.first(where: { $0.id == selected }) else { throw EvidenceError.changed }
      detail = "\(row.id) · \(source.baseline) \(row.baseline) · \(source.candidate) \(row.candidate) · Δ \(row.difference)"
    } else {
      detail = "None"
    }
    let context = """
    \(question)

    Paired comparison · \(source.metric) · event \(source.sequence)
    Command \(source.job)
    Stdout SHA-256 \(source.digest)
    Selected pair · \(detail)
    Excluded pairs · \(omitted.isEmpty ? "None" : omitted)
    Retained \(measured.retained) / \(source.count)
    Mean \(source.baseline) \(measured.baseline) · \(source.candidate) \(measured.candidate)
    Mean paired difference \(measured.delta) · higher \(measured.higher) · lower \(measured.lower)
    """
    let exact = measured.baselineWins == nil ? context : context + "\n" + measured.summary(source)
    guard exact.utf8.count <= 40_960 else { throw EvidenceError.question }
    self.draft = draft
    self.totals = measured
    body = exact
    operation = UUID().uuidString.lowercased().replacingOccurrences(of: "-", with: "")
  }

  // Swift string equality permits different UTF-8 encodings of the same visible text.
  static func == (lhs: Self, rhs: Self) -> Bool {
    lhs.operation == rhs.operation && lhs.draft == rhs.draft && lhs.totals == rhs.totals
      && lhs.body.utf8.elementsEqual(rhs.body.utf8)
  }

  var wellFormed: Bool {
    guard draft.source.valid else { return false }
    let count = draft.source.count
    return operation.utf8.count == 32 && operation.utf8.allSatisfy { "0123456789abcdef".utf8.contains($0) }
      && body.utf8.count <= 40_960 && !body.utf8.contains(0) && !draft.question.isEmpty
      && body.utf8.starts(with: (draft.question + "\n\n").utf8)
      && totals.retained > 0 && totals.retained == count - draft.excluded.count
      && (0...totals.retained).contains(totals.higher)
      && (0...(totals.retained - totals.higher)).contains(totals.lower)
  }

  func replay(on sample: EvidenceSample) throws -> EvidenceTotals {
    guard wellFormed else { throw EvidenceError.damaged }
    let check = try Self(draft: draft, sample: sample, matching: totals)
    guard check.totals == totals, check.body.utf8.elementsEqual(body.utf8) else { throw EvidenceError.changed }
    return totals
  }
}

struct EvidenceReceipt: Codable, Equatable {
  let request: EvidenceRequest
  let sequence: Int
  let received: Date
}

struct EvidenceBook: Codable, Equatable {
  private(set) var version = 1
  var revision: Int = 0
  private(set) var sources = [EvidenceSource]()
  private(set) var drafts = [String: EvidenceDraft]()
  private(set) var active: String?
  private(set) var unread = Set<String>()
  private(set) var pending: EvidenceRequest?
  private(set) var receipts = [EvidenceReceipt]()
  private(set) var recovered: [EvidenceDraft]?
  var boundary: PoolingTrial?
  var citation: EvidenceCitation?
  var charts: [EvidenceChartHistory]?
  private(set) var estimates: [String: EvidenceEstimate]?
  var visible = false
  var current: EvidenceDraft? { active.flatMap { drafts[$0] } }
  var latestCompatible: EvidenceSource? {
    guard let here = current?.source else { return nil }
    return sources.last { $0.sequence > here.sequence && here.compatible(with: $0) }
  }
  var newest: EvidenceSource? {
    guard let here = current?.source else { return nil }
    return sources.last { $0.sequence > here.sequence && here.compatible(with: $0) && unread.contains($0.id) }
  }

  func hasUnsentDraft(_ source: EvidenceSource) -> Bool {
    guard let draft = drafts[source.id], !draft.sameMessage(as: pending?.draft),
          !receipts.contains(where: { draft.sameMessage(as: $0.request.draft) }) else { return false }
    return !draft.question.isEmpty || draft.selected != nil || !draft.excluded.isEmpty
  }

  var matchingReceipt: EvidenceReceipt? {
    guard let draft = current else { return nil }
    return receipts.last { draft.sameMessage(as: $0.request.draft) }
  }

  /// Only the visible source can own a follow-up status. Other versions keep their own outbox and receipts.
  func status(sending: Set<String>, replies: [String: String]) -> String? {
    guard let draft = current else { return nil }
    let label = "#\(draft.source.sequence)"
    if let pending, pending.draft.source == draft.source {
      return sending.contains(pending.operation) ? "Sending \(label)" : "Delivery unconfirmed · \(label)"
    }
    guard let receipt = matchingReceipt ?? receipts.last(where: { $0.request.draft.source == draft.source }) else {
      return nil
    }
    let request = receipt.request
    let state = replies[request.operation] ?? "Sent"
    let changed = !draft.sameMessage(as: request.draft)
    return "\(state) · \(label)" + (changed ? " · Draft edited" : "")
  }

  mutating func observe(_ incoming: [EvidenceSource], reported: [String: EvidenceEstimate] = [:]) throws {
    var known = Dictionary(uniqueKeysWithValues: sources.map { ($0.sequence, $0) })
    for source in incoming {
      guard source.valid else { throw EvidenceError.changed }
      if let existing = known[source.sequence] {
        guard existing == source else { throw EvidenceError.changed }
      } else {
        guard known.count < 512 else { throw EvidenceError.capacity }
        known[source.sequence] = source
      }
    }
    let ids = Set(known.values.map(\.id))
    if !reported.isEmpty {
      var updated = estimates ?? [:]
      for (id, estimate) in reported {
        guard ids.contains(id), estimate.valid, updated[id] == nil || updated[id] == estimate
        else { throw EvidenceError.changed }
        updated[id] = estimate
      }
      estimates = updated
    }
    unread.formUnion(ids.subtracting(sources.map(\.id)))
    sources = known.values.sorted { $0.sequence < $1.sequence }
    // The active draft and every pending request are independent of arrivals.
    if active == nil, let first = sources.last { try select(first) }
  }

  mutating func select(_ source: EvidenceSource, copying sample: EvidenceSample? = nil) throws {
    guard sources.contains(source) else { throw EvidenceError.unavailable }
    if drafts[source.id] == nil {
      if let sample, let current {
        guard sample.source == source else { throw EvidenceError.changed }
        drafts[source.id] = try current.copy(to: sample)
      } else { drafts[source.id] = EvidenceDraft(source: source) }
    }
    active = source.id
  }

  mutating func update(_ draft: EvidenceDraft) throws {
    guard draft.source.id == active, draft.source == current?.source else { throw EvidenceError.changed }
    guard draft.question.utf8.count <= 40_960, !draft.question.utf8.contains(0) else { throw EvidenceError.question }
    drafts[draft.source.id] = draft
  }

  mutating func markRead(_ source: EvidenceSource) { unread.remove(source.id) }

  /// Integrate edits made since the same revision. Only the on-disk outbox can authorize a retry.
  func rebased(from base: Self, onto latest: Self, keepSelection: Bool = false) throws -> Self {
    guard base.revision == revision, latest.revision > revision,
          pending == base.pending, receipts == base.receipts, recovered == base.recovered,
          latest.receipts.starts(with: base.receipts) else { throw EvidenceError.conflict }
    var result = latest
    try result.observe(sources, reported: estimates ?? [:])
    result.unread.subtract(Set(sources.map(\.id)).subtracting(unread))
    if visible != base.visible { result.visible = visible }
    if boundary != base.boundary {
      guard latest.boundary == base.boundary || latest.boundary == boundary else { throw EvidenceError.conflict }
      result.boundary = boundary
    }
    if citation != base.citation {
      guard latest.citation == base.citation || latest.citation == citation else { throw EvidenceError.conflict }
      result.citation = citation
    }
    for (key, local) in drafts where local != base.drafts[key] {
      guard let peer = latest.drafts[key] else { result.drafts[key] = local; continue }
      let original = base.drafts[key] ?? EvidenceDraft(source: local.source)
      let localEdit = !local.sameMessage(as: original)
      if localEdit, !peer.sameMessage(as: local), !peer.sameMessage(as: original) {
        var copies = result.recovered ?? []
        if !copies.contains(where: { peer.sameMessage(as: $0) }) {
          guard copies.count < 32 else { throw EvidenceError.capacity }
          copies.append(peer)
        }
        result.recovered = copies
      }
      // A question edit does not move the reader. The filter and its row travel together.
      let moved = local.filter != original.filter || local.topRow != original.topRow
      var draft = localEdit ? local : peer
      draft.filter = moved ? local.filter : peer.filter
      draft.topRow = moved ? local.topRow : peer.topRow
      result.drafts[key] = draft
    }
    let chose = base.active != nil && active != base.active
    let edited = active == base.active && current != base.current
    if let active, keepSelection || chose || edited || (visible && !base.visible) { result.active = active }
    return result
  }

  /// Swap, never overwrite. The other edit remains available after choosing a recovered copy.
  mutating func restore(_ copy: EvidenceDraft) throws {
    guard var copies = recovered, let index = copies.firstIndex(of: copy),
          let prior = drafts[copy.source.id] else { throw EvidenceError.unavailable }
    copies.remove(at: index)
    if copy != prior && !copies.contains(prior) { copies.append(prior) }
    recovered = copies.isEmpty ? nil : copies
    drafts[copy.source.id] = copy
    active = copy.source.id
  }

  mutating func reserve(_ request: EvidenceRequest) throws {
    guard pending == nil else { throw EvidenceError.pending }
    guard request.draft.sameMessage(as: current) else { throw EvidenceError.changed }
    guard matchingReceipt == nil, !receipts.contains(where: {
      $0.request.body == request.body || $0.request.operation == request.operation
    }) else { throw EvidenceError.sent }
    guard receipts.count < 256 else { throw EvidenceError.capacity }
    pending = request
  }

  mutating func confirm(operation: String, sequence: Int, recipient: String) throws {
    guard let pending, pending.operation == operation, sequence > pending.draft.source.sequence,
          recipient == "core", !receipts.contains(where: { $0.sequence == sequence }) else {
      throw EvidenceError.pending
    }
    receipts.append(EvidenceReceipt(request: pending, sequence: sequence, received: Date()))
    self.pending = nil
  }
}

/// File coordination serializes two app instances opening the same thread. A stale editor cannot send.
struct EvidenceStore {
  let url: URL
  private static let limit = 8 * 1024 * 1024
  init(root: URL, account: String, thread: String) {
    let key = SHA256.hash(data: Data((account + "\0" + thread).utf8)).map { String(format: "%02x", $0) }.joined()
    url = root.appendingPathComponent("follow-ups").appendingPathComponent(key + ".json")
  }

  func read() throws -> EvidenceBook {
    guard FileManager.default.fileExists(atPath: url.path) else { return EvidenceBook() }
    let facts = try url.resourceValues(forKeys: [.fileSizeKey, .isRegularFileKey, .isSymbolicLinkKey])
    guard facts.isRegularFile == true, facts.isSymbolicLink == false, let size = facts.fileSize,
          size <= Self.limit else { throw EvidenceError.damaged }
    let book = try JSONDecoder().decode(EvidenceBook.self, from: Data(contentsOf: url))
    guard book.version == 1, book.revision >= 0, book.revision < Int.max,
          book.sources.count <= 512, book.receipts.count <= 256, book.sources.allSatisfy(\.valid),
          Set(book.sources.map(\.sequence)).count == book.sources.count,
          book.validCharts, book.boundary?.valid != false, book.citation?.valid != false, book.active == nil || book.current != nil,
          (book.recovered ?? []).count <= 32,
          (book.recovered ?? []).allSatisfy({ book.drafts[$0.source.id]?.source == $0.source && $0.question.utf8.count <= 40_960 }),
          book.unread.isSubset(of: Set(book.sources.map(\.id))),
          book.estimates.map({ $0.values.allSatisfy(\.valid) && Set($0.keys).isSubset(of: Set(book.sources.map(\.id))) }) ?? true,
          Set(book.receipts.map(\.sequence)).count == book.receipts.count,
          Set(book.receipts.map(\.request.operation)).count == book.receipts.count,
          book.receipts.allSatisfy({ receipt in
            let source = receipt.request.draft.source
            return receipt.request.wellFormed && book.sources.contains(source) && receipt.sequence > source.sequence
          }),
          book.pending.map({ pending in
            pending.wellFormed && book.sources.contains(pending.draft.source)
              && !book.receipts.contains { $0.request.operation == pending.operation }
          }) ?? true,
          book.drafts.allSatisfy({ $0.key == $0.value.source.id && book.sources.contains($0.value.source) })
    else { throw EvidenceError.damaged }
    return book
  }

  /// Hold only during submission, never during editing. Process exit releases the lock.
  func claimDelivery() throws -> FileHandle {
    let path = url.appendingPathExtension("delivery")
    let flags = O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK | O_EXLOCK
    let fd = path.path.withCString { Darwin.open($0, flags, mode_t(0o600)) }
    guard fd >= 0 else {
      if errno == EWOULDBLOCK { throw EvidenceError.pending }
      throw EvidenceError.unavailable
    }
    return FileHandle(fileDescriptor: fd, closeOnDealloc: true)
  }

  func save(_ book: EvidenceBook) throws -> EvidenceBook {
    try coordinated { prior in
      guard prior.revision == book.revision, prior.charts == book.charts,
            book.receipts.starts(with: prior.receipts) else {
        throw EvidenceError.conflict
      }
      if let pending = prior.pending, book.pending != pending {
        guard book.receipts.dropFirst(prior.receipts.count).first?.request == pending else {
          throw EvidenceError.conflict
        }
      }
      return book
    }
  }

  /// Edit only the requested series against the most recent draft and receipt state.
  func saveChart(_ next: EvidenceChartHistory, replacing prior: EvidenceChartHistory?) throws -> EvidenceBook {
    try coordinated { try $0.replacingChart(prior, with: next) }
  }

  /// Finish the exact reserved send against the newest saved drafts, in a single coordinated write.
  func acknowledge(_ request: EvidenceRequest, sequence: Int, recipient: String) throws -> EvidenceBook {
    try coordinated { prior in
      if let receipt = prior.receipts.first(where: { $0.request.operation == request.operation }) {
        guard receipt.request == request, receipt.sequence == sequence, recipient == "core" else {
          throw EvidenceError.changed
        }
        return prior
      }
      guard prior.pending == request else { throw EvidenceError.pending }
      var next = prior
      try next.confirm(operation: request.operation, sequence: sequence, recipient: recipient)
      return next
    }
  }

  private func coordinated(_ change: @escaping (EvidenceBook) throws -> EvidenceBook) throws -> EvidenceBook {
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true,
                                            attributes: [.posixPermissions: 0o700])
    let coordinator = NSFileCoordinator()
    var error: NSError?
    var result: Result<EvidenceBook, Error> = .failure(EvidenceError.conflict)
    coordinator.coordinate(writingItemAt: url, options: .forReplacing, error: &error) { destination in
      result = Result {
        let prior = try read()
        guard destination == url else { throw EvidenceError.conflict }
        var updated = try change(prior)
        if updated == prior { return prior }
        guard updated.revision < Int.max - 1 else { throw EvidenceError.capacity }
        updated.revision += 1
        let bytes = try JSONEncoder().encode(updated)
        guard bytes.count <= Self.limit else { throw EvidenceError.capacity }
        try bytes.write(to: url, options: .atomic)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        return updated
      }
    }
    if let error { throw error }
    return try result.get()
  }
}

/// A single read-only snapshot. The caller supplies only known routes and the active account.
struct EvidenceInbox: Equatable {
  static let maxThreads = 128
  static let perThread = 64
  static let perInbox = 256

  struct Observation: Decodable {
    let source: EvidenceSource
    let estimate: EvidenceEstimate
  }

  struct Page: Decodable {
    let complete: Bool
    let results: [Observation]

    func apply(to book: inout EvidenceBook) throws {
      guard results.count <= EvidenceInbox.perThread else { throw EvidenceError.capacity }
      var estimates = [String: EvidenceEstimate]()
      var previous = Int.max
      for item in results {
        let source = item.source
        guard source.sequence < previous, source.valid, item.estimate.valid,
              [source.metric, source.baseline, source.candidate].allSatisfy({
                $0.trimmingCharacters(in: .whitespacesAndNewlines) == $0
                  && $0.rangeOfCharacter(from: .controlCharacters) == nil
              }) else { throw EvidenceError.changed }
        previous = source.sequence
        estimates[source.id] = item.estimate
      }
      var updated = book
      try updated.observe(results.map(\.source), reported: estimates)
      book = updated
    }
  }

  enum Activity: String, Equatable { case working = "Working", review = "Review", unread = "Unread", idle = "" }
  enum Scope: String, CaseIterable {
    case all = "All results", review = "Needs input", drafts = "Drafts", changed = "Changed conclusions"
  }
  struct Change: Equatable {
    let source: EvidenceSource
    let prior, current: Double
  }
  struct Item: Equatable {
    let thread: String
    let count: Int
    let activity: Activity
    let pending: EvidenceSource?
    let unread: [EvidenceSource]
    let sources: [EvidenceSource]
    var latest: EvidenceSource? { unread.first ?? sources.last }
    let drafts: [EvidenceSource]
    let changes: [Change]
    let recovered: Int
    var unsent: Bool { pending != nil }
    var needsInput: Bool { unsent || activity == .review || recovered > 0 }
    var metric: String { latest?.metric ?? "" }

    init(thread: String, book: EvidenceBook, activity: Activity) {
      self.thread = thread
      self.activity = activity
      unread = book.sources.reversed().filter { book.unread.contains($0.id) }
      count = unread.count
      pending = book.pending?.draft.source
      recovered = book.recovered?.count ?? 0
      sources = book.sources
      drafts = book.sources.reversed().filter(book.hasUnsentDraft)
      var prior = [[String]: EvidenceEstimate]()
      var differences = [Change]()
      for source in book.sources {
        let key = [source.metric, source.baseline, source.candidate]
        guard let value = book.estimates?[source.id] else {
          prior.removeValue(forKey: key)
          continue
        }
        let previous = prior.updateValue(value, forKey: key)
        guard let previous, book.unread.contains(source.id) else { continue }
        // A change is a direction change in the recorded sample gap. It makes no statistical claim.
        if Self.direction(previous) != Self.direction(value) {
          differences.append(Change(source: source, prior: previous.delta, current: value.delta))
        }
      }
      changes = differences.reversed()
    }

    private static func direction(_ estimate: EvidenceEstimate) -> Int {
      let tolerance = max(abs(estimate.baseline), abs(estimate.candidate)).ulp * 8
      if abs(estimate.delta) <= tolerance { return 0 }
      return estimate.delta > 0 ? 1 : -1
    }
  }

  struct Entry: Equatable {
    enum Intent: String {
      case resume = "Resume draft", result = "Open result", outbox = "Review outbox"
      case thread = "Open thread", recovered = "Recovered drafts"
    }
    let thread: String
    let source: EvidenceSource?
    let count: Int
    let caption: String
    let intent: Intent
    var action: String { intent.rawValue }
  }
  let items: [Item]
  let incomplete: Bool
  var unread: Int { items.reduce(0) { $0 + $1.count } }
  var working: Int { items.filter { $0.activity == .working }.count }
  var needsInput: Int { items.filter(\.needsInput).count }

  init(root: URL, account: String, threads: [String], activity: [String: Activity] = [:],
       pages: [String: Page]? = nil) {
    var result = [Item]()
    var budget = 32 * 1024 * 1024
    var limited = threads.count > Self.maxThreads
    var seen = Set<String>()
    for key in threads.prefix(Self.maxThreads) where seen.insert(key).inserted {
      let store = EvidenceStore(root: root, account: account, thread: key)
      let state = activity[key] ?? .idle
      let active = state == .working || state == .review
      let page = pages?[key]
      if pages != nil && page?.complete != true { limited = true }
      do {
        if FileManager.default.fileExists(atPath: store.url.path) {
          let size = try store.url.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? 0
          guard size <= budget else { throw EvidenceError.capacity }
          budget -= size
        } else if !active && page?.results.isEmpty != false { continue }
        var book = try store.read()
        do { try page?.apply(to: &book) } catch { limited = true }
        guard !book.sources.isEmpty || active else { continue }
        result.append(Item(thread: key, book: book, activity: state))
      } catch {
        limited = true
        if active { result.append(Item(thread: key, book: EvidenceBook(), activity: state)) }
      }
    }
    items = result.sorted {
      if $0.unsent != $1.unsent { return $0.unsent }
      if $0.needsInput != $1.needsInput { return $0.needsInput }
      if $0.changes.isEmpty != $1.changes.isEmpty { return !$0.changes.isEmpty }
      if $0.count != $1.count { return $0.count > $1.count }
      return $0.thread < $1.thread
    }
    incomplete = limited
  }

  /// A review, pending send or older draft cannot hide any of the thread's unread results.
  func unreadEntries(in thread: String) -> [Entry] {
    guard let item = items.first(where: { $0.thread == thread }) else { return [] }
    let changes = Set(item.changes.map(\.source))
    return item.unread.map { source in
      let suffix = changes.contains(source) ? " · Gap changed" : ""
      let caption = "\(source.label) · \(source.count) pairs" + suffix
      return Entry(thread: thread, source: source, count: item.count, caption: caption, intent: .result)
    }
  }

  func entries(_ scope: Scope, keeping selection: Entry? = nil) -> [Entry] {
    var rows = [Entry]()
    for item in items {
      func add(_ source: EvidenceSource?, _ caption: String, _ intent: Entry.Intent) {
        rows.append(Entry(thread: item.thread, source: source, count: item.count, caption: caption, intent: intent))
      }
      switch scope {
      case .drafts:
        for draft in item.drafts { add(draft, draft.label, .resume) }
      case .changed:
        for change in item.changes {
          let gap = String(format: "Δ %+.4g → %+.4g", change.prior, change.current)
          add(change.source, "\(gap) · \(change.source.count) pairs · #\(change.source.sequence)", .result)
        }
      case .review:
        if let pending = item.pending { add(pending, "Delivery unconfirmed · #\(pending.sequence)", .outbox) }
        if item.activity == .review { add(nil, "Review requested", .thread) }
        if item.recovered > 0 { add(item.latest, "\(item.recovered) recovered", .recovered) }
      case .all:
        let pinned = selection?.thread == item.thread ? selection?.source : nil
        if let pending = item.pending { add(pending, "Delivery unconfirmed", .outbox) }
        else if item.activity == .review { add(nil, "Review requested", .thread) }
        else if let latest = pinned.flatMap({ item.sources.contains($0) ? $0 : nil }) ?? item.latest {
          let changed = item.changes.contains { $0.source == latest }
          let label = changed ? "Gap changed · #\(latest.sequence)" : latest.label
          let state = item.activity == .working ? " · Working" : ""
          add(latest, "\(label) · \(latest.count) pairs\(state)", .result)
        } else if item.activity == .working {
          add(nil, Activity.working.rawValue, .thread)
        }
      }
    }
    return rows
  }
}

/// Only the public reference and outcome persist. A previous lookup never grants another.
struct EvidenceCitation: Codable, Equatable {
  enum Outcome: String, Codable { case offline, declined, unavailable, found }
  let identifier: String
  let outcome: Outcome
  let time: Date
  var title: String?

  static func abstract(_ id: String) -> URL? {
    guard id.utf8.count <= 15,
          id.range(of: #"\A[0-9]{2}(0[1-9]|1[0-2])\.[0-9]{4,5}(v[1-9][0-9]{0,3})?\z"#,
                   options: .regularExpression) != nil else { return nil }
    return URL(string: "https://arxiv.org/abs/" + id)
  }

  var valid: Bool {
    guard Self.abstract(identifier) != nil, (outcome == .found) == (title != nil) else { return false }
    guard let title else { return true }
    return !title.isEmpty && title.utf8.count <= 512 && title.rangeOfCharacter(from: .controlCharacters) == nil
  }

  var label: String {
    switch outcome {
    case .declined: return "Local proof · citation unchecked"
    case .offline: return "Citation unavailable offline · local proof retained"
    case .unavailable: return "Citation unavailable · local proof retained"
    case .found: return (title ?? identifier) + " · claim unchecked"
    }
  }

  /// The response is data. No web view, links, scripts or secondary resources are loaded.
  static func publicTitle(in head: String) -> String? {
    guard head.utf8.count <= 65_536,
          let tag = head.range(of: #"<meta\s+name=["']citation_title["']\s+content="[^"]{1,1024}""#,
                               options: [.caseInsensitive, .regularExpression]) else { return nil }
    let value = head[tag].dropLast().split(separator: "\"", omittingEmptySubsequences: false).last
    guard let value else { return nil }
    let title = value.split(whereSeparator: \.isWhitespace).joined(separator: " ")
      .replacingOccurrences(of: "&quot;", with: "\"").replacingOccurrences(of: "&amp;", with: "&")
    guard !title.isEmpty, title.utf8.count <= 512, title.rangeOfCharacter(from: .controlCharacters) == nil else {
      return nil
    }
    return title
  }
}

/// Two standardized symmetric errors. Correlation determines the probability of equal signs.
struct PoolingTrial: Codable, Equatable {
  var correlation: Int = 0
  var weight: Int = 50

  var valid: Bool { (-100...100).contains(correlation) && (0...100).contains(weight) }
  var same: Double { Double(100 + correlation) / 200 }
  var residual: Double { Double(abs(2 * weight - 100)) / 100 }
  var loss: Double { same + (1 - same) * residual }
  var benefit: Double { (1 - same) * (1 - residual) }
  var summary: String {
    "ρ = \(String(format: "%.2f", Double(correlation)/100)) · weights \(weight)% / \(100-weight)%"
  }
  var report: String {
    "Two symmetric unit errors · " + summary + "\nExpected absolute pooled loss \(String(format: "%.4f", loss))" +
      " · benefit \(String(format: "%.2f", 100 * benefit))%"
  }
  var interpretation: String {
    if weight == 0 || weight == 100 { return "One customer carries all the weight." }
    if correlation == 100 { return "Identical errors never cancel." }
    if correlation == -100 {
      return weight == 50 ? "Opposite errors always cancel." : "Opposite errors leave a residual loss."
    }
    if correlation == 0 && weight == 50 { return "Independent errors cancel half the time." }
    return String(format: "Opposite signs occur %.1f%% of the time.", (1 - same) * 100)
  }

  var formula: String {
    weight == 50 ? "Equal weights    ·    Benefit = (1 − ρ) / 2" : "Benefit = (1 − ρ)(1 − |2w − 1|) / 2"
  }

  enum Claim: String, CaseIterable {
    case errors = "A1", weights = "A2", cancellation = "L1", conclusion = "C1"
  }

  func title(_ claim: Claim) -> String {
    switch claim {
    case .errors: "Unit errors"
    case .weights: weight == 50 ? "Equal weights" : "Unequal weights"
    case .cancellation: weight == 50 ? "Opposite signs cancel" : "Residual loss"
    case .conclusion: weight == 50 ? "Loss = (1 + ρ) / 2" : "Expected pooled loss"
    }
  }

  func detail(_ claim: Claim) -> String {
    switch claim {
    case .errors:
      return "Each error is +1 or −1 with equal probability. Unequal magnitudes can leave a loss even with equal weights."
    case .weights:
      return "The weights are \(weight)% and \(100 - weight)%. Matching signs give an absolute error of 1."
    case .cancellation:
      return "Opposing signs leave |2w − 1| = \(String(format: "%.2f", residual)). Their probability is (1 − ρ) / 2."
    case .conclusion:
      let loss = weight == 50 ? "(1 + ρ) / 2" : "(1 + ρ) / 2 + (1 − ρ)|2w − 1| / 2"
      return "ρ = E[XY] = 2P(X = Y) − 1. Expected absolute loss is \(loss). Independence is unnecessary."
    }
  }
}
