import AppKit

/// Permissioned cross-thread links and peer inbox state sent by the bridge
/// (`thread_link_summary` in `desktop_thread_links.py`).
struct ThreadLinksState: Equatable, Sendable {
  /// Only the owner bridge can attach a delivery. A pasted header alone is an ordinary prompt.
  struct Incoming: Equatable, Sendable {
    let source: String
    let receipt: String
    let sequence: Int
    let title: String
    let body: String

    init?(_ row: Object) {
      guard row["role"] as? String == "user", row["recipient"] as? String == "core",
        let peer = row["peer"] as? Object,
        let source = peer["source_run"] as? String, !source.isEmpty,
        let grant = peer["grant_id"] as? String, !grant.isEmpty,
        let scope = peer["scope"] as? String, scope == "message" || scope == "steer",
        let seq = ThreadLinksState.intValue(peer["delivered_seq"]), seq > 0,
        let text = row["text"] as? String, let breakAt = text.firstIndex(of: "\n"),
        text[..<breakAt] == "[Peer thread \(source) · grant \(grant) · \(scope)]"
      else { return nil }
      let quoted = text[text.index(after: breakAt)...]
      guard !quoted.isEmpty, quoted.split(separator: "\n", omittingEmptySubsequences: false)
        .allSatisfy({ $0.hasPrefix("│ ") }) else { return nil }
      self.source = source
      sequence = seq
      title = scope == "message" ? "Linked thread" : "Thread steer"
      receipt = "Delivered · seq \(seq)\n\(text[..<breakAt])"
      body = String(quoted)
    }
  }

  struct Grant: Equatable, Sendable {
    let grantID: String
    let direction: String
    let peerRun: String
    let scopes: [String]
    let active: Bool
    let grantedAt: String

    init(grantID: String, direction: String, peerRun: String, scopes: [String], active: Bool, grantedAt: String) {
      self.grantID = grantID
      self.direction = direction
      self.peerRun = peerRun
      self.scopes = scopes
      self.active = active
      self.grantedAt = grantedAt
    }

    init?(_ row: Object) {
      guard let grantID = row["grant_id"] as? String, !grantID.isEmpty,
            let peerRun = row["peer_run"] as? String, !peerRun.isEmpty else { return nil }
      self.grantID = grantID
      let rawDirection = (row["direction"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
      direction = (rawDirection?.isEmpty == false) ? rawDirection! : "outbound"
      self.peerRun = peerRun
      scopes = (row["scopes"] as? [String] ?? []).filter { !$0.isEmpty }
      active = (row["active"] as? Bool) ?? true
      grantedAt = row["granted_at"] as? String ?? ""
    }

    var isOutbound: Bool { direction == "outbound" }
    var directionArrow: String { isOutbound ? "→" : "←" }
    var canMessage: Bool { isOutbound && active && (scopes.contains("message") || scopes.contains("steer")) }
    var canSteer: Bool { isOutbound && active && scopes.contains("steer") }
  }

  struct DeliveryReceipt: Equatable, Sendable {
    let deliveredToRuntime: Bool
    let deliveredSeq: Int?
    let deliveryStatus: String

    init(
      deliveredToRuntime: Bool = false,
      deliveredSeq: Int? = nil,
      deliveryStatus: String = "inbox_only"
    ) {
      self.deliveredToRuntime = deliveredToRuntime
      self.deliveredSeq = deliveredSeq
      self.deliveryStatus = deliveryStatus
    }

    init?(_ row: Object) {
      let hasDelivery = row["delivered_to_runtime"] != nil
        || row["delivered_seq"] != nil
        || row["delivery_status"] != nil
      guard hasDelivery else { return nil }
      deliveredToRuntime = ThreadLinksState.boolValue(row["delivered_to_runtime"]) ?? false
      deliveredSeq = ThreadLinksState.intValue(row["delivered_seq"])
      let rawStatus = (row["delivery_status"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
      deliveryStatus = (rawStatus?.isEmpty == false) ? rawStatus! : "inbox_only"
    }

    var isRefused: Bool { !deliveredToRuntime && deliveryStatus.hasPrefix("refused:") }

    var statusText: String {
      if deliveredToRuntime {
        if let seq = deliveredSeq { return "Delivered · seq \(seq)" }
        return "Delivered"
      }
      if deliveryStatus.hasPrefix("refused:") {
        return "Saved to inbox · delivery refused"
      }
      if deliveryStatus == "inbox_only" {
        return "Queued in inbox"
      }
      return "Queued in inbox"
    }
  }

  struct PeerMessage: Equatable, Sendable {
    let messageID: String
    let sourceRun: String
    let scope: String
    let body: String
    let sentAt: String
    let acknowledged: Bool
    let deliveredToRuntime: Bool
    let deliveredSeq: Int?
    let deliveryStatus: String

    init(
      messageID: String,
      sourceRun: String,
      scope: String,
      body: String,
      sentAt: String,
      acknowledged: Bool,
      deliveredToRuntime: Bool = false,
      deliveredSeq: Int? = nil,
      deliveryStatus: String = "inbox_only"
    ) {
      self.messageID = messageID
      self.sourceRun = sourceRun
      self.scope = scope
      self.body = body
      self.sentAt = sentAt
      self.acknowledged = acknowledged
      self.deliveredToRuntime = deliveredToRuntime
      self.deliveredSeq = deliveredSeq
      self.deliveryStatus = deliveryStatus
    }

    init?(_ row: Object) {
      guard let messageID = row["message_id"] as? String, !messageID.isEmpty,
            let sourceRun = row["source_run"] as? String, !sourceRun.isEmpty,
            let body = row["body"] as? String else { return nil }
      self.messageID = messageID
      self.sourceRun = sourceRun
      let rawScope = (row["scope"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
      scope = (rawScope?.isEmpty == false) ? rawScope! : "message"
      self.body = body
      sentAt = row["sent_at"] as? String ?? ""
      acknowledged = ThreadLinksState.boolValue(row["acknowledged"]) ?? false
      deliveredToRuntime = ThreadLinksState.boolValue(row["delivered_to_runtime"]) ?? false
      deliveredSeq = ThreadLinksState.intValue(row["delivered_seq"])
      let rawStatus = (row["delivery_status"] as? String)?.trimmingCharacters(in: .whitespacesAndNewlines)
      deliveryStatus = (rawStatus?.isEmpty == false) ? rawStatus! : "inbox_only"
    }

    var deliveryReceipt: DeliveryReceipt {
      DeliveryReceipt(
        deliveredToRuntime: deliveredToRuntime,
        deliveredSeq: deliveredSeq,
        deliveryStatus: deliveryStatus
      )
    }

    var deliveryBadgeLabel: String {
      if deliveredToRuntime { return deliveredSeq.map { "Live · #\($0)" } ?? "Live" }
      return deliveryReceipt.isRefused ? "Refused" : "Inbox"
    }
  }

  struct MessageablePeer: Equatable, Sendable {
    let peerRun: String
    let canSteer: Bool
  }

  let currentRun: String
  let linkedCount: Int
  let unreadCount: Int
  let grants: [Grant]
  let inbox: [PeerMessage]
  let lastDelivery: DeliveryReceipt?

  static let empty = ThreadLinksState(
    currentRun: "",
    linkedCount: 0,
    unreadCount: 0,
    grants: [],
    inbox: [],
    lastDelivery: nil
  )

  init(
    currentRun: String,
    linkedCount: Int,
    unreadCount: Int,
    grants: [Grant],
    inbox: [PeerMessage],
    lastDelivery: DeliveryReceipt? = nil
  ) {
    self.currentRun = currentRun
    self.linkedCount = linkedCount
    self.unreadCount = unreadCount
    self.grants = grants
    self.inbox = inbox
    self.lastDelivery = lastDelivery
  }

  init?(_ row: Object?, lastDelivery: DeliveryReceipt? = nil) {
    guard let row else { return nil }
    let hasShape = row["current_run"] != nil || row["grants"] != nil || row["inbox"] != nil
      || row["linked_count"] != nil || row["unread_count"] != nil
    guard hasShape else { return nil }
    currentRun = row["current_run"] as? String ?? ""
    let decodedGrants = (row["grants"] as? [Object] ?? []).compactMap(Grant.init)
    let decodedInbox = (row["inbox"] as? [Object] ?? []).compactMap(PeerMessage.init)
    grants = decodedGrants
    inbox = decodedInbox
    linkedCount = Self.intValue(row["linked_count"]) ?? decodedGrants.filter(\.active).count
    unreadCount = Self.intValue(row["unread_count"]) ?? decodedInbox.filter { !$0.acknowledged }.count
    self.lastDelivery = lastDelivery
  }

  static func fromResponse(_ response: Object) -> ThreadLinksState? {
    let receipt: DeliveryReceipt? = {
      if let topLevel = DeliveryReceipt(response) { return topLevel }
      if let messageRow = response["message"] as? Object {
        if let explicit = DeliveryReceipt(messageRow) { return explicit }
        if let parsedMessage = PeerMessage(messageRow) { return parsedMessage.deliveryReceipt }
      }
      return nil
    }()
    if let nested = response["thread_links"] as? Object,
       let parsed = ThreadLinksState(nested, lastDelivery: receipt)
    {
      return parsed
    }
    return ThreadLinksState(response, lastDelivery: receipt)
  }

  enum Delivery: Int {
    case inbox, core, steer
    var live: Bool { self != .inbox }
  }

  var activeGrants: [Grant] { grants.filter(\.active) }

  var unreadMessageIDs: [String] { inbox.filter { !$0.acknowledged }.map(\.messageID) }

  var messageablePeers: [MessageablePeer] {
    var order = [String]()
    var steerByPeer = [String: Bool]()
    for grant in grants where grant.canMessage {
      if steerByPeer[grant.peerRun] == nil { order.append(grant.peerRun) }
      steerByPeer[grant.peerRun] = (steerByPeer[grant.peerRun] ?? false) || grant.canSteer
    }
    return order.map { MessageablePeer(peerRun: $0, canSteer: steerByPeer[$0] ?? false) }
  }

  var headerTitle: String { "Thread links · \(linkedCount) active" }

  var badgeTitle: String {
    switch (linkedCount > 0, unreadCount > 0) {
    case (false, false): return "Links"
    case (true, false): return "Links · \(linkedCount)"
    case (false, true): return "Links · \(unreadCount) unread"
    case (true, true): return "Links · \(linkedCount) · \(unreadCount) unread"
    }
  }

  static func scopesForSelection(_ index: Int) -> [String] {
    switch index {
    case 1: return ["read", "message"]
    case 2: return ["read", "message", "steer"]
    default: return ["read"]
    }
  }

  private static func isBool(_ value: Any?) -> Bool {
    guard let number = value as? NSNumber else { return false }
    return CFGetTypeID(number) == CFBooleanGetTypeID()
  }

  private static func boolValue(_ value: Any?) -> Bool? {
    if let flag = value as? Bool { return flag }
    if isBool(value), let number = value as? NSNumber { return number.boolValue }
    return nil
  }

  private static func intValue(_ value: Any?) -> Int? {
    if isBool(value) { return nil }
    return (value as? NSNumber)?.intValue
  }
}

@MainActor
private final class ThreadLinksFlippedView: NSView {
  override var isFlipped: Bool { true }
}

@MainActor
private final class ThreadLinksDividerView: NSView {
  override func draw(_ dirtyRect: NSRect) {
    NSColor.labelColor.withAlphaComponent(0.085).setFill()
    bounds.fill()
  }
}

/// Compact pill strip for thread link scopes (`Read`, `Message`, `Steer`).
@MainActor
private final class ThreadScopePillStrip: NSView {
  override var isFlipped: Bool { true }

  var scopes = [String]() {
    didSet {
      guard scopes != oldValue else { return }
      setAccessibilityLabel(scopes.map(Self.label(for:)).joined(separator: ", "))
      needsDisplay = true
    }
  }

  override init(frame: NSRect) {
    super.init(frame: frame)
    setAccessibilityElement(true)
    setAccessibilityRole(.group)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  static func label(for scope: String) -> String {
    switch scope.lowercased() {
    case "read": return "Read"
    case "message": return "Message"
    case "steer": return "Steer"
    default: return scope.capitalized
    }
  }

  private static func style(for scope: String) -> (ink: NSColor, fill: NSColor, border: NSColor, weight: NSFont.Weight) {
    switch scope.lowercased() {
    case "steer":
      let c = StateTone.warn.color
      return (c, c.withAlphaComponent(0.14), c.withAlphaComponent(0.45), .semibold)
    case "message":
      let c = StateTone.accent.color
      return (c, c.withAlphaComponent(0.13), c.withAlphaComponent(0.42), .medium)
    default:
      let c = WorkspaceType.muted
      return (c, WorkspaceType.edge.withAlphaComponent(0.10), WorkspaceType.edge.withAlphaComponent(0.32), .regular)
    }
  }

  var preferredWidth: CGFloat {
    guard !scopes.isEmpty else { return 0 }
    let padX: CGFloat = 6
    let gap: CGFloat = 5
    var total: CGFloat = 0
    for (index, scope) in scopes.enumerated() {
      if index > 0 { total += gap }
      let spec = Self.style(for: scope)
      let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 10.5, weight: spec.weight)]
      let size = NSAttributedString(string: Self.label(for: scope), attributes: attrs).size()
      total += ceil(size.width) + padX * 2
    }
    return total
  }

  override func draw(_ dirtyRect: NSRect) {
    guard !scopes.isEmpty else { return }
    let pillHeight: CGFloat = 19
    let pillY = floor((bounds.height - pillHeight) / 2)
    let padX: CGFloat = 6
    let gap: CGFloat = 5
    var x: CGFloat = 0

    for (index, scope) in scopes.enumerated() {
      if index > 0 { x += gap }
      let spec = Self.style(for: scope)
      let attrs: [NSAttributedString.Key: Any] = [
        .font: NSFont.systemFont(ofSize: 10.5, weight: spec.weight),
        .foregroundColor: spec.ink,
      ]
      let title = NSAttributedString(string: Self.label(for: scope), attributes: attrs)
      let size = title.size()
      let pillWidth = min(ceil(size.width) + padX * 2, max(0, bounds.width - x))
      guard pillWidth > 10 else { break }
      let rect = NSRect(x: x, y: pillY, width: pillWidth, height: pillHeight).insetBy(dx: 0.5, dy: 0.5)
      let path = NSBezierPath(roundedRect: rect, xRadius: 5, yRadius: 5)
      Ink.fill(path, spec.fill)
      Ink.line(path, spec.border, 1)
      let textRect = NSRect(
        x: x + padX,
        y: pillY + floor((pillHeight - size.height) / 2),
        width: max(0, pillWidth - padX * 2),
        height: ceil(size.height)
      )
      title.draw(in: textRect)
      x += pillWidth
    }
  }
}

/// Clickable unread pill in the header (`M unread`) that switches directly to the Inbox tab.
@MainActor
private final class ThreadLinksUnreadPill: NSButton {
  private let onTap: () -> Void
  var count = 0 {
    didSet {
      let text = "\(count) unread"
      title = text
      isHidden = count <= 0
      setAccessibilityLabel(text)
      toolTip = text
      needsDisplay = true
    }
  }

  init(onTap: @escaping () -> Void) {
    self.onTap = onTap
    super.init(frame: .zero)
    isBordered = false
    bezelStyle = .inline
    target = self
    action = #selector(clicked)
    isHidden = true
    setAccessibilityRole(.button)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  @objc private func clicked() { onTap() }

  var preferredWidth: CGFloat {
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 11, weight: .semibold)]
    let size = NSAttributedString(string: title, attributes: attrs).size()
    return ceil(size.width) + 14
  }

  override func draw(_ dirtyRect: NSRect) {
    guard !isHidden, count > 0 else { return }
    let accent = StateTone.accent.color
    let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: rect, xRadius: rect.height / 2, yRadius: rect.height / 2)
    Ink.fill(path, accent.withAlphaComponent(isHighlighted ? 0.22 : 0.14))
    Ink.line(path, accent.withAlphaComponent(0.45), 1)
    let attrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.systemFont(ofSize: 11, weight: .semibold),
      .foregroundColor: accent,
    ]
    let text = NSAttributedString(string: title, attributes: attrs)
    let size = text.size()
    text.draw(at: NSPoint(x: floor((bounds.width - size.width) / 2), y: floor((bounds.height - size.height) / 2)))
  }
}

/// One active cross-thread link row: direction arrow, peer run/title, scope pills, and Revoke action.
@MainActor
private final class ThreadLinkGrantRowView: NSView {
  override var isFlipped: Bool { true }
  static let rowHeight: CGFloat = 54

  private let directionLabel = NSTextField(labelWithString: "")
  private let peerLabel = NSTextField(labelWithString: "")
  private let metaLabel = NSTextField(labelWithString: "")
  private let scopePills = ThreadScopePillStrip()
  private let revokeButton: Button

  init(
    grant: ThreadLinksState.Grant,
    peerTitle: String?,
    enabled: Bool,
    onRevoke: @escaping () -> Void
  ) {
    revokeButton = Button("Revoke", onRevoke)
    super.init(frame: .zero)

    directionLabel.stringValue = grant.directionArrow
    directionLabel.font = .systemFont(ofSize: 13, weight: .semibold)
    directionLabel.textColor = grant.isOutbound ? StateTone.accent.color : WorkspaceType.muted
    directionLabel.alignment = .center

    let displayPeer = (peerTitle?.isEmpty == false && peerTitle != grant.peerRun)
      ? peerTitle!
      : grant.peerRun
    peerLabel.stringValue = displayPeer
    peerLabel.font = .systemFont(ofSize: 12.5, weight: .medium)
    peerLabel.textColor = WorkspaceType.body
    peerLabel.lineBreakMode = .byTruncatingTail
    peerLabel.toolTip = grant.peerRun

    var metaParts = [String]()
    if displayPeer != grant.peerRun { metaParts.append(grant.peerRun) }
    metaParts.append(grant.isOutbound ? "Outbound" : "Inbound")
    if let date = Moment.recorded(grant.grantedAt) ?? Moment.utc(grant.grantedAt) {
      metaParts.append(Moment.ago(date, now: Date()))
      metaLabel.toolTip = Moment.exact(date)
    }
    metaLabel.stringValue = metaParts.joined(separator: " · ")
    metaLabel.font = .systemFont(ofSize: 11)
    metaLabel.textColor = WorkspaceType.muted
    metaLabel.lineBreakMode = .byTruncatingTail

    scopePills.scopes = grant.scopes

    revokeButton.isEnabled = enabled
    revokeButton.controlSize = .small
    revokeButton.font = .systemFont(ofSize: 11.5, weight: .medium)
    revokeButton.setAccessibilityLabel("Revoke link to " + displayPeer)

    for view in [directionLabel, peerLabel, metaLabel, scopePills, revokeButton] as [NSView] {
      addSubview(view)
    }
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func resizeSubviews(withOldSize oldSize: NSSize) {
    super.resizeSubviews(withOldSize: oldSize)
    place()
  }

  override func layout() {
    super.layout()
    place()
  }

  private func place() {
    let padX: CGFloat = 10
    let revokeW: CGFloat = 62
    let revokeX = max(padX, bounds.width - padX - revokeW)
    revokeButton.frame = NSRect(x: revokeX, y: floor((bounds.height - 22) / 2), width: revokeW, height: 22)

    directionLabel.frame = NSRect(x: padX, y: 8, width: 16, height: 18)
    let textX = directionLabel.frame.maxX + 6
    let textW = max(0, revokeX - textX - 10)
    peerLabel.frame = NSRect(x: textX, y: 7, width: textW, height: 18)

    let pillsW = min(scopePills.preferredWidth, textW)
    scopePills.frame = NSRect(x: textX, y: 28, width: pillsW, height: 20)
    let metaX = pillsW > 0 ? scopePills.frame.maxX + 8 : textX
    let metaW = max(0, revokeX - metaX - 8)
    metaLabel.frame = NSRect(x: metaX, y: 31, width: metaW, height: 15)
  }

  override func draw(_ dirtyRect: NSRect) {
    let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: rect, xRadius: 7, yRadius: 7)
    Ink.fill(path, NSColor.labelColor.withAlphaComponent(0.025))
    Ink.line(path, WorkspaceType.edge.withAlphaComponent(0.24), 1)
  }
}

/// Compact delivery pill (`Live` vs `Inbox`) for peer message rows.
@MainActor
private final class ThreadDeliveryPillView: NSView {
  override var isFlipped: Bool { true }

  private let label: String
  private let tone: StateTone?

  init(message: ThreadLinksState.PeerMessage) {
    let receipt = message.deliveryReceipt
    label = message.deliveryBadgeLabel
    if receipt.deliveredToRuntime {
      tone = .ok
    } else if receipt.isRefused {
      tone = .warn
    } else {
      tone = nil
    }
    super.init(frame: .zero)
    setAccessibilityElement(true)
    setAccessibilityRole(.staticText)
    setAccessibilityLabel(receipt.statusText)
    toolTip = receipt.statusText
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  private var style: (ink: NSColor, fill: NSColor, border: NSColor, weight: NSFont.Weight) {
    if let tone {
      let c = tone.color
      return (c, c.withAlphaComponent(0.13), c.withAlphaComponent(0.42), .medium)
    }
    let c = WorkspaceType.muted
    return (c, WorkspaceType.edge.withAlphaComponent(0.08), WorkspaceType.edge.withAlphaComponent(0.28), .regular)
  }

  var preferredWidth: CGFloat {
    let attrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: 10.5, weight: style.weight)]
    let size = NSAttributedString(string: label, attributes: attrs).size()
    return ceil(size.width) + 12
  }

  override func draw(_ dirtyRect: NSRect) {
    let pillHeight: CGFloat = 19
    let pillY = floor((bounds.height - pillHeight) / 2)
    let padX: CGFloat = 6
    let spec = style
    let attrs: [NSAttributedString.Key: Any] = [
      .font: NSFont.systemFont(ofSize: 10.5, weight: spec.weight),
      .foregroundColor: spec.ink,
    ]
    let title = NSAttributedString(string: label, attributes: attrs)
    let size = title.size()
    let pillWidth = min(ceil(size.width) + padX * 2, bounds.width)
    guard pillWidth > 10 else { return }
    let rect = NSRect(x: 0, y: pillY, width: pillWidth, height: pillHeight).insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: rect, xRadius: 5, yRadius: 5)
    Ink.fill(path, spec.fill)
    Ink.line(path, spec.border, 1)
    let textRect = NSRect(
      x: padX,
      y: pillY + floor((pillHeight - size.height) / 2),
      width: max(0, pillWidth - padX * 2),
      height: ceil(size.height)
    )
    title.draw(in: textRect)
  }
}

/// One framed peer message row in the inbox list.
@MainActor
private final class ThreadPeerMessageRowView: NSView {
  override var isFlipped: Bool { true }

  private let unread: Bool
  private let senderLabel = NSTextField(labelWithString: "")
  private let scopeBadge = ThreadScopePillStrip()
  private let deliveryBadge: ThreadDeliveryPillView
  private let timeLabel = NSTextField(labelWithString: "")
  private let readStateLabel = NSTextField(labelWithString: "Read")
  private let markReadButton: Button?
  private let bodyLabel = NSTextField(wrappingLabelWithString: "")

  init(
    message: ThreadLinksState.PeerMessage,
    senderTitle: String?,
    enabled: Bool,
    onAcknowledge: @escaping () -> Void
  ) {
    unread = !message.acknowledged
    deliveryBadge = ThreadDeliveryPillView(message: message)
    markReadButton = unread ? Button("Mark read", onAcknowledge) : nil
    super.init(frame: .zero)

    let sender = (senderTitle?.isEmpty == false && senderTitle != message.sourceRun)
      ? senderTitle!
      : message.sourceRun
    senderLabel.stringValue = sender
    senderLabel.font = .systemFont(ofSize: 12, weight: unread ? .semibold : .medium)
    senderLabel.textColor = WorkspaceType.body
    senderLabel.lineBreakMode = .byTruncatingTail
    senderLabel.toolTip = message.sourceRun

    scopeBadge.scopes = [message.scope]

    if let date = Moment.recorded(message.sentAt) ?? Moment.utc(message.sentAt) {
      timeLabel.stringValue = Moment.ago(date, now: Date())
      timeLabel.toolTip = Moment.exact(date)
    } else {
      timeLabel.stringValue = message.sentAt
    }
    timeLabel.font = .systemFont(ofSize: 11)
    timeLabel.textColor = WorkspaceType.muted
    timeLabel.lineBreakMode = .byTruncatingTail

    readStateLabel.font = .systemFont(ofSize: 11)
    readStateLabel.textColor = WorkspaceType.muted
    readStateLabel.alignment = .right
    readStateLabel.isHidden = unread

    if let markReadButton {
      markReadButton.isEnabled = enabled
      markReadButton.controlSize = .small
      markReadButton.font = .systemFont(ofSize: 11, weight: .medium)
      markReadButton.setAccessibilityLabel("Mark read from " + sender)
      addSubview(markReadButton)
    }

    bodyLabel.stringValue = message.body
    bodyLabel.font = WorkspaceType.reading(12)
    bodyLabel.textColor = WorkspaceType.body
    bodyLabel.isSelectable = true
    bodyLabel.usesSingleLineMode = false
    bodyLabel.cell?.wraps = true
    bodyLabel.cell?.isScrollable = false
    bodyLabel.maximumNumberOfLines = 0
    bodyLabel.lineBreakMode = .byWordWrapping

    for view in [senderLabel, scopeBadge, deliveryBadge, timeLabel, readStateLabel, bodyLabel] as [NSView] {
      addSubview(view)
    }
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  func preferredHeight(forWidth width: CGFloat) -> CGFloat {
    let bodyW = max(80, width - 24)
    let measured = bodyLabel.cell?.cellSize(forBounds: NSRect(x: 0, y: 0, width: bodyW, height: 2000)).height ?? 16
    return 36 + max(16, ceil(measured)) + 10
  }

  override func resizeSubviews(withOldSize oldSize: NSSize) {
    super.resizeSubviews(withOldSize: oldSize)
    place()
  }

  override func layout() {
    super.layout()
    place()
  }

  private func place() {
    let padX: CGFloat = 12
    var right = bounds.width - 10
    if let markReadButton {
      let btnW: CGFloat = 74
      markReadButton.frame = NSRect(x: max(padX, right - btnW), y: 7, width: btnW, height: 21)
      right = markReadButton.frame.minX - 8
    } else {
      let readW: CGFloat = 34
      readStateLabel.frame = NSRect(x: max(padX, right - readW), y: 10, width: readW, height: 15)
      right = readStateLabel.frame.minX - 8
    }

    let timeW = min(84, ceil(timeLabel.intrinsicContentSize.width) + 4)
    timeLabel.frame = NSRect(x: max(padX, right - timeW), y: 10, width: timeW, height: 15)
    right = timeLabel.frame.minX - 8

    let deliveryW = min(deliveryBadge.preferredWidth, max(0, right - padX))
    let badgeW = min(scopeBadge.preferredWidth, max(0, right - padX - deliveryW - 5))
    let senderMaxW = max(40, right - padX - badgeW - deliveryW - 13)
    let senderW = min(senderMaxW, ceil(senderLabel.intrinsicContentSize.width) + 4)
    senderLabel.frame = NSRect(x: padX, y: 9, width: senderW, height: 17)
    scopeBadge.frame = NSRect(x: senderLabel.frame.maxX + 6, y: 8, width: badgeW, height: 20)
    deliveryBadge.frame = NSRect(x: scopeBadge.frame.maxX + 5, y: 8, width: deliveryW, height: 20)

    let bodyW = max(80, bounds.width - padX - 12)
    let bodyH = max(16, bounds.height - 46)
    bodyLabel.frame = NSRect(x: padX, y: 34, width: bodyW, height: bodyH)
  }

  override func draw(_ dirtyRect: NSRect) {
    let rect = bounds.insetBy(dx: 0.5, dy: 0.5)
    let path = NSBezierPath(roundedRect: rect, xRadius: 7, yRadius: 7)
    if unread {
      Ink.fill(path, StateTone.accent.color.withAlphaComponent(0.055))
      Ink.line(path, StateTone.accent.color.withAlphaComponent(0.42), 1)
      let barRect = NSRect(x: 1, y: 5, width: 3, height: max(0, bounds.height - 10))
      let barPath = NSBezierPath(roundedRect: barRect, xRadius: 1.5, yRadius: 1.5)
      Ink.fill(barPath, StateTone.accent.color)
    } else {
      Ink.fill(path, NSColor.labelColor.withAlphaComponent(0.02))
      Ink.line(path, WorkspaceType.edge.withAlphaComponent(0.22), 1)
    }
  }
}

/// Native popover for permissioned cross-thread links, grant management, and peer inbox/send.
@MainActor
final class ThreadLinkPopoverView: NSView, NSTextFieldDelegate {
  override var isFlipped: Bool { true }

  typealias Refresh = @MainActor () async throws -> ThreadLinksState
  typealias GrantAction = @MainActor (_ targetRun: String, _ scopes: [String], _ bidirectional: Bool) async throws -> ThreadLinksState
  typealias RevokeAction = @MainActor (_ targetRun: String) async throws -> ThreadLinksState
  typealias SendAction = @MainActor (_ targetRun: String, _ body: String, _ delivery: ThreadLinksState.Delivery) async throws -> ThreadLinksState
  typealias AcknowledgeAction = @MainActor (_ messageIDs: [String]) async throws -> ThreadLinksState

  private enum Tab: Int {
    case links = 0
    case inbox = 1
  }

  private(set) var state: ThreadLinksState
  private var knownPeers: [(run: String, title: String)]
  private var titlesByRun = [String: String]()
  private var busy = false

  private let onRefresh: Refresh
  private let onGrant: GrantAction
  private let onRevoke: RevokeAction
  private let onSend: SendAction
  private let onAcknowledge: AcknowledgeAction

  // Header
  private let titleLabel = NSTextField(labelWithString: "Thread links · 0 active")
  private lazy var unreadPill = ThreadLinksUnreadPill { [weak self] in self?.selectTab(.inbox) }
  private let statusNote = NSTextField(labelWithString: "")
  private(set) lazy var refreshButton = Button("Refresh") { [weak self] in self?.refresh() }

  // Navigation bar
  private let tabs = NSSegmentedControl(labels: ["Links", "Inbox"], trackingMode: .selectOne, target: nil, action: nil)
  private lazy var markAllReadButton = Button("Mark all read") { [weak self] in self?.acknowledgeAllUnread() }

  // Links section: Grant bar + Active links list
  private let peerPicker = NSPopUpButton(frame: .zero, pullsDown: false)
  private let peerField = NSTextField()
  private let scopePicker = NSPopUpButton(frame: .zero, pullsDown: false)
  private let bothWaysCheck = AccentButton()
  private(set) lazy var linkButton = Button("Link") { [weak self] in self?.submitGrant() }
  private let linksDivider = ThreadLinksDividerView()
  private let linksScroll = NSScrollView()
  private let linksDoc = ThreadLinksFlippedView()
  private let linksEmptyLabel = NSTextField(labelWithString: "No active links")

  // Inbox section: Framed peer messages + Quick send bar
  private let inboxScroll = NSScrollView()
  private let inboxDoc = ThreadLinksFlippedView()
  private let inboxEmptyLabel = NSTextField(labelWithString: "No messages")
  private let sendDivider = ThreadLinksDividerView()
  private let sendPeerPicker = NSPopUpButton(frame: .zero, pullsDown: false)
  private let deliveryPicker = NSPopUpButton(frame: .zero, pullsDown: false)
  private let sendInput = NSTextField()
  private(set) lazy var sendButton = Button("Send") { [weak self] in self?.submitSend() }

  private var messageablePeers = [ThreadLinksState.MessageablePeer]()

  init(
    initial: ThreadLinksState = .empty,
    knownPeers: [(run: String, title: String)] = [],
    onRefresh: @escaping Refresh,
    onGrant: @escaping GrantAction,
    onRevoke: @escaping RevokeAction,
    onSend: @escaping SendAction,
    onAcknowledge: @escaping AcknowledgeAction
  ) {
    state = initial
    self.knownPeers = knownPeers
    self.onRefresh = onRefresh
    self.onGrant = onGrant
    self.onRevoke = onRevoke
    self.onSend = onSend
    self.onAcknowledge = onAcknowledge
    super.init(frame: NSRect(x: 0, y: 0, width: 540, height: 440))

    titleLabel.font = .systemFont(ofSize: 14, weight: .semibold)
    titleLabel.textColor = WorkspaceType.body
    titleLabel.lineBreakMode = .byTruncatingTail

    statusNote.font = .systemFont(ofSize: 11.5)
    statusNote.textColor = WorkspaceType.muted
    statusNote.alignment = .right
    statusNote.lineBreakMode = .byTruncatingTail

    refreshButton.setAccessibilityLabel("Refresh links")

    tabs.selectedSegment = Tab.links.rawValue
    tabs.target = self
    tabs.action = #selector(tabChanged)
    tabs.setAccessibilityLabel("Thread links section")

    markAllReadButton.controlSize = .small
    markAllReadButton.font = .systemFont(ofSize: 11.5, weight: .medium)
    markAllReadButton.setAccessibilityLabel("Mark all read")
    markAllReadButton.isHidden = true

    peerPicker.font = .systemFont(ofSize: 12)
    peerPicker.target = self
    peerPicker.action = #selector(peerChanged)
    peerPicker.setAccessibilityLabel("Link to thread")
    peerPicker.setAccessibilityIdentifier("thread_links.peer")
    peerField.placeholderString = "Run ID"
    peerField.font = .systemFont(ofSize: 12)
    peerField.delegate = self
    peerField.setAccessibilityLabel("Peer run")

    scopePicker.addItems(withTitles: ["Read", "Read + message", "Read + message + steer"])
    scopePicker.selectItem(at: 1)
    scopePicker.font = .systemFont(ofSize: 12)
    scopePicker.setAccessibilityLabel("Link scope")

    bothWaysCheck.setButtonType(.switch)
    bothWaysCheck.title = "Both ways"
    bothWaysCheck.font = .systemFont(ofSize: 12)
    bothWaysCheck.state = .off
    bothWaysCheck.setAccessibilityLabel("Both ways")

    linkButton.isMain = true
    linkButton.identifier = .init("thread_links.grant")
    linkButton.setAccessibilityIdentifier("thread_links.grant")
    linkButton.setAccessibilityLabel("Grant link")

    linksScroll.hasVerticalScroller = true
    linksScroll.autohidesScrollers = true
    linksScroll.drawsBackground = false
    linksScroll.documentView = linksDoc

    linksEmptyLabel.font = .systemFont(ofSize: 12)
    linksEmptyLabel.textColor = WorkspaceType.muted
    linksEmptyLabel.alignment = .center

    inboxScroll.hasVerticalScroller = true
    inboxScroll.autohidesScrollers = true
    inboxScroll.drawsBackground = false
    inboxScroll.documentView = inboxDoc

    inboxEmptyLabel.font = .systemFont(ofSize: 12)
    inboxEmptyLabel.textColor = WorkspaceType.muted
    inboxEmptyLabel.alignment = .center

    sendPeerPicker.font = .systemFont(ofSize: 12)
    sendPeerPicker.target = self
    sendPeerPicker.action = #selector(sendPeerChanged)
    sendPeerPicker.setAccessibilityLabel("Target peer")

    deliveryPicker.font = .systemFont(ofSize: 12)
    deliveryPicker.addItems(withTitles: ["Inbox only", "Core turn", "Steer"])
    deliveryPicker.autoenablesItems = false
    deliveryPicker.selectItem(at: ThreadLinksState.Delivery.core.rawValue)
    deliveryPicker.setAccessibilityLabel("Delivery")
    deliveryPicker.setAccessibilityIdentifier("thread_links.delivery")

    sendInput.placeholderString = "Message"
    sendInput.font = .systemFont(ofSize: 12)
    sendInput.delegate = self
    sendInput.target = self
    sendInput.action = #selector(sendInputSubmitted)
    sendInput.setAccessibilityLabel("Peer message")

    sendButton.isMain = true
    sendButton.identifier = .init("thread_links.send")
    sendButton.setAccessibilityIdentifier("thread_links.send")
    sendButton.setAccessibilityLabel("Send message")

    for view in [
      titleLabel, unreadPill, statusNote, refreshButton,
      tabs, markAllReadButton,
      peerPicker, peerField, scopePicker, bothWaysCheck, linkButton, linksDivider, linksScroll, linksEmptyLabel,
      inboxScroll, inboxEmptyLabel, sendDivider, sendPeerPicker, deliveryPicker, sendInput, sendButton,
    ] as [NSView] {
      addSubview(view)
    }

    setAccessibilityElement(true)
    setAccessibilityRole(.group)
    setAccessibilityIdentifier("thread_links.popover")
    setAccessibilityLabel("Thread links")

    show(initial, knownPeers: knownPeers)
  }

  @available(*, unavailable)
  required init?(coder: NSCoder) { fatalError("Built in code") }

  override func resizeSubviews(withOldSize oldSize: NSSize) {
    super.resizeSubviews(withOldSize: oldSize)
    place()
  }

  private var activeTab: Tab { Tab(rawValue: tabs.selectedSegment) ?? .links }

  private func selectTab(_ tab: Tab) {
    guard tabs.selectedSegment != tab.rawValue else { return }
    tabs.selectedSegment = tab.rawValue
    updateTabVisibility()
    place()
  }

  @objc private func tabChanged() {
    updateTabVisibility()
    place()
  }

  @objc private func sendPeerChanged() {
    if deliveryPicker.indexOfSelectedItem == ThreadLinksState.Delivery.steer.rawValue {
      deliveryPicker.selectItem(at: ThreadLinksState.Delivery.inbox.rawValue)
    }
    updateSendControls()
  }

  @objc private func sendInputSubmitted() {
    if sendButton.isEnabled { submitSend() }
  }

  func controlTextDidChange(_ notification: Notification) {
    updateGrantControls()
    updateSendControls()
  }

  @objc private func peerChanged() {
    updateGrantControls()
    place()
    if manualPeer { window?.makeFirstResponder(peerField) }
  }

  private var manualPeer: Bool { peerPicker.selectedItem?.tag == -1 }

  private var targetRun: String? {
    guard manualPeer else { return peerPicker.selectedItem?.representedObject as? String }
    let raw = peerField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    return raw.isEmpty || raw == state.currentRun ? nil : raw
  }

  func refresh() {
    run("Reading…", clearOnSuccess: nil) { [onRefresh] in try await onRefresh() }
  }

  private func submitGrant() {
    guard let target = targetRun, target != state.currentRun, !busy else { return }
    let scopes = ThreadLinksState.scopesForSelection(scopePicker.indexOfSelectedItem)
    let bidirectional = bothWaysCheck.state == .on
    run("Linking…", clearOnSuccess: .grant) { [onGrant] in
      try await onGrant(target, scopes, bidirectional)
    }
  }

  private func submitRevoke(_ peerRun: String) {
    guard !peerRun.isEmpty, !busy else { return }
    run("Revoking…", clearOnSuccess: nil) { [onRevoke] in
      try await onRevoke(peerRun)
    }
  }

  private func submitSend() {
    let index = sendPeerPicker.indexOfSelectedItem
    guard messageablePeers.indices.contains(index), !busy else { return }
    let peer = messageablePeers[index]
    let body = sendInput.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
    guard !body.isEmpty else { return }
    guard let mode = ThreadLinksState.Delivery(rawValue: deliveryPicker.indexOfSelectedItem),
          mode != .steer || peer.canSteer else { return }
    run("Sending…", clearOnSuccess: .send) { [onSend] in
      try await onSend(peer.peerRun, body, mode)
    }
  }

  private func acknowledge(_ messageIDs: [String]) {
    guard !messageIDs.isEmpty, !busy else { return }
    run("Updating…", clearOnSuccess: nil) { [onAcknowledge] in
      try await onAcknowledge(messageIDs)
    }
  }

  private func acknowledgeAllUnread() {
    acknowledge(state.unreadMessageIDs)
  }

  private enum ClearTarget { case grant, send }

  private func run(
    _ words: String,
    clearOnSuccess: ClearTarget?,
    work: @escaping @MainActor () async throws -> ThreadLinksState
  ) {
    busy = true
    statusNote.stringValue = words
    statusNote.textColor = WorkspaceType.muted
    applyBusyState()
    place()
    Task { [weak self] in
      do {
        let next = try await work()
        guard let self else { return }
        self.busy = false
        if clearOnSuccess == .grant {
          self.peerField.stringValue = ""
          self.peerPicker.selectItem(at: self.knownPeers.isEmpty ? 1 : 0)
          self.bothWaysCheck.state = .off
          self.scopePicker.selectItem(at: 1)
        }
        if clearOnSuccess == .send {
          self.sendInput.stringValue = ""
          if self.deliveryPicker.indexOfSelectedItem == ThreadLinksState.Delivery.steer.rawValue {
            self.deliveryPicker.selectItem(at: ThreadLinksState.Delivery.core.rawValue)
          }
          let receipt = next.lastDelivery ?? ThreadLinksState.DeliveryReceipt()
          self.statusNote.stringValue = receipt.statusText
          self.statusNote.textColor = receipt.deliveredToRuntime
            ? StateTone.ok.color
            : (receipt.isRefused ? StateTone.warn.color : WorkspaceType.muted)
          self.statusNote.toolTip = receipt.isRefused ? receipt.deliveryStatus : receipt.statusText
        } else {
          self.statusNote.stringValue = ""
          self.statusNote.textColor = WorkspaceType.muted
          self.statusNote.toolTip = nil
        }
        self.show(next)
      } catch {
        guard let self else { return }
        self.busy = false
        self.statusNote.stringValue = error.localizedDescription
        self.statusNote.textColor = StateTone.err.color
        self.statusNote.toolTip = error.localizedDescription
        self.applyBusyState()
        self.place()
      }
    }
  }

  func show(_ next: ThreadLinksState, knownPeers: [(run: String, title: String)]? = nil) {
    state = next
    if let knownPeers { rebuildKnownPeers(knownPeers) }

    titleLabel.stringValue = next.headerTitle
    titleLabel.toolTip = next.currentRun.isEmpty ? next.headerTitle : next.currentRun
    unreadPill.count = next.unreadCount
    tabs.setLabel(next.unreadCount > 0 ? "Inbox (\(next.unreadCount))" : "Inbox", forSegment: Tab.inbox.rawValue)

    rebuildSendPeerPicker()
    applyBusyState()
    updateTabVisibility()
    place()
    rebuildLinksList()
    rebuildInboxList()
  }

  private func peerLabel(_ run: String) -> String {
    guard let title = titlesByRun[run], !title.isEmpty, title != run else { return run }
    let words = title.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    return "\(words.prefix(64)) · \(run)"
  }

  // Display the human name, but submit only the exact run carried by the selected item.
  private func rebuildKnownPeers(_ peers: [(run: String, title: String)]) {
    let wasManual = manualPeer
    let selected = peerPicker.selectedItem?.representedObject as? String
    var seen = Set([state.currentRun, ""])
    knownPeers = peers.filter { seen.insert($0.run).inserted }
    titlesByRun = Dictionary(uniqueKeysWithValues: knownPeers.map { ($0.run, $0.title) })
    peerPicker.removeAllItems()
    peerPicker.addItem(withTitle: "Select thread")
    peerPicker.addItem(withTitle: "Run ID")
    peerPicker.lastItem?.tag = -1
    for peer in knownPeers {
      let item = NSMenuItem(title: peerLabel(peer.run), action: nil, keyEquivalent: "")
      item.representedObject = peer.run
      item.toolTip = peer.run
      peerPicker.menu?.addItem(item)
    }
    if wasManual || knownPeers.isEmpty {
      peerPicker.selectItem(at: 1)
    } else if let selected, let index = knownPeers.firstIndex(where: { $0.run == selected }) {
      peerPicker.selectItem(at: index + 2)
    } else {
      peerPicker.selectItem(at: 0)
    }
  }

  private func rebuildSendPeerPicker() {
    let previousPeer: String? = {
      let idx = sendPeerPicker.indexOfSelectedItem
      return messageablePeers.indices.contains(idx) ? messageablePeers[idx].peerRun : nil
    }()
    messageablePeers = state.messageablePeers
    sendPeerPicker.removeAllItems()
    if messageablePeers.isEmpty {
      sendPeerPicker.addItem(withTitle: "No messageable peers")
      sendPeerPicker.selectItem(at: 0)
    } else {
      for peer in messageablePeers {
        sendPeerPicker.addItem(withTitle: peerLabel(peer.peerRun))
      }
      if let previousPeer, let match = messageablePeers.firstIndex(where: { $0.peerRun == previousPeer }) {
        sendPeerPicker.selectItem(at: match)
      } else if !sendInput.stringValue.isEmpty {
        // Revoking a link must never silently redirect an unsent note to another thread.
        sendPeerPicker.addItem(withTitle: "Select recipient")
        sendPeerPicker.selectItem(at: messageablePeers.count)
      } else {
        sendPeerPicker.selectItem(at: 0)
      }
    }
    updateSendControls()
  }

  private func applyBusyState() {
    refreshButton.isEnabled = !busy
    markAllReadButton.isEnabled = !busy && state.unreadCount > 1
    peerPicker.isEnabled = !busy
    peerField.isEnabled = !busy
    scopePicker.isEnabled = !busy
    bothWaysCheck.isEnabled = !busy
    updateGrantControls()
    updateSendControls()
  }

  private func updateGrantControls() {
    peerField.isHidden = activeTab != .links || !manualPeer
    peerPicker.toolTip = targetRun
    linkButton.isEnabled = !busy && targetRun != nil && targetRun != state.currentRun
  }

  private func updateSendControls() {
    let idx = sendPeerPicker.indexOfSelectedItem
    let peer = messageablePeers.indices.contains(idx) ? messageablePeers[idx] : nil
    let hasPeer = peer != nil
    sendPeerPicker.isEnabled = !busy && !messageablePeers.isEmpty
    deliveryPicker.isEnabled = !busy && hasPeer
    let steer = ThreadLinksState.Delivery.steer.rawValue
    deliveryPicker.item(at: steer)?.isEnabled = peer?.canSteer == true
    if peer?.canSteer != true && deliveryPicker.indexOfSelectedItem == steer {
      deliveryPicker.selectItem(at: ThreadLinksState.Delivery.inbox.rawValue)
    }
    sendInput.isEnabled = !busy && hasPeer
    let hasText = !sendInput.stringValue.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    sendButton.isEnabled = !busy && hasPeer && hasText
  }

  private func updateTabVisibility() {
    let onLinks = activeTab == .links
    for view in [peerPicker, peerField, scopePicker, bothWaysCheck, linkButton, linksDivider, linksScroll] as [NSView] {
      view.isHidden = !onLinks
    }
    peerField.isHidden = !onLinks || !manualPeer
    linksEmptyLabel.isHidden = !onLinks || !state.activeGrants.isEmpty

    for view in [inboxScroll, sendDivider, sendPeerPicker, deliveryPicker, sendInput, sendButton] as [NSView] {
      view.isHidden = onLinks
    }
    inboxEmptyLabel.isHidden = onLinks || !state.inbox.isEmpty
    markAllReadButton.isHidden = onLinks || state.unreadCount <= 1
  }

  private func rebuildLinksList() {
    linksDoc.subviews.forEach { $0.removeFromSuperview() }
    let grants = state.activeGrants
    let contentWidth = max(120, linksScroll.contentSize.width)
    let gap: CGFloat = 8
    var y: CGFloat = 2
    for grant in grants {
      let row = ThreadLinkGrantRowView(
        grant: grant,
        peerTitle: titlesByRun[grant.peerRun],
        enabled: !busy,
        onRevoke: { [weak self] in self?.submitRevoke(grant.peerRun) }
      )
      row.frame = NSRect(x: 0, y: y, width: contentWidth, height: ThreadLinkGrantRowView.rowHeight)
      linksDoc.addSubview(row)
      y += ThreadLinkGrantRowView.rowHeight + gap
    }
    linksDoc.frame = NSRect(x: 0, y: 0, width: contentWidth, height: max(y, linksScroll.contentSize.height))
    linksEmptyLabel.isHidden = activeTab != .links || !grants.isEmpty
  }

  private func rebuildInboxList() {
    inboxDoc.subviews.forEach { $0.removeFromSuperview() }
    let messages = state.inbox
    let contentWidth = max(120, inboxScroll.contentSize.width)
    let gap: CGFloat = 8
    var y: CGFloat = 2
    for message in messages {
      let row = ThreadPeerMessageRowView(
        message: message,
        senderTitle: titlesByRun[message.sourceRun],
        enabled: !busy,
        onAcknowledge: { [weak self] in self?.acknowledge([message.messageID]) }
      )
      let rowHeight = row.preferredHeight(forWidth: contentWidth)
      row.frame = NSRect(x: 0, y: y, width: contentWidth, height: rowHeight)
      inboxDoc.addSubview(row)
      y += rowHeight + gap
    }
    inboxDoc.frame = NSRect(x: 0, y: 0, width: contentWidth, height: max(y, inboxScroll.contentSize.height))
    inboxEmptyLabel.isHidden = activeTab != .inbox || !messages.isEmpty
  }

  private func place() {
    let inset: CGFloat = 14
    let width = max(0, bounds.width - 2 * inset)

    // Header row
    var right = bounds.width - inset
    refreshButton.frame = NSRect(x: right - 72, y: 10, width: 72, height: 24)
    right = refreshButton.frame.minX - 8

    if !statusNote.stringValue.isEmpty {
      let noteW = min(220, max(56, ceil(statusNote.intrinsicContentSize.width) + 4))
      statusNote.frame = NSRect(x: right - noteW, y: 14, width: noteW, height: 17)
      right = statusNote.frame.minX - 8
    } else {
      statusNote.frame = .zero
    }

    let titleMaxW = max(80, right - inset - (unreadPill.isHidden ? 0 : unreadPill.preferredWidth + 8))
    let titleW = min(titleMaxW, ceil(titleLabel.intrinsicContentSize.width) + 4)
    titleLabel.frame = NSRect(x: inset, y: 12, width: titleW, height: 19)
    if !unreadPill.isHidden {
      let pillW = unreadPill.preferredWidth
      unreadPill.frame = NSRect(x: titleLabel.frame.maxX + 8, y: 12, width: pillW, height: 20)
    } else {
      unreadPill.frame = .zero
    }

    // Navigation row
    let navY: CGFloat = 44
    let tabsW: CGFloat = min(220, width)
    tabs.frame = NSRect(x: inset, y: navY, width: tabsW, height: 24)
    if !markAllReadButton.isHidden {
      let markW: CGFloat = 94
      markAllReadButton.frame = NSRect(x: bounds.width - inset - markW, y: navY + 1, width: markW, height: 22)
    } else {
      markAllReadButton.frame = .zero
    }

    let bodyTop: CGFloat = 78

    // Links pane layout
    let linkBtnW: CGFloat = 56
    let bothWaysW: CGFloat = 86
    let peerW = manualPeer ? min(108, width * 0.31) : width
    peerPicker.frame = NSRect(x: inset, y: bodyTop - 1, width: peerW, height: 25)
    if manualPeer {
      peerField.frame = NSRect(x: inset + peerW + 8, y: bodyTop, width: width - peerW - 8, height: 24)
    }
    let controlsY = bodyTop + 32
    let scopeW = min(200, width - linkBtnW - bothWaysW - 16)
    scopePicker.frame = NSRect(x: inset, y: controlsY - 1, width: scopeW, height: 25)
    bothWaysCheck.frame = NSRect(x: scopePicker.frame.maxX + 8, y: controlsY + 2, width: bothWaysW, height: 20)
    linkButton.frame = NSRect(x: bounds.width - inset - linkBtnW, y: controlsY, width: linkBtnW, height: 24)
    linksDivider.frame = NSRect(x: inset, y: controlsY + 34, width: width, height: 1)
    let linksScrollY = controlsY + 42
    let linksScrollH = max(60, bounds.height - linksScrollY - inset)
    linksScroll.frame = NSRect(x: inset, y: linksScrollY, width: width, height: linksScrollH)
    linksEmptyLabel.frame = NSRect(x: inset, y: linksScrollY + floor((linksScrollH - 18) / 2), width: width, height: 18)

    // Inbox pane layout
    let sendBarH: CGFloat = 62
    let sendTop = bounds.height - inset - sendBarH
    let inboxScrollH = max(60, sendTop - bodyTop - 10)
    inboxScroll.frame = NSRect(x: inset, y: bodyTop, width: width, height: inboxScrollH)
    inboxEmptyLabel.frame = NSRect(x: inset, y: bodyTop + floor((inboxScrollH - 18) / 2), width: width, height: 18)
    sendDivider.frame = NSRect(x: inset, y: sendTop - 6, width: width, height: 1)

    let modeWidth: CGFloat = 116
    sendPeerPicker.frame = NSRect(x: inset, y: sendTop + 2, width: max(120, width - modeWidth - 10), height: 25)
    deliveryPicker.frame = NSRect(x: bounds.width - inset - modeWidth, y: sendTop + 2, width: modeWidth, height: 25)

    let sendBtnW: CGFloat = 60
    sendInput.frame = NSRect(x: inset, y: sendTop + 34, width: max(120, width - sendBtnW - 8), height: 24)
    sendButton.frame = NSRect(x: bounds.width - inset - sendBtnW, y: sendTop + 34, width: sendBtnW, height: 24)

    if linksDoc.frame.width != linksScroll.contentSize.width { rebuildLinksList() }
    if inboxDoc.frame.width != inboxScroll.contentSize.width { rebuildInboxList() }
  }
}
