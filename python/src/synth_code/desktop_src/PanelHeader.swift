import AppKit
import SwiftUI

enum VisualPanelTrust: String, Codable, Equatable, CaseIterable, Sendable {
  case compiledOnly = "compiled_only"
  case semanticallyVerified = "semantically_verified"
  case provisionalUnderstanding = "provisional_understanding"
  case timedCredit = "timed_credit"
  case humanApproved = "human_approved"
  case staleInvalidated = "stale_invalidated"

  var badgeText: String {
    switch self {
    case .compiledOnly: return "COMPILED ONLY"
    case .semanticallyVerified: return "VERIFIED"
    case .provisionalUnderstanding: return "PROVISIONAL"
    case .timedCredit: return "TIMED CREDIT"
    case .humanApproved: return "APPROVED"
    case .staleInvalidated: return "STALE · RE-CHECK"
    }
  }

  /// The words a person reads. `badgeText` is the word of the receipts.
  var label: String {
    self == .staleInvalidated ? "Stale" : badgeText.prefix(1) + badgeText.dropFirst().lowercased()
  }

  /// What the word stands for, where it alone does not say it.
  var help: String {
    self == .staleInvalidated ? "Stale · The evidence changed after the check" : label
  }

  var isInvalidatedOnTargetChange: Bool {
    self == .humanApproved || self == .semanticallyVerified
  }

  @MainActor
  var badgeTint: NSColor {
    switch self {
    case .compiledOnly: return Ink.color(0xf4c47a)
    case .semanticallyVerified: return Ink.color(0x7fd9b4)
    case .humanApproved: return Ink.mint
    case .provisionalUnderstanding, .timedCredit: return Ink.lavender
    case .staleInvalidated: return Ink.color(0xf0ba78)
    }
  }

  /// High-contrast semantic tint for light document panel headers (>= 4.5:1 on white paper).
  @MainActor
  var badgeTintLight: NSColor {
    switch self {
    case .compiledOnly: return Ink.color(0x815311)
    case .semanticallyVerified, .humanApproved: return Ink.color(0x146750)
    case .provisionalUnderstanding, .timedCredit: return Ink.color(0x4f4884)
    case .staleInvalidated: return Ink.color(0x925611)
    }
  }

  /// Semantic status dot/ring accent on dark surfaces.
  @MainActor
  var statusDotColor: NSColor {
    switch self {
    case .compiledOnly: return Ink.color(0xf4c47a)
    case .semanticallyVerified, .humanApproved: return Ink.color(0x7fd9b4)
    case .provisionalUnderstanding, .timedCredit: return Ink.lavender
    case .staleInvalidated: return Ink.color(0xf0ba78)
    }
  }
}

/// The one mark a panel header shows.
enum PanelHeaderMark: Equatable, Sendable {
  case none
  case standing(BlockState)
  case evidence(EvidenceContent)
  case trust(VisualPanelTrust)

  init(trust: VisualPanelTrust, state: BlockState?, evidence: EvidenceContent? = nil) {
    if let evidence {
      self = .evidence(evidence)
      return
    }
    switch (trust, state) {
    // Finished rows say nothing about evidence that has since been invalidated.
    case (.staleInvalidated, .some(let state)) where state.standing == .finished: self = .trust(trust)
    case (_, .some(let state)): self = .standing(state)
    // A panel nobody checked has no claim to show. The word stays in the title's tooltip.
    case (.compiledOnly, .none): self = .none
    case (_, .none): self = .trust(trust)
    }
  }
}

/// The name an owner knows an agent by.
enum PanelOwner {
  static func name(_ role: String) -> String? {
    switch role {
    case "core", "agent": return "Core"
    case "owner": return "You"
    case "manager": return "Manager"
    case "side", "advisor": return "Advisor"
    case "visualizer": return "Visualizer"
    default:
      // Anything but a plain word is an id.
      guard let first = role.first, role.allSatisfy({ $0.isLetter || $0 == " " }) else { return nil }
      return first.uppercased() + role.dropFirst()
    }
  }
}

/// The state mark in a panel header. A click on it drags the panel, as on the rest of the header.
@MainActor
final class PanelStandingMark: NSHostingView<StateMark> {
  private(set) var state: BlockState?
  private(set) var evidence: EvidenceContent?

  init() { super.init(rootView: StateMark { _ in BlockState.unread.face(now: .now) }) }

  @available(*, unavailable)
  required init?(coder: NSCoder) { nil }

  @available(*, unavailable)
  required init(rootView: StateMark) { fatalError("init() builds the mark") }

  /// Wide enough for the longest age or word the shown state can reach.
  var width: CGFloat {
    if let evidence {
      let font = NSFont.monospacedDigitSystemFont(ofSize: 11, weight: .medium)
      return ceil(evidence.labels.map { ($0 as NSString).size(withAttributes: [.font: font]).width }.max() ?? 0) + 8
    }
    return state?.standing == .stale ? 134 : ceil(fittingSize.width) + 6
  }

  func show(_ next: BlockState?) {
    isHidden = next == nil
    evidence = nil
    guard let next, next != state else { return }
    state = next
    rootView = StateMark { next.face(now: $0) }
  }

  func show(_ next: EvidenceContent) {
    isHidden = false
    state = nil
    guard next != evidence else { return }
    evidence = next
    rootView = StateMark { next.face(now: $0) }
  }

  override func hitTest(_ point: NSPoint) -> NSView? { nil }
}
