import AppKit

/// Visual settings only. Access grants and thread content stay in their own stores.
struct NotebookDeskLayout: Equatable, Codable {
  enum Focus: String, CaseIterable, Codable {
    case transcript = "Transcript", inspector = "Inspector", documents = "Document tabs"
  }

  enum Status: String, CaseIterable, Codable {
    case hidden = "Hidden", minimal = "Minimal", detailed = "Detailed"
  }

  var focus = Focus.transcript
  var status = Status.hidden
  var foldIdle = false
  var evidenceOnSelection = false

  func statusLine(runtime: String, unread: Int, project: String?) -> String? {
    guard status != .hidden else { return nil }
    let evidence = unread > 0 ? "\(unread) unread" : nil
    let detail = status == .detailed ? project : nil
    return [runtime, evidence, detail].compactMap { $0 }.joined(separator: "    ·    ")
  }
}

enum NotebookGroupTint: String, Codable {
  case standard, moss, ocean, plum

  /// The folder symbol and its title share this ink in the sidebar and the style preview.
  @MainActor var color: NSColor {
    switch self {
    case .standard: NotebookWorkspace.quiet
    case .moss: Self.ink(light: 0x27613A, dark: 0x8BD8A3)
    case .ocean: Self.ink(light: 0x1B5883, dark: 0x91CFFC)
    case .plum: Self.ink(light: 0x654C8C, dark: 0xC9B6FA)
    }
  }

  private static func ink(light: UInt32, dark: UInt32) -> NSColor {
    NSColor(name: nil) { appearance in
      let night = appearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
      return NotebookPalette.color(night ? dark : light)
    }
  }
}

/// A saved style is a tint for an existing group identity. It cannot recreate a group,
/// grant future proposals, move threads, or copy instructions into another project.
struct NotebookSidebarStyles: Codable, Equatable {
  let scope: String
  let tints: [String: NotebookGroupTint]

  init?(scope: String, tints: [String: NotebookGroupTint]) {
    self.scope = scope
    self.tints = tints
    guard valid else { return nil }
  }

  var valid: Bool {
    scope.utf8.count == 64 && scope.utf8.allSatisfy { "0123456789abcdef".utf8.contains($0) }
      && (1...32).contains(tints.count) && tints.keys.allSatisfy { UUID(uuidString: $0) != nil }
  }

  func tint(_ key: String, in project: String) -> NotebookGroupTint? {
    scope == project ? tints[key] : nil
  }
}

struct NotebookWorkspacePreset: Codable, Equatable {
  static let key = "synth.notebook.workspace-preset.v1"
  let name: String
  let appearance: NotebookAppearance
  let layout: NotebookLayoutPreferences
  let forNewThreads: Bool
  let styles: NotebookSidebarStyles?

  var valid: Bool {
    NotebookPalette.validName(name) && appearance.valid && layout == NotebookLayoutPreferences.clamped(layout)
      && layout.overrideAppearance == nil && layout.sidebarStyles == nil && styles?.valid != false
  }

  var template: NotebookLayoutPreferences {
    var applied = layout
    applied.overrideAppearance = appearance
    applied.sidebarStyles = styles
    return applied
  }

  init(name: String, appearance: NotebookAppearance, layout: NotebookLayoutPreferences,
       forNewThreads: Bool, styles: NotebookSidebarStyles?) {
    self.name = name
    self.appearance = appearance
    var shape = NotebookLayoutPreferences.clamped(layout)
    shape.overrideAppearance = nil
    shape.sidebarStyles = nil
    self.layout = shape
    self.forNewThreads = forNewThreads
    self.styles = styles
  }

  static func read(_ store: NotebookPreferences) -> Self? {
    guard let data = store.data(forKey: key), data.count <= 16384,
          let saved = try? JSONDecoder().decode(Self.self, from: data), saved.valid else { return nil }
    return saved
  }

  func save(to store: NotebookPreferences) -> Bool {
    guard valid, let data = try? JSONEncoder().encode(self), data.count <= 16384 else { return false }
    store.set(data, forKey: Self.key)
    return store.data(forKey: Self.key) == data
  }
}

@MainActor
final class NotebookDeskPanel: NSView {
  private let focus = NSPopUpButton()
  private let status = NSPopUpButton()
  let remember = NSButton(checkboxWithTitle: "Remember layout by thread", target: nil, action: nil)
  private let evidence = NSButton(checkboxWithTitle: "Open evidence on selection", target: nil, action: nil)
  private let idle = NSButton(checkboxWithTitle: "Fold idle experiments", target: nil, action: nil)

  init(_ options: NotebookDeskLayout, remembering: Bool) {
    super.init(frame: NSRect(x: 0, y: 0, width: 330, height: 180))
    focus.addItems(withTitles: NotebookDeskLayout.Focus.allCases.map(\.rawValue))
    focus.selectItem(withTitle: options.focus.rawValue)
    status.addItems(withTitles: NotebookDeskLayout.Status.allCases.map(\.rawValue))
    status.selectItem(withTitle: options.status.rawValue)
    for (name, control, y) in [("Layout", focus, 148), ("Status bar", status, 2)] {
      let label = NSTextField(labelWithString: name)
      label.frame = NSRect(x: 1, y: CGFloat(y + 4), width: 115, height: 22)
      control.frame = NSRect(x: 123, y: CGFloat(y), width: 207, height: 28)
      control.setAccessibilityLabel(name)
      addSubview(label)
      addSubview(control)
    }
    for (item, checked, y) in [(remember, remembering, 112), (evidence, options.evidenceOnSelection, 78),
                               (idle, options.foldIdle, 44)] {
      item.state = checked ? .on : .off
      item.frame = NSRect(x: 0, y: CGFloat(y), width: 330, height: 24)
      addSubview(item)
    }
  }
  required init?(coder: NSCoder) { nil }

  var options: NotebookDeskLayout {
    NotebookDeskLayout(focus: .init(rawValue: focus.titleOfSelectedItem ?? "") ?? .transcript,
                       status: .init(rawValue: status.titleOfSelectedItem ?? "") ?? .hidden,
                       foldIdle: idle.state == .on, evidenceOnSelection: evidence.state == .on)
  }
}

@MainActor
final class NotebookPresetPanel: NSView, NSTextFieldDelegate {
  let name = NSTextField()
  let defaultForNew = NSButton(checkboxWithTitle: "Default for new research threads", target: nil, action: nil)
  let includeStyles = NSButton(checkboxWithTitle: "Include sidebar styles", target: nil, action: nil)
  weak var save: NSButton?

  init(previous: NotebookWorkspacePreset?, appearance: NotebookAppearance,
       layout: NotebookDeskLayout, hasStyles: Bool) {
    super.init(frame: NSRect(x: 0, y: 0, width: 344, height: 180))
    name.stringValue = previous?.name ?? "Research desk"
    name.setAccessibilityLabel("Preset name")
    name.delegate = self
    name.frame = NSRect(x: 0, y: 148, width: 344, height: 28)
    let description = [appearance.palette.name, appearance.mode.rawValue, "\(appearance.reading.prose) px",
                       layout.focus.rawValue].joined(separator: " · ")
    let summary = NSTextField(wrappingLabelWithString: description)
    summary.frame = NSRect(x: 0, y: 98, width: 344, height: 42)
    defaultForNew.frame = NSRect(x: 0, y: 72, width: 344, height: 24)
    defaultForNew.state = previous?.forNewThreads == true ? .on : .off
    includeStyles.isHidden = !hasStyles
    includeStyles.frame = NSRect(x: 0, y: 40, width: 344, height: 24)
    let privacy = NSTextField(labelWithString: "Permissions and credentials excluded")
    privacy.textColor = NotebookWorkspace.quiet
    privacy.frame = NSRect(x: 0, y: 2, width: 344, height: 22)
    for view in [name, summary, defaultForNew, includeStyles, privacy] as [NSView] { addSubview(view) }
  }
  required init?(coder: NSCoder) { nil }
  func controlTextDidChange(_ notification: Notification) { save?.isEnabled = NotebookPalette.validName(name.stringValue) }
}

@MainActor
extension NotebookWorkspace {
  func applyStudioLayout(_ value: NotebookLayoutPreferences) {
    let next = NotebookLayoutPreferences.clamped(value)
    powerState.layoutPrefs = next
    projectTree.setIdleFolding(next.desk?.foldIdle == true)
    chrome.layoutChanged()
    state.sidebarHidden = next.sidebarCollapsed
    treeOverlayRequested = false
    state.splitFraction = next.splitRatio
    needsSplitApply = true
    needsLayout = true
  }

  static var rememberThreadsKey: String { "synth.notebook.remember-layout.v1" }

  func followThreadLayout(_ profile: String) {
    let thread = NotebookLayoutMetrics.sanitizeProfileKey(profile)
    powerState.layoutThread = thread
    let key = powerState.rememberThreads ? thread : "default"
    guard key != powerState.layoutProfileKey else { return }
    setLayoutProfile(key)
    if key != "default", defaults.data(forKey: layoutPreferencesKey) == nil {
      let initial: NotebookLayoutPreferences
      if let preset = NotebookWorkspacePreset.read(defaults), preset.forNewThreads {
        initial = preset.template
      } else if let shared = defaults.data(forKey: "synth.notebook.layout.v1.default"),
                let baseline = try? JSONDecoder().decode(NotebookLayoutPreferences.self, from: shared) {
        initial = baseline
      } else { initial = layoutPreferences }
      applyStudioLayout(initial)
      // Only the first visit inherits a template. Further changes leave existing desks alone.
      saveLayoutPreferences()
    } else { applyStudioLayout(layoutPreferences) }
    if let desk = layoutPreferences.desk, project != nil {
      setMode(desk.focus == .documents ? .split : .agents)
    }
  }

  func setDeskOptions(_ options: NotebookDeskLayout, remember: Bool) {
    var layout = layoutPreferences
    if remember != powerState.rememberThreads {
      let setting = remember ? "thread" : "shared"
      defaults.set(setting, forKey: Self.rememberThreadsKey)
      guard defaults.string(forKey: Self.rememberThreadsKey) == setting else {
        showNotice("Layout unsaved")
        return
      }
      powerState.rememberThreads = remember
      let desired = remember ? powerState.layoutThread : "default"
      setLayoutProfile(desired)
      if remember, defaults.data(forKey: layoutPreferencesKey) != nil { layout = layoutPreferences }
    }
    layout.desk = options
    installDesk(layout)
  }

  func installDesk(_ layout: NotebookLayoutPreferences) {
    applyStudioLayout(layout)
    saveLayoutPreferences()
    guard let desk = layout.desk else { return }
    if desk.focus != .documents || project != nil { setMode(desk.focus == .documents ? .split : .agents) }
    chrome.openSelection?(desk.focus == .inspector)
  }
}

extension NotebookWorkspace {
  func inspectorPresentation(width: CGFloat, rail: CGFloat) -> (wide: Bool, experiment: Bool, full: Bool, width: CGFloat) {
    let standard = inspectorPanelWidth(for: width)
    #if SYNTH_NOTEBOOK
    let run = inspectorVisible ? inspectorView as? NotebookRunInspector : nil
    let compute = inspectorVisible ? inspectorView as? NotebookComputeInspector : nil
    let visibleRail = treeEnabled && state.sidebarHidden != true ? rail : 0
    if run != nil || compute != nil {
      let compact = width < 1100
      run?.isCompact = compact
      compute?.isCompact = compact
      return (true, true, compact, NotebookStudioScale.runWidth(width, rail: visibleRail))
    }
    if inspectorVisible, inspectorView is NotebookEvidenceInspector {
      if width <= NotebookLayoutMetrics.compactWindowBreakpoint { return (true, false, true, width) }
      let fitted = min(590, max(0, width - visibleRail - 386))
      let customized = layoutPreferences.hasCustomInspectorWidth || state.inspectorFraction != nil
      return (true, false, false, customized ? standard : fitted)
    }
    #endif
    return (false, false, false, standard)
  }
}
