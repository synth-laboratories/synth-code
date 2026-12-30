import AppKit
import WebKit

// MARK: - Models

private struct ChautauquaStore: Decodable { let workflows: [String: ChautauquaWorkflow] }
private struct ChautauquaWorkflow: Decodable {
  let workflowId: String, title: String, template: String?, projectId: String?, updatedAt: String?
  let stages: [String: ChautauquaStage]
}
private struct ChautauquaBinding: Decodable {
  struct Live: Decodable { let drifted: Bool?; let error: String?; let lockState: String? }
  let file: String?, target: String?, live: Live?
}
private struct ChautauquaAttempt: Decodable { let actor: String?, verdictNote: String?, evidenceRef: String? }
private struct ChautauquaStage: Decodable {
  let stageId: String, kind: String?, label: String?, state: String, dependsOn: [String]?
  let staleReason: String?, lastObjection: String?, verdict: String?, binding: ChautauquaBinding?, attempts: [ChautauquaAttempt]?
  var displayLabel: String { Self.clean(label) ?? humanLabel(stageId) }
  var summaryNote: String? {
    if let s = Self.clean(lastObjection) ?? Self.clean(staleReason) ?? Self.clean(binding?.live?.error) { return s }
    let target = Self.clean(binding?.target) ?? Self.clean(binding?.file)
    if binding?.live?.drifted == true, let target { return "Drifted · \(target)" }
    if let last = attempts?.last, let s = Self.clean(last.verdictNote) ?? Self.clean(last.evidenceRef) ?? Self.clean(last.actor) { return s }
    if let target { return binding?.live?.lockState == "locked_current" ? "\(target) · locked" : target }
    return Self.clean(verdict)
  }
  private static func clean(_ raw: String?) -> String? {
    (raw?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
  }
}

private struct DoppioToolConfig: Decodable {
  let binaryPath: String?, executionMode: String?, sshHost: String?, remoteBinaryPath: String?
}
private struct DoppioReceipt: Decodable {
  let receiptId: String?, projectId: String?, name: String?, verdict: String, recordedAt: String?
  /// The receipt is of the checker this version names, and not of another program.
  let pinnedMatch: Bool?
}
private struct DoppioReceiptStore: Decodable { let receipts: [DoppioReceipt] }
struct DoppioStatusSummary { let badge: String, detail: String?, tone: StateTone }

private enum ChautauquaStageOrder {
  private static let order = [
    "question_scope", "novelty_review", "nl_argument", "statement_lock", "independent_referee",
    "lean_formalize", "temper_swarm", "offline_verify", "doppio_verify", "correspondence_audit",
    "economic_review", "math_review", "experiment_design", "destructive_control", "experiment_run",
    "numerical_audit", "manuscript_writeup", "teaching_transfer", "final_prior_art",
    "privacy_redaction", "package_archive", "human_release_signoff",
  ]
  private static let rankByKind = Dictionary(uniqueKeysWithValues: order.enumerated().map { ($1, $0) })

  static func sort(_ stages: [String: ChautauquaStage]) -> [ChautauquaStage] {
    var inDegree = [String: Int](), children = [String: [String]]()
    for (id, stage) in stages {
      let deps = Set((stage.dependsOn ?? []).filter { stages[$0] != nil })
      inDegree[id] = deps.count
      for dep in deps { children[dep, default: []].append(id) }
    }
    func less(_ a: String, _ b: String) -> Bool {
      let pa = rankByKind[stages[a]?.kind ?? a] ?? order.count, pb = rankByKind[stages[b]?.kind ?? b] ?? order.count
      return pa == pb ? a < b : pa < pb
    }
    var ready = inDegree.filter { $0.value == 0 }.map(\.key).sorted(by: less)
    var out = [ChautauquaStage](), seen = Set<String>()
    while !ready.isEmpty {
      let id = ready.removeFirst()
      guard seen.insert(id).inserted, let stage = stages[id] else { continue }
      out.append(stage)
      for next in children[id] ?? [] {
        inDegree[next, default: 0] -= 1
        if inDegree[next] == 0 { ready.append(next); ready.sort(by: less) }
      }
    }
    return out + stages.keys.filter { !seen.contains($0) }.sorted(by: less).compactMap { stages[$0] }
  }

}

// MARK: - Store & File Discovery

enum ChautauquaLoader {
  fileprivate enum LoadResult { case missing, failed(String), loaded([ChautauquaWorkflow]) }
  private struct FolderMeta: Decodable { struct Source: Decodable { let path: String? }; let id: String?; let source: Source? }
  private struct ProjectManifest: Decodable { let projectId: String? }

  static func defaultOwnerDir() -> URL {
    FileManager.default.homeDirectoryForCurrentUser.resolvingSymlinksInPath()
      .appendingPathComponent("Library/Application Support/Synth Code/notebook-profile", isDirectory: true)
  }
  static func canonical(_ path: String) -> String { URL(fileURLWithPath: path).resolvingSymlinksInPath().standardizedFileURL.path }
  static func relativePath(_ file: URL, to workspacePath: String?) -> String {
    guard let workspacePath, !workspacePath.isEmpty else { return file.lastPathComponent }
    let root = canonical(workspacePath), prefix = root.hasSuffix("/") ? root : root + "/"
    return file.path.hasPrefix(prefix) ? String(file.path.dropFirst(prefix.count)) : file.lastPathComponent
  }

  fileprivate static func loadWorkflows(ownerDir: URL, workspacePath: String?, projectID: String?) -> LoadResult {
    let url = ownerDir.appendingPathComponent("workflow-dags.json", isDirectory: false)
    guard FileManager.default.fileExists(atPath: url.path) else { return .missing }
    let data: Data
    do { data = try Data(contentsOf: url) } catch { return .failed("workflow-dags.json: \(error.localizedDescription)") }
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let store: ChautauquaStore
    do { store = try decoder.decode(ChautauquaStore.self, from: data) }
    catch { return .failed("Invalid workflow-dags.json: \(error.localizedDescription)") }
    let all = store.workflows.values.sorted {
      ($0.updatedAt ?? "") == ($1.updatedAt ?? "") ? $0.workflowId < $1.workflowId : ($0.updatedAt ?? "") > ($1.updatedAt ?? "")
    }
    guard let workspacePath, !workspacePath.isEmpty else { return .missing }
    let ids = projectID.map { Set([$0]) }
      ?? matchingProjectIDs(ownerDir: ownerDir, workspacePath: workspacePath, decoder: decoder)
    return .loaded(all.filter { $0.projectId.map(ids.contains) ?? false })
  }

  static func loadDoppioStatus(ownerDir: URL, workspacePath: String?, projectID: String? = nil) -> DoppioStatusSummary {
    let decoder = JSONDecoder(); decoder.keyDecodingStrategy = .convertFromSnakeCase
    let toolURL = ownerDir.appendingPathComponent("doppio-tool.json", isDirectory: false)
    let tool = (try? Data(contentsOf: toolURL)).flatMap { try? decoder.decode(DoppioToolConfig.self, from: $0) }
    let receiptsURL = ownerDir.appendingPathComponent("chautauqua-doppio.json", isDirectory: false)
    let allReceipts = ((try? Data(contentsOf: receiptsURL)).flatMap { try? decoder.decode(DoppioReceiptStore.self, from: $0) })?.receipts ?? []
    let scoped: [DoppioReceipt]
    if let projectID {
      scoped = allReceipts.filter { $0.projectId == projectID }
    } else if let workspacePath, !workspacePath.isEmpty {
      let ids = matchingProjectIDs(ownerDir: ownerDir, workspacePath: workspacePath, decoder: decoder)
      scoped = allReceipts.filter { $0.projectId.map(ids.contains) ?? false }
    } else {
      scoped = allReceipts
    }
    if let latest = scoped.max(by: { ($0.recordedAt ?? "") < ($1.recordedAt ?? "") }) {
      let cleanName = latest.name?.trimmingCharacters(in: .whitespacesAndNewlines)
      let target = (cleanName?.isEmpty == false) ? cleanName : nil
      switch latest.verdict {
      case "accepted" where latest.pinnedMatch != true:
        return DoppioStatusSummary(badge: "Doppio · Another checker", detail: target, tone: .warn)
      case "accepted_by_another_binary":
        return DoppioStatusSummary(badge: "Doppio · Another checker", detail: target, tone: .warn)
      case "accepted":
        return DoppioStatusSummary(badge: workspacePath == nil ? "Doppio · Verified" : "Doppio · Last accepted", detail: target, tone: .ok)
      case "rejected", "empty_export", "binary_hash_mismatch":
        let reason = ["empty_export": "Nothing was exported", "binary_hash_mismatch": "Another program than Doppio"][latest.verdict]
        return DoppioStatusSummary(badge: "Doppio · Rejected", detail: [target, reason].compactMap { $0 }.joined(separator: " · "), tone: .err)
      default:
        return DoppioStatusSummary(badge: "Doppio · Attention", detail: target, tone: .warn)
      }
    }
    let hasBinary = tool?.binaryPath.map { !$0.isEmpty && FileManager.default.fileExists(atPath: $0) } ?? false
    let hasRemote = (tool?.sshHost?.isEmpty == false) && (tool?.remoteBinaryPath?.isEmpty == false)
    if hasBinary || hasRemote {
      let places = ["native_x86_64": "On this Mac", "docker_amd64": "In Docker", "remote_ssh": "On another computer", "custom_runner": "Own runner"]
      let detail = tool?.executionMode.flatMap { places[$0] }
      return DoppioStatusSummary(badge: "Doppio · Ready", detail: detail, tone: .accent)
    }
    if tool != nil {
      return DoppioStatusSummary(badge: "Doppio · Unavailable", detail: nil, tone: .warn)
    }
    return DoppioStatusSummary(badge: "Doppio · Unconfigured", detail: nil, tone: .muted)
  }

  private static func matchingProjectIDs(ownerDir: URL, workspacePath: String, decoder: JSONDecoder) -> Set<String> {
    let target = canonical(workspacePath); var ids = Set<String>()
    let manifest = URL(fileURLWithPath: target).appendingPathComponent(".synth-notebook/project.json")
    if let data = try? Data(contentsOf: manifest), let id = (try? decoder.decode(ProjectManifest.self, from: data))?.projectId { ids.insert(id) }
    let entries = (try? FileManager.default.contentsOfDirectory(at: ownerDir, includingPropertiesForKeys: nil, options: [.skipsHiddenFiles])) ?? []
    for entry in entries where entry.pathExtension == "json" && (entry.lastPathComponent.hasPrefix("folder-") || entry.lastPathComponent.hasPrefix("notes-")) {
      guard let data = try? Data(contentsOf: entry), let meta = try? decoder.decode(FolderMeta.self, from: data),
            let id = meta.id, let path = meta.source?.path, canonical(path) == target else { continue }
      ids.insert(id)
    }
    return ids
  }

  static func scanPrismFiles(workspacePath: String?) -> [URL] {
    guard let workspacePath, !workspacePath.isEmpty else { return [] }
    let root = URL(fileURLWithPath: canonical(workspacePath), isDirectory: true), fm = FileManager.default
    var isDir: ObjCBool = false
    guard fm.fileExists(atPath: root.path, isDirectory: &isDir), isDir.boolValue else { return [] }
    let allowed: Set<String> = ["tex", "md", "lean"]
    let skipped: Set<String> = [".git", "node_modules", ".venv", "target", "scratch", "__pycache__", "build", "dist"]
    let keys: [URLResourceKey] = [.isDirectoryKey, .isSymbolicLinkKey, .isRegularFileKey]
    var found = [URL]()
    func walk(_ dir: URL, depth: Int) {
      guard found.count < 200,
            let entries = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: keys, options: [.skipsHiddenFiles]) else { return }
      for entry in entries.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }) {
        guard let v = try? entry.resourceValues(forKeys: Set(keys)), v.isSymbolicLink != true else { continue }
        let name = entry.lastPathComponent
        if v.isDirectory == true {
          if depth < 2 && !skipped.contains(name) && !name.hasPrefix("tmp") && !name.hasPrefix("scratch") { walk(entry, depth: depth + 1) }
        } else if v.isRegularFile == true, allowed.contains(entry.pathExtension.lowercased()) { found.append(entry) }
      }
    }
    walk(root, depth: 0)
    func rank(_ url: URL) -> (Int, String) {
      let name = url.lastPathComponent, ext = url.pathExtension.lowercased(), rel = relativePath(url, to: root.path)
      switch (name, ext) {
      case ("main.tex", _): return (0, rel); case (_, "tex"): return (1, rel)
      case ("README.md", _): return (2, rel); case ("VERIFICATION.md", _): return (3, rel)
      case ("Solution.lean", _): return (4, rel); case (_, "lean"): return (5, rel); default: return (6, rel)
      }
    }
    return Array(found.sorted { rank($0) < rank($1) }.prefix(40))
  }
}

// MARK: - DAG Views

private final class FlippedDocumentView: NSView { override var isFlipped: Bool { true } }

@MainActor private func makeLabel(_ text: String, size: CGFloat, weight: NSFont.Weight = .regular, color: NSColor) -> NSTextField {
  let f = NSTextField(labelWithString: text)
  f.font = .systemFont(ofSize: size, weight: weight); f.textColor = color
  f.lineBreakMode = .byTruncatingTail; f.maximumNumberOfLines = 1
  f.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
  return f
}
@MainActor private func makePill(_ text: String, tone: StateTone) -> NSTextField {
  let f = makeLabel(" \(text) ", size: 10.5, weight: .medium, color: tone.color)
  f.wantsLayer = true; f.layer?.cornerRadius = 4; f.layer?.backgroundColor = tone.color.withAlphaComponent(0.14).cgColor
  f.setContentHuggingPriority(.required, for: .horizontal); f.setContentCompressionResistancePriority(.required, for: .horizontal)
  return f
}
@MainActor private func makeStack(_ views: [NSView], axis: NSUserInterfaceLayoutOrientation, spacing: CGFloat,
                                  align: NSLayoutConstraint.Attribute = .leading) -> NSStackView {
  let s = NSStackView(views: views); s.orientation = axis; s.alignment = align; s.spacing = spacing
  s.translatesAutoresizingMaskIntoConstraints = false; return s
}
@MainActor private func pin(_ view: NSView, to parent: NSView, top: NSLayoutYAxisAnchor? = nil) {
  NSLayoutConstraint.activate([
    view.topAnchor.constraint(equalTo: top ?? parent.topAnchor), view.leadingAnchor.constraint(equalTo: parent.leadingAnchor),
    view.trailingAnchor.constraint(equalTo: parent.trailingAnchor), view.bottomAnchor.constraint(equalTo: parent.bottomAnchor),
  ])
}

@MainActor
private final class StageRowView: NSView {
  private let hasPrev: Bool, hasNext: Bool, tone: StateTone
  private let iconView = NSImageView(), pillField: NSTextField

  init(workflow: ChautauquaWorkflow, stage: ChautauquaStage, hasPrev: Bool, hasNext: Bool,
       review: ((String?) -> Void)?) {
    self.hasPrev = hasPrev; self.hasNext = hasNext
    let waiting = (stage.dependsOn ?? []).filter { id in
      guard let dep = workflow.stages[id] else { return true }
      return dep.state != "passed" && dep.state != "skipped"
    }
    let state = stage.state == "pending" && waiting.isEmpty ? "ready" : stage.state
    let (symbol, pillText, tone) = Self.presentation(for: state)
    self.tone = tone; pillField = makePill(pillText, tone: tone)
    super.init(frame: .zero); translatesAutoresizingMaskIntoConstraints = false
    iconView.image = NSImage(systemSymbolName: symbol, accessibilityDescription: pillText)?
      .withSymbolConfiguration(.init(pointSize: 12, weight: .medium))
    iconView.contentTintColor = tone.color; iconView.translatesAutoresizingMaskIntoConstraints = false
    let words = stage.displayLabel + " · " + pillText
    let blockers = waiting.map { workflow.stages[$0]?.displayLabel ?? humanLabel($0) }.joined(separator: ", ")
    let note = [words, blockers.isEmpty ? nil : "Waiting on " + blockers, stage.summaryNote].compactMap { $0 }.joined(separator: "\n")
    let ink = state == "pending" ? WorkspaceType.muted : WorkspaceType.body
    let name: NSView
    if let review {
      let open = Button(stage.displayLabel) { review(stage.stageId) }
      open.isBordered = false
      open.alignment = .left
      open.cell?.lineBreakMode = .byTruncatingTail
      open.font = .systemFont(ofSize: 13, weight: state == "ready" ? .semibold : .regular)
      open.contentTintColor = state == "ready" ? StateTone.accent.color : ink
      open.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
      open.setAccessibilityIdentifier("chautauqua.stage." + workflow.workflowId + "." + stage.stageId)
      open.setAccessibilityLabel(words)
      open.setAccessibilityHelp(note)
      name = open
    } else {
      name = makeLabel(stage.displayLabel, size: 13, weight: .medium, color: ink)
    }
    name.toolTip = note
    let columns: [NSView] = state == "pending" ? [name] : [name, pillField]
    let header = makeStack(columns, axis: .horizontal, spacing: 6, align: .centerY)
    let col = makeStack([header], axis: .vertical, spacing: 2)
    if let note = stage.summaryNote {
      let noteField = makeLabel(note, size: 11, color: WorkspaceType.muted); noteField.toolTip = note
      col.addArrangedSubview(noteField); noteField.widthAnchor.constraint(lessThanOrEqualTo: col.widthAnchor).isActive = true
    }
    addSubview(iconView); addSubview(col)
    NSLayoutConstraint.activate([
      iconView.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 10), iconView.topAnchor.constraint(equalTo: topAnchor, constant: 8),
      iconView.widthAnchor.constraint(equalToConstant: 14), iconView.heightAnchor.constraint(equalToConstant: 14),
      col.leadingAnchor.constraint(equalTo: iconView.trailingAnchor, constant: 8), col.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -10),
      col.topAnchor.constraint(equalTo: topAnchor, constant: 5), col.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -6),
      header.widthAnchor.constraint(equalTo: col.widthAnchor),
    ])
  }
  @available(*, unavailable) required init?(coder: NSCoder) { fatalError("Use init(stage:hasPrev:hasNext:)") }

  override func draw(_ dirtyRect: NSRect) {
    super.draw(dirtyRect)
    guard hasPrev || hasNext else { return }
    let x = floor(iconView.frame.midX) + 0.5; WorkspaceType.edge.withAlphaComponent(0.35).setStroke()
    let path = NSBezierPath(); path.lineWidth = 1
    if hasPrev { path.move(to: NSPoint(x: x, y: 0)); path.line(to: NSPoint(x: x, y: iconView.frame.minY - 2)) }
    if hasNext { path.move(to: NSPoint(x: x, y: iconView.frame.maxY + 2)); path.line(to: NSPoint(x: x, y: bounds.height)) }
    path.stroke()
  }
  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    effectiveAppearance.performAsCurrentDrawingAppearance { pillField.layer?.backgroundColor = tone.color.withAlphaComponent(0.14).cgColor }
    needsDisplay = true
  }
  private static func presentation(for state: String) -> (String, String, StateTone) {
    let states: [String: (String, String, StateTone)] = [
      "ready": ("arrow.right.circle", "Ready", .accent),
      "passed": ("checkmark.circle.fill", "Passed", .ok), "skipped": ("forward.end", "Skipped", .muted),
      "in_progress": ("arrow.triangle.2.circlepath", "In progress", .accent), "running": ("arrow.triangle.2.circlepath", "In progress", .accent),
      "blocked": ("exclamationmark.triangle.fill", "Blocked", .warn), "failed": ("exclamationmark.triangle.fill", "Failed", .err),
      "stale": ("exclamationmark.triangle.fill", "Stale", .warn),
    ]
    return states[state] ?? ("circle", "Pending", .muted)
  }
}

@MainActor
private final class DoppioStatusStripView: NSView {
  private let badge: NSTextField, tone: StateTone
  init(status: DoppioStatusSummary) {
    self.tone = status.tone; self.badge = makePill(status.badge, tone: status.tone)
    super.init(frame: .zero); translatesAutoresizingMaskIntoConstraints = false
    wantsLayer = true; layer?.cornerRadius = 7; layer?.borderWidth = 1
    identifier = NSUserInterfaceItemIdentifier("chautauqua.doppio.status")
    setAccessibilityIdentifier("chautauqua.doppio.status")
    var items: [NSView] = [badge]
    if let detail = status.detail, !detail.isEmpty {
      let detailField = makeLabel(detail, size: 11, color: WorkspaceType.muted)
      detailField.toolTip = detail
      items.append(detailField)
    }
    let row = makeStack(items, axis: .horizontal, spacing: 6, align: .centerY)
    addSubview(row)
    NSLayoutConstraint.activate([
      row.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 8),
      row.trailingAnchor.constraint(lessThanOrEqualTo: trailingAnchor, constant: -8),
      row.topAnchor.constraint(equalTo: topAnchor, constant: 6),
      row.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -6),
    ])
    applyAppearance()
  }
  @available(*, unavailable) required init?(coder: NSCoder) { fatalError("Use init(status:)") }
  override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); applyAppearance() }
  private func applyAppearance() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.borderColor = WorkspaceType.edge.withAlphaComponent(0.35).cgColor
      layer?.backgroundColor = NSColor.textBackgroundColor.cgColor
      badge.layer?.backgroundColor = tone.color.withAlphaComponent(0.14).cgColor
    }
  }
}

@MainActor
private final class WorkflowCardView: NSView {
  private let badge: NSTextField, badgeTone: StateTone
  init(workflow: ChautauquaWorkflow, review: ((String?) -> Void)?) {
    let ordered = ChautauquaStageOrder.sort(workflow.stages)
    let passed = ordered.filter { $0.state == "passed" }.count
    let skipped = ordered.filter { $0.state == "skipped" }.count
    let hasIssue = ordered.contains { ["failed", "blocked", "stale"].contains($0.state) }
    badgeTone = hasIssue ? .warn : (!ordered.isEmpty && passed == ordered.count ? .ok : (passed > 0 ? .accent : .muted))
    badge = makePill("\(passed)/\(ordered.count) passed", tone: badgeTone)
    super.init(frame: .zero); translatesAutoresizingMaskIntoConstraints = false
    wantsLayer = true; layer?.cornerRadius = 8; layer?.borderWidth = 1
    let title = NSTextField(wrappingLabelWithString: workflow.title)
    title.font = .systemFont(ofSize: 13, weight: .semibold)
    title.textColor = WorkspaceType.body
    title.maximumNumberOfLines = 3
    title.toolTip = workflow.title
    title.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    title.setContentCompressionResistancePriority(.required, for: .vertical)
    let kind = workflow.template.map(humanLabel) ?? "Workflow"
    let meta = skipped == 0 ? kind : kind + " · \(skipped) skipped"
    let subtitle = makeLabel(meta, size: 11, color: WorkspaceType.muted)
    subtitle.toolTip = meta
    let headRow = makeStack([subtitle, badge], axis: .horizontal, spacing: 6, align: .centerY)
    let headWrap = makeStack([title, headRow], axis: .vertical, spacing: 5)
    headWrap.edgeInsets = NSEdgeInsets(top: 10, left: 10, bottom: 9, right: 10)
    title.widthAnchor.constraint(equalTo: headWrap.widthAnchor, constant: -20).isActive = true
    let sep = NSBox(); sep.boxType = .separator
    let stack = makeStack([headWrap, sep], axis: .vertical, spacing: 0)
    for (idx, stage) in ordered.enumerated() {
      let row = StageRowView(workflow: workflow, stage: stage, hasPrev: idx > 0,
                             hasNext: idx + 1 < ordered.count, review: review)
      stack.addArrangedSubview(row); row.widthAnchor.constraint(equalTo: stack.widthAnchor).isActive = true
    }
    addSubview(stack)
    NSLayoutConstraint.activate([
      headRow.widthAnchor.constraint(equalTo: headWrap.widthAnchor, constant: -20),
      headWrap.widthAnchor.constraint(equalTo: stack.widthAnchor), sep.widthAnchor.constraint(equalTo: stack.widthAnchor),
      stack.leadingAnchor.constraint(equalTo: leadingAnchor), stack.trailingAnchor.constraint(equalTo: trailingAnchor),
      stack.topAnchor.constraint(equalTo: topAnchor), stack.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -4),
    ])
    applyAppearance()
  }
  @available(*, unavailable) required init?(coder: NSCoder) { fatalError("Use init(workflow:)") }
  override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); applyAppearance() }
  private func applyAppearance() {
    effectiveAppearance.performAsCurrentDrawingAppearance {
      layer?.borderColor = WorkspaceType.edge.withAlphaComponent(0.35).cgColor
      layer?.backgroundColor = NSColor.textBackgroundColor.cgColor
      badge.layer?.backgroundColor = badgeTone.color.withAlphaComponent(0.14).cgColor
    }
  }
}

// MARK: - Inspector View

@MainActor
final class ChautauquaInspectorView: NSView, WKNavigationDelegate {
  var onClose: (() -> Void)? { didSet { closeButton.isHidden = onClose == nil } }
  var onSelectTab: ((Int) -> Void)?
  // The active notebook owns creation and the owner directory. A coding
  // thread can point elsewhere. Never write through the last bound notebook.
  typealias Create = (String, String, String, @escaping (Result<String, Error>) -> Void) -> Void
  var boundProject: ((String) -> String?)?
  var onCreate: Create?
  var onReview: ((String, String, String?) -> Void)?
  var proposedTitle: (() -> String?)?
  var notebookOwner: URL?
  private var formProject: String?
  private var suggestedTitle = ""
  private var creating = Set<String>()
  private var formError: String?
  private let titleInput = NSTextField()
  private let templateInput = NSPopUpButton(frame: .zero, pullsDown: false)
  private static let templates = [
    ("theory_proof", "Theory proof"), ("econ_theory", "Econ theory"),
    ("experimental_study", "Experimental study"), ("hybrid_research", "Hybrid research"),
  ]
  var activeTabIndex: Int { tabs.selectedSegment == 1 ? 1 : 0 }

  private var workspacePath: String?, ownerDir: URL = ChautauquaLoader.defaultOwnerDir()
  private var adding = false, prismFiles = [URL]()
  private let tabs = NSSegmentedControl(labels: ["Workflow", "Prism"], trackingMode: .selectOne, target: nil, action: nil)
  private lazy var refreshButton = Button("Refresh") { [weak self] in self?.reload() }
  private lazy var closeButton = Button("Close") { [weak self] in self?.onClose?() }
  private let workflowScroll = NSScrollView(), workflowDoc = FlippedDocumentView()
  private let workflowStack = makeStack([], axis: .vertical, spacing: 10)
  private let prismContainer = NSView(), prismPopup = NSPopUpButton(frame: .zero, pullsDown: false), prismWeb: WKWebView
  private var isDark: Bool { effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua }
  private var emptyPrismMessage: String { (workspacePath?.isEmpty ?? true) ? "No workspace selected" : "No .tex, .md, or .lean files" }

  override init(frame frameRect: NSRect) {
    let config = WKWebViewConfiguration(); config.websiteDataStore = .nonPersistent()
    config.defaultWebpagePreferences.allowsContentJavaScript = false
    prismWeb = WKWebView(frame: .zero, configuration: config)
    super.init(frame: frameRect); buildUI(); selectTab(0)
  }
  @available(*, unavailable) required init?(coder: NSCoder) { fatalError("Use init(frame:)") }

  func setWorkspace(_ workspacePath: String?, ownerDir: URL? = nil) {
    self.workspacePath = workspacePath
    if let directory = ownerDir ?? notebookOwner { self.ownerDir = directory }
    reload()
  }
  func selectTab(_ index: Int, notify: Bool = true) {
    let clamped = index == 1 ? 1 : 0; tabs.selectedSegment = clamped
    workflowScroll.isHidden = clamped != 0; prismContainer.isHidden = clamped != 1
    if clamped == 1 && prismFiles.isEmpty { reloadPrism() }
    if notify { onSelectTab?(clamped) }
  }
  // Restoring a thread can bind the project before its first plan frame arrives.
  func suggestGoal() {
    guard let projectID, formProject == projectID, !creating.contains(projectID),
          titleInput.currentEditor() == nil, titleInput.stringValue == suggestedTitle else { return }
    suggestedTitle = proposedTitle?() ?? ""
    titleInput.stringValue = suggestedTitle
  }
  func reload() { reloadWorkflows(); reloadPrism() }
  override func viewDidChangeEffectiveAppearance() {
    super.viewDidChangeEffectiveAppearance()
    effectiveAppearance.performAsCurrentDrawingAppearance { layer?.backgroundColor = WorkspaceType.sideList.cgColor }
    if activeTabIndex == 1 { renderSelectedPrismFile() }
  }
  func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
               decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
    let scheme = navigationAction.request.url?.scheme?.lowercased()
    decisionHandler((scheme == nil || scheme == "about") ? .allow : .cancel)
  }

  private func tag(_ view: NSView, _ id: String) {
    view.identifier = NSUserInterfaceItemIdentifier(id); view.setAccessibilityIdentifier(id)
    view.translatesAutoresizingMaskIntoConstraints = false
  }
  private func buildUI() {
    wantsLayer = true
    effectiveAppearance.performAsCurrentDrawingAppearance { layer?.backgroundColor = WorkspaceType.sideList.cgColor }
    tabs.segmentStyle = .rounded; tabs.selectedSegment = 0; tabs.target = self; tabs.action = #selector(tabChanged); tag(tabs, "chautauqua.tabs")
    refreshButton.symbol("arrow.clockwise", help: "Refresh", size: 12, tint: WorkspaceType.muted); tag(refreshButton, "chautauqua.refresh")
    closeButton.symbol("xmark", help: "Close", size: 11, tint: WorkspaceType.muted); closeButton.isHidden = true; tag(closeButton, "chautauqua.close")
    let right = makeStack([refreshButton, closeButton], axis: .horizontal, spacing: 4, align: .centerY)
    let topBar = NSView(); topBar.translatesAutoresizingMaskIntoConstraints = false; topBar.addSubview(tabs); topBar.addSubview(right)
    let topSep = NSBox(); topSep.boxType = .separator; topSep.translatesAutoresizingMaskIntoConstraints = false
    titleInput.placeholderString = "Workflow title"
    titleInput.setAccessibilityLabel("Workflow title")
    titleInput.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    tag(titleInput, "chautauqua.workflow.title")
    templateInput.addItems(withTitles: Self.templates.map { $0.1 })
    templateInput.setAccessibilityLabel("Research template")
    tag(templateInput, "chautauqua.workflow.template")
    workflowScroll.hasVerticalScroller = true; workflowScroll.drawsBackground = false; workflowScroll.translatesAutoresizingMaskIntoConstraints = false
    workflowDoc.translatesAutoresizingMaskIntoConstraints = false
    workflowStack.edgeInsets = NSEdgeInsets(top: 10, left: 10, bottom: 14, right: 10)
    workflowDoc.addSubview(workflowStack); workflowScroll.documentView = workflowDoc
    prismContainer.translatesAutoresizingMaskIntoConstraints = false
    prismPopup.controlSize = .small; prismPopup.font = .systemFont(ofSize: 12)
    prismPopup.target = self; prismPopup.action = #selector(prismFileChanged); tag(prismPopup, "chautauqua.prism.file")
    prismWeb.navigationDelegate = self; tag(prismWeb, "chautauqua.prism.web")
    prismContainer.addSubview(prismPopup); prismContainer.addSubview(prismWeb)
    addSubview(topBar); addSubview(topSep); addSubview(workflowScroll); addSubview(prismContainer)
    pin(workflowStack, to: workflowDoc); pin(workflowScroll, to: self, top: topSep.bottomAnchor); pin(prismContainer, to: self, top: topSep.bottomAnchor)
    NSLayoutConstraint.activate([
      topBar.topAnchor.constraint(equalTo: topAnchor), topBar.leadingAnchor.constraint(equalTo: leadingAnchor),
      topBar.trailingAnchor.constraint(equalTo: trailingAnchor), topBar.heightAnchor.constraint(equalToConstant: 36),
      tabs.leadingAnchor.constraint(equalTo: topBar.leadingAnchor, constant: 10), tabs.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),
      right.trailingAnchor.constraint(equalTo: topBar.trailingAnchor, constant: -8), right.centerYAnchor.constraint(equalTo: topBar.centerYAnchor),
      topSep.topAnchor.constraint(equalTo: topBar.bottomAnchor), topSep.leadingAnchor.constraint(equalTo: leadingAnchor), topSep.trailingAnchor.constraint(equalTo: trailingAnchor),
      workflowDoc.widthAnchor.constraint(equalTo: workflowScroll.contentView.widthAnchor),
      prismPopup.topAnchor.constraint(equalTo: prismContainer.topAnchor, constant: 8), prismPopup.leadingAnchor.constraint(equalTo: prismContainer.leadingAnchor, constant: 10),
      prismPopup.trailingAnchor.constraint(equalTo: prismContainer.trailingAnchor, constant: -10),
      prismWeb.topAnchor.constraint(equalTo: prismPopup.bottomAnchor, constant: 8), prismWeb.leadingAnchor.constraint(equalTo: prismContainer.leadingAnchor),
      prismWeb.trailingAnchor.constraint(equalTo: prismContainer.trailingAnchor), prismWeb.bottomAnchor.constraint(equalTo: prismContainer.bottomAnchor),
    ])
  }

  @objc private func tabChanged() { selectTab(tabs.selectedSegment) }
  @objc private func prismFileChanged() { renderSelectedPrismFile() }

  private var projectID: String? {
    guard let workspacePath else { return nil }
    return boundProject?(workspacePath)
  }

  private func addWide(_ view: NSView) {
    workflowStack.addArrangedSubview(view)
    view.widthAnchor.constraint(equalTo: workflowStack.widthAnchor, constant: -20).isActive = true
  }

  private func reloadWorkflows() {
    for view in workflowStack.arrangedSubviews {
      workflowStack.removeArrangedSubview(view)
      view.removeFromSuperview()
    }
    let project = projectID
    if formProject != project {
      formProject = project
      suggestedTitle = proposedTitle?() ?? ""
      titleInput.stringValue = suggestedTitle
      templateInput.selectItem(at: 0)
      formError = nil
      adding = false
    }
    guard let path = workspacePath, !path.isEmpty, boundProject == nil || project != nil else {
      addWide(makeLabel("No matching notebook", size: 13, color: WorkspaceType.muted))
      return
    }
    suggestGoal()
    let status = ChautauquaLoader.loadDoppioStatus(ownerDir: ownerDir, workspacePath: path, projectID: project)
    addWide(DoppioStatusStripView(status: status))
    switch ChautauquaLoader.loadWorkflows(ownerDir: ownerDir, workspacePath: path, projectID: project) {
    case .failed(let message):
      let error = NSTextField(wrappingLabelWithString: message)
      error.font = .systemFont(ofSize: 12)
      error.textColor = StateTone.err.color
      addWide(error)
    case .missing:
      addCreator(project, empty: true)
    case .loaded(let workflows):
      addCreator(project, empty: workflows.isEmpty)
      for workflow in workflows {
        guard let project, let onReview else {
          addWide(WorkflowCardView(workflow: workflow, review: nil))
          continue
        }
        let open: (String?) -> Void = { [weak self] stage in
          guard self?.projectID == project else { return }
          onReview(project, workflow.workflowId, stage)
        }
        addWide(WorkflowCardView(workflow: workflow, review: open))
        let review = Button("Review stages") { open(nil) }
        review.setAccessibilityLabel("Review stages · " + workflow.title)
        tag(review, "chautauqua.review." + workflow.workflowId)
        workflowStack.addArrangedSubview(review)
      }
    }
  }

  private func addCreator(_ project: String?, empty: Bool) {
    if empty { addWide(makeLabel("No workflows", size: 13, weight: .medium, color: WorkspaceType.muted)) }
    guard let project, onCreate != nil else { return }
    if !empty && !adding {
      let add = Button("New workflow") { [weak self] in
        guard let self, self.projectID == project else { return }
        adding = true
        reloadWorkflows()
        titleInput.selectText(nil)
      }
      tag(add, "chautauqua.workflow.new")
      workflowStack.addArrangedSubview(add)
      return
    }
    let busy = creating.contains(project)
    let create = Button(busy ? "Creating…" : "Create workflow") { [weak self] in self?.create(project) }
    tag(create, "chautauqua.workflow.create")
    create.isMain = true
    titleInput.isEnabled = !busy
    templateInput.isEnabled = !busy
    create.isEnabled = !busy
    addWide(templateInput)
    addWide(titleInput)
    workflowStack.addArrangedSubview(create)
    if !empty && !busy {
      workflowStack.addArrangedSubview(Button("Cancel") { [weak self] in
        self?.formError = nil
        self?.adding = false
        self?.reloadWorkflows()
      })
    }
    if let formError {
      let label = NSTextField(wrappingLabelWithString: formError)
      label.textColor = StateTone.err.color
      addWide(label)
    }
  }

  private func create(_ project: String) {
    let index = templateInput.indexOfSelectedItem
    guard projectID == project, let onCreate, !creating.contains(project), Self.templates.indices.contains(index) else { return }
    let title = titleInput.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !title.isEmpty else {
      formError = "Missing title"
      reloadWorkflows()
      return
    }
    creating.insert(project)
    formError = nil
    reloadWorkflows()
    onCreate(project, Self.templates[index].0, title) { [weak self] result in
      guard let self else { return }
      creating.remove(project)
      guard projectID == project else { return }
      switch result {
      case .success:
        adding = false
        suggestedTitle = ""
        titleInput.stringValue = ""
      case .failure(let error):
        formError = error.localizedDescription
      }
      reloadWorkflows()
    }
  }

  private func reloadPrism() {
    let previous = (0..<prismFiles.count).contains(prismPopup.indexOfSelectedItem) ? prismFiles[prismPopup.indexOfSelectedItem] : nil
    prismFiles = ChautauquaLoader.scanPrismFiles(workspacePath: workspacePath); prismPopup.removeAllItems()
    guard !prismFiles.isEmpty else {
      prismPopup.addItem(withTitle: "No files"); prismPopup.isEnabled = false
      prismWeb.loadHTMLString(ChautauquaPrismRenderer.emptyHTML(dark: isDark, message: emptyPrismMessage), baseURL: nil); return
    }
    prismPopup.isEnabled = true
    for file in prismFiles { prismPopup.addItem(withTitle: ChautauquaLoader.relativePath(file, to: workspacePath)) }
    if let previous, let idx = prismFiles.firstIndex(of: previous) { prismPopup.selectItem(at: idx) }
    renderSelectedPrismFile()
  }
  private func renderSelectedPrismFile() {
    let idx = prismPopup.indexOfSelectedItem
    let html = (0..<prismFiles.count).contains(idx)
      ? ChautauquaPrismRenderer.render(url: prismFiles[idx], dark: isDark)
      : ChautauquaPrismRenderer.emptyHTML(dark: isDark, message: emptyPrismMessage)
    prismWeb.loadHTMLString(html, baseURL: nil)
  }
}
