#if SYNTH_NOTEBOOK
import AppKit

/// The list can include every checkpoint. The controller admits at most eight
/// windows in one action, independently of how many folders are missing.
@MainActor
final class NotebookWindowRecovery: NSScrollView {
  typealias Row = NotebookWindowBook.Row
  struct Item {
    let row: Row
    let name: String
    let folder: String?
    let project: NotebookRecentProject?
    let issue: String?
    var ready: Bool { issue == nil }
    var canRelink: Bool {
      guard let folder, let project else { return false }
      return project.path == folder || project.workingDirectory == folder
    }
    var title: String { [name, issue].compactMap { $0 }.joined(separator: " · ") }
  }

  static func detail(_ item: Item, hasDraft: Bool, missing: Bool) -> NSAlert {
    let alert = NSAlert()
    alert.messageText = missing ? "Missing folder" : "Window checkpoint"
    alert.informativeText = [item.name, item.folder, !hasDraft ? "No local draft" : "Draft saved on this Mac"]
      .compactMap { $0 }.joined(separator: "\n")
    let read = alert.addButton(withTitle: "Open local draft")
    read.isEnabled = hasDraft
    let link = alert.addButton(withTitle: "Relink folder…")
    link.isEnabled = missing && item.canRelink
    let close = alert.addButton(withTitle: "Close")
    close.keyEquivalent = "\u{1b}"
    return alert
  }

  private final class List: NSView { override var isFlipped: Bool { true } }
  private let list = List()
  private let choices: [Item]
  private var checks = [NSButton]()
  private var reviews = [Button]()
  var onReview: ((Item) -> Void)?
  var onCount: ((Int) -> Void)? { didSet { update() } }

  var selected: [Row] {
    zip(choices, checks).compactMap { item, button in item.ready && button.state == .on ? item.row : nil }
  }

  init(_ items: [Item]) {
    choices = items
    let height = CGFloat(items.count) * 40
    super.init(frame: NSRect(x: 0, y: 0, width: 430, height: min(height, 240)))
    hasVerticalScroller = true
    autohidesScrollers = true
    drawsBackground = false
    list.frame = NSRect(x: 0, y: 0, width: 410, height: height)
    documentView = list
    setAccessibilityLabel("Interrupted windows")
    var picked = 0
    for (index, item) in items.enumerated() {
      let button = NSButton(checkboxWithTitle: item.title, target: self, action: #selector(toggle(_:)))
      button.identifier = NSUserInterfaceItemIdentifier("restore.window.\(index)")
      button.setAccessibilityLabel(item.title)
      button.lineBreakMode = .byTruncatingTail
      button.toolTip = item.title + " · " + item.row.saved.formatted()
      button.tag = index
      button.state = item.ready && picked < NotebookWindowBook.restoreLimit ? .on : .off
      if button.state == .on { picked += 1 }
      list.addSubview(button)
      checks.append(button)
      let review = Button("Review") { [weak self] in self?.onReview?(item) }
      review.identifier = NSUserInterfaceItemIdentifier("restore.review.\(index)")
      review.setAccessibilityLabel("Review · " + item.name)
      reviews.append(review)
      list.addSubview(review)
    }
    update()
  }

  required init?(coder: NSCoder) { nil }

  override func layout() {
    super.layout()
    let width = max(1, contentSize.width)
    list.setFrameSize(NSSize(width: width, height: CGFloat(choices.count) * 40))
    for index in choices.indices {
      let y = CGFloat(index) * 40
      checks[index].frame = NSRect(x: 0, y: y + 4, width: max(0, width - 92), height: 32)
      reviews[index].frame = NSRect(x: max(0, width - 84), y: y + 4, width: 84, height: 32)
    }
  }

  @objc private func toggle(_ sender: NSButton) {
    guard choices.indices.contains(sender.tag), checks[sender.tag] === sender else { return }
    if !choices[sender.tag].ready || selected.count > NotebookWindowBook.restoreLimit { sender.state = .off }
    update()
  }

  private func update() {
    let count = selected.count
    for (index, button) in checks.enumerated() {
      button.isEnabled = choices[index].ready && (button.state == .on || count < NotebookWindowBook.restoreLimit)
    }
    onCount?(count)
  }
}

/// Read only the owner's text and reviewed attachments. A recovery preview never
/// opens a project, consumes an operation or reattaches a run.
struct NotebookWindowDraft {
  let body: String

  init?(place: String, drafts: DraftBook, evidence: EvidenceBook?) {
    var parts = [String]()
    for slot in drafts.slots.sorted(by: { $0.field.name < $1.field.name }) where slot.place == place {
      guard slot.field.isDraft, let draft = drafts[slot], !draft.body.isEmpty,
            DraftAttachment.valid(draft.attachments ?? []) else { continue }
      let label: String
      switch slot.field {
      case .core: label = "Draft"
      case .manager: label = "Manager"
      case .agent(let id): label = "Agent · " + id
      case .pill: label = "Quick entry"
      default: continue
      }
      let title = [label, draft.deliveryLabel].compactMap { $0 }.joined(separator: " · ")
      parts.append(title + "\n" + draft.body)
    }
    if let evidence {
      func add(_ draft: EvidenceDraft, _ state: String) {
        let selected = draft.selected.map { " · Selected " + $0 } ?? ""
        let excluded = draft.excluded.isEmpty ? "" : " · Excluded " + draft.excluded.sorted().joined(separator: ", ")
        parts.append(draft.source.label + " · " + state + selected + excluded + "\n" + draft.question)
      }
      if let pending = evidence.pending { add(pending.draft, "Delivery unconfirmed") }
      for source in evidence.sources.reversed() where evidence.hasUnsentDraft(source) {
        if let draft = evidence.drafts[source.id] { add(draft, "Follow-up") }
      }
      for copy in evidence.recovered ?? [] { add(copy, "Recovered draft") }
    }
    guard !parts.isEmpty else { return nil }
    body = parts.joined(separator: "\n\n")
  }

  @MainActor
  func sheet() -> NSAlert {
    let alert = NotebookEvidenceDisplay.detail("Local draft", body)
    alert.informativeText = "Read only · Saved on this Mac"
    alert.addButton(withTitle: "Done")
    return alert
  }
}
#endif
