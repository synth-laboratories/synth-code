import AppKit

/// A live view of the conversation as the bridge sends it (`inline_views.py`): a progress, some values, bars, lines or a table.
struct InlineView: InlineContent {
  enum Kind: String { case progress, metric, line, bars, table }

  struct Point: Equatable {
    let at: Date
    let last: Double?, min: Double?, max: Double?
  }

  struct Series: Equatable {
    let name: String, unit: String
    let readings: Int
    let last: Double?, min: Double?, max: Double?
    let points: [Point]
  }

  let id: String, kind: Kind, title: String
  /// The lines of data that the view has room for.
  let rows: Int
  let shown: Bool
  /// Seconds between two reads while it runs, as the client of the runtime decides them.
  let every: Double
  let face: PillFace
  let share: Double?
  let updated: Date?
  let series: [Series]

  var place: InlinePlace {
    InlinePlace(id: id, height: shown ? InlineViewCard.head + InlineViewCard.body(kind, rows: rows) + InlineViewCard.foot : InlineViewCard.head)
  }

  init?(_ row: [String: Any]) {
    func number(_ value: Any?) -> Double? { (value as? NSNumber)?.doubleValue }
    guard let id = row["id"] as? String, let kind = (row["kind"] as? String).flatMap(Kind.init), let title = row["title"] as? String,
          let rows = row["rows"] as? Int, let shown = row["shown"] as? Bool, let named = row["face"] as? [String: Any],
          let state = (named["state"] as? String).flatMap(PillState.init), let series = row["series"] as? [[String: Any]] else { return nil }
    (self.id, self.kind, self.title, self.rows, self.shown) = (id, kind, title, rows, shown)
    face = PillFace(name: named["name"] as? String ?? title, state: state,
                    amount: number(named["value"]).map { .number($0, unit: named["unit"] as? String ?? "") })
    every = number(row["every"]) ?? 1
    share = number(row["share"])
    updated = (row["updated"] as? String).flatMap(Moment.recorded)
    self.series = series.map { one in
      Series(name: one["name"] as? String ?? "", unit: one["unit"] as? String ?? "", readings: one["readings"] as? Int ?? 0,
             last: number(one["last"]), min: number(one["min"]), max: number(one["max"]),
             points: (one["points"] as? [[Any]] ?? []).compactMap { point in
               guard point.count == 4, let at = number(point[0]) else { return nil }
               return Point(at: Date(timeIntervalSince1970: at / 1000), last: number(point[1]), min: number(point[2]), max: number(point[3]))
             })
    }
  }

  static func list(_ value: Any?) -> [InlineSlot<InlineView>] {
    (value as? [[String: Any]] ?? []).compactMap { InlineView($0).map(InlineSlot.init) }
  }

  /// A value as its pill writes it. A dash stands for one that nobody measured.
  static func text(_ value: Double?, _ unit: String = "") -> String {
    value.map { PillAmount.number($0, unit: unit).text(now: .now) } ?? "—"
  }

  /// The value in twelve digits, for the point or the row that a person chose.
  static func exact(_ value: Double?, _ unit: String) -> String {
    guard let value else { return "—" }
    let digits = abs(value) < 1e15 && value == value.rounded() ? String(format: "%.0f", value) : String(format: "%.12g", value)
    return unit.isEmpty ? digits : digits + " " + unit
  }

  /// What VoiceOver reads and what goes into a message: the values of the view and nothing else.
  var spoken: String {
    let values = kind == .progress ? [] : series.map { $0.name + " " + Self.text($0.last, $0.unit) }
    let own = series.count == 1 && kind == .line ? [range(series[0])].compactMap { $0 } : values
    return ([face.spoken(now: .now)] + own).joined(separator: ", ")
  }

  func range(_ line: Series, counted: Bool = true) -> String? {
    guard line.min != nil else { return nil }
    return "min \(Self.text(line.min)) · max \(Self.text(line.max))" + (counted ? " · \(line.readings) reading\(line.readings == 1 ? "" : "s")" : "")
  }

  /// The line of a message that names this view.
  var reference: String { "[\(title)] " + spoken }
}

/// Draws one live view. It has one height from its first moment, and new data only draw it again where it stands.
@MainActor
final class InlineViewCard: NSView, InlineStanding {
  nonisolated static let head: CGFloat = 32, foot: CGFloat = 26, row: CGFloat = 22
  nonisolated private static let single: CGFloat = 92, strip: CGFloat = 44, edge: CGFloat = 12, action: CGFloat = 24

  nonisolated static func body(_ kind: InlineView.Kind, rows: Int) -> CGFloat {
    switch kind {
    case .progress: row
    case .line: rows == 1 ? single : CGFloat(rows) * strip
    case .metric, .bars: CGFloat(rows) * row
    case .table: CGFloat(rows + 1) * row
    }
  }

  /// What the person can do with a view.
  struct Actions {
    var toggle: (_ id: String, _ shown: Bool) -> Void
    var quote: (_ text: String) -> Void
    var open: ((_ id: String) -> Void)?
    var keep: ((_ view: InlineView, _ floating: Bool) -> Void)?
  }

  /// A point of a line, or the row of a list. It holds while new data arrive.
  private enum Pick: Equatable {
    case point(line: Int, at: Date)
    case row(Int)
  }

  private(set) var content: InlineView
  private let actions: Actions
  private var pick: Pick? { didSet { if pick != oldValue { changed() } } }
  private var hover: Pick? { didSet { if hover != oldValue { needsDisplay = true } } }

  override var isFlipped: Bool { true }
  override var acceptsFirstResponder: Bool { true }

  init(_ content: InlineView, width: CGFloat, height: CGFloat? = nil, actions: Actions) {
    (self.content, self.actions) = (content, actions)
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: height ?? content.place.height))
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    changed()
  }

  required init?(coder: NSCoder) { nil }

  func show(_ content: InlineView) {
    self.content = content
    changed()
  }

  private func changed() {
    needsDisplay = true
    setAccessibilityLabel(content.spoken)
    setAccessibilityValue(readout(pick))
    setAccessibilityExpanded(content.shown)
    toolTip = content.shown ? nil : content.spoken
    var offered = [NSAccessibilityCustomAction(name: content.shown ? "Close" : "Open") { [weak self] in self?.turn(); return true },
                   NSAccessibilityCustomAction(name: "Add to message") { [weak self] in self?.quote(); return true }]
    if actions.open != nil {
      offered.append(NSAccessibilityCustomAction(name: "Open as panel") { [weak self] in self?.enlarge(); return true })
    }
    if actions.keep != nil {
      offered.append(NSAccessibilityCustomAction(name: "Keep as pill") { [weak self] in self?.keep(false); return true })
    }
    setAccessibilityCustomActions(offered)
  }

  // MARK: Actions

  @objc private func turn() { actions.toggle(content.id, !content.shown) }
  @objc private func enlarge() { actions.open?(content.id) }
  private func keep(_ floating: Bool) { actions.keep?(content, floating) }
  @objc private func quote() {
    actions.quote(content.reference + (readout(pick).map { " · " + $0 } ?? ""))
  }

  override func menu(for event: NSEvent) -> NSMenu? { choices() }

  func choices() -> NSMenu {
    let menu = NSMenu()
    func add(_ title: String, _ action: Selector) { menu.addItem(withTitle: title, action: action, keyEquivalent: "").target = self }
    add("Add to message", #selector(quote))
    if actions.open != nil { add("Open as panel", #selector(enlarge)) }
    if actions.keep != nil { PillMenu.addKeep(to: menu) { [weak self] in self?.keep($0) } }
    add(content.shown ? "Close" : "Open", #selector(turn))
    return menu
  }

  private var moreFrame: NSRect { NSRect(x: bounds.width - Self.edge - Self.action + 6, y: (Self.head - Self.action) / 2, width: Self.action, height: Self.action) }

  override func mouseDown(with event: NSEvent) {
    let at = convert(event.locationInWindow, from: nil)
    if moreFrame.contains(at) { NSMenu.popUpContextMenu(choices(), with: event, for: self); return }
    if at.y < Self.head { turn(); return }
    window?.makeFirstResponder(self)
    let hit = target(at)
    pick = hit == pick ? nil : hit
  }

  override func mouseMoved(with event: NSEvent) { hover = target(convert(event.locationInWindow, from: nil)) }
  override func mouseExited(with event: NSEvent) { hover = nil }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.activeInKeyWindow, .mouseMoved, .mouseEnteredAndExited, .inVisibleRect], owner: self))
  }

  override func keyDown(with event: NSEvent) {
    switch event.specialKey {
    case .leftArrow, .upArrow: step(-1)
    case .rightArrow, .downArrow: step(1)
    default: super.keyDown(with: event)
    }
  }
  override func cancelOperation(_ sender: Any?) { pick = nil }

  /// The next point of the chosen line, or the next row.
  func step(_ by: Int) {
    guard content.shown else { return }
    if content.kind == .line {
      let line: Int, from: Date?
      if case .point(let held, let at)? = pick { (line, from) = (held, at) } else { (line, from) = (0, nil) }
      guard content.series.indices.contains(line) else { return }
      let points = content.series[line].points
      guard !points.isEmpty else { return }
      let now = from.flatMap { at in points.firstIndex { $0.at >= at } } ?? (by < 0 ? points.count : -1)
      pick = .point(line: line, at: points[min(max(now + by, 0), points.count - 1)].at)
      return
    }
    guard !content.series.isEmpty, content.kind != .progress else { return }
    var now = by < 0 ? content.series.count : -1
    if case .row(let held)? = pick { now = held }
    pick = .row(min(max(now + by, 0), content.series.count - 1))
  }

  /// The exact value of what is chosen.
  private func readout(_ pick: Pick?) -> String? {
    switch pick {
    case .point(let line, let at)?:
      guard content.series.indices.contains(line), let point = nearest(content.series[line].points, to: at) else { return nil }
      let one = content.series[line]
      let value = InlineView.exact(point.last, one.unit) + " · " + moment(point.at)
      return content.series.count == 1 ? value : one.name + " " + value
    case .row(let index)?:
      guard content.series.indices.contains(index) else { return nil }
      let one = content.series[index]
      return [one.name + " " + InlineView.exact(one.last, one.unit), content.range(one)].compactMap { $0 }.joined(separator: " · ")
    case nil: return nil
    }
  }

  /// A time of today, or the day of an older one. A narrow view leaves the year out.
  private func moment(_ at: Date) -> String {
    if Calendar.current.isDateInToday(at) { return at.formatted(date: .omitted, time: .standard) }
    return bounds.width > 420 ? at.formatted(date: .abbreviated, time: .standard) : at.formatted(.dateTime.month(.abbreviated).day().hour().minute())
  }

  private func nearest(_ points: [InlineView.Point], to at: Date) -> InlineView.Point? {
    points.min { abs($0.at.timeIntervalSince(at)) < abs($1.at.timeIntervalSince(at)) }
  }

  // MARK: Places

  private var inner: NSRect { NSRect(x: Self.edge, y: Self.head, width: max(0, bounds.width - 2 * Self.edge), height: max(0, bounds.height - Self.head - Self.foot)) }
  private var names: CGFloat { min(inner.width * 0.3, 170) }

  /// The plot of the line at INDEX. Several lines stand one below the other, each with its own scale.
  private func plot(_ index: Int) -> NSRect {
    guard content.series.count > 1 || content.rows > 1 else { return inner.insetBy(dx: 5, dy: 6) }
    let height = inner.height / CGFloat(max(1, content.rows))
    let side = names + 8
    return NSRect(x: inner.minX + side, y: inner.minY + CGFloat(index) * height, width: max(1, inner.width - side - 100), height: height).insetBy(dx: 5, dy: 7)
  }

  private func rowFrame(_ index: Int) -> NSRect {
    NSRect(x: inner.minX, y: inner.minY + CGFloat(index + (content.kind == .table ? 1 : 0)) * Self.row, width: inner.width, height: Self.row)
  }

  /// The rows on screen. When a table has more metrics than room, its last line says how many.
  private var listed: Int { content.series.count > content.rows ? content.rows - 1 : content.series.count }

  private func target(_ at: NSPoint) -> Pick? {
    guard content.shown, inner.contains(at) else { return nil }
    if content.kind == .line {
      guard let line = content.series.indices.min(by: { abs(plot($0).midY - at.y) < abs(plot($1).midY - at.y) }) else { return nil }
      let points = content.series[line].points, area = plot(line)
      guard let first = points.first?.at, let last = points.last?.at else { return nil }
      let share = min(1, max(0, (at.x - area.minX) / area.width))
      return nearest(points, to: first.addingTimeInterval(last.timeIntervalSince(first) * share)).map { .point(line: line, at: $0.at) }
    }
    guard content.kind != .progress else { return nil }
    return (0..<max(0, listed)).first { rowFrame($0).contains(at) }.map(Pick.row)
  }

  // MARK: Drawing

  private enum Side { case left, right }

  @discardableResult
  private func write(_ text: String, in area: NSRect, side: Side = .left, size: CGFloat = 12, color: NSColor = WorkspaceType.muted, weight: NSFont.Weight = .regular) -> CGFloat {
    let style = NSMutableParagraphStyle()
    style.lineBreakMode = .byTruncatingTail
    let font = NSFont.monospacedDigitSystemFont(ofSize: size, weight: weight)
    let words = NSAttributedString(string: text, attributes: [.font: font, .foregroundColor: color, .paragraphStyle: style])
    let width = min(ceil(words.size().width) + 1, max(0, area.width)), height = ceil(words.size().height)
    words.draw(with: NSRect(x: side == .left ? area.minX : area.maxX - width, y: (area.midY - height / 2).rounded(), width: width, height: height),
               options: [.usesLineFragmentOrigin, .truncatesLastVisibleLine])
    return width
  }

  override func draw(_ dirtyRect: NSRect) {
    let outline = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 8, yRadius: 8)
    Ink.line(outline, window?.firstResponder === self ? WorkspaceType.focusEdge : NSColor.separatorColor)
    drawHead()
    guard content.shown else { return }
    if content.series.allSatisfy({ $0.last == nil }) && content.kind != .metric && content.kind != .bars {
      write("No values yet", in: inner)
    } else {
      switch content.kind {
      case .line: content.series.indices.forEach(drawLine)
      case .progress: drawProgress()
      case .metric, .bars, .table: drawRows()
      }
    }
    drawFoot()
  }

  private func drawHead() {
    let bar = NSRect(x: Self.edge, y: 0, width: bounds.width - 2 * Self.edge, height: Self.head)
    symbol(content.shown ? "chevron.down" : "chevron.right", at: NSPoint(x: bar.minX + 5, y: bar.midY), WorkspaceType.muted)
    symbol("ellipsis", at: NSPoint(x: moreFrame.midX, y: moreFrame.midY), WorkspaceType.muted)
    var right = NSRect(x: bar.minX + 18, y: 0, width: moreFrame.minX - bar.minX - 24, height: bar.height)
    if let amount = content.face.amount {
      right.size.width -= write(amount.text(now: .now), in: right, side: .right, size: 13, color: WorkspaceType.body, weight: .medium) + 10
    }
    let state = content.face.state
    right.size.width -= write(state.word, in: right, side: .right, color: state.tone.color) + 6
    let mark: String? = switch state { case .failed: "exclamationmark.circle"; case .stale: "clock.badge.exclamationmark"; default: nil }
    if let mark { symbol(mark, at: NSPoint(x: right.maxX - 5, y: bar.midY), state.tone.color); right.size.width -= 16 }
    write(content.title, in: right, size: 13, color: WorkspaceType.body)
  }

  private func symbol(_ name: String, at middle: NSPoint, _ color: NSColor) {
    let look = NSImage.SymbolConfiguration(pointSize: 11, weight: .regular).applying(.init(paletteColors: [color]))
    guard let image = NSImage(systemSymbolName: name, accessibilityDescription: nil)?.withSymbolConfiguration(look) else { return }
    image.draw(in: NSRect(x: middle.x - image.size.width / 2, y: middle.y - image.size.height / 2, width: image.size.width, height: image.size.height),
               from: .zero, operation: .sourceOver, fraction: 1, respectFlipped: true, hints: nil)
  }

  private func drawFoot() {
    let area = NSRect(x: Self.edge, y: bounds.height - Self.foot, width: bounds.width - 2 * Self.edge, height: Self.foot - 4)
    // An exact value is long and has a time of its own, so it takes the whole line.
    if let said = readout(hover ?? pick) { write(said, in: area, size: 11, color: WorkspaceType.body); return }
    var left = area
    if let updated = content.updated {
      left.size.width -= write(moment(updated), in: area, side: .right, size: 11) + 12
    }
    if let footnote { write(footnote, in: left, size: 11) }
  }

  /// What the view says below its data while nothing is chosen.
  var footnote: String? {
    switch content.kind {
    case .line: content.series.count == 1 ? content.range(content.series[0], counted: bounds.width > 420) : "Each line has its own scale"
    case .table: content.series.count > content.rows ? "\(content.series.count - listed) more" : nil
    case .progress, .metric, .bars: nil
    }
  }

  private func drawLine(_ index: Int) {
    let one = content.series[index], area = plot(index)
    if content.rows > 1 {
      let band = NSRect(x: inner.minX, y: area.minY, width: inner.width, height: area.height)
      write(one.name, in: NSRect(x: band.minX, y: band.minY, width: names, height: band.height))
      write(InlineView.text(one.last, one.unit), in: NSRect(x: band.maxX - 92, y: band.minY, width: 92, height: band.height), side: .right, color: WorkspaceType.body)
    }
    guard let first = one.points.first?.at, let last = one.points.last?.at, let low = one.min, let high = one.max else { return }
    let span = last.timeIntervalSince(first)
    func x(_ at: Date) -> CGFloat { span > 0 ? area.minX + area.width * at.timeIntervalSince(first) / span : area.midX }
    func y(_ value: Double) -> CGFloat { high > low ? area.maxY - area.height * (value - low) / (high - low) : area.midY }
    let floor = NSBezierPath()
    floor.move(to: NSPoint(x: area.minX, y: area.maxY + 4.5)); floor.line(to: NSPoint(x: area.maxX, y: area.maxY + 4.5))
    Ink.line(floor, .separatorColor)
    let tone = StateTone.accent.color
    // A reading without a value ends the line: what is missing is a gap.
    for run in one.points.split(whereSeparator: { $0.last == nil }) {
      let path = NSBezierPath(), reach = NSBezierPath()
      // Every reading between two points lies in this band, also the lowest and the highest one.
      for (at, point) in run.enumerated() {
        let place = NSPoint(x: x(point.at), y: y(point.max ?? point.last!))
        if at == 0 { reach.move(to: place) } else { reach.line(to: place) }
      }
      for point in run.reversed() { reach.line(to: NSPoint(x: x(point.at), y: y(point.min ?? point.last!))) }
      reach.close()
      Ink.fill(reach, tone.withAlphaComponent(0.14))
      path.lineJoinStyle = .round
      path.lineCapStyle = .round
      for (at, point) in run.enumerated() {
        let place = NSPoint(x: x(point.at), y: y(point.last!))
        if at == 0 { path.move(to: place) } else { path.line(to: place) }
      }
      Ink.line(path, tone, 2)
      if run.count == 1, let only = run.first { dot(NSPoint(x: x(only.at), y: y(only.last!)), tone, 2.5) }
    }
    if case .point(index, let at)? = hover ?? pick, let point = nearest(one.points, to: at) {
      let mark = NSBezierPath()
      mark.move(to: NSPoint(x: x(point.at), y: area.minY - 4)); mark.line(to: NSPoint(x: x(point.at), y: area.maxY + 4))
      Ink.line(mark, WorkspaceType.edge)
      if let value = point.last { dot(NSPoint(x: x(point.at), y: y(value)), tone, 4) }
    } else if let end = one.points.last, let value = end.last {
      dot(NSPoint(x: x(end.at), y: y(value)), tone, 4)
    }
  }

  private func dot(_ middle: NSPoint, _ color: NSColor, _ radius: CGFloat) {
    func circle(_ radius: CGFloat) -> NSBezierPath { NSBezierPath(ovalIn: NSRect(x: middle.x - radius, y: middle.y - radius, width: 2 * radius, height: 2 * radius)) }
    Ink.fill(circle(radius + 1.5), .textBackgroundColor)
    Ink.fill(circle(radius), color)
  }

  private func drawBar(_ share: Double, in track: NSRect, ground: Bool) {
    let round = track.height / 2
    if ground { Ink.fill(NSBezierPath(roundedRect: track, xRadius: round, yRadius: round), NSColor.labelColor.withAlphaComponent(0.09)) }
    guard share > 0 else { return }
    let filled = NSRect(x: track.minX, y: track.minY, width: max(track.height, track.width * min(1, share)), height: track.height)
    Ink.fill(NSBezierPath(roundedRect: filled, xRadius: round, yRadius: round), StateTone.accent.color)
  }

  private func drawProgress() {
    let done = content.series.first, total = content.series.dropFirst().first
    let unit = total.map { $0.unit.isEmpty ? done?.unit ?? "" : $0.unit } ?? ""
    let used = write(InlineView.text(done?.last) + " of " + InlineView.text(total?.last, unit), in: inner, side: .right, color: WorkspaceType.body)
    drawBar(content.share ?? 0, in: NSRect(x: inner.minX, y: inner.midY - 3, width: max(20, inner.width - used - 14), height: 6), ground: true)
  }

  private func drawRows() {
    let table = content.kind == .table, wide = inner.width > 420
    // The columns of a table from the right: the last value, and where there is room its range.
    let column = wide ? min(120, inner.width * 0.24) : inner.width * 0.6
    func cells(_ values: [String], _ area: NSRect, _ color: NSColor) {
      for (at, value) in values.reversed().enumerated() {
        write(value, in: NSRect(x: area.maxX - CGFloat(at + 1) * column + 8, y: area.minY, width: column - 8, height: area.height), side: .right, color: color)
      }
    }
    if table {
      let top = NSRect(x: inner.minX, y: inner.minY, width: inner.width, height: Self.row)
      write("Metric", in: top)
      cells(wide ? ["Last", "Min", "Max"] : ["Last"], top, WorkspaceType.muted)
    }
    let most = content.series.compactMap(\.last).max() ?? 0
    let values = content.series.map { InlineView.text($0.last, $0.unit) }
    for (index, one) in content.series.prefix(listed).enumerated() {
      let area = rowFrame(index)
      if (hover ?? pick) == .row(index) {
        Ink.fill(NSBezierPath(roundedRect: area.insetBy(dx: -6, dy: 0), xRadius: 5, yRadius: 5), NSColor.labelColor.withAlphaComponent(0.05))
      }
      let taken = table ? CGFloat(wide ? 3 : 1) * column : content.kind == .bars ? inner.width - names : 130
      write(one.name, in: NSRect(x: area.minX, y: area.minY, width: max(20, area.width - taken - 8), height: area.height), color: WorkspaceType.sidebar)
      if table {
        cells([values[index]] + (wide ? [InlineView.text(one.min), InlineView.text(one.max)] : []), area, WorkspaceType.body)
        continue
      }
      write(values[index], in: NSRect(x: area.maxX - 122, y: area.minY, width: 122, height: area.height), side: .right, color: WorkspaceType.body)
      guard content.kind == .bars else { continue }
      // From zero, so the lengths compare. A value below zero has its number and no bar.
      let track = NSRect(x: area.minX + names + 8, y: area.midY - 4, width: max(8, area.width - names - 8 - 130), height: 8)
      if let last = one.last, last > 0, most > 0 { drawBar(last / most, in: track, ground: false) }
    }
  }

  override func becomeFirstResponder() -> Bool { needsDisplay = true; return super.becomeFirstResponder() }
  override func resignFirstResponder() -> Bool { needsDisplay = true; return super.resignFirstResponder() }
}
