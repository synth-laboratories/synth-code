import Foundation

/// Never create, resume, or select a different thread. Only the user-selected
/// loopback app-server is eligible. Missing host access is a visible refusal.
private final class LoopbackOnly: NSObject, URLSessionTaskDelegate, @unchecked Sendable {
  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    willPerformHTTPRedirection response: HTTPURLResponse,
    newRequest request: URLRequest,
    completionHandler: @escaping (URLRequest?) -> Void
  ) {
    completionHandler(nil)
  }

  func urlSession(
    _ session: URLSession, task: URLSessionTask,
    didReceive challenge: URLAuthenticationChallenge,
    completionHandler: @escaping (URLSession.AuthChallengeDisposition, URLCredential?) -> Void
  ) {
    completionHandler(.cancelAuthenticationChallenge, nil)
  }
}

struct ThreadIdentity {
  let id: String
  let session: String
  let workspace: String

  func verify(_ thread: Object, expectedTurn: String?) throws {
    let received = try string(thread, "cwd")
    guard try string(thread, "id") == id, try string(thread, "sessionId") == session,
      received.hasPrefix("/"),
      URL(fileURLWithPath: received).resolvingSymlinksInPath().path
        == URL(fileURLWithPath: workspace).resolvingSymlinksInPath().path,
      let status = thread["status"] as? Object,
      status["type"] as? String == (expectedTurn == nil ? "idle" : "active")
    else {
      throw Refusal("thread_unavailable_or_changed")
    }
  }
}

final class Codex {
  /// A test program has no bundle, and says so.
  private static let release =
    Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "unbundled"
  private let session: URLSession
  private let wire: URLSessionWebSocketTask
  private var sequence = 0

  init(port: UInt16) throws {
    guard port != 0, let url = URL(string: "ws://127.0.0.1:\(port)/") else {
      throw Refusal("loopback_port_required")
    }
    let config = URLSessionConfiguration.ephemeral
    config.connectionProxyDictionary = [:]
    config.urlCache = nil
    config.urlCredentialStorage = nil
    config.httpCookieStorage = nil
    config.timeoutIntervalForRequest = 12
    config.timeoutIntervalForResource = 30
    config.waitsForConnectivity = false
    session = URLSession(configuration: config, delegate: LoopbackOnly(), delegateQueue: nil)
    wire = session.webSocketTask(with: url)
    wire.maximumMessageSize = 1_048_576
    wire.resume()
  }

  func close() {
    wire.cancel(with: .goingAway, reason: nil)
    session.invalidateAndCancel()
  }

  private func write(_ body: Object) async throws {
    let bytes = try JSONSerialization.data(withJSONObject: body)
    try await wire.send(.string(String(decoding: bytes, as: UTF8.self)))
  }

  private func call(_ method: String, _ parameters: Object) async throws -> Object {
    sequence += 1
    let id = "side-angel-\(sequence)"
    let timeout = DispatchWorkItem { [weak wire] in wire?.cancel(with: .goingAway, reason: nil) }
    DispatchQueue.global().asyncAfter(deadline: .now() + 12, execute: timeout)
    defer { timeout.cancel() }
    try await write(["id": id, "method": method, "params": parameters])
    for _ in 0..<64 {
      let data: Data
      switch try await wire.receive() {
      case .string(let text): data = Data(text.utf8)
      case .data(let bytes): data = bytes
      @unknown default: throw Refusal("unknown_frame")
      }
      guard let frame = try JSONSerialization.jsonObject(with: data) as? Object else {
        throw Refusal("invalid_host_response")
      }
      guard frame["id"] as? String == id, frame["method"] == nil else { continue }
      guard let result = frame["result"] as? Object else { throw Refusal("host_refused") }
      return result
    }
    throw Refusal("host_response_gap")
  }

  func verify(_ identity: ThreadIdentity, expectedTurn: String?) async throws {
    _ = try await call(
      "initialize",
      [
        "clientInfo": [
          "name": "synth_code_side_angel",
          "title": "Synth Code", "version": Self.release,
        ]
      ])
    try await write(["method": "initialized"])
    var params: Object = ["limit": 64]
    for _ in 0..<16 {
      let page = try await call("thread/loaded/list", params)
      guard let ids = page["data"] as? [String] else { throw Refusal("host_identity_unavailable") }
      if ids.contains(identity.id) {
        return try await check(identity, expectedTurn: expectedTurn)
      }
      guard let cursor = page["nextCursor"] as? String else { break }
      params["cursor"] = cursor
    }
    throw Refusal("thread_not_loaded")
  }

  private func check(_ identity: ThreadIdentity, expectedTurn: String?) async throws {
    let read = try await call("thread/read", ["threadId": identity.id, "includeTurns": false])
    guard let thread = read["thread"] as? Object else { throw Refusal("thread_metadata_missing") }
    try identity.verify(thread, expectedTurn: expectedTurn)
  }

  func submit(_ identity: ThreadIdentity, text: String, expectedTurn: String?, id: String)
    async throws -> String
  {
    try await check(identity, expectedTurn: expectedTurn)
    var params: Object = [
      "threadId": identity.id, "clientUserMessageId": id,
      "input": [["type": "text", "text": text, "text_elements": []] as Object],
    ]
    if let expectedTurn {
      params["expectedTurnId"] = expectedTurn
      let response = try await call("turn/steer", params)
      guard response["turnId"] as? String == expectedTurn else { throw Refusal("turn_changed") }
      return expectedTurn
    }
    let response = try await call("turn/start", params)
    guard let turn = response["turn"] as? Object else { throw Refusal("turn_unconfirmed") }
    return try string(turn, "id")
  }
}
