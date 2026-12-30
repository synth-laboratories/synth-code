import AppKit

/// Where something live stands in the conversation, and the height it keeps from its first moment to its end.
///
/// The conversation is laid out from places alone. New data go to the view that already stands there, so a value that
/// arrives moves no text, scrolls nothing and makes no other view again.
struct InlinePlace: Equatable, Sendable {
  let id: String
  let height: CGFloat
}

/// What a live view shows. Its place follows from how it was defined and from whether the person closed it, not from its data.
protocol InlineContent: Equatable {
  var place: InlinePlace { get }
}

/// A live view as a row of the conversation holds it. Two rows are the same as long as nothing in the conversation moves.
struct InlineSlot<Content: InlineContent>: Equatable {
  let content: Content
  static func == (one: InlineSlot, other: InlineSlot) -> Bool { one.content.place == other.content.place }
}

@MainActor
protocol InlineStanding: NSView {
  associatedtype Content: InlineContent
  func show(_ content: Content)
}

/// Hands new data to the views that stand in the conversation. A view that is not on screen is not drawn: AppKit asks
/// only the visible ones.
@MainActor
final class InlineStage<View: InlineStanding> {
  private var latest = [String: View.Content]()
  private var standing = [(id: String, view: () -> View?)]()

  /// The newest data. A view changes only when its own data did.
  func take(_ contents: some Sequence<View.Content>) {
    standing.removeAll { $0.view() == nil }
    for content in contents where latest[content.place.id] != content {
      latest[content.place.id] = content
      for (id, view) in standing where id == content.place.id { view()?.show(content) }
    }
  }

  /// Newer data of views that stand here. One with another height waits for the conversation to be laid out again.
  func refresh(_ contents: some Sequence<View.Content>) {
    take(contents.filter { latest[$0.place.id]?.place == $0.place })
  }

  /// The views that a person can see now.
  var onScreen: [View] {
    standing.compactMap { $0.view() }.filter { $0.window?.isVisible == true && !$0.visibleRect.isEmpty }
  }

  /// What a view made now shows. The row that holds SLOT may be older than the data.
  func current(_ slot: InlineSlot<View.Content>) -> View.Content {
    guard let newest = latest[slot.content.place.id], newest.place == slot.content.place else { return slot.content }
    return newest
  }

  /// Another conversation is open.
  func clear() {
    latest = [:]
    standing = []
  }

  func add(_ view: View, id: String) {
    standing.append((id, { [weak view] in view }))
  }
}
