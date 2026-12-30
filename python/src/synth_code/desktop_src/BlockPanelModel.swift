import Foundation
import SwiftUI

// MARK: - Rows

/// One cell of a named column, as it is drawn.
struct BlockCell: Equatable, Sendable {
  let text: String
  let isNumber: Bool
  /// Nobody has given it a value yet.
  let isMissing: Bool
}

/// A named column of a table, beside its label and value. `block_columns.Column` is its twin.
struct BlockColumn: Equatable, Sendable {
  enum Kind: Equatable, Sendable {
    case text
    case number(unit: String)
    /// The closed list, in the order that the column sorts in.
    case state([String])
  }

  static let most = 4
  static let missing = BlockCell(text: "—", isNumber: false, isMissing: true)

  let name: String
  let title: String
  let kind: Kind

  init?(_ value: MacPillJSONValue) {
    guard case .object(let fields) = value, case .string(let name) = fields["name"], !name.isEmpty,
      case .string(let title) = fields["title"], !title.isEmpty, title.utf8.count <= 80,
      case .string(let kind) = fields["kind"] else { return nil }
    let own: String?
    switch kind {
    case "text":
      own = nil
      self.kind = .text
    case "number":
      own = "unit"
      guard case .string(let unit) = fields["unit"], unit.utf8.count <= 16 else { return nil }
      self.kind = .number(unit: unit)
    case "state":
      own = "states"
      guard case .array(let items) = fields["states"], (1...8).contains(items.count) else { return nil }
      let states = items.compactMap { item -> String? in
        if case .string(let state) = item { return state }
        return nil
      }
      guard states.count == items.count, Set(states).count == states.count else { return nil }
      self.kind = .state(states)
    default: return nil
    }
    guard Set(fields.keys) == Set(["name", "title", "kind"] + [own].compactMap { $0 }) else { return nil }
    self.name = name
    self.title = title
  }

  var heading: String {
    if case .number(let unit) = kind, !unit.isEmpty { return "\(title) (\(unit))" }
    return title
  }

  var isNumber: Bool {
    if case .number = kind { return true }
    return false
  }

  /// `nil` when the column does not hold this value.
  func cell(_ value: MacPillJSONValue) -> BlockCell? {
    switch (value, kind) {
    case (.null, _): return Self.missing
    case (.int(let number), .number) where abs(Double(number)) <= 1e15:
      return BlockCell(text: String(number), isNumber: true, isMissing: false)
    case (.double(let number), .number) where abs(number) <= 1e15:
      let text = number.rounded() == number ? String(Int64(number)) : String(number)
      return BlockCell(text: text, isNumber: true, isMissing: false)
    case (.string(let text), .text) where !text.isEmpty && text.utf8.count <= 160:
      return BlockCell(text: text, isNumber: false, isMissing: false)
    case (.string(let text), .state(let states)) where states.contains(text):
      return BlockCell(text: text, isNumber: false, isMissing: false)
    default: return nil
    }
  }

  func spoken(_ cell: BlockCell) -> String {
    if cell.isMissing { return "\(title) no value" }
    if case .number(let unit) = kind, !unit.isEmpty {
      return "\(title) \(cell.text)\(["%", "°"].contains(unit) ? "" : " ")\(unit)"
    }
    return "\(title) \(cell.text)"
  }

  /// The columns of a panel, none for the two-field form, and `nil` for a form this app does not read.
  static func read(_ data: [String: MacPillJSONValue], _ style: NativeDataPanel.Style) -> [BlockColumn]? {
    guard let schema = data["schema"] else { return data["columns"] == nil ? [] : nil }
    guard schema == .string(BlockSchema.widePanel), style == .table, case .array(let items) = data["columns"],
      (1...most).contains(items.count) else { return nil }
    let columns = items.compactMap(BlockColumn.init)
    guard columns.count == items.count, Set(columns.map(\.name)).count == columns.count else { return nil }
    return columns
  }

  /// One row's cells in the order of COLUMNS, or `nil` when they do not match.
  static func cells(_ columns: [BlockColumn], _ fields: MacPillJSONValue?) -> [BlockCell]? {
    guard !columns.isEmpty else { return fields == nil ? [] : nil }
    guard case .object(let fields) = fields, fields.count == columns.count else { return nil }
    let cells = columns.compactMap { column in fields[column.name].flatMap(column.cell) }
    return cells.count == columns.count ? cells : nil
  }
}

// Structured owner data never needs a WebKit navigation or a script bridge.
struct NativeDataPanel: Equatable, Sendable {
  enum Style: String, Sendable { case bars, metrics, table }
  struct Row: Equatable, Sendable {
    let label: String
    let value: String
    let number: Double?
    let failed: Bool
    /// One for each named column, in their order.
    var cells: [BlockCell] = []
  }
  let style: Style
  let subtitle: String
  /// Stands once, in the heading. Only a number has it: "unavailable" is no number of seconds.
  let unit: String
  let columns: [BlockColumn]
  let rows: [Row]
  let scale: Double

  /// Distinguish genuine failure labels ("failed", "error: timeout", "exit 1") from numeric metrics
  /// whose label starts with "err" or "fail" (e.g. "error 0.02", "error rate 0.03%", "err = 0.01").
  static func valueIndicatesFailure(_ value: String) -> Bool {
    let lower = value.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !lower.isEmpty else { return false }
    if lower == "unscored" || lower.hasPrefix("exit ") || lower.hasPrefix("timeout")
      || lower.hasPrefix("timed out")
    {
      return true
    }
    let hasNumericMetric: (String) -> Bool = { rest in
      let cleaned = rest.trimmingCharacters(in: CharacterSet(charactersIn: " :=-"))
      if cleaned.hasPrefix("rate ") || cleaned.hasPrefix("rate:") || cleaned.hasPrefix("bound") {
        return true
      }
      guard let first = cleaned.first else { return false }
      return first.isNumber || first == "." || first == "+" || first == "-"
    }
    if lower == "err" || lower == "error" || lower == "fail" || lower == "failed" || lower == "failure" {
      return true
    }
    for prefix in ["error", "err", "failure", "failed", "fail"] {
      if lower.hasPrefix(prefix) {
        let rest = String(lower.dropFirst(prefix.count))
        guard let next = rest.first, next == " " || next == ":" || next == "=" || next == "-" else {
          continue
        }
        return !hasNumericMetric(rest)
      }
    }
    return false
  }

  private static let failedStatuses: Set<String> = [
    "failed", "errored", "error", "timeout", "timed_out",
    "cancelled", "canceled", "unscored", "refused",
  ]

  private static func failedSummary(
    rawString: String?,
    errorText: String?,
    exitCode: Double?,
    rawStatus: String
  ) -> String {
    if let value = rawString, !value.isEmpty, value.utf8.count <= 160 {
      return value
    }
    if let err = errorText, !err.isEmpty {
      let combined = "Failed · \(err)"
      if combined.utf8.count <= 160 { return combined }
      return String(combined.prefix(157)) + "…"
    }
    if let code = exitCode, code.isFinite, code != 0 {
      return "Failed (exit \(Int64(code.rounded())))"
    }
    if !rawStatus.isEmpty { return humanLabel(rawStatus.lowercased()) }
    return "Failed"
  }

  init?(_ payload: [String: MacPillJSONValue]?) {
    guard payload?["managed_by"]?.stringValue == "core_swift",
      case .object(let data) = payload?["native_panel"],
      let style = Style(rawValue: data["style"]?.stringValue ?? ""),
      let subtitle = data["subtitle"]?.stringValue, subtitle.utf8.count <= 160,
      let unit = data["unit"]?.stringValue, unit.utf8.count <= 16,
      case .array(let items) = data["rows"], (1...24).contains(items.count),
      let columns = BlockColumn.read(data, style) else { return nil }
    var rows: [Row] = []
    for item in items {
      guard case .object(let fields) = item, let label = fields["label"]?.stringValue,
        !label.isEmpty, label.utf8.count <= 80,
        let cells = BlockColumn.cells(columns, fields["fields"]) else { return nil }
      let rawStatus = (
        fields["status"]?.stringValue
        ?? fields["outcome"]?.stringValue
        ?? fields["measurement"]?.stringValue
        ?? fields["grade_kind"]?.stringValue
        ?? ""
      ).lowercased()
      let exitCode = fields["exit_status"]?.doubleValue ?? fields["exit_code"]?.doubleValue
      let hasFailedExit = exitCode.map { $0.isFinite && $0 != 0 } ?? false
      let rawString = fields["value"]?.stringValue
      let stringIndicatesFailure = rawString.map(Self.valueIndicatesFailure) ?? false
      let isFailed =
        Self.failedStatuses.contains(rawStatus)
        || hasFailedExit
        || (fields["failed"]?.boolValue == true)
        || stringIndicatesFailure
      let number = fields["value"]?.doubleValue
      if let n = number, n.isFinite, abs(n) <= 1e15 {
        let invalidBarNumber = style == .bars && (n < 0 || (unit == "%" && n > 100))
        if invalidBarNumber && !isFailed { return nil }
        let text = n.rounded() == n ? String(Int64(n)) : String(n)
        if isFailed {
          let badge = Self.failedSummary(
            rawString: nil,
            errorText: fields["error"]?.stringValue,
            exitCode: exitCode,
            rawStatus: rawStatus)
          rows.append(
            Row(
              label: label,
              value: "\(text) · \(badge)",
              number: invalidBarNumber ? nil : n,
              failed: true))
        } else {
          rows.append(Row(label: label, value: text, number: n, failed: false))
        }
      } else if isFailed {
        let text = Self.failedSummary(
          rawString: rawString,
          errorText: fields["error"]?.stringValue,
          exitCode: exitCode,
          rawStatus: rawStatus)
        rows.append(Row(label: label, value: text, number: nil, failed: true))
      } else if style != .bars, let value = rawString, value.utf8.count <= 160 {
        rows.append(Row(label: label, value: value, number: nil, failed: false))
      } else {
        return nil
      }
      rows[rows.count - 1].cells = cells
    }
    self.style = style
    self.columns = columns
    self.subtitle = subtitle
    self.unit = unit
    self.rows = rows
    let peak = rows.compactMap(\.number).max() ?? 0
    self.scale = unit == "%" ? 100 : (peak > 0 ? peak : 1)
  }
}

extension NativeDataPanel {
  /// VALUE read aloud, away from the heading that holds the unit.
  func spoken(_ row: Row) -> String {
    ([value(row)] + zip(columns, row.cells).map { $0.spoken($1) }).joined(separator: ", ")
  }

  private func value(_ row: Row) -> String {
    row.number == nil || row.failed || unit.isEmpty ? row.value : row.value + (["%", "°"].contains(unit) ? "" : " ") + unit
  }
}

// MARK: - Panel content

/// What one data panel draws.
enum NativePanelContent: Equatable, Sendable {
  /// Written by 0.0.6: rows only, no controls.
  case plain(NativeDataPanel)
  case block(BlockRows)
  case refused(BlockDecodeRefusal)

  /// `nil` when the payload holds no native rows, so the panel is not a data panel.
  init?(payload: [String: MacPillJSONValue]?, block: BlockField) {
    guard let panel = NativeDataPanel(payload) else { return nil }
    switch block {
    case .absent:
      self = .plain(panel)
    case .refused(let refusal):
      self = .refused(refusal)
    case .present(let block, let state):
      switch BlockRows.join(panel, block, state) {
      case .success(let rows): self = .block(rows)
      case .failure(let refusal): self = .refused(refusal)
      }
    }
  }

  /// The state the header shows. `nil` when none was published.
  var state: BlockState? {
    switch self {
    case .plain: return nil
    case .block(let rows): return rows.state
    case .refused: return .unread
    }
  }

  /// The rows on screen, in the order drawn.
  var drawn: [NativeDataPanel.Row] {
    switch self {
    case .plain(let panel): return panel.rows
    case .block(let rows): return rows.drawn.map(\.row)
    case .refused: return []
    }
  }
}

/// The rows of a panel under the ids and order of its projection. This app never sorts or filters.
struct BlockRows: Equatable, Sendable {
  struct Item: Equatable, Sendable, Identifiable {
    let id: RowID
    let row: NativeDataPanel.Row
  }

  let panel: NativeDataPanel
  let block: PanelBlock
  let state: BlockState?
  let drawn: [Item]

  static func join(
    _ panel: NativeDataPanel, _ block: PanelBlock, _ state: BlockState?
  ) -> Result<BlockRows, BlockDecodeRefusal> {
    guard block.kind.style == panel.style else {
      return .failure(.kindMismatch(block: block.kind, panel: panel.style))
    }
    guard block.rowIDs.count == panel.rows.count else {
      return .failure(.rowCount(ids: block.rowIDs.count, rows: panel.rows.count))
    }
    let columns = Set(panel.columns.map(\.name))
    if let stray = block.view.columns.first(where: { !columns.contains($0) }) {
      return .failure(.columnUnknown(stray))
    }
    let named = Dictionary(uniqueKeysWithValues: zip(block.rowIDs, panel.rows))
    let drawn = block.visible.compactMap { id in named[id].map { Item(id: id, row: $0) } }
    return .success(BlockRows(panel: panel, block: block, state: state, drawn: drawn))
  }

  /// "n of m", only while rows are hidden.
  var hiddenCount: String? {
    drawn.count < panel.rows.count ? "\(drawn.count) of \(panel.rows.count)" : nil
  }
}

// MARK: - Adding a draft to the message

enum MessageRefusal: BlockRefusal {
  case unavailable
  case busy
  case full

  var code: String {
    switch self {
    case .unavailable: return "message_unavailable"
    case .busy: return "message_busy"
    case .full: return "message_full"
    }
  }

  var label: String {
    switch self {
    case .unavailable: return "Message unavailable"
    case .busy: return "Message busy"
    case .full: return "Message full"
    }
  }

  var cause: String { label }
}

enum MessagePlacement: Equatable, Sendable {
  case placed
  case refused(MessageRefusal)
}

enum MessageDraft {
  /// The typed text always stays first and unchanged. `nil` when both do not fit.
  static func adding(_ draft: String, to typed: String, limit: Int) -> String? {
    let gap = typed.isEmpty || typed.hasSuffix("\n") ? "" : "\n"
    let message = typed + gap + draft
    return message.utf8.count <= limit ? message : nil
  }
}

// MARK: - Panel state

/// One call this app sent. Only an answer that names its id settles it.
struct SentCall: Equatable, Sendable {
  let id: CallID
  let call: BlockCall
}

struct RefusedCall: Equatable, Sendable {
  let sent: SentCall
  let reason: BlockCallRefusal
}

enum RowHighlight: Equatable, Sendable {
  case none
  case saved
  case waiting
  case refused(BlockCallRefusal)
}

enum DraftState: Equatable, Sendable {
  case none
  case offered(String)
  case added(String)
  case refused(String, MessageRefusal)
}

enum BlockStep: Sendable { case previous, next }

@MainActor
final class BlockPanelModel: ObservableObject {
  nonisolated static let replyWait: TimeInterval = 3
  nonisolated static let typingPause: TimeInterval = 0.25
  nonisolated static let refusalTime: TimeInterval = 8

  @Published private(set) var content: NativePanelContent
  @Published private(set) var waiting: [SentCall] = []
  /// The last refusal, shown until the next call or for `refusalTime`.
  @Published private(set) var refused: RefusedCall? { didSet { if refused != oldValue { expireRefusal() } } }
  @Published private(set) var draft: DraftState
  @Published private(set) var filterText: String
  /// `nil` when this panel has no message box to reach.
  @Published var messageBox: ((String) -> MessagePlacement)?

  private let send: (String) throws -> Void
  private var replyDeadline: DispatchWorkItem?
  private var typingDeadline: DispatchWorkItem?
  private var refusalDeadline: DispatchWorkItem?
  private var editingFilter = false

  init(_ content: NativePanelContent, send: @escaping (String) throws -> Void) {
    self.content = content
    self.send = send
    draft = Self.offer(content)
    filterText = Self.savedLabel(content)
  }

  var rows: BlockRows? {
    switch content {
    case .block(let rows): return rows
    case .plain, .refused: return nil
    }
  }

  /// The projection decides: its view is what is saved, and its answers settle the calls of this app.
  func show(_ next: NativePanelContent) {
    guard next != content else { return }
    let proposed = Self.offer(next)
    if proposed != Self.offer(content) { draft = proposed }
    content = next
    settle()
    if !editingFilter && typingDeadline == nil { filterText = Self.savedLabel(next) }
  }

  private func settle() {
    guard let answers = rows?.block.answers else { return }
    let results = Dictionary(answers.map { ($0.call, $0.result) }, uniquingKeysWith: { _, newest in newest })
    // A late answer replaces "Not confirmed".
    if let late = refused, late.reason.mayBeSaved, let result = results[late.sent.id] {
      refused = Self.refusal(late.sent, result)
    }
    for sent in waiting {
      if let result = results[sent.id], let refusal = Self.refusal(sent, result) { refused = refusal }
    }
    waiting.removeAll { results[$0.id] != nil }
    if waiting.isEmpty { replyDeadline?.cancel() }
  }

  private static func refusal(_ sent: SentCall, _ result: BlockAnswer.Result) -> RefusedCall? {
    switch result {
    case .applied: return nil
    case .refused(let reason): return RefusedCall(sent: sent, reason: reason)
    }
  }

  // MARK: Selecting

  /// The newest row asked for that has no answer yet.
  private var asked: RowID? {
    for sent in waiting.reversed() {
      if case .select(let row) = sent.call { return row }
    }
    return nil
  }

  private var current: RowID? { asked ?? rows?.block.view.selected }

  func highlight(_ row: RowID) -> RowHighlight {
    if let asked { return asked == row ? .waiting : .none }
    if rows?.block.view.selected == row { return .saved }
    if let refused, refused.sent.call == .select(row) { return .refused(refused.reason) }
    return .none
  }

  func clearSelection() {
    guard current != nil else { return }
    call(.clearSelection)
  }

  func select(_ row: RowID) {
    guard current != row else { return }
    call(.select(row))
  }

  func move(_ step: BlockStep) {
    guard let drawn = rows?.drawn, let first = drawn.first, let last = drawn.last else { return }
    guard let at = drawn.firstIndex(where: { $0.id == current }) else {
      switch step {
      case .next: select(first.id)
      case .previous: select(last.id)
      }
      return
    }
    switch step {
    case .next: if at + 1 < drawn.count { select(drawn[at + 1].id) }
    case .previous: if at > 0 { select(drawn[at - 1].id) }
    }
  }

  // MARK: Ordering and filtering

  func order(_ sort: BlockSort) {
    guard let saved = rows?.block.view.sort, saved != sort else { return }
    call(.sort(sort))
  }

  func typeFilter(_ text: String) {
    guard text != filterText else { return }
    filterText = text
    typingDeadline?.cancel()
    typingDeadline = after(Self.typingPause) { $0.commitFilter() }
  }

  func editFilter(_ editing: Bool) {
    guard editing != editingFilter else { return }
    editingFilter = editing
    guard !editing else { return }
    if typingDeadline != nil { commitFilter() } else { filterText = Self.savedLabel(content) }
  }

  func commitFilter() {
    typingDeadline?.cancel()
    typingDeadline = nil
    guard let view = rows?.block.view else { return }
    let wanted = BlockFilter(
      label: FilterLabel.cleaned(filterText), minimum: view.filter?.minimum, maximum: view.filter?.maximum,
      column: view.filter?.column, text: view.filter?.text)
    guard wanted != view.filter else { return }
    call(wanted.map(BlockCall.filter) ?? .clearFilter)
  }

  func reset() {
    typingDeadline?.cancel()
    typingDeadline = nil
    filterText = ""
    guard let view = rows?.block.view, !view.isDefault else { return }
    call(.reset)
  }

  // MARK: Draft

  func addDraft() {
    guard let messageBox else { return }
    switch draft {
    case .none, .added: return
    case .offered(let text), .refused(let text, _):
      switch messageBox(text) {
      case .placed:
        draft = .added(text)
        call(.dropDraft)
      case .refused(let refusal):
        draft = .refused(text, refusal)
      }
    }
  }

  func dismissDraft() { call(.dropDraft) }

  // MARK: Sending

  private func call(_ call: BlockCall) {
    guard let revision = rows?.block.dataRevision else { return }
    let sent = SentCall(id: .next(), call: call)
    refused = nil
    if let reason = deliver(sent, revision) {
      refused = RefusedCall(sent: sent, reason: reason)
      return
    }
    waiting.append(sent)
    replyDeadline?.cancel()
    replyDeadline = after(Self.replyWait) { $0.giveUp(.unconfirmed) }
  }

  private func deliver(_ sent: SentCall, _ revision: DataRevision) -> BlockCallRefusal? {
    let detail: String
    do { detail = try sent.call.detail(id: sent.id, for: revision) } catch {
      return .notEncoded(cause: String(describing: error))
    }
    do { try send(detail) } catch let refusal as BlockCallRefusal { return refusal } catch {
      return .notWritten(cause: String(describing: error))
    }
    return nil
  }

  func answersMissing(_ failure: BlockFetchFailure) { giveUp(.notFetched(failure)) }

  /// Without an answer nothing here may look saved, and nothing is sent again.
  private func giveUp(_ reason: BlockCallRefusal) {
    guard let last = waiting.last else { return }
    replyDeadline?.cancel()
    waiting = []
    refused = RefusedCall(sent: last, reason: reason)
    if !editingFilter { filterText = Self.savedLabel(content) }
  }

  private func expireRefusal() {
    refusalDeadline?.cancel()
    refusalDeadline = refused == nil ? nil : after(Self.refusalTime) { $0.refused = nil }
  }

  private func after(_ wait: TimeInterval, _ run: @escaping @MainActor (BlockPanelModel) -> Void) -> DispatchWorkItem {
    let item = DispatchWorkItem { [weak self] in
      MainActor.assumeIsolated {
        if let self { run(self) }
      }
    }
    DispatchQueue.main.asyncAfter(deadline: .now() + wait, execute: item)
    return item
  }

  private static func savedLabel(_ content: NativePanelContent) -> String {
    switch content {
    case .block(let rows): return rows.block.view.filter?.label ?? ""
    case .plain, .refused: return ""
    }
  }

  private static func offer(_ content: NativePanelContent) -> DraftState {
    switch content {
    case .block(let rows): return rows.block.view.draft.map(DraftState.offered) ?? .none
    case .plain, .refused: return .none
    }
  }
}
