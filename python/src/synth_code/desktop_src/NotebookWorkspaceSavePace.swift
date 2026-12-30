// SUB-868. When the open block's text goes to the project while a person writes.
import Foundation

/// Each save is a revision of the whole project, which nothing takes back. The draft is on this Mac after every key,
/// so a long stretch of writing is saved ever more seldom, and a rest saves it soon.
struct NotebookSavePace {
  /// How long a person stops before the text is saved.
  var pause: TimeInterval = 1.2
  /// How long the first save of a stretch keeps off the next one. Each further save doubles it.
  var interval: TimeInterval = 10
  /// A person who stops this long has their text saved, however lately it was.
  var rest: TimeInterval = 10
  /// The longest time between two saves of a stretch that goes on.
  var longest: TimeInterval = 120
  /// How long quitting waits for the last save. The draft is on this Mac either way.
  var quitting: TimeInterval = 2
  /// How long a change is sent again while other programs write between.
  var again: TimeInterval = 10

  /// How long after a key at NOW the text is saved, when no other key follows. SAVES counts those of this stretch.
  func wait(saves: Int, last: TimeInterval, now: TimeInterval) -> TimeInterval {
    guard saves > 0 else { return pause }
    let gap = min(max(longest, interval), interval * pow(2, Double(min(saves, 32) - 1)))
    return max(pause, min(rest, last + gap - now))
  }
}
