import AppKit

/// The live views of the open conversation: it makes their cards, gives them new data, and holds the ones opened as a panel.
@MainActor
final class InlineViewHost {
  private(set) var panels = [String: NSPanel]()
  private let stage = InlineStage<InlineViewCard>()
  private(set) var generation = UUID()
  /// The person opens or closes the view in the conversation. The runtime keeps the choice.
  var onShow: (_ id: String, _ shown: Bool) -> Void = { _, _ in }
  var onQuote: (_ text: String) -> Void = { _ in }
  var onKeep: (_ view: InlineView, _ floating: Bool) -> Void = { _, _ in }
  /// The views as they are now, read from the runtime without the conversation around them.
  var onRead: @MainActor () async -> [InlineView] = { [] }
  private var beat: Task<Void, Never>?
  /// Every view of the loaded conversation, also one whose row is folded.
  private var slots = [String: InlineSlot<InlineView>]()

  func take(_ messages: [Desktop.Message]) {
    // Compare the last thread snapshots with each other. A read between frames
    // may have given the card newer data than an unchanged snapshot carries.
    let incoming = messages.flatMap(\.inline)
    guard !incoming.isEmpty else { return }
    let changed = incoming.filter { slots[$0.content.id]?.content != $0.content }
    for slot in changed { slots[slot.content.id] = slot }
    if !changed.isEmpty { stage.take(changed.map(\.content)) }
    // An unchanged card may have just scrolled into view.
    follow()
  }

  /// The view of a pill in a window of its own. False while the conversation has not loaded the row where it stands.
  @discardableResult
  func open(id: String, visibly: Bool = true) -> Bool {
    guard let slot = slots[id] else { return false }
    open(slot, visibly: visibly)
    return true
  }

  /// Seconds between two reads for VIEWS: as often as the one that moves most. Nil when none of them runs and is open.
  static func pace(_ views: some Sequence<InlineView>) -> Double? {
    views.filter { $0.face.state == .running && $0.shown }.map(\.every).min()
  }

  private var pace: Double? { Self.pace(stage.onScreen.map(\.content)) }

  /// Between two frames of the conversation the running views on screen are read again. Without one nothing is asked,
  /// and the next frame begins it again. It looks at the screen each second, so a young run that a person scrolls to
  /// moves at once.
  private func follow() {
    guard beat == nil, pace != nil else { return }
    beat = Task { [weak self] in
      var waited = 0.0
      while !Task.isCancelled, self?.pace != nil {
        try? await Task.sleep(for: .seconds(1))
        guard !Task.isCancelled else { return }
        waited += 1
        guard let pace = self?.pace, waited >= pace else { continue }
        waited = 0
        await self?.read()
      }
      if !Task.isCancelled { self?.beat = nil }
    }
  }

  func read() async {
    let turn = generation, before = slots
    let views = await onRead()
    guard !Task.isCancelled, turn == generation else { return }
    stage.refresh(views.filter { before[$0.id]?.content == slots[$0.id]?.content })
  }

  func cards(_ messages: some Sequence<Desktop.Message>, width: CGFloat) -> [InlineViewCard] {
    let turn = generation
    return messages.flatMap(\.inline).map { slot in
      let card = InlineViewCard(stage.current(slot), width: width, actions: .init(
        toggle: { [weak self] in if self?.generation == turn { self?.onShow($0, $1) } },
        quote: { [weak self] in if self?.generation == turn { self?.onQuote($0) } },
        open: { [weak self] _ in if self?.generation == turn { self?.open(slot) } },
        keep: { [weak self] in if self?.generation == turn { self?.onKeep($0, $1) } }))
      stage.add(card, id: slot.content.id)
      return card
    }
  }

  /// The same view in a window of its own, which gets every new value.
  @discardableResult
  func open(_ slot: InlineSlot<InlineView>, visibly: Bool = true) -> NSPanel {
    let content = stage.current(slot)
    if let panel = panels[content.id] { if visibly { panel.makeKeyAndOrderFront(nil) }; return panel }
    let least = InlineViewCard.head + InlineViewCard.body(content.kind, rows: content.rows) + InlineViewCard.foot
    let size = NSSize(width: 640, height: content.kind == .line ? max(360, least) : least)
    let turn = generation
    let card = InlineViewCard(content, width: size.width, height: size.height, actions: .init(
      toggle: { _, _ in }, quote: { [weak self] in if self?.generation == turn { self?.onQuote($0) } },
      keep: { [weak self] view, floating in
        guard let self, generation == turn else { return }
        panels[view.id]?.close()
        onKeep(view, floating)
      }))
    card.autoresizingMask = [.width, .height]
    let panel = NSPanel(contentRect: NSRect(origin: .zero, size: size), styleMask: [.titled, .closable, .resizable, .utilityWindow],
                        backing: .buffered, defer: true)
    panel.title = content.title
    panel.isReleasedWhenClosed = false
    panel.hidesOnDeactivate = false
    panel.contentMinSize = NSSize(width: 320, height: least)
    panel.backgroundColor = .textBackgroundColor
    panel.contentView?.addSubview(card)
    panel.center()
    stage.add(card, id: content.id)
    panels[content.id] = panel
    if visibly { panel.makeKeyAndOrderFront(nil) }
    return panel
  }

  /// Another conversation is open. Its views may have the same names, and its message box is another one.
  func leave() {
    generation = UUID()
    beat?.cancel()
    beat = nil
    panels.values.forEach { $0.close() }
    (panels, slots) = ([:], [:])
    stage.clear()
  }
}
