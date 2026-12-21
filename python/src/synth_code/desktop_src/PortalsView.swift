import AppKit
import Foundation

// MARK: - Portal Models

struct PortalSummary: Equatable, Sendable {
  let name, title, digest, writer: String; let revision: Int; let pins: [Int]
  var revisionBadge: String { "r\(revision)" }
  static func fromDictionary(_ d: Object) -> PortalSummary? {
    guard let name = d["name"] as? String, !name.isEmpty else { return nil }
    let title = (d["title"] as? String).flatMap { $0.isEmpty ? nil : $0 } ?? name
    return PortalSummary(
      name: name, title: title, digest: d["digest"] as? String ?? "", writer: d["writer"] as? String ?? "",
      revision: strictInt(d["revision"]) ?? 0,
      pins: (d["pins"] as? [Any] ?? []).compactMap(strictInt).filter { $0 >= 1 }
    )
  }
}

struct PortalGraphNode: Equatable, Sendable {
  let name: String; let x, y: Int
  static func fromDictionary(_ d: Object) -> PortalGraphNode? {
    guard let name = d["name"] as? String else { return nil }
    return PortalGraphNode(name: name, x: strictInt(d["x"]) ?? 0, y: strictInt(d["y"]) ?? 0)
  }
}

struct PortalBlock: Equatable, Sendable {
  let kind, label: String
  let value, answer: String?
  let editable, directed: Bool
  let options: [String]
  let minValue, maxValue, number, selected: Int?
  let rows: [[String]]
  let nodes: [PortalGraphNode]
  let edges: [[Int]]

  static func fromDictionary(_ dict: Object) -> PortalBlock? {
    guard let kind = dict["kind"] as? String, !kind.isEmpty, let label = dict["label"] as? String else { return nil }
    return PortalBlock(
      kind: kind, label: label, value: dict["value"] as? String, answer: dict["answer"] as? String,
      editable: dict["editable"] as? Bool ?? false, directed: dict["directed"] as? Bool ?? false,
      options: dict["options"] as? [String] ?? [],
      minValue: strictInt(dict["min"]), maxValue: strictInt(dict["max"]),
      number: strictInt(dict["number"]), selected: strictInt(dict["selected"]),
      rows: dict["rows"] as? [[String]] ?? [],
      nodes: (dict["nodes"] as? [Object] ?? []).compactMap(PortalGraphNode.fromDictionary),
      edges: (dict["edges"] as? [[Any]] ?? []).map { $0.compactMap(strictInt) }
    )
  }
}

struct PortalFrame: Equatable, Sendable {
  let name, title, digest: String
  let revision, index, epoch, through: Int
  let ids, names: [String]
  let blocks: [PortalBlock]

  var revisionBadge: String { "r\(revision)" }
  var currentPageID: String? { ids.indices.contains(index) ? ids[index] : nil }
  var currentPageName: String { names.indices.contains(index) ? names[index] : "" }

  static func fromDictionary(_ dict: Object, name: String) -> PortalFrame? {
    guard let title = dict["title"] as? String, let ids = dict["ids"] as? [String],
      let names = dict["names"] as? [String], ids.count == names.count
    else { return nil }
    return PortalFrame(
      name: name, title: title, digest: dict["digest"] as? String ?? "",
      revision: strictInt(dict["revision"]) ?? 0,
      index: strictInt(dict["index"]) ?? 0,
      epoch: strictInt(dict["epoch"]) ?? 0,
      through: strictInt(dict["through"]) ?? 0,
      ids: ids, names: names,
      blocks: (dict["blocks"] as? [Object] ?? []).compactMap(PortalBlock.fromDictionary)
    )
  }
}

struct PortalRevisionEntry: Equatable, Sendable {
  let revision, pageCount: Int
  let digest, title: String
  let pinned: Bool

  static func fromDictionary(_ dict: Object) -> PortalRevisionEntry? {
    guard let rev = strictInt(dict["revision"]), rev >= 1 else { return nil }
    return PortalRevisionEntry(
      revision: rev, pageCount: strictInt(dict["page_count"]) ?? 0,
      digest: dict["digest"] as? String ?? "", title: dict["title"] as? String ?? "",
      pinned: dict["pinned"] as? Bool ?? false
    )
  }
}

// MARK: - Native AppKit Controls & Canvas

@MainActor private final class PortalFlippedView: NSView { override var isFlipped: Bool { true } }

@MainActor
private final class PortalCardView: NSView {
  override var isFlipped: Bool { true }
  override func draw(_ dirtyRect: NSRect) {
    NSColor.controlBackgroundColor.setFill()
    let path = NSBezierPath(roundedRect: bounds.insetBy(dx: 0.5, dy: 0.5), xRadius: 8, yRadius: 8)
    path.fill()
    NSColor.separatorColor.withAlphaComponent(0.55).setStroke()
    path.lineWidth = 1
    path.stroke()
  }
}

@MainActor
private final class PortalSliderRow: NSView {
  override var isFlipped: Bool { true }
  private let slider: NSSlider; private let readout: NSTextField; private let onCommit: (Int) -> Void

  init(title: String, minValue: Int, maxValue: Int, current: Int, onCommit: @escaping (Int) -> Void) {
    self.onCommit = onCommit
    slider = NSSlider(value: Double(current), minValue: Double(minValue), maxValue: Double(maxValue), target: nil, action: nil)
    readout = label("\(current)")
    super.init(frame: .zero)
    slider.allowsTickMarkValuesOnly = true; slider.numberOfTickMarks = max(0, min(maxValue - minValue + 1, 25))
    slider.isContinuous = false; slider.target = self; slider.action = #selector(sliderChanged)
    slider.setAccessibilityLabel(title)
    readout.font = .monospacedDigitSystemFont(ofSize: 13, weight: .medium); readout.alignment = .right
    readout.setAccessibilityLabel("\(title) value")
    addSubview(slider); addSubview(readout)
  }
  required init?(coder: NSCoder) { nil }
  override func layout() {
    super.layout(); let rw: CGFloat = min(42, bounds.width)
    slider.frame = NSRect(x: 0, y: 2, width: max(0, bounds.width - rw - 8), height: 22)
    readout.frame = NSRect(x: max(0, bounds.width - rw), y: 4, width: rw, height: 18)
  }
  @objc private func sliderChanged() {
    let val = Int(slider.doubleValue.rounded()); readout.stringValue = "\(val)"; onCommit(val)
  }
}

@MainActor
private final class PortalFormRow: NSView {
  override var isFlipped: Bool { true }
  private let input = NSTextField(); private let submitButton: Button; private let onSubmit: (String) -> Void

  init(placeholder: String, initialValue: String, onSubmit: @escaping (String) -> Void) {
    self.onSubmit = onSubmit
    var trigger: (() -> Void)?
    submitButton = Button("Submit") { trigger?() }
    super.init(frame: .zero)
    trigger = { [weak self] in self?.commit() }
    input.stringValue = initialValue; input.placeholderString = placeholder; input.font = .systemFont(ofSize: 13)
    input.setAccessibilityLabel(placeholder)
    input.target = self; input.action = #selector(submitFromField); submitButton.controlSize = .small
    addSubview(input); addSubview(submitButton)
  }
  required init?(coder: NSCoder) { nil }
  override func layout() {
    super.layout(); let bw: CGFloat = min(64, bounds.width)
    input.frame = NSRect(x: 0, y: 2, width: max(0, bounds.width - bw - 8), height: 24)
    submitButton.frame = NSRect(x: max(0, bounds.width - bw), y: 2, width: bw, height: 24)
  }
  @objc private func submitFromField() { commit() }
  private func commit() { onSubmit(input.stringValue) }
}

@MainActor
private final class PortalGraphCanvasView: NSView {
  override var isFlipped: Bool { true }
  private let nodes: [PortalGraphNode]
  private let edges: [[Int]]
  private let directed: Bool

  init(nodes: [PortalGraphNode], edges: [[Int]], directed: Bool) {
    self.nodes = nodes; self.edges = edges; self.directed = directed
    super.init(frame: .zero)
  }
  required init?(coder: NSCoder) { nil }

  override func draw(_ dirtyRect: NSRect) {
    NSColor.windowBackgroundColor.withAlphaComponent(0.55).setFill()
    NSBezierPath(roundedRect: bounds, xRadius: 6, yRadius: 6).fill()
    guard !nodes.isEmpty else { return }
    let padX: CGFloat = 24, padY: CGFloat = 22
    let spanX = max(1, bounds.width - padX * 2), spanY = max(1, bounds.height - padY * 2)
    let pts = nodes.map {
      NSPoint(x: padX + spanX * CGFloat(max(0, min(100, $0.x))) / 100,
              y: padY + spanY * CGFloat(max(0, min(100, $0.y))) / 100)
    }
    NSColor.secondaryLabelColor.setStroke()
    for edge in edges where edge.count == 2 && pts.indices.contains(edge[0]) && pts.indices.contains(edge[1]) {
      let a = pts[edge[0]], b = pts[edge[1]]
      let path = NSBezierPath(); path.lineWidth = 1.4; path.move(to: a); path.line(to: b)
      if directed {
        let ang = atan2(b.y - a.y, b.x - a.x)
        let tip = NSPoint(x: b.x - 15 * cos(ang), y: b.y - 15 * sin(ang))
        for d in [-0.45, 0.45] as [CGFloat] {
          path.move(to: tip); path.line(to: NSPoint(x: tip.x - 9 * cos(ang + d), y: tip.y - 9 * sin(ang + d)))
        }
      }
      path.stroke()
    }
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11, weight: .semibold), .foregroundColor: NSColor.white]
    for (idx, pt) in pts.enumerated() {
      let r: CGFloat = 14
      NSColor.controlAccentColor.setFill()
      NSBezierPath(ovalIn: NSRect(x: pt.x - r, y: pt.y - r, width: r * 2, height: r * 2)).fill()
      let title = NSAttributedString(string: nodes[idx].name, attributes: attrs)
      let sz = title.size()
      title.draw(at: NSPoint(x: pt.x - sz.width / 2, y: pt.y - sz.height / 2))
    }
  }
}

// MARK: - Portals Inspector Surface

@MainActor
final class PortalsView: NSView {
  override var isFlipped: Bool { true }
  var onPortalRPC: ((String, Object) async throws -> Object)?

  private(set) var portals: [PortalSummary] = []
  private(set) var selectedPortalName: String?
  private(set) var activeFrame: PortalFrame?
  private(set) var revisions: [PortalRevisionEntry] = []
  private(set) var statusText = ""

  var revisionBadgeText: String {
    activeFrame?.revisionBadge ?? portals.first(where: { $0.name == selectedPortalName })?.revisionBadge ?? ""
  }
  var visiblePortalNames: [String] { portals.map(\.name) }
  var visiblePageTitles: [String] { activeFrame?.names ?? [] }
  var visibleBlockKinds: [String] { activeFrame?.blocks.map(\.kind) ?? [] }

  private var sessionEpoch: UInt64 = 0
  nonisolated(unsafe) private var listTask: Task<Void, Never>?
  nonisolated(unsafe) private var frameTask: Task<Void, Never>?
  nonisolated(unsafe) private var mutationTask: Task<Void, Never>?
  private let portalStrip = PortalFlippedView()
  private let pageStrip = PortalFlippedView()
  private let revisionBadge = label("", secondary: true)
  private let statusField = label("", secondary: true)
  private lazy var refreshButton = Button("Refresh") { [weak self] in self?.refreshList() }
  private let scroll = NSScrollView()
  private let document = PortalFlippedView()

  override init(frame frameRect: NSRect) {
    super.init(frame: frameRect)
    revisionBadge.font = .monospacedSystemFont(ofSize: 11, weight: .medium)
    revisionBadge.alignment = .right
    revisionBadge.setAccessibilityLabel("Portal revision")
    statusField.font = .systemFont(ofSize: 11)
    statusField.textColor = .secondaryLabelColor
    statusField.setAccessibilityLabel("Portal status")
    refreshButton.symbol("arrow.clockwise", help: "Refresh", size: 12)
    scroll.drawsBackground = false; scroll.hasVerticalScroller = true
    scroll.autohidesScrollers = true; scroll.automaticallyAdjustsContentInsets = false
    scroll.setAccessibilityLabel("Portals")
    scroll.documentView = document
    for child in [portalStrip, revisionBadge, refreshButton, pageStrip, statusField, scroll] as [NSView] { addSubview(child) }
    rebuildUI()
  }
  required init?(coder: NSCoder) { nil }

  deinit {
    listTask?.cancel(); frameTask?.cancel(); mutationTask?.cancel()
  }

  func resetSession() {
    sessionEpoch &+= 1
    listTask?.cancel(); listTask = nil
    frameTask?.cancel(); frameTask = nil
    mutationTask?.cancel(); mutationTask = nil
    portals = []; selectedPortalName = nil; activeFrame = nil; revisions = []; statusText = ""
    rebuildUI()
  }

  func display(portals: [PortalSummary], frame: PortalFrame?, revisions: [PortalRevisionEntry] = [], status: String = "") {
    self.portals = portals; self.activeFrame = frame; self.revisions = revisions; self.statusText = status
    if let frame { selectedPortalName = frame.name }
    else if let current = selectedPortalName, !portals.contains(where: { $0.name == current }) { selectedPortalName = portals.first?.name }
    else if selectedPortalName == nil { selectedPortalName = portals.first?.name }
    rebuildUI()
  }

  func refreshList() {
    guard let rpc = onPortalRPC else { display(portals: [], frame: nil, status: "None"); return }
    let epoch = sessionEpoch
    listTask?.cancel()
    listTask = Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let reply = try await rpc("portals-list", [:])
        guard self.sessionEpoch == epoch else { return }
        let items = (reply["portals"] as? [Object] ?? []).compactMap(PortalSummary.fromDictionary)
        self.portals = items
        guard !items.isEmpty else {
          self.selectedPortalName = nil; self.activeFrame = nil; self.revisions = []; self.statusText = "None"
          self.rebuildUI(); return
        }
        let target = self.selectedPortalName.flatMap { cur in items.contains(where: { $0.name == cur }) ? cur : nil } ?? items[0].name
        self.selectedPortalName = target; self.statusText = ""; self.rebuildUI()
        self.loadFrame(name: target, rev: nil, epoch: epoch)
      } catch {
        guard self.sessionEpoch == epoch else { return }
        self.statusText = "Unavailable"; self.rebuildUI()
      }
    }
  }

  func selectPortal(_ name: String) {
    selectedPortalName = name; statusText = ""; rebuildUI()
    loadFrame(name: name, rev: nil, epoch: sessionEpoch)
  }

  func selectPage(at index: Int) {
    guard let frame = activeFrame, frame.ids.indices.contains(index) else { return }
    selectPage(id: frame.ids[index])
  }

  func selectPage(id pageID: String) {
    guard let frame = activeFrame else { return }
    mutatePortal("portals-select", name: frame.name, params: ["name": frame.name, "page": pageID, "base": frame.revision, "epoch": frame.epoch], rejectStatus: nil)
  }

  func submitInteraction(blockIndex: Int, input: Object) {
    guard let frame = activeFrame, let pageID = frame.currentPageID else { return }
    mutatePortal("portals-interact", name: frame.name, params: ["name": frame.name, "page": pageID, "base": frame.revision, "index": blockIndex, "input": input], rejectStatus: "Rejected")
  }

  private func mutatePortal(_ action: String, name: String, params: Object, rejectStatus: String?) {
    guard let rpc = onPortalRPC else { return }
    let epoch = sessionEpoch
    mutationTask?.cancel()
    mutationTask = Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let reply = try await rpc(action, params)
        guard self.sessionEpoch == epoch else { return }
        if let raw = reply["frame"] as? Object, let updated = PortalFrame.fromDictionary(raw, name: name) {
          self.activeFrame = updated; self.statusText = ""; self.rebuildUI()
        } else {
          self.loadFrame(name: name, rev: nil, epoch: epoch)
        }
      } catch {
        guard self.sessionEpoch == epoch else { return }
        if let rejectStatus { self.statusText = rejectStatus }
        self.loadFrame(name: name, rev: nil, epoch: epoch)
      }
    }
  }

  func applyPortalChanged(_ payload: Object) {
    guard onPortalRPC != nil else { return }
    let changedName = (payload["name"] as? String) ?? (payload["portal_id"] as? String)
    if let changedName, !changedName.isEmpty, let active = selectedPortalName, changedName == active {
      loadFrame(name: active, rev: nil, epoch: sessionEpoch)
      return
    }
    refreshList()
  }

  private func loadFrame(name: String, rev: Int?, epoch: UInt64) {
    guard let rpc = onPortalRPC else { return }
    var params: Object = ["name": name]
    if let rev { params["rev"] = rev }
    frameTask?.cancel()
    frameTask = Task { @MainActor [weak self] in
      guard let self else { return }
      do {
        let reply = try await rpc("portals-frame", params)
        guard self.sessionEpoch == epoch, self.selectedPortalName == name else { return }
        if let raw = reply["frame"] as? Object, let decoded = PortalFrame.fromDictionary(raw, name: name) {
          self.activeFrame = decoded; self.statusText = ""; self.rebuildUI()
        }
        if let hist = try? await rpc("portals-history", ["name": name]), self.sessionEpoch == epoch, self.selectedPortalName == name {
          self.revisions = (hist["revisions"] as? [Object] ?? []).compactMap(PortalRevisionEntry.fromDictionary)
        }
      } catch {
        guard self.sessionEpoch == epoch else { return }
        self.statusText = "Unavailable"; self.rebuildUI()
      }
    }
  }

  override func layout() { super.layout(); arrangeViews() }

  private func rebuildUI() {
    portalStrip.subviews.forEach { $0.removeFromSuperview() }
    pageStrip.subviews.forEach { $0.removeFromSuperview() }
    document.subviews.forEach { $0.removeFromSuperview() }

    if portals.isEmpty {
      let empty = label("None", secondary: true); empty.font = .systemFont(ofSize: 12); portalStrip.addSubview(empty)
    } else {
      for item in portals {
        let active = item.name == selectedPortalName
        let btn = Button("\(item.title) · \(item.revisionBadge)") { [weak self] in self?.selectPortal(item.name) }
        btn.controlSize = .small; btn.bezelStyle = active ? .push : .recessed
        btn.contentTintColor = active ? .controlAccentColor : .labelColor
        btn.setAccessibilityValue(active ? "Selected" : "")
        portalStrip.addSubview(btn)
      }
    }

    revisionBadge.stringValue = revisionBadgeText
    statusField.stringValue = statusText

    if let frame = activeFrame {
      for (idx, pageName) in frame.names.enumerated() {
        let active = idx == frame.index
        let tab = Button(pageName) { [weak self] in self?.selectPage(at: idx) }
        tab.controlSize = .small; tab.bezelStyle = active ? .push : .recessed
        tab.contentTintColor = active ? .controlAccentColor : .labelColor
        tab.setAccessibilityValue(active ? "Selected" : "")
        pageStrip.addSubview(tab)
      }
      for (idx, block) in frame.blocks.enumerated() { document.addSubview(buildBlockCard(block, index: idx)) }
    }
    arrangeViews()
  }

  private func textLabel(_ text: String, font: NSFont) -> NSTextField {
    let field = label(text)
    field.font = font
    field.lineBreakMode = .byWordWrapping
    field.maximumNumberOfLines = 0
    field.isSelectable = true
    return field
  }

  private func buildBlockCard(_ block: PortalBlock, index: Int) -> NSView {
    let card = PortalCardView()
    let header = label(block.label, secondary: true); header.font = .systemFont(ofSize: 11.5, weight: .semibold)
    card.addSubview(header)
    switch block.kind {
    case "slider":
      let lo = block.minValue ?? 0, hi = max(lo, block.maxValue ?? lo)
      card.addSubview(PortalSliderRow(title: block.label, minValue: lo, maxValue: hi, current: block.number ?? lo) { [weak self] val in
        self?.submitInteraction(blockIndex: index, input: ["kind": "slide", "number": val])
      })
    case "choice":
      let box = PortalFlippedView()
      for (optIdx, title) in block.options.enumerated() {
        let selected = block.selected == optIdx
        let btn = Button(title) { [weak self] in self?.submitInteraction(blockIndex: index, input: ["kind": "choose", "selected": optIdx]) }
        btn.controlSize = .small; btn.isEnabled = !selected; btn.bezelStyle = selected ? .push : .rounded
        btn.setAccessibilityValue(selected ? "Selected" : "")
        box.addSubview(btn)
      }
      card.addSubview(box)
    case "form":
      card.addSubview(PortalFormRow(placeholder: block.label, initialValue: block.answer ?? "") { [weak self] text in
        self?.submitInteraction(blockIndex: index, input: ["kind": "submit", "answer": text])
      })
    case "table":
      let box = PortalFlippedView()
      for (rowIdx, row) in block.rows.enumerated() {
        let font: NSFont = rowIdx == 0 ? .systemFont(ofSize: 12, weight: .semibold) : .monospacedDigitSystemFont(ofSize: 12, weight: .regular)
        box.addSubview(textLabel(row.joined(separator: "  ·  "), font: font))
      }
      card.addSubview(box)
    case "graph":
      card.addSubview(PortalGraphCanvasView(nodes: block.nodes, edges: block.edges, directed: block.directed))
      let arrow = block.directed ? " → " : " — "
      let summary = block.edges.compactMap { edge -> String? in
        guard edge.count == 2, block.nodes.indices.contains(edge[0]), block.nodes.indices.contains(edge[1]) else { return nil }
        return block.nodes[edge[0]].name + arrow + block.nodes[edge[1]].name
      }.joined(separator: ", ")
      let legend = textLabel(summary.isEmpty ? "—" : summary, font: .systemFont(ofSize: 11))
      legend.textColor = .secondaryLabelColor
      card.addSubview(legend)
    case "metric":
      card.addSubview(textLabel(block.value ?? "—", font: .monospacedDigitSystemFont(ofSize: 22, weight: .semibold)))
    case "code":
      card.addSubview(textLabel(block.value ?? "", font: .monospacedSystemFont(ofSize: 12, weight: .regular)))
    default:
      card.addSubview(textLabel(block.value ?? "", font: .systemFont(ofSize: 13)))
    }
    return card
  }

  private func arrangeStrip(_ strip: NSView, width: CGFloat) -> CGFloat {
    var x: CGFloat = 0, y: CGFloat = 0
    let rowH: CGFloat = 24
    for sub in strip.subviews {
      let fit = min(width, max(44, ceil(sub.intrinsicContentSize.width) + 14))
      if x > 0 && x + fit > width { x = 0; y += rowH + 4 }
      sub.frame = NSRect(x: x, y: y, width: fit, height: rowH)
      x += fit + 6
    }
    return strip.subviews.isEmpty ? 0 : y + rowH
  }

  private func arrangeViews() {
    let pad: CGFloat = 14, innerW = max(120, bounds.width - pad * 2)
    var y: CGFloat = 8
    let badgeW: CGFloat = 46, refreshW: CGFloat = 24
    let stripW = max(80, innerW - badgeW - refreshW - 10)
    let portalH = max(24, arrangeStrip(portalStrip, width: stripW))
    portalStrip.frame = NSRect(x: pad, y: y, width: stripW, height: portalH)
    revisionBadge.frame = NSRect(x: pad + stripW + 4, y: y + 4, width: badgeW, height: 16)
    refreshButton.frame = NSRect(x: bounds.width - pad - refreshW, y: y, width: refreshW, height: 24)
    y += portalH + 8

    let pageH = arrangeStrip(pageStrip, width: innerW)
    pageStrip.isHidden = pageH == 0
    if pageH > 0 { pageStrip.frame = NSRect(x: pad, y: y, width: innerW, height: pageH); y += pageH + 8 }
    statusField.isHidden = statusText.isEmpty
    if !statusText.isEmpty { statusField.frame = NSRect(x: pad, y: y, width: innerW, height: 16); y += 20 }

    scroll.frame = NSRect(x: 0, y: y, width: bounds.width, height: max(1, bounds.height - y))
    let cardW = max(120, bounds.width - pad * 2)
    var docY: CGFloat = 4
    for card in document.subviews {
      let h = layoutCard(card, width: cardW)
      card.frame = NSRect(x: pad, y: docY, width: cardW, height: h)
      docY += h + 10
    }
    document.frame = NSRect(x: 0, y: 0, width: bounds.width, height: max(scroll.bounds.height, docY + 8))
  }

  private func layoutCard(_ card: NSView, width: CGFloat) -> CGFloat {
    let inset: CGFloat = 10, cw = max(80, width - inset * 2)
    var y: CGFloat = inset
    for (idx, sub) in card.subviews.enumerated() {
      if idx == 0 { sub.frame = NSRect(x: inset, y: y, width: cw, height: 16); y += 22; continue }
      if sub is PortalGraphCanvasView {
        sub.frame = NSRect(x: inset, y: y, width: cw, height: 136); y += 142
      } else if sub is PortalSliderRow || sub is PortalFormRow {
        sub.frame = NSRect(x: inset, y: y, width: cw, height: 28); sub.layoutSubtreeIfNeeded(); y += 32
      } else if let field = sub as? NSTextField {
        let h = max(18, ceil(field.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: cw, height: 2000)).height ?? 18))
        field.frame = NSRect(x: inset, y: y, width: cw, height: h); y += h + 6
      } else if let box = sub as? PortalFlippedView {
        if box.subviews.first is NSTextField {
          var ry: CGFloat = 0
          for rowView in box.subviews {
            let h = max(18, ceil((rowView as? NSTextField)?.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: cw, height: 400)).height ?? 18))
            rowView.frame = NSRect(x: 0, y: ry, width: cw, height: h); ry += h + 4
          }
          box.frame = NSRect(x: inset, y: y, width: cw, height: max(18, ry))
        } else {
          box.frame = NSRect(x: inset, y: y, width: cw, height: max(24, arrangeStrip(box, width: cw)))
        }
        y += box.frame.height + 6
      }
    }
    return max(48, y + inset - 4)
  }
}
