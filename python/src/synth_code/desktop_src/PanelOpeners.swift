import AppKit

/// A comparison, decision, search result or script panel of the session, as an entry of the list of panels.
struct PanelOpener: Equatable {
  let block: String
  let title: String
  /// On the screen now. Chosen, it closes.
  let shown: Bool
  /// The session keeps this panel already; the other ones are made when they are chosen.
  let placed: Bool

  private init(_ kind: PanelKind, _ detail: String?, block: String, shown: Bool, placed: Bool) {
    (self.block, self.shown, self.placed) = (block, shown, placed)
    title = [kind.heading, detail].compactMap { $0 }.filter { !$0.isEmpty }.joined(separator: " · ")
  }

  /// What the bridge's snapshot has panels for: those with a place, then the owner's last search.
  static func list(_ snapshot: Object, shown: (String) -> Bool) -> [PanelOpener] {
    let placed = (snapshot["views"] as? [Object] ?? []).compactMap { view -> PanelOpener? in
      guard let block = view["block"] as? String,
        let kind = (view["panel"] as? String).flatMap(PanelKind.init) else { return nil }
      return PanelOpener(kind, kind.subject(view), block: block, shown: shown(block), placed: true)
    }
    guard let search = snapshot["search"] as? Object, let block = search["block"] as? String,
      let query = search["query"] as? String else { return placed }
    return placed + [PanelOpener(.excerpt, query, block: block, shown: false, placed: false)]
  }
}

/// The list of panels in the menu bar, read again each time it opens.
@MainActor
final class PanelsMenu: NSMenu, NSMenuDelegate {
  private let list: () -> NSMenu?

  init(_ list: @escaping () -> NSMenu?) {
    self.list = list
    super.init(title: "Panels")
    delegate = self
  }

  required init(coder: NSCoder) { fatalError("Built in code") }

  func menuNeedsUpdate(_ menu: NSMenu) {
    removeAllItems()
    guard let listed = list(), listed.numberOfItems > 0 else {
      addItem(withTitle: "None", action: nil, keyEquivalent: "")
      return
    }
    for item in listed.items {
      listed.removeItem(item)
      addItem(item)
    }
  }
}
