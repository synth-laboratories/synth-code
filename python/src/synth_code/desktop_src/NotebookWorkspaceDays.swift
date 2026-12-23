// The page of a day is stored under its date, 2026-12-22, and links name it so. A person reads a written date.
import Foundation

enum NotebookDay {
  enum Length { case long, short }

  /// The day that a page title names. Any other title is not a day.
  static func date(_ title: String) -> Date? {
    guard title.utf8.count == 10, title.utf8.allSatisfy({ $0 == 45 || (48...57).contains($0) }) else { return nil }
    let parts = title.split(separator: "-", omittingEmptySubsequences: false)
    guard parts.map(\.count) == [4, 2, 2], let year = Int(parts[0]), let month = Int(parts[1]), let day = Int(parts[2])
    else { return nil }
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = .current
    let named = DateComponents(calendar: calendar, year: year, month: month, day: day, hour: 12)
    return named.isValidDate ? named.date : nil
  }

  /// TITLE as it is shown: a day in the system's own format and the person's language, anything else as it is.
  static func shown(_ title: String, _ length: Length, locale: Locale = .current) -> String {
    guard let day = date(title) else { return title }
    let format = DateFormatter()
    format.locale = locale
    format.dateStyle = length == .long ? .full : .medium
    format.timeStyle = .none
    return format.string(from: day)
  }
}
