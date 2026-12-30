#if SYNTH_NOTEBOOK
import AppKit

/// The table and the map share identifiers, never a mutable array index. A compact
/// window can drop the map without losing any measurement or the current anchor.
@MainActor
final class NotebookEvidenceRows: NSView, NSTableViewDataSource, NSTableViewDelegate {
  enum Event { case pick(String), anchor(String), filter(EvidenceDraft.Filter), attach, chart }
  var onEvent: ((Event) -> Void)?
  private let matrix = NotebookPairMatrix(frame: .zero)
  var allowAttachment = true { didSet { matrix.allowAttachment = allowAttachment } }
  private lazy var viewChart: Button = Button("View") { [weak self] in self?.onEvent?(.chart) }
  private let table = NSTableView()
  private let scroll = NSScrollView()
  private let filter = NSSegmentedControl(labels: EvidenceDraft.Filter.allCases.map(\.rawValue),
                                          trackingMode: .selectOne, target: nil, action: nil)
  private var rows = [EvidenceSample.Row]()
  private var excluded = Set<String>()
  private var restoring = false
  private var restoreRow: String?
  private var lastAnchor: String?
  override var isFlipped: Bool { true }

  override init(frame: NSRect) {
    super.init(frame: frame)
    viewChart.identifier = NSUserInterfaceItemIdentifier("research.chart")
    viewChart.isEnabled = false
    filter.target = self
    filter.action = #selector(changeFilter)
    filter.setAccessibilityLabel("Pair filter")
    filter.isEnabled = false
    matrix.onChoose = { [weak self] in self?.onEvent?(.pick($0)) }
    matrix.onAttach = { [weak self] in self?.onEvent?(.attach) }
    for name in ["Pair", "Base", "Candidate", "Δ"] {
      let column = NSTableColumn(identifier: NSUserInterfaceItemIdentifier(name))
      column.title = name
      column.width = 79
      column.minWidth = 60
      table.addTableColumn(column)
    }
    table.intercellSpacing = NSSize(width: 6, height: 2)
    table.rowHeight = 26
    table.usesAlternatingRowBackgroundColors = true
    table.allowsMultipleSelection = false
    table.setAccessibilityLabel("Paired measurements")
    table.delegate = self
    table.dataSource = self
    scroll.hasVerticalScroller = true
    scroll.hasHorizontalScroller = true
    scroll.autohidesScrollers = true
    scroll.documentView = table
    for view in [filter, viewChart, matrix, scroll] as [NSView] { addSubview(view) }
    NotificationCenter.default.addObserver(self, selector: #selector(scrolled),
      name: NSView.boundsDidChangeNotification, object: scroll.contentView)
    scroll.contentView.postsBoundsChangedNotifications = true
  }
  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    restoring = true
    defer { restoring = false }
    let width = bounds.width
    let stacked = width < filter.intrinsicContentSize.width + 104
    let top: CGFloat = stacked ? 62 : 34
    filter.frame = NSRect(x: 0, y: 0, width: stacked ? width : width - 104, height: 26)
    viewChart.frame = NSRect(x: stacked ? 0 : width - 100, y: stacked ? 29 : 0,
                             width: stacked ? width : 100, height: 27)
    let available = max(0, bounds.height - top)
    let chart = matrix.fittedHeight(width, available: available)
    matrix.isHidden = chart == 0
    matrix.frame = NSRect(x: 0, y: top, width: width, height: chart)
    scroll.frame = NSRect(x: 0, y: top + chart, width: width, height: available - chart)
    let columnWidth = max(79, floor(scroll.contentSize.width / 4) - table.intercellSpacing.width)
    for column in table.tableColumns where column.width != columnWidth { column.width = columnWidth }
    if let id = restoreRow, scroll.contentSize.height > 1 {
      if let row = rows.firstIndex(where: { $0.id == id }) {
        scroll.contentView.scroll(to: NSPoint(x: 0, y: table.rect(ofRow: row).minY))
        scroll.reflectScrolledClipView(scroll.contentView)
      }
      restoreRow = nil
    }
  }

  func clear() {
    restoring = true
    filter.isEnabled = false
    viewChart.isEnabled = false
    updateChart(nil)
    matrix.clear()
    rows.removeAll()
    excluded.removeAll()
    lastAnchor = nil
    restoreRow = nil
    table.deselectAll(nil)
    table.reloadData()
    restoring = false
  }

  func updateChart(_ history: EvidenceChartHistory?) {
    let pin = history?.pinned.map { "Pinned v\($0)" }
    viewChart.title = history?.archived == true ? "Archived" : pin ?? "View"
    viewChart.setAccessibilityLabel("Comparison view · " + viewChart.title)
  }

  func present(_ sample: EvidenceSample, draft: EvidenceDraft, history: EvidenceChartHistory? = nil) {
    updateChart(history)
    viewChart.isEnabled = true
    restoring = true
    defer { restoring = false }
    table.tableColumns[1].title = draft.source.baseline
    table.tableColumns[2].title = draft.source.candidate
    filter.isEnabled = true
    filter.selectedSegment = EvidenceDraft.Filter.allCases.firstIndex(of: draft.filter) ?? 0
    excluded = draft.excluded
    rows = sample.rows.filter {
      switch draft.filter {
      case .all: return true
      case .changed: return $0.difference != 0
      case .excluded: return excluded.contains($0.id)
      }
    }
    table.reloadData()
    table.deselectAll(nil)
    if let index = rows.firstIndex(where: { $0.id == draft.selected }) {
      table.selectRowIndexes(IndexSet(integer: index), byExtendingSelection: false)
    }
    lastAnchor = draft.topRow
    restoreRow = draft.topRow ?? rows.first?.id
    matrix.show(sample, draft: draft)
    needsLayout = true
  }

  func contains(_ id: String) -> Bool { rows.contains { $0.id == id } }

  func reflectSelection(_ draft: EvidenceDraft) {
    matrix.update(draft)
    guard let id = draft.selected, let index = rows.firstIndex(where: { $0.id == id }) else { return }
    layoutSubtreeIfNeeded()
    if index != table.selectedRow {
      restoring = true
      table.selectRowIndexes(IndexSet(integer: index), byExtendingSelection: false)
      restoring = false
    }
    table.scrollRowToVisible(index)
    scrolled()
  }

  @objc private func scrolled() {
    guard !restoring, restoreRow == nil, !rows.isEmpty, !isHiddenOrHasHiddenAncestor else { return }
    let index = table.rows(in: table.visibleRect).location
    guard rows.indices.contains(index), rows[index].id != lastAnchor else { return }
    lastAnchor = rows[index].id
    onEvent?(.anchor(rows[index].id))
  }

  @objc private func changeFilter() {
    guard EvidenceDraft.Filter.allCases.indices.contains(filter.selectedSegment) else { return }
    onEvent?(.filter(EvidenceDraft.Filter.allCases[filter.selectedSegment]))
  }

  func numberOfRows(in tableView: NSTableView) -> Int { rows.count }

  func tableViewSelectionDidChange(_ notification: Notification) {
    let row = table.selectedRow
    guard !restoring, rows.indices.contains(row) else { return }
    onEvent?(.pick(rows[row].id))
  }

  func tableView(_ tableView: NSTableView, viewFor column: NSTableColumn?, row: Int) -> NSView? {
    guard rows.indices.contains(row), let column else { return nil }
    let point = rows[row]
    let label = NSTextField(labelWithString: "")
    label.font = .monospacedDigitSystemFont(ofSize: 13, weight: .regular)
    let omitted = excluded.contains(point.id)
    switch column.identifier.rawValue {
    case "Pair": label.stringValue = (omitted ? "− " : "") + point.id
    case "Base": label.stringValue = ResearchComparison.format(point.baseline)
    case "Candidate": label.stringValue = ResearchComparison.format(point.candidate)
    default: label.stringValue = ResearchComparison.format(point.difference, signed: true)
    }
    label.toolTip = label.stringValue
    label.textColor = omitted ? WorkspaceType.muted : WorkspaceType.body
    return label
  }
}
#endif
