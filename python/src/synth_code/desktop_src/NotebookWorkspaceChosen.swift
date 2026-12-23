// SUB-867. What a person has chosen, with several pages open: what an agent, a panel or a file gets is this and no other.
import AppKit

@MainActor
extension NotebookWorkspace {
  /// The page that has the keyboard. While a panel has it, for example the palette, the one that had it before.
  var pageInHand: NotebookWorkspace {
    if let focus = window?.firstResponder as? NSView, focus.isDescendant(of: notebook) {
      lastBeside = besideView.panes.first { focus.isDescendant(of: $0) }?.page
    }
    return besideView.panes.first { $0.page === lastBeside }?.page ?? self
  }

  /// What a panel, the palette and the menu bar work on.
  var currentSelection: NotebookSelection? { pageInHand.ownSelection }

  /// A button or a menu of this page was used, so this is the page in hand, also for the panel that opens.
  func takeInHand() {
    let main = host ?? self
    guard main.pageInHand !== self else { return }
    window?.makeFirstResponder(table)
    main.lastBeside = host == nil ? nil : self
  }

  /// A line in words, for the person who is about to send it: its page and its number there.
  func place(of blockID: String) -> String? {
    for page in family {
      if let line = page.response?.blocks.firstIndex(where: { $0.id == blockID }), let title = page.response?.pageTitle {
        return NotebookDay.shown(title, .long) + ", line \(line + 1)"
      }
    }
    return nil
  }
}
