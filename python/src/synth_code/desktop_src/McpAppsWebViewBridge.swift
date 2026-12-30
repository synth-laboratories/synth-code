// Phase A SideAngel Swift adapter for 2026-07-28 MCP Apps (`ui://`).
//
// Keeps policy classification, WriteGuard, AdminPolicy, $50 tranche caps, and per-profile
// visibility grants single-sourced in the shared `synth_code.mcp_host` runtime while enforcing
// strict macOS WebKit sandboxing (`WKURLSchemeHandler` for `ui://` only, nonce CSP header
// injection, `WKWebsiteDataStore.nonPersistent()`, and `window.webkit.messageHandlers.synthMcpApp`).
import AppKit
import Foundation
import Security
import WebKit

public enum McpAppBridgeError: LocalizedError, Equatable, Sendable {
  case invalidUri(String)
  case disallowedScheme(String)
  case invalidCspNonce
  case invalidCspHeader(String)
  case invalidFrame(String)
  case wakeForbidden
  case visibilityDenied(String)
  case hostUnavailable(String)

  public var errorDescription: String? {
    switch self {
    case .invalidUri(let raw): return "Invalid MCP App ui:// URI: \(raw)"
    case .disallowedScheme(let scheme): return "MCP App WebView refused non-ui scheme: \(scheme)"
    case .invalidCspNonce: return "Invalid CSP nonce."
    case .invalidCspHeader(let reason): return "Invalid MCP App CSP header: \(reason)"
    case .invalidFrame(let reason): return "Invalid MCP App JSON-RPC frame: \(reason)"
    case .wakeForbidden: return "App-Only Background Tools strictly enforce wake=false."
    case .visibilityDenied(let reason): return "MCP App visibility denied: \(reason)"
    case .hostUnavailable(let reason): return "Shared MCP host unavailable: \(reason)"
    }
  }
}

public struct McpAppUiUri: Equatable, Sendable {
  private static let namespaces: Set<String> = ["synth", "synth-code", "paradigm", "hillclimb", "chq", "v009"]
  public let raw: String
  public let namespace: String
  public let view: String

  public init(_ uri: String) throws {
    guard uri.hasPrefix("ui://"),
      !uri.contains("\r"), !uri.contains("\n"), !uri.contains("\0"), !uri.contains("\\"),
      let parts = URLComponents(string: uri),
      parts.scheme == "ui",
      parts.user == nil, parts.password == nil, parts.port == nil,
      parts.query == nil, parts.fragment == nil,
      let host = parts.host?.lowercased(), !host.isEmpty
    else {
      throw McpAppBridgeError.invalidUri(uri)
    }
    let view = parts.path.hasPrefix("/") ? String(parts.path.dropFirst()) : parts.path
    // The parent admits registered views. Only its exact canonical URI may be loaded.
    guard Self.namespaces.contains(host), uri == "ui://\(host)/\(view)",
      Self.matches(view, pattern: "^[a-z0-9][a-z0-9_/-]{0,95}$"),
      !view.split(separator: "/").contains("..")
    else {
      throw McpAppBridgeError.invalidUri(uri)
    }
    self.namespace = host
    self.view = view
    self.raw = "ui://\(host)/\(view)"
  }

  private static func matches(_ text: String, pattern: String) -> Bool {
    guard let range = text.range(of: pattern, options: .regularExpression) else { return false }
    return range == text.startIndex..<text.endIndex
  }
}

public struct McpAppCspPolicy: Equatable, Sendable {
  public let scriptNonce: String
  public let styleNonce: String
  public let allowDataImages: Bool

  public init(scriptNonce: String, styleNonce: String, allowDataImages: Bool = true) throws {
    guard Self.validNonce(scriptNonce), Self.validNonce(styleNonce) else {
      throw McpAppBridgeError.invalidCspNonce
    }
    self.scriptNonce = scriptNonce
    self.styleNonce = styleNonce
    self.allowDataImages = allowDataImages
  }

  public static func generate(allowDataImages: Bool = true) throws -> Self {
    try Self(
      scriptNonce: try randomUrlSafeToken(byteCount: 24),
      styleNonce: try randomUrlSafeToken(byteCount: 24),
      allowDataImages: allowDataImages
    )
  }

  public func headerValue() -> String {
    let imgSrc = allowDataImages ? "img-src 'self' data:" : "img-src 'none'"
    return [
      "default-src 'none'",
      "script-src 'nonce-\(scriptNonce)'",
      "style-src 'nonce-\(styleNonce)'",
      imgSrc,
      "connect-src 'none'",
      "frame-ancestors 'none'",
      "object-src 'none'",
      "base-uri 'none'",
      "form-action 'none'",
    ].joined(separator: "; ")
  }

  public static func validate(header: String) -> Bool {
    guard (1...1024).contains(header.utf8.count), header.utf8.allSatisfy({ (32...126).contains($0) })
    else {
      return false
    }
    let lowered = header.lowercased()
    guard !lowered.contains("unsafe-inline"), !lowered.contains("unsafe-eval") else {
      return false
    }
    var directives: [String: String] = [:]
    for rawPart in header.split(separator: ";") {
      let trimmed = rawPart.trimmingCharacters(in: .whitespacesAndNewlines)
      guard !trimmed.isEmpty else { continue }
      let pieces = trimmed.split(maxSplits: 1, omittingEmptySubsequences: true, whereSeparator: { $0.isWhitespace })
      guard pieces.count == 2 else { return false }
      let key = String(pieces[0]).lowercased()
      if directives[key] != nil { return false }
      directives[key] = String(pieces[1]).trimmingCharacters(in: .whitespacesAndNewlines)
    }
    let requiredNone = ["default-src", "connect-src", "frame-ancestors", "object-src", "base-uri", "form-action"]
    guard directives.count == requiredNone.count + 3,
      let images = directives["img-src"], images == "'none'" || images == "'self' data:"
    else { return false }
    for key in requiredNone {
      guard directives[key] == "'none'" else { return false }
    }
    for nonceKey in ["script-src", "style-src"] {
      guard let val = directives[nonceKey],
        val.hasPrefix("'nonce-"), val.hasSuffix("'")
      else {
        return false
      }
      let start = val.index(val.startIndex, offsetBy: "'nonce-".count)
      let end = val.index(before: val.endIndex)
      let nonce = String(val[start..<end])
      guard validNonce(nonce) else { return false }
    }
    return true
  }

  private static func validNonce(_ value: String) -> Bool {
    guard (16...64).contains(value.utf8.count) else { return false }
    return value.utf8.allSatisfy {
      (48...57).contains($0) || (65...90).contains($0) || (97...122).contains($0) || $0 == 45 || $0 == 95
    }
  }

  private static func randomUrlSafeToken(byteCount: Int) throws -> String {
    var bytes = [UInt8](repeating: 0, count: byteCount)
    let status = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
    guard status == errSecSuccess else { throw McpAppBridgeError.invalidCspNonce }
    return Data(bytes).base64EncodedString()
      .replacingOccurrences(of: "+", with: "-")
      .replacingOccurrences(of: "/", with: "_")
      .replacingOccurrences(of: "=", with: "")
  }
}

public struct McpAppPinnedBinding: Codable, Equatable, Sendable {
  public let objectId: String
  public let kind: String
  public let revision: Int
  public let contentDigestSha256: String

  private enum CodingKeys: String, CodingKey {
    case kind, revision
    case objectId = "object_id"
    case contentDigestSha256 = "content_digest_sha256"
  }
}

public struct McpAppDocumentPayload: Sendable {
  var hasValidSession: Bool {
    (1...256).contains(sessionId.utf8.count) && sessionId.utf8.allSatisfy { (33...126).contains($0) }
  }
  public let uri: McpAppUiUri
  public let html: Data
  public let cspHeader: String
  public let binding: McpAppPinnedBinding
  public let sessionId: String
}

/// Transport seam forwarding `ui://` document loads and JSON-RPC 2.0 frames to `synth_code.mcp_host`.
@MainActor
public protocol McpAppHostForwarder: AnyObject, Sendable {
  func loadUiDocument(uri: McpAppUiUri, serverId: String, profileId: String) async throws -> McpAppDocumentPayload
  func forwardJsonRpc(serverId: String, frame: [String: Any]) async throws -> [String: Any]
}

/// Each view has its own queue. A detached view can never start another host call.
@MainActor
final class McpAppRequests<Key: Hashable> {
  private var active: [Key: Task<Void, Never>] = [:]
  private(set) var detached = false

  func start(_ key: Key, work: @escaping @MainActor () async -> Void) {
    guard !detached, active[key] == nil else { return }
    active[key] = Task { @MainActor [weak self] in
      guard !Task.isCancelled else { return }
      await work()
      if !Task.isCancelled { self?.active.removeValue(forKey: key) }
    }
  }

  func stop(_ key: Key) {
    active.removeValue(forKey: key)?.cancel()
  }

  func detach() {
    detached = true
    for task in active.values { task.cancel() }
    active.removeAll()
  }
}

/// `WKURLSchemeHandler` bound strictly to `ui://` that injects `McpAppCspPolicy` headers.
@MainActor
public final class McpAppUiSchemeHandler: NSObject, WKURLSchemeHandler {
  private let serverId: String
  private let profileIdProvider: @MainActor () -> String
  private let forwarder: McpAppHostForwarder
  private let requests = McpAppRequests<ObjectIdentifier>()

  fileprivate func detach() { requests.detach() }

  public init(serverId: String, profileIdProvider: @escaping @MainActor () -> String, forwarder: McpAppHostForwarder) {
    self.serverId = serverId
    self.profileIdProvider = profileIdProvider
    self.forwarder = forwarder
    super.init()
  }

  public func webView(_ webView: WKWebView, start urlSchemeTask: any WKURLSchemeTask) {
    guard !requests.detached else {
      urlSchemeTask.didFailWithError(McpAppBridgeError.hostUnavailable("View detached"))
      return
    }
    guard let url = urlSchemeTask.request.url else {
      urlSchemeTask.didFailWithError(McpAppBridgeError.invalidUri(""))
      return
    }
    guard url.scheme == "ui" else {
      urlSchemeTask.didFailWithError(McpAppBridgeError.disallowedScheme(url.scheme ?? ""))
      return
    }
    let parsed: McpAppUiUri
    do { parsed = try McpAppUiUri(url.absoluteString) } catch {
      urlSchemeTask.didFailWithError(error)
      return
    }
    let profileId = profileIdProvider()
    let key = ObjectIdentifier(urlSchemeTask)
    let serverId = self.serverId
    let forwarder = self.forwarder
    requests.start(key) {
      do {
        let doc = try await forwarder.loadUiDocument(uri: parsed, serverId: serverId, profileId: profileId)
        try Task.checkCancellation()
        guard doc.uri == parsed, doc.hasValidSession else {
          throw McpAppBridgeError.invalidFrame("Document binding mismatch")
        }
        guard McpAppCspPolicy.validate(header: doc.cspHeader) else {
          urlSchemeTask.didFailWithError(McpAppBridgeError.invalidCspHeader("CSP header failed McpAppCspPolicy validation"))
          return
        }
        guard let response = HTTPURLResponse(
          url: url,
          statusCode: 200,
          httpVersion: "HTTP/1.1",
          headerFields: [
            "Content-Type": "text/html; charset=utf-8",
            "Content-Security-Policy": doc.cspHeader,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "no-store",
            "X-Synth-Mcp-App-Session": doc.sessionId,
          ]
        ) else {
          urlSchemeTask.didFailWithError(McpAppBridgeError.hostUnavailable("HTTPURLResponse init failed"))
          return
        }
        urlSchemeTask.didReceive(response)
        urlSchemeTask.didReceive(doc.html)
        urlSchemeTask.didFinish()
      } catch {
        guard !Task.isCancelled else { return }
        urlSchemeTask.didFailWithError(error)
      }
    }
  }

  public func webView(_ webView: WKWebView, stop urlSchemeTask: any WKURLSchemeTask) {
    requests.stop(ObjectIdentifier(urlSchemeTask))
  }
}

/// Phase A sandboxed `WKWebView` bridge for MCP Apps (`ui://`).
///
/// Enforces:
/// - `WKWebsiteDataStore.nonPersistent()` and `javaScriptCanOpenWindowsAutomatically = false`
/// - `ui://`-only `WKURLSchemeHandler` + `WKNavigationDelegate` blocking all external navigation
/// - `window.webkit.messageHandlers.synthMcpApp` JSON-RPC 2.0 bridge (`ui/refresh`,
///   `ui/background_tool/call` with mandatory `wake=false`) forwarding to the shared host
/// - Immediate non-persistent data store wipe on visibility revocation (`mcp_tool_not_granted`)
@MainActor
public final class McpAppsWebViewBridge: NSObject, WKScriptMessageHandler, WKNavigationDelegate, WKUIDelegate {
  public static let messageHandlerName = "synthMcpApp"
  public static let allowedMethods: Set<String> = ["ui/refresh", "ui/background_tool/call"]

  public let serverId: String
  var onLoadFailure: (() -> Void)?
  var pinnedURI: String?
  private let profileIdProvider: @MainActor () -> String
  private let forwarder: McpAppHostForwarder
  private var schemeHandler: McpAppUiSchemeHandler?
  private var messages = McpAppRequests<UUID>()
  public private(set) weak var webView: WKWebView?

  public init(serverId: String, profileIdProvider: @escaping @MainActor () -> String, forwarder: McpAppHostForwarder) {
    self.serverId = serverId
    self.profileIdProvider = profileIdProvider
    self.forwarder = forwarder
    super.init()
  }

  // WebKit retains the handler. The owner controls the bridge's lifetime.
  @MainActor
  private final class ScriptMessageProxy: NSObject, WKScriptMessageHandler {
    private weak var bridge: McpAppsWebViewBridge?

    init(_ bridge: McpAppsWebViewBridge) {
      self.bridge = bridge
      super.init()
    }

    func userContentController(
      _ userContentController: WKUserContentController,
      didReceive message: WKScriptMessage
    ) {
      bridge?.userContentController(userContentController, didReceive: message)
    }
  }

  public func makeWebView(frame: NSRect = .zero) -> WKWebView {
    teardown()
    messages = McpAppRequests<UUID>()
    let schemeHandler = McpAppUiSchemeHandler(
      serverId: serverId, profileIdProvider: profileIdProvider, forwarder: forwarder
    )
    self.schemeHandler = schemeHandler
    let configuration = WKWebViewConfiguration()
    configuration.websiteDataStore = .nonPersistent()
    configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
    configuration.setURLSchemeHandler(schemeHandler, forURLScheme: "ui")
    configuration.userContentController.add(ScriptMessageProxy(self), name: Self.messageHandlerName)
    let view = WKWebView(frame: frame, configuration: configuration)
    view.navigationDelegate = self
    view.uiDelegate = self
    self.webView = view
    return view
  }

  public func teardown() {
    messages.detach()
    schemeHandler?.detach()
    schemeHandler = nil
    if let view = webView {
      webView = nil
      view.stopLoading()
      view.configuration.userContentController.removeScriptMessageHandler(forName: Self.messageHandlerName)
      view.navigationDelegate = nil
      view.uiDelegate = nil
      clearEphemeralData(for: view)
    }
  }

  public func load(uri rawUri: String) throws {
    let parsed = try McpAppUiUri(rawUri)
    guard pinnedURI == nil || pinnedURI == parsed.raw,
      let url = URL(string: parsed.raw), let view = webView else {
      throw McpAppBridgeError.invalidUri(rawUri)
    }
    pinnedURI = parsed.raw
    view.load(URLRequest(url: url))
  }

  public func webView(
    _ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
    for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures
  ) -> WKWebView? { nil }

  // MARK: - WKNavigationDelegate (`ui://` only, fail-closed)

  public func webView(
    _ webView: WKWebView,
    decidePolicyFor navigationAction: WKNavigationAction,
    decisionHandler: @escaping @MainActor @Sendable (WKNavigationActionPolicy) -> Void
  ) {
    guard webView === self.webView, navigationAction.targetFrame?.isMainFrame == true,
      let url = navigationAction.request.url,
      url.scheme == "ui",
      pinnedURI == url.absoluteString,
      (try? McpAppUiUri(url.absoluteString)) != nil
    else {
      decisionHandler(.cancel)
      return
    }
    decisionHandler(.allow)
  }

  public func webView(_ view: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
    if view === webView { onLoadFailure?() }
  }

  public func webView(_ view: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
    if view === webView { onLoadFailure?() }
  }

  public func webViewWebContentProcessDidTerminate(_ view: WKWebView) {
    if view === webView { onLoadFailure?() }
  }

  // MARK: - WKScriptMessageHandler (`window.webkit.messageHandlers.synthMcpApp`)

  private static let wakeKeyAliases: Set<String> = ["wake", "wakeagent", "wake_agent", "wake-agent"]
  private static let maxFrameNestingDepth = 16

  private enum WakeInspectionResult {
    case clean
    case forbiddenTrue
    case invalidType
  }

  private static func isStrictBoolean(_ value: Any) -> Bool? {
    if let number = value as? NSNumber {
      if CFGetTypeID(number) == CFBooleanGetTypeID() {
        return number.boolValue
      }
      return nil
    }
    if let boolVal = value as? Bool {
      return boolVal
    }
    return nil
  }

  private static func inspectWakeFlags(_ value: Any, depth: Int = 0) -> WakeInspectionResult {
    if depth > maxFrameNestingDepth {
      return .invalidType
    }
    if let dict = value as? [String: Any] {
      for (key, nested) in dict {
        let normalizedKey = key.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if wakeKeyAliases.contains(normalizedKey) {
          if let boolVal = isStrictBoolean(nested) {
            if boolVal { return .forbiddenTrue }
          } else {
            return .invalidType
          }
        }
        let nestedResult = inspectWakeFlags(nested, depth: depth + 1)
        if nestedResult != .clean { return nestedResult }
      }
      return .clean
    }
    if let array = value as? [Any] {
      for element in array {
        let nestedResult = inspectWakeFlags(element, depth: depth + 1)
        if nestedResult != .clean { return nestedResult }
      }
    }
    return .clean
  }

  public func userContentController(
    _ userContentController: WKUserContentController,
    didReceive message: WKScriptMessage
  ) {
    // P1-08: Fail-closed origin & main-frame enforcement on every WebKit message callback.
    guard let source = webView, message.webView === source, message.frameInfo.isMainFrame,
      let frameUrl = message.frameInfo.request.url,
      frameUrl.absoluteString == pinnedURI, source.url == frameUrl,
      frameUrl.scheme?.lowercased() == "ui",
      (try? McpAppUiUri(frameUrl.absoluteString)) != nil
    else {
      return
    }
    guard message.name == Self.messageHandlerName,
      let body = message.body as? [String: Any]
    else {
      return
    }
    let requestId = body["id"]
    guard (body["jsonrpc"] as? String) == "2.0",
      let method = body["method"] as? String,
      Self.allowedMethods.contains(method),
      let _ = body["params"] as? [String: Any]
    else {
      deliverError(id: requestId, code: "mcp_arguments_invalid", message: "Unsupported or malformed JSON-RPC frame")
      return
    }
    // P1-08: Deeply reject aliased or nested wake flags across ALL bridge methods (`ui/refresh` & `ui/background_tool/call`).
    switch Self.inspectWakeFlags(body) {
    case .clean:
      break
    case .forbiddenTrue:
      deliverError(id: requestId, code: "mcp_tool_not_granted", message: McpAppBridgeError.wakeForbidden.localizedDescription)
      return
    case .invalidType:
      deliverError(id: requestId, code: "mcp_arguments_invalid", message: "wake must be false")
      return
    }
    let serverId = self.serverId
    let forwarder = self.forwarder
    let sendableFrame = serializeFrame(body)
    messages.start(UUID()) { [weak self, weak source] in
      guard let source, self?.webView === source, let frameData = sendableFrame,
        let decoded = try? JSONSerialization.jsonObject(with: frameData) as? [String: Any]
      else {
        return
      }
      do {
        let reply = try await forwarder.forwardJsonRpc(serverId: serverId, frame: decoded)
        guard !Task.isCancelled, let self, self.webView === source, source.url == frameUrl,
              self.pinnedURI == frameUrl.absoluteString else { return }
        if let ok = reply["ok"] as? Bool, !ok {
          let code = (reply["code"] as? String) ?? "mcp_transport_failed"
          let cause = (reply["cause"] as? String) ?? "host refused MCP App frame"
          if code == "mcp_tool_not_granted" {
            self.teardown()
            source.isHidden = true
            self.onLoadFailure?()
            return
          }
          self.deliverError(id: requestId, code: code, message: cause)
          return
        }
        self.deliverPayload(reply)
      } catch {
        guard !Task.isCancelled, let self, self.webView === source, source.url == frameUrl,
              self.pinnedURI == frameUrl.absoluteString else { return }
        self.deliverError(id: requestId, code: "mcp_transport_failed", message: error.localizedDescription)
      }
    }
  }

  private func clearEphemeralData(for view: WKWebView) {
    let types = WKWebsiteDataStore.allWebsiteDataTypes()
    view.configuration.websiteDataStore.removeData(ofTypes: types, modifiedSince: .distantPast) {}
  }

  private func serializeFrame(_ object: [String: Any]) -> Data? {
    guard JSONSerialization.isValidJSONObject(object) else { return nil }
    return try? JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
  }

  private func deliverError(id: Any?, code: String, message: String) {
    var payload: [String: Any] = [
      "jsonrpc": "2.0",
      "error": ["code": code, "message": message],
    ]
    if let id { payload["id"] = id }
    deliverPayload(payload)
  }

  private func deliverPayload(_ payload: [String: Any]) {
    guard let view = webView,
      let data = serializeFrame(payload),
      let json = String(data: data, encoding: .utf8)
    else {
      return
    }
    // P1-08: Pass JSON via structured `callAsyncJavaScript` arguments instead of raw JS string interpolation.
    view.callAsyncJavaScript(
      "if (typeof window.__synthMcpAppReceive === 'function') { window.__synthMcpAppReceive(JSON.parse(payloadJson)); }",
      arguments: ["payloadJson": json],
      in: nil,
      in: .page,
      completionHandler: nil
    )
  }
}

#if SYNTH_MCP_APPS && !SYNTH_RESEARCH_DESK_HELPER
/// The parent owns the broker and all routing. This process displays one app_open receipt.
struct McpAppReceipt: Decodable {
  let ok, wake: Bool
  let server, profile_id, session_id, uri, csp_header, html: String
  let binding: McpAppPinnedBinding

  func document() throws -> McpAppDocumentPayload {
    guard ok, !wake, !server.isEmpty, !profile_id.isEmpty, !session_id.isEmpty,
      !html.isEmpty, McpAppCspPolicy.validate(header: csp_header)
    else { throw McpAppBridgeError.invalidFrame("Invalid app_open receipt") }
    let payload = McpAppDocumentPayload(
      uri: try McpAppUiUri(uri), html: Data(html.utf8), cspHeader: csp_header,
      binding: binding, sessionId: session_id
    )
    guard payload.hasValidSession else { throw McpAppBridgeError.invalidFrame("Invalid session") }
    return payload
  }
}

struct McpAppLines {
  // Match the broker's mcp_host_stdin_bytes_max and mcp_host_stdout_bytes_max.
  static let limit = 262_144
  private var buffer = Data()
  var incomplete: Bool { !buffer.isEmpty }

  mutating func append(_ byte: UInt8) throws -> Data? {
    if byte == 10 {
      guard !buffer.isEmpty else { throw McpAppBridgeError.invalidFrame("Empty line") }
      defer { buffer = Data() }
      return buffer
    }
    guard buffer.count < Self.limit else { throw McpAppBridgeError.invalidFrame("Line too long") }
    buffer.append(byte)
    return nil
  }
}

@MainActor
final class McpAppPipe: McpAppHostForwarder {
  let server, profile: String
  let document: McpAppDocumentPayload
  private var pending: CheckedContinuation<[String: Any], Error>?
  private var requestID: Data?
  private var closed = false
  var onFailure: (() -> Void)?

  init(open: Data) throws {
    let receipt = try JSONDecoder().decode(McpAppReceipt.self, from: open)
    server = receipt.server
    profile = receipt.profile_id
    document = try receipt.document()
  }

  func loadUiDocument(uri: McpAppUiUri, serverId: String, profileId: String) async throws -> McpAppDocumentPayload {
    guard !closed, uri == document.uri, serverId == server, profileId == profile else {
      throw McpAppBridgeError.visibilityDenied("App binding changed")
    }
    return document
  }

  private func identifier(_ frame: [String: Any]) throws -> Data {
    guard let id = frame["id"], frame["jsonrpc"] as? String == "2.0",
      id is String || (id as? NSNumber).map({ CFGetTypeID($0) != CFBooleanGetTypeID() }) == true
    else { throw McpAppBridgeError.invalidFrame("Missing JSON-RPC identifier") }
    guard JSONSerialization.isValidJSONObject([id]) else {
      throw McpAppBridgeError.invalidFrame("Invalid JSON-RPC identifier")
    }
    return try JSONSerialization.data(withJSONObject: [id])
  }

  func forwardJsonRpc(serverId: String, frame: [String: Any]) async throws -> [String: Any] {
    try Task.checkCancellation()
    guard !closed, serverId == server, pending == nil else {
      throw McpAppBridgeError.hostUnavailable("App unavailable or busy")
    }
    guard JSONSerialization.isValidJSONObject(frame) else {
      throw McpAppBridgeError.invalidFrame("Invalid JSON-RPC request")
    }
    var data = try JSONSerialization.data(withJSONObject: frame)
    guard data.count <= McpAppLines.limit else { throw McpAppBridgeError.invalidFrame("Frame too long") }
    data.append(10)
    requestID = try identifier(frame)
    return try await withCheckedThrowingContinuation { continuation in
      pending = continuation
      Task.detached { [weak self, data] in
        do { try FileHandle.standardOutput.write(contentsOf: data) }
        catch { await self?.writeFailed() }
      }
    }
  }

  private func writeFailed() {
    close()
    onFailure?()
  }

  func receive(_ data: Data) throws {
    guard let pending, let frame = try JSONSerialization.jsonObject(with: data) as? [String: Any],
      try identifier(frame) == requestID, (frame["result"] != nil) != (frame["error"] != nil)
    else { throw McpAppBridgeError.invalidFrame("Unexpected app response") }
    self.pending = nil
    requestID = nil
    pending.resume(returning: frame)
  }

  func close() {
    closed = true
    pending?.resume(throwing: McpAppBridgeError.hostUnavailable("App detached"))
    pending = nil
    requestID = nil
  }
}

@MainActor
final class McpAppWindow: NSObject, NSWindowDelegate, NSApplicationDelegate {
  private var window: NSWindow?
  private var bridge: McpAppsWebViewBridge?
  private var pipe: McpAppPipe?
  private var reader: Task<Void, Never>?
  private var detached = false

  static func run() {
    let application = NSApplication.shared
    let owner = McpAppWindow()
    application.setActivationPolicy(.regular)
    application.delegate = owner
    withExtendedLifetime(owner) { application.run() }
    owner.detach()
  }

  func applicationDidFinishLaunching(_ notification: Notification) {
    reader = Task.detached { [weak self] in
      do {
        var lines = McpAppLines()
        for try await byte in FileHandle.standardInput.bytes {
          try Task.checkCancellation()
          if let line = try lines.append(byte) { try await self?.accept(line) }
        }
        if lines.incomplete { throw McpAppBridgeError.invalidFrame("Partial line") }
      } catch {
        if Task.isCancelled { return }
        await self?.fail()
        return
      }
      await self?.endOfInput()
    }
  }

  private func accept(_ line: Data) throws {
    guard !detached else { throw CancellationError() }
    if let pipe { return try pipe.receive(line) }
    let host = try McpAppPipe(open: line)
    self.pipe = host
    let profile = host.profile
    let bridge = McpAppsWebViewBridge(serverId: host.server, profileIdProvider: { profile }, forwarder: host)
    self.bridge = bridge
    host.onFailure = { [weak self] in self?.fail() }
    bridge.onLoadFailure = { [weak self] in self?.fail() }
    bridge.pinnedURI = host.document.uri.raw
    let window = NSWindow(
      contentRect: NSRect(x: 0, y: 0, width: 900, height: 640),
      styleMask: [.titled, .closable, .resizable, .miniaturizable], backing: .buffered, defer: false
    )
    self.window = window
    window.isReleasedWhenClosed = false
    window.delegate = self
    window.title = host.server + " · " + host.document.uri.raw
    window.contentView = bridge.makeWebView(frame: window.contentLayoutRect)
    try bridge.load(uri: host.document.uri.raw)
    window.center()
    window.makeKeyAndOrderFront(nil)
    NSApp.activate()
  }

  func windowWillClose(_ notification: Notification) { finish() }
  func applicationWillTerminate(_ notification: Notification) { detach() }

  private func fail() {
    guard !detached else { return }
    detach()
    FileHandle.standardError.write(Data("MCP app session failed\n".utf8))
    exit(1)
  }

  private func endOfInput() {
    if pipe == nil { fail() } else { finish() }
  }

  private func finish() {
    guard !detached else { return }
    detach()
    NSApp.terminate(nil)
  }

  private func detach() {
    detached = true
    reader?.cancel()
    reader = nil
    bridge?.teardown()
    bridge = nil
    pipe?.close()
    pipe = nil
    window?.delegate = nil
    window?.orderOut(nil)
    window = nil
  }
}
#endif
