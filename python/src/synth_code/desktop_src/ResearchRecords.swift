import AppKit
import Foundation

/// What the Research panel shows of Forge, Rhodes and Index, and the words it shows it in.
/// An id, a digest and a stored code stay out of sight: a record is named by its title.

// MARK: - Canonical Models & Ordering

enum ResearchHostMode: Equatable, Sendable { case standaloneLite, unifiedNotebook }

enum ResearchEntryKind: String, CaseIterable, Sendable {
  case forge, rhodes, index, hillclimb
  static let canonicalOrder: [ResearchEntryKind] = [.forge, .rhodes, .index, .hillclimb]
  static let litePlugins: [ResearchEntryKind] = [.forge, .rhodes, .index]
  var isLite: Bool { self != .hillclimb }
  var sidebarTitle: String { switch self { case .forge: "Forge"; case .rhodes: "Rhodes"; case .index: "Index"; case .hillclimb: "Hillclimb" } }
  var pickerTitle: String { sidebarTitle }
  var symbolName: String { switch self { case .forge: "doc.text"; case .rhodes: "flask"; case .index: "magnifyingglass"; case .hillclimb: "chart.line.uptrend.xyaxis" } }
  var unifiedNotebookTarget: String? { switch self { case .forge: "evidence"; case .rhodes: "experiment"; case .index: "palette"; case .hillclimb: nil } }
}

enum ResearchSurfaceKind: Equatable, Sendable {
  case plugins, forge, rhodes, index
  var headerTitle: String { switch self { case .plugins: "Plugins"; case .forge: "Forge"; case .rhodes: "Rhodes"; case .index: "Index" } }
  var unifiedNotebookTarget: String? { switch self { case .forge: "evidence"; case .rhodes: "experiment"; case .index: "palette"; case .plugins: nil } }
}

struct ResearchSidebarState: Equatable, Sendable {
  var installed: Set<ResearchEntryKind> = []
  var enabled: Set<ResearchEntryKind> = []
  var collapsed: Bool = false
  /// Why the newer version of a plugin that is on waits, in the terminal's words. Only the session knows it.
  var updates: [ResearchEntryKind: String] = [:]
  var orderedVisibleEntries: [ResearchEntryKind] { ResearchEntryKind.canonicalOrder.filter { enabled.contains($0) } }
  func visibleEntries(hostMode: ResearchHostMode) -> [ResearchEntryKind] { hostMode == .unifiedNotebook ? orderedVisibleEntries.filter { !$0.isLite } : orderedVisibleEntries }
  func isEnabled(_ kind: ResearchEntryKind) -> Bool { enabled.contains(kind) }
  func stateTitle(_ kind: ResearchEntryKind) -> String {
    guard isEnabled(kind) else { return installed.contains(kind) ? "Off" : "Not installed" }
    return updates[kind].map { "On · " + $0 } ?? "On"
  }
  static func fromRPC(_ dict: Object, collapsed: Bool) -> ResearchSidebarState {
    let inst = Set((dict["installed"] as? [String] ?? []).compactMap(ResearchEntryKind.init(rawValue:)))
    let en = Set((dict["enabled"] as? [String] ?? []).compactMap(ResearchEntryKind.init(rawValue:)))
    var updates = [ResearchEntryKind: String]()
    for row in dict["picker"] as? [Object] ?? [] {
      if let id = row["id"] as? String, let kind = ResearchEntryKind(rawValue: id) { updates[kind] = row["update"] as? String }
    }
    return ResearchSidebarState(installed: inst, enabled: en, collapsed: collapsed, updates: updates)
  }
}

// MARK: - Forge

struct ResearchForgeSummary: Equatable, Sendable { let id, kind, title, digest: String; let revision: Int }
struct ResearchForgeRevision: Equatable, Sendable { let id, title, digest: String; let revision: Int; var rowLabel: String { "v\(revision) · \(title)" } }
struct ResearchForgeDetail: Equatable, Sendable {
  let id, kind, title, body, digest: String; let revision: Int; var links: [ResearchForgeLink]; let evidencePath, evidenceState: String?
}
struct ResearchForgeGraphNode: Equatable, Sendable { let id: String; let links: [ResearchForgeLink] }

/// The relations Forge accepts between two records.
enum ForgeRelation: String, CaseIterable, Sendable {
  case supports, contradicts, tests, reports
  case derivedFrom = "derived_from"
}

/// A link of the shown record: one it made, or one that another record made to it.
struct ResearchForgeLink: Equatable, Sendable {
  enum Direction: Sendable { case made, received }

  let id, title: String; let revision: Int; let relation: ForgeRelation; let direction: Direction

  var words: String {
    switch (relation, direction) {
    case (.supports, .made): "Supports"
    case (.supports, .received): "Supported by"
    case (.contradicts, .made): "Contradicts"
    case (.contradicts, .received): "Contradicted by"
    case (.tests, .made): "Tests"
    case (.tests, .received): "Tested by"
    case (.reports, .made): "Reports"
    case (.reports, .received): "Reported by"
    case (.derivedFrom, .made): "From"
    case (.derivedFrom, .received): "Leads to"
    }
  }

  /// One link as Forge answers it. TITLES names the records of the list; the lineage answer names them itself.
  init?(_ row: [String: Any], _ direction: Direction, titles: [String: String]) {
    guard let id = row["id"] as? String, let relation = (row["relation"] as? String).flatMap(ForgeRelation.init(rawValue:)),
          let revision = row["revision"] as? Int else { return nil }
    self.id = id; self.revision = revision; self.relation = relation; self.direction = direction
    title = row["title"] as? String ?? titles[id] ?? "Record not listed"
  }

  static func list(_ value: Any?, _ direction: Direction, titles: [String: String] = [:]) -> [ResearchForgeLink] {
    (value as? [[String: Any]] ?? []).compactMap { ResearchForgeLink($0, direction, titles: titles) }
  }
}

// MARK: - Rhodes

/// Who answered a trial, as Rhodes writes it. The words are those of the terminal's `trial_answers.AnswersFrom`.
enum AnswersFrom: String, CaseIterable, Sendable {
  case synth, codex, fixture
  case standIn = "stand_in"
  /// A Rhodes from before this field, or a value this app does not know. Neither is proof of a real model.
  case unknown = "not_said"

  init(stored: Any?) { self = (stored as? String).flatMap(AnswersFrom.init(rawValue:)) ?? .unknown }

  /// The word beside a model or a score. A real model needs none.
  var word: String? {
    switch self {
    case .synth, .codex, .fixture: nil
    case .standIn: "Stand-in"
    case .unknown: "Source unknown"
    }
  }
  func after(_ name: String) -> String { [name, word].compactMap { $0 }.joined(separator: " · ") }
}

struct ResearchRhodesSummary: Equatable, Sendable {
  let id, state, model: String; let total, finished: Int; let score: Double?; let answersFrom: AnswersFrom
  var stateTitle: String { state.capitalized }
  var rowTitle: String { [answersFrom.word, stateTitle].compactMap { $0 }.joined(separator: " · ") }
  var isRunning: Bool { state == "running" }
  var isCompleted: Bool { state == "completed" }
  var progress: String { "\(finished) of \(total)" }
  /// A trial without a finished rollout has no score, and says no number.
  var scoreLabel: String? { score.map { "Exact match \(Int(($0 * 100).rounded()))%" } }
}
struct ResearchRhodesDetail: Equatable, Sendable {
  let summary: ResearchRhodesSummary; let cause: TrialCause?; let traceLines: [String]
  let orchestraDecision: String?; let orchestraSequence: Int?; var replayStatus: String?; var compareStatus: String?
}

/// Why a trial ended before its last rollout, from the code Rhodes stores with it. The words are those of the terminal's
/// `trial_answers.CAUSES`, code for code; the app keeps them because it also reads trials without a session.
enum TrialCause: String, CaseIterable, Sendable {
  case unavailable = "provider_unavailable"
  case refused = "provider_refused"
  case timedOut = "provider_timed_out"
  case exited = "provider_exit"
  case unexpectedReceipt = "unexpected_receipt"
  case incompleteReceipt = "incomplete_receipt"
  case missingAnswer = "missing_answer"
  case notInstalled = "synth_code_unavailable"
  case standInReceipt = "stand_in_receipt"
  case providerReceipt = "provider_receipt_in_stand_in_trial"
  case tokenLimit = "token_limit_reached"
  case tokensMissing = "token_usage_missing"
  case runner = "runner_error"
  case worker = "worker_timeout"
  case disabled
  case controller = "orchestra_failed"
  case notStopped = "orchestra_cancel_failed"
  case controllerRefused = "orchestra_refused"
  case controllerMissing = "orchestra_cli_unavailable"
  case diverged = "orchestra_diverged"
  case notApproved = "dispatch_denied"
  case invalidDecision = "invalid_decision"
  case otherStart = "missing_or_duplicate_start"
  case journalConflict = "journal_conflict"
  case unsafeJournal = "unsafe_journal"
  case other

  /// Nil when Rhodes stored no cause. A cause this app does not know is said to be unknown.
  init?(stored: String?) {
    guard let stored, !stored.isEmpty else { return nil }
    self = TrialCause(rawValue: stored) ?? .other
  }

  var words: String {
    switch self {
    case .unavailable: "Model not available"
    case .refused: "Model refused"
    case .timedOut: "Model timed out"
    case .exited: "Model stopped early"
    case .unexpectedReceipt: "Another model answered"
    case .incompleteReceipt: "Usage not reported"
    case .missingAnswer: "No answer from the model"
    case .notInstalled: "Synth Code not found"
    case .standInReceipt: "A stand-in answered"
    case .providerReceipt: "A provider answered in a stand-in trial"
    case .tokenLimit: "Token limit reached"
    case .tokensMissing: "Tokens not counted"
    case .runner: "Runner failed"
    case .worker: "Runner stopped answering"
    case .disabled: "Rhodes turned off"
    case .controller: "Controller failed"
    case .notStopped: "Controller did not stop"
    case .controllerRefused: "Controller refused"
    case .controllerMissing: "Controller unavailable"
    case .diverged: "Replay mismatch"
    case .notApproved: "Controller did not approve the next case"
    case .invalidDecision: "Controller decision not accepted"
    case .otherStart: "Controller has another start"
    case .journalConflict: "Journal conflict"
    case .unsafeJournal: "Journal not safe to open"
    case .other: "Cause not known"
    }
  }
}

/// A rollout of the trace in one line: what came of it, and how long it took.
func rolloutLine(_ step: [String: Any]) -> String {
  let number = (step["step"] as? Int).map { "Rollout \($0 + 1)" } ?? "Rollout"
  let result = (step["matched"] as? Int).map { $0 == 0 ? "Missed" : "Passed" }
  return [number, result, (step["elapsed_ms"] as? Int).map(elapsedLabel)].compactMap { $0 }.joined(separator: " · ")
}

func elapsedLabel(_ milliseconds: Int) -> String {
  if milliseconds < 1_000 { return "\(milliseconds) ms" }
  let seconds = Double(milliseconds) / 1_000
  return seconds < 60 ? String(format: "%.1f s", seconds) : "\(Int(seconds) / 60) min \(Int(seconds) % 60) s"
}

// MARK: - Index

struct ResearchIndexHit: Equatable, Sendable { let ref, sha, excerpt: String }
struct ResearchIndexDocument: Equatable, Sendable { let ref, sha: String; let body, summary, statusBadge: String? }

struct ResearchIndexSession: Equatable, Sendable {
  var query = ""; var sourceFilter: String?; var hits: [ResearchIndexHit] = []
  var searched = false; var selectedRef: String?; var opened: ResearchIndexDocument?

  mutating func recordSearch(query: String, hits: [ResearchIndexHit]) {
    self.query = query; self.hits = hits; searched = true; opened = nil
    if let sel = selectedRef, !hits.contains(where: { $0.ref == sel }) { selectedRef = hits.first?.ref }
    else if selectedRef == nil { selectedRef = hits.first?.ref }
  }
  mutating func openResult(_ hit: ResearchIndexHit, document: ResearchIndexDocument) { selectedRef = hit.ref; opened = document }
  mutating func returnToResults() { opened = nil }
}

/// The name of an indexed source, from its `file:PATH`, `forge:ID@REVISION` or `rhodes:TRIAL@STEP`.
struct ResearchSourceName: Equatable, Sendable {
  let title, origin: String

  init(ref: String, titles: [String: String]) {
    let parts = ref.split(separator: ":", maxSplits: 1, omittingEmptySubsequences: false).map(String.init)
    let rest = parts.count == 2 ? parts[1] : ref
    let mark = rest.lastIndex(of: "@")
    let name = mark.map { String(rest[..<$0]) } ?? rest
    let number = mark.flatMap { Int(rest[rest.index(after: $0)...]) }
    switch ResearchEntryKind(rawValue: parts[0]) {
    case .forge:
      title = titles[name] ?? "Record not listed"
      origin = ["Forge", number.map { "v\($0)" }].compactMap { $0 }.joined(separator: " · ")
    case .rhodes:
      title = name
      origin = ["Rhodes", number.map { "Rollout \($0 + 1)" }].compactMap { $0 }.joined(separator: " · ")
    case .index, .hillclimb, nil:
      title = rest
      origin = "File"
    }
  }
}

/// The search marks each match as `[word]`. The panel sets a match in bold instead, and keeps the brackets of the source.
@MainActor
func excerptText(_ excerpt: String, query: String) -> NSAttributedString {
  let plain: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11), .foregroundColor: WorkspaceType.muted]
  let bold: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11, weight: .semibold), .foregroundColor: NSColor.labelColor]
  // The index matches word stems, so "studies" answers "study".
  let stems = query.lowercased().split(whereSeparator: { !$0.isLetter && !$0.isNumber }).map { String($0.prefix(max(3, $0.count - 3))) }
  let text = NSMutableAttributedString()
  var rest = excerpt.trimmingCharacters(in: .whitespacesAndNewlines)[...]
  while let open = rest.firstIndex(of: "["), let close = rest[open...].firstIndex(of: "]") {
    let word = rest[rest.index(after: open)..<close]
    text.append(NSAttributedString(string: String(rest[..<open]), attributes: plain))
    if stems.contains(where: { word.lowercased().hasPrefix($0) }) {
      text.append(NSAttributedString(string: String(word), attributes: bold))
    } else {
      text.append(NSAttributedString(string: "[\(word)]", attributes: plain))
    }
    rest = rest[rest.index(after: close)...]
  }
  text.append(NSAttributedString(string: String(rest), attributes: plain))
  return text
}
