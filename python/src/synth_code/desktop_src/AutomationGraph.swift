import AppKit

/// One step of a plan, or one state of a machine. AFTER are the places of the nodes that lead here.
struct AutomationNode: Decodable, Equatable, Sendable {
  enum State: String, Decodable, Sendable {
    case waiting, running, done, failed, blocked, cancelled, unknown, current, state
  }

  let name: String
  let state: State
  let word: String
  let after: [Int]

  /// The mark and the color that the lists give the same state.
  var shown: AgentState {
    switch state {
    case .running, .current: .working(word)
    case .waiting, .state: .idle(word)
    case .done: .done(word)
    case .failed, .unknown: .failed(word)
    case .blocked: .stopped(.blocked)
    case .cancelled: .off(word)
    }
  }
}

/// Where each node stands: behind every node that it needs, and under those that stand there already.
struct GraphPlaces: Equatable {
  static let rows = 3
  private(set) var column = [Int]()
  private(set) var row = [Int]()
  private(set) var columns = 0
  /// How many nodes of a column have no row of their own.
  private(set) var more = [Int: Int]()
  /// The nodes that lead to each node and that no other line reaches it from already.
  private(set) var lines = [[Int]]()

  init(_ nodes: [AutomationNode]) {
    // A machine can come back to a state. Walked from the first node on, a move to a state that the walk is still in
    // is such a way back, and it places nothing.
    var next = [[Int]](repeating: [], count: nodes.count), back = Set<[Int]>(), open = Set<Int>(), done = [Int]()
    for (index, node) in nodes.enumerated() {
      for source in node.after where nodes.indices.contains(source) { next[source].append(index) }
    }
    func walk(_ index: Int) {
      open.insert(index)
      for target in next[index] {
        if open.contains(target) { back.insert([index, target]) } else if !done.contains(target) { walk(target) }
      }
      open.remove(index)
      done.append(index)
    }
    for index in nodes.indices where !done.contains(index) { walk(index) }
    column = Array(repeating: 0, count: nodes.count)
    for source in done.reversed() {
      for target in next[source] where !back.contains([source, target]) { column[target] = max(column[target], column[source] + 1) }
    }
    // A plan names every need, also one that another need already waits for.
    var reach = [Int: Set<Int>]()
    lines = Array(repeating: [], count: nodes.count)
    for target in done.reversed() {
      let near = nodes[target].after.filter { nodes.indices.contains($0) && !back.contains([$0, target]) }
      lines[target] = near.filter { source in !near.contains { $0 != source && reach[$0, default: []].contains(source) } }
      reach[target] = near.reduce(into: Set(near)) { $0.formUnion(reach[$1, default: []]) }
    }
    var filled = [Int: Int]()
    for place in column {
      let next = filled[place, default: 0]
      filled[place] = next + 1
      row.append(next)
    }
    columns = (column.max() ?? -1) + 1
    for (place, count) in filled where count > Self.rows { more[place] = count - Self.rows + 1 }
  }

  var height: Int { min(Self.rows, (row.max() ?? -1) + 1) }

  /// Whether the node has its own mark, and not the count at the foot of its column.
  func stands(_ index: Int) -> Bool { row[index] < (more[column[index]] == nil ? Self.rows : Self.rows - 1) }
}

/// The steps from left to right with their states and the lines between them.
@MainActor
final class AutomationGraphView: NSView {
  static let rowHeight: CGFloat = 22
  /// Narrower columns show the marks without names.
  private static let named: CGFloat = 72, mark: CGFloat = 12, widest: CGFloat = 190
  private let nodes: [AutomationNode]
  private let places: GraphPlaces
  private let step: CGFloat
  /// The end of the words of each node, where its line begins.
  private var ends = [Int: CGFloat]()
  /// The whole graph in words.
  let said: String
  var showsNames: Bool { step >= Self.named }

  override var isFlipped: Bool { true }

  static func height(_ nodes: [AutomationNode]) -> CGFloat { CGFloat(GraphPlaces(nodes).height) * rowHeight }

  init(_ nodes: [AutomationNode], width: CGFloat) {
    self.nodes = nodes
    places = GraphPlaces(nodes)
    step = min(Self.widest, width / CGFloat(max(1, places.columns)))
    said = nodes.map { [$0.name, $0.word].filter { !$0.isEmpty }.joined(separator: " ") }.joined(separator: ", ")
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: CGFloat(places.height) * Self.rowHeight))
    for index in nodes.indices where places.stands(index) { stand(index) }
    if showsNames { for (column, count) in places.more { foot(column, count) } }
    setAccessibilityElement(true)
    setAccessibilityRole(.image)
    setAccessibilityLabel(said)
  }

  required init?(coder: NSCoder) { nil }

  private func left(_ index: Int) -> CGFloat { CGFloat(places.column[index]) * step }
  private func middle(_ index: Int) -> CGFloat {
    (CGFloat(min(places.row[index], GraphPlaces.rows - 1)) + 0.5) * Self.rowHeight
  }

  private func stand(_ index: Int) {
    let node = nodes[index], side = min(Self.mark, max(4, step - 3))
    let picture = NSImageView(frame: NSRect(x: left(index), y: middle(index) - side / 2, width: side, height: side))
    let symbol = node.state == .current ? "circle.inset.filled" : node.shown.symbol
    picture.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    picture.contentTintColor = node.shown.tone.color
    picture.imageScaling = .scaleProportionallyDown
    picture.toolTip = [node.name, node.word].filter { !$0.isEmpty }.joined(separator: " · ")
    addSubview(picture)
    ends[index] = picture.frame.maxX + 3
    guard showsNames else { return }
    let quiet = [.waiting, .state, .cancelled].contains(node.state)
    let words = text(node.name, quiet ? WorkspaceType.muted : WorkspaceType.body)
    // The last column has no line behind it, so its names take all the room.
    let room = places.column[index] == places.columns - 1 ? bounds.width - left(index) - 16 : step - 34
    words.frame = NSRect(x: left(index) + 15, y: middle(index) - 8, width: min(room, ceil(words.intrinsicContentSize.width) + 6), height: 16)
    ends[index] = words.frame.maxX + 3
  }

  private func foot(_ column: Int, _ count: Int) {
    let words = text("+\(count)", WorkspaceType.muted)
    words.frame = NSRect(x: CGFloat(column) * step + 15, y: (CGFloat(GraphPlaces.rows) - 0.5) * Self.rowHeight - 8, width: 40, height: 16)
  }

  private func text(_ value: String, _ color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: value)
    (field.font, field.textColor, field.lineBreakMode, field.toolTip) = (WorkspaceType.reading(12), color, .byTruncatingTail, value)
    addSubview(field)
    return field
  }

  override func draw(_ dirtyRect: NSRect) {
    let lines = NSBezierPath()
    lines.lineWidth = 1
    // A way back is not drawn: the detail lists every move.
    for index in nodes.indices where places.stands(index) {
      for source in places.lines[index] where places.stands(source) {
        guard let start = ends[source] else { continue }
        let (from, to) = (NSPoint(x: start, y: middle(source)), NSPoint(x: left(index) - 3, y: middle(index)))
        guard to.x > from.x else { continue }
        lines.move(to: from)
        if places.column[index] > places.column[source] + 1 {
          // It passes other columns, so it runs between the rows, where no name stands.
          let between = from.y > to.y ? from.y - Self.rowHeight / 2 : from.y + Self.rowHeight / 2 - 1
          let (down, up) = (NSPoint(x: from.x + 8, y: between), NSPoint(x: to.x - 8, y: between))
          lines.curve(to: down, controlPoint1: NSPoint(x: from.x + 4, y: from.y), controlPoint2: NSPoint(x: from.x + 4, y: between))
          lines.line(to: up)
          lines.curve(to: to, controlPoint1: NSPoint(x: to.x - 4, y: between), controlPoint2: NSPoint(x: to.x - 4, y: to.y))
          continue
        }
        if from.y == to.y { lines.line(to: to); continue }
        let bend = min(14, to.x - from.x)
        lines.line(to: NSPoint(x: to.x - bend, y: from.y))
        lines.curve(to: to, controlPoint1: NSPoint(x: to.x - bend / 2, y: from.y), controlPoint2: NSPoint(x: to.x - bend / 2, y: to.y))
      }
    }
    WorkspaceType.edge.setStroke()
    lines.stroke()
  }
}
