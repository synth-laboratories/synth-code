import AppKit

/// One slash command offered in the desktop composer autocomplete menu.
struct SlashCommandItem: Equatable, Sendable {
  let name: String
  let aliases: [String]
  let argHint: String?
  let requiresArg: Bool
  let summary: String
  let icon: String
  let group: String

  var displayCommand: String { "/" + name }
  var completionText: String { (argHint != nil) ? "/\(name) " : "/\(name)" }
}

/// Curated desktop slash commands mirroring Synth Code's terminal slash catalog.
enum SlashCommandCatalog {
  static let all: [SlashCommandItem] = [
    SlashCommandItem(
      name: "model", aliases: ["models", "m"], argHint: "[model]", requiresArg: false,
      summary: "Switch model or open model picker", icon: "cpu", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "effort", aliases: ["reasoning"], argHint: "<low|medium|high>", requiresArg: true,
      summary: "Set reasoning effort", icon: "gauge.medium", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "yolo", aliases: [], argHint: nil, requiresArg: false,
      summary: "Auto-approve workspace edits and commands", icon: "bolt.shield.fill", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "auto-allow", aliases: ["auto_allow", "autoallow"], argHint: nil, requiresArg: false,
      summary: "Auto-approve all requests (beta testing)", icon: "bolt.shield.fill", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "manual", aliases: [], argHint: nil, requiresArg: false,
      summary: "Ask before workspace writes", icon: "shield", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "permissions", aliases: ["perms"], argHint: "[manual|yolo|auto-allow]", requiresArg: false,
      summary: "Open permissions picker or set mode", icon: "lock.shield", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "cancel", aliases: ["stop"], argHint: nil, requiresArg: false,
      summary: "Stop the active turn", icon: "stop.circle", group: "Session"
    ),
    SlashCommandItem(
      name: "steer", aliases: [], argHint: "<message>", requiresArg: true,
      summary: "Send a mid-turn steer to Core", icon: "arrow.turn.up.right", group: "Session"
    ),
    SlashCommandItem(
      name: "status", aliases: ["info"], argHint: nil, requiresArg: false,
      summary: "Show model, permissions, and turn summary", icon: "info.circle", group: "Session"
    ),
    SlashCommandItem(
      name: "context", aliases: [], argHint: "[details]", requiresArg: false,
      summary: "Show context fill and loaded sources", icon: "chart.bar.doc.horizontal", group: "Session"
    ),
    SlashCommandItem(
      name: "skills", aliases: [], argHint: nil, requiresArg: false,
      summary: "List available skills in this workspace", icon: "wrench.and.screwdriver", group: "Workspace"
    ),
    SlashCommandItem(
      name: "mcp", aliases: [], argHint: "[login|tools|enable|disable|logout ID]", requiresArg: false,
      summary: "List or control MCP servers", icon: "cable.connector", group: "Workspace"
    ),
    SlashCommandItem(
      name: "copy", aliases: ["export"], argHint: "[markdown|link|dir|id]", requiresArg: false,
      summary: "Copy session as Markdown, deeplink, directory, or ID", icon: "doc.on.doc", group: "Session"
    ),
    SlashCommandItem(
      name: "new", aliases: ["reset"], argHint: nil, requiresArg: false,
      summary: "Start a new thread", icon: "square.and.pencil", group: "Session"
    ),
    SlashCommandItem(
      name: "compact", aliases: [], argHint: nil, requiresArg: false,
      summary: "Checkpoint and compact conversation context", icon: "arrow.down.right.and.arrow.up.left", group: "Session"
    ),
    SlashCommandItem(
      name: "usage", aliases: ["limits"], argHint: nil, requiresArg: false,
      summary: "Open usage and rate limits", icon: "chart.pie", group: "Session"
    ),
    SlashCommandItem(
      name: "subagents", aliases: ["sub", "swarms"], argHint: nil, requiresArg: false,
      summary: "Toggle subagents and swarms drawer", icon: "person.2.fill", group: "Agents"
    ),
    SlashCommandItem(
      name: "swarm", aliases: ["temper", "jesterky"], argHint: "[temper|opencode|mirror|codex|status|cancel] ...", requiresArg: false,
      summary: "Launch or inspect Temper and Jesterky native-harness swarms", icon: "square.stack.3d.up", group: "Agents"
    ),
    SlashCommandItem(
      name: "sideagents", aliases: ["side"], argHint: nil, requiresArg: false,
      summary: "Toggle side agents drawer", icon: "person.3", group: "Agents"
    ),
    SlashCommandItem(
      name: "manager", aliases: ["mgr"], argHint: nil, requiresArg: false,
      summary: "Open Manager side-agent panel", icon: "waveform", group: "Agents"
    ),
    SlashCommandItem(
      name: "advisor", aliases: [], argHint: nil, requiresArg: false,
      summary: "Open Advisor side-agent panel", icon: "lightbulb", group: "Agents"
    ),
    SlashCommandItem(
      name: "visualizer", aliases: ["viz"], argHint: nil, requiresArg: false,
      summary: "Open Visualizer side-agent panel", icon: "chart.xyaxis.line", group: "Agents"
    ),
    SlashCommandItem(
      name: "approvals", aliases: ["review"], argHint: nil, requiresArg: false,
      summary: "Review pending approval card", icon: "hand.raised", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "approve", aliases: ["allow"], argHint: nil, requiresArg: false,
      summary: "Allow pending approval once", icon: "checkmark.circle", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "deny", aliases: [], argHint: nil, requiresArg: false,
      summary: "Deny pending approval", icon: "xmark.circle", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "login", aliases: ["auth"], argHint: "[synth|codex]", requiresArg: false,
      summary: "Sign in to Synth or ChatGPT", icon: "person.crop.circle.badge.checkmark", group: "Model & Access"
    ),
    SlashCommandItem(
      name: "portals", aliases: [], argHint: nil, requiresArg: false,
      summary: "Open Portals panel", icon: "square.grid.2x2", group: "Workspace"
    ),
    SlashCommandItem(
      name: "plugins", aliases: [], argHint: nil, requiresArg: false,
      summary: "Open Plugins panel", icon: "puzzlepiece.extension", group: "Workspace"
    ),
    SlashCommandItem(
      name: "terminal", aliases: ["term"], argHint: nil, requiresArg: false,
      summary: "Toggle embedded coding terminal", icon: "terminal", group: "Workspace"
    ),
    SlashCommandItem(
      name: "grant", aliases: [], argHint: "<path>", requiresArg: true,
      summary: "Link a repo folder into this workspace", icon: "folder.badge.plus", group: "Workspace"
    ),
    SlashCommandItem(
      name: "grants", aliases: [], argHint: nil, requiresArg: false,
      summary: "Show linked workspace folders", icon: "folder", group: "Workspace"
    ),
    SlashCommandItem(
      name: "inspector", aliases: [], argHint: nil, requiresArg: false,
      summary: "Open Workflow DAG & Local Prism pane", icon: "sidebar.right", group: "Workspace"
    ),
    SlashCommandItem(
      name: "help", aliases: ["?"], argHint: nil, requiresArg: false,
      summary: "List available slash commands", icon: "questionmark.circle", group: "Session"
    ),
  ]

  /// Filter and rank matching slash commands for the active composer draft.
  /// Returns empty once the user types whitespace (command name already chosen).
  static func matches(for draft: String) -> [SlashCommandItem] {
    guard draft.hasPrefix("/") else { return [] }
    let afterSlash = String(draft.dropFirst())
    if afterSlash.contains(where: { $0.isWhitespace || $0.isNewline }) { return [] }
    let query = afterSlash.lowercased()
    if query.isEmpty { return all }

    var ranked: [(rank: Int, idx: Int, item: SlashCommandItem)] = []
    for (idx, item) in all.enumerated() {
      if item.name == query || item.aliases.contains(query) {
        ranked.append((0, idx, item))
      } else if item.name.hasPrefix(query) {
        ranked.append((1, idx, item))
      } else if item.aliases.contains(where: { $0.hasPrefix(query) }) {
        ranked.append((2, idx, item))
      } else if item.name.contains(query) {
        ranked.append((3, idx, item))
      } else if item.summary.lowercased().contains(query) || item.group.lowercased().contains(query) {
        ranked.append((4, idx, item))
      }
    }
    return ranked.sorted { ($0.rank, $0.idx) < ($1.rank, $1.idx) }.map(\.item)
  }

  /// Parse a submitted slash command string into canonical command name + trailing argument string.
  static func parse(_ raw: String) -> (name: String, rest: String)? {
    let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
    guard trimmed.hasPrefix("/") else { return nil }
    let body = trimmed.dropFirst()
    guard !body.isEmpty else { return nil }
    let splitIdx = body.firstIndex(where: { $0.isWhitespace }) ?? body.endIndex
    let token = String(body[..<splitIdx]).lowercased()
    guard !token.isEmpty else { return nil }
    let rest = String(body[splitIdx...]).trimmingCharacters(in: .whitespacesAndNewlines)
    if let item = all.first(where: { $0.name == token || $0.aliases.contains(token) }) {
      return (item.name, rest)
    }
    return (token, rest)
  }
}

/// Interactive floating slash-command autocomplete menu anchored directly above the composer.
@MainActor
final class SlashAutocompletePopover: NSView {
  static let rowHeight: CGFloat = 34
  static let maxVisibleRows = 7
  private static let verticalPad: CGFloat = 6

  var onSelect: ((SlashCommandItem) -> Void)?

  private let scroll = NSScrollView()
  private let list = FlippedSlashCanvas()
  private var items: [SlashCommandItem] = []
  private var rowViews: [SlashCommandRow] = []
  private(set) var selectedIndex: Int = 0
  private var dismissedDraft: String?

  override var isFlipped: Bool { true }

  var selectedItem: SlashCommandItem? {
    items.indices.contains(selectedIndex) ? items[selectedIndex] : nil
  }

  var preferredHeight: CGFloat {
    let visible = min(Self.maxVisibleRows, items.count)
    return visible == 0 ? 0 : CGFloat(visible) * Self.rowHeight + Self.verticalPad * 2
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    wantsLayer = true
    layer?.cornerRadius = 12
    layer?.borderWidth = 1
    layer?.shadowOpacity = 0.14
    layer?.shadowRadius = 12
    layer?.shadowOffset = NSSize(width: 0, height: -3)
    scroll.drawsBackground = false
    scroll.hasVerticalScroller = true
    scroll.scrollerStyle = .overlay
    scroll.autohidesScrollers = true
    scroll.documentView = list
    addSubview(scroll)
    isHidden = true
    setAccessibilityIdentifier("slash.popover")
    setAccessibilityRole(.group)
    setAccessibilityLabel("Slash command suggestions")
    updateThemeColors()
  }

  required init?(coder: NSCoder) { nil }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    updateThemeColors()
  }

  private func updateThemeColors() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = NSColor.controlBackgroundColor.cgColor
      layer?.borderColor = NSColor.separatorColor.cgColor
      layer?.shadowColor = NSColor.black.cgColor
    }
  }

  /// Update suggestions for DRAFT. Returns whether visibility or height changed.
  @discardableResult
  func update(draft: String, enabled: Bool) -> Bool {
    let wasHidden = isHidden
    let oldHeight = preferredHeight
    if !enabled || !draft.hasPrefix("/") {
      dismissedDraft = nil
      items = []
      isHidden = true
      return !wasHidden
    }
    if dismissedDraft == draft {
      isHidden = true
      return !wasHidden
    }
    dismissedDraft = nil
    let next = SlashCommandCatalog.matches(for: draft)
    if next.isEmpty {
      items = []
      isHidden = true
      return !wasHidden
    }
    let changed = next != items
    items = next
    if changed {
      selectedIndex = 0
      rebuildRows()
    }
    isHidden = false
    return wasHidden || oldHeight != preferredHeight || changed
  }

  func dismiss(forDraft draft: String? = nil) {
    dismissedDraft = draft
    isHidden = true
  }

  func moveSelection(delta: Int) {
    guard !items.isEmpty else { return }
    selectedIndex = (selectedIndex + delta + items.count) % items.count
    refreshSelection()
    if rowViews.indices.contains(selectedIndex) {
      list.scrollToVisible(rowViews[selectedIndex].frame)
    }
  }

  override func layout() {
    super.layout()
    let inset = Self.verticalPad
    scroll.frame = NSRect(x: 0, y: inset, width: bounds.width, height: max(0, bounds.height - inset * 2))
    let w = max(120, scroll.contentSize.width)
    list.frame = NSRect(x: 0, y: 0, width: w, height: CGFloat(items.count) * Self.rowHeight)
    for (idx, row) in rowViews.enumerated() {
      row.frame = NSRect(x: 6, y: CGFloat(idx) * Self.rowHeight, width: max(0, w - 12), height: Self.rowHeight)
    }
  }

  private func rebuildRows() {
    rowViews.forEach { $0.removeFromSuperview() }
    rowViews = items.enumerated().map { idx, item in
      let row = SlashCommandRow(item: item)
      row.onPress = { [weak self] in self?.onSelect?(item) }
      row.onHover = { [weak self] in
        guard let self, self.selectedIndex != idx else { return }
        self.selectedIndex = idx
        self.refreshSelection()
      }
      list.addSubview(row)
      return row
    }
    refreshSelection()
    needsLayout = true
  }

  private func refreshSelection() {
    for (idx, row) in rowViews.enumerated() {
      row.isSelected = idx == selectedIndex
    }
  }
}

private final class FlippedSlashCanvas: NSView {
  override var isFlipped: Bool { true }
}

@MainActor
private final class SlashCommandRow: NSView {
  let item: SlashCommandItem
  var onPress: (() -> Void)?
  var onHover: (() -> Void)?
  var isSelected = false { didSet { updateHighlight() } }

  private let iconView = NSImageView()
  private let commandLabel = NSTextField(labelWithString: "")
  private let hintLabel = NSTextField(labelWithString: "")
  private let summaryLabel = NSTextField(labelWithString: "")
  private var tracking: NSTrackingArea?

  override var isFlipped: Bool { true }

  init(item: SlashCommandItem) {
    self.item = item
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 7
    iconView.image = NSImage(systemSymbolName: item.icon, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    iconView.contentTintColor = WorkspaceType.muted
    commandLabel.stringValue = item.displayCommand
    commandLabel.font = .monospacedSystemFont(ofSize: 12.5, weight: .semibold)
    commandLabel.textColor = WorkspaceType.body
    hintLabel.stringValue = item.argHint ?? ""
    hintLabel.font = .monospacedSystemFont(ofSize: 11.5, weight: .regular)
    hintLabel.textColor = WorkspaceType.muted
    summaryLabel.stringValue = item.summary
    summaryLabel.font = .systemFont(ofSize: 12)
    summaryLabel.textColor = WorkspaceType.muted
    summaryLabel.lineBreakMode = .byTruncatingTail
    summaryLabel.alignment = .right
    for v: NSView in [iconView, commandLabel, hintLabel, summaryLabel] { addSubview(v) }
    setAccessibilityElement(true)
    setAccessibilityRole(.button)
    setAccessibilityIdentifier("slash.item.\(item.name)")
    setAccessibilityLabel("\(item.displayCommand) · \(item.summary)")
  }

  required init?(coder: NSCoder) { nil }

  override func updateTrackingAreas() {
    super.updateTrackingAreas()
    if let tracking { removeTrackingArea(tracking) }
    let area = NSTrackingArea(rect: bounds, options: [.mouseEnteredAndExited, .activeInKeyWindow], owner: self)
    addTrackingArea(area)
    tracking = area
  }

  override func mouseEntered(with event: NSEvent) { onHover?() }
  override func mouseUp(with event: NSEvent) {
    if bounds.contains(convert(event.locationInWindow, from: nil)) { onPress?() }
  }

  override func accessibilityPerformPress() -> Bool {
    onPress?()
    return true
  }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    updateHighlight()
  }

  private func updateHighlight() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = isSelected ? NSColor.selectedContentBackgroundColor.withAlphaComponent(0.14).cgColor : NSColor.clear.cgColor
    }
    iconView.contentTintColor = isSelected ? StateTone.accent.color : WorkspaceType.muted
    commandLabel.textColor = isSelected ? StateTone.accent.color : WorkspaceType.body
  }

  override func layout() {
    super.layout()
    let h = bounds.height
    iconView.frame = NSRect(x: 10, y: floor((h - 14) / 2), width: 14, height: 14)
    let cmdW = ceil(commandLabel.intrinsicContentSize.width) + 2
    commandLabel.frame = NSRect(x: 32, y: floor((h - 17) / 2), width: cmdW, height: 17)
    var left = commandLabel.frame.maxX + 6
    if !hintLabel.stringValue.isEmpty {
      let hintW = ceil(hintLabel.intrinsicContentSize.width) + 2
      hintLabel.frame = NSRect(x: left, y: floor((h - 16) / 2), width: hintW, height: 16)
      left = hintLabel.frame.maxX + 10
    } else {
      hintLabel.frame = .zero
    }
    let summaryW = max(0, bounds.width - left - 12)
    summaryLabel.frame = NSRect(x: left, y: floor((h - 16) / 2), width: summaryW, height: 16)
  }
}
