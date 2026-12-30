import AppKit

/// One external folder granted to the workspace via `links/<alias>`.
struct WorkspaceGrantItem: Equatable, Sendable {
  let alias: String
  let path: String
  let writable: Bool
  let exists: Bool

  init(alias: String, path: String, writable: Bool, exists: Bool = true) {
    self.alias = alias
    self.path = path
    self.writable = writable
    self.exists = exists
  }

  init?(_ row: [String: Any]) {
    guard let alias = row["alias"] as? String, !alias.isEmpty else { return nil }
    let rawPath = (row["path"] as? String) ?? (row["target"] as? String) ?? ""
    guard !rawPath.isEmpty else { return nil }
    let mode = (row["mode"] as? String)?.lowercased()
    let writable = (row["writable"] as? Bool) ?? (mode == "rw")
    let exists = (row["exists"] as? Bool) ?? true
    self.alias = alias
    self.path = rawPath
    self.writable = writable
    self.exists = exists
  }

  var modeLabel: String { writable ? "Read + Write" : "Read-only" }
  var shortMode: String { writable ? "RW" : "RO" }
}

/// Concise pill title and structured tooltip summarizing workspace and folder grants.
struct WorkspaceAccessSummary: Equatable, Sendable {
  let workspaceName: String
  let workspacePath: String
  let grants: [WorkspaceGrantItem]
  let pillLabel: String
  let tooltip: String

  init(workspaceName: String? = nil, workspacePath: String, grants: [WorkspaceGrantItem]) {
    let resolvedName = Self.resolveWorkspaceName(workspaceName: workspaceName, workspacePath: workspacePath)
    self.workspaceName = resolvedName
    self.workspacePath = workspacePath
    self.grants = grants
    self.pillLabel = Self.pillLabel(workspaceName: resolvedName, grants: grants)
    self.tooltip = Self.tooltip(workspaceName: resolvedName, workspacePath: workspacePath, grants: grants)
  }

  static func resolveWorkspaceName(workspaceName: String? = nil, workspacePath: String) -> String {
    if let explicit = workspaceName?.trimmingCharacters(in: .whitespacesAndNewlines), !explicit.isEmpty {
      return explicit
    }
    let last = URL(fileURLWithPath: workspacePath).lastPathComponent
    if last.isEmpty || last == "/" { return "Workspace" }
    return last
  }

  static func pillLabel(workspacePath: String, grants: [WorkspaceGrantItem]) -> String {
    let name = resolveWorkspaceName(workspacePath: workspacePath)
    return pillLabel(workspaceName: name, grants: grants)
  }

  static func compactWorkspaceName(_ name: String) -> String {
    let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
    if trimmed.count <= 12 { return trimmed }
    if let first = trimmed.split(whereSeparator: \.isWhitespace).first, first.count <= 12 {
      return String(first)
    }
    return String(trimmed.prefix(10)) + "…"
  }

  static func pillLabel(workspaceName: String, grants: [WorkspaceGrantItem]) -> String {
    "\(compactWorkspaceName(workspaceName)) · \(accessLabel(grants))"
  }

  static func accessLabel(_ grants: [WorkspaceGrantItem]) -> String {
    switch grants.count {
    case 0: return "RW"
    case 1: return "+1 \(grants[0].shortMode)"
    default: return "+\(grants.count) grants"
    }
  }

  static func tooltip(workspacePath: String, grants: [WorkspaceGrantItem]) -> String {
    let name = resolveWorkspaceName(workspacePath: workspacePath)
    return tooltip(workspaceName: name, workspacePath: workspacePath, grants: grants)
  }

  static func tooltip(workspaceName: String, workspacePath: String, grants: [WorkspaceGrantItem]) -> String {
    var lines = ["\(workspaceName) (Read + Write): \(abbreviateHome(workspacePath))"]
    for item in grants {
      let state = item.exists ? item.modeLabel : "\(item.modeLabel) · Missing"
      lines.append("\(item.alias) (\(state)): \(abbreviateHome(item.path))")
    }
    return lines.joined(separator: "\n")
  }

  static func abbreviateHome(_ path: String) -> String {
    let home = NSHomeDirectory()
    guard !home.isEmpty else { return path }
    if path == home { return "~" }
    if path.hasPrefix(home + "/") {
      return "~" + String(path.dropFirst(home.count))
    }
    return path
  }
}

/// Fit a whole access state beside the model, or just the folder symbol. Measure on a grant change.
@MainActor
struct WorkspaceAccessCaption {
  private let full: String
  private let brief: String
  private let fullWidth: CGFloat
  private let briefWidth: CGFloat

  init(_ summary: WorkspaceAccessSummary, button: NSButton) {
    let font = button.font ?? .systemFont(ofSize: 12)
    let padding = ceil(button.image?.size.width ?? 0) + 16
    func width(_ title: String) -> CGFloat {
      ceil((title as NSString).size(withAttributes: [.font: font]).width) + padding
    }
    full = summary.pillLabel
    brief = WorkspaceAccessSummary.accessLabel(summary.grants)
    fullWidth = width(full)
    briefWidth = width(brief)
  }

  func place(_ button: NSButton, x: CGFloat, y: CGFloat, room: CGFloat) -> CGFloat {
    let limit = min(room, 158)
    let width: CGFloat
    let title: String
    let position: NSControl.ImagePosition
    if fullWidth <= limit {
      (width, title, position) = (fullWidth, full, .imageLeading)
    } else if briefWidth <= limit {
      (width, title, position) = (briefWidth, brief, .imageLeading)
    } else if limit >= 28 {
      (width, title, position) = (28, full, .imageOnly)
    } else {
      button.isHidden = true
      return 0
    }
    if button.title != title { button.title = title }
    if button.imagePosition != position { button.imagePosition = position }
    button.frame = NSRect(x: x, y: y, width: width, height: 34)
    button.isHidden = false
    return width + 4
  }
}

/// Anchored popover for inspecting workspace access and managing Read-only / Read + Write folder grants.
@MainActor
final class NotebookWorkspaceAccessPopover: NSObject, NSPopoverDelegate {
  var onGrantFolder: ((String, Bool) -> Void)?
  var onToggleWritable: ((String, Bool) -> Void)?
  var onRevokeGrant: ((String) -> Void)?
  var onRevealPath: ((String) -> Void)?
  var onClose: (() -> Void)?

  private let popover = NSPopover()
  private let controller = WorkspaceAccessPopoverViewController()
  private weak var anchorWindow: NSWindow?
  private var binding = UUID()

  private(set) var workspaceName: String = "Workspace"
  private(set) var workspacePath: String = ""
  private(set) var grants: [WorkspaceGrantItem] = []

  var isShown: Bool { popover.isShown }

  var summary: WorkspaceAccessSummary {
    WorkspaceAccessSummary(workspaceName: workspaceName, workspacePath: workspacePath, grants: grants)
  }

  override init() {
    super.init()
    popover.behavior = .transient
    popover.animates = false
    popover.delegate = self
    popover.contentViewController = controller

    controller.onRevealWorkspace = { [weak self] in
      guard let self, !self.workspacePath.isEmpty else { return }
      if let customReveal = self.onRevealPath {
        customReveal(self.workspacePath)
      } else {
        NSWorkspace.shared.activateFileViewerSelecting([URL(fileURLWithPath: self.workspacePath)])
      }
    }
    controller.onToggleWritable = { [weak self] alias, nextWritable in
      self?.onToggleWritable?(alias, nextWritable)
    }
    controller.onRevokeGrant = { [weak self] alias in
      self?.onRevokeGrant?(alias)
    }
    controller.onRequestGrant = { [weak self] writable in
      self?.openFolderPicker(writable: writable)
    }
    controller.onSizeChange = { [weak self] size in
      guard let self else { return }
      self.popover.contentSize = size
    }
  }

  func update(workspaceName: String? = nil, workspacePath: String, grants: [WorkspaceGrantItem]) {
    self.workspacePath = workspacePath
    self.workspaceName = WorkspaceAccessSummary.resolveWorkspaceName(
      workspaceName: workspaceName,
      workspacePath: workspacePath
    )
    self.grants = grants
    guard popover.isShown else { return }
    controller.render(workspaceName: self.workspaceName, workspacePath: self.workspacePath, grants: self.grants)
    popover.contentSize = controller.fittingPopoverSize
  }

  func show(relativeTo positioningRect: NSRect, of positioningView: NSView, preferredEdge: NSRectEdge = .minY) {
    guard positioningView.window != nil else { return }
    anchorWindow = positioningView.window
    controller.render(workspaceName: workspaceName, workspacePath: workspacePath, grants: grants)
    popover.contentSize = controller.fittingPopoverSize
    popover.show(relativeTo: positioningRect, of: positioningView, preferredEdge: preferredEdge)
  }

  func toggle(relativeTo positioningRect: NSRect, of positioningView: NSView, preferredEdge: NSRectEdge = .minY) {
    if popover.isShown {
      close()
    } else {
      show(relativeTo: positioningRect, of: positioningView, preferredEdge: preferredEdge)
    }
  }

  func close() {
    if popover.isShown {
      popover.close()
    }
  }

  /// A chooser can finish after a new thread has attached, even in the same folder.
  func leaveThread() {
    binding = UUID()
    close()
  }

  func popoverDidClose(_ notification: Notification) {
    onClose?()
  }

  private func openFolderPicker(writable: Bool) {
    let hostWindow = anchorWindow ?? popover.contentViewController?.view.window
    close()
    let panel = NSOpenPanel()
    panel.canChooseFiles = false
    panel.canChooseDirectories = true
    panel.allowsMultipleSelection = false
    panel.canCreateDirectories = true
    panel.prompt = writable ? "Grant Read + Write" : "Grant Read-only"
    panel.title = writable ? "Grant Read + Write Folder" : "Grant Read-only Folder"
    if !workspacePath.isEmpty {
      panel.directoryURL = URL(fileURLWithPath: workspacePath).deletingLastPathComponent()
    }
    let pending = binding
    let handle: (NSApplication.ModalResponse) -> Void = { [weak self] response in
      guard response == .OK, let self, pending == self.binding, let url = panel.url else { return }
      self.onGrantFolder?(url.path, writable)
    }
    if let hostWindow {
      panel.beginSheetModal(for: hostWindow, completionHandler: handle)
    } else {
      panel.begin(completionHandler: handle)
    }
  }
}

@MainActor
private final class WorkspaceAccessPopoverViewController: NSViewController {
  private static let popoverWidth: CGFloat = 360
  private static let maxVisibleRows = 6
  private static let rowHeightEstimate: CGFloat = 44

  var onRevealWorkspace: (() -> Void)?
  var onToggleWritable: ((String, Bool) -> Void)?
  var onRevokeGrant: ((String) -> Void)?
  var onRequestGrant: ((Bool) -> Void)?
  var onSizeChange: ((NSSize) -> Void)?

  private let stack = NSStackView()
  private var workspaceName: String = "Workspace"
  private var workspacePath: String = ""
  private var grants: [WorkspaceGrantItem] = []

  var fittingPopoverSize: NSSize {
    view.layoutSubtreeIfNeeded()
    let fit = view.fittingSize
    return NSSize(width: Self.popoverWidth, height: max(140, fit.height))
  }

  override func loadView() {
    let host = NSView(frame: NSRect(x: 0, y: 0, width: Self.popoverWidth, height: 180))
    host.setAccessibilityIdentifier("access.popover")
    host.setAccessibilityRole(.group)
    host.setAccessibilityLabel("Workspace access")

    stack.orientation = .vertical
    stack.alignment = .leading
    stack.spacing = 10
    stack.edgeInsets = NSEdgeInsets(top: 14, left: 14, bottom: 14, right: 14)
    stack.translatesAutoresizingMaskIntoConstraints = false
    host.addSubview(stack)

    NSLayoutConstraint.activate([
      stack.topAnchor.constraint(equalTo: host.topAnchor),
      stack.bottomAnchor.constraint(equalTo: host.bottomAnchor),
      stack.leadingAnchor.constraint(equalTo: host.leadingAnchor),
      stack.trailingAnchor.constraint(equalTo: host.trailingAnchor),
      stack.widthAnchor.constraint(equalToConstant: Self.popoverWidth),
    ])

    view = host
    rebuild()
  }

  func render(workspaceName: String, workspacePath: String, grants: [WorkspaceGrantItem]) {
    guard self.workspacePath != workspacePath || self.workspaceName != workspaceName || self.grants != grants else { return }
    self.workspaceName = workspaceName
    self.workspacePath = workspacePath
    self.grants = grants
    if isViewLoaded {
      rebuild()
    }
  }

  private func rebuild() {
    stack.arrangedSubviews.forEach { $0.removeFromSuperview() }
    let contentWidth = Self.popoverWidth - 28

    // Header
    let header = makeText("Workspace access", size: 13, weight: .semibold, color: WorkspaceType.body)
    stack.addArrangedSubview(header)
    stack.addArrangedSubview(makeSeparator(width: contentWidth))

    // Section 1: Workspace root
    stack.addArrangedSubview(makeWorkspaceSection(width: contentWidth))
    stack.addArrangedSubview(makeSeparator(width: contentWidth))

    // Section 2: Granted folders
    let sectionTitle = makeText("Extra folders", size: 11, weight: .medium, color: WorkspaceType.muted)
    stack.addArrangedSubview(sectionTitle)

    if grants.isEmpty {
      let empty = makeText("No extra folders", size: 12, weight: .regular, color: WorkspaceType.muted)
      stack.addArrangedSubview(empty)
    } else {
      let rowsStack = NSStackView()
      rowsStack.orientation = .vertical
      rowsStack.alignment = .leading
      rowsStack.spacing = 8
      rowsStack.translatesAutoresizingMaskIntoConstraints = false
      for item in grants {
        rowsStack.addArrangedSubview(makeGrantRow(item, width: contentWidth))
      }
      if grants.count > Self.maxVisibleRows {
        let scroll = NSScrollView()
        scroll.drawsBackground = false
        scroll.hasVerticalScroller = true
        scroll.documentView = rowsStack
        scroll.translatesAutoresizingMaskIntoConstraints = false
        NSLayoutConstraint.activate([
          scroll.widthAnchor.constraint(equalToConstant: contentWidth),
          scroll.heightAnchor.constraint(equalToConstant: CGFloat(Self.maxVisibleRows) * Self.rowHeightEstimate),
          rowsStack.widthAnchor.constraint(equalTo: scroll.contentView.widthAnchor),
        ])
        stack.addArrangedSubview(scroll)
      } else {
        rowsStack.widthAnchor.constraint(equalToConstant: contentWidth).isActive = true
        stack.addArrangedSubview(rowsStack)
      }
    }

    stack.addArrangedSubview(makeSeparator(width: contentWidth))

    // Footer actions
    let grantRO = makeActionButton(title: "Grant read-only…", identifier: "access.grant_ro") { [weak self] in
      self?.onRequestGrant?(false)
    }
    let grantRW = makeActionButton(title: "Grant read + write…", identifier: "access.grant_rw") { [weak self] in
      self?.onRequestGrant?(true)
    }
    let footer = NSStackView(views: [grantRO, grantRW])
    footer.orientation = .horizontal
    footer.alignment = .centerY
    footer.spacing = 8
    stack.addArrangedSubview(footer)

    onSizeChange?(fittingPopoverSize)
  }

  private func makeWorkspaceSection(width: CGFloat) -> NSView {
    let icon = NSImageView()
    icon.image = NSImage(systemSymbolName: "folder.fill", accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    icon.contentTintColor = StateTone.ok.color
    icon.setContentHuggingPriority(.required, for: .horizontal)

    let nameLabel = makeText(workspaceName, size: 13, weight: .medium, color: WorkspaceType.body)
    nameLabel.lineBreakMode = .byTruncatingTail
    nameLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

    let badge = makeModeBadge(title: "Read + Write", color: StateTone.ok.color)

    let reveal = makeCompactButton(title: "Reveal", symbol: "arrow.up.forward.square", identifier: "access.reveal_workspace") { [weak self] in
      self?.onRevealWorkspace?()
    }
    reveal.isEnabled = !workspacePath.isEmpty
    reveal.toolTip = "Reveal in Finder"

    let spacer = NSView()
    spacer.setContentHuggingPriority(.defaultLow, for: .horizontal)

    let topRow = NSStackView(views: [icon, nameLabel, spacer, badge, reveal])
    topRow.orientation = .horizontal
    topRow.alignment = .centerY
    topRow.spacing = 6
    topRow.widthAnchor.constraint(equalToConstant: width).isActive = true

    let displayPath = workspacePath.isEmpty ? "—" : WorkspaceAccessSummary.abbreviateHome(workspacePath)
    let pathLabel = makeText(displayPath, size: 11, weight: .regular, color: WorkspaceType.muted)
    pathLabel.lineBreakMode = .byTruncatingMiddle
    pathLabel.toolTip = workspacePath
    pathLabel.widthAnchor.constraint(equalToConstant: width).isActive = true

    let container = NSStackView(views: [topRow, pathLabel])
    container.orientation = .vertical
    container.alignment = .leading
    container.spacing = 3
    return container
  }

  private func makeGrantRow(_ item: WorkspaceGrantItem, width: CGFloat) -> NSView {
    let aliasText = item.exists ? item.alias : "\(item.alias) · Missing"
    let aliasLabel = makeText(aliasText, size: 12, weight: .medium, color: item.exists ? WorkspaceType.body : StateTone.warn.color)
    aliasLabel.lineBreakMode = .byTruncatingTail

    let pathLabel = makeText(WorkspaceAccessSummary.abbreviateHome(item.path), size: 11, weight: .regular, color: WorkspaceType.muted)
    pathLabel.lineBreakMode = .byTruncatingMiddle
    pathLabel.toolTip = item.path

    let infoStack = NSStackView(views: [aliasLabel, pathLabel])
    infoStack.orientation = .vertical
    infoStack.alignment = .leading
    infoStack.spacing = 1
    infoStack.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)

    let toggle = AccessCallbackButton(title: item.modeLabel) { [weak self] in
      self?.onToggleWritable?(item.alias, !item.writable)
    }
    toggle.bezelStyle = .inline
    toggle.isBordered = true
    toggle.controlSize = .small
    toggle.font = .systemFont(ofSize: 11, weight: .medium)
    toggle.contentTintColor = item.writable ? StateTone.ok.color : WorkspaceType.muted
    toggle.toolTip = item.writable ? "Read + Write" : "Read-only"
    toggle.setAccessibilityIdentifier("access.toggle.\(item.alias)")
    toggle.setAccessibilityLabel("\(item.alias) \(item.modeLabel)")
    toggle.setContentHuggingPriority(.required, for: .horizontal)
    toggle.setContentCompressionResistancePriority(.required, for: .horizontal)

    let revoke = AccessCallbackButton(title: "") { [weak self] in
      self?.onRevokeGrant?(item.alias)
    }
    revoke.isBordered = false
    revoke.image = NSImage(systemSymbolName: "xmark", accessibilityDescription: "Revoke")?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .semibold))
    revoke.imagePosition = .imageOnly
    revoke.contentTintColor = WorkspaceType.muted
    revoke.toolTip = "Revoke"
    revoke.setAccessibilityIdentifier("access.revoke.\(item.alias)")
    revoke.setAccessibilityLabel("Revoke \(item.alias)")
    revoke.setContentHuggingPriority(.required, for: .horizontal)
    revoke.setContentCompressionResistancePriority(.required, for: .horizontal)
    NSLayoutConstraint.activate([
      revoke.widthAnchor.constraint(equalToConstant: 20),
      revoke.heightAnchor.constraint(equalToConstant: 20),
    ])

    let row = NSStackView(views: [infoStack, toggle, revoke])
    row.orientation = .horizontal
    row.alignment = .centerY
    row.spacing = 6
    row.widthAnchor.constraint(equalToConstant: width).isActive = true
    row.setAccessibilityElement(false)
    row.setAccessibilityIdentifier("access.row.\(item.alias)")
    return row
  }

  private func makeModeBadge(title: String, color: NSColor) -> NSView {
    let field = makeText(title, size: 11, weight: .medium, color: color)
    field.translatesAutoresizingMaskIntoConstraints = false
    let pill = AccessBadgeView(tint: color)
    pill.addSubview(field)
    NSLayoutConstraint.activate([
      field.topAnchor.constraint(equalTo: pill.topAnchor, constant: 2),
      field.bottomAnchor.constraint(equalTo: pill.bottomAnchor, constant: -2),
      field.leadingAnchor.constraint(equalTo: pill.leadingAnchor, constant: 6),
      field.trailingAnchor.constraint(equalTo: pill.trailingAnchor, constant: -6),
    ])
    pill.setContentHuggingPriority(.required, for: .horizontal)
    pill.setContentCompressionResistancePriority(.required, for: .horizontal)
    return pill
  }

  private func makeCompactButton(title: String, symbol: String, identifier: String, action: @escaping () -> Void) -> NSButton {
    let button = AccessCallbackButton(title: title, action: action)
    button.bezelStyle = .recessed
    button.isBordered = true
    button.controlSize = .small
    button.font = .systemFont(ofSize: 11, weight: .medium)
    button.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
      .withSymbolConfiguration(.init(pointSize: 10, weight: .medium))
    button.imagePosition = .imageLeading
    button.setAccessibilityIdentifier(identifier)
    button.setContentHuggingPriority(.required, for: .horizontal)
    return button
  }

  private func makeActionButton(title: String, identifier: String, action: @escaping () -> Void) -> NSButton {
    let button = AccessCallbackButton(title: title, action: action)
    button.bezelStyle = .rounded
    button.controlSize = .small
    button.font = .systemFont(ofSize: 12, weight: .medium)
    button.setAccessibilityIdentifier(identifier)
    return button
  }

  private func makeSeparator(width: CGFloat) -> NSBox {
    let box = NSBox()
    box.boxType = .separator
    box.widthAnchor.constraint(equalToConstant: width).isActive = true
    return box
  }

  private func makeText(_ text: String, size: CGFloat, weight: NSFont.Weight, color: NSColor) -> NSTextField {
    let field = NSTextField(labelWithString: text)
    field.font = .systemFont(ofSize: size, weight: weight)
    field.textColor = color
    field.maximumNumberOfLines = 1
    return field
  }
}

@MainActor
private final class AccessBadgeView: NSView {
  private let tint: NSColor

  init(tint: NSColor) {
    self.tint = tint
    super.init(frame: .zero)
    wantsLayer = true
    layer?.cornerRadius = 5
    updateBackground()
  }

  required init?(coder: NSCoder) { nil }

  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    updateBackground()
  }

  private func updateBackground() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.backgroundColor = tint.withAlphaComponent(0.14).cgColor
    }
  }
}

@MainActor
private final class AccessCallbackButton: NSButton {
  private let handler: () -> Void

  init(title: String, action: @escaping () -> Void) {
    self.handler = action
    super.init(frame: .zero)
    self.title = title
    self.target = self
    self.action = #selector(pressed)
  }

  required init?(coder: NSCoder) { nil }

  @objc private func pressed() {
    handler()
  }
}
