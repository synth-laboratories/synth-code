import AppKit
import CryptoKit

/// Values computed from one command's paired observations. This card describes
/// the sample and its origin. It never declares a winner or advances the plan.
struct ResearchComparison: Decodable, Equatable {
  struct Point: Decodable, Equatable {
    let id: String
    let baseline, candidate, difference: Double
  }

  let job, stdoutSHA, metric, baseline, candidate: String
  let count, lower, equal, higher: Int
  let baselineMean, candidateMean, difference, standardError: Double
  let interval: [Double]?
  let lowest, highest: Point
  let source: String?
  let sampleSequence: Int?

  enum CodingKeys: String, CodingKey {
    case job, metric, baseline, candidate, count, lower, equal, higher, difference, lowest, highest, source
    case stdoutSHA = "stdout_sha256"
    case baselineMean = "baseline_mean"
    case candidateMean = "candidate_mean"
    case standardError = "standard_error"
    case interval = "paired_t_95"
    case sampleSequence = "sample_seq"
  }

  private static let labelScalars = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "_ ./+%()-"))

  private static func labelIsSafe(_ text: String) -> Bool {
    !text.isEmpty && text.unicodeScalars.count <= 64 && text.unicodeScalars.allSatisfy { labelScalars.contains($0) }
  }

  static func read(_ value: Any?) -> Self? {
    guard let object = value as? Object, JSONSerialization.isValidJSONObject(object),
          let data = try? JSONSerialization.data(withJSONObject: object),
          let card = try? JSONDecoder().decode(Self.self, from: data),
          [card.job, card.stdoutSHA].allSatisfy({ $0.count == 64 && $0.allSatisfy(\.isHexDigit) }),
          [card.metric, card.baseline, card.candidate, card.lowest.id, card.highest.id].allSatisfy(labelIsSafe),
          card.baseline != card.candidate,
          (2...1024).contains(card.count), [card.lower, card.equal, card.higher].allSatisfy({ (0...card.count).contains($0) }),
          card.lower + card.equal + card.higher == card.count,
          card.standardError >= 0, (card.sampleSequence ?? 1) > 0 else { return nil }
    if let interval = card.interval {
      guard interval.count == 2, interval[0] <= card.difference, card.difference <= interval[1],
            card.standardError > 0 else { return nil }
    }
    return card
  }

  static func format(_ n: Double, signed: Bool = false) -> String {
    if n == 0 { return "0" }
    let value = String(format: "%.4g", abs(n))
    return (n < 0 ? "−" : signed ? "+" : "") + value
  }

  var delta: String { Self.format(difference, signed: true) }
  var sampleLabel: String {
    sampleSequence == nil ? "\(count) pairs" : "\(count)/\(count) IDs matched"
  }
  var title: String { "\(metric) · \(candidate) − \(baseline)" }
  var uncertainty: String {
    guard let interval else {
      return lowest.difference == highest.difference && standardError == 0
        ? "Same difference in every pair · no interval" : "Interval unavailable"
    }
    return "95% paired t interval   \(Self.format(interval[0])) to \(Self.format(interval[1]))"
  }
  var means: String { "\(baseline)  \(Self.format(baselineMean))   →   \(candidate)  \(Self.format(candidateMean))" }
  var zeroRelation: String? {
    guard let interval else { return nil }
    if interval[0] > 0 { return "Above zero" }
    if interval[1] < 0 { return "Below zero" }
    return "Includes zero"
  }
  var counts: String { "\(higher) higher  ·  \(equal) tied  ·  \(lower) lower" }
  func example(_ point: Point) -> String {
    "\(point.id)   \(candidate) \(Self.format(point.candidate)) − \(baseline) \(Self.format(point.baseline)) = \(Self.format(point.difference, signed: true))"
  }

  /// Explicit follow-up quotes contain the reported sample and its provenance.
  /// The command source and any individual observations stay behind Details.
  var quote: String {
    let interval = zeroRelation.map { uncertainty + " · " + $0 } ?? uncertainty
    var lines = [
      "\(title) · \(delta) across \(count) pairs",
      means + " · " + counts,
      interval,
      "Command \(job.prefix(12)) · stdout SHA-256 \(stdoutSHA.prefix(12))",
    ]
    if let sampleSequence { lines.append("Pair IDs matched comparison \(sampleSequence)") }
    return lines.map { "> " + $0 }.joined(separator: "\n")
  }

  var menuDetail: String {
    func short(_ name: String) -> String {
      name.count <= 24 ? name : String(name.prefix(13)) + "…" + name.suffix(9)
    }
    return "\(short(candidate)) − \(short(baseline))  ·  \(zeroRelation ?? "No interval")"
  }

  var receipt: String {
    var lines = [title, "\(count) pairs · \(delta)", uncertainty, means, counts,
                 "Standard error \(Self.format(standardError))",
                 "Lowest · " + example(lowest), "Highest · " + example(highest),
                 "Core command output in this thread", "Command " + job, "Stdout SHA-256 " + stdoutSHA]
    if let sampleSequence { lines.append("Pair IDs matched comparison \(sampleSequence)") }
    if let source { lines.append(source) }
    return lines.joined(separator: "\n")
  }
}

/// A user can ask for the IDs of this result again. The app sends only the
/// in-thread reference. Core reopens the recorded output and checks its bytes.
struct ResearchSampleChoice: Equatable {
  let seq: Int
  let result: ResearchComparison

  var request: Object {
    ["seq": seq, "job": result.job, "stdout_sha256": result.stdoutSHA]
  }
  var fingerprint: String { "\(seq)/\(result.job)/\(result.stdoutSHA)" }
}

/// A small index of measured command outputs in the loaded conversation. A model reply or
/// plan update alone never creates a destination. Retain no row views while browsing the list.
@MainActor
final class ResearchResults: NSObject {
  var reveal: (ResearchComparison) -> Void = { _ in }
  private var results: [ResearchComparison] = []
  private var generation = 0
  private var resultTurn: String?
  var activeTurn: String? {
    didSet { if oldValue != activeTurn && results.count == 1 { updateTitle() } }
  }
  var isEmpty: Bool { results.isEmpty }

  lazy var button: Button = {
    let button = Button("Results") { [weak self] in self?.open() }
    button.setAccessibilityIdentifier("research.results")
    button.isBordered = false
    button.imageHugsTitle = true
    button.image = NSImage(systemSymbolName: "chart.bar.xaxis", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 13, weight: .medium))
    button.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
    button.contentTintColor = StateTone.accent.color
    button.isHidden = true
    return button
  }()

  /// Return whether the header needs to make room.
  func update(_ values: [ResearchComparison], lastTurn: String? = nil) -> Bool {
    guard values != results || resultTurn != lastTurn else { return false }
    let previous = results.count
    generation += 1
    results = values
    resultTurn = lastTurn
    updateTitle()
    return previous != results.count
  }

  private func updateTitle() {
    if let only = results.last, results.count == 1 {
      // A plan update may arrive much later. Show the number actually observed,
      // never an inferred denominator or the prior turn's progress.
      let live = activeTurn != nil && activeTurn == resultTurn
      button.title = live ? "\(only.count) pairs" : "Result"
      button.toolTip = "Show result · " + only.sampleLabel + " · " + only.title + " " + only.delta
    } else {
      button.title = "Results " + String(results.count)
      button.toolTip = "\(results.count) results in loaded history"
    }
    button.setAccessibilityLabel(button.toolTip)
  }

  func place(end: CGFloat, space: CGFloat) {
    button.isHidden = space == 0
    guard space > 0 else { return }
    let position: NSControl.ImagePosition = space < 70 ? .imageOnly : .imageLeading
    if button.imagePosition != position { button.imagePosition = position }
    button.frame = NSRect(x: end - space, y: 7, width: space - 2, height: 31)
  }

  private func open() {
    guard !button.isHiddenOrHasHiddenAncestor, let latest = results.last else { return }
    if results.count == 1 { reveal(latest) }
    else { menu().popUp(positioning: nil, at: NSPoint(x: 0, y: button.bounds.maxY), in: button) }
  }

  func menu() -> NSMenu {
    let menu = NSMenu()
    for index in results.indices.reversed() {
      let result = results[index]
      let metric = result.metric.count > 36 ? String(result.metric.prefix(35)) + "…" : result.metric
      let label = "\(index + 1).  \(metric)   \(result.delta)  ·  \(result.count) pairs"
      let item = menu.addItem(withTitle: label, action: #selector(choose(_:)), keyEquivalent: "")
      item.target = self
      item.tag = index
      if #available(macOS 14.4, *) { item.subtitle = result.menuDetail }
      item.representedObject = generation
      item.toolTip = result.title + "\n" + result.uncertainty
    }
    return menu
  }

  @objc private func choose(_ sender: NSMenuItem) {
    // A frame can arrive or the project can change while a menu tracks the pointer.
    guard (sender.representedObject as? Int) == generation, results.indices.contains(sender.tag) else { return }
    reveal(results[sender.tag])
  }
}

@MainActor
private final class ComparisonInterval: NSView {
  let result: ResearchComparison

  init(_ result: ResearchComparison, frame: NSRect) {
    self.result = result
    super.init(frame: frame)
    setAccessibilityElement(false)
  }

  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    guard let interval = result.interval else { return }
    let extent = max(abs(interval[0]), abs(interval[1]))
    guard extent > 0 else { return }
    // Preserve zero even for one-sided results. Normalize before subtracting
    // so the width of a very wide finite interval cannot overflow.
    let lo = min(0, interval[0] / extent), hi = max(0, interval[1] / extent)
    let y = floor(bounds.midY) + 0.5
    func x(_ value: Double) -> CGFloat {
      8 + CGFloat((value / extent - lo) / (hi - lo)) * max(1, bounds.width - 16)
    }
    func stroke(_ x1: CGFloat, _ y1: CGFloat, _ x2: CGFloat, _ y2: CGFloat, _ color: NSColor, _ width: CGFloat) {
      let path = NSBezierPath()
      path.move(to: .init(x: x1, y: y1))
      path.line(to: .init(x: x2, y: y2))
      color.setStroke()
      path.lineWidth = width
      path.stroke()
    }
    let accent = StateTone.accent.color
    stroke(8, y, bounds.width - 8, y, .separatorColor, 1)
    stroke(x(0), y - 10, x(0), y + 10, .secondaryLabelColor, 1)
    let band = NSRect(x: x(interval[0]), y: y - 3, width: x(interval[1]) - x(interval[0]), height: 6)
    accent.withAlphaComponent(0.15).setFill()
    NSBezierPath(roundedRect: band, xRadius: 3, yRadius: 3).fill()
    stroke(band.minX, y, band.maxX, y, accent, 1.5)
    for value in interval { stroke(x(value), y - 4, x(value), y + 4, accent, 1.5) }
    let mark = NSRect(x: x(result.difference) - 4, y: y - 4, width: 8, height: 8)
    WorkspaceType.sideList.setFill()
    NSBezierPath(ovalIn: mark.insetBy(dx: -1.5, dy: -1.5)).fill()
    accent.setFill()
    NSBezierPath(ovalIn: mark).fill()
  }
}

/// A preference can refer to a verified sample, but cannot stand in for it.
/// Row numbers always refer to the original output order, before any filtering.
/// A saved search is a range in one matching ID. Neither the query, pair IDs,
/// measurements nor the command go into preferences.
struct PairViewState: Codable, Equatable {
  typealias Point = ResearchComparison.Point
  struct Match: Codable, Equatable {
    let row, offset, count: Int

    func query(in rows: [Point]) -> String? {
      guard rows.indices.contains(row) else { return nil }
      let id = rows[row].id
      guard (0..<id.count).contains(offset), count > 0, count <= id.count - offset else { return nil }
      return String(id.dropFirst(offset).prefix(count))
    }
  }

  var direction = 0
  var column: Int?
  var ascending = true
  var selection: Int?
  var match: Match?

  mutating func remember(_ query: String, in rows: [Point]) -> Bool {
    match = nil
    if query.isEmpty { return true }
    for (index, row) in rows.enumerated() {
      let id = row.id
      guard let range = id.range(of: query, options: .caseInsensitive, locale: .current),
            !range.isEmpty else { continue }
      match = Match(row: index, offset: id.distance(from: id.startIndex, to: range.lowerBound),
                    count: id.distance(from: range.lowerBound, to: range.upperBound))
      return true
    }
    return false
  }
}

@MainActor
struct SavedPairView {
  static let key = "researchPairViews.v1"
  private let defaults: UserDefaults
  private let identity: String

  init?(session: Destination, result: ResearchComparison, defaults: UserDefaults = .standard) {
    guard Setup.allowsPins, !defaults.bool(forKey: "noHistory") else { return nil }
    self.defaults = defaults
    let name = [session.place, result.job, result.stdoutSHA].joined(separator: "\0")
    identity = SHA256.hash(data: Data(name.utf8)).map { String(format: "%02x", $0) }.joined()
  }

  var allowed: Bool { Setup.allowsPins && !defaults.bool(forKey: "noHistory") }

  func read() -> PairViewState? {
    guard allowed, let data = defaults.dictionary(forKey: Self.key)?[identity] as? Data,
          data.count <= 1024 else { return nil }
    return try? JSONDecoder().decode(PairViewState.self, from: data)
  }

  func save(_ value: PairViewState?) -> Bool {
    guard allowed else { return false }
    var entries = defaults.dictionary(forKey: Self.key) ?? [:]
    if let value {
      // Keep the same ceiling as thread pins. Never evict another explicit preference.
      guard entries[identity] != nil || entries.count < 64,
            let data = try? JSONEncoder().encode(value), data.count <= 1024 else { return false }
      entries[identity] = data
    } else {
      entries.removeValue(forKey: identity)
    }
    if entries.isEmpty {
      defaults.removeObject(forKey: Self.key)
    } else {
      defaults.set(entries, forKey: Self.key)
    }
    return read() == value
  }

  static func forgetAll(in defaults: UserDefaults = .standard) {
    defaults.removeObject(forKey: key)
  }
}

/// The full sample stays out of normal frames. An explicit request reads one
/// comparison by its journal position, command and output digest.
@MainActor
final class ResearchPairList: NSView, NSTableViewDataSource, NSTableViewDelegate, NSSearchFieldDelegate {
  typealias Read = @MainActor () async throws -> Object
  typealias Point = ResearchComparison.Point
  typealias Add = @MainActor (String) -> MessagePlacement
  private let add: Add?
  var placed: (() -> Void)?
  private let result: ResearchComparison
  private let read: Read
  private let preference: SavedPairView?
  private var kept: PairViewState?
  private var restoring = false
  private lazy var keep = Button("Keep view") { [weak self] in self?.keepView() }
  private lazy var reset = Button("Reset") { [weak self] in self?.resetView() }
  private var pending: Task<Void, Never>?
  private var points: [Point] = []
  private var visible: [Point] = []
  private let search = NSSearchField()
  private let direction: NSSegmentedControl
  private let table = NSTableView()
  private let scroll = NSScrollView()
  private let status = NSTextField(labelWithString: "")
  private let foot = NSTextField(labelWithString: "")
  private lazy var retry = Button("Retry") { [weak self] in self?.start() }
  private lazy var addPair = Button("Add to chat") { [weak self] in self?.quoteSelection() }
  private lazy var copyPair = Button.copying("Copy pair") { [weak self] in
    guard let text = self?.selection else { return false }
    let board = NSPasteboard.general
    board.clearContents()
    return board.setString(text, forType: .string)
  }

  override var isFlipped: Bool { true }

  init(_ result: ResearchComparison, add: Add? = nil, preference: SavedPairView? = nil, read: @escaping Read) {
    self.result = result
    self.add = add
    self.preference = preference
    self.read = read
    let labels = ["All \(result.count)", "Higher \(result.higher)", "Tied \(result.equal)", "Lower \(result.lower)"]
    direction = NSSegmentedControl(labels: labels, trackingMode: .selectOne, target: nil, action: nil)
    let gridHeight = CGFloat(min(result.count, 8)) * 26 + 30
    super.init(frame: NSRect(x: 0, y: 0, width: 480, height: gridHeight + 134))
    setAccessibilityIdentifier("research.sample")
    let heading = NSTextField(labelWithString: result.metric)
    heading.font = .systemFont(ofSize: 14, weight: .semibold)
    heading.lineBreakMode = .byTruncatingTail
    heading.toolTip = result.title
    heading.frame = NSRect(x: 16, y: 16, width: 274, height: 20)
    search.frame = NSRect(x: 302, y: 13, width: 162, height: 26)
    search.placeholderString = "Find pair"
    search.setAccessibilityLabel("Find pair by ID")
    search.delegate = self
    if preference != nil {
      heading.frame.size.width = 136
      search.frame = NSRect(x: 158, y: 13, width: 128, height: 26)
      keep.frame = NSRect(x: 292, y: 11, width: 104, height: 29)
      reset.frame = NSRect(x: 400, y: 11, width: 66, height: 29)
      keep.setAccessibilityIdentifier("research.sample.keep")
      reset.setAccessibilityIdentifier("research.sample.reset")
      reset.setAccessibilityLabel("Reset pair view")
      for button in [keep, reset] {
        button.font = .systemFont(ofSize: 12)
        addSubview(button)
      }
    }
    direction.frame = NSRect(x: 14, y: 48, width: 452, height: 26)
    direction.segmentDistribution = .fillEqually
    direction.selectedSegment = 0
    direction.target = self
    direction.action = #selector(filterRows)
    direction.setAccessibilityLabel("Candidate compared with baseline")
    scroll.frame = NSRect(x: 16, y: 84, width: 448, height: gridHeight)
    scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true
    scroll.borderType = .bezelBorder
    configureTable()
    status.frame = NSRect(x: 16, y: scroll.frame.midY - 20, width: 448, height: 19)
    status.alignment = .center
    retry.frame = NSRect(x: 195, y: scroll.frame.midY + 5, width: 90, height: 28)
    foot.frame = NSRect(x: 16, y: bounds.height - 32, width: add == nil ? 331 : 214, height: 18)
    foot.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    foot.textColor = WorkspaceType.muted
    foot.lineBreakMode = .byTruncatingTail
    foot.toolTip = "Command " + result.job + "\nStdout SHA-256 " + result.stdoutSHA
    if add != nil {
      addPair.frame = NSRect(x: 352, y: bounds.height - 39, width: 114, height: 29)
      addPair.setAccessibilityIdentifier("research.sample.quote")
      addPair.toolTip = "Add the selected pair and overall estimate to the draft"
      addSubview(addPair)
    }
    copyPair.frame = NSRect(x: add == nil ? 360 : 238, y: bounds.height - 39, width: 106, height: 29)
    for child in [heading, search, direction, scroll, status, retry, foot, copyPair] as [NSView] {
      addSubview(child)
    }
    showStatus("Reading pairs…")
  }

  required init?(coder: NSCoder) { nil }

  private func configureTable() {
    table.style = .plain
    table.rowHeight = 26
    table.intercellSpacing = NSSize(width: 2, height: 0)
    table.usesAlternatingRowBackgroundColors = true
    table.allowsColumnReordering = false
    table.allowsColumnResizing = false
    table.allowsMultipleSelection = false
    table.columnAutoresizingStyle = .firstColumnOnlyAutoresizingStyle
    let titles = ["Pair", result.baseline, result.candidate, "Difference"]
    for (index, key) in ["id", "baseline", "candidate", "difference"].enumerated() {
      let column = NSTableColumn(identifier: .init(key))
      column.width = 104
      column.title = titles[index]
      column.headerCell.alignment = index == 0 ? .left : .right
      column.headerCell.lineBreakMode = .byTruncatingTail
      column.headerToolTip = index == 3 ? result.candidate + " − " + result.baseline : titles[index]
      column.sortDescriptorPrototype = NSSortDescriptor(key: key, ascending: true)
      table.addTableColumn(column)
    }
    table.setAccessibilityLabel(result.title + " · paired observations")
    table.delegate = self
    table.dataSource = self
    scroll.documentView = table
  }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    if window == nil {
      pending?.cancel()
      pending = nil
    }
  }

  func start() {
    guard pending == nil else { return }
    showStatus("Reading pairs…")
    pending = Task { [weak self, read] in
      do {
        try Task.checkCancellation()
        let reply = try await read()
        guard !Task.isCancelled, let self else { return }
        pending = nil
        present(reply)
      } catch {
        guard !Task.isCancelled, let self else { return }
        pending = nil
        showStatus("Couldn’t read pairs", retryable: true)
      }
    }
  }

  private func showStatus(_ message: String, retryable: Bool = false) {
    points = []
    visible = []
    kept = nil
    if preference != nil {
      keep.isEnabled = false
      reset.isEnabled = false
      keep.title = "Keep view"
      keep.setAccessibilityLabel("Keep view")
    }
    search.stringValue = ""
    direction.selectedSegment = 0
    table.reloadData()
    scroll.isHidden = true
    search.isEnabled = false
    direction.isEnabled = false
    copyPair.isEnabled = false
    addPair.isEnabled = false
    foot.stringValue = "Command " + result.job.prefix(12)
    status.isHidden = false
    status.stringValue = message
    retry.isHidden = !retryable
  }

  func present(_ reply: Object) {
    guard reply["job"] as? String == result.job, reply["stdout_sha256"] as? String == result.stdoutSHA,
          let state = reply["state"] as? String else { return showStatus("Result changed") }
    guard state == "available" else {
      return showStatus(state == "mismatch" ? "Output doesn’t match this result" : "Full sample unavailable")
    }
    guard let rows = reply["points"] as? [Object], rows.count == result.count,
          JSONSerialization.isValidJSONObject(rows),
          let data = try? JSONSerialization.data(withJSONObject: rows),
          let sample = try? JSONDecoder().decode([Point].self, from: data),
          Set(sample.map(\.id)).count == result.count,
          sample.allSatisfy({ !$0.id.isEmpty && $0.id.utf8.count <= 64 && $0.difference.isFinite }),
          sample.filter({ $0.difference > 0 }).count == result.higher,
          sample.filter({ $0.difference < 0 }).count == result.lower
    else { return showStatus("Pair counts don’t match this result") }
    points = sample
    search.isEnabled = true
    direction.isEnabled = true
    retry.isHidden = true
    kept = preference?.read()
    restore(kept ?? PairViewState())
  }

  private var viewState: PairViewState? {
    guard !visible.isEmpty else { return nil }
    var state = PairViewState(direction: direction.selectedSegment)
    if let sort = table.sortDescriptors.first {
      state.column = table.tableColumns.firstIndex { $0.identifier.rawValue == sort.key }
      state.ascending = sort.ascending
    }
    if let selected { state.selection = points.firstIndex(of: selected) }
    let query = search.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    return state.remember(query, in: points) ? state : nil
  }

  private func updateViewControls() {
    guard let preference else { return }
    let current = viewState
    let same = kept != nil && current == kept
    let title = same ? "Kept" : kept == nil ? "Keep view" : "Update view"
    keep.title = title
    keep.setAccessibilityLabel(title)
    reset.title = "Reset"
    reset.setAccessibilityLabel("Reset pair view")
    keep.isEnabled = current != nil && current != PairViewState() && !same && preference.allowed
    reset.isEnabled = !points.isEmpty && (current != PairViewState() || kept != nil)
  }

  private func keepView() {
    guard let preference, let current = viewState else { return }
    guard preference.save(current) else {
      keep.title = "Not saved"
      keep.setAccessibilityLabel("View not saved")
      return
    }
    kept = current
    updateViewControls()
  }

  private func resetView() {
    if let preference, kept != nil, preference.allowed, !preference.save(nil) {
      reset.title = "Failed"
      reset.setAccessibilityLabel("Reset failed")
      return
    }
    kept = nil
    restore(PairViewState())
  }

  /// Do not use a preference until all of this command's rows have been verified.
  /// Corrupt or stale settings fall back to the full sample.
  private func restore(_ state: PairViewState) {
    var query = ""
    var order: [NSSortDescriptor] = []
    var focus: Point?
    if let match = state.match {
      guard let value = match.query(in: points) else { return resetDisplay() }
      query = value
    }
    if let index = state.column {
      guard table.tableColumns.indices.contains(index) else { return resetDisplay() }
      order = [NSSortDescriptor(key: table.tableColumns[index].identifier.rawValue, ascending: state.ascending)]
    }
    if let index = state.selection {
      guard points.indices.contains(index) else { return resetDisplay() }
      focus = points[index]
    }
    guard (0..<direction.segmentCount).contains(state.direction) else { return resetDisplay() }
    applyView(query: query, segment: state.direction, order: order)
    guard !visible.isEmpty else { return resetDisplay() }
    if let focus {
      guard let index = visible.firstIndex(of: focus) else { return resetDisplay() }
      table.selectRowIndexes(IndexSet(integer: index), byExtendingSelection: false)
      table.scrollRowToVisible(index)
      refreshSelection()
    }
  }

  private func resetDisplay() {
    applyView(query: "", segment: 0, order: [])
  }

  private func applyView(query: String, segment: Int, order: [NSSortDescriptor]) {
    search.stringValue = query
    direction.selectedSegment = segment
    restoring = true
    table.sortDescriptors = order
    restoring = false
    filterRows()
  }

  @objc private func filterRows() {
    let query = search.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    let segment = direction.selectedSegment
    visible = points.filter {
      if !query.isEmpty && $0.id.range(of: query, options: .caseInsensitive, locale: .current) == nil {
        return false
      }
      switch segment {
      case 1: return $0.difference > 0
      case 2: return $0.difference == 0
      case 3: return $0.difference < 0
      default: return true
      }
    }
    if let sort = table.sortDescriptors.first, let column = sort.key {
      visible.sort { a, b in
        let (left, right) = sort.ascending ? (a, b) : (b, a)
        switch column {
        case "baseline": return left.baseline < right.baseline
        case "candidate": return left.candidate < right.candidate
        case "difference": return left.difference < right.difference
        default: return left.id.localizedStandardCompare(right.id) == .orderedAscending
        }
      }
    }
    table.deselectAll(nil)
    table.reloadData()
    if !visible.isEmpty { table.scrollRowToVisible(0) }
    scroll.isHidden = visible.isEmpty
    status.isHidden = !visible.isEmpty
    status.stringValue = "No matching pairs"
    refreshSelection()
  }

  private func refreshSelection() {
    foot.stringValue = "\(visible.count) of \(result.count) pairs  ·  \(result.delta) overall"
    foot.textColor = WorkspaceType.muted
    copyPair.isEnabled = selected != nil
    addPair.isEnabled = selected != nil && add != nil
    updateViewControls()
  }

  private var selected: Point? {
    guard !scroll.isHidden, visible.indices.contains(table.selectedRow) else { return nil }
    return visible[table.selectedRow]
  }

  /// Keep the individual observation distinct from the estimate across all pairs.
  /// Only the short labels and numeric observations enter the draft, never command text.
  private func quoteSelection() {
    guard let add, let row = selected, window != nil else { return }
    let lines = [
      "Pair \(row.id) · \(result.metric)",
      "\(result.baseline) \(row.baseline) → \(result.candidate) \(row.candidate) · difference \(row.difference)",
      "Overall (\(result.count) pairs) · \(result.delta) · \(result.uncertainty)",
      "Command \(result.job.prefix(12)) · stdout SHA-256 \(result.stdoutSHA.prefix(12))",
    ]
    switch add(lines.map { "> " + $0 }.joined(separator: "\n")) {
    case .placed:
      placed?()
    case .refused(let reason):
      foot.stringValue = reason.label
      foot.textColor = StateTone.err.color
    }
  }

  var selection: String? {
    guard let row = selected else { return nil }
    return ["Pair " + row.id, result.metric, "\(result.baseline) \(row.baseline)",
            "\(result.candidate) \(row.candidate)", "Difference \(row.difference)",
            "Command " + result.job, "Stdout SHA-256 " + result.stdoutSHA].joined(separator: "\n")
  }

  func controlTextDidChange(_ note: Notification) { filterRows() }
  func numberOfRows(in tableView: NSTableView) -> Int { visible.count }
  func tableView(_ tableView: NSTableView, sortDescriptorsDidChange oldDescriptors: [NSSortDescriptor]) {
    if !restoring { filterRows() }
  }
  func tableViewSelectionDidChange(_ notification: Notification) { refreshSelection() }

  func tableView(_ tableView: NSTableView, viewFor tableColumn: NSTableColumn?, row: Int) -> NSView? {
    guard let column = tableColumn, visible.indices.contains(row) else { return nil }
    let point = visible[row]
    let key = column.identifier
    let cell = table.makeView(withIdentifier: key, owner: self) as? NSTextField ?? NSTextField(labelWithString: "")
    cell.identifier = key
    cell.lineBreakMode = .byTruncatingMiddle
    cell.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    cell.alignment = key.rawValue == "id" ? .left : .right
    let value: Double
    switch key.rawValue {
    case "baseline": value = point.baseline
    case "candidate": value = point.candidate
    case "difference": value = point.difference
    default:
      cell.stringValue = point.id
      cell.toolTip = point.id
      return cell
    }
    cell.stringValue = ResearchComparison.format(value, signed: key.rawValue == "difference")
    cell.toolTip = column.title + " · " + String(value)
    return cell
  }
}

@MainActor
final class ResearchComparisonCard: NSView {
  override var isFlipped: Bool { true }
  private var separator: CGFloat?
  private var sample: NSPopover?

  init(_ result: ResearchComparison, width: CGFloat, expanded: Bool, earlier: Bool = false, session: Destination? = nil,
       inspect: ResearchPairList.Read? = nil, add: ResearchPairList.Add? = nil, build: (() -> Void)? = nil,
       toggle: @escaping () -> Void) {
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: 1))
    setAccessibilityElement(false)
    let identifier = "transcript.comparison." + result.job
    setAccessibilityIdentifier(identifier)
    let left: CGFloat = 15
    let area = max(1, width - 2 * left)
    var y: CGFloat = 12
    func line(_ text: String, size: CGFloat = 12, weight: NSFont.Weight = .regular, quiet: Bool = false,
              reserve: CGFloat = 0, indent: CGFloat = 0, code: Bool = false) {
      let field = NSTextField(wrappingLabelWithString: text)
      field.font = code ? .monospacedSystemFont(ofSize: size, weight: weight)
                        : .monospacedDigitSystemFont(ofSize: size, weight: weight)
      field.textColor = quiet ? WorkspaceType.muted : WorkspaceType.body
      field.isSelectable = expanded
      if code {
        field.lineBreakMode = .byCharWrapping
        field.maximumNumberOfLines = 8
        field.cell?.truncatesLastVisibleLine = true
        field.toolTip = text
      }
      let available = max(1, area - reserve - indent)
      field.preferredMaxLayoutWidth = available
      let fit = field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: available, height: 10_000))
      let natural = max(size + 4, ceil(fit?.height ?? size) + 2)
      let height = code ? min(natural, 120) : natural
      field.frame = NSRect(x: left + indent, y: y, width: available, height: height)
      addSubview(field)
      y += height + 3
    }
    let detail = Button(expanded ? "Less" : "Details", toggle)
    detail.setAccessibilityIdentifier(identifier + ".details")
    detail.setAccessibilityLabel(expanded ? "Collapse comparison" : "Comparison details")
    detail.image = NSImage(systemSymbolName: expanded ? "chevron.up" : "chevron.down", accessibilityDescription: nil)
    detail.imagePosition = .imageTrailing
    detail.isBordered = false
    detail.font = .systemFont(ofSize: 12)
    detail.frame = NSRect(x: width - left - 72, y: y - 3, width: 72, height: 22)
    addSubview(detail)
    detail.contentTintColor = StateTone.accent.color
    let heading = earlier ? "Earlier experiment" : "Experiment"
    line("\(heading)  ·  \(result.sampleLabel)", weight: .medium, quiet: true, reserve: 74)
    y += 3
    line(result.title, size: 15, weight: .medium)
    let effectStart = y
    let effectFont = NSFont.monospacedDigitSystemFont(ofSize: 23, weight: .semibold)
    let effectWidth = ceil((result.delta as NSString).size(withAttributes: [.font: effectFont]).width) + 19
    let meansFont = NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .medium)
    let meansWidth = ceil((result.means as NSString).size(withAttributes: [.font: meansFont]).width) + 10
    let inline = effectWidth + meansWidth <= area
    line(result.delta, size: 23, weight: .semibold, reserve: inline ? area - effectWidth : 0)
    let afterEffect = y
    if inline { y = effectStart + 9 }
    line(result.means, size: 13, weight: .medium, indent: inline ? effectWidth : 0)
    y = max(y, afterEffect)
    if let zero = result.zeroRelation {
      let frame = NSRect(x: left, y: y, width: area, height: 25)
      let chart = ComparisonInterval(result, frame: frame)
      chart.setAccessibilityIdentifier(identifier + ".interval")
      chart.toolTip = "\(result.delta) · \(result.uncertainty) · \(zero)"
      addSubview(chart)
      y += 27
      let note = result.uncertainty + "  ·  " + zero
      line(note)
    } else {
      line(result.uncertainty)
    }
    line(result.counts, quiet: true)
    if let build {
      let action = Button("Build explorer", build)
      action.setAccessibilityIdentifier(identifier + ".explore")
      action.setAccessibilityLabel("Build explorer · " + result.title)
      action.toolTip = result.sampleLabel + " · Local comparison"
      action.frame = NSRect(x: left, y: y + 3, width: min(152, area), height: 29)
      addSubview(action)
      y += 38
    }
    if expanded {
      separator = y + 5
      y += 16
      line("Standard error  " + ResearchComparison.format(result.standardError), quiet: true)
      if let sample = result.sampleSequence { line("Pair IDs matched comparison \(sample)", quiet: true) }
      line("Lowest  ·  " + result.example(result.lowest))
      line("Highest  ·  " + result.example(result.highest))
      y += 6
      line("Core command output in this thread", weight: .medium, quiet: true)
      if let source = result.source { line(source, size: 11, code: true) }
      let extra = (inspect == nil ? 0 : 1) + (add == nil ? 0 : 1)
      let preceding = CGFloat(extra) * 106
      let iconCopy = area < preceding + 102 && area >= preceding + 30
      let actions = preceding + (iconCopy ? 30 : 102)
      let stacked = area < actions + 164
      let separate = area < actions
      var actionX = stacked ? left : width - left - actions
      func place(_ control: Button, width: CGFloat = 102) {
        control.font = .systemFont(ofSize: 12)
        control.frame = NSRect(x: actionX, y: y + 3, width: min(area, width), height: 28)
        addSubview(control)
        if separate { y += 32 } else { actionX += width + 4 }
      }
      if let inspect {
        weak var anchor: Button?
        let pairs = Button("View pairs") { [weak self] in
          guard let self, let anchor, anchor.window != nil else { return }
          if let sample, sample.isShown { sample.close(); return }
          let preference = session.flatMap { SavedPairView(session: $0, result: result) }
          let page = ResearchPairList(result, add: add, preference: preference, read: inspect)
          let panel = NSPopover()
          page.placed = { [weak panel] in panel?.close() }
          panel.behavior = .transient
          panel.animates = false
          let content = NSViewController()
          content.view = page
          panel.contentViewController = content
          panel.contentSize = page.frame.size
          sample = panel
          panel.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .maxY)
          page.start()
        }
        anchor = pairs
        pairs.setAccessibilityIdentifier(identifier + ".pairs")
        pairs.setAccessibilityLabel("View \(result.count) pairs · " + result.title)
        place(pairs)
      }
      if let add {
        let prompt = "Add to chat"
        weak var action: Button?
        let quote = Button(prompt) {
          guard let action, action.window != nil else { return }
          let response: String
          switch add(result.quote) {
          case .placed: response = "Added"
          case .refused(.full): response = "Draft full"
          case .refused(.busy): response = "Draft busy"
          case .refused(.unavailable): response = "Unavailable"
          }
          action.title = response
          action.setAccessibilityLabel(response)
          action.isEnabled = false
          DispatchQueue.main.asyncAfter(deadline: .now() + 1.6) { [weak action] in
            action?.title = prompt
            action?.setAccessibilityLabel("Add comparison to chat · " + result.title)
            action?.isEnabled = true
          }
        }
        action = quote
        quote.setAccessibilityIdentifier(identifier + ".quote")
        quote.setAccessibilityLabel("Add comparison to chat · " + result.title)
        quote.toolTip = result.quote
        place(quote)
      }
      let copy = Button.copying("Copy result", icon: iconCopy) {
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        return pasteboard.setString(result.receipt, forType: .string)
      }
      copy.setAccessibilityIdentifier(identifier + ".copy")
      place(copy, width: iconCopy ? 30 : 102)
      let end = separate ? y : y + 31
      if stacked { y = end + 6 }
      y += 3
      line("Command  " + result.job.prefix(12), size: 11, quiet: true, reserve: stacked ? 0 : actions + 6, code: true)
      line("SHA-256  " + result.stdoutSHA.prefix(12), size: 11, quiet: true, reserve: stacked ? 0 : actions + 6, code: true)
      y = max(y, end)
      toolTip = result.receipt
    }
    frame.size.height = y + 10
  }

  required init?(coder: NSCoder) { nil }

  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    if window == nil {
      sample?.close()
      sample = nil
    }
  }

  override func draw(_ dirtyRect: NSRect) {
    let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: rect, xRadius: 12, yRadius: 12)
    WorkspaceType.sideList.setFill()
    path.fill()
    NSColor.labelColor.withAlphaComponent(0.14).setStroke()
    path.stroke()
    if let separator {
      NSColor.separatorColor.setStroke()
      NSBezierPath.strokeLine(from: NSPoint(x: 16, y: separator + 0.5),
                              to: NSPoint(x: bounds.width - 16, y: separator + 0.5))
    }
  }
}
