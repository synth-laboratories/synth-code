import AppKit
import CryptoKit
import OSLog
import UserNotifications

/// What the system shows of one thread. A newer notice takes the place of the older one with its id.
struct ThreadNotice: Equatable {
  let id: String
  let title: String
  let news: ThreadNews
}

enum NoticePermission { case unasked, allowed, refused }

/// The notifications of the system. A check plays them.
@MainActor
protocol NoticeCenter: AnyObject {
  /// The person clicked the notice with this id.
  var onOpen: (String) -> Void { get set }
  func permission() async -> NoticePermission
  /// Asks the person. The system does this once and keeps the answer.
  func ask() async throws -> Bool
  func show(_ notice: ThreadNotice) async throws
  func withdraw(_ id: String)
}

/// Tells the person about a thread that they are not looking at. It never makes a sound.
@MainActor
final class Notifier {
  struct Place {
    let active: Bool
    let open: Destination?
  }

  private static let off = "notificationsOff"
  private static let log = Logger(subsystem: "dev.synth.sideangel", category: "notifications")
  private let center: (any NoticeCenter)?
  private let place: () -> Place
  /// The last notice of each thread that is not shown yet. An opened thread takes its own away.
  private var wanted = [String: ThreadNotice]()
  private var asking: Task<Bool, Never>?

  /// CENTER is `nil` in a program without a bundle: the system takes no notices from it.
  init(center: (any NoticeCenter)?, place: @escaping () -> Place, open: @escaping (String) -> Void) {
    (self.center, self.place) = (center, place)
    center?.onOpen = open
  }

  var isOn: Bool {
    get { !UserDefaults.standard.bool(forKey: Self.off) }
    set {
      UserDefaults.standard.set(!newValue, forKey: Self.off)
      if !newValue { wanted.removeAll() }
    }
  }

  /// The id says nothing of the thread to whoever reads the system's list.
  static func id(_ thread: Destination) -> String {
    SHA256.hash(data: Data(ThreadStates.key(thread).utf8)).map { String(format: "%02x", $0) }.joined()
  }

  /// The task ends when the notice is shown or dropped. `nil`: there is nothing to tell.
  @discardableResult
  func tell(_ thread: Destination, title: String, _ news: ThreadNews) -> Task<Void, Never>? {
    let place = place()
    guard let center, isOn, !(place.active && place.open == thread) else { return nil }
    let notice = ThreadNotice(id: Self.id(thread), title: title, news: news)
    wanted[notice.id] = notice
    return Task { await deliver(notice, by: center) }
  }

  /// THREAD is open now.
  func withdraw(_ thread: Destination) {
    let id = Self.id(thread)
    wanted[id] = nil
    center?.withdraw(id)
  }

  private func deliver(_ notice: ThreadNotice, by center: any NoticeCenter) async {
    let allowed = switch await center.permission() {
    case .allowed: true
    case .refused: false
    case .unasked: await ask(center)
    }
    // The thread was opened or has newer news since.
    guard wanted[notice.id] == notice else { return }
    guard allowed else { wanted[notice.id] = nil; return }
    do {
      try await center.show(notice)
    } catch {
      Self.log.error("notification not shown: \(error.localizedDescription)")
    }
    switch wanted[notice.id] {
    case notice: wanted[notice.id] = nil
    case nil: center.withdraw(notice.id)  // It was opened while the system took the notice.
    default: break  // Newer news replaces it.
    }
  }

  /// Two threads with news at once ask one time.
  private func ask(_ center: any NoticeCenter) async -> Bool {
    let task = asking ?? Task {
      do { return try await center.ask() } catch {
        Self.log.error("notifications not allowed: \(error.localizedDescription)")
        return false
      }
    }
    asking = task
    return await task.value
  }
}

/// The Mac's own notification center.
@MainActor
final class SystemNotices: NSObject, NoticeCenter, UNUserNotificationCenterDelegate {
  var onOpen: (String) -> Void = { _ in }
  private let center: UNUserNotificationCenter

  /// `nil` outside an app bundle, where the system's center ends the program.
  static func ofThisApp() -> SystemNotices? {
    guard Bundle.main.bundleURL.pathExtension == "app", Bundle.main.bundleIdentifier != nil else { return nil }
    return SystemNotices(.current())
  }

  private init(_ center: UNUserNotificationCenter) {
    self.center = center
    super.init()
    center.delegate = self
  }

  func permission() async -> NoticePermission {
    switch await center.notificationSettings().authorizationStatus {
    case .notDetermined: .unasked
    case .denied: .refused
    default: .allowed
    }
  }

  func ask() async throws -> Bool { try await center.requestAuthorization(options: [.alert]) }

  static func content(_ notice: ThreadNotice) -> UNMutableNotificationContent {
    let content = UNMutableNotificationContent()
    content.title = notice.title
    content.body = notice.news.word
    content.sound = nil
    return content
  }

  func show(_ notice: ThreadNotice) async throws {
    try await center.add(UNNotificationRequest(identifier: notice.id, content: Self.content(notice), trigger: nil))
  }

  func withdraw(_ id: String) {
    center.removePendingNotificationRequests(withIdentifiers: [id])
    center.removeDeliveredNotifications(withIdentifiers: [id])
  }

  /// The app is in front with another thread open.
  nonisolated func userNotificationCenter(
    _ center: UNUserNotificationCenter, willPresent notification: UNNotification
  ) async -> UNNotificationPresentationOptions { [.banner, .list] }

  nonisolated func userNotificationCenter(
    _ center: UNUserNotificationCenter, didReceive response: UNNotificationResponse
  ) async {
    guard response.actionIdentifier == UNNotificationDefaultActionIdentifier else { return }
    let id = response.notification.request.identifier
    await MainActor.run { onOpen(id) }
  }
}
