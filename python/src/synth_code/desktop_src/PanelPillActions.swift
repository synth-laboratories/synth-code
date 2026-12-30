import AppKit

extension VisualPanelDescriptor {
  /// What a pill shows until the runtime answers: only what the app itself knows of the panel.
  var pillFace: PillFace {
    PillFace(name: title, state: trust == .staleInvalidated ? .stale : dataPanel?.state?.pill ?? .waiting)
  }
}

extension AutomationState {
  var pill: PillState {
    switch self {
    case .running: .running
    case .waiting, .paused: .waiting
    case .stale: .stale
    case .failed: .failed
    case .done, .cancelled: .done
    }
  }
}

extension Desktop {
  func keepAsPill(_ view: InlineView, floating: Bool) {
    mux.pills.keep(PillThing(of: .view, id: view.id), as: view.face, at: floating ? .over(window) : nil)
  }

  func keepAsPill(_ automation: AutomationDrawerRow, floating: Bool) {
    mux.pills.keep(PillThing(of: .automation, id: automation.id), as: PillFace(name: automation.label, state: automation.state.pill),
                   at: floating ? .over(window) : nil)
  }

  /// A click on the pill of a view: the same window as from its card. False while the conversation has not loaded that card.
  func openView(_ id: String) -> Bool { inlineViews.open(id: id) }

  /// What stands in the message box for a panel that is not there yet. The person ends the sentence.
  static let panelRequest = "Make a panel in this app that shows "

  /// Adds "New panel…" at the end of the list of panels. Where nobody can write a message, nobody can choose it.
  func addNewPanel(to menu: NSMenu) {
    if menu.numberOfItems > 0 { menu.addItem(.separator()) }
    let item = menu.addItem(withTitle: "New panel…", action: canWriteMessage ? #selector(newPanel(_:)) : nil, keyEquivalent: "")
    item.target = canWriteMessage ? self : nil
  }

  /// Puts the request behind what is typed already. Nothing is sent.
  @objc func newPanel(_ sender: Any?) {
    guard canWriteMessage, openMessageBox() else { return }
    guard let message = MessageDraft.adding(Self.panelRequest, to: input.stringValue, limit: ComposerField.maxDraftBytes),
      input.replaceText(message) else { return }
    input.window?.makeFirstResponder(input)
    input.currentEditor()?.selectedRange = NSRange(location: (message as NSString).length, length: 0)
  }
}

extension PanelPillWindows {
  /// A click on a pill opens its panel beside the place where that panel lives.
  func open(in mux: VisualPanelMux, pill: NSWindow) {
    mux.pills.onOpen = { [weak mux, weak pill] panelId in
      guard let mux, let pill else { return }
      _ = mux.show(panelId, beside: mux.home(pill: pill))
    }
  }
}
