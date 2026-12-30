import AppKit

/// A tool call as the bridge sends it (`companion/desktop_tools.py`).
struct ToolCall: Equatable, Identifiable {
  enum State: String { case running, ended, failed }

  /// The event that opened the call. It stays while the thread grows and its first rows leave.
  let id: Int
  /// An owner can request the command only while inspecting this specific turn.
  let commandTurn: String?
  let state: State
  /// What the call printed; `nil` when it printed nothing.
  let printed: String?
  /// The lines of the file that the call changed, and how many more there are. Empty when the bridge does not know them.
  let changed: [ReviewLine]
  let moreChanged: Int
  /// The folder outside the project that the call was refused for.
  let folder: String?

  init?(_ row: [String: Any]) {
    guard let id = row["seq"] as? Int, let word = row["call"] as? String, let state = State(rawValue: word) else { return nil }
    (self.id, self.state, printed) = (id, state, row["output"] as? String)
    let preview = row["command_preview"] as? Bool == true && row["recipient"] as? String == "core"
    commandTurn = preview && state != .running ? row["turn"] as? String : nil
    changed = ReviewLine.read(row["changed"] as? [String] ?? [], as: .change).rows
    moreChanged = row["more_changed"] as? Int ?? 0
    folder = row["folder"] as? String
  }

  var hasMore: Bool { printed != nil || !changed.isEmpty || commandTurn != nil }
}

/// Which calls show what they printed or changed, and which of them all of it.
struct OpenCalls {
  /// The lines of a call that is open and not whole.
  static let shown = 8
  enum Command: Equatable {
    case loading(UUID), ready(String), unavailable
  }
  var commands = [ToolCall.ID: Command]()
  var fullCommands = Set<ToolCall.ID>()
  var open = Set<ToolCall.ID>(), whole = Set<ToolCall.ID>()
  mutating func removeAll() { self = OpenCalls() }
}

/// One line of a turn's work, in the bridge's words (`companion/desktop_steps.py`).
struct TurnStep: Equatable {
  enum Kind: String {
    case read, list, search, edit, command, web, delegate, other

    var symbol: String {
      switch self {
      case .read: "doc.text"
      case .list: "folder"
      case .search: "magnifyingglass"
      case .edit: "pencil"
      case .command: "terminal"
      case .web: "globe"
      case .delegate: "person.2"
      case .other: "wrench"
      }
    }
  }

  /// The steps of one group have one number.
  let group: Int
  let kind: Kind
  let words: String
  /// How it ended, when the words alone do not say it: `exit 101`, `+12`.
  let result: String
  let time: String
  let times: Int
  let privacyBlocked: Bool

  init?(_ value: Any?) {
    guard let row = value as? [String: Any], let group = row["group"] as? Int, let words = row["words"] as? String else { return nil }
    (self.group, self.words) = (group, words)
    kind = (row["kind"] as? String).flatMap(Kind.init) ?? .other
    result = row["result"] as? String ?? ""
    time = row["time"] as? String ?? ""
    times = row["times"] as? Int ?? 1
    privacyBlocked = row["privacy_blocked"] as? Bool == true
  }
}

/// The line that stands for a closed group. The first row of the group holds it.
struct TurnWork: Equatable {
  struct Speed: Equatable {
    let model: String, words: String, rate: String, note: String

    static func list(_ value: Any?) -> [Speed] {
      (value as? [[String: Any]] ?? []).compactMap { speed in
        guard let model = speed["model"] as? String, let words = speed["words"] as? String else { return nil }
        return Speed(model: model, words: words, rate: speed["rate"] as? String ?? "", note: speed["note"] as? String ?? "")
      }
    }
    /// The one speed of a turn, for a line that names no model. Two models have no speed in common.
    static func shared(_ speeds: [Speed]) -> Speed? { speeds.count == 1 && !speeds[0].rate.isEmpty ? speeds[0] : nil }
  }

  let words: String
  let time: String
  let problems: String
  let privacyBlocked: Bool
  let speed: [Speed]

  init?(_ value: Any?) {
    guard let row = value as? [String: Any], let words = row["words"] as? String else { return nil }
    self.words = words
    time = row["time"] as? String ?? ""
    problems = row["problems"] as? String ?? ""
    privacyBlocked = row["privacy_blocked"] as? Bool == true
    speed = Speed.list(row["speed"])
  }
}

/// A boundary between exchanges belongs outside the surrounding tool disclosures.
@MainActor
final class CheckpointLine: NSView {
  init(_ text: String, width: CGFloat) {
    let tag = TranscriptTag(text, tone: .muted)
    let size = min(width, tag.intrinsicContentSize.width)
    super.init(frame: NSRect(x: 0, y: 0, width: width, height: TranscriptTag.height + 6))
    setAccessibilityElement(true)
    setAccessibilityRole(.staticText)
    setAccessibilityLabel(text)
    tag.frame = NSRect(x: floor((width - size) / 2), y: 3, width: size, height: TranscriptTag.height)
    addSubview(tag)
    let side = tag.frame.minX - 10
    if side > 0 {
      for origin in [CGFloat.zero, bounds.width - side] {
        let line = NSBox()
        line.boxType = .separator
        line.frame = NSRect(x: origin, y: floor(bounds.midY), width: side, height: 1)
        line.setAccessibilityElement(false)
        addSubview(line)
      }
    }
  }

  required init?(coder: NSCoder) { nil }
}

/// A short measured result, or the state of the current task. The words carry
/// the meaning without color. The containing row supplies the accessible name.
@MainActor
final class TranscriptTag: NSView {
  private let word: NSTextField
  private let tone: StateTone
  static let height: CGFloat = 19

  init(_ text: String, tone: StateTone) {
    self.tone = tone
    word = NSTextField(labelWithString: text)
    super.init(frame: .zero)
    word.font = .monospacedDigitSystemFont(ofSize: 11, weight: .medium)
    word.textColor = tone.color
    word.alignment = .center
    word.lineBreakMode = .byTruncatingTail
    word.setAccessibilityElement(false)
    setAccessibilityElement(false)
    toolTip = text
    addSubview(word)
  }

  required init?(coder: NSCoder) { nil }

  override var intrinsicContentSize: NSSize {
    NSSize(width: ceil(word.intrinsicContentSize.width) + 12, height: Self.height)
  }

  override func layout() {
    super.layout()
    let h = ceil(word.intrinsicContentSize.height)
    word.frame = NSRect(x: 4, y: floor((bounds.height - h) / 2), width: max(0, bounds.width - 8), height: h)
  }

  override func draw(_ dirtyRect: NSRect) {
    let path = NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6)
    tone.color.withAlphaComponent(0.09).setFill()
    path.fill()
    if NSWorkspace.shared.accessibilityDisplayShouldIncreaseContrast {
      tone.color.setStroke()
      NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 6, yRadius: 6).stroke()
    }
  }
}

/// One line of work: a mark, words, and what is said beside them. All lines have the same columns.
@MainActor
final class WorkLine: NSButton {
  static let height: CGFloat = 26
  /// From the edge of the text column to the words, behind the mark.
  static let indent: CGFloat = 24
  /// The ground under the pointer is this much wider than the line at each side.
  static let overhang: CGFloat = 8
  private static let markSide: CGFloat = 16

  struct Part {
    let text: String, color: NSColor
    /// Left out of a line that has no room for all of it.
    var spare = false
    var tag: StateTone?
  }

  private let run: (() -> Void)?
  private let mark = NSImageView()
  let caption = NSTextField(labelWithString: "")
  /// How it ended, right behind the words. A narrow line cuts the words and never this.
  let note = NSTextField(labelWithString: "")
  private var notes = (all: NSAttributedString(), short: NSAttributedString())
  private let end = NSTextField(labelWithString: "")
  private(set) var statusTag: TranscriptTag?
  private var inside = false

  override var isFlipped: Bool { true }

  /// OPEN is nil for a line that holds nothing more.
  init(symbol: String, tone: NSColor = WorkspaceType.muted, words: Part, notes: [Part] = [], time: String = "", cut: NSLineBreakMode = .byTruncatingTail, open: Bool? = nil, press: (() -> Void)? = nil) {
    run = press
    super.init(frame: .zero)
    title = ""
    isBordered = false
    setButtonType(.momentaryChange)
    isEnabled = press != nil
    target = self
    action = #selector(pressed)
    mark.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 11, weight: .regular))
    mark.contentTintColor = tone
    caption.stringValue = words.text
    caption.font = WorkspaceType.reading(13)
    caption.textColor = words.color
    caption.lineBreakMode = cut
    let marked = notes.lastIndex { $0.tag != nil && !$0.text.isEmpty }
    var plain = notes
    if let marked, let tone = notes[marked].tag {
      let value = String(plain.remove(at: marked).text.drop { $0 == " " || $0 == "·" })
      statusTag = TranscriptTag(value, tone: tone)
      if let statusTag { addSubview(statusTag) }
    }
    self.notes = (Self.joined(plain), Self.joined(plain.filter { !$0.spare }))
    note.attributedStringValue = self.notes.all
    end.stringValue = time
    end.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
    end.textColor = WorkspaceType.muted
    for view in [mark, caption, note, end] {
      view.setAccessibilityElement(false)
      addSubview(view)
    }
    let said = [words.text + notes.map(\.text).joined(), time].filter { !$0.isEmpty }.joined(separator: " · ")
    setAccessibilityLabel(said)
    toolTip = said
    if let open { setAccessibilityExpanded(open) }
  }

  required init?(coder: NSCoder) { nil }

  private static func joined(_ parts: [Part]) -> NSAttributedString {
    let words = NSMutableAttributedString()
    for part in parts where !part.text.isEmpty {
      words.append(NSAttributedString(string: part.text, attributes: [.font: WorkspaceType.reading(13), .foregroundColor: part.color]))
    }
    // The inner edges of two labels are as wide as one space.
    return words.string.hasPrefix(" ") ? words.attributedSubstring(from: NSRange(location: 1, length: words.length - 1)) : words
  }

  override func layout() {
    super.layout()
    let start = Self.overhang
    mark.frame = NSRect(x: start, y: (bounds.height - Self.markSide) / 2, width: Self.markSide, height: Self.markSide)
    let baseline = ((bounds.height + WorkspaceType.reading(13).capHeight) / 2).rounded()
    let left = start + Self.indent
    let column = max(0, bounds.width - left - start)
    let badge = min(statusTag?.intrinsicContentSize.width ?? 0, max(0, column - 36))
    let gap: CGFloat = badge > 0 ? 7 : 0
    let last = column > badge + gap + Self.whole(end) + 64 ? Self.whole(end) : 0
    end.isHidden = last == 0
    end.stand(on: baseline, x: bounds.width - start - last, width: last)
    let room = max(0, column - badge - gap - (last > 0 ? last + 12 : 0))
    if notes.all != notes.short {
      note.attributedStringValue = notes.all
      if Self.whole(caption) + Self.whole(note) > room { note.attributedStringValue = notes.short }
    }
    let noted = min(room, Self.whole(note))
    caption.stand(on: baseline, x: left, width: min(Self.whole(caption), room - noted))
    note.stand(on: baseline, x: caption.frame.maxX, width: noted)
    statusTag?.frame = NSRect(x: note.frame.maxX + gap, y: floor((bounds.height - TranscriptTag.height) / 2),
                        width: badge, height: TranscriptTag.height)
  }

  /// The width at which nothing of LABEL is cut: its words and the inner edges of its cell.
  private static func whole(_ label: NSTextField) -> CGFloat {
    label.stringValue.isEmpty ? 0 : ceil(label.intrinsicContentSize.width) + 4
  }

  /// The words in this row, for a check that nothing covers them.
  var wordFrames: [NSRect] { [mark.frame, caption.frame, note.frame, statusTag?.frame ?? .zero, end.frame].filter { $0.width > 0 } }

  override func hitTest(_ point: NSPoint) -> NSView? { super.hitTest(point) == nil ? nil : self }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.activeInKeyWindow, .mouseEnteredAndExited, .inVisibleRect], owner: self))
  }

  override func mouseEntered(with event: NSEvent) { inside = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { inside = false; needsDisplay = true }

  override func draw(_ dirtyRect: NSRect) {
    guard run != nil, inside || isHighlighted else { return }
    NSColor.labelColor.withAlphaComponent(isHighlighted ? 0.049 : 0.029).setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 7, yRadius: 7).fill()
  }

  @objc private func pressed() { run?() }
}

extension WorkLine {
  /// One step of an open group.
  convenience init(_ step: TurnStep, call: ToolCall?, open: Bool, press: (() -> Void)?) {
    let failed = call?.state == .failed
    let issue: StateTone = step.privacyBlocked ? .warn : .err
    let tone = failed ? issue.color : WorkspaceType.muted
    let resultTone: StateTone = failed ? issue : (step.kind == .edit && step.result.hasPrefix("+") ? .ok : .muted)
    let symbol = step.privacyBlocked ? "lock" : (failed ? AgentState.failed("").symbol : step.kind.symbol)
    self.init(symbol: symbol, tone: tone, words: Part(text: step.words, color: WorkspaceType.sidebar), notes: [
      Part(text: step.times > 1 ? "  ×\(step.times)" : "", color: WorkspaceType.muted, tag: .muted),
      Part(text: step.result.isEmpty ? "" : "  " + step.result, color: tone, tag: resultTone),
    ], time: step.time, cut: .byTruncatingMiddle, open: press == nil ? nil : open, press: press)
  }

  /// The line that stands for a group of steps.
  convenience init(_ work: TurnWork, open: Bool, press: @escaping () -> Void) {
    let speed = TurnWork.Speed.shared(work.speed)
    let issue: StateTone = work.privacyBlocked ? .warn : .err
    self.init(symbol: open ? "chevron.down" : "chevron.right", words: Part(text: work.words, color: WorkspaceType.muted), notes: [
      Part(text: work.time.isEmpty ? "" : " · " + work.time, color: WorkspaceType.muted, spare: true),
      Part(text: speed.map { " · " + $0.rate } ?? "", color: WorkspaceType.muted, spare: true),
      Part(text: work.problems.isEmpty ? "" : " · " + work.problems, color: issue.color, tag: issue),
    ], open: open, press: press)
    setAccessibilityIdentifier("transcript.work")
    if let note = speed?.note, !note.isEmpty { setAccessibilityHelp(note); toolTip = [toolTip, note].compactMap { $0 }.joined(separator: "\n") }
  }

  /// The model that drove the turn and how fast it wrote.
  convenience init(_ speed: TurnWork.Speed) {
    self.init(symbol: "speedometer", words: Part(
      text: WorkspaceType.modelName(speed.model) + " · " + speed.words, color: WorkspaceType.muted))
    guard !speed.note.isEmpty else { return }
    toolTip = speed.note
    setAccessibilityHelp(speed.note)
  }
}

/// The steps between two messages: one line, and below it while it is open its steps and the speed of the model.
@MainActor
final class WorkGroupView: NSView {
  override var isFlipped: Bool { true }
  private(set) var lines = [WorkLine]()
  private(set) var outputs = [ReplyField]()
  var expandCommand: ((ToolCall.ID) -> Void)?
  private(set) var changes = [ReviewText]()
  private var bottom: CGFloat = 0

  /// WIDTH is that of the text column. The view stands WorkLine.overhang to the left of it.
  init(_ work: TurnWork, steps: [(step: TurnStep, call: ToolCall?)], open: Bool, openCalls: OpenCalls, width: CGFloat,
       addFolder: ((String) -> Void)? = nil,
       toggle: @escaping () -> Void, toggleCall: @escaping (ToolCall.ID) -> Void, toggleWhole: @escaping (ToolCall.ID) -> Void) {
    super.init(frame: NSRect(x: 0, y: 0, width: width + 2 * WorkLine.overhang, height: 0))
    add(WorkLine(work, open: open, press: toggle))
    if open {
      for (step, call) in steps {
        let opened = call.map { openCalls.open.contains($0.id) } ?? false
        let press = call.flatMap { call in !call.hasMore ? nil : { toggleCall(call.id) } }
        // A group of one call says in its line what the call is, so only what it printed is new.
        let alone = steps.count == 1
        if !alone || call?.state == .failed { add(WorkLine(step, call: call, open: opened, press: press)) }
        guard let call, call.hasMore, opened || alone else { continue }
        let whole = openCalls.whole.contains(call.id)
        let turn = { toggleWhole(call.id) }
        if !call.changed.isEmpty { show(call, whole: whole, turn) }
        if call.state == .failed, let printed = call.printed { show(printed, end: true, whole: whole, turn) }
        if call.commandTurn != nil, let source = openCalls.commands[call.id] {
          command(source, id: call.id, expanded: openCalls.fullCommands.contains(call.id))
        }
        if call.state != .failed, let printed = call.printed { show(printed, end: false, whole: whole, turn) }
      }
      for speed in work.speed { add(WorkLine(speed)) }
    }
    if let addFolder, let folder = steps.last(where: { $0.call?.folder != nil })?.call?.folder {
      add(WorkLine(symbol: "folder.badge.plus", words: .init(text: "Add folder…", color: WorkspaceType.sidebar),
                   notes: [.init(text: "  " + folder, color: WorkspaceType.muted)]) { addFolder(folder) })
    }
    setFrameSize(NSSize(width: frame.width, height: bottom))
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityLabel(work.words)
  }

  required init?(coder: NSCoder) { nil }

  private func add(_ line: WorkLine) {
    line.frame = NSRect(x: 0, y: bottom, width: bounds.width, height: WorkLine.height)
    addSubview(line)
    lines.append(line)
    bottom = line.frame.maxY
  }

  /// The line under a short preview: how much more there is.
  private func addRest(_ left: Int, whole: Bool, _ turn: @escaping () -> Void) {
    guard left > 0 else { return }
    let words = whole ? "Fewer lines" : left == 1 ? "1 more line" : "\(left.formatted()) more lines"
    add(WorkLine(symbol: whole ? "chevron.up" : "chevron.down", words: .init(text: words, color: WorkspaceType.muted), open: whole, press: turn))
  }

  private func show(_ call: ToolCall, whole: Bool, _ turn: @escaping () -> Void) {
    let kept = whole ? call.changed : Array(call.changed.prefix(OpenCalls.shown))
    let text = ReviewText.make(kept)
    let left = WorkLine.overhang + WorkLine.indent
    text.fit(bounds.width - left - WorkLine.overhang)
    text.setFrameOrigin(NSPoint(x: left, y: bottom))
    addSubview(text)
    changes.append(text)
    bottom = text.frame.maxY + 2
    addRest(call.changed.count - OpenCalls.shown + call.moreChanged, whole: whole && call.moreChanged == 0, turn)
  }

  /// Keep long or single-line programs out of the reading path until expanded.
  private func command(_ source: OpenCalls.Command, id: Int, expanded: Bool) {
    switch source {
    case .loading, .unavailable:
      let label = source == .unavailable ? "Command unavailable" : "Reading command…"
      add(WorkLine(symbol: "terminal", words: .init(text: label, color: WorkspaceType.muted)))
    case .ready(let program):
      let head = program.split(separator: "\n", omittingEmptySubsequences: false)
        .prefix(OpenCalls.shown).joined(separator: "\n")
      let brief = String(head.prefix(480))
      let more = brief != program
      let text = more && !expanded ? brief + "…" : program
      let title = program.hasSuffix("…") ? "Command preview" : "Command"
      let expand: (() -> Void)? = more ? { [weak self] in self?.expandCommand?(id) } : nil
      let header = WorkLine(symbol: more ? (expanded ? "chevron.down" : "chevron.right") : "terminal",
                            words: .init(text: title, color: WorkspaceType.muted),
                            notes: more ? [.init(text: expanded ? "  ·  Less" : "  ·  More", color: WorkspaceType.sidebar)] : [],
                            open: more ? expanded : nil, press: expand)
      header.setAccessibilityIdentifier("transcript.command.\(id)")
      add(header)
      showText(text)
    }
  }

  /// A command that failed names its error at the end, so its last lines are the ones shown.
  private func show(_ all: String, end: Bool, whole: Bool, _ turn: @escaping () -> Void) {
    let lines = all.split(separator: "\n", omittingEmptySubsequences: false), rest = lines.count - OpenCalls.shown
    if end { addRest(rest, whole: whole, turn) }
    defer { if !end { addRest(rest, whole: whole, turn) } }
    let kept = whole || rest <= 0 ? lines[...] : end ? lines.suffix(OpenCalls.shown) : lines.prefix(OpenCalls.shown)
    showText(kept.joined(separator: "\n"))
  }

  private func showText(_ text: String) {
    let output = ReplyField(wrappingLabelWithString: text)
    output.font = .monospacedSystemFont(ofSize: 12, weight: .regular)
    output.textColor = WorkspaceType.body
    output.isSelectable = true
    output.lineBreakMode = .byCharWrapping
    let left = WorkLine.overhang + WorkLine.indent
    let room = bounds.width - left - WorkLine.overhang
    let height = output.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: room, height: 100_000)).height ?? 0
    output.frame = NSRect(x: left, y: bottom + 2, width: room, height: ceil(height) + 4)
    addSubview(output)
    outputs.append(output)
    bottom = output.frame.maxY + 6
  }
}
