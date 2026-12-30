import Foundation

/// A peer can save a later reading position while this window is still open.
/// Keep the current view steady until its reader moves or opens another result.
struct EvidenceViewport {
  private var held: (source: String, filter: EvidenceDraft.Filter, row: String?)?
  private var temporary = EvidenceDraft.Filter.all

  mutating func retain(_ prior: EvidenceDraft, after saved: EvidenceDraft) {
    guard prior.source == saved.source else { held = nil; return }
    guard held == nil, prior.topRow != saved.topRow || prior.filter != saved.filter else { return }
    held = (prior.source.id, prior.filter, prior.topRow)
  }

  func display(_ draft: EvidenceDraft, remembering: Bool) -> EvidenceDraft {
    var result = draft
    if let held, held.source == draft.source.id {
      result.filter = held.filter
      result.topRow = held.row
    }
    if !remembering { result.filter = temporary }
    return result
  }

  mutating func choose(_ filter: EvidenceDraft.Filter) {
    held = nil
    temporary = filter
  }

  mutating func move(to row: String, in draft: inout EvidenceDraft, remembering: Bool) {
    if remembering { draft.filter = display(draft, remembering: true).filter }
    draft.topRow = row
    held = nil
  }
}

extension EvidenceTotals {
  /// New binary comparisons use counts. An archived chart or message must reproduce its exact totals.
  static func measure(_ rows: [EvidenceSample.Row], binary: Bool, matching saved: Self?) throws -> Self {
    guard !rows.isEmpty else { throw EvidenceError.empty }
    let n = Double(rows.count)
    let left = binary ? rows.filter { $0.baseline == 1 }.count : nil
    let right = binary ? rows.filter { $0.candidate == 1 }.count : nil
    let higher = rows.filter { $0.difference > 0 }.count
    let lower = rows.filter { $0.difference < 0 }.count
    func totals(_ a: Double, _ b: Double, _ delta: Double) -> Self {
      Self(retained: rows.count, baseline: a, candidate: b, delta: delta, baselineWins: left,
           candidateWins: right, higher: higher, lower: lower)
    }
    if let left, let right {
      let measured = totals(Double(left) / n, Double(right) / n, Double(right - left) / n)
      if saved == nil || saved == measured { return measured }
    }
    // Continuous measurements and older receipts used this exact summation order.
    let a = rows.reduce(0.0) { $0 + $1.baseline / n }
    let b = rows.reduce(0.0) { $0 + $1.candidate / n }
    let delta = rows.reduce(0.0) { $0 + $1.difference / n }
    let measured = totals(a, b, delta)
    guard a.isFinite, b.isFinite, delta.isFinite, saved == nil || saved == measured
    else { throw EvidenceError.changed }
    return measured
  }
}

/// A screen-18 comparison always identifies two verified versions. A change to an
/// existing row cannot be reported as an additional measurement.
struct EvidenceVersionReview {
  struct Version {
    let draft: EvidenceDraft
    let full, filtered: EvidenceTotals

    init(_ draft: EvidenceDraft, in sample: EvidenceSample) throws {
      guard draft.source == sample.source else { throw EvidenceError.changed }
      self.draft = draft
      full = try sample.measure(EvidenceDraft(source: sample.source))
      filtered = try sample.measure(draft)
    }

    var label: String { "#\(draft.source.sequence)" }
    var details: String {
      let source = draft.source
      let heading = "\(label) · \(source.count) pairs"
      func measured(_ totals: EvidenceTotals) -> String {
        let means = totals.summary(source)
        return totals.baselineWins == nil ? means + " · Δ " + String(format: "%+.4g", totals.delta) : means
      }
      let before = measured(full)
      guard !draft.excluded.isEmpty else { return heading + "\n" + before }
      let ids = draft.excluded.sorted()
      let few = ids.prefix(4).joined(separator: ", ")
      let removed = ids.count > 4 ? "\(few) + \(ids.count - 4)" : few
      return [heading, before, "Without \(removed) · \(filtered.retained) retained",
              measured(filtered)].joined(separator: "\n")
    }
  }

  let original, alternative: Version
  let added, removed, revised: Int
  let proposed: EvidenceSample
  let savedCopy: EvidenceDraft?

  init(book: EvidenceBook, current: EvidenceSample, proposed: EvidenceSample) throws {
    guard let draft = book.current, current.source == draft.source,
          book.sources.contains(proposed.source), current.source.sequence < proposed.source.sequence,
          current.source.compatible(with: proposed.source) else { throw EvidenceError.incompatible }
    try book.estimates?[current.source.id]?.verify(current)
    try book.estimates?[proposed.source.id]?.verify(proposed)
    original = try Version(draft, in: current)
    let prior = book.drafts[proposed.source.id]
    let copy = try prior ?? draft.copy(to: proposed)
    alternative = try Version(copy, in: proposed)
    self.proposed = proposed
    savedCopy = prior
    let old = Dictionary(uniqueKeysWithValues: current.rows.map { ($0.id, $0) })
    let next = Dictionary(uniqueKeysWithValues: proposed.rows.map { ($0.id, $0) })
    added = next.keys.filter { old[$0] == nil }.count
    removed = old.keys.filter { next[$0] == nil }.count
    revised = next.values.filter { row in old[row.id].map { $0 != row } == true }.count
  }

  var changes: String {
    var lines = [String]()
    if added > 0 { lines.append(added == 1 ? "1 new pair" : "\(added) new pairs") }
    if removed > 0 { lines.append("\(removed) removed") }
    if revised > 0 { lines.append("\(revised) revised") }
    if lines.isEmpty { lines.append("Same pairs and values") }
    return lines.joined(separator: " · ")
  }

  var summary: String {
    let owner = "Draft cites " + original.label
    let detail = original.draft.excluded == alternative.draft.excluded ? nil : "Different exclusions"
    return [changes, owner, detail].compactMap { $0 }.joined(separator: " · ")
  }

  enum Choice: Equatable { case keep, copy }

  /// Later arrivals remain unread. A concurrent edit of either reviewed draft invalidates this decision.
  func applying(_ decision: Choice, to book: EvidenceBook) throws -> EvidenceBook {
    guard book.current == original.draft, book.drafts[proposed.source.id] == savedCopy,
          book.sources.contains(proposed.source) else { throw EvidenceError.conflict }
    var next = book
    switch decision {
    case .keep: next.markRead(proposed.source)
    case .copy:
      try next.select(proposed.source, copying: proposed)
      guard next.current == alternative.draft else { throw EvidenceError.changed }
    }
    return next
  }
}

/// A saved view holds its source identity, presentation and derived values only.
/// The original rows and both question drafts continue to belong to the thread.
struct EvidenceChart: Codable, Equatable {
  enum Mark: String, CaseIterable, Codable { case bars = "Bars", dots = "Dots" }
  enum Group: String, CaseIterable, Codable { case series = "Series", outcomes = "Outcomes" }
  struct Style: Codable, Equatable {
    var mark: Mark = .bars
    var group: Group = .series
    var rates = false
  }

  let source: EvidenceSource
  let excluded: Set<String>
  let totals: EvidenceTotals
  let style: Style
  var binary: Bool { totals.baselineWins != nil && totals.candidateWins != nil }

  init(_ sample: EvidenceSample, excluding ids: Set<String> = [], style: Style = Style()) throws {
    source = sample.source
    totals = try sample.measure(EvidenceDraft(source: sample.source, excluded: ids))
    excluded = ids
    self.style = style
    guard valid else { throw EvidenceError.changed }
  }

  var valid: Bool {
    guard source.valid, totals.retained == source.count - excluded.count, totals.retained > 0,
          excluded.allSatisfy({ !$0.isEmpty && $0.utf8.count <= 64 }),
          totals.baseline.isFinite, totals.candidate.isFinite, totals.delta.isFinite,
          (0...totals.retained).contains(totals.higher), (0...(totals.retained - totals.higher)).contains(totals.lower)
    else { return false }
    guard let a = totals.baselineWins, let b = totals.candidateWins else {
      return totals.baselineWins == nil && totals.candidateWins == nil && (!style.rates || style.group == .outcomes)
    }
    return (totals.lower...totals.retained).contains(a) && (totals.higher...totals.retained).contains(b)
      && a - totals.lower == b - totals.higher && totals.higher <= totals.retained - a
  }

  func verify(_ sample: EvidenceSample) throws {
    guard valid else { throw EvidenceError.changed }
    let draft = EvidenceDraft(source: source, excluded: excluded)
    _ = try sample.measure(draft, matching: totals)
  }

  var details: String {
    let filter = excluded.isEmpty ? "All pairs" : "\(excluded.count) excluded"
    return "\(source.label) · \(totals.retained) pairs · \(filter)"
  }

  struct Bar: Equatable {
    let name: String
    let value: Double
    let label: String
  }

  var bars: [Bar] {
    func count(_ name: String, _ n: Int) -> Bar {
      if !style.rates { return Bar(name: name, value: Double(n), label: String(n)) }
      let percent = Double(n) * 100 / Double(totals.retained)
      return Bar(name: name, value: percent, label: String(format: "%.2f%%", percent))
    }
    if style.group == .outcomes {
      if let a = totals.baselineWins {
        let both = a - totals.lower
        let neither = totals.retained - a - totals.higher
        return [count("Both", both), count(source.candidate + " only", totals.higher),
                count(source.baseline + " only", totals.lower), count("Neither", neither)]
      }
      return [count("Higher", totals.higher), count("Lower", totals.lower),
              count("Equal", totals.retained - totals.higher - totals.lower)]
    }
    if let a = totals.baselineWins, let b = totals.candidateWins {
      return [count(source.candidate, b), count(source.baseline, a)]
    }
    return [Bar(name: source.candidate, value: totals.candidate, label: String(format: "%.5g", totals.candidate)),
            Bar(name: source.baseline, value: totals.baseline, label: String(format: "%.5g", totals.baseline))]
  }
}

/// A restore appends a snapshot. A pin names a specific version, even after a refresh.
/// A revision includes metadata-only changes so an old sheet cannot undo a newer decision.
struct EvidenceChartHistory: Codable, Equatable {
  private(set) var revision = UUID()
  private(set) var versions: [EvidenceChart]
  private(set) var pinned: Int?
  private(set) var archived = false
  var current: EvidenceChart? { versions.last }

  init(_ chart: EvidenceChart) { versions = [chart] }

  func valid(in sources: Set<EvidenceSource>) -> Bool {
    guard let current, (1...64).contains(versions.count),
          pinned.map({ (1...versions.count).contains($0) }) ?? true else { return false }
    return versions.allSatisfy { $0.valid && sources.contains($0.source) && $0.source.compatible(with: current.source) }
  }

  enum Change {
    case edit(EvidenceChart), refresh(EvidenceChart), restore(Int), pin, archive, undo
  }

  func applying(_ change: Change) throws -> Self {
    guard let current else { throw EvidenceError.damaged }
    var result = self
    result.revision = UUID()
    if case .undo = change {
      guard archived else { throw EvidenceError.conflict }
      result.archived = false
      return result
    }
    guard !archived else { throw EvidenceError.unavailable }
    switch change {
    case .edit(let next):
      guard next.source == current.source, next.valid, next != current else { throw EvidenceError.changed }
      result.versions.append(next)
    case .refresh(let next):
      guard next.source.sequence > current.source.sequence, next.source.compatible(with: current.source),
            next.valid, next.style == current.style, next.excluded == current.excluded,
            next.binary == current.binary else { throw EvidenceError.incompatible }
      result.versions.append(next)
    case .restore(let number):
      guard number > 0, number < versions.count else { throw EvidenceError.unavailable }
      result.versions.append(versions[number - 1])
    case .pin: result.pinned = pinned == versions.count ? nil : versions.count
    case .archive: result.archived = true
    case .undo: throw EvidenceError.conflict
    }
    guard result.versions.count <= 64 else { throw EvidenceError.capacity }
    return result
  }
}

extension EvidenceBook {
  func chart(for source: EvidenceSource) -> EvidenceChartHistory? {
    charts?.first { $0.current?.source.compatible(with: source) == true }
  }

  var validCharts: Bool {
    guard let charts else { return true }
    let known = Set(sources)
    guard charts.count <= 32 else { return false }
    for (index, item) in charts.enumerated() {
      guard item.valid(in: known), let source = item.current?.source,
            !charts.prefix(index).contains(where: { $0.current?.source.compatible(with: source) == true }) else {
        return false
      }
    }
    return true
  }

  func replacingChart(_ prior: EvidenceChartHistory?, with next: EvidenceChartHistory) throws -> Self {
    guard let source = next.current?.source, next.valid(in: Set(sources)), prior == chart(for: source),
          prior?.revision != next.revision, next.versions.starts(with: prior?.versions ?? []) else {
      throw EvidenceError.conflict
    }
    var updated = self
    var all = charts ?? []
    if let prior, let index = all.firstIndex(of: prior) { all[index] = next }
    else {
      guard all.count < 32 else { throw EvidenceError.capacity }
      all.append(next)
    }
    updated.charts = all
    return updated
  }
}
