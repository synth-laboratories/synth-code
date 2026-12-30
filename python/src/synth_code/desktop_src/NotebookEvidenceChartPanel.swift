#if SYNTH_NOTEBOOK
import AppKit

/// A presentation-only editor. A sheet can read verified result versions and
/// append a view revision. It has no access to the composer or the send action.
@MainActor
final class NotebookEvidenceChartPanel: NSView {
  typealias Snapshot = () throws -> EvidenceBook
  typealias Save = (EvidenceChartHistory?, EvidenceChartHistory) throws -> Void
  typealias Loaded = @MainActor (Result<EvidenceSample, Error>) -> Void
  typealias Reader = (EvidenceSource, @escaping Loaded) -> Task<Void, Never>?
  private enum Mode { case view, edit, preview, changes, refresh, history, restore, remove, archived, loading, blocked }

  private let selected: EvidenceSample
  private let snapshot: Snapshot
  private let save: Save
  private let read: Reader
  private var stored: EvidenceChartHistory?
  private var history: EvidenceChartHistory
  private var verified: EvidenceSample?
  private var displayed: EvidenceChart?
  private var mode = Mode.loading
  private var number = 1
  private var request: UUID?
  private var loading: Task<Void, Never>?
  private var closed = false
  private let title = NSTextField(labelWithString: "")
  private let detail = NSTextField(labelWithString: "")
  private let summary = NSTextField(labelWithString: "")
  private let note = NSTextField(wrappingLabelWithString: "")
  private let plot = ComparisonPlot(frame: .zero)
  private let chooser = NSPopUpButton()
  private let mark = NSPopUpButton()
  private let group = NSPopUpButton()
  private let metric = NSPopUpButton()
  private var actions = [Button]()
  private var selectors = [NSTextField]()
  private lazy var done: Button = Button("Done") { [weak self] in self?.dismiss() }
  override var isFlipped: Bool { true }

  static func present(in parent: NSWindow, sample: EvidenceSample, matching revision: UUID?,
                      read fetch: @escaping (EvidenceSource) async throws -> EvidenceSample,
                      snapshot: @escaping Snapshot, save: @escaping Save) throws {
    guard parent.attachedSheet == nil else { throw EvidenceError.unavailable }
    let content = try Self(sample: sample, matching: revision, snapshot: snapshot, save: save) { source, receive in
      Task { @MainActor in
        do {
          let sample = try await fetch(source)
          if !Task.isCancelled { receive(.success(sample)) }
        } catch {
          if !Task.isCancelled { receive(.failure(error)) }
        }
      }
    }
    let sheet = NSWindow(contentRect: content.bounds, styleMask: [.titled], backing: .buffered, defer: false)
    sheet.title = "Comparison view"
    sheet.isReleasedWhenClosed = false
    sheet.contentView = content
    sheet.initialFirstResponder = content.done
    content.start()
    parent.beginSheet(sheet) { [weak content] _ in content?.stop() }
  }

  init(sample: EvidenceSample, matching revision: UUID? = nil, snapshot: @escaping Snapshot,
       save: @escaping Save, read: @escaping Reader) throws {
    let book = try snapshot()
    guard let draft = book.current, draft.source == sample.source else { throw EvidenceError.changed }
    let prior = book.chart(for: sample.source)
    if let revision, prior?.revision != revision { throw EvidenceError.conflict }
    if let prior { history = prior }
    else {
      let original = try EvidenceChart(sample, excluding: draft.excluded, style: .init(group: .outcomes))
      history = EvidenceChartHistory(original)
    }
    stored = prior
    selected = sample
    self.snapshot = snapshot
    self.save = save
    self.read = read
    super.init(frame: NSRect(x: 0, y: 0, width: 492, height: 350))
    identifier = NSUserInterfaceItemIdentifier("research.chart.panel")
    title.font = .systemFont(ofSize: 19, weight: .semibold)
    detail.font = .systemFont(ofSize: 13)
    detail.textColor = .secondaryLabelColor
    summary.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium)
    note.font = .systemFont(ofSize: 13)
    note.maximumNumberOfLines = 2
    for field in [title, detail, summary, note] { field.lineBreakMode = .byTruncatingTail }
    done.keyEquivalent = "\u{1b}"
    done.keyEquivalentModifierMask = []
    for view: NSView in [title, done, detail, summary, plot, note] { addSubview(view) }
    mark.addItems(withTitles: EvidenceChart.Mark.allCases.map(\.rawValue))
    group.addItems(withTitles: EvidenceChart.Group.allCases.map(\.rawValue))
    for (label, popup) in [("Mark", mark), ("Group by", group), ("Metric", metric), ("Version", chooser)] {
      let field = NSTextField(labelWithString: label)
      field.font = .systemFont(ofSize: 12, weight: .medium)
      selectors.append(field)
      popup.setAccessibilityLabel(label)
      popup.target = self
      popup.action = #selector(changeChoice(_:))
      addSubview(field)
      addSubview(popup)
    }
    resetControls()
  }

  required init?(coder: NSCoder) { nil }

  func start() { showCurrent() }

  private func stop() {
    closed = true
    request = nil
    loading?.cancel()
    loading = nil
    verified = nil
  }

  private func dismiss() {
    stop()
    if let window, let parent = window.sheetParent { parent.endSheet(window) }
  }

  /// Recheck profile, owning window, permission generation and the exact chart revision.
  private func checked() throws -> EvidenceBook {
    guard !closed else { throw EvidenceError.access }
    let book = try snapshot()
    guard book.current?.source == selected.source, book.chart(for: selected.source) == stored else {
      throw EvidenceError.conflict
    }
    return book
  }

  private func load(_ source: EvidenceSource, then: @escaping (NotebookEvidenceChartPanel, EvidenceSample) throws -> Void) {
    loading?.cancel()
    let token = UUID()
    request = token
    let finish: Loaded = { [weak self] result in
      guard let self, self.request == token, !self.closed else { return }
      self.request = nil
      self.loading = nil
      do {
        let book = try self.checked()
        let sample = try result.get()
        guard sample.source == source, book.sources.contains(source) else { throw EvidenceError.changed }
        try book.estimates?[source.id]?.verify(sample)
        self.verified = sample
        try then(self, sample)
      } catch { self.fail(error) }
    }
    do {
      _ = try checked()
      if source == selected.source { finish(.success(selected)) }
      else if let verified, source == verified.source { finish(.success(verified)) }
      else {
        render(.loading, label: "Verifying comparison", text: source.label)
        loading = read(source, finish)
      }
    } catch { request = nil; fail(error) }
  }

  private func showCurrent() {
    guard let chart = history.current else { fail(EvidenceError.damaged); return }
    load(chart.source) { panel, sample in
      try chart.verify(sample)
      if panel.history.archived {
        panel.render(.archived, label: "View archived", text: "Source and version history retained.")
      } else {
        panel.render(.view, label: "Paired comparison", chart: chart)
      }
    }
  }

  private func fail(_ error: Error) {
    verified = nil
    let reason = (error as? EvidenceError)?.rawValue ?? "Comparison unavailable"
    render(.blocked, label: reason, text: "View unchanged")
  }

  private func write(_ change: EvidenceChartHistory.Change) throws {
    _ = try checked()
    let next = try history.applying(change)
    try save(stored, next)
    stored = next
    history = next
    showCurrent()
  }

  private func checkUpdates(_ book: EvidenceBook) {
    guard let current = history.current else { fail(EvidenceError.damaged); return }
    let source = current.source
    guard let found = book.sources.last(where: { $0.sequence > source.sequence && $0.compatible(with: source) }) else {
      render(.view, label: "Paired comparison", chart: current, text: "No newer result")
      return
    }
    load(found) { panel, sample in
      let next = try EvidenceChart(sample, excluding: current.excluded, style: current.style)
      _ = try panel.history.applying(.refresh(next))
      panel.render(.changes, label: "Update available", chart: current, proposed: next)
    }
  }

  private func showHistory(_ index: Int? = nil) {
    let count = history.versions.count
    let preferred: Int? = history.pinned.flatMap { $0 == count ? nil : $0 }
    number = index ?? preferred ?? max(1, count - 1)
    guard (1...count).contains(number) else { fail(EvidenceError.damaged); return }
    let version = history.versions[number - 1]
    load(version.source) { panel, sample in
      try version.verify(sample)
      panel.render(.history, label: "Version history", chart: version)
    }
  }

  private func edit(_ chart: EvidenceChart) {
    guard let index = EvidenceChart.Mark.allCases.firstIndex(of: chart.style.mark),
          let grouping = EvidenceChart.Group.allCases.firstIndex(of: chart.style.group) else {
      fail(EvidenceError.damaged)
      return
    }
    mark.selectItem(at: index)
    group.selectItem(at: grouping)
    configureMetric(chart, rates: chart.style.rates)
    render(.edit, label: "Edit comparison", chart: chart)
  }

  private func configureMetric(_ chart: EvidenceChart, rates: Bool) {
    let counts = chart.binary || group.selectedItem?.title == EvidenceChart.Group.outcomes.rawValue
    metric.removeAllItems()
    metric.addItems(withTitles: counts ? ["Count", "Percentage"] : ["Mean"])
    metric.selectItem(at: counts && rates ? 1 : 0)
    metric.isEnabled = counts
  }

  @objc private func changeChoice(_ sender: NSPopUpButton) {
    do {
      _ = try checked()
      if mode == .history, sender === chooser {
        showHistory(history.versions.count - chooser.indexOfSelectedItem)
      } else if mode == .edit, let chart = history.current {
        if sender === group { configureMetric(chart, rates: metric.indexOfSelectedItem == 1) }
        let proposal = try editedChart()
        actions.first?.isEnabled = proposal != chart
      }
    } catch { fail(error) }
  }

  private func editedChart() throws -> EvidenceChart {
    guard let current = history.current, let verified, verified.source == current.source,
          let mark = EvidenceChart.Mark(rawValue: self.mark.title), let group = EvidenceChart.Group(rawValue: self.group.title)
    else { throw EvidenceError.changed }
    let style = EvidenceChart.Style(mark: mark, group: group, rates: metric.indexOfSelectedItem == 1)
    return try EvidenceChart(verified, excluding: current.excluded, style: style)
  }

  private func resetControls() {
    for action in actions { action.removeFromSuperview() }
    actions.removeAll()
    for popup in [mark, group, metric, chooser] { popup.isHidden = true }
    for field in selectors { field.isHidden = true }
    note.isHidden = false
  }

  private func action(_ label: String, main: Bool = false, enabled: Bool = true,
                      _ perform: @escaping (NotebookEvidenceChartPanel, EvidenceBook) throws -> Void) {
    let button = Button(label) { [weak self] in
      guard let self, self.request == nil else { return }
      do { try perform(self, self.checked()) }
      catch { self.fail(error) }
    }
    button.isMain = main
    button.isEnabled = enabled
    actions.append(button)
    addSubview(button)
  }

  private func versionLabel(_ value: Int) -> String {
    let version = history.versions[value - 1]
    var labels = ["v\(value)", "#\(version.source.sequence)", version.style.mark.rawValue, version.style.group.rawValue]
    if value == history.versions.count { labels.append("Current") }
    if value == history.pinned { labels.append("Pinned") }
    if value == 1 { labels.append("Original") }
    return labels.joined(separator: " · ")
  }

  private func difference(_ chart: EvidenceChart) -> String {
    let value: String
    if let a = chart.totals.baselineWins, let b = chart.totals.candidateWins {
      value = a == b ? "Tied" : String(format: "%+d", b - a)
    } else { value = ResearchComparison.format(chart.totals.delta, signed: true) }
    return "#\(chart.source.sequence) · \(chart.totals.retained) pairs · \(value)"
  }

  private func render(_ next: Mode, label: String, chart: EvidenceChart? = nil,
                      proposed: EvidenceChart? = nil, text: String? = nil) {
    resetControls()
    mode = next
    displayed = chart
    title.stringValue = label
    detail.stringValue = chart?.details ?? ""
    summary.stringValue = chart.map { $0.totals.summary($0.source) } ?? ""
    plot.show(chart)
    let count = history.versions.count
    let pin = history.pinned.map { " · Pinned v\($0)" } ?? ""
    note.stringValue = text ?? "Version \(count)\(pin) · Manual refresh · Read only"
    note.textColor = next == .blocked ? StateTone.warn.color : .secondaryLabelColor
    switch next {
    case .view:
      guard let chart else { return }
      action("Edit view", main: true) { panel, _ in panel.edit(chart) }
      let pinTitle = history.pinned == count ? "Unpin" : history.pinned == nil ? "Pin view" : "Pin v\(count)"
      action(pinTitle) { panel, _ in try panel.write(.pin) }
      action("Check for updates") { panel, book in panel.checkUpdates(book) }
      action("Version history") { panel, _ in panel.showHistory() }
    case .edit:
      note.isHidden = true
      for popup in [mark, group, metric] { popup.isHidden = false }
      for field in selectors.prefix(3) { field.isHidden = false }
      action("Preview change", main: true, enabled: false) { panel, _ in
        let chart = try panel.editedChart()
        _ = try panel.history.applying(.edit(chart))
        panel.render(.preview, label: "Preview change", chart: chart, text: "Unsaved · Version \(count + 1)")
      }
      action("Cancel") { panel, _ in panel.showCurrent() }
    case .preview:
      guard let chart else { return }
      action("Save version", main: true) { panel, _ in try panel.write(.edit(chart)) }
      action("Discard") { panel, _ in panel.showCurrent() }
    case .changes:
      guard let chart, let proposed else { return }
      let changes = "Current \(difference(chart))\nProposed \(difference(proposed))"
      note.stringValue = changes
      action("Preview refresh", main: true) { panel, _ in
        panel.render(.refresh, label: "Preview refresh", chart: proposed, text: changes)
      }
      action("Keep #\(chart.source.sequence)") { panel, _ in panel.showCurrent() }
    case .refresh:
      guard let chart else { return }
      action("Accept update", main: true) { panel, _ in try panel.write(.refresh(chart)) }
      action("Discard") { panel, _ in panel.showCurrent() }
    case .history:
      chooser.removeAllItems()
      for value in (1...count).reversed() { chooser.addItem(withTitle: versionLabel(value)) }
      chooser.selectItem(at: count - number)
      chooser.isHidden = false
      selectors.last?.isHidden = false
      note.isHidden = true
      if let chart, number < count, let current = history.current {
        let target = number
        action("Restore v\(target)", main: true) { panel, _ in
          let diff = "Current v\(count) · \(panel.difference(current))\nCopy v\(target) · \(panel.difference(chart))"
          panel.render(.restore, label: "Restore version \(target)?", chart: chart, text: diff)
        }
      }
      if stored != nil {
        action("Remove view") { panel, _ in
          panel.render(.remove, label: "Remove this view?", chart: chart,
                       text: "Source retained · Version history archived")
        }
      }
      action("Back") { panel, _ in panel.showCurrent() }
    case .restore:
      action("Restore copy", main: true) { panel, _ in try panel.write(.restore(panel.number)) }
      action("Cancel") { panel, _ in panel.showHistory(panel.number) }
    case .remove:
      action("Remove view") { panel, _ in try panel.write(.archive) }
      action("Cancel", main: true) { panel, _ in panel.showHistory(panel.number) }
    case .archived:
      action("Undo removal", main: true) { panel, _ in try panel.write(.undo) }
    case .loading, .blocked: break
    }
    for field in [title, detail, summary, note] { field.toolTip = field.stringValue }
    setAccessibilityLabel(label)
    needsLayout = true
    window?.recalculateKeyViewLoop()
  }

  override func layout() {
    super.layout()
    let w = bounds.width - 36
    title.frame = NSRect(x: 18, y: 13, width: w - 76, height: 26)
    done.frame = NSRect(x: bounds.width - 84, y: 10, width: 66, height: 32)
    detail.frame = NSRect(x: 18, y: 44, width: w, height: 19)
    summary.frame = NSRect(x: 18, y: 66, width: w, height: 20)
    plot.frame = NSRect(x: 18, y: 91, width: w, height: 135)
    note.frame = NSRect(x: 18, y: displayed == nil ? 68 : 240, width: w, height: 45)
    let unit = floor((w + 12) / 3)
    for (index, popup) in [mark, group, metric, chooser].enumerated() {
      let x: CGFloat = index == 3 ? 18 : 18 + CGFloat(index) * unit
      let width = index == 3 ? w : unit - 12
      selectors[index].frame = NSRect(x: x, y: 231, width: width, height: 19)
      popup.frame = NSRect(x: x, y: 251, width: width, height: 30)
    }
    let widths: [CGFloat] = actions.count == 4 ? [91, 80, 137, 124] : []
    var x: CGFloat = 18
    let span = floor((w + 8) / CGFloat(max(1, actions.count))) - 8
    for (index, button) in actions.enumerated() {
      let width = widths.isEmpty ? min(span, 168) : widths[index]
      button.frame = NSRect(x: x, y: 296, width: width, height: 36)
      x += width + 8
    }
  }
}


/// Draw marks against a shared zero, with real text cells for keyboard and VoiceOver users.
@MainActor
private final class ComparisonPlot: NSView {
  private var names = [NSTextField]()
  private var values = [NSTextField]()
  private var data = [EvidenceChart.Bar]()
  private var dots = false
  override var isFlipped: Bool { true }

  func show(_ chart: EvidenceChart?) {
    for field in names + values { field.removeFromSuperview() }
    names.removeAll()
    values.removeAll()
    data = chart?.bars ?? []
    dots = chart?.style.mark == .dots
    isHidden = chart == nil
    for bar in data {
      let name = NSTextField(labelWithString: bar.name)
      let value = NSTextField(labelWithString: bar.label)
      name.font = .systemFont(ofSize: 13, weight: .medium)
      value.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium)
      value.alignment = .right
      for field in [name, value] {
        field.lineBreakMode = .byTruncatingTail
        field.toolTip = bar.name + " · " + bar.label
        addSubview(field)
      }
      names.append(name)
      values.append(value)
    }
    needsLayout = true
    needsDisplay = true
  }

  override func layout() {
    super.layout()
    let row = bounds.height / CGFloat(max(1, data.count))
    for i in data.indices {
      let y = floor((CGFloat(i) + 0.5) * row) - 9
      names[i].frame = NSRect(x: 0, y: y, width: 122, height: 19)
      values[i].frame = NSRect(x: bounds.width - 100, y: y, width: 100, height: 19)
    }
  }

  override func draw(_ rect: NSRect) {
    guard !data.isEmpty, bounds.width > 250 else { return }
    let left: CGFloat = 134, right = bounds.width - 110
    let negative = data.contains { $0.value < 0 }
    let zero = negative ? (left + right) / 2 : left
    let maximum = data.map { abs($0.value) }.max() ?? 0
    let row = bounds.height / CGFloat(data.count)
    NSColor.separatorColor.setFill()
    NSRect(x: zero, y: 3, width: 1, height: bounds.height - 6).fill()
    for (index, bar) in data.enumerated() {
      let value = maximum > 0 ? CGFloat(bar.value / maximum) : 0
      let point = zero + value * (right - zero)
      let mid = (CGFloat(index) + 0.5) * row
      StateTone.accent.color.setFill()
      if dots {
        NSBezierPath(ovalIn: NSRect(x: point - 5, y: mid - 5, width: 10, height: 10)).fill()
      } else if point != zero {
        let band = NSRect(x: min(point, zero), y: mid - 7, width: abs(point - zero), height: 14)
        NSBezierPath(roundedRect: band, xRadius: 3, yRadius: 3).fill()
      }
    }
  }
}
#endif
