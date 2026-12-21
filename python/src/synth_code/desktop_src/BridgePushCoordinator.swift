import Foundation

/// Main-actor coordinator translating `push.v1` events (`changes`, `live`, `approval.settled`,
/// `plugins.changed`, `automations.changed`, `portal.changed`, `resync`) into immediate UI refresh / resync actions with cursor tracking.
@MainActor
final class BridgePushCoordinator {
  private(set) var tracker = BridgeCursorTracker(cursor: 0)
  private(set) var isConnected = false
  private(set) var pendingResyncAck = false
  private(set) var eventCount = 0
  private(set) var lastLiveText: String?
  private(set) var lastPluginsEvent: Object?
  private(set) var lastAutomationsEvent: Object?
  private(set) var lastPortalEvent: Object?
  private(set) var lastAutomationProjection: AutomationDrawerProjection?

  var onRefreshNeeded: (() -> Void)?
  var onResyncNeeded: ((String) -> Void)?
  var onLiveChunk: ((BridgePushEvent) -> Void)?
  var onApprovalSettled: ((BridgePushEvent) -> Void)?
  var onPluginsChanged: ((Object) -> Void)?
  var onAutomationsChanged: ((AutomationDrawerProjection?) -> Void)?
  var onPortalChanged: ((Object) -> Void)?

  static func hasAutomationPayload(_ payload: Object) -> Bool {
    payload["automations_projection"] != nil
      || payload["projection"] != nil
      || payload["automations"] != nil
  }

  static func decodeAutomationProjection(from payload: Object) throws -> AutomationDrawerProjection? {
    let rawProjection =
      (payload["automations_projection"] as? Object)
      ?? (payload["projection"] as? Object)
      ?? (payload["automations"] as? Object)
    if let rawProjection {
      let data = try JSONSerialization.data(withJSONObject: rawProjection)
      return try AutomationDrawerProjection.decode(from: data)
    }
    if let rawRows = payload["automations"] as? [Any] {
      if rawRows.isEmpty { return nil }
      guard let rowObjects = rawRows as? [Object] else {
        throw TemperProjectionError.invalidPayload("automations must be an array of objects")
      }
      let data = try JSONSerialization.data(withJSONObject: rowObjects)
      let rows = try JSONDecoder().decode([AutomationDrawerRow].self, from: data)
      var details: [String: AutomationDetailModel] = [:]
      for row in rows {
        details[row.id] = AutomationDetailModel(
          row: row,
          revision: 1,
          specDigest: "",
          ownerRole: "owner",
          grants: [],
          stateMachine: nil,
          streamHealth: nil,
          streamCursor: nil,
          dagStatus: nil,
          dagNodeStatuses: [:],
          triggers: [],
          nextWakeMs: row.nextWakeMs,
          nextWakeLabel: nil,
          history: [],
          recentOutputs: [],
          linkedPanels: [],
          controls: []
        )
      }
      return AutomationDrawerProjection(
        schemaVersion: AutomationDrawerProjection.expectedSchemaVersion,
        observedAtMs: Int64(Date().timeIntervalSince1970 * 1000),
        rows: rows,
        detailsById: details
      )
    }
    return nil
  }

  func markConnected(initialCursor: Int? = nil) {
    isConnected = true
    if let initialCursor {
      tracker.reset(cursor: initialCursor)
    }
  }

  func markDisconnected() {
    isConnected = false
  }

  func reset(cursor: Int = 0) {
    tracker.reset(cursor: cursor)
    pendingResyncAck = false
    lastLiveText = nil
    lastAutomationsEvent = nil
    lastPortalEvent = nil
    lastAutomationProjection = nil
  }

  func syncSnapshotCursor(_ cursor: Int) {
    guard cursor >= 0 else { return }
    if tracker.needsResync || pendingResyncAck || (tracker.cursor == 0 && cursor > 0) || cursor > tracker.cursor {
      tracker.reset(cursor: cursor)
    }
  }

  func acknowledgeResyncCompleted(cursor: Int) {
    tracker.reset(cursor: cursor)
    pendingResyncAck = false
  }

  func handle(_ event: BridgePushEvent) {
    eventCount += 1
    switch event.kind {
    case .live:
      guard tracker.canApplyLive else { return }
      if let text = event.text { lastLiveText = text }
      onLiveChunk?(event)
      onRefreshNeeded?()

    case .changes:
      guard let after = event.after, let through = event.through else {
        onRefreshNeeded?()
        return
      }
      switch tracker.evaluateChanges(after: after, through: through) {
      case .apply:
        if let autoPayload = event.changes.last(where: { Self.hasAutomationPayload($0) }),
          let projection = try? Self.decodeAutomationProjection(from: autoPayload)
        {
          lastAutomationsEvent = autoPayload
          lastAutomationProjection = projection
          onAutomationsChanged?(projection)
        }
        if let portalPayload = event.changes.last(where: {
          ($0["kind"] as? String) == "portal.changed" || ($0["category"] as? String) == "portal"
        }) {
          lastPortalEvent = portalPayload
          onPortalChanged?(portalPayload)
        }
        onRefreshNeeded?()
      case .ignoreDuplicate:
        break
      case .resyncRequired(let reason):
        pendingResyncAck = true
        onResyncNeeded?(reason)
      }

    case .approvalSettled:
      let action: BridgeCursorAction
      if let after = event.after, let through = event.through {
        action = tracker.evaluateSettlement(after: after, through: through)
      } else {
        action = .apply(newCursor: tracker.cursor)
      }
      switch action {
      case .apply:
        onApprovalSettled?(event)
        onRefreshNeeded?()
      case .ignoreDuplicate:
        break
      case .resyncRequired(let reason):
        pendingResyncAck = true
        onResyncNeeded?(reason)
      }

    case .pluginsChanged:
      let payload = event.changes.first ?? event.raw
      lastPluginsEvent = payload
      if let after = event.after, let through = event.through {
        if case .resyncRequired(let reason) = tracker.evaluateSettlement(after: after, through: through) {
          pendingResyncAck = true
          onResyncNeeded?(reason)
        }
      }
      onPluginsChanged?(payload)

    case .automationsChanged:
      let payload = event.changes.first ?? event.raw
      lastAutomationsEvent = payload
      if let after = event.after, let through = event.through {
        if case .resyncRequired(let reason) = tracker.evaluateSettlement(after: after, through: through) {
          pendingResyncAck = true
          onResyncNeeded?(reason)
        }
      }
      if let projection = try? Self.decodeAutomationProjection(from: payload) {
        lastAutomationProjection = projection
        onAutomationsChanged?(projection)
      } else if (payload["automations"] as? [Any])?.isEmpty == true {
        lastAutomationProjection = nil
        onAutomationsChanged?(nil)
      }

    case .portalChanged:
      let payload = event.changes.first ?? event.raw
      lastPortalEvent = payload
      if let after = event.after, let through = event.through {
        if case .resyncRequired(let reason) = tracker.evaluateSettlement(after: after, through: through) {
          pendingResyncAck = true
          onResyncNeeded?(reason)
        }
      }
      onPortalChanged?(payload)

    case .resync:
      tracker.markResyncRequired()
      pendingResyncAck = true
      onResyncNeeded?(event.reason ?? "server_resync")
    }
  }
}

extension Runtime {
  var isPushStreamConnected: Bool {
    guard let transport = installedStreamTransport() as? PushBridgeTransport else { return false }
    return transport.bridgeProtocol == .pushV1 && transport.isConnected
  }

  /// Launch the adapter pipe, negotiate `push.v1` (or explicit `legacy` for older binaries),
  /// and install the resulting transport so `request(...)` preserves full correlation while
  /// delivering interleaved push notifications to subscribers.
  @discardableResult
  func connectPushStream(
    onEvent: (@Sendable (BridgePushEvent) -> Void)? = nil,
    onDisconnect: (@Sendable () -> Void)? = nil
  ) throws -> BridgeProtocol {
    if let existing = installedStreamTransport() as? PushBridgeTransport, existing.isConnected {
      if let onEvent {
        existing.subscribe(onEvent)
      }
      if let onDisconnect {
        existing.onDisconnect(onDisconnect)
      }
      return existing.bridgeProtocol
    }
    let (process, input, output) = try launchAdapterPipes()
    let transport = PushBridgeTransport(input: input, output: output, process: process)
    if let onEvent {
      transport.subscribe(onEvent)
    }
    if let onDisconnect {
      transport.onDisconnect(onDisconnect)
    }
    do {
      let negotiated = try transport.negotiateHandshake()
      try installStreamTransport(transport)
      return negotiated
    } catch {
      transport.close()
      throw error
    }
  }

  /// Subscribe to interleaved push notifications when `push.v1` is active.
  @discardableResult
  func subscribePushEvents(_ handler: @escaping @Sendable (BridgePushEvent) -> Void) -> UUID? {
    guard let transport = installedStreamTransport() as? PushBridgeTransport,
      transport.bridgeProtocol == .pushV1
    else { return nil }
    return transport.subscribe(handler)
  }

  func unsubscribePushEvents(_ token: UUID) {
    guard let transport = installedStreamTransport() as? PushBridgeTransport else { return }
    transport.unsubscribe(token)
  }

  /// Acknowledge a `resync` event after installing a fresh snapshot at `cursor`.
  func acknowledgeResync(cursor: Int) async throws -> Object {
    guard let transport = installedStreamTransport() as? PushBridgeTransport,
      transport.bridgeProtocol == .pushV1
    else {
      throw Refusal("push_protocol_unavailable")
    }
    return try await transport.request("bridge.resync_ack", ["cursor": cursor])
  }

  /// Invoke a bounded Desktop Temper automation control action over the active companion bridge.
  func desktopAutomation(
    id: String,
    action: String,
    epoch: String? = nil,
    nodeId: String? = nil
  ) async throws -> Object {
    var params: Object = ["automation_id": id, "action": action]
    if let epoch, !epoch.isEmpty { params["epoch"] = epoch }
    if let nodeId, !nodeId.isEmpty { params["node_id"] = nodeId }
    return try await request("desktop-automation", params)
  }
}
