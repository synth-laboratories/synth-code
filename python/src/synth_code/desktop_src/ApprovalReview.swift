import AppKit

/// One line of a request as the owner reads it. A line that fits no form stays as it came: none is left out.
struct ReviewLine: Equatable {
  enum Kind: Equatable { case added, removed, same, skipped(Int), note, plain, found }
  let kind: Kind
  /// Its number in the new file, or in the old one when it is removed.
  var number: Int?
  let text: String

  /// What the lines of a request are; the bridge names it.
  enum Form: String { case change, newFile = "new_file", text }

  /// The rows of LINES, and how many rows there are after each line: a header has none.
  static func read(_ lines: [String], as form: Form) -> (rows: [ReviewLine], after: [Int]) {
    switch form {
    case .text: (lines.map { ReviewLine(kind: .plain, text: $0) }, lines.indices.map { $0 + 1 })
    case .newFile: (lines.enumerated().map { ReviewLine(kind: .plain, number: $0.offset + 1, text: $0.element) },
                    lines.indices.map { $0 + 1 })
    case .change: change(lines)
    }
  }

  private static let hunk = try! NSRegularExpression(pattern: #"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"#)

  /// A unified diff. The counts of a hunk say what its lines are, so a removed `-- x` is no file header.
  private static func change(_ lines: [String]) -> (rows: [ReviewLine], after: [Int]) {
    guard lines.count > 2, lines[0].hasPrefix("--- "), lines[1].hasPrefix("+++ ") else { return read(lines, as: .text) }
    var rows = [ReviewLine]()
    var after = [0, 0]
    var (old, new, oldLeft, newLeft, reached) = (0, 0, 0, 0, 0)
    for line in lines.dropFirst(2) {
      let mark = line.first
      if mark == "\\" {
        rows.append(ReviewLine(kind: .note, text: "No line break at the end"))
      } else if oldLeft > 0, mark == "-" {
        rows.append(ReviewLine(kind: .removed, number: old, text: String(line.dropFirst())))
        (old, oldLeft) = (old + 1, oldLeft - 1)
      } else if newLeft > 0, mark == "+" {
        rows.append(ReviewLine(kind: .added, number: new, text: String(line.dropFirst())))
        (new, newLeft, reached) = (new + 1, newLeft - 1, new)
      } else if oldLeft > 0, newLeft > 0 {
        rows.append(ReviewLine(kind: .same, number: new, text: String(line.dropFirst())))
        (old, new, oldLeft, newLeft, reached) = (old + 1, new + 1, oldLeft - 1, newLeft - 1, new)
      } else if let start = Self.start(line) {
        (old, oldLeft, new, newLeft) = start
        // Without new lines a hunk names the line before it.
        let skipped = new - reached - (newLeft == 0 ? 0 : 1)
        if skipped > 0 { rows.append(ReviewLine(kind: .skipped(skipped), text: "")) }
      } else {
        rows.append(ReviewLine(kind: .plain, text: line))
      }
      after.append(rows.count)
    }
    return (rows, after)
  }

  private static func start(_ line: String) -> (Int, Int, Int, Int)? {
    guard let found = hunk.firstMatch(in: line, range: NSRange(line.startIndex..., in: line)) else { return nil }
    func number(_ group: Int) -> Int? { Range(found.range(at: group), in: line).flatMap { Int(line[$0]) } }
    guard let old = number(1), let new = number(3) else { return nil }
    return (old, number(2) ?? 1, new, number(4) ?? 1)
  }
}

/// The request under review, as the bridge sends it.
@MainActor
struct ApprovalRequest {
  /// Why a request that was read to its end can still not be approved here.
  enum Block: Equatable {
    case cut(Int), unreadable, settled
    var words: String {
      switch self {
      case .cut(let lines): "Cut after \(lines.formatted()) lines"
      case .unreadable: "Not readable"
      case .settled: "No longer waiting"
      }
    }
  }

  let title, access: String
  let path: String?
  let spendCap: String?
  let others: Int
  let controlCharacters: Bool
  let form: ReviewLine.Form
  let rows: [ReviewLine]
  /// The number of every page and how many of `rows` have been read when the page has.
  let pages: [(page: Int, end: Int)]
  let block: Block?
  let details: [String]
  /// Whether Later answers this request, as it does the open offer of a pack. On any other it only closes the sheet.
  let takesLater: Bool

  init?(_ card: Object) {
    guard let effect = card["effect"] as? String, let digest = card["digest"] as? String,
          let parts = card["diff_pages"] as? [Object], !parts.isEmpty else { return nil }
    let lines = parts.map { strs($0, "lines") }
    form = ReviewLine.Form(rawValue: str(card, "form")) ?? .text
    let read = ReviewLine.read(lines.flatMap { $0 }, as: form)
    rows = read.rows
    let target = str(card, "target_path")
    let headline = Desktop.approvalHeadline(card)
    let named = form != .text && !target.isEmpty
    title = named ? [str(card, "action_label"), (target as NSString).lastPathComponent].filter { !$0.isEmpty }.joined(separator: " ")
      : headline.title.isEmpty ? "Request" : headline.title
    path = named && target.contains("/") ? target : nil
    access = headline.access
    spendCap = card["spend_cap"] as? String
    others = card["others"] as? Int ?? 0
    controlCharacters = flag(card, "control_characters")
    var (count, ends) = (0, [(page: Int, end: Int)]())
    for (part, own) in zip(parts, lines) {
      guard let page = part["page"] as? Int else { return nil }
      count += own.count
      ends.append((page, count == 0 ? 0 : read.after[count - 1]))
    }
    pages = ends
    let cut = parts.contains { flag($0, "truncated") } || parts.count != card["total_pages"] as? Int
    block = card["fault"] is String ? .unreadable : cut ? .cut(count) : str(card, "phase", "proposed") == "proposed" ? nil : .settled
    takesLater = strs(card, "allowed_choices").contains(ApprovalReviewSheet.Choice.later.rawValue)
    details = [str(card, "action_summary"), "Request " + effect, "Run " + str(card, "run_id"), "SHA-256 " + digest]
  }

  /// `Write · 51 added · 51 removed`: what it reaches and how much of it there is.
  var facts: String {
    func count(_ kind: ReviewLine.Kind, _ word: String) -> String? {
      let found = rows.lazy.filter { $0.kind == kind }.count
      return found == 0 ? nil : "\(found.formatted()) \(word)"
    }
    let size: [String?] = switch form {
    case .change: [count(.added, "added"), count(.removed, "removed")]
    case .newFile: ["New file", rows.count == 1 ? "1 line" : "\(rows.count.formatted()) lines"]
    case .text: []
    }
    let queue = others == 0 ? nil : others == 1 ? "1 more waiting" : "\(others) more waiting"
    return ([access] + size + [spendCap, queue]).compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
  }
}

/// The lines, with their numbers in the margin and a ground under what changes.
@MainActor
final class ReviewText: NSTextView {
  private static let code = NSFont.monospacedSystemFont(ofSize: 12, weight: .regular)
  private static let margin = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .regular)
  private(set) var rows: [ReviewLine] = []
  private var starts: [Int] = []
  private var gutter: CGFloat = 0

  static func make(_ rows: [ReviewLine]) -> ReviewText {
    // The margin is drawn beside each line, which needs the line fragments of TextKit 1.
    let (storage, manager) = (NSTextStorage(), NSLayoutManager())
    let container = NSTextContainer(size: NSSize(width: 100, height: CGFloat.greatestFiniteMagnitude))
    container.widthTracksTextView = true
    container.lineFragmentPadding = 0
    manager.addTextContainer(container)
    storage.addLayoutManager(manager)
    let view = ReviewText(frame: NSRect(x: 0, y: 0, width: 100, height: 100), textContainer: container)
    view.isEditable = false
    view.isVerticallyResizable = true
    view.autoresizingMask = [.width]
    view.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
    view.textContainerInset = NSSize(width: 8, height: 8)
    view.drawsBackground = false
    view.setAccessibilityLabel("Changes")
    view.fill(rows)
    return view
  }

  private func fill(_ rows: [ReviewLine]) {
    self.rows = rows
    let digits = rows.compactMap(\.number).max().map { String($0).count } ?? 0
    let letter = ("0" as NSString).size(withAttributes: [.font: Self.margin]).width
    gutter = digits == 0 ? 0 : ceil(CGFloat(digits) * letter) + 12
    let style = NSMutableParagraphStyle()
    style.lineBreakMode = .byWordWrapping
    style.firstLineHeadIndent = gutter
    // A wrapped line goes on under its own text, not under its sign.
    let signs = rows.contains { $0.kind == .added || $0.kind == .removed }
    style.headIndent = gutter + (signs ? ceil(("+ " as NSString).size(withAttributes: [.font: Self.code]).width) : 0)
    style.minimumLineHeight = 17
    let text = NSMutableAttributedString()
    for (index, row) in rows.enumerated() {
      starts.append(text.length)
      let (words, ink): (String, NSColor) = switch row.kind {
      case .added: ("+ " + row.text, WorkspaceType.body)
      case .removed: ("- " + row.text, WorkspaceType.body)
      case .same: ("  " + row.text, WorkspaceType.body)
      case .plain, .found: (row.text, WorkspaceType.body)
      case .note: ("  " + row.text, WorkspaceType.muted)
      case .skipped(let count): (count == 1 ? "1 line unchanged" : "\(count.formatted()) lines unchanged", WorkspaceType.muted)
      }
      let apart = style.mutableCopy() as! NSMutableParagraphStyle
      var font = Self.code
      if case .skipped = row.kind {
        apart.paragraphSpacingBefore = index == 0 ? 0 : 8
        apart.paragraphSpacing = 8
        font = .systemFont(ofSize: 11)
      }
      text.append(NSAttributedString(string: words + (index == rows.count - 1 ? "" : "\n"),
                                     attributes: [.font: font, .foregroundColor: ink, .paragraphStyle: apart]))
    }
    textStorage?.setAttributedString(text)
  }

  /// Where row INDEX stands, all of its wrapped lines.
  func frame(ofRow index: Int) -> NSRect {
    guard let layoutManager, let textContainer, rows.indices.contains(index) else { return .zero }
    let end = index + 1 < starts.count ? starts[index + 1] : textStorage?.length ?? 0
    let characters = NSRange(location: starts[index], length: end - starts[index])
    guard characters.length > 0 else {
      return layoutManager.extraLineFragmentRect.offsetBy(dx: 0, dy: textContainerOrigin.y)
    }
    let glyphs = layoutManager.glyphRange(forCharacterRange: characters, actualCharacterRange: nil)
    return layoutManager.boundingRect(forGlyphRange: glyphs, in: textContainer).offsetBy(dx: 0, dy: textContainerOrigin.y)
  }

  override func drawBackground(in rect: NSRect) {
    super.drawBackground(in: rect)
    guard !rows.isEmpty else { return }
    let night = effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
    var index = firstRow(at: rect.minY)
    while index < rows.count {
      let place = frame(ofRow: index)
      if place.minY > rect.maxY { break }
      let tone: StateTone? = switch rows[index].kind {
      case .added: .ok
      case .removed: .err
      case .found: .accent
      case .same, .skipped, .note, .plain: nil
      }
      if let tone {
        tone.color.withAlphaComponent(night ? 0.16 : 0.10).setFill()
        NSRect(x: 0, y: place.minY, width: bounds.width, height: place.height).fill()
      }
      if let number = rows[index].number {
        let text = NSAttributedString(string: String(number), attributes: [.font: Self.margin, .foregroundColor: WorkspaceType.muted])
        text.draw(at: NSPoint(x: textContainerInset.width + gutter - 12 - ceil(text.size().width), y: place.minY + 2))
      }
      index += 1
    }
  }

  private func firstRow(at y: CGFloat) -> Int {
    var (low, high) = (0, rows.count - 1)
    while low < high {
      let middle = (low + high) / 2
      if frame(ofRow: middle).maxY < y { low = middle + 1 } else { high = middle }
    }
    return low
  }

  /// Breaks the lines for WIDTH now, so that the place of every row is known.
  func fit(_ width: CGFloat) {
    guard let layoutManager, let textContainer else { return }
    if frame.width != width { setFrameSize(NSSize(width: width, height: frame.height)) }
    layoutManager.ensureLayout(for: textContainer)
    sizeToFit()
    // It grew before it had a scroll view, and then it stands below the origin.
    if frame.origin != .zero { setFrameOrigin(.zero) }
  }

  /// How many rows stand whole above Y.
  func rows(above y: CGFloat) -> Int {
    guard let last = rows.indices.last else { return 0 }
    if frame(ofRow: last).maxY <= y + 1 { return rows.count }
    return firstRow(at: y)
  }
}

/// Escape and ⌘. close the sheet and answer nothing, whatever its buttons do.
@MainActor
private final class ReviewPanel: NSPanel {
  var leave: () -> Void = {}
  override func sendEvent(_ event: NSEvent) {
    guard event.type == .keyDown else { return super.sendEvent(event) }
    switch (event.charactersIgnoringModifiers, event.modifierFlags.intersection([.command, .option, .control])) {
    case ("\u{1b}", []), (".", .command): leave()
    default: super.sendEvent(event)
    }
  }
}

/// The whole request and the decision on it. The person at this Mac may approve the exact bytes with this digest,
/// after every page of them has been on screen; the runtime checks the digest and the pages again.
@MainActor
final class ApprovalReviewSheet: NSObject {
  enum Choice: String { case deny, approve, later }
  static let size = NSSize(width: 720, height: 560)
  static let least = NSSize(width: 420, height: 340)
  static let moment: TimeInterval = 0.35

  let panel: NSPanel
  let request: ApprovalRequest
  private let text: ReviewText
  let viewport = NSScrollView()
  private let standing = label("", secondary: true)
  private(set) lazy var later = Button("Later") { [weak self] in self?.finish(.later) }
  private(set) lazy var deny = Button("Deny") { [weak self] in self?.finish(.deny) }
  private(set) lazy var approve = Button("Approve") { [weak self] in self?.finish(.approve) }
  private var ready = false
  private(set) var choice: Choice?
  private(set) var closings = 0
  /// How many rows, from the first on, have been on screen.
  private(set) var read = 0

  init(_ request: ApprovalRequest) {
    self.request = request
    text = ReviewText.make(request.rows)
    let panel = ReviewPanel(contentRect: NSRect(origin: .zero, size: Self.size), styleMask: [.titled, .resizable], backing: .buffered, defer: true)
    self.panel = panel
    super.init()
    panel.leave = { [weak self] in self?.finish(nil) }
    panel.title = "Review"
    panel.isReleasedWhenClosed = false
    panel.autorecalculatesKeyViewLoop = true
    panel.contentMinSize = Self.least
    panel.initialFirstResponder = text
    build()
  }

  /// The pages whose last line has been on screen.
  var pagesRead: [Int] { request.pages.filter { $0.end <= read }.map(\.page) }
  var canApprove: Bool { request.block == nil && read == request.rows.count }

  private func build() {
    guard let content = panel.contentView else { return }
    let title = NSTextField(wrappingLabelWithString: request.title)
    title.font = .systemFont(ofSize: 14, weight: .semibold)
    title.textColor = WorkspaceType.body
    title.maximumNumberOfLines = 3
    title.toolTip = request.title
    title.isSelectable = true
    var rows: [NSView] = [title]
    if let path = request.path {
      let place = NSTextField(wrappingLabelWithString: path)
      place.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
      place.textColor = WorkspaceType.muted
      place.lineBreakMode = .byCharWrapping
      place.isSelectable = true
      rows.append(place)
    }
    if !request.facts.isEmpty {
      let facts = NSTextField(wrappingLabelWithString: request.facts)
      facts.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
      facts.textColor = WorkspaceType.muted
      rows.append(facts)
    }
    if request.controlCharacters {
      let warning = NSTextField(wrappingLabelWithString: "Control characters, shown as symbols")
      warning.font = .systemFont(ofSize: 12)
      warning.textColor = StateTone.warn.color
      rows.append(warning)
    }
    viewport.documentView = text
    viewport.hasVerticalScroller = true
    viewport.autohidesScrollers = true
    viewport.drawsBackground = true
    viewport.backgroundColor = .textBackgroundColor
    viewport.borderType = .lineBorder
    viewport.setContentHuggingPriority(.init(1), for: .vertical)
    viewport.setContentCompressionResistancePriority(.init(1), for: .vertical)
    viewport.heightAnchor.constraint(greaterThanOrEqualToConstant: 96).isActive = true
    viewport.contentView.postsBoundsChangedNotifications = true
    viewport.contentView.postsFrameChangedNotifications = true
    for name in [NSView.boundsDidChangeNotification, NSView.frameDidChangeNotification] {
      NotificationCenter.default.addObserver(self, selector: #selector(moved), name: name, object: viewport.contentView)
    }
    rows.append(viewport)
    rows.append(DetailsDisclosure(request.details))
    approve.isMain = true
    standing.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    let actions = stack([standing, NSView(), later, deny, approve], spacing: 8)
    for button in [later, deny, approve] { button.setContentCompressionResistancePriority(.required, for: .horizontal) }
    rows.append(actions)
    let column = stack(rows, vertical: true, spacing: 4)
    column.distribution = .fill
    column.translatesAutoresizingMaskIntoConstraints = false
    column.setCustomSpacing(12, after: rows[rows.firstIndex(of: viewport)! - 1])
    column.setCustomSpacing(8, after: viewport)
    column.setCustomSpacing(12, after: rows[rows.count - 2])
    content.addSubview(column)
    rows.forEach { $0.widthAnchor.constraint(equalTo: column.widthAnchor).isActive = true }
    NSLayoutConstraint.activate([
      column.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 20),
      column.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -20),
      column.topAnchor.constraint(equalTo: content.topAnchor, constant: 20),
      column.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -20),
    ])
    face()
  }

  /// Lays the sheet out for its size, as opening it does.
  func settle() {
    panel.contentView?.layoutSubtreeIfNeeded()
    moved()
  }

  /// No key or click counts until the request has been on screen for a moment.
  func open() {
    ready = true
    face()
  }

  @objc private func moved() {
    // Before the first layout the text has no width and no line of it was seen.
    guard viewport.contentView.bounds.height > 20, viewport.contentView.bounds.width > 100 else { return }
    text.fit(viewport.contentView.bounds.width)
    let shown = text.visibleRect
    guard shown.height > 20 else { return }
    let seen = text.rows(above: shown.maxY)
    // A jump over lines that were never on screen does not count as reading them.
    if seen > read, text.rows(above: shown.minY) <= read { read = seen }
    face()
  }

  private func face() {
    deny.isEnabled = ready
    later.isEnabled = ready || !request.takesLater
    approve.isEnabled = ready && canApprove
    let left = request.rows.count - read
    standing.stringValue = request.block?.words ?? (left == 0 ? "" : left == 1 ? "1 line left" : "\(left.formatted()) lines left")
    standing.textColor = request.block == nil ? WorkspaceType.muted : StateTone.warn.color
    standing.toolTip = standing.stringValue
  }

  private func finish(_ choice: Choice?) {
    guard choice != .approve || canApprove else { return }
    self.choice = choice == .later && !request.takesLater ? nil : choice
    closings += 1
    NSApp.stopModal()
  }

  /// Opens the buttons after a moment. A timer, because the main queue stands still while a block of it runs the sheet.
  func openSoon() {
    let timer = Timer(timeInterval: Self.moment, repeats: false) { [weak self] _ in MainActor.assumeIsolated { self?.open() } }
    RunLoop.main.add(timer, forMode: .common)
    RunLoop.main.add(timer, forMode: .modalPanel)
  }

  /// The decision, or nil when it waits or its request was settled meanwhile.
  func run() -> Choice? {
    choice = nil
    settle()
    panel.center()
    openSoon()
    NSApp.runModal(for: panel)
    panel.orderOut(nil)
    return choice
  }
}
