import AppKit

/// The groups directly above the message box, in their order (`automation_standing.py`).
enum StandingGroup: String, Decodable, CaseIterable, Sendable {
  case jobs, watchers, automations

  var name: String {
    switch self {
    case .jobs: "Jobs"
    case .watchers: "Watchers"
    case .automations: "Automations"
    }
  }
}

/// What the bridge says of an automation that is still there. One that has ended has no such line.
struct StandingLine: Decodable, Equatable, Sendable {
  let group: StandingGroup
  let kind: String
  /// The kind where the name of the group does not say it already; VoiceOver says it always.
  let tag: String
  let purpose: String
  let note: String
  /// Its state asks for a look, and the line goes once the person had it.
  let untilSeen: Bool

  enum CodingKeys: String, CodingKey {
    case group, kind, tag, purpose, note
    case untilSeen = "until_seen"
  }
}

/// One line of the stack: an automation, or a job that a turn started.
struct StandingItem: Equatable {
  struct Stop: Equatable {
    let label: String
    let identifier: String
    let enabled: Bool
    var title = "Stop"
  }

  let id: String
  let group: StandingGroup
  let state: AgentState
  /// The state in the bridge's word.
  let word: String
  let kind: String
  /// The kind where the name of the group does not say it already; VoiceOver says it always.
  let tag: String
  let purpose: String
  let note: String
  let untilSeen: Bool
  var stop: Stop?
  /// The line counts down to this time; NOTE then holds the clock time for the pointer and VoiceOver.
  var due: Date?

  static func countdown(to due: Date, now: Date = Date()) -> String {
    let left = Int(due.timeIntervalSince(now).rounded(.up))
    guard left > 0 else { return "Wakes now" }
    let (hours, minutes, seconds) = (left / 3600, left / 60 % 60, left % 60)
    return "Wakes in " + (hours > 0 ? String(format: "%d:%02d:%02d", hours, minutes, seconds) : String(format: "%d:%02d", minutes, seconds))
  }
}

extension AutomationDetailModel {
  /// The line above the message box. LINK is the word for a session that nobody can ask just now.
  func standing(_ link: String?) -> StandingItem? {
    guard let standing else { return nil }
    let word = card?.word ?? row.badge
    return StandingItem(
      id: row.id, group: standing.group, state: row.shown(as: word), word: word, kind: standing.kind, tag: standing.tag,
      purpose: standing.purpose, note: link ?? standing.note, untilSeen: standing.untilSeen)
  }
}

/// The lines a group gets under its name. MORE counts the entries that got none; without a line it is folded.
struct StandingRoom: Equatable {
  static let entriesMax = 3, linesMax = 6

  let entries: Int
  let more: Int
  var lines: Int { entries == 0 ? 0 : entries + (more > 0 ? 1 : 0) }

  /// The same division as `rooms` in `automation_standing.py`.
  /// FIRST is the group a person just opened.
  static func share(_ counts: [Int], folded: [Bool], lines: Int, first: Int? = nil) -> [StandingRoom] {
    let left = min(lines, linesMax) - counts.count
    var wants = zip(counts, folded).map { $1 ? 0 : min($0, entriesMax) + ($0 > entriesMax ? 1 : 0) }
    while true {
      var gets = counts.map { _ in 0 }, free = left
      if let first, free > 0 {
        gets[first] = min(wants[first], free)
        free -= gets[first]
      }
      while free > 0, zip(gets, wants).contains(where: { $0 < $1 }) {
        for place in gets.indices where free > 0 && gets[place] < wants[place] {
          (gets[place], free) = (gets[place] + 1, free - 1)
        }
      }
      guard let bare = gets.indices.last(where: { gets[$0] == 1 && counts[$0] > 1 }) else {
        return zip(counts, gets).map { count, got in
          got == 0 ? .init(entries: 0, more: count)
            : got >= count ? .init(entries: count, more: 0) : .init(entries: got - 1, more: count - got + 1)
        }
      }
      wants[bare] = 0
    }
  }
}

/// Which groups a person folded, and which states were looked at, for each session.
@MainActor
final class StandingMemory {
  struct Session: Codable, Equatable {
    var folded = Set<String>()
    var seen = [String: String]()
  }
  static let key = "standingGroups", sessionsMax = 64

  private var sessions = [(name: String, value: Session)]()
  private var defaults: UserDefaults?

  func load(from defaults: UserDefaults) {
    self.defaults = defaults
    guard let raw = defaults.data(forKey: Self.key), let saved = try? JSONDecoder().decode([Saved].self, from: raw) else { return }
    sessions = saved.suffix(Self.sessionsMax).map { ($0.name, $0.value) }
  }

  subscript(_ name: String) -> Session {
    get { sessions.last { $0.name == name }?.value ?? .init() }
    set {
      guard self[name] != newValue else { return }
      sessions.removeAll { $0.name == name }
      if newValue != .init() { sessions.append((name, newValue)) }
      sessions = sessions.suffix(Self.sessionsMax)
      if let raw = try? JSONEncoder().encode(sessions.map { Saved(name: $0.name, value: $0.value) }) {
        defaults?.set(raw, forKey: Self.key)
      }
    }
  }

  private struct Saved: Codable { let name: String, value: Session }
}

/// What still runs or watches, directly above the message box: jobs, watchers and automations in one look.
@MainActor
final class StandingStackView: NSView {
  static let row: CGFloat = 24
  /// An entry that ends and one that begins at once leave the box where it is.
  static let grace: TimeInterval = 2
  /// A narrower box shows the names of the groups alone.
  static let openWidth: CGFloat = 380
  /// The stack takes at most this part of the height that is free.
  private static let share: CGFloat = 1 / 3

  let memory = StandingMemory()
  var onOpen: (_ id: String) -> Void = { _ in }
  var onAll: () -> Void = {}
  var onStop: (_ id: String) -> Void = { _ in }
  private(set) var wakeDetails: NSPopover?
  /// A pill shows this one already, so it gets no line here.
  var isPill: (_ id: String) -> Bool = { _ in false }
  /// The last line went, and it had the keyboard.
  var onLeft: () -> Void = {}
  /// The groups need another height.
  var onHeight: () -> Void = {}

  private var session = ""
  private var jobs = [StandingItem](), listed = [StandingItem]()
  private var leaving = [String: (item: StandingItem, at: Date)]()
  private var timer: Timer?
  /// The group a person opened last: it has its lines before the others, and in a low window too.
  private var first: StandingGroup?
  private var drawn: Drawn?
  private var placed: (width: CGFloat, free: CGFloat, names: Bool)?
  /// Everything the picture is made of, so that an unchanged one is not drawn again.
  private struct Drawn: Equatable {
    var width: CGFloat, items: [StandingItem], rooms: [StandingGroup: StandingRoom], counts: [StandingGroup: Int]
  }

  override var isFlipped: Bool { true }

  private var items: [StandingItem] {
    let seen = memory[session].seen
    let here = listed.filter { !($0.untilSeen && seen[$0.id] != nil) }
    let all = jobs + (here + leaving.values.sorted { $0.at < $1.at }.map(\.item)).filter { !isPill($0.id) }
    // What went wrong stands first in its group.
    return all.filter(\.untilSeen) + all.filter { !$0.untilSeen }
  }
  private func members(_ group: StandingGroup) -> [StandingItem] { items.filter { $0.group == group } }
  var isEmpty: Bool { items.isEmpty }

  /// The words that stand there, from the top. For tests and for no one else.
  private(set) var lines = [String]()
  private(set) var shownIDs = [String]()

  /// Another conversation: nothing of the last one keeps its line.
  func forget() {
    closeWake()
    (session, jobs, listed, leaving, drawn, first) = ("", [], [], [:], nil, nil)
    timer?.invalidate()
  }

  func take(jobs newer: [StandingItem]) { jobs = newer }

  /// LISTED is nil when the list was not read. ENDED says how one of the last list stands now, if it is still in it.
  func take(_ items: [StandingItem], ended: (String) -> AgentState?, session: String, now: Date = Date()) {
    if self.session != session {
      closeWake()
      (self.listed, leaving, self.session, first, drawn) = ([], [:], session, nil, nil)
    }
    let ids = Set(items.map(\.id))
    var memory = memory[session]
    let seen = memory.seen
    // One that recovered is news again when it fails the next time.
    memory.seen = seen.filter { id, state in items.contains { $0.id == id && $0.untilSeen && $0.word == state } }
    self.memory[session] = memory
    for old in listed where !ids.contains(old.id) && !(old.untilSeen && seen[old.id] != nil) {
      let state = ended(old.id) ?? old.state
      leaving[old.id] = (StandingItem(id: old.id, group: old.group, state: state, word: state.word, kind: old.kind, tag: old.tag, purpose: old.purpose,
                                      note: state.word, untilSeen: false), now)
    }
    ids.forEach { leaving[$0] = nil }
    listed = items
    settle(now)
  }

  /// Takes away what had its time.
  func settle(_ now: Date = Date()) {
    let before = leaving.count
    leaving = leaving.filter { now.timeIntervalSince($0.value.at) < Self.grace }
    timer?.invalidate()
    if let first = leaving.values.map(\.at).min() {
      timer = Timer.scheduledTimer(withTimeInterval: max(0.05, Self.grace - now.timeIntervalSince(first)), repeats: false) {
        [weak self] _ in MainActor.assumeIsolated { self?.settle() }
      }
    }
    if leaving.count < before { onHeight() }
  }

  /// Draws the same lines anew where they stand. True when they need another height.
  @discardableResult
  func redraw() -> Bool {
    guard let placed else { return !isEmpty }
    let before = CGFloat(lines.count) * Self.row
    return arrange(width: placed.width, free: placed.free, names: placed.names) != before
  }

  /// The person has the detail of this one open.
  func see(_ id: String) {
    guard let item = listed.first(where: { $0.id == id && $0.untilSeen }) else { return }
    memory[session].seen[id] = item.word
  }

  /// Draws the lines that fit in WIDTH and a part of FREE, and returns their height. NAMES: a request waits above.
  func arrange(width: CGFloat, free: CGFloat, names: Bool) -> CGFloat {
    placed = (width, free, names)
    let groups = StandingGroup.allCases.filter { group in items.contains { $0.group == group } }
    var lines = min(StandingRoom.linesMax, Int(max(0, free) * Self.share / Self.row))
    guard !groups.isEmpty, lines > 0, width > 0 else {
      closeWake()
      let held = (window?.firstResponder as? NSView)?.isDescendant(of: self) == true
      if !subviews.isEmpty { subviews.forEach { $0.removeFromSuperview() } }
      (isHidden, drawn, self.lines, shownIDs) = (true, nil, [], [])
      if held { onLeft() }
      return 0
    }
    let folded = memory[session].folded, low = names || width < Self.openWidth
    let counts = groups.map { members($0).count }
    let opened = names ? nil : first.flatMap { groups.firstIndex(of: $0) }
    if let opened {
      // What a person opens may take more than the share, but not the whole conversation.
      let wanted = groups.count + min(counts[opened], StandingRoom.entriesMax + 1)
      lines = max(lines, min(StandingRoom.linesMax, Int(free / 2 / Self.row), wanted))
    }
    let rooms = StandingRoom.share(
      counts, folded: groups.enumerated().map { folded.contains($1.rawValue) || low && $0 != opened }, lines: lines, first: opened)
    let shown = groups.prefix(lines)
    let next = Drawn(
      width: width, items: items, rooms: Dictionary(uniqueKeysWithValues: zip(groups, rooms)).filter { shown.contains($0.key) },
      counts: Dictionary(uniqueKeysWithValues: zip(groups, counts)))
    isHidden = false
    if next != drawn { draw(next, groups: Array(shown), low: low) }
    return CGFloat(shown.count + next.rooms.values.map(\.lines).reduce(0, +)) * Self.row
  }

  private func draw(_ next: Drawn, groups: [StandingGroup], low: Bool) {
    closeWake()
    // A press on a name draws the names anew; the keyboard stays where it was.
    let focus = (window?.firstResponder as? NSView).flatMap { $0.isDescendant(of: self) ? $0.accessibilityIdentifier() : nil }
    drawn = next
    subviews.forEach { $0.removeFromSuperview() }
    (lines, shownIDs) = ([], [])
    var y: CGFloat = 0
    func add(_ view: NSView, _ words: String) {
      view.frame = NSRect(x: 0, y: y, width: next.width, height: Self.row)
      addSubview(view)
      lines.append(words)
      y += Self.row
    }
    for group in groups {
      guard let room = next.rooms[group] else { continue }
      let members = members(group), open = room.entries > 0
      let name = StandingNameView(group, count: members.count, alerts: open ? [] : members.filter(\.untilSeen), open: open)
      name.press = { [weak self] in
        guard let self else { return }
        first = open ? nil : group
        if !open { memory[session].folded.remove(group.rawValue) }
        // Where the window folds by itself, the session keeps no fold of it.
        else if !low { memory[session].folded.insert(group.rawValue) }
        onHeight()
      }
      add(name, name.said)
      for item in members.prefix(room.entries) {
        let line = StandingRowView(item, width: next.width)
        line.press = { [weak self, weak line] in
          guard let self, let line, line.superview === self else { return }
          if let due = item.due { inspectWake(item, due: due, anchor: line) }
          else { onOpen(item.id) }
        }
        line.onStop = { [weak self, weak line] in
          guard let self, let line, line.superview === self, item.stop?.enabled == true else { return }
          if let due = item.due {
            guard due > Date(), jobs.contains(item) else { return }
            closeWake()
          }
          onStop(item.id)
        }
        add(line, line.said)
        shownIDs.append(item.id)
      }
      if open, room.more > 0 {
        let more = StandingMoreView(room.more, group: group)
        more.press = { [weak self] in self?.onAll() }
        more.isEnabled = group != .jobs
        add(more, more.said)
      }
    }
    // The keyboard of a line that is gone goes to the first name.
    if let focus, let view = subviews.first(where: { !focus.isEmpty && $0.accessibilityIdentifier() == focus }) ?? subviews.first {
      window?.makeFirstResponder(view)
    }
  }

  private func closeWake() {
    wakeDetails?.close()
    wakeDetails = nil
  }

  /// A deadline belongs to its conversation. It has no automation card.
  private func inspectWake(_ item: StandingItem, due: Date, anchor: StandingRowView) {
    guard jobs.contains(item), due > Date(), item.id.hasPrefix("wake."), let action = item.stop else { return }
    if wakeDetails?.isShown == true { return closeWake() }
    let panel = NSPopover()
    let view = NSView(frame: NSRect(x: 0, y: 0, width: 324, height: 116))
    func line(_ text: String, y: CGFloat, font: NSFont, color: NSColor, width: CGFloat = 292) {
      let label = NSTextField(labelWithString: text)
      label.frame = NSRect(x: 16, y: y, width: width, height: 20)
      label.lineBreakMode = .byTruncatingMiddle
      label.font = font
      label.textColor = color
      label.toolTip = text
      view.addSubview(label)
    }
    line(item.purpose, y: 81, font: .systemFont(ofSize: 14, weight: .semibold), color: WorkspaceType.body)
    line(DateFormatter.localizedString(from: due, dateStyle: .medium, timeStyle: .medium),
         y: 56, font: .systemFont(ofSize: 13), color: WorkspaceType.body)
    line(String(item.id.dropFirst(5)), y: 16, font: .monospacedSystemFont(ofSize: 11, weight: .regular),
         color: WorkspaceType.muted, width: 184)
    let wake = Button(action.title) { [weak anchor] in anchor?.onStop() }
    wake.setAccessibilityIdentifier("wake.detail.now")
    wake.setAccessibilityLabel(action.label)
    wake.frame = NSRect(x: 207, y: 12, width: 104, height: 30)
    wake.isEnabled = action.enabled
    view.addSubview(wake)
    let controller = NSViewController()
    controller.view = view
    panel.contentViewController = controller
    panel.contentSize = view.bounds.size
    panel.behavior = .transient
    wakeDetails = panel
    if anchor.window?.isVisible == true {
      panel.show(relativeTo: anchor.bounds, of: anchor, preferredEdge: .maxY)
    }
  }
}

/// A line that can be pressed over its whole width.
@MainActor
class StandingButton: NSButton {
  var press: () -> Void = {}
  fileprivate(set) var said = ""
  private var inside = false

  override var isFlipped: Bool { true }

  init(identifier: String) {
    super.init(frame: .zero)
    title = ""
    isBordered = false
    setButtonType(.momentaryChange)
    target = self
    action = #selector(pressed)
    setAccessibilityIdentifier(identifier)
  }

  required init?(coder: NSCoder) { nil }

  @objc private func pressed() { press() }

  fileprivate func text(_ words: String, _ color: NSColor, x: CGFloat, width: CGFloat, end: Bool = false) -> NSTextField {
    let field = NSTextField(labelWithString: words)
    (field.font, field.textColor, field.lineBreakMode) = (WorkspaceType.reading(12), color, .byTruncatingTail)
    (field.maximumNumberOfLines, field.alignment) = (1, end ? .right : .left)
    field.setAccessibilityElement(false)
    field.frame = NSRect(x: x, y: 4, width: max(0, width), height: 16)
    addSubview(field)
    return field
  }

  fileprivate func mark(_ symbol: String, _ color: NSColor, x: CGFloat) {
    let mark = NSImageView(frame: NSRect(x: x, y: 5, width: 14, height: 14))
    mark.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 9, weight: .medium))
    mark.contentTintColor = color
    mark.setAccessibilityElement(false)
    addSubview(mark)
  }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    trackingAreas.forEach(removeTrackingArea)
    addTrackingArea(NSTrackingArea(rect: .zero, options: [.activeInKeyWindow, .mouseEnteredAndExited, .inVisibleRect], owner: self))
  }
  override func mouseEntered(with event: NSEvent) { inside = true; needsDisplay = true }
  override func mouseExited(with event: NSEvent) { inside = false; needsDisplay = true }
  override func draw(_ dirtyRect: NSRect) {
    guard isEnabled, inside || isHighlighted else { return }
    NSColor.labelColor.withAlphaComponent(isHighlighted ? 0.07 : 0.04).setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
  }
  override var acceptsFirstResponder: Bool { isEnabled }
  override var focusRingMaskBounds: NSRect { bounds }
  override func drawFocusRingMask() { NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill() }
  /// The words belong to the line; a button in it keeps its own press.
  override func hitTest(_ point: NSPoint) -> NSView? {
    let hit = super.hitTest(point)
    return hit is NSButton || hit == nil ? hit : self
  }
}

/// `Watchers 2`, with what went wrong while its lines are folded away.
@MainActor
private final class StandingNameView: StandingButton {
  init(_ group: StandingGroup, count: Int, alerts: [StandingItem], open: Bool) {
    super.init(identifier: "standing." + group.rawValue)
    var words = [String]()
    for state in alerts where !words.contains(state.word) { words.append(state.word) }
    let note = words.map { word in " · \(alerts.filter { $0.word == word }.count) \(word.lowercased())" }.joined()
    said = "\(group.name) \(count)\(note)"
    mark(open ? "chevron.down" : "chevron.right", WorkspaceType.muted, x: 8)
    let name = text("\(group.name) \(count)", WorkspaceType.muted, x: 28, width: 0)
    name.frame.size.width = ceil(name.intrinsicContentSize.width) + 6
    if !note.isEmpty {
      let alert = text(note, alerts.contains { $0.state.tone == .err } ? StateTone.err.color : StateTone.warn.color, x: name.frame.maxX - 4, width: 0)
      alert.frame.size.width = ceil(alert.intrinsicContentSize.width) + 6
    }
    setAccessibilityLabel(said)
    setAccessibilityValue(open ? "Expanded" : "Collapsed")
  }

  required init?(coder: NSCoder) { nil }
}

@MainActor
private final class StandingMoreView: StandingButton {
  init(_ count: Int, group: StandingGroup) {
    super.init(identifier: "standing.more." + group.rawValue)
    said = "\(count) more"
    _ = text(said, WorkspaceType.muted, x: 28, width: 200)
    setAccessibilityLabel("\(said) \(group.name.lowercased())")
  }

  required init?(coder: NSCoder) { nil }
}

/// State, kind, purpose, and at the end the last sign of life when there is room.
@MainActor
private final class StandingRowView: StandingButton {
  /// What the purpose keeps before the note is left out.
  private static let purposeWidth: CGFloat = 190
  var onStop: () -> Void = {}
  private weak var counting: NSTextField?
  private var due: Date?
  private var clock: Timer?

  /// Only the words of the time change each second; the line and what stands around it are not drawn anew.
  override func viewDidMoveToWindow() {
    super.viewDidMoveToWindow()
    clock?.invalidate()
    guard window != nil, let due, counting != nil else { return }
    let clock = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
      MainActor.assumeIsolated { self?.counting?.stringValue = StandingItem.countdown(to: due) }
    }
    clock.tolerance = 0.1
    RunLoop.main.add(clock, forMode: .common)
    self.clock = clock
  }

  init(_ item: StandingItem, width: CGFloat) {
    super.init(identifier: "standing.item." + item.id)
    let tone = item.untilSeen || item.state.tone == .accent ? item.state.tone.color : WorkspaceType.muted
    mark(item.state.symbol, tone, x: 28)
    var x: CGFloat = 48, end = width - 10
    if !item.tag.isEmpty {
      let kind = text(item.tag, StateTone.accent.color, x: x, width: 0)
      kind.frame.size.width = ceil(kind.intrinsicContentSize.width) + 6
      x = kind.frame.maxX + 2
    }
    if let stop = item.stop {
      let button = Button(stop.title) { [weak self] in self?.onStop() }
      button.controlSize = .small
      button.setAccessibilityLabel(stop.label)
      button.setAccessibilityTitle(stop.label)
      button.setAccessibilityIdentifier(stop.identifier)
      button.toolTip = stop.label
      button.isEnabled = stop.enabled
      let room = max(56, ceil(button.intrinsicContentSize.width))
      button.frame = NSRect(x: end + 4 - room, y: 1, width: room, height: 22)
      addSubview(button)
      // VoiceOver treats an NSButton as a leaf. Surface its nested action on
      // the row as well, preserving the button's enabled state and handler.
      if stop.enabled {
        setAccessibilityCustomActions([NSAccessibilityCustomAction(name: stop.label) { [weak button] in
          guard let button, button.isEnabled, button.window != nil else { return false }
          button.performClick(nil)
          return true
        }])
      }
      end -= room + 6
    }
    let purpose = text(item.purpose, WorkspaceType.body, x: x, width: 0)
    let wanted = ceil(purpose.intrinsicContentSize.width) + 6
    if !item.note.isEmpty {
      // A time makes way for the purpose; that it failed does not.
      for words in item.untilSeen ? [item.note, item.word] : [item.note] {
        let note = text(item.due.map { StandingItem.countdown(to: $0) } ?? words, item.untilSeen ? item.state.tone.color : WorkspaceType.muted, x: 0, width: 0, end: true)
        // Measure the same digits the timer draws. A narrower proportional
        // font can fit the initial label and truncate the seconds on the next tick.
        if item.due != nil { note.font = .monospacedDigitSystemFont(ofSize: 12, weight: .regular) }
        let taken = ceil(note.intrinsicContentSize.width) + (item.due == nil ? 6 : 12)
        guard end - x - taken - 12 >= min(Self.purposeWidth, wanted) || item.untilSeen && words == item.word else {
          note.removeFromSuperview()
          continue
        }
        note.frame = NSRect(x: end - taken, y: 4, width: taken, height: 16)
        end -= taken + 12
        if let due = item.due {
          (self.due, counting) = (due, note)
        }
        break
      }
    }
    purpose.frame.size.width = max(0, min(wanted, end - x))
    said = [item.kind, item.purpose, item.note.hasPrefix(item.word) ? "" : item.word, item.note].filter { !$0.isEmpty }.joined(separator: " · ")
    setAccessibilityLabel(said)
    toolTip = [item.purpose, item.note].filter { !$0.isEmpty }.joined(separator: "\n")
  }

  required init?(coder: NSCoder) { nil }
}
