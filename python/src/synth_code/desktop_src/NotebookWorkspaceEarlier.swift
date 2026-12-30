// The days before today, under today: each one a page with an editor and a save of its own, loaded as a person scrolls.
import AppKit

/// The earlier days of the notebook that have words, the last one first.
struct NotebookEarlierDays {
  private var pages: [NotebookPage] = [], today: String?
  private(set) var days: [NotebookPage] = []

  /// Takes the days from VALUE. There are none under a page that is not today.
  mutating func read(_ value: NotebookResponse?) {
    let title = value?.today == true ? value?.pageTitle : nil
    let listed = title == nil ? [] : value?.pages ?? []
    guard title != today || listed != pages else { return }
    (today, pages) = (title, listed)
    days = pages.filter { page in
      page.empty != true && title.map { page.title < $0 } == true && NotebookDay.date(page.title) != nil
    }.sorted { $0.title > $1.title }
  }
}

/// The room of the days in the outline. The days themselves stand over it, so that a list that is drawn again does not
/// take the keyboard from them.
final class NotebookEarlierRow: NSTableRowView {
  override func hitTest(_ point: NSPoint) -> NSView? { nil }
  override func drawSelection(in dirtyRect: NSRect) {}
  override func drawBackground(in dirtyRect: NSRect) {}
}

@MainActor
extension NotebookWorkspace {
  /// Also a page that is alone, a list of results and a page beside have none.
  var showsEarlier: Bool { host == nil && matches == nil && zoomID == nil && !earlier.days.isEmpty }
  /// The last row.
  var earlierRow: Int? { showsEarlier ? table.numberOfRows - 1 : nil }

  /// A day that is not near what is seen. It is read again when it comes there, so a save does not read a whole
  /// journal.
  var isFarDay: Bool {
    guard let main = host, let pane = main.daysView.panes.first(where: { $0.page === self }) else { return false }
    let seen = main.tableScroll.contentView.bounds
    return !main.table.convert(pane.bounds, from: pane).intersects(seen.insetBy(dx: 0, dy: -seen.height / 2))
  }

  /// Puts the days where their row is, and loads the next one when the end of them comes near.
  func showEarlierDays() {
    guard host == nil else { return }
    daysView.isHidden = !showsEarlier
    if response != nil, earlier.days.isEmpty, matches == nil { return daysView.keep([]) }
    guard let row = earlierRow, row > visibleBlocks.count else { return }
    if daysView.superview !== table {
      table.addSubview(daysView)
      daysView.onHeight = { [weak self] in self?.daysChanged() }
    }
    let place = table.rect(ofRow: row), view = tableScroll.contentView.bounds
    if daysView.frame != place { daysView.frame = place }
    // While the outline is drawn anew nothing is asked for.
    if updating { return DispatchQueue.main.async { [weak self] in self?.showEarlierDays() } }
    if let revision = response?.revision {
      for pane in daysView.panes where pane.page.response != nil {
        pane.page.catchUp(to: revision)
        pane.page.askAuthors()
      }
    }
    // A day without words stays while it is open, for the person who writes in it.
    let named = Set((response?.pages ?? []).map { $0.id + $0.title })
    if let gone = daysView.panes.first(where: { !named.contains($0.pageID + ($0.day ?? "")) }) {
      return removeDay(gone.pageID)
    }
    let open = daysView.panes, last = open.last?.day
    let shown = Set(open.map(\.pageID))
    // A day that had no words when the days around it were loaded.
    for day in earlier.days where !shown.contains(day.id) && last.map({ day.title > $0 }) == true {
      addDay(day, at: daysView.panes.firstIndex { ($0.day ?? "") < day.title } ?? daysView.panes.count)
    }
    let isRead = open.last.map { $0.page.response != nil } ?? true
    guard isRead, place.maxY < view.maxY + view.height / 2,
      let next = earlier.days.first(where: { day in !shown.contains(day.id) && last.map { day.title <= $0 } != false })
    else { return }
    addDay(next, at: daysView.panes.count)
  }

  /// The height of the days changed, and with it the height of their row.
  private func daysChanged() {
    guard let row = earlierRow else { return }
    NSAnimationContext.runAnimationGroup { context in
      context.duration = 0
      table.noteHeightOfRows(withIndexesChanged: IndexSet(integer: row))
    }
    showEarlierDays()
  }

  private func addDay(_ day: NotebookPage, at index: Int) {
    let pane = NotebookBesidePane(pageID: day.id, day: day.title, host: self)
    pane.onOpen = { [weak self, weak pane] in
      guard let pane else { return }
      pane.page.afterSave { self?.navigate(pageID: day.id, blockID: pane.page.state.blockID) }
    }
    daysView.add(pane, at: index)
    daysView.layoutSubtreeIfNeeded()
    pane.start(at: nil)
  }

  func removeDay(_ pageID: String) {
    let kept = daysView.panes.map(\.pageID).filter { $0 != pageID }
    daysView.keep(kept.map { NotebookBesideTarget(pageID: $0, blockID: nil) })
    daysChanged()
  }
}
