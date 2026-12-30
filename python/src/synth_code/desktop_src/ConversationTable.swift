import AppKit

/// Horizontal-only nested scroll view that forwards vertical trackpad/wheel scrolling to the outer transcript.
final class HorizontalPassThroughScrollView: NSScrollView {
  override func scrollWheel(with event: NSEvent) {
    let dx = abs(event.scrollingDeltaX), dy = abs(event.scrollingDeltaY)
    if dy > dx || !hasHorizontalScroller {
      nextResponder?.scrollWheel(with: event)
    } else {
      super.scrollWheel(with: event)
    }
  }
}

/// How wide the columns of a table stand. Every number is in points and holds the cell's padding.
enum ColumnFit {
  /// The widest a column gets while the table scrolls: longer text wraps.
  static let most: CGFloat = 220

  /// NATURAL is the width a column has without a line break, LEAST the width of its longest word.
  static func widths(natural: [CGFloat], least: [CGFloat], room: CGFloat) -> [CGFloat] {
    let shares = even(natural.count, room: room)
    if zip(natural, shares).allSatisfy(<=) { return shares }
    let wanted = natural.reduce(0, +)
    if wanted <= room {
      let extra = (room - wanted) / CGFloat(natural.count)
      return natural.map { $0 + extra }
    }
    let needed = least.reduce(0, +)
    guard needed <= room else { return zip(natural, least).map { max($1, min($0, most)) } }
    // Every word stays whole, and the longer a column's text, the more of the rest it gets.
    let portion = (room - needed) / (wanted - needed)
    return zip(natural, least).map { $1 + ($0 - $1) * portion }
  }

  /// The first column names the row and is wider than the others.
  private static func even(_ count: Int, room: CGFloat) -> [CGFloat] {
    let first = floor(room * (count == 2 ? 0.48 : count == 3 ? 0.37 : 1 / CGFloat(count)))
    return [first] + Array(repeating: (room - first) / CGFloat(count - 1), count: count - 1)
  }
}

/// A table of a reply. It fits the pane as long as every word stays whole; a wider one scrolls in its own box,
/// and the side on which it goes on says so.
@MainActor
final class ConversationTable: NSView {
  private static let scrollerRoom: CGFloat = 15
  private let table = TableGrid()
  private var scroller: NSScrollView?
  private var more: Button?
  private(set) var columns: [CGFloat] = []
  var goesOn: Bool { more?.isHidden == false }

  override var isFlipped: Bool { true }

  init(_ rows: [[NSAttributedString]], padding: CGFloat, width: CGFloat) {
    super.init(frame: .zero)
    let count = rows[0].count
    let cells = (0..<count).map { column in rows.map { $0[column] } }
    columns = ColumnFit.widths(
      natural: cells.map { ($0.map(Self.natural).max() ?? 0) + 2 * padding },
      least: cells.map { min(($0.map(Self.longestWord).max() ?? 0) + 2 * padding, ColumnFit.most) }, room: width)
    let total = columns.reduce(0, +)
    let height = table.fill(rows, columns: columns, padding: padding)
    table.frame = NSRect(x: 0, y: 0, width: max(width, total), height: height + 1)
    if total > width + 0.5 { scroll(width: width, total: total, height: height) } else { addSubview(table) }
    setFrameSize(NSSize(width: width, height: height + (scroller == nil ? 1 : Self.scrollerRoom)))
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  /// Figures stand at the right, so that their digits line up; words read from the left.
  static func isFigure(_ cell: String) -> Bool {
    let text = cell.trimmingCharacters(in: CharacterSet(charactersIn: " *`~≈<>≤≥+-−–—±$€£"))
    return text.first?.isNumber ?? true
  }

  /// What a text field needs around its text.
  private static let edge: CGFloat = 6
  private static func natural(_ text: NSAttributedString) -> CGFloat { ceil(text.size().width) + edge }

  private static func longestWord(_ text: NSAttributedString) -> CGFloat {
    let source = text.string as NSString
    var widest: CGFloat = 0
    var start = 0
    while start < source.length {
      let gap = source.rangeOfCharacter(from: .whitespacesAndNewlines, range: NSRange(location: start, length: source.length - start))
      let end = gap.location == NSNotFound ? source.length : gap.location
      if end > start { widest = max(widest, text.attributedSubstring(from: NSRange(location: start, length: end - start)).size().width) }
      start = gap.location == NSNotFound ? source.length : NSMaxRange(gap)
    }
    return ceil(widest) + edge
  }

  private func scroll(width: CGFloat, total: CGFloat, height: CGFloat) {
    let box = HorizontalPassThroughScrollView(frame: NSRect(x: 0, y: 0, width: width, height: height + Self.scrollerRoom))
    box.drawsBackground = false
    box.hasHorizontalScroller = true
    // An overlay scroller is gone until the box is scrolled, and then nothing says that there is more.
    box.scrollerStyle = .legacy
    box.autohidesScrollers = false
    box.horizontalScroller?.controlSize = .small
    box.documentView = table
    box.contentView.postsBoundsChangedNotifications = true
    NotificationCenter.default.addObserver(self, selector: #selector(moved), name: NSView.boundsDidChangeNotification, object: box.contentView)
    addSubview(box)
    let next = Button("More columns") { [weak self] in self?.advance() }
    next.symbol("chevron.right", help: "More columns", size: 11)
    next.wantsLayer = true
    next.layer?.cornerRadius = 6
    next.frame = NSRect(x: width - 24, y: 4, width: 24, height: 24)
    addSubview(next)
    (scroller, more) = (box, next)
    moved()
  }

  /// One pane further, less a column's edge, so that the eye keeps its place.
  private func advance() {
    guard let clip = scroller?.contentView else { return }
    let end = table.frame.width - clip.bounds.width
    clip.scroll(to: NSPoint(x: min(end, clip.bounds.minX + clip.bounds.width - 40), y: 0))
    scroller?.reflectScrolledClipView(clip)
    moved()
  }

  @objc private func moved() {
    guard let clip = scroller?.contentView else { return }
    more?.isHidden = clip.bounds.maxX >= table.frame.width - 1
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    paint()
  }
  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    paint()
  }

  private func paint() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      more?.layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor
    }
  }
}

/// The cells and the line under every row.
@MainActor
private final class TableGrid: NSView {
  private var lines: [CGFloat] = []
  override var isFlipped: Bool { true }

  /// Returns the height of the rows.
  func fill(_ rows: [[NSAttributedString]], columns: [CGFloat], padding: CGFloat) -> CGFloat {
    var bottom: CGFloat = 0
    for row in rows {
      var height: CGFloat = 0
      var left: CGFloat = 0
      for (text, width) in zip(row, columns) {
        let field = ReplyField(wrappingLabelWithString: "")
        field.isSelectable = true
        field.allowsEditingTextAttributes = true
        field.attributedStringValue = text
        let measure = NSRect(x: 0, y: 0, width: width - 2 * padding, height: 100_000)
        let tall = ceil(field.cell?.cellSize(forBounds: measure).height ?? 18) + 2
        field.frame = NSRect(x: left + padding, y: bottom + 7, width: measure.width, height: tall)
        addSubview(field)
        height = max(height, tall)
        left += width
      }
      bottom += height + 14
      lines.append(bottom)
    }
    return bottom
  }

  override func draw(_ dirtyRect: NSRect) {
    NSColor.separatorColor.setFill()
    for y in lines { NSRect(x: 0, y: y, width: bounds.width, height: 0.5).fill() }
  }
}
