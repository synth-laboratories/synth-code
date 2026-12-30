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

  /// The title of the page of the day that DATE is in.
  static func title(_ date: Date) -> String {
    var calendar = Calendar(identifier: .gregorian)
    calendar.timeZone = .current
    let day = calendar.dateComponents([.year, .month, .day], from: date)
    return String(format: "%04d-%02d-%02d", day.year ?? 0, day.month ?? 0, day.day ?? 0)
  }

  static func tomorrow(_ now: Date = Date()) -> Date {
    Calendar.current.date(byAdding: .day, value: 1, to: now) ?? now
  }

  /// The title of the day that a person typed: as pages are named, or as the system writes a date in their language.
  static func typed(_ text: String, locale: Locale = .current) -> String? {
    let words = text.trimmingCharacters(in: .whitespacesAndNewlines)
    if date(words) != nil { return words }
    let format = DateFormatter()
    format.locale = locale
    format.isLenient = false
    format.timeStyle = .none
    for style in [DateFormatter.Style.full, .long, .medium, .short] {
      format.dateStyle = style
      if let day = format.date(from: words) { return date(title(day)) == nil ? nil : title(day) }
    }
    return nil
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

  /// True when TITLE names a calendar day page (`YYYY-MM-DD`).
  static func isDailyNote(_ title: String) -> Bool { date(title) != nil }

  /// True when TITLE is the page for NOW's calendar day.
  static func isToday(_ title: String, now: Date = Date()) -> Bool { title == Self.title(now) }

  /// True when TITLE is the page for the day before NOW.
  static func isYesterday(_ title: String, now: Date = Date()) -> Bool {
    guard let prev = Calendar.current.date(byAdding: .day, value: -1, to: now) else { return false }
    return title == Self.title(prev)
  }

  /// Concise relative label ("Today", "Yesterday", "Tomorrow") for adjacent daily notes.
  static func relativeBadge(_ title: String, now: Date = Date()) -> String? {
    if isToday(title, now: now) { return "Today" }
    if isYesterday(title, now: now) { return "Yesterday" }
    if title == Self.title(Self.tomorrow(now)) { return "Tomorrow" }
    return nil
  }

  /// Short weekday abbreviation (e.g. "Tue") for chronological daily-note headers.
  static func weekdayShort(_ title: String, locale: Locale = .current) -> String? {
    guard let day = date(title) else { return nil }
    let format = DateFormatter()
    format.locale = locale
    format.setLocalizedDateFormatFromTemplate("EEE")
    return format.string(from: day)
  }
}
