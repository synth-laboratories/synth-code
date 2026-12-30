import AppKit

extension ResearchGroup.Tint {
  var display: NotebookGroupTint {
    switch self {
    case .standard: .standard
    case .moss: .moss
    case .ocean: .ocean
    case .plum: .plum
    }
  }
  @MainActor var color: NSColor { display.color }
}

extension NotebookSidebarStyles {
  init?(scope: String, groups: [ResearchGroup]) {
    var choices = [String: NotebookGroupTint]()
    for group in groups where group.identity != nil { choices[group.key] = group.tint.display }
    self.init(scope: scope, tints: choices)
  }
}

@MainActor
private final class NotebookGroupList: NSView {
  override var isFlipped: Bool { true }
}

/// Editing metadata never changes a thread's active provider, access, or delivery state.
@MainActor
final class NotebookGroupEditor: NSView, NSTextFieldDelegate {
  typealias Entry = (key: String, title: String, state: String)
  private struct Row {
    let member: String
    let running: Bool
    let checkbox: NSButton
    let role: NSPopUpButton
  }

  private let name = NSTextField()
  private let summary = NSTextField(labelWithString: "")
  private let notes = NSTextField()
  private let allow = NSButton(checkboxWithTitle: "Allow future style proposals", target: nil, action: nil)
  private let list = NSScrollView()
  private let rows = NotebookGroupList()
  private let initial: ResearchGroup
  private let titles: Set<String>
  private var choices = [Row]()
  weak var save: NSButton? { didSet { update() } }
  override var isFlipped: Bool { true }

  init(group: ResearchGroup, entries: [Entry], model: String, others: [ResearchGroup]) {
    initial = group
    titles = Set(others.map { $0.name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() })
    super.init(frame: NSRect(x: 0, y: 0, width: 406, height: 326))
    name.frame = NSRect(x: 0, y: 0, width: 406, height: 25)
    name.stringValue = group.name
    name.placeholderString = "Group name"
    name.setAccessibilityLabel("Group name")
    name.delegate = self
    summary.frame = NSRect(x: 0, y: 32, width: 406, height: 18)
    summary.font = .systemFont(ofSize: 12, weight: .medium)
    list.frame = NSRect(x: 0, y: 55, width: 406, height: 111)
    list.drawsBackground = false
    list.hasVerticalScroller = true
    list.autohidesScrollers = true
    list.setAccessibilityLabel("Project threads")
    rows.frame = NSRect(x: 0, y: 0, width: 384, height: max(111, CGFloat(entries.count) * 35))
    list.documentView = rows
    for entry in entries { addThread(entry) }
    let label = NSTextField(labelWithString: "Shared instructions")
    label.frame = NSRect(x: 0, y: 175, width: 406, height: 18)
    label.font = .systemFont(ofSize: 12, weight: .medium)
    notes.frame = NSRect(x: 0, y: 197, width: 406, height: 58)
    notes.stringValue = group.instructions
    notes.setAccessibilityLabel("Shared instructions")
    notes.cell?.wraps = true
    notes.cell?.isScrollable = false
    notes.delegate = self
    let profile = NSTextField(labelWithString: "New threads · " + model)
    profile.frame = NSRect(x: 0, y: 266, width: 406, height: 19)
    profile.lineBreakMode = .byTruncatingTail
    profile.toolTip = profile.stringValue
    allow.frame = NSRect(x: 0, y: 295, width: 406, height: 22)
    allow.state = group.offers ? .on : .off
    for view in [name, summary, list, label, notes, profile, allow] as [NSView] { addSubview(view) }
    update()
  }
  required init?(coder: NSCoder) { nil }

  private func addThread(_ entry: Entry) {
    let y = CGFloat(choices.count) * 35
    let check = NSButton(checkboxWithTitle: entry.title, target: self, action: #selector(update))
    check.frame = NSRect(x: 0, y: y + 4, width: 187, height: 25)
    check.lineBreakMode = .byTruncatingTail
    check.toolTip = entry.title
    check.state = initial.members.contains(entry.key) ? .on : .off
    let role = NSPopUpButton(frame: NSRect(x: 190, y: y + 3, width: 114, height: 26), pullsDown: false)
    role.addItems(withTitles: ResearchGroup.Role.allCases.map(\.rawValue))
    role.selectItem(withTitle: (initial.roles?[entry.key] ?? .member).rawValue)
    role.setAccessibilityLabel(entry.title + " role")
    let status = NSTextField(labelWithString: entry.state == "Working" ? "Running" : entry.state)
    status.frame = NSRect(x: 305, y: y + 9, width: 75, height: 19)
    status.font = .systemFont(ofSize: 12, weight: .medium)
    status.alignment = .right
    status.textColor = .secondaryLabelColor
    rows.addSubview(check)
    rows.addSubview(role)
    rows.addSubview(status)
    choices.append(Row(member: entry.key, running: entry.state == "Working", checkbox: check, role: role))
  }

  func controlTextDidChange(_ notification: Notification) { update() }

  @objc private func update() {
    let group = edited
    let running = choices.filter { $0.running && $0.checkbox.state == .on }.count
    let count = group.members.count
    summary.stringValue = "\(count) \(count == 1 ? "thread" : "threads") · \(running) running"
    let duplicate = titles.contains(group.name.lowercased())
    if duplicate { summary.stringValue = "Group name already in use" }
    if name.stringValue.utf8.count > 80 { summary.stringValue = "Group name too long" }
    if notes.stringValue.utf8.count > 4096 { summary.stringValue = "Instructions too long" }
    for item in choices { item.role.isEnabled = item.checkbox.state == .on }
    save?.isEnabled = group.valid && !duplicate
  }

  var edited: ResearchGroup {
    var group = initial
    group.name = name.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    group.instructions = notes.stringValue
    group.offers = allow.state == .on
    for item in choices {
      let role = item.role.titleOfSelectedItem.flatMap(ResearchGroup.Role.init(rawValue:)) ?? .member
      group.assign(item.member, role: item.checkbox.state == .on ? role : nil)
    }
    return group
  }
}

@MainActor
final class NotebookGroupPreview: NSView {
  private let allow = NSButton(checkboxWithTitle: "Allow future style proposals", target: nil, action: nil)
  var offers: Bool { allow.state == .on }
  override var isFlipped: Bool { true }

  init(group: ResearchGroup, tint: ResearchGroup.Tint, members: [String]) {
    super.init(frame: NSRect(x: 0, y: 0, width: 402, height: 220))
    for (index, color) in [group.tint, tint].enumerated() {
      let x = CGFloat(index) * 206
      let text = (index == 0 ? "Current" : "Preview") + " · " + color.rawValue.capitalized
      let heading = NSTextField(labelWithString: text)
      heading.frame = NSRect(x: x, y: 0, width: 196, height: 20)
      heading.font = .systemFont(ofSize: 12, weight: .medium)
      heading.textColor = .secondaryLabelColor
      addSubview(heading)
      let title = NSTextField(labelWithString: "▸  " + group.name)
      title.frame = NSRect(x: x, y: 25, width: 196, height: 21)
      title.lineBreakMode = .byTruncatingTail
      title.font = .systemFont(ofSize: 14, weight: .semibold)
      title.textColor = color.color
      title.toolTip = group.name
      addSubview(title)
      var titles = Array(members.prefix(4))
      let remaining = group.members.count - titles.count
      if remaining > 0 { titles.append("+\(remaining) more") }
      for (row, name) in titles.enumerated() {
        let thread = NSTextField(labelWithString: name)
        thread.frame = NSRect(x: x + 17, y: 49 + CGFloat(row) * 21, width: 176, height: 20)
        thread.lineBreakMode = .byTruncatingTail
        thread.toolTip = name
        addSubview(thread)
      }
    }
    allow.frame = NSRect(x: 0, y: 163, width: 402, height: 22)
    allow.state = group.offers ? .on : .off
    addSubview(allow)
    let scope = NSTextField(labelWithString: "Review required · status and permissions unchanged")
    scope.frame = NSRect(x: 0, y: 191, width: 402, height: 20)
    scope.font = .systemFont(ofSize: 12)
    scope.textColor = .secondaryLabelColor
    addSubview(scope)
  }
  required init?(coder: NSCoder) { nil }
}

#if SYNTH_NOTEBOOK
/// Only the selected account and project can supply sidebar memberships.
@MainActor
final class NotebookGroupCache {
  fileprivate(set) var url: URL?
  fileprivate(set) var file = ResearchGroups()
  fileprivate var routes = [String: Destination]()
}

extension NotebookCodingHost {
  private var groupContext: (Destination, ResearchGroupStore)? {
    guard DraftKeeper.isAllowed, let run = codingRun, let route = codingThreadRoutes[run],
          !route.privateConversation else { return nil }
    let store = ResearchGroupStore(root: controller.service.owner, account: evidence.profile, project: route.workspace)
    return (route, store)
  }

  func refreshGroup(force: Bool = false) {
    let store = groupContext?.1
    if force || store?.url != groupCache.url {
      groupCache.url = store?.url
      groupCache.file = (try? store?.read()) ?? ResearchGroups()
    } else if groupCache.routes == codingThreadRoutes { return }
    groupCache.routes = codingThreadRoutes
    var byMember = [String: String]()
    if !groupCache.file.groups.isEmpty {
      for (id, destination) in codingThreadRoutes where !destination.privateConversation {
        byMember[destination.place] = id
      }
    }
    let styles = controller.workspace.layoutPreferences.sidebarStyles
    let scope = store?.url.deletingPathExtension().lastPathComponent ?? ""
    let items = groupCache.file.groups.map { group in
      let ids = Set(group.members.compactMap { byMember[$0] })
      let tint = styles?.tint(group.key, in: scope) ?? group.tint.display
      return NotebookProjectTree.ExperimentSection(key: group.key, name: group.name, tint: tint, members: ids)
    }
    controller.workspace.projectTree.showGroups(items)
  }

  func groupActions() -> [(String, String)] {
    guard let (route, store) = groupContext, desktop?.shows(route) == true else { return [] }
    if groupCache.url != store.url { refreshGroup(force: true) }
    var actions = [("New group…", "studio-group/new")]
    if let group = groupCache.file.containing(route.place) {
      if !group.instructions.isEmpty { actions.append(("Attach shared instructions", "studio-group/attach/" + group.key)) }
      if let reply = desktop?.latestGroupProposal, let tint = group.proposal(reply, requested: true) {
        let label = group.offers ? "Review proposed " + tint.rawValue + "…" : "Review style once…"
        actions.append((label, "studio-group/style/" + group.key))
      }
    }
    for group in groupCache.file.groups { actions.append((group.name + "…", "studio-group/edit/" + group.key)) }
    return actions
  }

  func groupCommand(_ action: String) {
    guard let desktop, desktop.window.attachedSheet == nil else { return }
    guard let (route, store) = groupContext, desktop.shows(route) else {
      desktop.say(DraftKeeper.isAllowed ? "No active project thread" : "History disabled")
      return
    }
    let file: ResearchGroups
    do { file = try store.read() }
    catch { desktop.say("Groups unavailable"); return }
    let parts = action.split(separator: "/")
    let key = parts.count == 3 ? String(parts[2]) : nil
    let existing = file.groups.first { $0.key == key }
    if key != nil && (existing == nil || store.url != groupCache.url || groupCache.file != file) {
      refreshGroup(force: true)
      desktop.say("Groups changed in another window")
      return
    }
    switch parts.dropFirst().first {
    case "attach":
      guard let group = existing, group.members.contains(route.place), !group.instructions.isEmpty else { return }
      if desktop.addToMessage("\n\n" + group.instructions, session: route) != .placed { desktop.say("Draft unavailable") }
    case "style":
      guard let group = existing, group.members.contains(route.place), let reply = desktop.latestGroupProposal,
            let color = group.proposal(reply, requested: true) else { desktop.say("Proposal unavailable"); return }
      previewStyle(color, reply: reply, group: group, route: route, store: store, file: file)
    case "new", "edit", nil:
      editGroup(existing, route: route, store: store, file: file)
    default: break
    }
  }

  private func editGroup(_ existing: ResearchGroup?, route: Destination, store: ResearchGroupStore, file: ResearchGroups) {
    guard let desktop else { return }
    guard existing != nil || file.groups.count < 32 else { desktop.say("Group limit reached"); return }
    let name = file.groups.isEmpty ? URL(fileURLWithPath: route.workspace).lastPathComponent : ""
    var group = existing ?? ResearchGroup(name: name)
    if existing == nil && file.containing(route.place) == nil { group.assign(route.place, role: .lead) }
    var candidates = [NotebookGroupEditor.Entry]()
    var seen = Set<String>()
    for (title, thread) in triageThreads where thread.workspace == route.workspace && !thread.privateConversation {
      let key = thread.place
      guard seen.insert(key).inserted, file.containing(key).map({ $0.key == group.key }) ?? true else { continue }
      let link = controller.workspace.projectTree.link(Self.threadKey(for: thread))
      candidates.append((key, title, link?.state ?? ""))
    }
    let members = candidates.filter { group.members.contains($0.key) }
    let others = candidates.filter { !group.members.contains($0.key) }
    let editor = NotebookGroupEditor(group: group, entries: Array((members + others).prefix(128)),
                                     model: desktop.projectModelLabel, others: file.groups.filter { $0.key != group.key })
    let alert = NSAlert()
    alert.messageText = "Group experiments"
    alert.accessoryView = editor
    editor.save = alert.addButton(withTitle: "Save group")
    alert.addButton(withTitle: "Cancel")
    if existing != nil { alert.addButton(withTitle: "Ungroup…") }
    alert.beginSheetModal(for: desktop.window) { [weak self] answer in
      guard let self, self.groupContext?.1.url == store.url, self.desktop?.shows(route) == true else { return }
      if answer == .alertFirstButtonReturn {
        self.saveGroup(editor.edited, replacing: existing, in: store, file: file)
      } else if answer == .alertThirdButtonReturn, let existing {
        self.confirmUngroup(existing, route: route, store: store, file: file)
      }
    }
  }

  private func confirmUngroup(_ group: ResearchGroup, route: Destination, store: ResearchGroupStore, file: ResearchGroups) {
    guard let desktop else { return }
    let alert = NSAlert()
    alert.messageText = "Ungroup " + group.name + "?"
    alert.informativeText = "Group settings and shared instructions will be removed. Threads and drafts stay in place."
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Ungroup")
    alert.beginSheetModal(for: desktop.window) { [weak self] answer in
      guard answer == .alertSecondButtonReturn, self?.desktop?.shows(route) == true else { return }
      self?.saveGroup(nil, replacing: group, in: store, file: file)
    }
  }

  private func saveGroup(_ group: ResearchGroup?, replacing previous: ResearchGroup?,
                         in store: ResearchGroupStore, file: ResearchGroups) {
    guard groupContext?.1.url == store.url else { return }
    defer { refreshGroup(force: true) }
    do {
      let next = try file.replacing(previous, with: group)
      try store.save(next, replacing: file)
    } catch EvidenceError.conflict { desktop?.say("Groups changed in another window") }
    catch EvidenceError.capacity { desktop?.say("Group name or membership unavailable") }
    catch { desktop?.say("Group unsaved") }
  }

  private func previewStyle(_ offer: ResearchGroup.Tint, reply: String, group: ResearchGroup, route: Destination,
                            store: ResearchGroupStore, file: ResearchGroups) {
    guard let desktop else { return }
    let members = triageThreads.filter { group.members.contains($0.1.place) }.map { $0.0 }
    let preview = NotebookGroupPreview(group: group, tint: offer, members: members)
    let alert = NSAlert()
    alert.messageText = "Proposed sidebar style"
    alert.informativeText = "Proposed by Synth · " + group.name + " only"
    alert.accessoryView = preview
    alert.addButton(withTitle: "Cancel")
    alert.addButton(withTitle: "Apply style")
    alert.beginSheetModal(for: desktop.window) { [weak self, weak desktop] result in
      guard let self, let desktop, result == .alertSecondButtonReturn, desktop.shows(route) else { return }
      guard desktop.latestGroupProposal == reply else { desktop.say("Proposal changed"); return }
      var changed = group
      changed.tint = offer
      changed.offers = preview.offers
      self.saveGroup(changed, replacing: group, in: store, file: file)
    }
  }
}
#endif
