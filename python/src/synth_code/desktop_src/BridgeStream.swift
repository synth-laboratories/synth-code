import Darwin
import Foundation

/// Negotiated bridge protocol mode between the Mac app and the Python session adapter (SUB-620).
enum BridgeProtocol: String, Sendable {
  case pushV1 = "push.v1"
  case legacy = "legacy"
}

/// Push event kinds interleaved on the `push.v1` pipe.
enum BridgePushEventKind: String, Sendable {
  case changes = "changes"
  case live = "live"
  case approvalSettled = "approval.settled"
  case pluginsChanged = "plugins.changed"
  case automationsChanged = "automations.changed"
  case portalChanged = "portal.changed"
  case resync = "resync"
}

/// Typed push notification decoded from a `push.v1` frame.
struct BridgePushEvent: @unchecked Sendable {
  let kind: BridgePushEventKind
  let attachment: String
  let after: Int?
  let through: Int?
  let changes: [Object]
  let turn: String?
  let message: String?
  let offset: Int?
  let text: String?
  let coalesced: Bool
  let reason: String?
  let raw: Object
}

/// Continuity decision for a durable push batch.
enum BridgeCursorAction: Equatable, Sendable {
  case apply(newCursor: Int)
  case ignoreDuplicate
  case resyncRequired(reason: String)
}

/// Consumer-side cursor continuity tracker matching Section 3 of the native session interface.
/// Applies a durable batch only when `after == cursor`, ignores pure duplicates, triggers
/// explicit resync on gaps or partial overlaps, and never advances on transient `live` chunks.
struct BridgeCursorTracker: Sendable {
  private(set) var cursor: Int
  private(set) var needsResync: Bool = false

  init(cursor: Int = 0) {
    self.cursor = max(0, cursor)
  }

  mutating func reset(cursor: Int) {
    self.cursor = max(0, cursor)
    self.needsResync = false
  }

  mutating func markResyncRequired() {
    self.needsResync = true
  }

  mutating func evaluateChanges(after: Int, through: Int) -> BridgeCursorAction {
    guard after >= 0, through >= after else {
      needsResync = true
      return .resyncRequired(reason: "invalid_cursor_bounds")
    }
    if needsResync {
      return .resyncRequired(reason: "resync_pending")
    }
    if through <= cursor {
      return .ignoreDuplicate
    }
    if after == cursor {
      cursor = through
      return .apply(newCursor: cursor)
    }
    if after > cursor {
      needsResync = true
      return .resyncRequired(reason: "cursor_gap")
    }
    needsResync = true
    return .resyncRequired(reason: "cursor_partial_overlap")
  }

  mutating func evaluateSettlement(after: Int, through: Int) -> BridgeCursorAction {
    guard after >= 0, through >= after else {
      needsResync = true
      return .resyncRequired(reason: "invalid_cursor_bounds")
    }
    if needsResync {
      return .resyncRequired(reason: "resync_pending")
    }
    if after == cursor && through == cursor {
      return .apply(newCursor: cursor)
    }
    return evaluateChanges(after: after, through: through)
  }

  var canApplyLive: Bool { !needsResync }
}

/// Inbound pipe frame parsed from either `push.v1` or legacy request/response mode.
enum BridgeInboundFrame: @unchecked Sendable {
  case response(id: Int, result: Object)
  case errorResponse(id: Int?, code: String, message: String)
  case push(BridgePushEvent)
  case legacyResponse(id: Int, result: Object)
  case legacyError(id: Int?, code: String)
}

/// Strict encoder and decoder for `push.v1` and legacy pipe frames.
enum BridgeFrameCodec {
  static let protocolVersion = 1
  static let maxRequestBytes = 65536
  static let maxFrameBytes = 1_048_576
  /// Canonical priority-lane methods shared with `python/synth_code/companion/bridge_stream.py`.
  static let priorityMethods: Set<String> = [
    "bridge.hello",
    "bridge.resync_ack",
    "desktop-cancel",
    "desktop-queue-steer",
    "desktop-queue-withdraw",
    "desktop-slash",
    "desktop-agent-stop",
    "desktop-job-stop",
    "desktop-decision",
    "desktop-decision-all",
    "desktop-automation",
    "automation-action",
    "decide",
    "stop",
    "answer",
    "defer",
  ]

  static func isPriority(_ method: String) -> Bool {
    priorityMethods.contains(method)
  }

  static func encodePushRequest(
    id: Int,
    method: String,
    attachment: String,
    params: Object
  ) throws -> Data {
    guard id > 0 else { throw Refusal("invalid_request_id") }
    guard !method.isEmpty else { throw Refusal("invalid_method") }
    let envelope: Object = [
      "v": protocolVersion,
      "id": id,
      "method": method,
      "attachment": attachment,
      "params": params,
    ]
    guard JSONSerialization.isValidJSONObject(envelope) else { throw Refusal("invalid_arguments") }
    var packet = try JSONSerialization.data(withJSONObject: envelope, options: [.sortedKeys])
    guard packet.count < maxRequestBytes else { throw Refusal("request_too_large") }
    packet.append(0x0A)
    return packet
  }

  static func encodeLegacyRequest(id: Int, action: String, arguments: Object) throws -> Data {
    guard id > 0 else { throw Refusal("invalid_request_id") }
    let envelope: Object = ["id": id, "action": action, "arguments": arguments]
    guard JSONSerialization.isValidJSONObject(envelope) else { throw Refusal("invalid_arguments") }
    var packet = try JSONSerialization.data(withJSONObject: envelope, options: [.sortedKeys])
    guard packet.count < maxRequestBytes else { throw Refusal("request_too_large") }
    packet.append(0x0A)
    return packet
  }

  static func decodeInboundFrame(_ line: Data) throws -> BridgeInboundFrame {
    guard !line.isEmpty, line.count <= maxFrameBytes else {
      throw Refusal("invalid_receipt")
    }
    guard let object = try JSONSerialization.jsonObject(with: line) as? Object else {
      throw Refusal("invalid_receipt")
    }
    // `push.v1` envelopes carry integer `"v": 1`.
    if let version = strictInt(object["v"]) {
      guard version == protocolVersion else {
        throw Refusal("unsupported_bridge_version")
      }
      if let eventName = object["event"] as? String {
        guard let kind = BridgePushEventKind(rawValue: eventName),
          let attachment = object["attachment"] as? String
        else {
          throw Refusal("invalid_push_event")
        }
        let changes = object["changes"] as? [Object] ?? []
        let event = BridgePushEvent(
          kind: kind,
          attachment: attachment,
          after: strictInt(object["after"]),
          through: strictInt(object["through"]),
          changes: changes,
          turn: object["turn"] as? String,
          message: object["message"] as? String,
          offset: strictInt(object["offset"]),
          text: object["text"] as? String,
          coalesced: object["coalesced"] as? Bool ?? false,
          reason: object["reason"] as? String,
          raw: object
        )
        return .push(event)
      }
      let id = strictInt(object["id"])
      if let errObj = object["error"] as? Object, let code = errObj["code"] as? String {
        let message = (errObj["message"] as? String) ?? humanLabel(code)
        return .errorResponse(id: id, code: code, message: message)
      }
      if let id, let result = object["result"] as? Object {
        return .response(id: id, result: result)
      }
      throw Refusal("invalid_response")
    }

    // Legacy response format: {"id": <int|null>, "result": {...}} or {"id": ..., "error": "code"}.
    let id = strictInt(object["id"])
    if let code = object["error"] as? String {
      return .legacyError(id: id, code: code)
    }
    if let id, let result = object["result"] as? Object {
      return .legacyResponse(id: id, result: result)
    }
    throw Refusal("invalid_receipt")
  }
}

/// A whole number the runtime always sends. A missing field and a malformed one (`3.7`, `true`) are
/// different refusals, and neither is drawn as 0.
func integer(_ data: Object, _ key: String) throws -> Int {
  guard let raw = data[key], !(raw is NSNull) else { throw Refusal("missing_\(key)") }
  return try integers([raw], key)[0]
}

func integers(_ raw: Any?, _ key: String) throws -> [Int] {
  try (raw as? [Any] ?? []).map { item in
    guard let value = strictInt(item) else { throw Refusal("invalid_\(key)") }
    return value
  }
}

/// Bounded outbound write queue with a priority lane for cancel and approval controls.
final class BridgeOutboundQueue: @unchecked Sendable {
  private let condition = NSCondition()
  private let priorityLimit: Int
  private let normalLimit: Int
  private var priorityFrames: [Data] = []
  private var normalFrames: [Data] = []
  private var closed = false

  init(priorityLimit: Int = 64, normalLimit: Int = 256) {
    self.priorityLimit = max(1, priorityLimit)
    self.normalLimit = max(1, normalLimit)
  }

  func enqueue(_ frame: Data, priority: Bool) throws {
    condition.lock()
    defer { condition.unlock() }
    guard !closed else { throw Refusal("detached") }
    if priority {
      guard priorityFrames.count < priorityLimit else { throw Refusal("bridge_queue_full") }
      priorityFrames.append(frame)
    } else {
      guard normalFrames.count < normalLimit else { throw Refusal("bridge_queue_full") }
      normalFrames.append(frame)
    }
    condition.signal()
  }

  func dequeue() -> Data? {
    condition.lock()
    defer { condition.unlock() }
    while priorityFrames.isEmpty && normalFrames.isEmpty {
      if closed { return nil }
      condition.wait()
    }
    if !priorityFrames.isEmpty {
      return priorityFrames.removeFirst()
    }
    return normalFrames.removeFirst()
  }

  func close() {
    condition.lock()
    closed = true
    priorityFrames.removeAll()
    normalFrames.removeAll()
    condition.broadcast()
    condition.unlock()
  }
}

/// Bidirectional `push.v1` pipe transport with dedicated reader, bounded outbound queue,
/// single writer, request/response correlation, and explicit legacy fallback for older binaries.
final class PushBridgeTransport: BridgeStreamTransport, @unchecked Sendable {
  private let stateLock = NSLock()
  private let legacyQueue = DispatchQueue(label: "dev.synth.sideangel.bridge.legacy", qos: .userInitiated)
  private let outbound: BridgeOutboundQueue
  private let input: FileHandle
  private let output: FileHandle
  private let process: Process?
  private let shutdownWake = Pipe()

  private var mode: BridgeProtocol = .legacy
  private var attachmentId: String = ""
  private var openingSnapshot = false
  private var nextId: Int = 1
  private var closed = false
  private var startedThreads = false

  private var pending: [Int: CheckedContinuation<Object, Error>] = [:]
  private var subscribers: [UUID: @Sendable (BridgePushEvent) -> Void] = [:]
  private var disconnectHandlers: [UUID: @Sendable () -> Void] = [:]
  private var readerThread: Thread?
  private var writerThread: Thread?
  private var handshakeLeftover = Data()

  init(
    input: FileHandle,
    output: FileHandle,
    process: Process? = nil,
    priorityLimit: Int = 64,
    normalLimit: Int = 256
  ) {
    self.input = input
    self.output = output
    self.process = process
    self.outbound = BridgeOutboundQueue(priorityLimit: priorityLimit, normalLimit: normalLimit)
  }

  var negotiatedProtocol: String {
    stateLock.lock()
    defer { stateLock.unlock() }
    return mode.rawValue
  }

  var supportsOpeningSnapshot: Bool {
    stateLock.lock()
    defer { stateLock.unlock() }
    return mode == .pushV1 && openingSnapshot && !closed
  }

  var bridgeProtocol: BridgeProtocol {
    stateLock.lock()
    defer { stateLock.unlock() }
    return mode
  }

  var attachment: String {
    stateLock.lock()
    defer { stateLock.unlock() }
    return attachmentId
  }

  var isConnected: Bool {
    stateLock.lock()
    defer { stateLock.unlock() }
    return !closed
  }

  /// Run the startup `bridge.hello` handshake on the freshly opened pipe.
  /// Negotiates `push.v1` with supporting binaries and explicitly stays in `legacy` mode
  /// when connected to an older binary that refuses `bridge.hello` with legacy framing.
  @discardableResult
  func negotiateHandshake(timeoutSeconds: Int = 10) throws -> BridgeProtocol {
    let helloId: Int = {
      stateLock.lock()
      defer { stateLock.unlock() }
      let assigned = nextId
      nextId += 1
      return assigned
    }()

    let packet = try BridgeFrameCodec.encodePushRequest(
      id: helloId,
      method: "bridge.hello",
      attachment: "",
      params: [
        "protocols": [BridgeProtocol.pushV1.rawValue],
        "client": "side-angel",
      ]
    )

    let timeoutItem = DispatchWorkItem { [weak self] in
      self?.close()
    }
    DispatchQueue.global().asyncAfter(
      deadline: .now() + .seconds(max(1, timeoutSeconds)),
      execute: timeoutItem
    )
    defer { timeoutItem.cancel() }

    try writeAll(packet, to: input)
    let line = try readSingleLineDuringHandshake()
    let frame = try BridgeFrameCodec.decodeInboundFrame(line)

    switch frame {
    case .response(let id, let result) where id == helloId:
      guard let proto = result["bridge_protocol"] as? String else {
        throw Refusal("invalid_handshake")
      }
      if proto == BridgeProtocol.pushV1.rawValue {
        guard let att = result["attachment"] as? String, !att.isEmpty else {
          throw Refusal("invalid_handshake")
        }
        stateLock.lock()
        mode = .pushV1
        attachmentId = att
        openingSnapshot = result["opening_snapshot"] as? Bool == true
        stateLock.unlock()
        startPushThreads()
        return .pushV1
      }
      if proto == BridgeProtocol.legacy.rawValue {
        stateLock.lock()
        mode = .legacy
        attachmentId = ""
        stateLock.unlock()
        return .legacy
      }
      throw Refusal("unsupported_bridge_protocol")

    case .legacyError(let id, _) where id == helloId || id == nil:
      // Older binary rejected `bridge.hello` using legacy error framing -> explicit legacy mode.
      stateLock.lock()
      mode = .legacy
      attachmentId = ""
      stateLock.unlock()
      return .legacy

    case .errorResponse(_, let code, let words):
      throw Refusal(code, words: words)

    default:
      throw Refusal("invalid_handshake")
    }
  }

  @discardableResult
  func subscribe(_ handler: @escaping @Sendable (BridgePushEvent) -> Void) -> UUID {
    let token = UUID()
    stateLock.lock()
    subscribers[token] = handler
    stateLock.unlock()
    return token
  }

  func unsubscribe(_ token: UUID) {
    stateLock.lock()
    subscribers.removeValue(forKey: token)
    stateLock.unlock()
  }

  @discardableResult
  func onDisconnect(_ handler: @escaping @Sendable () -> Void) -> UUID {
    let token = UUID()
    let alreadyClosed: Bool = stateLock.withLock {
      if closed { return true }
      disconnectHandlers[token] = handler
      return false
    }
    if alreadyClosed {
      handler()
    }
    return token
  }

  private func currentModeOrThrow() throws -> BridgeProtocol {
    try stateLock.withLock {
      guard !closed else { throw Refusal("detached") }
      return mode
    }
  }

  private func allocatePushRequest() throws -> (Int, String) {
    try stateLock.withLock {
      guard !closed else { throw Refusal("detached") }
      let reqId = nextId
      nextId += 1
      return (reqId, attachmentId)
    }
  }

  func request(_ action: String, _ arguments: Object = [:]) async throws -> Object {
    let currentMode = try currentModeOrThrow()
    if currentMode == .legacy {
      return try await requestLegacy(action, arguments)
    }
    return try await requestPush(action, arguments)
  }

  func close() {
    failAllPendingAndClose(Refusal("detached"), terminate: true)
  }

  private func requestPush(_ method: String, _ params: Object) async throws -> Object {
    let (reqId, att) = try allocatePushRequest()

    let packet = try BridgeFrameCodec.encodePushRequest(
      id: reqId,
      method: method,
      attachment: att,
      params: params
    )
    let isPriority = BridgeFrameCodec.isPriority(method)

    return try await withCheckedThrowingContinuation { continuation in
      let registered: Bool = stateLock.withLock {
        if closed { return false }
        pending[reqId] = continuation
        return true
      }
      guard registered else {
        continuation.resume(throwing: Refusal("detached"))
        return
      }

      do {
        try outbound.enqueue(packet, priority: isPriority)
      } catch {
        let removed: CheckedContinuation<Object, Error>? = stateLock.withLock {
          pending.removeValue(forKey: reqId)
        }
        removed?.resume(throwing: error)
      }
    }
  }

  private func requestLegacy(_ action: String, _ arguments: Object) async throws -> Object {
    let reqId: Int = try stateLock.withLock {
      guard !closed else { throw Refusal("detached") }
      let assigned = nextId
      nextId += 1
      return assigned
    }
    let packet = try BridgeFrameCodec.encodeLegacyRequest(
      id: reqId,
      action: action,
      arguments: arguments
    )
    return try await withCheckedThrowingContinuation { continuation in
      legacyQueue.async {
        do {
          guard self.isConnected else { throw Refusal("detached") }
          try self.writeAll(packet, to: self.input)
          let line = try self.readSingleLineDuringHandshake()
          let frame = try BridgeFrameCodec.decodeInboundFrame(line)
          switch frame {
          case .legacyResponse(let id, let result) where id == reqId:
            continuation.resume(returning: result)
          case .legacyError(let id, let code) where id == reqId || id == nil:
            continuation.resume(throwing: Refusal(code))
          default:
            self.failAllPendingAndClose(Refusal("invalid_receipt"))
            continuation.resume(throwing: Refusal("invalid_receipt"))
          }
        } catch {
          if !(error is Refusal) {
            self.failAllPendingAndClose(Refusal("adapter_disconnected"))
          }
          continuation.resume(throwing: error)
        }
      }
    }
  }

  private func startPushThreads() {
    stateLock.lock()
    if startedThreads || closed {
      stateLock.unlock()
      return
    }
    startedThreads = true
    let writer = Thread { [weak self] in
      self?.writerLoop()
    }
    writer.name = "dev.synth.sideangel.bridge.writer"
    let reader = Thread { [weak self] in
      self?.readerLoop()
    }
    reader.name = "dev.synth.sideangel.bridge.reader"
    writerThread = writer
    readerThread = reader
    stateLock.unlock()

    writer.start()
    reader.start()
  }

  private func writerLoop() {
    while let frame = outbound.dequeue() {
      do {
        try writeAll(frame, to: input)
      } catch {
        failAllPendingAndClose(Refusal("adapter_disconnected"))
        return
      }
    }
  }

  private func readerLoop() {
    var buffer = Data()
    stateLock.lock()
    if !handshakeLeftover.isEmpty {
      buffer.append(handshakeLeftover)
      handshakeLeftover.removeAll(keepingCapacity: false)
    }
    stateLock.unlock()

    var chunk = [UInt8](repeating: 0, count: 16384)
    while true {
      while let newlineIdx = buffer.firstIndex(of: 0x0A) {
        let line = Data(buffer[..<newlineIdx])
        buffer.removeSubrange(...newlineIdx)
        if !dispatchInboundLine(line) {
          return
        }
      }
      if buffer.count > BridgeFrameCodec.maxFrameBytes {
        failAllPendingAndClose(Refusal("app_response_limit"))
        return
      }
      let count: Int
      do {
        count = try readChunk(&chunk)
      } catch {
        failAllPendingAndClose(error)
        return
      }
      buffer.append(contentsOf: chunk[0..<count])
    }
  }

  private func dispatchInboundLine(_ line: Data) -> Bool {
    guard !line.isEmpty else { return true }
    let frame: BridgeInboundFrame
    do {
      frame = try BridgeFrameCodec.decodeInboundFrame(line)
    } catch {
      failAllPendingAndClose(error)
      return false
    }

    switch frame {
    case .response(let id, let result):
      let continuation = popPending(id)
      continuation?.resume(returning: result)
      return true

    case .errorResponse(let id, let code, let words):
      if let id, let continuation = popPending(id) {
        continuation.resume(throwing: Refusal(code, words: words))
      }
      return true

    case .push(let event):
      let handlers: [@Sendable (BridgePushEvent) -> Void]
      let currentAttachment: String
      stateLock.lock()
      handlers = Array(subscribers.values)
      currentAttachment = attachmentId
      stateLock.unlock()
      // Drop late events from a stale attachment generation.
      guard event.attachment == currentAttachment else { return true }
      for handler in handlers {
        handler(event)
      }
      return true

    case .legacyResponse, .legacyError:
      failAllPendingAndClose(Refusal("invalid_receipt"))
      return false
    }
  }

  private func popPending(_ id: Int) -> CheckedContinuation<Object, Error>? {
    stateLock.lock()
    defer { stateLock.unlock() }
    return pending.removeValue(forKey: id)
  }

  private func failAllPendingAndClose(_ error: Error, terminate: Bool = false) {
    let pendingToFail: [CheckedContinuation<Object, Error>]
    let onDisconnectCallbacks: [@Sendable () -> Void]
    stateLock.lock()
    if closed {
      stateLock.unlock()
      return
    }
    closed = true
    pendingToFail = Array(pending.values)
    pending.removeAll()
    subscribers.removeAll()
    onDisconnectCallbacks = Array(disconnectHandlers.values)
    disconnectHandlers.removeAll()
    stateLock.unlock()

    outbound.close()
    try? shutdownWake.fileHandleForWriting.close()
    try? input.close()
    try? output.close()
    if terminate, let process, process.isRunning { process.terminate() }
    for continuation in pendingToFail {
      continuation.resume(throwing: error)
    }
    for callback in onDisconnectCallbacks {
      callback()
    }
  }

  private func readSingleLineDuringHandshake() throws -> Data {
    var chunk = [UInt8](repeating: 0, count: 4096)
    while true {
      if let newlineIdx = handshakeLeftover.firstIndex(of: 0x0A) {
        let line = Data(handshakeLeftover[..<newlineIdx])
        handshakeLeftover.removeSubrange(...newlineIdx)
        return line
      }
      if handshakeLeftover.count > BridgeFrameCodec.maxFrameBytes {
        throw Refusal("adapter_disconnected")
      }
      let count = try readChunk(&chunk)
      handshakeLeftover.append(contentsOf: chunk[0..<count])
    }
  }

  // close() can run between the handshake and the first reader instruction.
  // Duplicate the endpoint while it is owned. Never touch a closed FileHandle,
  // or use a descriptor another connection could have reused after teardown.
  private func transfer(_ handle: FileHandle, event: Int16, io: (Int32) -> Int) throws -> Int {
    let fd = try stateLock.withLock {
      guard !closed else { throw Refusal("detached") }
      return Darwin.fcntl(handle.fileDescriptor, F_DUPFD_CLOEXEC, 0)
    }
    guard fd >= 0 else { throw Refusal("adapter_disconnected") }
    defer { _ = Darwin.close(fd) }
    if event == Int16(POLLOUT), Darwin.fcntl(fd, F_SETNOSIGPIPE, 1) == -1 {
      throw Refusal("adapter_disconnected")
    }
    let flags = Darwin.fcntl(fd, F_GETFL)
    guard flags >= 0, flags & O_NONBLOCK != 0 || Darwin.fcntl(fd, F_SETFL, flags | O_NONBLOCK) == 0
    else { throw Refusal("adapter_disconnected") }
    let wake = shutdownWake.fileHandleForReading.fileDescriptor
    var fds = [pollfd(fd: fd, events: event, revents: 0),
               pollfd(fd: wake, events: Int16(POLLIN), revents: 0)]
    while true {
      let ready = Darwin.poll(&fds, 2, -1)
      if ready < 0 && errno == EINTR { continue }
      guard ready > 0, fds[1].revents == 0, fds[0].revents & event != 0 else {
        throw Refusal("adapter_disconnected")
      }
      // The descriptor is nonblocking, so close can always acquire stateLock.
      let (count, code) = try stateLock.withLock {
        guard !closed else { throw Refusal("detached") }
        let count = io(fd)
        return (count, errno)
      }
      if count < 0 && (code == EINTR || code == EAGAIN) { continue }
      guard count > 0 else { throw Refusal("adapter_disconnected") }
      return count
    }
  }

  private func readChunk(_ chunk: inout [UInt8]) throws -> Int {
    try chunk.withUnsafeMutableBytes { raw in
      try transfer(output, event: Int16(POLLIN)) { Darwin.read($0, raw.baseAddress, raw.count) }
    }
  }

  private func writeAll(_ data: Data, to handle: FileHandle) throws {
    try data.withUnsafeBytes { raw in
      guard let base = raw.baseAddress else { return }
      var offset = 0
      while offset < raw.count {
        let count = try transfer(handle, event: Int16(POLLOUT)) {
          Darwin.write($0, base.advanced(by: offset), raw.count - offset)
        }
        offset += count
      }
    }
  }
}
