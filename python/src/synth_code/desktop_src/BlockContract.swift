import Foundation

// `python/synth_code/blocks.py` is the only list of methods, codes and fields. This file reads and writes it.

/// A refusal reads its own code. Two causes never share one.
protocol BlockRefusal: Error, Equatable, Sendable {
  var code: String { get }
  var label: String { get }
  var cause: String { get }
}

extension BlockRefusal {
  /// The cause, for the tooltip. The face says LABEL only, and the code stays in the call's record.
  var details: String { cause.isEmpty ? label : cause }
}

/// Why this app does not draw a projection.
enum BlockDecodeRefusal: BlockRefusal {
  case schemaUnsupported(String)
  case fieldUnknown(String)
  case fieldMalformed(String)
  case kindUnknown(String)
  case kindMismatch(block: BlockKind, panel: NativeDataPanel.Style)
  case sortUnknown(String)
  case answerUnknown(String)
  case codeUnknown(String)
  case stageUnknown(String)
  case rowCount(ids: Int, rows: Int)
  case rowRepeated(RowID)
  case visibleUnknown(RowID)
  case selectedUnknown(RowID)
  case columnUnknown(String)
  case standingUnknown(String)

  var code: String {
    switch self {
    case .schemaUnsupported: return "block_schema_unsupported"
    case .fieldUnknown: return "block_field_unknown"
    case .fieldMalformed: return "block_field_malformed"
    case .kindUnknown: return "block_kind_unknown"
    case .kindMismatch: return "block_kind_mismatch"
    case .sortUnknown: return "block_sort_unknown"
    case .answerUnknown: return "block_answer_unknown"
    case .codeUnknown: return "block_code_unknown"
    case .stageUnknown: return "block_stage_unknown"
    case .rowCount: return "block_row_count"
    case .rowRepeated: return "block_row_repeated"
    case .visibleUnknown: return "block_visible_unknown"
    case .selectedUnknown: return "block_selected_unknown"
    case .columnUnknown: return "block_column_unknown"
    case .standingUnknown: return "block_standing_unknown"
    }
  }

  /// A name this app does not know comes from a newer runtime. Anything else is a broken view.
  var label: String {
    switch self {
    case .schemaUnsupported, .fieldUnknown, .kindUnknown, .sortUnknown, .answerUnknown, .codeUnknown, .stageUnknown, .standingUnknown:
      return "Update Synth Code to see this view"
    case .fieldMalformed, .kindMismatch, .rowCount, .rowRepeated, .visibleUnknown, .selectedUnknown,
      .columnUnknown:
      return "View unavailable"
    }
  }

  var cause: String {
    switch self {
    case .schemaUnsupported(let found): return "Schema \(found)"
    case .fieldUnknown(let field), .fieldMalformed(let field): return field
    case .kindUnknown(let found), .sortUnknown(let found), .answerUnknown(let found), .codeUnknown(let found),
      .stageUnknown(let found), .standingUnknown(let found), .columnUnknown(let found):
      return found
    case .kindMismatch(let block, let panel): return "\(block.rawValue) with \(panel.rawValue) rows"
    case .rowCount(let ids, let rows): return "\(ids) ids, \(rows) rows"
    case .rowRepeated(let row), .visibleUnknown(let row), .selectedUnknown(let row): return row.rawValue
    }
  }
}

/// Every reason `blocks.py` can refuse, with the short label this app shows for it.
enum BlockCode: String, CaseIterable, Sendable {
  case panelMalformed = "block_panel_malformed"
  case viewCorrupt = "block_view_corrupt"
  case answerCorrupt = "block_answer_corrupt"
  case blockMissing = "block_missing"
  case blockRemoved = "block_removed"
  case callNotJSON = "block_call_not_json"
  case callMalformed = "block_call_malformed"
  case callVersion = "block_call_version"
  case stale = "block_stale"
  case methodUnknown = "block_method_unknown"
  case argsUnknown = "block_args_unknown"
  case argsMissing = "block_args_missing"
  case argInvalid = "block_arg_invalid"
  case filterEmpty = "block_filter_empty"
  case filterRange = "block_filter_range"
  case rowMissing = "block_row_missing"
  case rowHidden = "block_row_hidden"
  case textSecret = "block_text_secret"

  var label: String {
    switch self {
    case .panelMalformed: return "Panel unreadable"
    case .viewCorrupt: return "Saved view unreadable"
    case .answerCorrupt: return "Saved answer unreadable"
    case .blockMissing: return "Panel not found"
    case .blockRemoved: return "Panel removed"
    case .callNotJSON: return "Request unreadable"
    case .callMalformed: return "Request incomplete"
    case .callVersion: return "Version not supported"
    case .stale: return "The panel changed"
    case .methodUnknown: return "Unknown action"
    case .argsUnknown: return "Unknown option"
    case .argsMissing: return "Option missing"
    case .argInvalid: return "Value not allowed"
    case .filterEmpty: return "Filter empty"
    case .filterRange: return "Range reversed"
    case .rowMissing: return "Row not found"
    case .rowHidden: return "Row hidden"
    case .textSecret: return "Contains a secret"
    }
  }
}

enum BlockStage: String, CaseIterable, Sendable {
  case decode, restore, find, apply, store
}

/// Why a call from this app is not saved.
enum BlockCallRefusal: BlockRefusal {
  case answered(BlockCode, stage: BlockStage, detail: String)
  case notConnected
  case notEncoded(cause: String)
  case notWritten(cause: String)
  /// No answer arrived. The call may still have been applied.
  case unconfirmed
  case notFetched(BlockFetchFailure)

  /// The call was written and its answer is unknown.
  var mayBeSaved: Bool {
    switch self {
    case .unconfirmed, .notFetched: return true
    case .answered, .notConnected, .notEncoded, .notWritten: return false
    }
  }

  var code: String {
    switch self {
    case .answered(let code, _, _): return code.rawValue
    case .notConnected: return "block_not_connected"
    case .notEncoded: return "block_call_not_encoded"
    case .notWritten: return "block_call_not_written"
    case .unconfirmed: return "block_unconfirmed"
    case .notFetched(let failure): return failure.code
    }
  }

  var label: String {
    switch self {
    case .answered(let code, _, _): return code.label
    case .notConnected: return "Not connected"
    case .notEncoded, .notWritten: return "Not saved"
    case .unconfirmed: return "Not confirmed"
    case .notFetched(let failure): return failure.label
    }
  }

  var cause: String {
    switch self {
    case .answered(_, _, let detail): return detail
    case .notConnected: return "No session is attached"
    case .notEncoded, .notWritten: return "The change did not reach the session"
    case .unconfirmed: return "No answer arrived"
    case .notFetched(let failure): return failure.cause
    }
  }
}

struct BlockID: Hashable, Sendable, Decodable {
  let rawValue: String

  init(from decoder: Decoder) throws {
    rawValue = try decoder.singleValueContainer().decode(String.self)
    guard !rawValue.isEmpty else { throw BlockDecodeRefusal.fieldMalformed(decoder.fieldPath) }
  }
}

struct RowID: Hashable, Sendable, Codable {
  let rawValue: String

  init(from decoder: Decoder) throws {
    rawValue = try decoder.hexadecimal(count: 16)
  }

  func encode(to encoder: Encoder) throws {
    var value = encoder.singleValueContainer()
    try value.encode(rawValue)
  }
}

struct CallID: Hashable, Sendable, Codable {
  let rawValue: String

  static func next() -> CallID {
    CallID(rawValue: String(format: "%016llx", UInt64.random(in: UInt64.min...UInt64.max)))
  }

  private init(rawValue: String) { self.rawValue = rawValue }

  init(from decoder: Decoder) throws {
    rawValue = try decoder.hexadecimal(count: 16)
  }

  func encode(to encoder: Encoder) throws {
    var value = encoder.singleValueContainer()
    try value.encode(rawValue)
  }
}

struct DataRevision: Hashable, Sendable, Codable {
  let rawValue: String

  init(from decoder: Decoder) throws {
    rawValue = try decoder.hexadecimal(count: 64)
  }

  func encode(to encoder: Encoder) throws {
    var value = encoder.singleValueContainer()
    try value.encode(rawValue)
  }
}

enum BlockSchema {
  static let projection = "synth.block.v1"
  /// A block with named columns or a script's memory.
  static let wideProjection = "synth.block.v2"
  /// Rows with named columns. The two-field form carries no schema.
  static let widePanel = "synth.panel.v2"
  static let call = "synth.block-call.v1"
}

enum BlockKind: String, CaseIterable, Sendable {
  case bars = "synth.bars"
  case metrics = "synth.metrics"
  case table = "synth.table"

  var style: NativeDataPanel.Style {
    switch self {
    case .bars: return .bars
    case .metrics: return .metrics
    case .table: return .table
    }
  }
}

/// The methods this app sends. It never proposes a draft.
enum BlockMethod: String, Sendable, Encodable {
  case filter, sort, select, reset
  case clearFilter = "clear_filter"
  case clearSelection = "clear_selection"
  case dropDraft = "drop_draft"
}

enum BlockSortKey: Hashable, Sendable {
  case given, label, value
  case column(String)

  /// What every panel can be ordered by.
  static let common: [BlockSortKey] = [.given, .label, .value]

  /// `column` stands beside `by`, and only beside "column".
  init?(by: String, column: String?) {
    switch (by, column) {
    case ("given", nil): self = .given
    case ("label", nil): self = .label
    case ("value", nil): self = .value
    case ("column", let name?): self = .column(name)
    default: return nil
    }
  }

  var by: String {
    switch self {
    case .given: return "given"
    case .label: return "label"
    case .value: return "value"
    case .column: return "column"
    }
  }

  var column: String? {
    if case .column(let name) = self { return name }
    return nil
  }

  func title(_ columns: [BlockColumn]) -> String {
    switch self {
    case .given: return "Given order"
    case .label: return "Label"
    case .value: return "Value"
    case .column(let name): return columns.first { $0.name == name }?.title ?? name
    }
  }
}

enum BlockDirection: CaseIterable, Sendable {
  case ascending, descending

  var title: String {
    switch self {
    case .ascending: return "Ascending"
    case .descending: return "Descending"
    }
  }

  var arrow: String {
    switch self {
    case .ascending: return "↑"
    case .descending: return "↓"
    }
  }
}

struct BlockSort: Equatable, Sendable, Codable {
  static let given = BlockSort(by: .given, direction: .ascending)

  var by: BlockSortKey
  var direction: BlockDirection

  private enum CodingKeys: String, CodingKey, CaseIterable { case by, descending, column }

  init(by: BlockSortKey, direction: BlockDirection) {
    self.by = by
    self.direction = direction
  }

  init(from decoder: Decoder) throws {
    try decoder.refuseUnknown(CodingKeys.self)
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    let name = try fields.decode(String.self, forKey: .by)
    guard let key = BlockSortKey(by: name, column: try fields.decodeIfPresent(String.self, forKey: .column)) else { throw BlockDecodeRefusal.sortUnknown(name) }
    by = key
    direction = try fields.decode(Bool.self, forKey: .descending) ? .descending : .ascending
  }

  func encode(to encoder: Encoder) throws {
    var fields = encoder.container(keyedBy: CodingKeys.self)
    try fields.encode(by.by, forKey: .by)
    try fields.encodeIfPresent(by.column, forKey: .column)
    try fields.encode(direction == .descending, forKey: .descending)
  }
}

/// A filter always narrows by something. No filter is `nil`, never an empty one.
struct BlockFilter: Equatable, Sendable, Codable {
  let label: String?
  let minimum: Double?
  let maximum: Double?
  /// The named column that the bounds or `text` read. `nil` reads the value.
  let column: String?
  let text: String?

  private enum CodingKeys: String, CodingKey, CaseIterable {
    case label, column, text
    case minimum = "min"
    case maximum = "max"
  }

  init?(label: String?, minimum: Double?, maximum: Double?, column: String? = nil, text: String? = nil) {
    let reads = minimum != nil || maximum != nil || text != nil
    guard column == nil ? text == nil && (label != nil || reads) : reads else { return nil }
    self.label = label
    self.minimum = minimum
    self.maximum = maximum
    self.column = column
    self.text = text
  }

  init(from decoder: Decoder) throws {
    try decoder.refuseUnknown(CodingKeys.self)
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    guard let filter = BlockFilter(
      label: try fields.decode(String?.self, forKey: .label),
      minimum: try fields.decode(Double?.self, forKey: .minimum),
      maximum: try fields.decode(Double?.self, forKey: .maximum),
      column: try fields.decodeIfPresent(String.self, forKey: .column),
      text: try fields.decodeIfPresent(String.self, forKey: .text)),
      fields.contains(.column) == (filter.column != nil), fields.contains(.text) == fields.contains(.column)
    else { throw BlockDecodeRefusal.fieldMalformed(decoder.fieldPath) }
    self = filter
  }

  func encode(to encoder: Encoder) throws {
    var fields = encoder.container(keyedBy: CodingKeys.self)
    try fields.encodeIfPresent(label, forKey: .label)
    try fields.encodeIfPresent(minimum, forKey: .minimum)
    try fields.encodeIfPresent(maximum, forKey: .maximum)
    try fields.encodeIfPresent(column, forKey: .column)
    try fields.encodeIfPresent(text, forKey: .text)
  }

  /// Everything the filter field does not show.
  func range(_ columns: [BlockColumn]) -> String? {
    let title = column.map { BlockSortKey.column($0).title(columns) } ?? "Value"
    if let text { return "\(title) · \(text)" }
    func shown(_ number: Double) -> String { number.formatted(.number.grouping(.never)) }
    switch (minimum, maximum) {
    case (.none, .none): return nil
    case (.some(let low), .none): return "\(title) ≥ \(shown(low))"
    case (.none, .some(let high)): return "\(title) ≤ \(shown(high))"
    case (.some(let low), .some(let high)): return "\(title) \(shown(low)) to \(shown(high))"
    }
  }
}

/// What took the chosen row away. `block_view._LOST` has the same words.
enum LostChoice: String, Sendable, Decodable, CaseIterable {
  case removed = "row_removed"
  case ambiguous = "row_ambiguous"
  case hidden = "hidden_by_filter"

  var label: String {
    switch self {
    case .removed: "Chosen row removed"
    case .ambiguous: "Chosen row no longer unique"
    case .hidden: "Chosen row filtered out"
    }
  }
}

/// What a panel script keeps with its block. This app checks it and never acts on it or shows it.
struct BlockMemory: Equatable, Sendable, Decodable {
  let revision: Int
  let values: [String: MacPillJSONValue]

  private enum CodingKeys: String, CodingKey, CaseIterable { case revision, values }

  init(from decoder: Decoder) throws {
    try decoder.refuseUnknown(CodingKeys.self)
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    revision = try fields.decode(Int.self, forKey: .revision)
    values = try fields.decode([String: MacPillJSONValue].self, forKey: .values)
    guard revision > 0 else { throw BlockDecodeRefusal.fieldMalformed(decoder.fieldPath) }
  }
}

struct BlockView: Equatable, Sendable, Decodable {
  let filter: BlockFilter?
  let sort: BlockSort
  let selected: RowID?
  let draft: String?
  let revision: Int
  /// Absent until a choice went away without the person clearing it.
  let lost: LostChoice?
  let memory: BlockMemory?

  private enum CodingKeys: String, CodingKey, CaseIterable {
    case filter, sort, selected, draft, revision, lost, memory
  }

  init(from decoder: Decoder) throws {
    try decoder.refuseUnknown(CodingKeys.self)
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    filter = try fields.decode(BlockFilter?.self, forKey: .filter)
    sort = try fields.decode(BlockSort.self, forKey: .sort)
    selected = try fields.decode(RowID?.self, forKey: .selected)
    draft = try fields.decode(String?.self, forKey: .draft)
    revision = try fields.decode(Int.self, forKey: .revision)
    lost = try fields.decodeIfPresent(LostChoice.self, forKey: .lost)
    memory = try fields.decodeIfPresent(BlockMemory.self, forKey: .memory)
  }

  /// The columns this view names.
  var columns: [String] { [filter?.column, sort.by.column].compactMap { $0 } }

  var isDefault: Bool { filter == nil && sort == .given && selected == nil }
}

/// What became of one call, whichever client made it.
struct BlockAnswer: Equatable, Sendable, Decodable {
  enum Result: Equatable, Sendable {
    case applied
    case refused(BlockCallRefusal)
  }

  let call: CallID
  let result: Result

  private enum Kind: String { case applied, refused }
  private enum AppliedKeys: String, CodingKey, CaseIterable {
    case call = "call_id"
    case answer
  }
  private enum RefusedKeys: String, CodingKey, CaseIterable {
    case call = "call_id"
    case answer, code, stage, detail
  }

  init(from decoder: Decoder) throws {
    let fields = try decoder.container(keyedBy: RefusedKeys.self)
    call = try fields.decode(CallID.self, forKey: .call)
    let name = try fields.decode(String.self, forKey: .answer)
    guard let kind = Kind(rawValue: name) else { throw BlockDecodeRefusal.answerUnknown(name) }
    switch kind {
    case .applied:
      try decoder.refuseUnknown(AppliedKeys.self)
      result = .applied
    case .refused:
      try decoder.refuseUnknown(RefusedKeys.self)
      let reason = try fields.decode(String.self, forKey: .code)
      guard let code = BlockCode(rawValue: reason) else { throw BlockDecodeRefusal.codeUnknown(reason) }
      let place = try fields.decode(String.self, forKey: .stage)
      guard let stage = BlockStage(rawValue: place) else { throw BlockDecodeRefusal.stageUnknown(place) }
      result = .refused(.answered(code, stage: stage, detail: try fields.decode(String.self, forKey: .detail)))
    }
  }
}

/// `blocks.project`, exactly. Every id it draws or selects names a row.
struct PanelBlock: Equatable, Sendable, Decodable {
  let id: BlockID
  let kind: BlockKind
  let dataRevision: DataRevision
  let rowIDs: [RowID]
  let visible: [RowID]
  let view: BlockView
  let answers: [BlockAnswer]

  private enum CodingKeys: String, CodingKey, CaseIterable {
    case schema, id, visible, view, answers
    case kind = "type"
    case dataRevision = "data_revision"
    case rowIDs = "row_ids"
  }

  init(from decoder: Decoder) throws {
    let fields = try decoder.container(keyedBy: CodingKeys.self)
    // A newer schema may add fields, so its own name is the cause to report.
    let schema = try fields.decode(String.self, forKey: .schema)
    guard [BlockSchema.projection, BlockSchema.wideProjection].contains(schema) else { throw BlockDecodeRefusal.schemaUnsupported(schema) }
    try decoder.refuseUnknown(CodingKeys.self)
    let type = try fields.decode(String.self, forKey: .kind)
    guard let kind = BlockKind(rawValue: type) else { throw BlockDecodeRefusal.kindUnknown(type) }
    self.kind = kind
    id = try fields.decode(BlockID.self, forKey: .id)
    dataRevision = try fields.decode(DataRevision.self, forKey: .dataRevision)
    rowIDs = try fields.decode([RowID].self, forKey: .rowIDs)
    visible = try fields.decode([RowID].self, forKey: .visible)
    view = try fields.decode(BlockView.self, forKey: .view)
    answers = try fields.decode([BlockAnswer].self, forKey: .answers)
    // v1 has neither columns nor a memory.
    if schema == BlockSchema.projection, view.memory != nil || !view.columns.isEmpty {
      throw BlockDecodeRefusal.fieldUnknown("block.view")
    }
    let known = Set(rowIDs)
    for list in [rowIDs, visible] {
      var seen = Set<RowID>()
      for row in list where !seen.insert(row).inserted { throw BlockDecodeRefusal.rowRepeated(row) }
    }
    if let stray = visible.first(where: { !known.contains($0) }) {
      throw BlockDecodeRefusal.visibleUnknown(stray)
    }
    if let selected = view.selected, !known.contains(selected) {
      throw BlockDecodeRefusal.selectedUnknown(selected)
    }
  }
}

/// The `block` beside `native_panel`, with its state. A payload from 0.0.6 has neither.
enum BlockField: Equatable, Sendable {
  case absent
  /// No state was published with the block, so none may be shown.
  case present(PanelBlock, BlockState?)
  case refused(BlockDecodeRefusal)
}

struct BlockEnvelope: Decodable, Sendable {
  let field: BlockField

  private enum CodingKeys: String, CodingKey {
    case block
    case standing = "block_standing"
  }

  init(from decoder: Decoder) throws {
    let payload = try decoder.container(keyedBy: CodingKeys.self)
    guard payload.contains(.block) else {
      field = .absent
      return
    }
    // One refused block must not drop the other panels in the same snapshot.
    do {
      let block = try payload.decode(PanelBlock.self, forKey: .block)
      field = .present(
        block, payload.contains(.standing) ? try payload.decode(BlockState.self, forKey: .standing) : nil)
    } catch let refusal as BlockDecodeRefusal {
      field = .refused(refusal)
    } catch let error as DecodingError {
      field = .refused(.fieldMalformed(error.fieldPath))
    }
  }
}

private struct FieldName: CodingKey {
  let stringValue: String
  var intValue: Int? { nil }
  init(stringValue: String) { self.stringValue = stringValue }
  init?(intValue: Int) { nil }
}

private func joined(_ path: [CodingKey]) -> String {
  path.drop { !["block", "block_standing"].contains($0.stringValue) }.map(\.stringValue).joined(separator: ".")
}

extension Decoder {
  fileprivate var fieldPath: String { joined(codingPath) }

  func refuseUnknown<Known: CodingKey & CaseIterable>(_ keys: Known.Type) throws {
    let known = Set(Known.allCases.map(\.stringValue))
    let found = try container(keyedBy: FieldName.self).allKeys.map(\.stringValue)
    if let extra = found.sorted().first(where: { !known.contains($0) }) {
      throw BlockDecodeRefusal.fieldUnknown("\(fieldPath).\(extra)")
    }
  }

  fileprivate func hexadecimal(count: Int) throws -> String {
    let text = try singleValueContainer().decode(String.self)
    guard text.utf8.count == count,
      text.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) })
    else { throw BlockDecodeRefusal.fieldMalformed(fieldPath) }
    return text
  }
}

extension DecodingError {
  fileprivate var fieldPath: String {
    switch self {
    case .typeMismatch(_, let context), .valueNotFound(_, let context), .dataCorrupted(let context):
      return joined(context.codingPath)
    case .keyNotFound(let key, let context):
      return joined(context.codingPath + [key])
    @unknown default:
      return "block"
    }
  }
}

/// What this app can ask for.
enum BlockCall: Equatable, Sendable {
  case filter(BlockFilter)
  case sort(BlockSort)
  case select(RowID)
  case clearFilter
  case clearSelection
  case reset
  case dropDraft

  var method: BlockMethod {
    switch self {
    case .filter: return .filter
    case .sort: return .sort
    case .select: return .select
    case .clearFilter: return .clearFilter
    case .clearSelection: return .clearSelection
    case .reset: return .reset
    case .dropDraft: return .dropDraft
    }
  }

  /// The one encoder. `blocks.Request.decode` reads the result.
  func detail(id: CallID, for revision: DataRevision) throws -> String {
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    return String(decoding: try encoder.encode(BlockCallLine(id: id, call: self, revision: revision)), as: UTF8.self)
  }
}

private struct BlockCallLine: Encodable {
  let id: CallID
  let call: BlockCall
  let revision: DataRevision

  private enum CodingKeys: String, CodingKey {
    case schema, method, args
    case id = "call_id"
    case dataRevision = "data_revision"
  }
  private enum SelectKeys: String, CodingKey { case row }
  private struct NoArguments: Encodable {}

  func encode(to encoder: Encoder) throws {
    var line = encoder.container(keyedBy: CodingKeys.self)
    try line.encode(BlockSchema.call, forKey: .schema)
    try line.encode(id, forKey: .id)
    try line.encode(revision, forKey: .dataRevision)
    try line.encode(call.method, forKey: .method)
    switch call {
    case .filter(let filter): try line.encode(filter, forKey: .args)
    case .sort(let sort): try line.encode(sort, forKey: .args)
    case .select(let row):
      var args = line.nestedContainer(keyedBy: SelectKeys.self, forKey: .args)
      try args.encode(row, forKey: .row)
    case .clearFilter, .clearSelection, .reset, .dropDraft: try line.encode(NoArguments(), forKey: .args)
    }
  }
}

/// Text that `blocks.decode_call` accepts as a filter label.
enum FilterLabel {
  static let maxBytes = 80

  /// Python's `str.isprintable`, and the byte limit. `nil` means nothing to filter by.
  static func cleaned(_ typed: String) -> String? {
    var text = ""
    for character in typed {
      let kept = String(String.UnicodeScalarView(character.unicodeScalars.compactMap(printable)))
      guard text.utf8.count + kept.utf8.count <= maxBytes else { break }
      text += kept
    }
    return text.allSatisfy { $0 == " " } ? nil : text
  }

  private static func printable(_ scalar: Unicode.Scalar) -> Unicode.Scalar? {
    switch scalar.properties.generalCategory {
    case .spaceSeparator, .lineSeparator, .paragraphSeparator: return " "
    case .control: return scalar.properties.isWhitespace ? " " : nil
    case .format, .surrogate, .privateUse, .unassigned: return nil
    default: return scalar
    }
  }
}
